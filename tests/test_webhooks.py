"""Tests for the GitHub webhook endpoint: signature, store, dedupe, queue.

No real Postgres, Redis or network. We override the two FastAPI dependencies:
``get_db`` points at an in-memory SQLite database, and ``get_stream`` points at
a fake that just records what would be queued. That lets us assert the real
behaviour (rows written, duplicates ignored, ids enqueued) at full speed.
"""

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from validationops.api.main import app
from validationops.config import settings
from validationops.db.base import Base, get_db
from validationops.db.models import FailureEvent, WebhookDelivery
from validationops.queue.stream import get_stream

client = TestClient(app)


class FakeStream:
    """Stand-in for a Redis client: remembers every xadd instead of sending it."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, dict]] = []

    def xadd(self, key: str, fields: dict) -> bytes:
        self.entries.append((key, fields))
        return f"{len(self.entries)}-0".encode()


class Wiring:
    """What a test needs to assert on: a session factory and the fake stream."""

    def __init__(self, Session: sessionmaker, stream: FakeStream) -> None:
        self.Session = Session
        self.stream = stream


@pytest.fixture(autouse=True)
def wiring() -> Wiring:
    """Point the endpoint's db + stream at in-memory fakes for every test."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,  # one shared in-memory connection
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, expire_on_commit=False)
    fake = FakeStream()

    def _get_db():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_stream] = lambda: fake
    yield Wiring(TestSession, fake)
    app.dependency_overrides.clear()


FAILED_RUN = {
    "action": "completed",
    "workflow_run": {
        "id": 777,
        "run_attempt": 1,
        "name": "CI",
        "head_sha": "deadbeef",
        "head_branch": "main",
        "conclusion": "failure",
    },
    "repository": {"full_name": "acme/widgets"},
}


def _body(payload: dict) -> bytes:
    return json.dumps(payload).encode()


def _sign(body: bytes) -> str:
    digest = hmac.new(settings.github_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _post(body: bytes, *, delivery: str, event: str = "workflow_run", signature: str | None = None):
    headers = {"X-GitHub-Delivery": delivery, "X-GitHub-Event": event}
    headers["X-Hub-Signature-256"] = signature if signature is not None else _sign(body)
    return client.post("/webhooks/github", content=body, headers=headers)


# --- Signature gate (unchanged behaviour) ---------------------------------


def test_bad_signature_rejected() -> None:
    response = _post(_body(FAILED_RUN), delivery="d1", signature="sha256=deadbeef")
    assert response.status_code == 401


def test_missing_signature_rejected() -> None:
    response = client.post("/webhooks/github", content=_body(FAILED_RUN))
    assert response.status_code == 401


def test_tampered_body_rejected() -> None:
    good = _body(FAILED_RUN)
    response = _post(_body({"action": "tampered"}), delivery="d1", signature=_sign(good))
    assert response.status_code == 401


# --- Store, normalize, queue ----------------------------------------------


def test_failed_run_is_stored_and_queued(wiring: Wiring) -> None:
    body = _body(FAILED_RUN)
    response = _post(body, delivery="d1")
    assert response.status_code == 202

    with wiring.Session() as s:
        assert s.scalar(select(WebhookDelivery).where(WebhookDelivery.delivery_id == "d1"))
        failure = s.scalar(select(FailureEvent))
        assert failure.repo == "acme/widgets"
        assert failure.run_id == 777
        assert failure.status == "queued"

    # Exactly one id queued for the worker.
    assert len(wiring.stream.entries) == 1
    key, fields = wiring.stream.entries[0]
    assert key == "validationops:failure_events"
    # The job carries the id plus a correlation id (GitHub's delivery id).
    assert fields == {"failure_event_id": failure.id, "correlation_id": "d1"}


def test_redelivery_same_delivery_id_is_ignored(wiring: Wiring) -> None:
    body = _body(FAILED_RUN)
    assert _post(body, delivery="d1").status_code == 202
    assert _post(body, delivery="d1").status_code == 202  # GitHub retried

    with wiring.Session() as s:
        assert len(s.scalars(select(WebhookDelivery)).all()) == 1
        assert len(s.scalars(select(FailureEvent)).all()) == 1
    assert len(wiring.stream.entries) == 1  # not queued twice


def test_same_run_under_new_delivery_id_not_queued_twice(wiring: Wiring) -> None:
    body = _body(FAILED_RUN)
    assert _post(body, delivery="d1").status_code == 202
    assert _post(body, delivery="d2").status_code == 202  # new delivery, same run

    with wiring.Session() as s:
        assert len(s.scalars(select(WebhookDelivery)).all()) == 2  # both audited
        assert len(s.scalars(select(FailureEvent)).all()) == 1  # deduped by run
    assert len(wiring.stream.entries) == 1


def test_successful_run_is_stored_but_not_queued(wiring: Wiring) -> None:
    run = {**FAILED_RUN["workflow_run"], "conclusion": "success"}
    payload = {**FAILED_RUN, "workflow_run": run}
    assert _post(_body(payload), delivery="d1").status_code == 202

    with wiring.Session() as s:
        assert len(s.scalars(select(WebhookDelivery)).all()) == 1  # audited
        assert len(s.scalars(select(FailureEvent)).all()) == 0  # no work
    assert wiring.stream.entries == []


def test_non_workflow_event_is_stored_but_not_queued(wiring: Wiring) -> None:
    assert _post(_body({"zen": "hi"}), delivery="d1", event="ping").status_code == 202

    with wiring.Session() as s:
        assert len(s.scalars(select(WebhookDelivery)).all()) == 1
        assert len(s.scalars(select(FailureEvent)).all()) == 0
    assert wiring.stream.entries == []
