"""Tests for the worker: consume, acknowledge, recover after a crash.

No real Redis or Postgres. ``fakeredis`` behaves like Redis in memory,
including consumer groups, XACK, XPENDING and XAUTOCLAIM, and an in-memory
SQLite database holds the failure_events rows.
"""

import logging

import fakeredis
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from validationops.db.base import Base
from validationops.db.models import FailureEvent
from validationops.queue.stream import STREAM_KEY, enqueue_failure
from validationops.worker import main as worker
from validationops.worker.main import BLOCK_MS, GROUP, ensure_group, get_worker_redis, run_once


@pytest.fixture()
def r() -> fakeredis.FakeRedis:
    client = fakeredis.FakeRedis(decode_responses=True)
    ensure_group(client)
    return client


@pytest.fixture()
def Session() -> sessionmaker:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _queue_failure(r, Session, run_id: int = 777, correlation_id: str = "d1") -> int:
    """Insert a queued failure row and put its id on the stream, like the webhook does."""
    with Session() as db:
        failure = FailureEvent(
            repo="acme/widgets",
            run_id=run_id,
            run_attempt=1,
            workflow_name="CI",
            head_sha="deadbeef",
            branch="main",
            conclusion="failure",
        )
        db.add(failure)
        db.commit()
        failure_id = failure.id
    enqueue_failure(r, failure_id, correlation_id)
    return failure_id


def _status(Session, failure_id: int) -> str:
    with Session() as db:
        return db.get(FailureEvent, failure_id).status


def _pending(r) -> int:
    return r.xpending(STREAM_KEY, GROUP)["pending"]


def test_ensure_group_is_idempotent(r) -> None:
    ensure_group(r)  # second call: group exists, must not raise
    assert r.xinfo_groups(STREAM_KEY)[0]["name"] == GROUP


def test_job_is_processed_and_acknowledged(r, Session) -> None:
    failure_id = _queue_failure(r, Session)

    handled = run_once(r, Session, "worker-a", block_ms=None)

    assert handled == 1
    assert _status(Session, failure_id) == "done"
    assert _pending(r) == 0  # acked: nothing left waiting


def test_each_job_goes_to_one_worker_only(r, Session) -> None:
    _queue_failure(r, Session)

    assert run_once(r, Session, "worker-a", block_ms=None) == 1
    assert run_once(r, Session, "worker-b", block_ms=None) == 0  # already taken


def test_crashed_worker_job_is_reclaimed(r, Session) -> None:
    failure_id = _queue_failure(r, Session)

    # Worker A reads the job, then "crashes" before processing or acking it.
    r.xreadgroup(GROUP, "worker-a", {STREAM_KEY: ">"}, count=10)
    assert _pending(r) == 1

    # Worker B reclaims anything idle (0 ms here, 60 s in production).
    handled = run_once(r, Session, "worker-b", block_ms=None, min_idle_ms=0)

    assert handled == 1
    assert _status(Session, failure_id) == "done"
    assert _pending(r) == 0


def test_fresh_pending_job_is_not_stolen(r, Session) -> None:
    _queue_failure(r, Session)
    r.xreadgroup(GROUP, "worker-a", {STREAM_KEY: ">"}, count=10)

    # Worker A may still be busy: with the default 60 s idle limit, B leaves it.
    assert run_once(r, Session, "worker-b", block_ms=None) == 0
    assert _pending(r) == 1


def test_failed_processing_leaves_job_pending(r, Session, monkeypatch) -> None:
    failure_id = _queue_failure(r, Session)

    def boom(*args, **kwargs):
        raise RuntimeError("log download failed")

    monkeypatch.setattr(worker, "process_failure", boom)

    assert run_once(r, Session, "worker-a", block_ms=None) == 0
    assert _status(Session, failure_id) == "queued"  # untouched
    assert _pending(r) == 1  # not acked, so it will be retried


def test_missing_row_is_acknowledged(r, Session) -> None:
    enqueue_failure(r, 999, "d-missing")  # no such failure_events row

    assert run_once(r, Session, "worker-a", block_ms=None) == 1
    assert _pending(r) == 0  # acked, so it can't loop forever


def test_correlation_id_appears_in_worker_logs(r, Session, caplog) -> None:
    _queue_failure(r, Session, correlation_id="abc-123")

    with caplog.at_level(logging.INFO, logger="validationops.worker"):
        run_once(r, Session, "worker-a", block_ms=None)

    assert "correlation_id=abc-123" in caplog.text


def test_socket_timeout_outlasts_blocking_read() -> None:
    """An idle blocking read must end before the socket gives up on it.

    redis-py's default socket timeout (5 s) equals BLOCK_MS, which crashed the
    worker on an empty queue during a real-Redis run. Building the client
    connects to nothing, so this needs no server.
    """
    timeout = get_worker_redis().connection_pool.connection_kwargs["socket_timeout"]
    assert timeout > BLOCK_MS / 1000
