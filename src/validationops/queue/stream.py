"""Redis Streams: the durable hand-off from webhook to worker.

The webhook must answer GitHub fast (202) and must not do slow triage work
inside the request. So it only appends the new failure's id to a Redis Stream
and returns. A separate worker (Step 6) reads the stream and does the work.

A Stream is an append-only log with ids in arrival order. Unlike a plain
list, entries stay until acknowledged and can be redelivered if a worker
crashes mid-job, which is exactly what we want for "investigate this failure".
"""

import redis

from validationops.config import settings

# Every failure event id goes onto this one stream, in arrival order.
STREAM_KEY = "validationops:failure_events"


def get_redis() -> redis.Redis:
    """Build a Redis client from REDIS_URL (lazy: no connection until used)."""
    return redis.from_url(settings.redis_url)


def enqueue_failure(client: redis.Redis, failure_event_id: int, correlation_id: str) -> bytes:
    """Append one job to the stream; return the stream entry id.

    The job carries the failure's id (the work) and a correlation id (a tag
    that appears in every log line about this job, in the API and the worker,
    so one failure can be traced end to end).
    """
    return client.xadd(
        STREAM_KEY,
        {"failure_event_id": failure_event_id, "correlation_id": correlation_id},
    )


def get_stream() -> redis.Redis:
    """FastAPI dependency: the Redis client the endpoint queues onto.

    Tests override this with a fake so no real Redis is needed.
    """
    return get_redis()
