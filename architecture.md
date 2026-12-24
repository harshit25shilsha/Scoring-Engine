# Architecture and Data Flows

> [!IMPORTANT]
> **Deployment integration flag:** This branch introduces:
>
> - A new `resume_span_embeddings` PostgreSQL table.
> - A one-time existing-resume span-embedding backfill.
> - Separate API and standalone worker process topology.
> - Workflow progress/deadline fields.
> - A scheduler enablement sequence that must occur after staging verification.
>
> Deploying only the Python code without the migration/backfill and
> API/worker separation is incomplete.

This guide describes the behavior implemented in the repository. The service is a single FastAPI application backed by asynchronous SQLAlchemy sessions. MySQL is the source of candidate/job records; PostgreSQL stores synchronized raw records, processed content, embeddings, score rows, sync cursors, and API-key metadata. Redis supports request controls and cache/budget state. Groq, S3, and Sentence-Transformers are used in processing and scoring.

## At a glance

```text
Client / scheduler
        |
        v
FastAPI routes (app/main.py) -- API-key auth for protected router groups
        |
        v
PostgreSQL workflow_runs queue --> leased worker --> sync / processing / scoring services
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

When enabled, APScheduler starts one recurring dispatcher and enqueues due work.
Long-running manual endpoints also enqueue work and return a run ID. PostgreSQL persists queue
state/results and workers recover expired leases. Redis locks are scoped to source synchronization,
individual resume/job processing, or individual scoring jobs. Independent scoring jobs can run
concurrently up to `MAX_CONCURRENT_SCORING_JOBS`; lock contention requeues work instead of
rejecting the HTTP request.
```

## Application startup

1. `app/config/settings.py` loads settings from environment and `.env` using `pydantic-settings`; `get_settings()` is cached.
2. `app/main.py` constructs the FastAPI app and mounts routers with shared auth dependencies:
   - key administration uses `key_admin`;
   - read routes use `read` or `read_write`;
   - backend/system routes use `read_write`.
3. During FastAPI lifespan startup, the app starts the in-process queue worker when `WORKFLOW_WORKER_ENABLED=true`. It starts APScheduler only when `WORKFLOW_SCHEDULER_ENABLED=true` (false by default).
4. On lifespan shutdown, the app stops enabled background services; interrupted work is requeued or recovered through its lease. With Uvicorn `--reload`, editing a watched file therefore interrupts in-process work and starts a retry after reload. For a stable single-terminal local run, start Uvicorn without `--reload`.
5. `GET /health` returns basic app status/name/environment and is not mounted under an API-key dependency.

PostgreSQL and MySQL async engines/session factories are defined in `app/database/postgres.py` and `app/database/mysql.py`. FastAPI database dependencies yield and close a session per request. Scheduled services create PostgreSQL sessions directly with `PostgresSessionLocal`.

## Synchronization flow

Candidate and job sync are separate services, both accessible as manual routes and called by the scheduler.

### Initial sync

1. `CandidateSyncService.run_initial_migration()` or `JobSyncService.run_initial_migration()` opens source MySQL and target PostgreSQL sessions.
2. The content queries select:
   - candidates: `active_status = 1`; the legacy `is_rejected` column does not filter content sync;
   - jobs: `job_status = 1 AND jobs_posted_status = 'POSTED'`.
3. Selected columns are mapped to PostgreSQL `CandidateRaw` or `JobRaw`. PostgreSQL uses `INSERT ... ON CONFLICT` on the source entity ID. Existing raw fields are updated; new records are inserted.
4. Candidate sync pages through every source `candidate_id`, `active_status`, `available_for_work`, and `profile_completeness`, without filtering on status. It updates these eligibility fields for matching `candidate_raw` rows and invalidates rankings for jobs scored against candidates whose eligibility changed. Missing or NULL values in these three eligibility fields remain ineligible.
5. After the JD content upsert, job sync pages through job IDs plus `job_status` and `jobs_posted_status` metadata. PostgreSQL updates those fields for matching `jobs_raw` records in batches, without triggering JD extraction.
6. For each existing job that is inactive or whose posting status is not `POSTED`, `job_status_retention` records when that ineligible state was first observed. An active `POSTED` status clears the timer. Changed jobs have their cached rankings invalidated.
7. Job sync purges due records before updating `sync_metadata`. The sync result count continues to describe content rows passed to the upsert, not status-only updates or purges.

### Incremental sync

1. The sync service reads `sync_metadata.last_sync_time`; if no timestamp exists, it uses the Unix epoch.
2. `to_mysql_naive()` interprets naive timestamps as UTC, converts to `MYSQL_TIMEZONE`, then strips timezone information for the source query.
3. Content synchronization selects changed candidates using the existing active/rejection filters and changed job content only when `job_status = 1`, `jobs_posted_status = 'POSTED'`, and `updated_at > :since`.
4. Candidate rows are upserted, then candidate sync fetches a full, unfiltered candidate ID/status/availability/completeness snapshot and updates eligibility for existing local candidates. A status-only change is reconciled even if the candidate is excluded from content sync.
5. Incremental job content sync upserts only active `POSTED` jobs. A separate keyset-paged query reads only IDs and eligibility metadata for all changed jobs; it updates matching PostgreSQL rows without fetching excluded JD content. A periodic full metadata snapshot reconciles the same fields for existing rows.
6. The retention cleanup runs after job reconciliation. Once a job has remained inactive or non-`POSTED` for 24 hours from its first successful observation, cleanup deletes its `jobs_raw` and `job_processed` rows (including the embedding) and invalidates cached rankings. If the job becomes active and `POSTED` before the deadline, its timer is canceled. `candidate_job_scores` are deliberately retained for history.
7. Each entity's saved cursor is advanced only after its content sync and status reconciliation succeed; the job cursor additionally waits for due cleanup. If a snapshot retrieval or validation fails, its status update is not applied and its cursor is not advanced. Status snapshots are keyset-paged to bound memory.
8. Periodic source-ID reconciliation checks both directions. Local entities absent from MySQL are soft-deactivated and retained with their score history; active source entities missing locally, or previously soft-deactivated, are re-upserted.
9. A separate daily paged S3 metadata check compares each processed resume's stored object fingerprint with the current ETag/last-modified/size fingerprint. Changed objects are marked pending for the normal resume-processing flow, which downloads and hashes content before reprocessing.

The MySQL source schema is external to this repository. The expected table names and selected columns are explicit in `app/repositories/mysql/candidate_repository.py` and `job_repository.py`. When an updated source row is upserted, candidate/job processing flags are reset and all dependent scores are invalidated. The next processing/scoring pass rebuilds derived data; content hashes skip expensive extraction when the underlying file or description is unchanged. Processing batches claim records with a single `UPDATE ... RETURNING` statement whose selection uses `FOR UPDATE SKIP LOCKED`; each raw row records its claim owner and timestamp. Claims older than `PROCESSING_CLAIM_TIMEOUT_MINUTES` can be recovered by a later worker.

Job scoring eligibility requires both `job_status = true` and the exact `jobs_posted_status = 'POSTED'`. The status-only reconciliation updates both source fields so an already-imported job cannot remain scoreable after becoming inactive or non-POSTED. It preserves JD content and processing state until the 24-hour retention cleanup; candidate score rows remain as history.

Candidate eligibility fields are reconciled from the full MySQL snapshot during initial and incremental sync. A candidate is processed, scored, or returned in ranked results only when `active_status=true`, `available_for_work=true`, and `profile_completeness=COMPLETE`; missing or NULL values in these three fields are ineligible. The legacy `is_rejected` column is not an eligibility filter. The two new source fields are stored in nullable `candidate_raw` columns by the `b1c4a9d8e2f0` Alembic migration. Eligibility changes invalidate cached rankings for every job that has a score row for that candidate.

The retention clock starts when code first observes an inactive or non-`POSTED` job in a successful reconciliation; the current MySQL sync does not persist a source expiration timestamp. Thus already-ineligible local rows start their 24-hour grace period on their first successful reconciliation after this behavior is deployed. Jobs in the grace period are not processed or scored. Retained `candidate_job_scores` continue to reference the old `job_id`, but the deleted local JD metadata is no longer available for joining; a reposted job with a new ID is a separate record.

### Sync endpoints

- `POST /sync/initial/candidates`
- `POST /sync/initial/jobs`
- `POST /sync/initial/all`
- `POST /sync/incremental/candidates`
- `POST /sync/incremental/jobs`
- `POST /sync/incremental/all`

The `all` endpoints invoke the candidate service and then the job service sequentially. There is no cross-database distributed transaction.

## Fresh database bootstrap (staging/production)

The initial sync and processing calls are operator-run API requests after the application is ready; the FastAPI lifespan does not invoke them automatically. For a newly provisioned PostgreSQL database:

1. Start the API and ensure a queue worker is running. Keep `WORKFLOW_SCHEDULER_ENABLED=false` on the designated scheduler instance during bootstrap.
2. Call `POST /sync/initial/all` once and poll `GET /workflow-runs/{run_id}` until the run succeeds. This imports the initial candidate and job records from MySQL.
3. Call `POST /process-resume/batch-parallel` and wait for its workflow to reach a terminal status. Resume downloads/extraction run first.
4. Call `POST /process-job/batch` and wait for its workflow to reach a terminal status. Only pending, active, posted jobs with descriptions are processed.
5. Enable `WORKFLOW_SCHEDULER_ENABLED=true` on one designated instance and restart it. Normal incremental sync, processing, and scoring then follow their configured intervals.

Do not call `POST /sync/initial/all` on each application restart or deployment; it is for initializing a fresh target database. For an existing database, retain its data and use incremental sync or the scheduled sync stage.

## Resume processing flow

### Single candidate

1. `ResumeProcessingService.process_candidate(candidate_id)` loads `CandidateRaw`.
2. Missing records return `not_found`; missing resume URL or filename returns `no_resume`.
3. `S3Service` derives the bucket and decoded key from standard S3 URLs (including `s3://` URIs). Raw keys and custom-host URLs use `AWS_BUCKET_NAME` as the bucket.
4. `extract_text()` selects PDF (`pypdf`) or DOCX (`docx2txt`) extraction by filename extension. Other extensions produce `UNSUPPORTED_FORMAT`.
5. Text is cleaned by removing null/control characters, compressing spaces, normalizing excessive blank lines, and trimming.
6. S3 object metadata is periodically checked for changes, including when the MySQL resume URL is unchanged. Processing stores a fingerprint of the S3 ETag, last-modified time, and object size; SHA-256 of downloaded bytes remains the content-level check. An unchanged file is skipped and `CandidateRaw.resume_processed` is set true.
7. `ResumeExtractor` sends text to the Groq client. `prepare_for_llm()` preserves the beginning and end if input exceeds 24,000 characters, omitting the middle.
8. The extractor merges LLM skills with the known-skill vocabulary in `skill_parser.py` as a fast path. Work-history entries include start/end dates where present, and explicitly open-ended experience totals are flagged as lower bounds.
9. If structured output exists, an embedding is generated from cleaned text. Embedding failure is logged and does not discard the structured extraction.
10. The service writes raw/cleaned text, JSON, embedding (if generated), hash, status, error, and processing time to `resume_processed`. `PARSED_ONLY` and transient `FAILED` records remain pending with a 30-minute per-record retry cooldown. Confirmed missing S3 objects and unsupported formats are marked terminal until the source URL/filename changes or a manual single-candidate retry is submitted.

If extraction produces no non-whitespace text, the service records `FAILED` with an explanatory `parse_error` and does not call the resume LLM extractor or embedding model. The PDF parser extracts embedded text only; it does not OCR scanned/image-only pages. Existing rows incorrectly marked `STRUCTURED` before this guard was added must be marked pending (for example, set `candidate_raw.resume_processed = false`) to be retried.

Stored parse statuses include `STRUCTURED`, `PARSED_ONLY`, `UNSUPPORTED_FORMAT`, `SOURCE_MISSING`, and `FAILED`. `PARSED_ONLY` means text was extracted and saved but Groq structuring did not succeed. A same-hash `PARSED_ONLY` record is retried after its cooldown rather than treated as unchanged.

### Batch candidates

- `POST /process-resume/batch` processes pending candidates sequentially. The scheduled job uses the same two-phase approach as the parallel endpoint.
- The pending query selects `resume_processed = false` (including incomplete parsed/failed records) and a non-null resume URL. The per-candidate method still rejects a missing filename.
- Each candidate is isolated by an exception handler, and the batch waits `GROQ_BATCH_DELAY_SECONDS` after each attempt.
- `POST /process-resume/batch-parallel` and the scheduled job have two phases: S3 download/extraction/cleaning is run concurrently (semaphore limit 5 via worker threads); Groq structuring and embedding remain sequential with the configured delay.

## Job-description processing flow

1. `JobProcessingService.process_job(job_id)` loads `JobRaw` and checks that `job_status` is active and `jobs_posted_status` is `POSTED`; missing jobs return `not_found`, and inactive or other-status jobs return `job_not_eligible`.
2. SHA-256 of the original description is compared to `JobProcessed.jd_hash`. An unchanged description with structured output is skipped and `jd_processed` is set true; a same-hash `PARSED_ONLY` row is retried.
3. The description is cleaned and passed through `JDExtractor`, which uses the Groq client and a 24,000-character input preparation limit that retains head and tail.
4. The LLM classifies explicit required and preferred JD skills separately; the known-skill vocabulary is not used to promote arbitrary mentions to required. Both lists are normalized and deduplicated.
5. For sufficiently long descriptions (at least 150 characters) with structured output but no required skills, `skills_extraction_uncertain` is set.
6. A Sentence-Transformers embedding is generated if structured output exists. Embedding failure is logged while the structured result remains stored.
7. Posting status is checked again before saving the generated result; if it changed away from `POSTED`, the result is discarded.
8. Otherwise, `JobProcessed` receives cleaned text, structured JSON, embedding, hash, status, error, uncertainty flag, and processing timestamp.
9. The raw job is marked `jd_processed = true` only when structured extraction succeeds. A `PARSED_ONLY` row remains pending and is retried by scheduled/manual batch processing or `/process-job/retry-failed` while its job remains `POSTED`.

`POST /process-job/batch` processes active, posted raw jobs that are pending or have failed/incomplete extraction, with a non-null description, sequentially and with the same configured delay. `POST /process-job/retry-failed` and `POST /process-job/{job_id}` also skip inactive or non-posted jobs.

## Skill extraction, matching, and evidence

The LLM-extracted resume and JD skill lists are the primary source; the alias/known-skill tables in `app/parsers/skill_parser.py` are a fast path, not the domain vocabulary. Generic Unicode folding, punctuation/version normalization, exact token checks, and configurable fuzzy matching handle spelling and formatting variants. The scorer also compares job-skill and candidate-skill/resume-span embeddings using `SKILL_MATCH_SIMILARITY_THRESHOLD` and `SKILL_EVIDENCE_SIMILARITY_THRESHOLD`.

Before a skill is marked missing, scoring searches the full resume text, split into bounded text spans. The stored `candidate_job_scores.evidence` JSON records matched/missing skills, semantic matches, matching spans, and the closest searched span with its similarity and threshold. Similarity is evidence, not a guarantee of equivalence; thresholds should be calibrated on representative resumes and JDs. Skills listed as both required and preferred are counted once as required.

When both required and preferred skills exist, `PREFERRED_SKILLS_WEIGHT` controls the share of the skill score assigned to preferred coverage, subject to `PREFERRED_SKILLS_WEIGHT_MAX`. With preferred skills only, the score is their coverage; with no JD skill requirements, the dimension is inactive.

## Embeddings and backfill

`EmbeddingService` loads one process-wide Sentence-Transformers model on first service initialization. It requests normalized embeddings and returns lists sized by the configured model dimensions. At the service level, empty text yields a zero vector; resume processing rejects empty extracted text before calling the embedding service.

Embeddings are generated during successful resume/JD structuring. The backfill endpoints select processed rows with structured JSON and a null embedding, generate vectors in chunks of 32, and commit per chunk:

- `POST /embeddings/backfill/resumes`
- `POST /embeddings/backfill/jobs`

PostgreSQL uses pgvector. Rule scoring queries cosine similarity for all embedded structured resumes in one SQL statement using `<=>`; this similarity is stored on the score row as a 0–100 auxiliary value. Skill-level similarities are calculated from the existing local Sentence-Transformers model at scoring time and use configurable thresholds.

## Scoring flow

Scoring is for a job against the set of candidates with structured resumes.

### 1. Rule score

`RuleScoringService.score_job_against_all_candidates(job_id)` requires a posted raw job, a processed job with structured JSON, and a candidate meeting all three eligibility conditions (`active_status=true`, `available_for_work=true`, `profile_completeness=COMPLETE`). Ineligible candidates are excluded from resume selection and embedding similarity. For each eligible structured resume it computes:

- **Skills:** when both lists exist, required coverage and preferred coverage are blended using the configured preferred-skill weight. An empty JD skill section returns 100 as a component value but does not activate the dimension; uncertain extraction uses `SKILL_UNCERTAIN_SCORE`.
- **Experience:** total years are derived from dated work periods by merging overlaps; current roles end at the current month, and internships are included. A stated open-ended total is a lower bound. Unknown experience, unverified-history caps, and range penalties are controlled by settings.
- **Education:** 100 if a normalized candidate degree matches a requirement by substring; `EDUCATION_UNVERIFIABLE_SCORE` is used when the requirement cannot be verified. No education requirement deactivates the dimension.
- **Location:** normalized candidate profile location is compared with one or more JD locations. Remote, exact-city, region, same-country, unknown, and mismatch scores are settings-driven. Accent folding and `LOCATION_ALIASES` are generic; there are no built-in country-specific city aliases. A missing JD location deactivates the dimension.
- **Role relevance:** the resume extractor assigns role families to work-history entries, the headline, and projects. `assess_role()` compares those families with the job family, weighting dated work history, headline title, and responsibilities. A role family mismatch is not inferred from skill overlap.
- **Project relevance:** projects are classified by their stored role family or by their name, description, technologies, and responsibilities. Project relevance is scored independently from work history.
- **Profile alignment:** the candidate's current designation and overview are classified by local embedding similarity against the configured role-family descriptions. A designation that meets `PROFILE_FAMILY_MIN_SIMILARITY` is authoritative; the overview is used only when the designation does not produce a sufficiently strong match. This produces a separate `profile_alignment` score. It is intentionally independent of the resume headline/work-history role assessment.
- **Employment stability:** short stints, job changes, career gaps, and progression are assessed from dated work history. Stability and progression are separate rule dimensions.

Rule score is the weighted mean of active dimensions. Skills are active when required or preferred skills exist; experience is active when either end of the JD experience range exists; education is active when requirements exist; location is active only when the JD supplies a place or an explicit remote constraint. Role, project, profile, stability, and progression dimensions activate only when their evidence is available. Active dimensions are renormalized over the category-specific weights returned by `category_weights()`; the default `CATEGORY_WEIGHTS` override is `{}`. If no dimension is active, `NO_ACTIVE_DIMENSIONS_SCORE` is used.

The job's extracted `role_family` selects its category weight profile. `profile_role.py` caches designation/overview classification in-process, and `PROFILE_ROLE_CACHE_SIZE` bounds that cache. A profile classification failure is non-fatal: the profile dimension is omitted and the rule score continues.

Rule scoring selects only ready candidate-job pairs without a rule score. It inserts missing rows or fills rows whose rule score is null, leaving completed rule and semantic results untouched. Per-pair component scores, evidence, matched/missing skills, and embedding similarity are persisted in batches to `candidate_job_scores`.

### 2. Semantic score

`SemanticScoringService` considers score rows for the job where the candidate meets all three eligibility conditions, `rule_score` exists, and `semantic_score` is null. It ranks pending pairs by the mean of rule score and embedding similarity, selects up to `SEMANTIC_REVIEW_TOP_N_PER_JOB` whose rule score meets `SEMANTIC_REVIEW_MIN_RULE_SCORE`, and sends the structured profile, full resume text, and verified skill facts to Groq for a 0–100 semantic score, strengths, weaknesses, structured skill claims, and recommendation. Candidate eligibility is rechecked before persisting semantic results.

The review guard validates statements that name job skills against structured claims and the rule scorer's present/absent facts. It does not infer a claim's polarity from English negation words; unsupported or conflicting skill statements are removed.

Eligible rows are claimed with `FOR UPDATE SKIP LOCKED` to reduce duplicate work across concurrent workers. LLM review calls are made one at a time with `GROQ_BATCH_DELAY_SECONDS`. Pairs outside the LLM review limit, and pairs whose LLM review fails, receive a deterministic fallback score that blends rule score and embedding similarity; the embedding influence varies between `FALLBACK_EMBEDDING_BASE_WEIGHT` and `FALLBACK_EMBEDDING_MAX_WEIGHT` as rule score rises from 0 to 100. If one input is missing, the available input is used. LLM-reviewed and fallback rows are marked with `score_source` values and `llm_reviewed`. If a pair cannot be completed by either path, it remains pending for a later scoring pass.

### 3. Final score and ranking

`FinalScoringService.finalize_scores_for_job()` finalizes rows with both rule and semantic scores:

```text
overall_score =
    rule_score * RULE_SCORE_WEIGHT
  + semantic_score * SEMANTIC_SCORE_WEIGHT
```

The code does not normalize these two weights. It then applies the role mismatch cap:

```text
relevance_score =
    min(role.score, profile_alignment.score)
    when both scores are available

overall_score =
    min(
        weighted overall,
        max(
            ROLE_OVERALL_CAP_FLOOR,
            relevance_score + ROLE_OVERALL_CAP_BONUS
        )
    )
```

When only one of `role` or `profile_alignment` is available, that available score is used. When neither is available, no cap is applied. The current implementation therefore uses the profile designation/overview mismatch even when resume work-history role evidence is absent. A low relevance score produces a replacement recommendation through `ROLE_REVIEW_THRESHOLD`; it does not replace or delete the calculated score. The endpoint invalidates cached rankings for the job after committing.

`GET /jobs/{job_id}/candidates` returns overall-scored rows for eligible candidates, with optional `min_score`, pagination, and sorting by `overall_score`, `rule_score`, `semantic_score`, or `experience_score`. The default `overall_score` sort and `min_score` filter use the effective score: `override_score` when present, otherwise the calculated `overall_score`. Responses keep the calculated `overall_score` and expose `effective_score` separately. Unknown sort fields fall back to effective score. Results include component scores, evidence, skills, recommendation, score source, and override metadata. Matching counts and result pages are queried in PostgreSQL; only the requested page is materialized. Inactive jobs return no current rankings; posting status is refreshed before cache lookup and rechecked before a result is returned.

Redis caches ranking response variants by job, page, page size, minimum score, sort field, and sort order. Cache errors are logged and the request falls back to PostgreSQL. Rescore/finalize, manual override, posting-status changes, and any candidate eligibility change invalidate variants for the job.

### Manual score override behavior

`PATCH /candidate/{candidate_id}/scores/{job_id}` stores `override_score`, note, actor name, timestamp, and `score_source=manual_override`. It does not overwrite the calculated `overall_score`; it becomes the `effective_score` used for ranking and minimum-score filtering once the row has a calculated overall score. Score history is also ordered by effective score. If source data invalidates the calculated score, the row is omitted from current rankings until recalculation finishes; the override remains recorded.

## Automatic scoring and manual rescore

`AutoScoringService` selects only active jobs with `jd_processed = true`, `jobs_posted_status = 'POSTED'`, and eligible candidate pairs missing an overall score. It prioritizes jobs with the fewest remaining eligible candidate pairs and limits each cycle to `MAX_JOBS_PER_SCORING_CYCLE`. Rule, semantic, and final scoring services independently check the current job eligibility and all three candidate eligibility conditions. Finalization refreshes job eligibility before commit and rolls back if the job is no longer active and posted. If `DAILY_TOKEN_LIMIT` budget appears insufficient, the cycle is skipped.

`POST /jobs/{job_id}/rescore` queues those same three operations for one job. It checks the Groq budget before accepting work; insufficient budget returns HTTP 429. Each stage fills only missing values: existing rule, semantic, and overall scores are not recalculated. An existing staging/production database that needs a scoring-code change applied to prior pairs must back up the score tables, reset the relevant score fields with a reviewed database operation/script, and then rescore. The current cap/profile changes do not change extraction, so resume/JD reprocessing is not required.

### Durable workflow queue

Long-running sync, resume/job processing, and scoring POST endpoints insert a `workflow_runs` row and return HTTP 202 with a `run_id` and `status_url`. `GET /workflow-runs/{run_id}` reports `queued`, `running`, `succeeded`, `partial`, or `failed`, plus the result/error. Partial results are terminal and use `partial`, not `succeeded`. Clients should send a stable `Idempotency-Key` when retrying a submission; reusing a key with a different workflow or payload returns HTTP 409.

Workers claim work with PostgreSQL `FOR UPDATE SKIP LOCKED` and expiring leases. Expired leases are recoverable after a worker crash. Transient errors are retried with bounded exponential backoff; jobs that exhaust attempts are marked failed. `WORKFLOW_WORKER_CONCURRENCY` sets the number of queue loops per process. Scheduled stage workflows rely on the PostgreSQL queue lease rather than a stage-wide Redis lock: sync uses its source lock, processing uses per-record claims, and scoring uses per-job locks. This allows a scheduled run to retry even if an old stage-wide lock remains in Redis. Other workflow types retain resource-scoped execution locks.

Accepted workflow POSTs return `202` with a run ID; clients poll `GET /workflow-runs/{run_id}` for the terminal result/error. Each enabled app process starts `WORKFLOW_WORKER_CONCURRENCY` in-process worker loops. For local single-terminal use, leave `WORKFLOW_WORKER_ENABLED=true` and run Uvicorn without `--reload` during long jobs. A reload cancels active in-process attempts and requeues them; the restarted worker claims them again. On a new claim, the worker clears the previous attempt's error and logs the run ID. `started_at` remains the first attempt's timestamp; use `attempt_count` and the claim log to distinguish retries. For production, the worker can run separately from the API process. Scheduler due-stage timestamps persist in Redis and are namespaced by `POSTGRES_DB`; an overdue stage can be enqueued immediately after restart. For first-time bootstrap, disable the scheduler, complete initial sync and processing, then enable it. This does not cancel workflows that were already queued.

For local development, the queue worker starts with the FastAPI lifespan, while automatic scheduling is opt-in with `WORKFLOW_SCHEDULER_ENABLED=true`. In production, set `WORKFLOW_WORKER_ENABLED=false` on API instances and run `python -m app.workers.workflow_queue_worker` as a separate service. Enable the scheduler on one designated instance only. Apply `python -m alembic upgrade head` before deploying this behavior. Existing databases must also run `python -m app.services.resume_span_embedding_backfill_service` once. If a client receives 202, the work is durably accepted; if PostgreSQL is unavailable before enqueue, the request fails and the client should retry with the same idempotency key.

The scheduler must remain false until the migration, existing-resume
backfill, API/worker separation, health checks, worker metrics, manual
workflow execution, initial sync, and initial processing are verified. Then
set `WORKFLOW_SCHEDULER_ENABLED=true` on exactly one designated API instance
and restart only that instance. Other API instances remain false. The
standalone worker remains responsible for executing queued workflows.

Workflow rows now include `current_stage`, `processed_count`, `total_count`,
`progress_updated_at`, and `deadline_at`. Rule scoring updates progress after
each page. `WORKFLOW_MAX_RUNTIME_SECONDS` assigns a runtime deadline when a
run is claimed; deadline expiry permanently fails the run rather than
retrying it indefinitely.

## Scheduled jobs

> [!CAUTION]
> **Scheduler enablement is final, not bootstrap.** Keep
> `WORKFLOW_SCHEDULER_ENABLED=false` until migration, backfill, initial sync,
> initial processing, health checks, worker metrics, and manual workflow
> verification are complete. Enable it on exactly one designated API instance.

When `WORKFLOW_SCHEDULER_ENABLED=true`, APScheduler checks due stages every minute. The dispatcher uses a 60-second misfire grace period, allows only one dispatcher instance, and coalesces missed ticks. A short event-loop or host scheduling delay therefore does not discard a dispatcher check; delays longer than the grace period can still miss a tick.

| Stage | Interval setting | Work |
|---|---|---|
| Incremental sync | `SYNC_INTERVAL_MINUTES` (default 5) | Candidate sync followed by job sync and due inactive/non-posted-JD cleanup. |
| Auto processing | `AUTO_PROCESSING_INTERVAL_MINUTES` | Process pending resumes first, then posted job descriptions; independent of scoring. |
| Auto scoring | `AUTO_SCORING_INTERVAL_MINUTES` | Enqueue scoring for ready candidate-job pairs without waiting for processing to finish. |

Intervals are measured from each stage's last successful completion and stored in Redis under keys scoped to `POSTGRES_DB`. Losing/resetting the Redis cadence keys resets this state. The dispatcher enqueues each due stage as its own durable workflow. When a scheduled sync is due or still queued/running, processing and scoring wait until it completes; afterward, due processing and scoring are enqueued independently and can run concurrently. The worker pool must have at least two available workers for simultaneous processing and scoring. Active scheduled workflows are coalesced by workflow type. Processing awaits the full resume batch before starting job-description processing; scoring does not wait for processing and runs only when its own interval is due. Scoring work is bounded by `MAX_JOBS_PER_SCORING_CYCLE` and `MAX_CONCURRENT_SCORING_JOBS`.

Scoring remains readiness-gated: it selects only eligible candidates with structured resumes and active, posted jobs with structured JDs. Newly processed records are picked up by a later scoring cycle; processing failures for other records do not block scoring. A scoring cycle is bounded by `MAX_JOBS_PER_SCORING_CYCLE`. The scheduler is periodic, not a job-posted event handler. `POST /jobs/{job_id}/rescore` runs scoring only; it does not sync or process the job. Low-latency integrations should enqueue a composite job-posted workflow after the source application's job transaction commits.

Each stage retries independently: exceptions schedule a short retry without preventing another due stage from running. Partial processing results are recorded and retried on the next normal processing interval rather than every minute; partial scoring retries sooner, with incremental pair selection avoiding completed rule/semantic work. Transient resume/JD processing failures have a 30-minute per-record cooldown. Confirmed missing S3 objects are quarantined instead of retried until the candidate source changes or a manual candidate retry is requested. Partial queue runs use the terminal `partial` status and retain item-level details in `result`. Scheduled stage executions are persisted individually in `workflow_execution_logs`; idle dispatcher ticks are omitted. Scheduled execution does not authenticate through HTTP routes.

`GET /ready` checks PostgreSQL, MySQL, and Redis and returns `503` when any dependency is unavailable. `GET /metrics` exposes API-process Prometheus metrics and requires `read_write` scope. A standalone worker exposes its own metrics at `WORKER_METRICS_HOST:WORKER_METRICS_PORT/metrics`; its default host is loopback. The metrics include workflow and stage outcomes/durations/queue wait, queue depth, sync freshness/changed rows/target, ranking-query duration, score rows invalidated, scoring jobs and rule-score writes, and cache invalidation attempts. `SYNC_FRESHNESS_TARGET_MINUTES` defaults to 10 minutes, twice the default 5-minute sync cadence; it is an initial operational target, not a guarantee.

Rule scoring checkpoints candidates in pages controlled by `RULE_SCORE_PAGE_SIZE` (default `100`). Every page logs its candidate range and persisted/skipped count. This prevents a large job from holding all candidate scoring work uncommitted until the end. `MAX_CONCURRENT_SCORING_JOBS` defaults to `1` because embedding generation is serialized by the sentence-transformers model lock; concurrent scoring jobs would contend for that lock and hold database transactions. Profile/designation classification is cached in-process with `PROFILE_ROLE_CACHE_SIZE` (default `4096`) so repeated jobs reuse the same candidate profile result. Cache entries are process-local; a worker restart clears them.

During shutdown, the FastAPI lifespan pauses APScheduler and stops the queue worker; interrupted runs are requeued and their leases can also be recovered after expiry. Batch processors and single-record processing services use PostgreSQL claims. Batch claims are renewed before each item; success and normal failure paths release them, and abandoned claims become eligible after the configured timeout. Set `PROCESSING_CLAIM_TIMEOUT_MINUTES` longer than the expected duration of one record-processing attempt. Apply all Alembic migrations before deploying code that uses these claim columns, execution logs, or queue table.

## Data model

All target tables are PostgreSQL tables defined in `app/database/models/` and managed by Alembic migrations.

| Table | Role |
|---|---|
| `candidate_raw` | Source candidate fields, location/contact metadata, `active_status`, `is_rejected`, `available_for_work`, `profile_completeness`, sync flags, `resume_processed`, resume claim owner/time. |
| `jobs_raw` | Source job fields/description, sync flags, `jd_processed`, JD claim owner/time. |
| `job_status_retention` | First successful local observation time for an inactive or non-`POSTED` job, used for the 24-hour purge. |
| `sync_metadata` | Last successful sync cursor per entity (`candidate`, `job`). |
| `resume_processed` | Extracted/cleaned resume text, structured JSON, vector, content hash, parse status/error/time. |
| `job_processed` | Cleaned JD, structured JSON, vector, JD hash, extraction-uncertainty flag, parse status/error/time. |
| `candidate_job_scores` | Rule/semantic/overall scores, component evidence, LLM review fields, source, override audit data. |
| `api_keys` | API-key hash/prefix, scope, status, creator, rate limit, and lifecycle timestamps. |
| `workflow_execution_logs` | Scheduler run start/completion, overall outcome, stage summaries, and failure details. |
| `workflow_runs` | Durable manual/scheduled workflow queue, idempotency key, lease, retry count, result, and error. |

Structured extraction JSON and several list/evidence values are stored as text containing JSON rather than as native JSON columns. Candidate/job identifiers in processed and score tables are not declared as foreign keys in the ORM models. API-key `created_by_id` is a self-reference.

## Redis and external services

- **Redis async client:** fixed-window per-key rate-limit counter, resource-scoped distributed execution locks, ranked-candidate cache, and database-scoped scheduler stage timestamps.
- **Redis sync client:** daily Groq token usage; it is separate because Groq extraction may run from a worker thread.
- **Token accounting:** counts Groq response `total_tokens`, stores a per-calendar-date counter, and expires it after two days. The configured budget check is an application-level gate, not a reservation system.
- **Groq:** JSON-mode chat completion for resume/JD extraction and semantic review; rate-limit errors are retried up to three times with increasing 15-second multiples. Token accounting errors are logged without failing the Groq call.
- **AWS S3:** resume object download using configured credentials, region, and bucket.
- **Sentence-Transformers:** normalized local model embeddings.
- **Logging:** Loguru writes to console and `logs/app.log`, rotates at 10 MB, retains 30 days, and compresses rotated files.

## Migrations and tests

`alembic/env.py` loads the PostgreSQL URL from application settings and uses model metadata for migration context. The application URL-encodes `POSTGRES_PASSWORD`, so characters such as `@` and `#` become `%40` and `%23`. Alembic's `ConfigParser` treats `%` as interpolation syntax; `alembic/env.py` therefore doubles each `%` before calling `set_main_option`, preventing `ValueError` for encoded passwords. Apply schema revisions with `python -m alembic upgrade head`. The current staging/production migration head is `4f8a2c7d1e50`. Existing databases must also run `python -m app.services.resume_span_embedding_backfill_service` once after applying the migration. Migration files under `alembic/versions/` capture the evolving raw/processed, vector, score, API-key, workflow, and span-embedding schema.

### Measured rule-scoring performance

The 143-candidate job `9068` was measured on the same application/database:

| Stage | Duration |
|---|---:|
| Original baseline | 643 seconds |
| Fuzzy-matching optimization | 159.8 seconds |
| Initial persistent-span run | 199.7 seconds |
| Warm persistent-span rerun | 37.4 seconds |

The initial persistent-span run generated and stored 9,917 span vectors.
The warm rerun reused those vectors. The warm result is the representative
repeated/rescore behavior. Cache enlargement beyond 8,192 entries did not
reduce the measured run because it still encoded 11,199 unique texts.

Run automated tests with `python -m pytest -q`. Focused scoring tests include 13 resume/JD fixtures across industries and seniority levels, including missing JD sections and accented non-English text. The focused command and latest user-reported result are recorded in [SCORING_FIX_ANALYSIS.md](./SCORING_FIX_ANALYSIS.md).

## Implementation caveats to keep in mind

- API route scope checks are intersection-based. `read_write` expands to read/write permissions for read routes, while `key_admin` is separate. The score-admin router allows either scope at router level; rescore requires `read_write`, and manual override requires `key_admin`. See [auth.md](./auth.md).
- A key with only `write` is valid in storage but does not satisfy either mounted read or backend router dependency (`read_write` is required for backend routes).
- Manual overrides are used as `effective_score` for ranking and minimum-score filtering, while `overall_score` remains the calculated score.
- Source sync resets processing flags and invalidates dependent score rows for updated content.
- Redis rate-limit failures are fail-open. If Redis token-usage reads fail, the code reports zero used tokens, so the budget gate may allow work; the budget is not an atomic reservation. Neither mechanism should be treated as a hard distributed quota.
- Redis stores the scheduler's due-stage timestamps and coordinates active work across replicas. Redis availability is required for scheduler and manual workflow execution.
- PostgreSQL processing claims are recovered after `PROCESSING_CLAIM_TIMEOUT_MINUTES`; choose a timeout longer than the longest expected individual processing attempt.
