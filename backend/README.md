# App-mobile — Backend

FastAPI + SQLAlchemy 2.x + SQLite + Alembic. Step 1: foundation (jobs, applications, emails models; jobs/applications REST API).

## Structure

```
backend/
  app/
    core/          config (settings), database (engine/session), exceptions
    models/        SQLAlchemy models: Job, Email, Application (+ enums)
    schemas/       Pydantic v2 create / update / read schemas
    api/routes/    health, jobs, applications
    services/      business logic (no HTTP concerns)
    main.py        app factory
  alembic/         migrations (0001 initial schema, 0002 nullable job source_url)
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

Allowed values:
- Job `status`: `new, reviewed, applied, interview, offer, rejected, archived`
- Job `employment_type`: `full_time, part_time, contract, freelance, internship, temporary, other`
- Application `status`: `draft, ready, applied, interview, offer, rejected, withdrawn`
- Email `status` (model only for now): `unread, read, processed, archived`

Notes: `score` must be 0-100; `source_url` is optional (manual jobs), must be an http(s) URL when provided, and is unique when provided (any number of jobs may have no URL; `null` or a blank string clears it); `cv_pdf_path` must end in `.pdf` and contain no `..`. When an application's status becomes `applied` and `applied_at` is empty, it is set to the current UTC time. Datetimes are always UTC: input must carry a timezone (naive values are rejected with 422) and is normalised to UTC; output is ISO 8601 with a UTC designator (e.g. `2026-01-01T10:00:00Z`). The `UTCDateTime` column type (`app/models/types.py`) keeps this guarantee on SQLite, which does not store timezones. Errors: 404 not found, 409 duplicate URL, 422 validation.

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

Each test uses its own in-memory SQLite database; no `.env` or file database is needed.
