# Architecture and Data Flows

This guide describes the behavior implemented in the repository. The service is a single FastAPI application backed by asynchronous SQLAlchemy sessions. MySQL is the source of candidate/job records; PostgreSQL stores synchronized raw records, processed content, embeddings, score rows, sync cursors, and API-key metadata. Redis supports request controls and cache/budget state. Groq, S3, and Sentence-Transformers are used in processing and scoring.

## At a glance

```text
Client / scheduler
        |
        v
FastAPI routes (app/main.py) -- API-key auth for protected router groups
        |
        +--> Sync services --> MySQL source repositories
        |                     --> PostgreSQL candidate/job content upserts
        |                     --> full job posting-status snapshot + status-only updates
        |                     --> sync_metadata
        |
        +--> Processing services
        |       CandidateRaw --> S3 --> PDF/DOCX extraction --> clean text
        |       JobRaw -------------------------------> clean text
        |                 --> Groq structured extraction + deterministic skills
        |                 --> Sentence-Transformers embedding
        |                 --> resume_processed / job_processed
        |
        +--> Scoring services
                structured resume + structured JD
                --> rule scores + pgvector similarity
                --> selected Groq semantic reviews / fallback values
                --> overall score --> ranked API + Redis cache

APScheduler starts one recurring dispatcher. Due work runs in dependency order:
incremental synchronization, pending record processing, then automatic scoring.
The dispatcher and manual sync/process/score routes share a renewable Redis lock
across application processes.
```

## Application startup

1. `app/config/settings.py` loads settings from environment and `.env` using `pydantic-settings`; `get_settings()` is cached.
2. `app/main.py` constructs the FastAPI app and mounts routers with shared auth dependencies:
   - key administration uses `key_admin`;
   - read routes use `read` or `read_write`;
   - backend/system routes use `read_write`.
3. During FastAPI lifespan startup, the app logs the configured name/environment and starts the APScheduler instance.
4. On lifespan shutdown, it asks APScheduler to stop without waiting for in-flight work.
5. `GET /health` returns basic app status/name/environment and is not mounted under an API-key dependency.

PostgreSQL and MySQL async engines/session factories are defined in `app/database/postgres.py` and `app/database/mysql.py`. FastAPI database dependencies yield and close a session per request. Scheduled services create PostgreSQL sessions directly with `PostgresSessionLocal`.

## Synchronization flow

Candidate and job sync are separate services, both accessible as manual routes and called by the scheduler.

### Initial sync

1. `CandidateSyncService.run_initial_migration()` or `JobSyncService.run_initial_migration()` opens source MySQL and target PostgreSQL sessions.
2. The content queries select:
   - candidates: `active_status = 1`, excluding rejected rows (`is_rejected = 0 OR NULL`);
   - jobs: `job_status = 1` for the existing JD content synchronization.
3. Selected columns are mapped to PostgreSQL `CandidateRaw` or `JobRaw`. PostgreSQL uses `INSERT ... ON CONFLICT` on the source entity ID. Existing raw fields are updated; new records are inserted.
4. After the JD content upsert, job sync fetches every source `job_id` and `jobs_posted_status`, without filtering on `job_status`. PostgreSQL updates only `jobs_posted_status` for matching existing `jobs_raw` records, in batches. This status reconciliation does not insert missing jobs, alter JD content/processing metadata, or trigger extraction or embeddings.
5. For each existing job whose status is not `POSTED`, `job_status_retention` records when that state was first observed. A `POSTED` status clears the timer. Changed jobs have their cached rankings invalidated.
6. Job sync purges due records before updating `sync_metadata`. The sync result count continues to describe content rows passed to the upsert, not status-only updates or purges.

### Incremental sync

1. The sync service reads `sync_metadata.last_sync_time`; if no timestamp exists, it uses the Unix epoch.
2. `to_mysql_naive()` interprets naive timestamps as UTC, converts to `MYSQL_TIMEZONE`, then strips timezone information for the source query.
3. Content synchronization selects changed candidates using the existing active/rejection filters and changed jobs using `job_status = 1 AND updated_at > :since`.
4. Content rows are upserted. After the JD content upsert, job sync again fetches a full, unfiltered job ID/status snapshot and updates only the posting-status field for matching PostgreSQL rows. A posting-status-only change therefore does not require the JD content query to return that job and does not trigger reprocessing.
5. The retention cleanup runs after reconciliation. Once a job has remained in any status other than `POSTED` for 24 hours from its first successful observation, cleanup deletes its `jobs_raw` and `job_processed` rows (including the embedding) and invalidates cached rankings. If the job returns to `POSTED` before the deadline, its timer is canceled. `candidate_job_scores` are deliberately retained for history.
6. The saved cursor is advanced only after the content sync, posting-status reconciliation, and due cleanup succeed. If snapshot retrieval or validation fails, the status update is not applied and the cursor is not advanced. Jobs absent from PostgreSQL are not created by status reconciliation; the existing content query remains responsible for inserting JD records.

The MySQL source schema is external to this repository. The expected table names and selected columns are explicit in `app/repositories/mysql/candidate_repository.py` and `job_repository.py`. PostgreSQL raw records retain sync and processing flags; the sync upsert does not reset those flags when a source row changes. Hash checks prevent unnecessary reprocessing when a process endpoint is run, but the automatic pending batches select rows whose processing flag is false. Processing batches claim records with a single `UPDATE ... RETURNING` statement whose selection uses `FOR UPDATE SKIP LOCKED`; each raw row records its claim owner and timestamp. Claims older than `PROCESSING_CLAIM_TIMEOUT_MINUTES` can be recovered by a later worker.

`jobs_posted_status` is the single scoring-eligibility condition: only the exact value `POSTED` is eligible. The `job_status` filter above remains part of the existing JD content query; it is not an additional scoring condition. Posting-status reconciliation preserves historical rows and scores and does not change `jd_processed`, JD content, or embeddings.

The retention clock starts when the new code first observes a non-`POSTED` status in a successful full snapshot; the current MySQL sync does not persist a source expiration timestamp. Thus already-expired local rows start their 24-hour grace period on their first successful reconciliation after this migration. Jobs in the grace period are not processed: batch, retry, and single-job processing all require `POSTED`. Retained `candidate_job_scores` continue to reference the old `job_id`, but the deleted local JD metadata is no longer available for joining; a reposted job with a new ID is a separate record.

### Sync endpoints

- `POST /sync/initial/candidates`
- `POST /sync/initial/jobs`
- `POST /sync/initial/all`
- `POST /sync/incremental/candidates`
- `POST /sync/incremental/jobs`
- `POST /sync/incremental/all`

The `all` endpoints invoke the candidate service and then the job service sequentially. There is no cross-database distributed transaction.

## Resume processing flow

### Single candidate

1. `ResumeProcessingService.process_candidate(candidate_id)` loads `CandidateRaw`.
2. Missing records return `not_found`; missing resume URL or filename returns `no_resume`.
3. `S3Service` gets an S3 key from the URL path (or uses the supplied string as the key) and downloads the configured bucket object.
4. `extract_text()` selects PDF (`pypdf`) or DOCX (`docx2txt`) extraction by filename extension. Other extensions produce `UNSUPPORTED_FORMAT`.
5. Text is cleaned by removing null/control characters, compressing spaces, normalizing excessive blank lines, and trimming.
6. SHA-256 of the downloaded bytes is compared to the stored resume hash. An unchanged file is skipped and `CandidateRaw.resume_processed` is set true.
7. `ResumeExtractor` sends text to the Groq client. `prepare_for_llm()` preserves the beginning and end if input exceeds 24,000 characters, omitting the middle.
8. The extractor merges LLM skills with deterministic skill detection and canonicalization from `skill_parser.py`.
9. If structured output exists, an embedding is generated from cleaned text. Embedding failure is logged and does not discard the structured extraction.
10. The service writes raw/cleaned text, JSON, embedding (if generated), hash, status, error, and processing time to `resume_processed`. The raw candidate is marked processed only after structured extraction succeeds; `PARSED_ONLY`, failed, and unsupported records remain pending for a later retry.

Stored parse statuses include `STRUCTURED`, `PARSED_ONLY`, `UNSUPPORTED_FORMAT`, and `FAILED`. `PARSED_ONLY` means text was extracted and saved but Groq structuring did not succeed. A same-hash `PARSED_ONLY` record is retried rather than treated as unchanged.

### Batch candidates

- `POST /process-resume/batch` and the scheduled processing job process pending candidates sequentially.
- The pending query selects `resume_processed = false` (including incomplete parsed/failed records) and a non-null resume URL. The per-candidate method still rejects a missing filename.
- Each candidate is isolated by an exception handler, and the batch waits `GROQ_BATCH_DELAY_SECONDS` after each attempt.
- `POST /process-resume/batch-parallel` has two phases: S3 download/extraction/cleaning is run concurrently (semaphore limit 5 via worker threads); Groq structuring and embedding remain sequential with the configured delay.

## Job-description processing flow

1. `JobProcessingService.process_job(job_id)` loads `JobRaw` and checks that its current `jobs_posted_status` is `POSTED`; missing jobs return `not_found`, and other statuses return `job_not_eligible`.
2. SHA-256 of the original description is compared to `JobProcessed.jd_hash`. An unchanged description with structured output is skipped and `jd_processed` is set true; a same-hash `PARSED_ONLY` row is retried.
3. The description is cleaned and passed through `JDExtractor`, which uses the Groq client and a 24,000-character input preparation limit that retains head and tail.
4. Deterministic known-skill extraction supplements required skills but deliberately excludes skills categorized as preferred by the LLM. Skills are normalized/deduplicated.
5. For sufficiently long descriptions (at least 150 characters) with structured output but no required skills, `skills_extraction_uncertain` is set.
6. A Sentence-Transformers embedding is generated if structured output exists. Embedding failure is logged while the structured result remains stored.
7. Posting status is checked again before saving the generated result; if it changed away from `POSTED`, the result is discarded.
8. Otherwise, `JobProcessed` receives cleaned text, structured JSON, embedding, hash, status, error, uncertainty flag, and processing timestamp.
9. The raw job is marked `jd_processed = true` only when structured extraction succeeds. A `PARSED_ONLY` row remains pending and is retried by scheduled/manual batch processing or `/process-job/retry-failed` while its job remains `POSTED`.

`POST /process-job/batch` processes posted raw jobs that are pending or have failed/incomplete extraction, with a non-null description, sequentially and with the same configured delay. `POST /process-job/retry-failed` and `POST /process-job/{job_id}` also skip non-posted jobs.

## Skill extraction and normalization

`app/parsers/skill_parser.py` supplies canonical names and aliases (for example `postgres` to `PostgreSQL`, `k8s` to `Kubernetes`, and `js` to `JavaScript`). Known skills are matched as bounded tokens so that distinct names such as Java and JavaScript are not treated as identical. LLM-provided skills are merged with deterministic findings and de-duplicated case-insensitively.

Resume skills are used as candidate evidence. Job required and preferred skills remain separate. Rule scoring uses required skills for the base ratio and gives a limited preferred-skill bonus.

## Embeddings and backfill

`EmbeddingService` loads one process-wide Sentence-Transformers model on first service initialization. It requests normalized embeddings and returns lists sized by the configured model dimensions. Empty text yields a zero vector.

Embeddings are generated during successful resume/JD structuring. The backfill endpoints select processed rows with structured JSON and a null embedding, generate vectors in chunks of 32, and commit per chunk:

- `POST /embeddings/backfill/resumes`
- `POST /embeddings/backfill/jobs`

PostgreSQL uses pgvector. Rule scoring queries cosine similarity for all embedded structured resumes in one SQL statement using `<=>`; this similarity is stored on the score row as a 0–100 auxiliary value.

## Scoring flow

Scoring is for a job against the set of candidates with structured resumes.

### 1. Rule score

`RuleScoringService.score_job_against_all_candidates(job_id)` requires a raw job and a processed job with structured JSON. For each structured resume with a corresponding raw candidate it computes:

- **Skills:** required-skill match percentage; preferred matches can add up to 15 points, with the result capped at 100. If no required skill is present, score is 100 unless extraction is flagged uncertain, in which case it is 50.
- **Experience:** 100 when within range; unknown candidate experience is 50; each year below the minimum subtracts 30 points; each year above the maximum subtracts 10 points. If the job has no minimum, it returns 100.
- **Education:** 100 if any normalized candidate degree matches a requirement by substring; 40 when unverifiable or no requirement match.
- **Location:** remote or exact city is 100; same state is 70; same country is 50 (30 for onsite); no data is 50 (30 for onsite); mismatch is 30 (20 for onsite).

Rule score is the weighted mean of active dimensions. Skills are active when the JD has required skills and extraction confidence is not `no_requirement_stated`; experience is active when a minimum is specified; education is active when requirements exist; location is always active. If active weights sum to zero, the code uses 50. Configured weights are `SKILLS_WEIGHT`, `EXPERIENCE_WEIGHT`, `EDUCATION_WEIGHT`, and `LOCATION_WEIGHT`.

Per-pair component scores, evidence, matched/missing skills, and embedding similarity are upserted to `candidate_job_scores`.

### 2. Semantic score

`SemanticScoringService` considers score rows for the job where `rule_score` exists and `semantic_score` is null. It ranks pending pairs by the mean of rule score and embedding similarity, selects up to `SEMANTIC_REVIEW_TOP_N_PER_JOB` whose rule score meets `SEMANTIC_REVIEW_MIN_RULE_SCORE`, and sends those pairs' structured JSON to Groq for a 0–100 semantic score, strengths, weaknesses, and recommendation.

Eligible rows are claimed with `FOR UPDATE SKIP LOCKED` to reduce duplicate work across concurrent workers. LLM review calls are made one at a time with `GROQ_BATCH_DELAY_SECONDS`. Remaining pairs receive a deterministic fallback score that blends rule score and embedding similarity; the embedding influence rises from 20% to 50% as rule score rises from 0 to 100. If one input is missing, the available input is used. LLM-reviewed and fallback rows are marked with `score_source` values and `llm_reviewed`.

If a semantic call fails, that score may remain null and is not finalized until a later successful semantic pass.

### 3. Final score and ranking

`FinalScoringService.finalize_scores_for_job()` finalizes rows with both rule and semantic scores:

```text
overall_score =
    rule_score * RULE_SCORE_WEIGHT
  + semantic_score * SEMANTIC_SCORE_WEIGHT
```

The code does not normalize these two weights. The endpoint invalidates cached rankings for the job after committing.

`GET /jobs/{job_id}/candidates` returns overall-scored rows, optional `min_score`, pagination, and sorting by `overall_score`, `rule_score`, `semantic_score`, or `experience_score`. Unknown sort fields fall back to `overall_score`. Results include component scores, evidence, skills, recommendation, score source, and override metadata. The complete matching set is loaded before in-memory pagination. Inactive jobs return no current rankings; posting status is refreshed before cache lookup and rechecked before a result is returned.

Redis caches ranking response variants by job, page, page size, minimum score, sort field, and sort order. Cache errors are logged and the request falls back to PostgreSQL. Rescore/finalize, manual override, and posting-status changes invalidate variants for the job.

### Manual score override behavior

`PATCH /candidate/{candidate_id}/scores/{job_id}` stores `override_score`, note, actor name, timestamp, and `score_source=manual_override`. In the current implementation, this does not update `overall_score`; ranking filters and sorting continue to use `overall_score`. Treat the override as separately recorded metadata, not as the effective ranking score.

## Automatic scoring and manual rescore

`AutoScoringService` selects only jobs with `jd_processed = true`, `jobs_posted_status = 'POSTED'`, and candidate pairs missing an overall score. It prioritizes jobs with the fewest remaining candidate pairs and limits each cycle to `MAX_JOBS_PER_SCORING_CYCLE`. Rule, semantic, and final scoring services independently check the current posting status. Finalization refreshes the status again before commit and rolls back if the job is no longer posted. If `DAILY_TOKEN_LIMIT` budget appears insufficient, the cycle is skipped.

`POST /jobs/{job_id}/rescore` performs those same three operations for one job. It checks the Groq budget and shares the workflow Redis lock with scheduled work and other manual sync/process/score endpoints. Insufficient budget returns HTTP 429; a busy workflow returns HTTP 409, and unavailable lock coordination returns HTTP 503.

## Scheduled jobs

The application starts one APScheduler dispatcher that checks due stages every minute:

| Stage | Interval setting | Work |
|---|---|---|
| Incremental sync | `SYNC_INTERVAL_MINUTES` (default 2) | Candidate sync followed by job sync and due non-posted-JD cleanup. |
| Auto processing | `AUTO_PROCESSING_INTERVAL_MINUTES` | Sync first, then sequential resume batch followed by a job batch for posted JDs only. |
| Auto scoring | `AUTO_SCORING_INTERVAL_MINUTES` | Sync and processing first, then score only posted jobs. |

Intervals are measured from each stage's last completed attempt and stored in Redis, so separate application processes share cadence state and restarts do not reset it. A due downstream stage runs its prerequisites even when those stages are not otherwise due, so those stages may run more often than their configured intervals. The dispatcher itself has `max_instances=1`; a renewable Redis lock additionally prevents concurrent scheduled workflows across replicas and conflicts with manual sync, processing, and scoring routes. Manual requests receive HTTP 409 when another workflow owns the lock and HTTP 503 when lock coordination is unavailable. The lock is released only by its owner and is renewed while work is active.

An exception in a pipeline stage stops later stages for that tick and is logged; the next dispatcher tick retries stages that have not completed. Per-record failures stay identified in batch summaries and cause due scoring to be deferred; scoring is retried at its next configured interval after the prerequisite processing pass. `PARSED_ONLY` resume and JD records remain pending for retry. Due scheduler runs are persisted in `workflow_execution_logs` with start/completion times, overall status, stage summaries, and errors; lock contention is recorded as skipped, while idle dispatcher ticks are omitted. Scheduled execution does not authenticate through HTTP routes.

During shutdown, the FastAPI lifespan pauses APScheduler and waits for active coordinated pipeline tasks to finish before shutting the scheduler down. Batch processors and single-record processing endpoints both use PostgreSQL claims. Batch claims are renewed before each item; success and normal failure paths release them, and abandoned claims become eligible after the configured timeout. Set `PROCESSING_CLAIM_TIMEOUT_MINUTES` longer than the expected duration of one record-processing attempt. Apply all Alembic migrations before deploying code that uses these claim columns or the execution log table.

## Data model

All target tables are PostgreSQL tables defined in `app/database/models/` and managed by Alembic migrations.

| Table | Role |
|---|---|
| `candidate_raw` | Source candidate fields, location/contact metadata, sync flags, `resume_processed`, resume claim owner/time. |
| `jobs_raw` | Source job fields/description, sync flags, `jd_processed`, JD claim owner/time. |
| `job_status_retention` | First successful local observation time for a non-`POSTED` job, used for the 24-hour purge. |
| `sync_metadata` | Last successful sync cursor per entity (`candidate`, `job`). |
| `resume_processed` | Extracted/cleaned resume text, structured JSON, vector, content hash, parse status/error/time. |
| `job_processed` | Cleaned JD, structured JSON, vector, JD hash, extraction-uncertainty flag, parse status/error/time. |
| `candidate_job_scores` | Rule/semantic/overall scores, component evidence, LLM review fields, source, override audit data. |
| `api_keys` | API-key hash/prefix, scope, status, creator, rate limit, and lifecycle timestamps. |
| `workflow_execution_logs` | Scheduler run start/completion, overall outcome, stage summaries, and failure details. |

Structured extraction JSON and several list/evidence values are stored as text containing JSON rather than as native JSON columns. Candidate/job identifiers in processed and score tables are not declared as foreign keys in the ORM models. API-key `created_by_id` is a self-reference.

## Redis and external services

- **Redis async client:** fixed-window per-key rate-limit counter, distributed workflow lock, ranked-candidate cache.
- **Redis sync client:** daily Groq token usage; it is separate because Groq extraction may run from a worker thread.
- **Token accounting:** counts Groq response `total_tokens`, stores a per-calendar-date counter, and expires it after two days. The configured budget check is an application-level gate, not a reservation system.
- **Groq:** JSON-mode chat completion for resume/JD extraction and semantic review; rate-limit errors are retried up to three times with increasing 15-second multiples. Token accounting errors are logged without failing the Groq call.
- **AWS S3:** resume object download using configured credentials, region, and bucket.
- **Sentence-Transformers:** normalized local model embeddings.
- **Logging:** Loguru writes to console and `logs/app.log`, rotates at 10 MB, retains 30 days, and compresses rotated files.

## Migrations and tests

`alembic/env.py` loads the PostgreSQL URL from application settings and uses model metadata for migration context. Apply schema revisions with `alembic upgrade head`. Migration files under `alembic/versions/` capture the evolving raw/processed, vector, score, API-key, and override schema.

Run automated tests with `python -m pytest -q`. Current test modules cover API-key management, scoring/ranking, scoring service integrity, similarity conversion, rule-engine behavior, and skill parsing.

## Implementation caveats to keep in mind

- API route scope checks are intersection-based. `read_write` expands to read/write permissions for read routes, but `key_admin` is a separate scope. The score-admin router is mounted under `read_write`, while its override handler additionally requires `key_admin`; no single currently-valid key scope satisfies both dependencies. See [auth.md](./auth.md).
- A key with only `write` is valid in storage but does not satisfy either mounted read or backend router dependency (`read_write` is required for backend routes).
- The manual override value does not affect the current ranking calculation.
- Source sync upserts do not reset processing flags; changed source data may need explicit reprocessing if its corresponding raw flag is already true.
- Redis rate-limit failures are fail-open. If Redis token-usage reads fail, the code reports zero used tokens, so the budget gate may allow work; the budget is not an atomic reservation. Neither mechanism should be treated as a hard distributed quota.
- Redis stores the scheduler's due-stage timestamps and coordinates active work across replicas. Redis availability is required for scheduler and manual workflow execution.
- PostgreSQL processing claims are recovered after `PROCESSING_CLAIM_TIMEOUT_MINUTES`; choose a timeout longer than the longest expected individual processing attempt.
