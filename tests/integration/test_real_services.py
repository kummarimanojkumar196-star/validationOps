"""Integration tests: the real path, against real Postgres and real Redis.

The unit tests use in-memory fakes, which are fast but have no network, no
socket timeouts and no real SQL dialect. These tests close that gap: a signed
webhook goes through the real API into real Postgres and a real Redis Stream,
and the real worker drains it.

They are skipped unless VALIDATIONOPS_INTEGRATION=1, so a plain
``uv run pytest`` on a laptop without Docker still passes. CI sets the
variable and starts the services. To run them locally:

    docker compose up -d
    uv run alembic upgrade head
    VALIDATIONOPS_INTEGRATION=1 uv run pytest -q -m integration

Each test uses fresh random run ids and delivery ids, so they don't collide
with rows you created by hand. (The fixture does finish any jobs already
waiting in the stream, marking those rows done.)
"""

import hashlib
import hmac
import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from validationops.api.main import app
from validationops.config import settings
from validationops.db.base import SessionLocal
from validationops.db.models import FailureEvent
from validationops.queue.stream import STREAM_KEY
from validationops.worker.main import (
    BLOCK_MS,
    GROUP,
    ensure_group,
    get_worker_redis,
    read_new,
    run_once,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("VALIDATIONOPS_INTEGRATION") != "1",
        reason="needs real Postgres + Redis; set VALIDATIONOPS_INTEGRATION=1",
    ),
]

api = TestClient(app)


@pytest.fixture()
def r():
    """A real Redis client with the group in place and no jobs waiting."""
    client = get_worker_redis()
    ensure_group(client)
    # Start each test from an empty backlog: finish anything already queued.
    run_once(client, SessionLocal, "it-drain", block_ms=None, min_idle_ms=0)
    return client


def _new_run_id() -> int:
    return uuid.uuid4().int % 10**12


def _send_failure(run_id: int, delivery: str | None = None) -> str:
    """POST a signed failed workflow_run to the real API; return the delivery id."""
    delivery = delivery or f"it-{uuid.uuid4()}"
    body = json.dumps(
        {
            "action": "completed",
            "workflow_run": {
                "id": run_id,
                "run_attempt": 1,
                "name": "CI",
                "head_sha": "deadbeef",
                "head_branch": "main",
                "conclusion": "failure",
            },
            "repository": {"full_name": "acme/widgets"},
        }
    ).encode()
    digest = hmac.new(settings.github_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    response = api.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": f"sha256={digest}",
            "X-GitHub-Event": "workflow_run",
            "X-GitHub-Delivery": delivery,
        },
    )
    assert response.status_code == 202
    return delivery


def _row(run_id: int) -> FailureEvent | None:
    with SessionLocal() as db:
        return db.scalar(select(FailureEvent).where(FailureEvent.run_id == run_id))


def _pending(r) -> int:
    return r.xpending(STREAM_KEY, GROUP)["pending"]


def test_webhook_to_worker_end_to_end(r) -> None:
    run_id = _new_run_id()
    _send_failure(run_id)
    assert _row(run_id).status == "queued"  # stored in real Postgres

    assert run_once(r, SessionLocal, "it-worker", block_ms=None) == 1

    assert _row(run_id).status == "done"
    assert _pending(r) == 0


def test_redelivery_is_queued_once(r) -> None:
    run_id = _new_run_id()
    before = r.xlen(STREAM_KEY)

    delivery = _send_failure(run_id)
    _send_failure(run_id, delivery)  # GitHub retries the same delivery

    assert r.xlen(STREAM_KEY) == before + 1


def test_crashed_worker_job_is_reclaimed(r) -> None:
    run_id = _new_run_id()
    _send_failure(run_id)

    # A worker takes the job and dies before acknowledging it.
    r.xreadgroup(GROUP, "it-crashed", {STREAM_KEY: ">"}, count=10)
    assert _pending(r) == 1

    assert run_once(r, SessionLocal, "it-rescue", block_ms=None, min_idle_ms=0) == 1
    assert _row(run_id).status == "done"
    assert _pending(r) == 0


def test_idle_blocking_read_does_not_time_out(r) -> None:
    """Regression test for the Step 6 bug, on a real socket.

    With redis-py's default 5 s socket timeout, this empty 5 s blocking read
    raised TimeoutError. It must now simply return no jobs.
    """
    assert read_new(r, "it-idle", BLOCK_MS) == []
