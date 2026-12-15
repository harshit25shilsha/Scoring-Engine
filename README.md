# Scoring Engine

Scoring Engine is an asynchronous FastAPI service that copies candidates and selected job content from a source MySQL database into PostgreSQL, separately reconciles job posting statuses, processes resumes and job descriptions, and calculates candidate-to-job scores. It exposes protected REST endpoints and runs periodic sync, processing, and scoring jobs in the same application process.

There is no web UI in this repository. Clients integrate through the API.

## Documentation

- [workingapis.md](./workingapis.md) — purpose and behavior of every HTTP API
- [USAGE_GUIDE.md](./USAGE_GUIDE.md) — run the service and use it step by step
- [architecture.md](./architecture.md) — components, data model, and end-to-end flows
- [auth.md](./auth.md) — API key creation, scopes, rate limiting, and endpoint access

## Main capabilities

- Initial and incremental candidate/job content synchronization, full-snapshot posting-status reconciliation, and delayed local cleanup for non-posted jobs.
- Resume download from S3, PDF/DOCX text extraction, LLM structuring, skill normalization, and embeddings.
- Job-description structuring and embeddings.
- Rule-based candidate/job scoring, selective LLM semantic reviews, fallback scores, and ranked results.
- Persisted API keys with scopes, last-used metadata, revocation, and per-key rate limits.
- Scheduled synchronization, processing, and scoring.

## Requirements

- Python 3.10 or later (the source uses modern union type syntax).
- A source MySQL database with `candidate` and `jobs` tables and the columns queried in `app/repositories/mysql/`.
- PostgreSQL with the pgvector extension available. The project stores embeddings as `vector` columns and uses pgvector operators in scoring queries.
- Redis for rate-limit counters, ranking-result caching, rescoring locks, and Groq token accounting.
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

EMBEDDING_MODEL_NAME=replace_with_sentence_transformers_model
EMBEDDINGS_DIMENSIONS=384

SKILLS_WEIGHT=0.4
EXPERIENCE_WEIGHT=0.2
EDUCATION_WEIGHT=0.1
LOCATION_WEIGHT=0.3
RULE_SCORE_WEIGHT=0.5
SEMANTIC_SCORE_WEIGHT=0.5
SEMANTIC_REVIEW_TOP_N_PER_JOB=20
SEMANTIC_REVIEW_MIN_RULE_SCORE=60

AUTO_PROCESSING_INTERVAL_MINUTES=10
AUTO_SCORING_INTERVAL_MINUTES=10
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

The numeric values above are examples, not project-prescribed production values. Select weights and limits for the deployment. The rule and semantic weights are multiplied directly into the overall score; configure them to sum to 1 if the intended result is a 0–100 weighted average. `SYNC_INTERVAL_MINUTES` defaults to `2`, `MYSQL_TIMEZONE` to `Asia/Kolkata`, `DEBUG` to `false`, and `EMBEDDINGS_DIMENSIONS` to `384`. AWS settings and `GROQ_API_KEY` have empty-string defaults but are needed by their respective runtime flows. `EMBEDDING_MODEL_NAME` also defaults to an empty string and must be set to a valid model name.

Run database migrations against PostgreSQL and create the first key-admin key:

```powershell
alembic upgrade head
python -m scripts.create_initial_keys
```

The bootstrap script prints the raw `key_admin` key once. Store it securely. Use it to create application keys through the admin API. The service does not provide a built-in secret or environment-variable bypass for protected routes.

Start the API:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`/health` is public. All other routes require the `X-API-Key` header and a key with a suitable scope. See [auth.md](./auth.md) for the exact route groups and an important current scope-composition limitation.

## API route groups

| Route(s) | Purpose |
|---|---|
| `GET /health` | Public liveness response. |
| `POST /sync/initial/{candidates,jobs,all}` | Initial import from MySQL. |
| `POST /sync/incremental/{candidates,jobs,all}` | Import source rows updated since the saved sync timestamp. |
| `POST /process-resume/{candidate_id}` | Process one resume. |
| `POST /process-resume/batch` | Sequential resume backfill. |
| `POST /process-resume/batch-parallel` | Concurrent resume download/extraction, serialized LLM structuring. |
| `POST /process-job/{job_id}` | Process one job description. |
| `POST /process-job/batch` | Process jobs awaiting description processing. |
| `POST /process-job/retry-failed` | Retry job rows in `PARSED_ONLY` state. |
| `POST /generate-score/{job_id}` | Generate rule scores for a job and structured resumes. |
| `POST /generate-semantic-score/{job_id}` | LLM-review eligible pairs and fallback-score the remainder. |
| `POST /finalize-score/{job_id}` | Calculate overall scores where rule and semantic scores exist. |
| `GET /jobs/{job_id}/candidates` | Read ranked candidates with pagination/filter/sort parameters. |
| `GET /candidate/{candidate_id}` and `/candidate/{candidate_id}/scores` | Read candidate details and score history. |
| `GET /jobs/{job_id}` | Read job details. |
| `POST /jobs/{job_id}/rescore` | Run rule, semantic, and final scoring in sequence under a Redis lock. |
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

Tests are grouped in `tests/` and cover API-key management, service integrity, skill parsing, rule scoring, similarity, and scoring/ranking behavior. Test database and external-service fixtures are defined in the test setup; provide any required local test infrastructure before running the suite.

## Repository map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI app, router registration, route-group auth dependencies, scheduler lifecycle, health endpoint. |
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
| `app/workers/` | APScheduler jobs for sync, processing, and scoring. |
| `alembic/` | PostgreSQL schema migration history. |
| `scripts/` | Bootstrap API key and score-validation utilities. |
| `tests/` | Automated unit/integration tests. |

## Operational notes

- Redis rate limiting intentionally allows requests if its rate-limit check errors; this keeps authentication available but means the limit is not enforced during that outage. Redis locks and cache/token behavior have separate failure handling; details are in [architecture.md](./architecture.md).
- Resume files are downloaded and parsed in the API/scheduler process. Only PDF and DOCX are accepted.
- Groq calls are external and can be rate-limited; batch flows insert `GROQ_BATCH_DELAY_SECONDS` pauses.
- A coordinated scheduler workflow runs sync, processing, and scoring in dependency order. A renewable Redis lock prevents another replica or manual sync/process/score endpoint from running the same workflow concurrently; Redis must be available for these operations.
- Scheduler outcomes are persisted in `workflow_execution_logs`; the FastAPI lifespan drains the active scheduled workflow before shutdown. Apply `alembic upgrade head` when deploying schema changes.
- A manually stored `override_score` does not replace `overall_score` or the column used to sort ranked candidates in the current implementation.
- Review [auth.md](./auth.md) for current scope behavior, including the score-override endpoint's additional scope check.
