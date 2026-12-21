"""GitHub webhook endpoint: verify, store, dedupe, and queue the event.

GitHub signs each webhook with a shared secret and sends the result in the
``X-Hub-Signature-256`` header as ``sha256=<hex digest>``. We recompute the
HMAC over the *raw* request body and compare it in constant time. Only a
request we can prove came from GitHub is accepted.

Once a request is trusted, Step 5 does three things and then returns fast:

1. **Store** the raw delivery in ``webhook_deliveries`` (audit trail), keyed by
   GitHub's ``X-GitHub-Delivery`` id so a redelivery is ignored.
2. **Normalize** a finished, failed ``workflow_run`` into a ``failure_events``
   row, keyed by (repo, run_id, run_attempt) so the same run is never queued
   twice.
3. **Queue** the new failure's id onto a Redis Stream for the worker (Step 6).

Everything slow (fetching logs, calling the model) happens in the worker, not
here: the endpoint only ever writes two rows and appends one stream entry, so
it can answer GitHub's 10-second webhook timeout comfortably.
"""

import hashlib
import hmac
import json
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from validationops.config import settings
from validationops.db.base import get_db
from validationops.db.models import FailureEvent, WebhookDelivery
from validationops.ingest.normalize import normalize_workflow_run
from validationops.queue.stream import enqueue_failure, get_stream

router = APIRouter()
logger = logging.getLogger("validationops.webhooks")

_SIGNATURE_PREFIX = "sha256="


def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Return True only when the signature header matches the body.

    We hash the exact bytes GitHub sent, never a re-serialized copy: even a
    whitespace difference would change the digest and reject a valid request.
    ``hmac.compare_digest`` compares in constant time so an attacker cannot
    learn the correct signature byte by byte from response timing.
    """
    if not signature_header or not signature_header.startswith(_SIGNATURE_PREFIX):
        return False

    sent_digest = signature_header[len(_SIGNATURE_PREFIX) :]
    expected_digest = hmac.new(
        settings.github_webhook_secret.encode(),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(sent_digest, expected_digest)


@router.post("/webhooks/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    stream: Annotated[object, Depends(get_stream)],
) -> Response:
    """Accept a signed GitHub webhook: store it, dedupe it, queue the work.

    Always returns 202 for a trusted request, whether it became new work or
    not. 401 only when the signature is missing or wrong.
    """
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")

    if not verify_signature(raw_body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing signature",
        )

    delivery_id = request.headers.get("X-GitHub-Delivery", "")
    # GitHub's delivery id doubles as our correlation id: it is unique per
    # delivery and also shown in GitHub's own webhook log, so one id traces a
    # failure from GitHub, through this endpoint, to the worker.
    correlation_id = delivery_id or str(uuid.uuid4())
    event_type = request.headers.get("X-GitHub-Event", "unknown")
    payload = json.loads(raw_body)

    # 1. Store the raw delivery, idempotently. If we've already seen this
    #    delivery id, GitHub is retrying; acknowledge and stop.
    seen = db.scalar(select(WebhookDelivery).where(WebhookDelivery.delivery_id == delivery_id))
    if seen is not None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    db.add(
        WebhookDelivery(
            delivery_id=delivery_id,
            event_type=event_type,
            payload=payload,
        )
    )
    db.commit()

    # 2. Only a finished, failed run becomes work. Anything else (a success, a
    #    non-workflow_run event) is stored for audit but not triaged.
    fields = normalize_workflow_run(event_type, payload)
    if fields is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    # 3. Store the normalized failure, idempotently. The same run+attempt can
    #    arrive under two different delivery ids; the unique constraint on
    #    (repo, run_id, run_attempt) is the backstop, this check the common path.
    existing = db.scalar(
        select(FailureEvent).where(
            FailureEvent.repo == fields["repo"],
            FailureEvent.run_id == fields["run_id"],
            FailureEvent.run_attempt == fields["run_attempt"],
        )
    )
    if existing is not None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    failure = FailureEvent(**fields)
    db.add(failure)
    db.commit()

    # 4. Queue the id for the worker. expire_on_commit=False keeps failure.id
    #    readable after the commit above.
    enqueue_failure(stream, failure.id, correlation_id)
    logger.info("queued failure_event_id=%s correlation_id=%s", failure.id, correlation_id)

    return Response(status_code=status.HTTP_202_ACCEPTED)
