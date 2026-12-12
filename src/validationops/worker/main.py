"""The worker: read jobs from the Redis Stream, process them, acknowledge them.

The webhook (Step 5) is the *producer*: it appends ``failure_event_id`` to the
stream. This module is the *consumer*. It joins a **consumer group**, so that
when several workers run, Redis hands each job to exactly one of them.

The loop, once per pass:

1. **Reclaim** jobs another worker took but never acknowledged (it crashed
   mid-job). ``XAUTOCLAIM`` moves any job that has sat unacknowledged for
   longer than ``min_idle_ms`` over to this worker.
2. **Read** new jobs with ``XREADGROUP`` (``">"`` means "never delivered to
   anyone in this group").
3. For each job: **process** it, then **acknowledge** it with ``XACK``. Only an
   acknowledged job leaves the group's pending list. If processing raises, we
   do *not* acknowledge, so the job stays pending and is reclaimed later.

For now "processing" is a placeholder: load the row and mark it ``done``. The
real triage (fetch logs, classify, find the culprit commit) arrives in later
phases and slots into :func:`process_failure`.
"""

import logging
import os
import socket
import time
from collections.abc import Callable

import redis
from sqlalchemy.orm import Session

from validationops.config import settings
from validationops.db.base import SessionLocal
from validationops.db.models import FailureEvent
from validationops.queue.stream import STREAM_KEY

logger = logging.getLogger("validationops.worker")

# All triage workers share one group; Redis tracks delivery per group.
GROUP = "triage-workers"

# A job unacknowledged for this long is assumed abandoned by a crashed worker.
DEFAULT_MIN_IDLE_MS = 60_000

# How many jobs to take per read or reclaim.
BATCH = 10

# How long one XREADGROUP waits for a new job before returning empty.
BLOCK_MS = 5_000


def get_worker_redis() -> redis.Redis:
    """Redis client for the worker. ``decode_responses`` gives us str, not bytes.

    The socket timeout must be *longer* than the blocking read: redis-py's
    default is 5 s, the same as BLOCK_MS, so an idle wait would time out and
    crash the worker. We allow the block time plus 5 s of slack.
    """
    return redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=BLOCK_MS / 1000 + 5,
    )


def consumer_name() -> str:
    """A name unique to this worker process, e.g. ``laptop-4242``."""
    return f"{socket.gethostname()}-{os.getpid()}"


def ensure_group(client: redis.Redis) -> None:
    """Create the consumer group (and the stream) if they don't exist yet.

    ``id="0"`` means the group starts from the very first entry, so jobs queued
    before any worker ever ran are not skipped. Calling this twice is safe.
    """
    try:
        client.xgroup_create(STREAM_KEY, GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):  # BUSYGROUP = "group already exists"
            raise


def process_failure(db: Session, failure_event_id: int, correlation_id: str) -> None:
    """Do the work for one failure. Placeholder: mark the row ``done``."""
    failure = db.get(FailureEvent, failure_event_id)
    if failure is None:
        # Nothing to do; the job is still acknowledged so it doesn't loop forever.
        logger.warning(
            "failure_event_id=%s not found correlation_id=%s", failure_event_id, correlation_id
        )
        return

    logger.info(
        "processing failure_event_id=%s repo=%s run_id=%s correlation_id=%s",
        failure.id,
        failure.repo,
        failure.run_id,
        correlation_id,
    )
    failure.status = "done"
    db.commit()


def handle_entry(
    client: redis.Redis,
    session_factory: Callable[[], Session],
    entry_id: str,
    fields: dict,
) -> bool:
    """Process one stream entry and acknowledge it. Return True if acknowledged."""
    correlation_id = fields.get("correlation_id", "-")
    try:
        failure_event_id = int(fields["failure_event_id"])
        with session_factory() as db:
            process_failure(db, failure_event_id, correlation_id)
    except Exception:
        # Leave it pending: XAUTOCLAIM will hand it to a worker again later.
        logger.exception("job %s failed correlation_id=%s", entry_id, correlation_id)
        return False

    client.xack(STREAM_KEY, GROUP, entry_id)
    logger.info("acked job %s correlation_id=%s", entry_id, correlation_id)
    return True


def reclaim_stale(client: redis.Redis, consumer: str, min_idle_ms: int) -> list:
    """Take over jobs that another worker read but never acknowledged."""
    # Returns [next_start_id, [(entry_id, fields), ...], [deleted_ids]].
    _next, entries, *_ = client.xautoclaim(
        STREAM_KEY, GROUP, consumer, min_idle_time=min_idle_ms, start_id="0-0", count=BATCH
    )
    return entries


def read_new(client: redis.Redis, consumer: str, block_ms: int | None) -> list:
    """Read jobs never delivered to anyone in the group. Blocks up to block_ms."""
    reply = client.xreadgroup(GROUP, consumer, {STREAM_KEY: ">"}, count=BATCH, block=block_ms)
    # reply looks like [[stream_key, [(entry_id, fields), ...]]], or [] when idle.
    return reply[0][1] if reply else []


def run_once(
    client: redis.Redis,
    session_factory: Callable[[], Session],
    consumer: str,
    *,
    block_ms: int | None = BLOCK_MS,
    min_idle_ms: int = DEFAULT_MIN_IDLE_MS,
) -> int:
    """One pass of the loop: reclaim stale jobs, read new ones, handle all.

    Returns how many jobs were acknowledged in this pass.
    """
    entries = reclaim_stale(client, consumer, min_idle_ms) + read_new(client, consumer, block_ms)
    return sum(handle_entry(client, session_factory, eid, fields) for eid, fields in entries)


def main() -> None:
    """Start the worker loop. Stop it with Ctrl+C."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = get_worker_redis()
    ensure_group(client)
    consumer = consumer_name()
    logger.info("worker %s listening on %s (group %s)", consumer, STREAM_KEY, GROUP)
    try:
        while True:
            try:
                run_once(client, SessionLocal, consumer)
            except (redis.ConnectionError, redis.TimeoutError):
                # Redis restarted or the network blipped: wait, then carry on.
                # Unacked jobs are safe in the pending list and get reclaimed.
                logger.warning("lost connection to Redis, retrying in 2 s")
                time.sleep(2)
    except KeyboardInterrupt:
        logger.info("worker %s stopped", consumer)
