# Scoring Engine

> [!IMPORTANT]
> **Staging/production merge flag:** This branch changes deployment topology
> and database schema. Before deploying, read
> [Production deployment checklist](#production-deployment-checklist) and
> [When to enable the scheduler](#when-to-enable-the-scheduler).
>
> Required changes:
>
> - For an existing database, back up `candidate_job_scores` before
>   `python -m alembic upgrade head`; migration `c5d7e1a2b934` deletes
>   duplicate rows and its downgrade does not restore them.
> - The rescore workflow reports `"partial"` when a stage is not completed or
>   rule scoring skips candidates.
> - `alembic/env.py` escapes `%` in the URL-encoded Postgres password before
>   Alembic's `set_main_option` processes it.
> - Run `python -m alembic upgrade head`.
> - Run `python -m app.services.resume_span_embedding_backfill_service`
>   once for an existing database.
> - Run API and workflow worker as separate processes.
> - Set `WORKFLOW_WORKER_ENABLED=false` on every API instance.
> - Keep `WORKFLOW_SCHEDULER_ENABLED=false` until migration, backfill,
>   initial sync, initial processing, health checks, worker metrics, and a
>   manual workflow are verified.
> - Enable the scheduler on exactly one designated API instance only.

Scoring Engine is an asynchronous FastAPI service that copies candidates and selected job content from a source MySQL database into PostgreSQL, separately reconciles job posting statuses, processes resumes and job descriptions, and calculates candidate-to-job scores. It exposes protected REST endpoints and a durable PostgreSQL workflow queue. A queue worker runs by default for local use; periodic sync, processing, and scoring are opt-in.

There is no web UI in this repository. Clients integrate through the API.

## Documentation

- [workingapis.md](./workingapis.md) — purpose and behavior of every HTTP API
- [USAGE_GUIDE.md](./USAGE_GUIDE.md) — run the service and use it step by step
- [architecture.md](./architecture.md) — components, data model, and end-to-end flows
- [auth.md](./auth.md) — API key creation, scopes, rate limiting, and endpoint access

## Main capabilities

- Initial and incremental candidate/job content synchronization, full-snapshot candidate/job status reconciliation, and delayed local cleanup for non-posted jobs.
- Resume download from S3, PDF/DOCX text extraction, LLM structuring, skill normalization, and embeddings.
- Job-description structuring and embeddings.
- Configurable rule-based scoring for eligible candidates (active, available for work, and profile complete) and posted jobs, with full-resume skill evidence, selective evidence-checked LLM reviews, fallback scores, and ranked results.
- Persisted API keys with scopes, last-used metadata, revocation, and per-key rate limits.
- Scheduled synchronization, processing, and scoring.

Scoring behavior, validation evidence, and the candidate 3 case study are documented in [SCORING_FIX_ANALYSIS.md](./SCORING_FIX_ANALYSIS.md). Scoring thresholds, component weights, location aliases, and experience confidence controls are configurable; see `.env.example`.

## Requirements

- Python 3.10 or later (the source uses modern union type syntax).
- A source MySQL database with `candidate` and `jobs` tables and the columns queried in `app/repositories/mysql/`.
- PostgreSQL with the pgvector extension available. The project stores embeddings as `vector` columns and uses pgvector operators in scoring queries.
- Redis for rate-limit counters, ranking-result caching, workflow execution locks, scheduler state, and Groq token accounting.
- AWS S3 access for resume processing.
- Groq API access for extraction and semantic review.
- A Sentence-Transformers model that matches the configured embedding dimensions.

## Local setup

Create and activate a virtual environment, then install the project dependencies:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` in the repository root, then replace its placeholders. Do not commit credentials. Required settings have no defaults and must be provided:

```dotenv
APP_NAME=Scoring Engine
APP_VERSION=1.0.0
APP_ENV=development
DEBUG=false
WORKFLOW_WORKER_ENABLED=true
# Enable on one designated scheduler instance only; leave false on other replicas.
WORKFLOW_SCHEDULER_ENABLED=true
WORKFLOW_WORKER_CONCURRENCY=3
MAX_CONCURRENT_SCORING_JOBS=1
RULE_SCORE_PAGE_SIZE=100
PROFILE_ROLE_CACHE_SIZE=4096
WORKER_METRICS_HOST=127.0.0.1
WORKER_METRICS_PORT=8001

POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=scoring
POSTGRES_USER=scoring_user
POSTGRES_PASSWORD=replace_me

MYSQL_HOST=localhost
MYSQL_PORT=3306
MYSQL_DB=source_db
MYSQL_USER=source_user
MYSQL_PASSWORD=replace_me

GROQ_API_KEY=replace_me
GROQ_MODEL=replace_with_supported_model
GROQ_BATCH_DELAY_SECONDS=1
GROQ_MAX_REQUESTS_PER_MINUTE=0
SYNC_FRESHNESS_TARGET_MINUTES=10
RESUME_S3_RECONCILIATION_INTERVAL_HOURS=24
S3_HEAD_CHECK_CONCURRENCY=20

EMBEDDING_MODEL_NAME=replace_with_sentence_transformers_model
EMBEDDINGS_DIMENSIONS=384

SKILLS_WEIGHT=0.4
EXPERIENCE_WEIGHT=0.2
EDUCATION_WEIGHT=0.1
LOCATION_WEIGHT=0.3

# Role/profile relevance and mismatch controls
ROLE_WORK_WEIGHT=0.4
ROLE_TITLE_WEIGHT=0.4
ROLE_RESPONSIBILITY_WEIGHT=0.2
ROLE_REVIEW_THRESHOLD=75
ROLE_OVERALL_CAP_FLOOR=35
ROLE_OVERALL_CAP_BONUS=30
PROFILE_FAMILY_MIN_SIMILARITY=0.45
CATEGORY_WEIGHTS={}

RULE_SCORE_WEIGHT=0.5
SEMANTIC_SCORE_WEIGHT=0.5
SEMANTIC_REVIEW_TOP_N_PER_JOB=20
SEMANTIC_REVIEW_MIN_RULE_SCORE=60

AUTO_PROCESSING_INTERVAL_MINUTES=10
AUTO_SCORING_INTERVAL_MINUTES=15
PROCESSING_CLAIM_TIMEOUT_MINUTES=30
MAX_JOBS_PER_SCORING_CYCLE=5

REDIS_URL=redis://localhost:6379/0
RESCORE_LOCK_TTL_SECONDS=300
DAILY_TOKEN_LIMIT=100000
CACHE_TTL_SECONDS=300

AWS_ACCESS_KEY=replace_me
AWS_SECRET_KEY=replace_me
AWS_BUCKET_NAME=replace_me
AWS_REGION=ap-south-1
```

The numeric values above are examples, not project-prescribed production values. Select weights and limits for the deployment. Rule scoring uses category-specific weights for skills, experience, education, location, role relevance, project relevance, profile alignment, stability, and progression; `CATEGORY_WEIGHTS` can override a family or group. The rule and semantic weights are multiplied directly into the overall score; configure them to sum to 1 if the intended result is a 0–100 weighted average. Finalization applies a role/profile mismatch cap after that blend. `SYNC_INTERVAL_MINUTES` defaults to `5`, `MYSQL_TIMEZONE` to `Asia/Kolkata`, `DEBUG` to `false`, and `EMBEDDINGS_DIMENSIONS` to `384`. AWS settings and `GROQ_API_KEY` have empty-string defaults but are needed by their respective runtime flows. `EMBEDDING_MODEL_NAME` also defaults to an empty string and must be set to a valid model name.

Run database migrations against PostgreSQL and create the first key-admin key:

```powershell
python -m alembic upgrade head
python -m scripts.create_initial_keys
```

The bootstrap script prints the raw `key_admin` key once. Store it securely. Use it to create application keys through the admin API. The service does not provide a built-in secret or environment-variable bypass for protected routes.

Start the API:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Create read and read-write API keys

After the API is running, use the raw `key_admin` secret printed by
`create_initial_keys` to create two application keys through
`POST /admin/api-keys`:

1. A `read` key for ranked/read endpoints.
2. A `read_write` key for manual sync, processing, and scoring endpoints.

The create response returns each raw key once. Store those raw values in a
secrets manager; they cannot be retrieved again. Use the raw key value in the
`X-API-Key` header:

```http
X-API-Key: <raw-read-key>
X-API-Key: <raw-read-write-key>
```

Do not use the numeric key ID from `GET /admin/api-keys` as the header value.
The key ID is only a management identifier for revoke/delete operations.

For manual scoring, use the `read_write` key:

```http
POST /jobs/{job_id}/rescore
X-API-Key: <raw-read-write-key>
```

The rescore endpoint fills only missing rule, semantic, and final scores. Existing scores remain unchanged. For a scoring-code change that must update prior pairs, back up the score tables, reset the relevant fields with a reviewed database operation/script, and rescore once per affected job.

The rescore workflow reports `"completed"` only when rule, semantic, and final
scoring all return `"completed"` and rule scoring does not skip candidates.
Otherwise, it reports `"partial"` while preserving the nested stage results.

Poll the returned `status_url` with the same `read_write` key, then read the
ranking with the `read` key:

```http
GET /jobs/{job_id}/candidates
X-API-Key: <raw-read-key>
```

For the local single-terminal setup, keep `WORKFLOW_WORKER_ENABLED=true`; the queue workers run in the API process. For long-running scoring, run without `--reload`: a reload shuts down in-process workers, requeues active work, and the restarted worker retries it.

`/health` and `/ready` are public. Other routes, including `/metrics`, require the `X-API-Key` header and a key with a suitable scope. See [auth.md](./auth.md) for the exact route groups and an important current scope-composition limitation.

## Production deployment checklist

> [!WARNING]
> **Do not deploy only the application code.** A staging/production merge
> must apply the migration and span-embedding backfill before starting the
> new API/worker processes. The API and worker must be separate services.

Use separate API and worker services for staging/production:

1. Deploy the same application version and `.env` to API and worker hosts.
2. Set `WORKFLOW_WORKER_ENABLED=false` on all API instances.
3. Set `WORKFLOW_SCHEDULER_ENABLED=false` on all API instances during initial deployment/bootstrap.
4. Set `WORKFLOW_SCHEDULER_ENABLED=true` on exactly one designated API instance after bootstrap.
5. Set `MAX_CONCURRENT_SCORING_JOBS=1`, `RULE_SCORE_PAGE_SIZE=100`, `PROFILE_ROLE_CACHE_SIZE=4096`, `EMBEDDING_CACHE_MAX_ENTRIES=8192`, and `WORKFLOW_MAX_RUNTIME_SECONDS=3600` initially.
6. If this is an existing database, back up `candidate_job_scores` before
   running the migration:

   ```powershell
   python -m scripts.backup_candidate_job_scores `
     --output ".\backups\candidate_job_scores_before_migration.csv"
   ```

   The command uses the active `.env` and writes a CSV containing the table
   columns and rows. Keep the file outside the repository or in the ignored
   `backups/` directory. Verify that the printed row count is expected and
   retain the file until the migration and post-deploy checks are complete.
   Migration `c5d7e1a2b934` deletes duplicate rows; its downgrade does not
   restore them.

7. Run migrations before starting the new application:

   ```powershell
   python -m alembic upgrade head
   ```

   The application URL-encodes `POSTGRES_PASSWORD` so characters such as
   `@` and `#` are safe. Alembic's configuration parser treats `%` as
   interpolation syntax, so `alembic/env.py` doubles each `%` before
   `set_main_option`. Do not remove that escaping; passwords containing
   URL-encoded characters would otherwise cause `ValueError` during migration
   startup.

8. If this is an existing database, populate persistent resume-span embeddings:

   ```powershell
   python -m app.services.resume_span_embedding_backfill_service
   ```

   The backfill is required once for existing processed resumes. Newly processed resumes store span embeddings automatically. Resume/JD reprocessing is not required for this change.
9. Start the API service without `--reload`.
10. Start one or more standalone worker services with the same database and Redis configuration:

   ```powershell
   python -m app.workers.workflow_queue_worker
   ```

11. Verify `GET /ready`, the worker metrics endpoint, and the queue health before enabling the scheduler.
12. For a fresh database only, complete the bootstrap sequence below. Do not rerun initial sync on ordinary deploys.
13. After bootstrap, enable the scheduler on the designated instance and restart only that instance.
14. Monitor `workflow_runs`, `workflow_execution_logs`, rule-score page logs, worker lease renewals, and failed/partial stages.

The worker process is the durable execution service. API restarts should not cancel queued or running worker work. If the API and worker are on separate hosts, both must use the same PostgreSQL database, Redis database, and `.env` values.

### Existing staging database deployment

> [!IMPORTANT]
> **Existing staging database:** Apply the migration and backfill before
> starting the new API/worker processes. Do not use the API process as the
> worker for staging.

The staging database must receive the migration and backfill before the new
API/worker processes are started. Run these commands from the repository root
with the staging `.env` active:

```powershell
# Install the exact deployed dependencies.
python -m pip install -r requirements.txt

# Back up candidate_job_scores before the destructive duplicate cleanup.
python -m scripts.backup_candidate_job_scores `
  --output ".\backups\candidate_job_scores_before_migration.csv"

# Apply the resume-span embedding table migration.
python -m alembic upgrade head
python -m alembic current

# Populate span embeddings for existing processed resumes.
python -m app.services.resume_span_embedding_backfill_service
```

`alembic current` must report revision `4f8a2c7d1e50` as the current head.
The backfill is safe to rerun because the database write uses
`ON CONFLICT DO NOTHING`.

The backup command uses the staging `.env` and writes all
`candidate_job_scores` columns and rows to CSV. Confirm the printed row count
before continuing. Do not delete the backup until the staging migration,
application checks, and rescore checks are complete.

Before applying the migration, verify that the staging `.env` contains the
same URL-encoded-password-safe Alembic environment. The migration command
must complete without a `ValueError` from `ConfigParser`; a password such as
`p@ss#word` is encoded by the application and escaped by `alembic/env.py`.

For the staging API service, set:

```env
WORKFLOW_WORKER_ENABLED=false
WORKFLOW_SCHEDULER_ENABLED=false
EMBEDDING_CACHE_MAX_ENTRIES=8192
WORKFLOW_MAX_RUNTIME_SECONDS=3600
```

Start the API service:

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Start a separate worker service with the same staging `.env`, PostgreSQL
database, Redis database, and application version:

```powershell
python -m app.workers.workflow_queue_worker
```

Verify:

```powershell
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8080/health"
$headers = @{ "X-API-Key" = "<read_write API key>" }
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8001/metrics" -Headers $headers
```

The worker metrics endpoint is available on `WORKER_METRICS_HOST` and
`WORKER_METRICS_PORT`. Keep `WORKFLOW_SCHEDULER_ENABLED=false` until the API,
worker, migration, and backfill are verified.

### When to enable the scheduler

> [!CAUTION]
> **Scheduler enablement is a separate, final staging step.** Do not enable
> it while migration, backfill, initial sync, or processing is active.

Do not enable automatic scheduling during the initial staging deployment.
The scheduler only creates durable scheduled workflow rows; it does not
execute them. The standalone worker executes those rows.

Enable `WORKFLOW_SCHEDULER_ENABLED=true` only after all of the following
conditions are true:

1. `python -m alembic current` reports `4f8a2c7d1e50`.
2. The resume-span embedding backfill has completed for existing processed
   resumes.
3. The API process is running with `WORKFLOW_WORKER_ENABLED=false`.
4. A standalone worker process is running with the same staging `.env`,
   PostgreSQL database, Redis database, and application version.
5. `/health` and `/ready` return healthy responses.
6. The worker metrics endpoint is reachable and shows the worker process.
7. A manual workflow, such as `POST /generate-score/{job_id}`, was queued,
   claimed, completed, and produced the expected score rows.
8. Initial candidate/job sync and resume/job-description processing are
   complete for the staging database.
9. No migration, backfill, initial sync, or processing operation is still
   running.
10. The staging operator has confirmed that the scheduler interval settings
    are appropriate and that Redis cadence state is expected.

When the prerequisites are met, set the following on **exactly one**
designated API instance:

```env
WORKFLOW_WORKER_ENABLED=false
WORKFLOW_SCHEDULER_ENABLED=true
```

Restart only that designated API instance. Every other API instance must
remain:

```env
WORKFLOW_WORKER_ENABLED=false
WORKFLOW_SCHEDULER_ENABLED=false
```

The standalone worker remains running separately. Do not enable the scheduler
on every API instance, because the scheduler is a process-local APScheduler
whose due-stage execution is coordinated through Redis.

The resulting topology is:

```text
Scheduler API instance:
  WORKFLOW_WORKER_ENABLED=false
  WORKFLOW_SCHEDULER_ENABLED=true
  -> creates scheduled workflow rows

Normal API instance(s):
  WORKFLOW_WORKER_ENABLED=false
  WORKFLOW_SCHEDULER_ENABLED=false
  -> handles HTTP requests only

Standalone worker process(es):
  -> claims workflow rows
  -> executes sync, processing, and scoring
```

The scheduler should remain false while initial sync, processing, migration,
or backfill is in progress. If a scheduled stage is overdue, enabling the
scheduler can enqueue it immediately after restart.

### Workflow progress and runtime deadlines

`GET /workflow-runs/{run_id}` now exposes:

- `current_stage`
- `processed_count`
- `total_count`
- `progress_percentage`
- `progress_updated_at`
- `deadline_at`

Rule-scoring workflows update progress after each page. A runtime deadline
is assigned when a workflow is claimed. The default is 3,600 seconds and is
controlled by `WORKFLOW_MAX_RUNTIME_SECONDS`. A workflow that exceeds its
deadline is marked permanently failed instead of being retried indefinitely.

### Scoring performance progress

> [!NOTE]
> The timings below are from the same 143-candidate job `9068` on the same
> application/database. The warm persistent-span rerun is the representative
> repeated/rescore result.

The measured 143-candidate job `9068` shows the effect of the completed
optimizations:

| Stage | Duration | Result |
|---|---:|---|
| Original baseline | 643 seconds | 100-candidate page: 469.5 seconds; 43-candidate page: 173.3 seconds |
| Fuzzy-matching optimization | 159.8 seconds | Latest measured run; approximately 4.0× faster than baseline |
| Persistent span embeddings, initial run | 199.7 seconds | Stored 9,917 span vectors for the 143 candidates |
| Persistent span embeddings, warm rerun | 37.4 seconds | Reused stored vectors; approximately 17.2× faster than baseline |

The persistent initial run was slower because it generated and stored vectors.
The warm run is the representative repeated/rescore behavior. Keep
`MAX_CONCURRENT_SCORING_JOBS=1` until load testing proves that higher
concurrency improves throughput.

## Fresh database bootstrap (staging/production)

After provisioning a fresh PostgreSQL database and starting the API plus at least one queue worker, an operator must initialize it in this order. This is a one-time bootstrap for a fresh database, not a step for every deployment or server restart:

1. Keep `WORKFLOW_SCHEDULER_ENABLED=false` during bootstrap so periodic work does not race the initial load.
2. Queue the initial import of candidates and jobs with `POST /sync/initial/all`. Poll its returned `status_url` until it succeeds.
3. Queue pending resume processing with `POST /process-resume/batch-parallel`. Poll it to completion.
4. Queue pending job-description processing with `POST /process-job/batch`. Poll it to completion.
5. Enable `WORKFLOW_SCHEDULER_ENABLED=true` on one designated instance and restart it to begin the regular schedule. Complete the prerequisites in "When to enable the scheduler" before this step.

Example PowerShell commands (replace the base URL and key for the deployment):

```powershell
$baseUrl = "http://127.0.0.1:8080"
$headers = @{ "X-API-Key" = "<read_write API key>" }

$syncRun = Invoke-RestMethod -Method Post -Uri "$baseUrl/sync/initial/all" -Headers $headers
$syncRun
# Poll this URL until status is "succeeded" before continuing.
Invoke-RestMethod -Method Get -Uri "$baseUrl$($syncRun.status_url)" -Headers $headers

$resumeRun = Invoke-RestMethod -Method Post -Uri "$baseUrl/process-resume/batch-parallel" -Headers $headers
$resumeRun
# Poll this URL until it reaches a terminal status before continuing.
Invoke-RestMethod -Method Get -Uri "$baseUrl$($resumeRun.status_url)" -Headers $headers

$jobRun = Invoke-RestMethod -Method Post -Uri "$baseUrl/process-job/batch" -Headers $headers
$jobRun
Invoke-RestMethod -Method Get -Uri "$baseUrl$($jobRun.status_url)" -Headers $headers
```

Do not rerun `POST /sync/initial/all` for an ordinary restart or deployment. Use incremental sync or the scheduler after bootstrap. These endpoints require a `read_write` API key.

## API route groups

| Route(s) | Purpose |
|---|---|
| `GET /health` | Public liveness response. |
| `GET /ready` | Public readiness response; returns `503` unless PostgreSQL, MySQL, and Redis respond. |
| `GET /metrics` | Prometheus metrics for this API process; requires `read_write` scope. |
| `POST /sync/initial/{candidates,jobs,all}` | Queue an initial import from MySQL; returns `202` and a run ID. |
| `POST /sync/incremental/{candidates,jobs,all}` | Queue an incremental source import; returns `202` and a run ID. |
| `POST /process-resume/{candidate_id}` | Queue processing for one resume; returns `202` and a run ID. |
| `POST /process-resume/batch` | Queue sequential resume backfill; returns `202` and a run ID. |
| `POST /process-resume/batch-parallel` | Queue resume backfill with concurrent download/extraction; returns `202` and a run ID. |
| `POST /process-job/{job_id}` | Queue processing for one job description; returns `202` and a run ID. |
| `POST /process-job/batch` | Queue processing for jobs awaiting description processing. |
| `POST /process-job/retry-failed` | Queue retries for job rows in `PARSED_ONLY` state. |
| `POST /generate-score/{job_id}` | Queue rule scoring for a job and structured resumes. |
| `POST /generate-semantic-score/{job_id}` | Queue semantic review and fallback scoring. |
| `POST /finalize-score/{job_id}` | Queue final score calculation. |
| `GET /workflow-runs/{run_id}` | Read queued/running/succeeded/partial/failed status and the result or error. |
| `GET /jobs/{job_id}/candidates` | Read ranked candidates with pagination/filter/sort parameters. |
| `GET /candidate/{candidate_id}` and `/candidate/{candidate_id}/scores` | Read candidate details and score history. |
| `GET /jobs/{job_id}` | Read job details. |
| `POST /jobs/{job_id}/rescore` | Queue rule, semantic, and final scoring in sequence. |
| `PATCH /candidate/{candidate_id}/scores/{job_id}` | Store a manual override and audit note. |
| `POST /embeddings/backfill/{resumes,jobs}` | Generate embeddings for structured records that lack one. |
| `GET /groq-budget` | Read today's token-use counters and configured budget. |
| `/admin/api-keys` | Create/list/get/revoke/delete API keys. |

Authentication for each route is enforced centrally when routers are mounted in `app/main.py`; see [auth.md](./auth.md).

## Tests

Run the test suite from the repository root:

```powershell
python -m pytest -q
```

Tests are grouped in `tests/` and cover API-key management, durable workflow queueing, scheduler behavior, service integrity, skill parsing, rule scoring, similarity, and scoring/ranking behavior. Test database and external-service fixtures are defined in the test setup; provide any required local test infrastructure before running the suite.

## Repository map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI app, router registration, auth dependencies, queue/scheduler lifecycle, health/readiness and API metrics endpoints. |
| `app/api/` | HTTP endpoints and request/response wiring. |
| `app/config/` | Pydantic settings and Loguru logging. |
| `app/core/` | API-key lifecycle/auth, Redis clients, rate limiting, workflow locking, caching, token accounting. |
| `app/database/` | Async MySQL/PostgreSQL engines, session dependencies, and ORM models. |
| `app/repositories/` | Source MySQL queries and target PostgreSQL reads/upserts. |
| `app/sync/` | Candidate and job synchronization workflows. |
| `app/services/` | Resume/JD processing, embeddings, scoring, batch jobs, and S3 downloads. |
| `app/parsers/` | Resume file extraction, text cleanup, skill detection and canonicalization. |
| `app/llm/` | Groq client, resume/JD extraction prompts, and semantic matcher. |
| `app/embeddings/` | Sentence-Transformers embedding generation. |
| `app/scoring/` | Rule scoring, skill matching, and similarity calculations. |
| `app/workers/` | Durable workflow queue worker and APScheduler dispatcher. |
| `app/observability/` | Prometheus metrics registry and instrumentation helpers. |
| `alembic/` | PostgreSQL schema migration history. |
| `scripts/` | Bootstrap API key and score-validation utilities. |
| `tests/` | Automated unit/integration tests. |

## Operational notes

- Redis rate limiting intentionally allows requests if its rate-limit check errors; this keeps authentication available but means the limit is not enforced during that outage. Redis locks and cache/token behavior have separate failure handling; details are in [architecture.md](./architecture.md).
- Resume files are downloaded and parsed by the workflow worker. Only PDF and DOCX are accepted.
- Empty extracted resume text is recorded as a processing failure instead of being sent to Groq or embedded; scanned/image-only PDFs need OCR support.
- Groq calls share a Redis-backed rolling-window request limiter when `GROQ_MAX_REQUESTS_PER_MINUTE` is positive. Set it below the published limit for the configured model; `0` disables the limiter. Batch flows also insert `GROQ_BATCH_DELAY_SECONDS` pauses.
- Manual sync, resume/job processing, and scoring POSTs return `202 Accepted` with a `run_id`; poll `GET /workflow-runs/{run_id}` for the result. Send a stable, unique `Idempotency-Key` when retrying a submission.
- Workflow runs are persisted in PostgreSQL. Up to `WORKFLOW_WORKER_CONCURRENCY` worker loops claim runs with expiring leases and retry transient failures. Redis locks are scoped to synchronization, individual resume/job processing, or individual scoring jobs so independent work can proceed concurrently.
- The scheduler polls once per minute; each stage interval is measured from that stage's last successful completion, not from processing completion. Processing handles the resume backlog before job descriptions, while scoring is an independent stage. The dispatcher tolerates ticks delayed by up to 60 seconds and coalesces missed ticks.
- For production, set `WORKFLOW_WORKER_ENABLED=false` on API instances and run `python -m app.workers.workflow_queue_worker` as a separate worker service. The default is `true` for local development. The standalone worker exposes Prometheus metrics at `WORKER_METRICS_HOST:WORKER_METRICS_PORT`; keep the default loopback binding unless the endpoint is secured for your deployment.
- `MAX_CONCURRENT_SCORING_JOBS` bounds concurrent job-scoring pipelines per process. Keep the default `1` because the sentence-transformers model uses a process-wide encode lock; raising it adds lock contention and database transaction hold time without parallel embedding work. `RULE_SCORE_PAGE_SIZE` controls rule-score checkpointing; `100` is the default and keeps database writes bounded. `PROFILE_ROLE_CACHE_SIZE` bounds the in-process designation/overview classification cache.
- Automatic sync/processing/scoring is opt-in with `WORKFLOW_SCHEDULER_ENABLED=true`; keep it enabled on one designated instance only.
- Scheduler stage outcomes are persisted in `workflow_execution_logs`; queue state/results are persisted in `workflow_runs`. Apply `python -m alembic upgrade head` before deploying this queue change.
- A manual `override_score` preserves calculated `overall_score` and becomes `effective_score` for ranking and minimum-score filtering once finalization has completed.
- Review [auth.md](./auth.md) for current scope behavior: score overrides require `key_admin`; rescore requires `read_write`.
