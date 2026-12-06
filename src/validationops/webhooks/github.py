"""GitHub webhook endpoint with HMAC-SHA256 signature verification.

GitHub signs each webhook with a shared secret and sends the result in the
``X-Hub-Signature-256`` header as ``sha256=<hex digest>``. We recompute the
HMAC over the *raw* request body and compare it in constant time. Only a
request we can prove came from GitHub is accepted.

Step 4 does no database work: a valid request is acknowledged with 202, an
invalid or unsigned one is rejected with 401. Storing and queueing the event
is Step 5.
"""

import hashlib
import hmac

from fastapi import APIRouter, HTTPException, Request, Response, status

from validationops.config import settings

router = APIRouter()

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
async def github_webhook(request: Request) -> Response:
    """Accept a signed GitHub webhook, or reject an unsigned/forged one.

    Returns 202 (accepted, will process later) when the signature is valid,
    401 when it is missing or wrong.
    """
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")

    if not verify_signature(raw_body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing signature",
        )

    # Step 5 will normalize, store, dedupe and queue this event.
    return Response(status_code=status.HTTP_202_ACCEPTED)
