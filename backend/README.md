# App-mobile — Backend

FastAPI + SQLAlchemy 2.x + SQLite + Alembic.

- Step 1: foundation (jobs, applications, emails models; jobs/applications REST API).
- Step 2: job discovery and collection engine (provider connectors, deduplication, collection history, scheduler).

## Structure

```
backend/
  app/
    core/          config (settings), database (engine/session), exceptions
    models/        SQLAlchemy models: Job, Email, Application, CollectionRun (+ enums)
    schemas/       Pydantic v2 create / update / read schemas
    connectors/    provider connectors: base contract, Remotive, LinkedIn/Indeed placeholders, registry
    api/routes/    health, jobs, applications, discovery (sources + collection runs)
    services/      business logic (no HTTP concerns), incl. discovery_service
    scheduler.py   optional in-process automatic collection (APScheduler)
    main.py        app factory
  alembic/         migrations (0001 initial, 0002 nullable job source_url, 0003 collection runs + job provider identity)
  tests/           pytest suite (isolated in-memory SQLite)
  data/            SQLite file location (git-ignored)
```

## Installation

Requires Python 3.11+. From the `backend/` directory:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # then adjust if needed
alembic upgrade head             # creates data/app.db
```

## Configuration

Environment variables (or `.env`, which is git-ignored — never commit it):

| Variable | Default | Description |
|---|---|---|
| `APP_NAME` | `App-mobile API` | API title |
| `APP_VERSION` | `0.1.0` | API version |
| `DEBUG` | `false` | Debug mode / SQL echo |
| `DATABASE_URL` | `sqlite:///./data/app.db` | SQLAlchemy URL (relative to the working directory) |
| `API_PREFIX` | `/api/v1` | Prefix of the REST routes |
| `CORS_ORIGINS` | *(empty)* | Comma-separated list or JSON array of allowed origins |
| `HTTP_TIMEOUT_SECONDS` | `15` | Timeout of every outbound provider request |
| `HTTP_MAX_RETRIES` | `2` | Retries after the first attempt (timeouts, network errors, HTTP 5xx only) |
| `HTTP_BACKOFF_BASE_SECONDS` / `HTTP_BACKOFF_MAX_SECONDS` | `20` / `60` | Exponential backoff: 20 s, 40 s, ... capped at the max |
| `REMOTIVE_ENABLED` | `true` | Turn the Remotive connector off |
| `REMOTIVE_BASE_URL` | `https://remotive.com/api/remote-jobs` | Official endpoint |
| `REMOTIVE_MIN_REQUEST_INTERVAL_SECONDS` | `30` | Local safeguard: minimum gap between two Remotive requests |
| `COLLECTION_MAX_JOBS_PER_RUN` | `500` | Cap on jobs fetched per provider per run |
| `COLLECTION_STALE_AFTER_MINUTES` | `30` | A `pending`/`running` run older than this no longer blocks new runs (crash recovery) |
| `SCHEDULER_ENABLED` | `false` | Enable automatic collection |
| `COLLECTION_INTERVAL_MINUTES` | `360` | Interval between automatic collections (minimum 60) |

## Run

```bash
uvicorn app.main:app --reload
```

Interactive docs: http://localhost:8000/docs

## API

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Health check |
| POST | `/api/v1/jobs` | Create a job (409 if `source_url` already exists) |
| GET | `/api/v1/jobs` | List jobs. Filters: `status`, `source`, `min_score` (0-100), `is_favorite`, `search` (title/company/location/description), `skip`, `limit` (1-200, default 50) |
| GET | `/api/v1/jobs/{id}` | Get a job |
| PATCH | `/api/v1/jobs/{id}` | Partial update |
| DELETE | `/api/v1/jobs/{id}` | Delete a job (its applications are deleted too) |
| POST | `/api/v1/applications` | Create an application for an existing job (404 if the job is unknown) |
| GET | `/api/v1/applications` | List. Filters: `status`, `job_id`, `skip`, `limit` |
| GET | `/api/v1/applications/{id}` | Get an application |
| PATCH | `/api/v1/applications/{id}` | Partial update |
| GET | `/api/v1/sources` | Providers with `available`, `configured`, `reason`, `capabilities` |
| POST | `/api/v1/collection/runs` | Start a manual collection (**202**, returns the run with status `pending`). Body (all optional): `sources` (list), `query` (max 100 chars), `limit` (1-5000). 422 for unknown/unavailable sources, 409 if a run is already in progress |
| GET | `/api/v1/collection/runs` | Collection history, newest first. Filters: `status`, `skip`, `limit` |
| GET | `/api/v1/collection/runs/{run_id}` | Run details and statistics |

Allowed values:
- Job `status`: `new, reviewed, applied, interview, offer, rejected, archived`
- Job `employment_type`: `full_time, part_time, contract, freelance, internship, temporary, other`
- Application `status`: `draft, ready, applied, interview, offer, rejected, withdrawn`
- Email `status` (model only for now): `unread, read, processed, archived`
- Collection run `status`: `pending, running, completed, failed, partial`

Notes: `score` must be 0-100; `source_url` is optional (manual jobs), must be an http(s) URL when provided, and is unique when provided (any number of jobs may have no URL; `null` or a blank string clears it); `cv_pdf_path` must end in `.pdf` and contain no `..`. When an application's status becomes `applied` and `applied_at` is empty, it is set to the current UTC time. Datetimes are always UTC: input must carry a timezone (naive values are rejected with 422) and is normalised to UTC; output is ISO 8601 with a UTC designator (e.g. `2026-01-01T10:00:00Z`). The `UTCDateTime` column type (`app/models/types.py`) keeps this guarantee on SQLite, which does not store timezones. Errors: 404 not found, 409 duplicate URL, 422 validation.

## Job discovery and collection

### Provider architecture

Each provider is a `JobConnector` (`app/connectors/base.py`) exposing `source_name`, `status()`,
`async fetch_jobs(query, limit)` (raw records) and `normalize_job(raw)` (-> `NormalizedJob`).
Connectors never touch the database: `services/discovery_service.py` selects the active
providers, normalises and validates records, deduplicates, persists, and records statistics.
To add an authorised provider, implement `JobConnector` and register it in
`connectors/registry.py::build_registry`.

### Remotive (operational)

Uses Remotive's public API, `GET https://remotive.com/api/remote-jobs`
([documentation](https://github.com/remotive-com/remote-jobs-api)). Only the documented `search`
and `limit` parameters are sent, in **one request per collection**. Mapped fields: `id` -> `external_id`,
`title`, `company_name` -> `company`, `candidate_required_location` -> `location`,
HTML `description` -> plain text, `job_type` -> `employment_type`, `salary`, `url` -> `source_url`,
`publication_date` -> `published_at`.

Remotive's terms are respected as follows: jobs keep `source="remotive"` and their original Remotive
`source_url` (link back and attribution), they are never re-published to third-party sites, the default
scheduler interval is 6 h (Remotive advises at most 4 collections/day), requests are throttled locally
(30 s minimum gap; Remotive blocks more than 2 requests/minute) and HTTP 429 is never retried.
`publication_date` has no timezone in the API; it is assumed to be UTC. Remotive delays its jobs by 24 h.

Robustness: timeout, bounded exponential-backoff retries (timeouts, network errors, 5xx), validation of the
response structure, and per-record validation (a malformed record is counted as skipped and never aborts
the run). Provider errors are logged without payloads or credentials.

### LinkedIn and Indeed (not available)

Placeholders exist so the architecture is ready, but **they are not active and never return data**:
no official API, authorised partner integration or permitted data feed is configured. Scraping, and any
bypass of authentication, CAPTCHA, paywalls, robots rules or anti-bot protections, is deliberately not
implemented. `GET /api/v1/sources` reports them as `available: false` with the reason; requesting them
explicitly returns 422. They can be activated once an authorised integration exists.

### Deduplication and updates

A job is identified by `(source, external_id)` (unique constraint; manual jobs have a NULL `external_id`).
`source_url` stays nullable and unique. Running a collection twice, or receiving the same job twice, never
creates duplicates. If an offer's URL already belongs to a manually created job it is skipped; a job of the
same provider without `external_id` is adopted instead of duplicated.

For existing jobs only provider-owned fields are refreshed (`title`, `company`, `location`, `description`,
`employment_type`, `salary`, `source_url`, `published_at`) and only when the provider supplies a value.
`status`, `is_favorite`, `score`, `score_reason` and applications are never touched. Edits a user makes to
provider-owned fields can therefore be overwritten by the next collection. New jobs keep the default
`status="new"` and `score=null`.

### Manual collection

`POST /api/v1/collection/runs` creates a `pending` run, answers `202` immediately and executes the collection
in a FastAPI background task. Poll `GET /api/v1/collection/runs/{id}`. Run status: `completed` (every
provider succeeded), `partial` (at least one provider failed, at least one succeeded), `failed` (all failed).
One provider failing never prevents the others from completing; `details` holds per-provider statistics.
Only one run may be live at a time (409 otherwise).

```bash
curl -X POST localhost:8000/api/v1/collection/runs -H 'content-type: application/json' \
     -d '{"sources": ["remotive"], "query": "python", "limit": 50}'
```

### Automatic collection

Set `SCHEDULER_ENABLED=true` (disabled by default). An APScheduler `AsyncIOScheduler` is started in the
FastAPI lifespan without blocking startup, runs every `COLLECTION_INTERVAL_MINUTES` (default 360, minimum 60;
the first run fires after one interval, not at startup), never overlaps itself (`max_instances=1`,
`coalesce=True`) and is shut down with the application. A scheduled run is skipped when a run is already live.

**Limitation:** the scheduler is in-process. With several Uvicorn/Gunicorn workers every worker would start
its own scheduler (one collection per worker per interval; the database guard still prevents concurrent runs).
Enable it in exactly one process, e.g. `SCHEDULER_ENABLED=true uvicorn app.main:app` with a single worker, and
keep it disabled for the other workers. The overlap guard and background tasks are likewise per deployment:
a run interrupted by a crash blocks new runs only until `COLLECTION_STALE_AFTER_MINUTES` has elapsed.

## Migrations

```bash
alembic upgrade head                              # apply
alembic revision --autogenerate -m "describe"     # after changing models
alembic check                                     # models and migrations in sync?
```

## Tests

```bash
pytest
```

Each test uses its own in-memory SQLite database; no `.env` or file database is needed. **No test performs a real
network request**: provider HTTP is served by `httpx.MockTransport`, and an autouse fixture makes any real request fail
the test.
