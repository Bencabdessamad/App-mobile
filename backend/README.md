# App-mobile — Backend

FastAPI + SQLAlchemy 2.x + SQLite + Alembic.

- Step 1: foundation (jobs, applications, emails models; jobs/applications REST API).
- Step 2: job discovery and collection engine (provider connectors, deduplication, collection history, scheduler).
- Step 3: AI job matching and scoring engine (profile loader, hybrid deterministic + AI scoring, Anthropic / OpenAI / Groq).

## Structure

```
backend/
  app/
    core/          config (settings), database (engine/session), exceptions
    models/        SQLAlchemy models: Job, Email, Application, CollectionRun (+ enums)
    schemas/       Pydantic v2 create / update / read schemas
    profile/       master_cv.json loader: validation, normalisation, caching
    matching/      skill vocabulary, job-posting analysis, deterministic scoring engine, weights
    ai/            AI provider interface (Anthropic, OpenAI, Groq), structured analysis + grounding
    connectors/    provider connectors: base contract, Remotive, LinkedIn/Indeed placeholders, registry
    api/routes/    health, jobs, applications, discovery (sources + collection runs), scoring, profile
    services/      business logic (no HTTP concerns): discovery_service, scoring_service
    scheduler.py   optional in-process automatic collection (APScheduler)
    main.py        app factory
  alembic/         migrations (0001 initial, 0002 nullable job source_url, 0003 collection runs + job provider identity, 0004 job scoring metadata)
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
| `DEBUG` | `false` | Debug mode / SQL echo. **Also the only mode that serves `/docs`, `/redoc` and `/openapi.json`** |
| `API_ACCESS_TOKEN` | *(empty)* | **Secret.** The single personal API token (min. 32 characters). Without it every private route answers 503 (fail closed). See [Security](#security) |
| `GMAIL_ENABLED` | `false` | Gmail connection (J2: OAuth only; requires the API token, the encryption key and the OAuth client below when `true`) |
| `GMAIL_TOKEN_ENCRYPTION_KEY` | *(empty)* | **Secret.** AES-256 key (base64 of 32 bytes) encrypting the Gmail refresh token at rest. Generate: `python -m app.gmail.crypto` |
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
| `MASTER_CV_PATH` | `data/master_cv.json` | Candidate profile file |
| `AI_PROVIDER` | `none` | `none`, `anthropic`, `openai` or `groq` |
| `AI_MODEL` | *(empty)* | Model identifier of the chosen provider (no default on purpose) |
| `AI_API_KEY` | *(empty)* | Provider API key. **Secret**: only in your private `.env` |
| `AI_TIMEOUT_SECONDS` | `30` | Timeout of each AI HTTP request |
| `AI_BASE_URL` | *(empty)* | Optional full endpoint override (gateway/proxy); must be `https://` (or localhost) |
| `AI_MAX_RETRIES` | `1` | Retries on timeout / network error / HTTP 429 / 5xx (not on 4xx) |
| `SCORING_BATCH_MAX_JOBS` | `50` | Hard cap of jobs per batch call |
| `SCORING_BATCH_TIME_BUDGET_SECONDS` | `90` | After this, remaining batch jobs are `deferred` |
| `SCORING_AI_CONCURRENCY` | `3` | Parallel AI calls inside a batch |
| `SCORING_AI_RETRY_MINUTES` | `60` | Wait before retrying a job whose last AI attempt failed |
| `SCHEDULER_ENABLED` | `false` | Enable automatic collection |
| `COLLECTION_INTERVAL_MINUTES` | `360` | Interval between automatic collections (minimum 60) |

## Run

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Bind to `127.0.0.1` (never `0.0.0.0`) and expose the port to your phone only through Tailscale: see [Security](#security).
Interactive docs (`/docs`, `/redoc`, `/openapi.json`) exist **only with `DEBUG=true`**; send the token with
the "Authorize" button or `Authorization: Bearer <token>`.

## API

Every `/api/v1/*` route requires `Authorization: Bearer <API_ACCESS_TOKEN>` (401 otherwise). `/health` is public and
returns only `{"status": "ok"}`.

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
| GET | `/api/v1/profile` | Normalised candidate profile (contact details are never returned) |
| POST | `/api/v1/scoring/jobs/{job_id}` | Score one job (`?force=true` to recompute). Fresh scores are returned without recomputation |
| POST | `/api/v1/scoring/batch` | Bounded batch. Body (optional): `job_ids` (max 100), `limit` (1-100, default 25), `force` |
| GET | `/api/v1/scoring/jobs/{job_id}` | Stored scoring + `is_stale` / `stale_reasons` |
| GET | `/api/v1/scoring/stats` | Counts, averages, distribution, providers, AI/profile status |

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

## AI job matching and scoring

### Profile (`data/master_cv.json`)

The single source of truth about the candidate (also used later for CV generation). It was recovered from Git
history (commit `74d7be5`) without rewriting anything. Structure (`app/profile/models.py` validates it; unknown
keys are ignored):

```jsonc
{
  "profile": { "full_name": "...", "title": "...", "location": "Rabat, Maroc",
               "work_preferences": "free text, e.g. 'hybride Maroc ou full remote international'",
               "email": "...", "phone": "...", "links": {},
               "preferences": {            // OPTIONAL explicit preferences (never guessed when absent)
                 "work_modes": ["remote", "hybrid", "onsite"], "remote_scope": "international",
                 "employment_types": ["full_time"], "min_salary_usd_year": 60000 } },
  "skills":      [ { "category": "...", "items": [ { "name": "Spring Boot 3.3", "tags": [] } ] } ],   // >= 1 category
  "experiences": [ { "company": "...", "role": "...", "start_date": "YYYY-MM", "end_date": "YYYY-MM | null",
                     "technologies": ["Java 21"], "achievements": [ { "text": "...", "tags": [] } ] } ],  // >= 1
  "education":   [ { "institution": "...", "degree": "...", "start_date": "YYYY", "end_date": "YYYY" } ],
  "languages":   [ { "name": "...", "level": "..." } ]
}
```

The loader validates the structure (clear errors: file missing -> 404, invalid -> 503 on the API), normalises
skills (`Spring Boot 3.3` -> `spring boot`, `Spring Data JPA/Hibernate` -> two skills, `Android (Java)` -> `android`
+ `java`, aliases such as `Azure AD` -> `microsoft entra id`), computes total experience (overlapping periods
counted once; internships included), extracts education levels and work preferences, and caches the result
(reloaded when the file changes). Only the explicit `technologies` of an experience count as evidence of skills:
free-text achievements are *not* mined (they may describe systems that were migrated or coordinated, not skills
practised).

### Scoring methodology

Score 0-100 = weighted average of six dimensions (weights are configurable in `app/matching/weights.py`):

| Dimension | Points | How it is judged |
|---|---|---|
| Skills & technologies | 30 | Required skills (80 %) vs preferred skills (20 %). A required skill is *matched* only if the profile has it (or implies it, e.g. Spring Security -> Spring); a missing one covered by a same-family skill (e.g. SQL Server vs PostgreSQL) is *transferable* and earns only 25 % and is never counted as mastered (Angular, Svelte and Flutter accept no transfer). "A or B or C" is one requirement: a single match is enough. Each skill counts once |
| Experience | 20 | Years required by the posting (or implied by "senior"/"lead") vs years of experience in the job's *core* skills: only experiences that really list the skill (technologies or allow-listed CV tags) count, overlaps once, generic skills (SQL, REST, Git...) excluded, internship-only months at 50 %. When no specialised skill can anchor the figure, total professional years are used and confidence is lowered |
| Role & responsibilities | 20 | Role families of the job (backend, mobile, integration, BPM, AI/ML, identity, DevOps...) vs families evidenced by the profile; a bare "engineer/developer" title takes its family from the core technologies, else is capped at 40 % |
| Education | 10 | Required level (bachelor / master / doctorate...) vs highest completed level |
| Location & remote | 10 | Geography of the offer vs the profile's home area and remote preference; see *Eligibility* below: hybrid Rabat/Salé/Témara 100 %, hybrid in another Moroccan city 85 %, remote worldwide 100 %, a foreign restriction 0 % |
| Employment preferences | 10 | Employment type / minimum salary vs *explicit* profile preferences |

*Required vs preferred:* skills in the title or under "Requirements"-like headings are required; "nice to have",
"preferred", "a plus", "bonus"... make them preferred; company boilerplate ("About us", "Benefits") is ignored.
A dimension the data cannot support (e.g. no education requirement, or the profile states no employment
preferences) is **not evaluated**: its weight is redistributed over the evaluated dimensions instead of being
awarded or refused, and it lowers confidence.

*Confidence* (0-1) = 65 % how informative the posting is (length, recognised specific skills, title, work
mode + place, stated years/education) + 35 % share of evaluable weight, minus penalties when the assessment itself
is shaky (unreliable experience years, generic role); listed in `confidence_factors`. It says how far the evaluation
can be trusted, not how well the job fits: read it together with `eligibility` and `recommendation`. If it is below 0.35, or under 40 points are evaluable, the
posting is `insufficient_information` and **no score is stored** (`score = null`) rather than an invented one.

### Eligibility, core skills and the adjusted score

The result keeps three things apart: `technical_score` (the weighted average above, never destroyed),
`score` (the displayed score, after the rules below) and `eligibility` (`eligible` / `ineligible` / `unknown`,
with `reasons`, `to_verify` and the posting excerpts that decided the work mode). `adjustments` lists every rule
that moved `score`; `warnings` repeats what the user must know before applying.

*Work mode and geography* are read from the whole posting, not only the location field: negations ("No remote
work", "not remote", "on-site only", "remote not available", "pas de télétravail") are never remote; hybrid
("hybrid", "3 days in office") is never also on-site; "5 days in office" is on-site. Residency restrictions
("US residents only", "must be located in the EU", "Remote - Canada") and a remote role whose location field is a
foreign region are **ineligible**; so are on-site/hybrid roles abroad (the profile states hybrid Morocco or
international remote). A foreign work-authorisation requirement ("must be authorized to work in the US", security
clearance, "no visa sponsorship") is **not** assumed either way: it yields `unknown` with a `to_verify` entry, because
the profile documents no such authorisation. Relocation/visa support turns an on-site role abroad into `unknown`.
Moroccan cities (Rabat, Salé, Témara, Casablanca, Tanger, Marrakech...) are compatible with a profile based in Rabat.

*Rules:* `ineligible` -> `weak_match`, displayed score capped at 35. `unknown` -> never `strong_match`, confidence
capped at 0.65. *Core skills* (named in the title, asked with a years requirement or a strength word such as
"strong/advanced/solid", or repeated) must be held by the profile: one missing core skill costs 12 points and blocks
`strong_match`; the skill named in the title, or two or more core skills missing, caps the score at 45 (`weak_match`).
Missing skills always stay listed in `missing_skills` / `skills.missing_core`.

*Evidence from the CV:* a skill is evidenced by an experience's `technologies`, and practice/architecture skills
(agile, microservices, rfid, iot) also by experience/achievement `tags`, traced in `profile.skill_evidence`.
Product names in tags are context, not evidence. Nothing is added by proximity.

### Score interpretation

| Recommendation | Meaning |
|---|---|
| `strong_match` | score >= 75, confidence >= 0.5, >= 60 % of required skills covered, eligibility `eligible`, location fit >= 0.6, no core skill missing |
| `possible_match` | score 50-74 (or >= 75 but not meeting the conditions above) |
| `weak_match` | score < 50, or the job is `ineligible`, or core skills are missing |
| `insufficient_information` | not enough information; `score` is `null` |

Each result carries `matching_skills`, `missing_skills`, `strengths`, `concerns`, `summary`, per-dimension
`dimensions` (ratio, points, notes) and a `skills` breakdown (required / preferred / matching / missing /
transferable).

### AI providers and hybrid scoring

Set `AI_PROVIDER` (`anthropic`, `openai` or `groq`), `AI_MODEL` and `AI_API_KEY` in your private `.env`.
Providers are plain HTTPS clients (no SDK) behind one interface (`app/ai/base.py`); the model name is never
hard-coded. The AI is asked for a strict JSON object, validated by Pydantic, and then **grounded**:

- the AI never decides which skills the candidate has (matching is deterministic);
- skills it extracts must literally appear in the posting, otherwise they are dropped;
- strengths that cite a skill the profile lacks are dropped;
- its role-fit judgement is blended 50/50 with the deterministic role score (it can nudge the score, never dominate it).

### Fallback behaviour

Without a configured provider (`AI_PROVIDER=none`, or model/key missing) the deterministic engine is used.
If a provider call fails (timeout, HTTP error, invalid JSON, schema violation) the deterministic score is stored
with `scoring_provider="deterministic"` and the failure is recorded (`scoring_details.meta.ai_error`: type only,
no credentials or prompts). A failed AI attempt is retried only after `SCORING_AI_RETRY_MINUTES`.

### Persistence and stale scores

`jobs` stores `score`, `score_reason`, `scoring_details` (full explainable result + `meta`), `scoring_provider`
and `scored_at`. A stored score is *stale* (see `GET /scoring/jobs/{id}`) when the job text changed
(`job_changed`), the profile file changed (`profile_changed`), the engine version changed (`engine_updated`),
AI became available after a deterministic score (`ai_now_available`) or a failed AI attempt is due for a retry
(`ai_retry`). Fresh scores are never recomputed (no repeated AI calls) unless `force=true`. A score entered by
hand (`PATCH /jobs/{id}` with `score`) is treated as **manual**: it is never overwritten unless `force=true`.
Batches are bounded (`SCORING_BATCH_MAX_JOBS`), run with limited AI concurrency and a time budget; jobs left
over are reported as `deferred`.

### Security considerations

- The API key is read from the environment into a `SecretStr`; it is never logged, returned by the API, stored
  in the database or included in error messages. `.env` is git-ignored; commit only `.env.example`.
- Job postings and the candidate's skills/roles/education/preferences are sent to the configured third-party
  provider. Name, e-mail, phone and links are **not** sent. Do not enable a provider you do not trust with this data.
- Posting text is untrusted: the prompt tells the model to ignore instructions inside it, and its output is
  schema-validated and grounded, so an injected instruction cannot add skills, inflate matches or crash scoring.
- `AI_BASE_URL` must be `https://` (or localhost) so the key is never sent in clear text.
- The API has no authentication yet: do not expose it publicly.

### Limitations

Deterministic skill detection relies on a built-in vocabulary (`app/matching/skills.py`); skills outside it are
only found if the AI extracts them. Messages are generated in English. Language requirements (e.g. "fluent German")
are not scored. Remotive postings are assumed remote. Eligibility reads the posting text with patterns (English/French): unusual wording can be missed, so `unknown` and `to_verify` are advisory, and a restriction detected in text is evidence to check, not legal advice.

## Security

JobHunter is a **strictly personal, single-user** application: one user, one Gmail account, one API token. There
is no sign-up, no user table and no multi-tenancy, and none is planned.

### API token

- One personal token, in the backend's `API_ACCESS_TOKEN` environment variable (`.env`, git-ignored). Generate it
  with `python -c "import secrets; print(secrets.token_urlsafe(32))"` (32 characters minimum are enforced).
- Sent as `Authorization: Bearer <token>` **only** (never in the URL, which would reach the logs). The comparison
  is constant-time. A missing, malformed or wrong token always gives the same 401.
- **Fail closed:** with no token configured, private routes answer 503; the API never opens up by default.
- **Every route registered on `api_router` is protected automatically** (`app/api/router.py`). The only public route
  is `/health`. A test enumerates all routes and fails if one answers without the token, and another adds a
  brand-new route to the router to prove it is protected by default. The OAuth callback of the Gmail step will be
  the single exception (the browser coming back from Google cannot send the header); it is protected by a
  single-use `state` and PKCE instead.
- The token is never committed, logged or returned: a log filter redacts it (and every other configured secret),
  and settings validation errors do not echo rejected values.

### Network: Tailscale only

Run the backend on `127.0.0.1` and publish it to your tailnet with `tailscale serve` (HTTPS with a real
certificate; the exact command depends on your Tailscale version: see its documentation), restricted by an ACL to
your phone and your computer. Do not bind `0.0.0.0` on a machine with other network interfaces. Android blocks
cleartext HTTP in apps by default, which is one more reason to serve HTTPS.

### Android client (later step)

The token is typed once during the app's first-run configuration and kept in `expo-secure-store` (Android
Keystore). It must **never** be written in the source, in `app.json`, or in an `EXPO_PUBLIC_*` variable: those are
embedded in the app bundle and readable by anyone who opens it.

### Logs

`app/core/log_redaction.py` rewrites every log record before it is formatted: bearer tokens, `code`, `state`,
`access_token`, `refresh_token`, `client_secret`, `code_verifier`..., the exact configured secrets, and **the whole
query string of uvicorn access-log lines** (the Gmail OAuth callback URL contains `?code=...&state=...`). It is
installed again when the application starts, because uvicorn configures its logging first. A test starts a real
uvicorn server with its default logging, requests URLs carrying fake codes and tokens, and checks that none appears in
its output; the same test fails when the filter is disabled. If you run uvicorn with a custom `--log-config`, or
ever doubt the filter, add `--no-access-log`: nothing else in the application logs request URLs.

### Encryption of the Gmail refresh token

`app/gmail/crypto.py` implements AES-256-GCM: a random 96-bit nonce per encryption, a versioned envelope
(`v1.<nonce>.<ciphertext>`), and associated data binding the value to its purpose. The 32-byte key lives only in
`GMAIL_TOKEN_ENCRYPTION_KEY`, never in the database or the repository. Losing the key means reconnecting Gmail;
changing it invalidates stored tokens. The SQLite file itself is **not** encrypted: protect it with file permissions
and disk encryption.

### Gmail scopes and consent (design decisions for the next steps)

- Two separate consents. First only `gmail.readonly` (read). `gmail.compose` is requested later, only when you
  enable draft creation.
- `gmail.send` and `gmail.modify` are never requested.
- **`gmail.compose` technically allows sending e-mail**, not only drafts: Google offers no draft-only scope.
  JobHunter will contain no send feature and the Gmail client will expose no send endpoint, but a token holding
  this scope could send mail if the code were changed or the token stolen. That is why this scope is requested
  late, the refresh token is encrypted, and you review and send every draft yourself from Gmail.
- E-mail content is not sent to any AI model without a separate, revocable consent.
- Disconnecting revokes the token at Google and deletes all Gmail data stored locally (implemented in J2).

### Google OAuth publishing status (to verify in the Google Cloud console)

This describes what Google documented when this was written; **I could not re-check it from the build
environment, so confirm it in the console and in Google's current documentation** ("OAuth 2.0 for web server
applications: refresh token expiration" and the "OAuth App Verification Help Center").

- **Testing** (external user type): the refresh token is documented to **expire after 7 days** when the requested
  scopes are Gmail scopes (only basic profile scopes are exempt). A personal `@gmail.com` account cannot use the
  "Internal" user type, which is limited to a Google Workspace organization. In Testing you would have to reconnect
  Gmail about once a week. The application will report an expired grant (`invalid_grant`) as "reconnect required".
- **In production**, without verification: the 7-day expiry of the Testing status no longer applies, but Google shows
  the "Google hasn't verified this app" warning and caps unverified apps (documented as 100 users), and the console
  tells you whether verification is required for the scopes you added. `gmail.readonly` and `gmail.compose` are
  **restricted** scopes: Google's verification, which for restricted scopes involves a security assessment, is
  designed for apps distributed to other people. **Do not assume that publishing a personal app exempts it from
  verification**: check the console's verification status and requirements before relying on it, and keep the
  weekly-reconnect fallback in mind.
- Google's Limited Use rules apply to Gmail data: it is used only for the features you see, and not transferred to
  third parties (including AI providers) beyond what those features need and you consented to.
- The first connection is made from the browser **on the machine hosting the backend**, with the redirect URI
  `http://localhost:8000/api/v1/gmail/oauth/callback` (the form Google accepts for local use); a Tailscale address
  such as `http://100.x.y.z` is not accepted as a redirect URI.

### Connecting Gmail (J2: OAuth only)

J2 connects and disconnects **one** Gmail account. It reads no message, lists no thread, creates no draft, sends
nothing and stores no access token. The only scope requested is the **restricted** scope
`https://www.googleapis.com/auth/gmail.readonly`; the address is read with `users/me/profile` (no `openid`/`email`).

| Endpoint | Protection | Purpose |
|---|---|---|
| `POST /api/v1/gmail/oauth/start` | API token | Returns `authorization_url` (a new call replaces the pending flow). `409 already_connected` if an account is connected, `503 gmail_disabled` if off. |
| `GET /api/v1/gmail/oauth/callback` | **public**: loopback peer + single-use `state` + PKCE | Google's redirect target; answers a static HTML page. |
| `GET /api/v1/gmail/status` | API token | Connection state, address, scopes, pending flow, last result, and the redirect URI in use. Never a token. |
| `POST /api/v1/gmail/disconnect` | API token | Revokes at Google, then purges local Gmail data. |

**Connect (option A: browser on the machine hosting the backend):**

```bash
# 1. in .env: GMAIL_ENABLED=true, API_ACCESS_TOKEN, GMAIL_TOKEN_ENCRYPTION_KEY, GMAIL_OAUTH_CLIENT_ID/SECRET
uvicorn app.main:app            # ONE worker (the default)
# 2. start the flow with your API token, on that machine:
curl -s -X POST -H "Authorization: Bearer $API_ACCESS_TOKEN" http://localhost:8000/api/v1/gmail/oauth/start
# 3. open "authorization_url" from the answer in the browser of the same machine, accept, wait for the page
#    "Gmail is connected". Use http://localhost:8000, never 127.0.0.1 or a Tailscale address.
# 4. check:
curl -s -H "Authorization: Bearer $API_ACCESS_TOKEN" http://localhost:8000/api/v1/gmail/status
```

**Disconnect:** `curl -s -X POST -H "Authorization: Bearer $API_ACCESS_TOKEN" http://localhost:8000/api/v1/gmail/disconnect`.
The grant is revoked first (the token travels in the POST body), then **the local purge is always attempted**,
whatever Google answered. The answer has `revocation` (`revoked`, `already_invalid`, `failed`,
`skipped_undecryptable`, `not_needed`), `local_data_purged`, `physically_reclaimed` (VACUUM) and `warnings`.
`complete` is `true` only if the purge succeeded, the file was compacted **and** the Google grant is gone. If the
revocation failed, remove the access by hand at https://myaccount.google.com/permissions. If the purge itself failed the
status is `500` with `complete: false`: retry. Jobs and applications are never touched.

**How the callback is protected** (it must be public: a browser redirect cannot carry the API token):
1. the real TCP peer must be loopback (IPv4, IPv6, or IPv4-mapped). Any proxy header (`X-Forwarded-For`, `Forwarded`,
   `X-Real-IP`, `Via`...) makes the request refused: forwarding headers are never proof of loopback, and a request
   through `tailscale serve` or any reverse proxy is therefore refused in J2. The `Host` header must be the host of
   the redirect URI (DNS-rebinding guard);
2. `state` is 256 random bits, single use, held in memory for `GMAIL_OAUTH_FLOW_TTL_SECONDS` (default 10 min), compared in
   constant time. It is consumed before any call to Google, even if Google then fails. A wrong state does **not**
   cancel the pending flow;
3. PKCE `S256`: the verifier never leaves the server and is sent only to Google's token endpoint.

The page is static HTML (no script, no external resource, CSP `default-src 'none'`, `no-referrer`, `no-store`); it
never echoes a parameter. The `code`/`state` query strings are removed from uvicorn's access log and from every
application log (exact flow secrets are masked wherever they appear).

**Scope check.** The token response's `scope` is compared **exactly** to `{gmail.readonly}`: an extra scope
(`gmail.send`, `gmail.modify`, `gmail.compose`, `https://mail.google.com/`, `openid`...) or a missing one (box unticked)
rejects the connection, revokes the grant and stores nothing. Per RFC 6749 section 5.1 the `scope` field may be
**omitted when it equals the requested scope**: an absent field is therefore read as "exactly what was requested"
(`gmail.readonly`); nothing else can have been granted in that case. A present field is never trusted beyond equality.

**Account check.** The address comes from `users/me/profile`. `GMAIL_EXPECTED_EMAIL` (optional) refuses any other
account; a stored account in `needs_reauth` can only be re-authorised with the same address.

**Single worker is mandatory** (the pending flow lives in memory): with `GMAIL_ENABLED=true` the application refuses to
start if `WEB_CONCURRENCY` is above 1, and a second process/worker cannot start because it cannot take the exclusive
lock `data/gmail-oauth.lock`. If you pass `--workers N` the extra workers exit at startup with an explicit error.

**Redirect URI coherence (three things must be identical):**
`GMAIL_OAUTH_REDIRECT_URI` (default `http://localhost:8000/api/v1/gmail/oauth/callback`), the route the application
actually mounts (`API_PREFIX` + `/gmail/oauth/callback`; startup fails if the path differs), and the "Authorized redirect
URI" saved in Google Cloud Console. `GET /gmail/status` returns the value in use so you can compare.

**Google Cloud Console (to do by hand; verify against Google's current documentation, I could not check it from here):**
1. Create a project and enable the **Gmail API**.
2. OAuth consent screen: user type **External** (a personal `@gmail.com` cannot use Internal); add the scope
   `.../auth/gmail.readonly`; add your own address as a **test user**.
3. Credentials > Create credentials > OAuth client ID > **Web application**; add the exact authorized redirect URI above
   (`http` is accepted for `localhost`). No JavaScript origin is needed. Put the client id and secret in your private `.env`.
4. Expect Google's "unverified app" screen (Advanced > continue) while the app is in Testing.

**Restricted scope and refresh-token lifetime.** `gmail.readonly` is a Google **restricted** scope. While the OAuth
consent screen is in **Testing** status, Google documents that refresh tokens issued for such scopes **may expire after
7 days**: plan to reconnect about weekly (`start` is allowed again once the account is `needs_reauth`; detecting the
expiry arrives with the synchronisation milestone). Do not assume that publishing a personal app exempts it from Google's
verification: check the console's requirements.

**Limits of J2.** The Android / Tailscale-HTTPS connection path is not implemented and must be studied separately (a
proxied callback is refused by design). No mail is read or synchronised. A real IPv6-loopback server test is skipped on
hosts without IPv6 (IPv6 peers are still covered at the ASGI level).

### First real Gmail test on your own computer (local bootstrap)

`python -m app.tools.local_bootstrap` prepares everything for the first OAuth test **without contacting Google and
without starting OAuth**. It never asks for your Gmail password, never prints or logs a secret (not even in an error),
never overwrites an existing `.env`, and never deletes, resets or downgrades a database.

| Command | What it does |
|---|---|
| `init` | Creates `backend/.env` from `.env.example`: generates `API_ACCESS_TOKEN` and `GMAIL_TOKEN_ENCRYPTION_KEY` (OS CSPRNG), asks for the client ID (visible), the client secret (**hidden input**) and your Gmail address (**required**), fixes the redirect URI. Refuses if `.env` exists or is not git-ignored. |
| `check` | Validates `.env` (all variables, formats, exact redirect URI, `GMAIL_ENABLED=true`, git status, single worker). Prints names only. |
| `migrate` | Applies the Alembic migrations after an explicit confirmation (creating a missing database also asks). An existing database is first copied with SQLite's online backup, verified (`integrity_check` + row counts) and kept as `data/app-backup-<UTC>.db` (git-ignored). |
| `run` | Starts Uvicorn on `127.0.0.1:8000` with **one worker**, after `check` and an up-to-date database. OAuth is **not** started. |
| `copy-token` | Copies `API_ACCESS_TOKEN` to the clipboard after an explicit confirmation. The value is never shown. |

The redirect URI must be exactly `http://localhost:8000/api/v1/gmail/oauth/callback` (the one registered in Google Cloud
Console). There is no option to use another one.

**macOS (Terminal)** — Python 3.11+ and git installed:

```bash
cd App-mobile/backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.tools.local_bootstrap init
python -m app.tools.local_bootstrap check
python -m app.tools.local_bootstrap migrate
python -m app.tools.local_bootstrap run          # leave this window open
```

**Windows (PowerShell)**:

```powershell
cd App-mobile\backend
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1      # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
python -m app.tools.local_bootstrap init
python -m app.tools.local_bootstrap check
python -m app.tools.local_bootstrap migrate
python -m app.tools.local_bootstrap run          # leave this window open
```

Use a real terminal (Terminal, PowerShell, cmd): hidden input is refused when stdin is a pipe, an IDE console or mintty.

**Then, in a second window**, start the flow yourself (the bootstrap never does). Copy the token with
`python -m app.tools.local_bootstrap copy-token`, then:

```bash
# macOS: paste the token when prompted; it stays out of your shell history
read -rs T && curl -s -X POST -H "Authorization: Bearer $T" http://localhost:8000/api/v1/gmail/oauth/start; unset T
```

```powershell
# Windows PowerShell
$t = Read-Host -AsSecureString "token"; $p = [Net.NetworkCredential]::new("", $t).Password
Invoke-RestMethod -Method Post -Headers @{Authorization = "Bearer $p"} http://localhost:8000/api/v1/gmail/oauth/start; Remove-Variable p
```

Open the returned `authorization_url` in your browser (the callback only works through `localhost` on this machine),
accept Google's "unverified app" screen, then check `GET /api/v1/gmail/status`.

**Back up `GMAIL_TOKEN_ENCRYPTION_KEY`** (password manager). If it is lost the stored token cannot be decrypted or
revoked from here. While the consent screen is in **Testing**, refresh tokens may expire after 7 days (see above).

**Troubleshooting.** `.env already exists`: run `check`, or `init --output .env.new` and merge by hand. `not git-ignored`:
run from `backend/` inside the repository. `database ... no Alembic version / unknown revision`: the tool refuses to
touch it; move the file aside yourself. `Port 8000 is already in use`: stop the other process. `redirect_uri_mismatch` at
Google: the registered URI differs from the canonical one, character for character.

**Tested vs not tested.** The tool and its 100+ tests run on **Linux only**. Not verified on real systems: hidden input
and `Ctrl+C` in the Windows/macOS consoles, the clipboard tools (`clip`, `pbcopy`), file permissions (Windows ACLs
instead of `0600`; the file stays git-ignored), and mintty / IDE consoles. Your first run is the real test: if
something misbehaves, report the message (it contains no secret).

### Gmail data model and deletion (J1)

Tables: `gmail_accounts` (the single connection: UNIQUE `slot = 1`, AES-256-GCM encrypted refresh
token, history cursor; no access token, no client secret, no user/account id), `emails`
(extended; `gmail_message_id` is the UNIQUE upsert key), `gmail_sync_runs` (sync history) and
`email_drafts` (reply drafts; there is **no "sent" status**, JobHunter never sends). No endpoint
and no Google call exists yet: J1 is storage only.

- **Disconnect** (`purge_gmail_data`, then `reclaim_space`): one transaction deletes drafts,
  e-mails, sync runs and the account row. `jobs`, `applications` and `collection_runs` are never
  touched. Drafts already created in your Gmail stay in Gmail: nothing is ever deleted there.
- **Deleted in Gmail** (`tombstone_email`): personal content and derived data are wiped
  (sender, subject, preview, recipients, classification, extracted fields, local drafts); only
  the ids, `received_at`, `direction`, `status` and the application link remain. A database CHECK
  refuses a half-wiped tombstone.
- **Deleting an application or job** keeps its e-mails (`application_id` becomes NULL). The link
  is effective only when `application_id IS NOT NULL`.
- **Physical erasure limits (SQLite).** `reclaim_space` runs `VACUUM` outside any transaction
  (SQLite refuses it inside one) after the purge has committed, and truncates the WAL when the
  database uses `journal_mode=WAL`. Without it, deleted text stays in free pages (verified by a
  test). Even with it, it cannot erase: filesystem snapshots, backups or copies of `app.db`,
  freed rollback-journal blocks on the filesystem, SSD wear-levelling, swap. Keep `data/` on an
  encrypted disk and exclude it from backups if that matters. `VACUUM` can fail if another
  connection holds the database; the purge is then still committed and the report says so.
- **Migration 0005 downgrade** restores the exact 0004 schema and keeps every row of `jobs`,
  `applications`, `collection_runs` and the original `emails` columns, but destroys Gmail-only
  data (encrypted token, sync history, drafts, extracted fields, application links). Disconnect
  first and copy `data/app.db` before upgrading or downgrading a real database.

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
