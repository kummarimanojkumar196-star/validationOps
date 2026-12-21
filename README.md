# ValidationOps

[![CI](https://github.com/kummarimanojkumar196-star/validationOps/actions/workflows/ci.yml/badge.svg)](https://github.com/kummarimanojkumar196-star/validationOps/actions/workflows/ci.yml)

Agentic triage for CI test failures: fetch logs, classify each failure (real bug / flaky test / infra or bench issue), point to the likely culprit commit, rerun flaky jobs, and ask a human before filing defects.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12 (pinned in `.python-version`).

```bash
uv sync                                                 # create .venv with all dependencies
uv run pytest -v                                        # run the tests
uv run uvicorn validationops.api.main:app --reload      # start the API on http://localhost:8000
curl localhost:8000/health                              # -> {"status":"ok"}
```

Interactive API docs: http://localhost:8000/docs

## Local infrastructure (Step 2)

```bash
cp .env.example .env                 # first time only
docker compose up -d                 # start Postgres and Redis
uv run uvicorn validationops.api.main:app --reload
curl localhost:8000/health           # -> {"status":"ok","db":"ok","redis":"ok"}

docker compose stop redis            # take Redis down
curl -i localhost:8000/health        # -> 503, redis "down"
docker compose up -d                 # bring it back
```

## Database migrations (Step 3)

```bash
docker compose up -d                 # Postgres must be running
uv run alembic upgrade head          # create the tables
uv run alembic current               # show the applied revision

# inspect the tables:
docker compose exec postgres psql -U validationops -c "\dt"
docker compose exec postgres psql -U validationops -c "\d failure_events"
```

## Signed webhook (Step 4)

`POST /webhooks/github` accepts a GitHub webhook only when its
`X-Hub-Signature-256` header matches an HMAC-SHA256 of the raw body, computed
with `GITHUB_WEBHOOK_SECRET`. Valid → `202 Accepted`; missing or wrong → `401`.

```bash
# valid signature -> 202
SECRET=dev-secret-change-me
BODY='{"action":"completed"}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $2}')"
curl -i -X POST localhost:8000/webhooks/github \
  -H "X-Hub-Signature-256: $SIG" -H "Content-Type: application/json" -d "$BODY"

# missing/wrong signature -> 401
curl -i -X POST localhost:8000/webhooks/github -d "$BODY"
```

## Store, dedupe, queue (Step 5)

A trusted webhook is now persisted and queued, all within the fast 202 path:

1. The raw delivery is stored in `webhook_deliveries` (audit trail), keyed by
   GitHub's `X-GitHub-Delivery` id so a redelivery is ignored.
2. A finished, failed `workflow_run` is normalized (via
   `validationops.ingest.normalize`) into a `failure_events` row, keyed by
   `(repo, run_id, run_attempt)` so the same run is never queued twice. A
   success or a non-`workflow_run` event is stored for audit but creates no row.
3. The new failure's id is appended (`XADD`) to the Redis Stream
   `validationops:failure_events` for the worker to pick up (Step 6).

All slow triage work happens in that worker, never in the request.

## The worker (Step 6)

The worker drains the stream. Run it next to the API:

```bash
uv run python -m validationops.worker
```

It joins the Redis consumer group `triage-workers` and loops:

1. **Reclaim** jobs another worker read but never acknowledged for 60 s
   (that worker crashed mid-job), using `XAUTOCLAIM`.
2. **Read** new jobs with `XREADGROUP` (blocks up to 5 s when idle).
3. **Process** each job, then **acknowledge** it with `XACK`. A job whose
   processing raises is left unacknowledged, so it is retried later.

Processing is a placeholder for now: it marks the `failure_events` row `done`.
Each job carries a **correlation id** (GitHub's `X-GitHub-Delivery`), logged by
both the API and the worker, so one failure can be traced end to end:

```
queued failure_event_id=1 correlation_id=d1          <- API
processing failure_event_id=1 ... correlation_id=d1  <- worker
acked job 1765...-0 correlation_id=d1                <- worker
```

Inspect the group with
`docker compose exec redis redis-cli XPENDING validationops:failure_events triage-workers`.

## CI (Step 7)

`.github/workflows/ci.yml` runs on every push to `main` and every pull request,
as two parallel jobs:

- **lint-and-test**: `ruff check`, `ruff format --check`, and the unit tests.
  No services; the unit tests use in-memory fakes.
- **integration**: GitHub starts real Postgres 16 and Redis 7 containers, then
  the job runs `alembic upgrade head`, `alembic check` (fails if the models and
  the migrations disagree), and the tests marked `integration`.

The integration tests skip unless `VALIDATIONOPS_INTEGRATION=1`, so plain
`uv run pytest` works without Docker. To run them locally:

```bash
docker compose up -d
uv run alembic upgrade head
VALIDATIONOPS_INTEGRATION=1 uv run pytest -q -m integration
```
