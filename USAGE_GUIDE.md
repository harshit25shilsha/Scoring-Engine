# Run and Use Scoring Engine

> [!IMPORTANT]
> **Deployment merge flag:** The current code requires a PostgreSQL migration,
> a one-time span-embedding backfill for existing databases, and separate API
> and worker processes. Read [Enable the scheduler only after staging
> verification](#enable-the-scheduler-only-after-staging-verification) before
> enabling automatic scheduling.

This is the practical, step-by-step guide for running the service and taking records from the source databases through resume/JD processing and candidate ranking. The project is an API service; it does not contain a user interface or a resume-upload endpoint. Resume records must already be in the source MySQL database and their files must be accessible in the configured S3 bucket.

For a route-by-route reference, see [workingapis.md](./workingapis.md). For the detailed component diagram and data model, see [architecture.md](./architecture.md). For exact API scopes, see [auth.md](./auth.md).

## What you need before starting

Have the following ready:

1. **Python 3.10+** and the dependencies in `requirements.txt`.
2. **MySQL source database** with the `candidate` and `jobs` tables and the columns queried by the MySQL repositories.
3. **PostgreSQL target database** with pgvector available.
4. **Redis** reachable at `REDIS_URL`.
5. **AWS S3** credentials, bucket, and region for resume objects.
6. **Groq API key and model** for structured extraction and LLM semantic scoring.
7. **Sentence-Transformers model name** and matching embedding dimension.

The app loads its settings from environment variables and a root `.env` file. Follow the complete configuration example in [README.md](./README.md); all settings without a default must be set before the application can start.

## First-time setup and launch

Run these commands from the repository root in PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Create `.env` and fill in the service/database/provider settings. Do not copy real credentials into source control.

Create an empty PostgreSQL target database and ensure the PostgreSQL server has the pgvector extension installed. Connect to the target database as a role allowed to create extensions, then run:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

The Alembic revisions add vector columns and indexes but do not install/enable the server extension for you.

Apply the PostgreSQL schema migrations:

```powershell
python -m alembic upgrade head
python -m alembic current
```

For an existing database, populate persistent resume-span embeddings once:

```powershell
python -m app.services.resume_span_embedding_backfill_service
```

The current migration head is `4f8a2c7d1e50`. The backfill is safe to rerun.

The MySQL database is the source system; this app does not migrate or create its schema.

Create the first administrator key:

```powershell
python -m scripts.create_initial_keys
```

Copy the printed raw `key_admin` secret into a secure place. It is only shown at creation. Use it to create a runtime key. The admin endpoint can create `read`, `write`, or `read_write` keys, but not another `key_admin` key.

Start the API:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Keep this terminal open while using the API. The service logs to the terminal and to `logs/app.log`. Check that it is responding:

```powershell
$baseUrl = "http://127.0.0.1:8000"
Invoke-RestMethod -Method Get -Uri "${baseUrl}/health"
```

The health endpoint is public and should return a JSON status. FastAPI's interactive docs are available at `http://127.0.0.1:8000/docs`; protected requests still need an API key.

For production, run the queue worker as a separate process/service so scoring work does not compete with API request handling. Set `WORKFLOW_WORKER_ENABLED=false` on API instances, then run one worker initially with the same environment and database:

```powershell
python -m app.workers.workflow_queue_worker
```

For an existing staging database, apply the migration and backfill before
starting the new API and worker services:

```powershell
python -m pip install -r requirements.txt
python -m scripts.backup_candidate_job_scores `
  --output ".\backups\candidate_job_scores_before_migration.csv"
python -m alembic upgrade head
python -m alembic current
python -m app.services.resume_span_embedding_backfill_service
```

Use the staging `.env` for every command. The API service must have
`WORKFLOW_WORKER_ENABLED=false`; the worker service runs the standalone
command above. Keep `WORKFLOW_SCHEDULER_ENABLED=false` until the migration,
backfill, API, and worker are verified.

The backup command is required before migration `c5d7e1a2b934` because that
migration deletes duplicate `candidate_job_scores` rows and its downgrade
does not restore them. Confirm the printed row count and retain the CSV until
the staging migration and post-deploy checks are complete.

The application URL-encodes `POSTGRES_PASSWORD`, so a password containing
characters such as `@` or `#` produces `%40` or `%23`. Alembic's
`ConfigParser` interprets `%` as interpolation syntax. `alembic/env.py`
doubles each `%` before passing the URL to `set_main_option`, preventing a
`ValueError`. Keep this escaping in place when changing migration
configuration.

The workflow status endpoint reports live rule-scoring progress:

```text
current_stage
processed_count
total_count
progress_percentage
progress_updated_at
deadline_at
```

For the measured 143-candidate job `9068`:

- Original rule scoring: 643 seconds
- Latest optimized run: 159.8 seconds
- Initial persistent-span run: 199.7 seconds
- Warm persistent-span rerun: 37.4 seconds

The warm persistent-span rerun is the expected repeated/rescore behavior.

The worker claims persisted jobs and recovers expired leases. Automatic scheduling is disabled by default; set `WORKFLOW_SCHEDULER_ENABLED=true` on one designated API instance to submit due runs to the same queue.

### Enable the scheduler only after staging verification

> [!WARNING]
> **Do not enable the scheduler during staging setup.** It may immediately
> enqueue overdue stages after restart. Complete every prerequisite below
> before changing `WORKFLOW_SCHEDULER_ENABLED=true`.

Keep `WORKFLOW_SCHEDULER_ENABLED=false` until every prerequisite below is
complete:

1. The staging database migration is applied and
   `python -m alembic current` reports `4f8a2c7d1e50`.
2. Existing processed resumes have completed the span-embedding backfill.
3. The API process is running with `WORKFLOW_WORKER_ENABLED=false`.
4. The standalone worker process is running with the same staging `.env`,
   PostgreSQL database, Redis database, and application version.
5. `/health` and `/ready` are healthy.
6. The worker metrics endpoint is reachable.
7. A manual workflow was submitted and completed successfully.
8. Initial candidate/job sync and resume/job-description processing have
   completed for staging.
9. No migration, backfill, initial sync, or processing operation is active.
10. Redis cadence state and scheduler interval settings have been reviewed.

Then set the following on exactly one designated API instance:

```env
WORKFLOW_WORKER_ENABLED=false
WORKFLOW_SCHEDULER_ENABLED=true
```

Restart only that API instance. All other API instances must keep
`WORKFLOW_SCHEDULER_ENABLED=false`. The standalone worker remains a separate
process.

```text
Scheduler API instance:
  WORKFLOW_WORKER_ENABLED=false
  WORKFLOW_SCHEDULER_ENABLED=true
  -> queues due scheduled workflows

Normal API instance(s):
  WORKFLOW_WORKER_ENABLED=false
  WORKFLOW_SCHEDULER_ENABLED=false
  -> serves HTTP requests

Standalone worker:
  -> claims and executes queued workflows
```

The scheduler creates queued workflow rows; it does not perform the work
itself. Do not enable it while initial database load or processing is active.
If a stage is overdue, enabling the scheduler may enqueue it immediately.

Production worker tuning:

- Keep `MAX_CONCURRENT_SCORING_JOBS=1` for the default sentence-transformers model. The model uses a process-wide encode lock, so higher values add contention and hold database transactions without parallel embedding work.
- Keep `RULE_SCORE_PAGE_SIZE=100` initially. Rule scoring persists each page and logs the candidate range, persisted count, and skipped count.
- Keep `PROFILE_ROLE_CACHE_SIZE=4096` initially. It caches designation/overview classification within one worker process; restart clears the cache.
- Keep `EMBEDDING_CACHE_MAX_ENTRIES=8192` initially. Cache enlargement beyond this size did not improve the measured job because it still encoded 11,199 unique texts.
- Keep `WORKFLOW_MAX_RUNTIME_SECONDS=3600` initially. A workflow that exceeds this deadline is marked failed permanently instead of retrying indefinitely.
- Run at least two worker loops (`WORKFLOW_WORKER_CONCURRENCY=2`) when processing and scoring should overlap.
- Run API instances with `WORKFLOW_WORKER_ENABLED=false` and `WORKFLOW_SCHEDULER_ENABLED=false`, except the one designated scheduler instance that has `WORKFLOW_SCHEDULER_ENABLED=true`.
- Use the same `.env`, PostgreSQL database, Redis database, and application version for API and worker processes.

For local development, the default in-process worker supports running the API, scheduler, and queue worker together with `uvicorn app.main:app --reload`. A code reload interrupts active work, which is requeued for retry by the restarted worker; avoid editing watched files during long-running scoring if you want to avoid restarting that attempt.

## Create API keys for use

Use the bootstrap key to create separate `read` and `read_write` keys. Replace
the sample names/rates as needed:

```powershell
$adminKey = "<raw key printed by create_initial_keys>"
$createdReadKey = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/admin/api-keys" `
  -Headers @{ "X-API-Key" = $adminKey } `
  -ContentType "application/json" `
  -Body (@{
    name = "local-reader"
    scope = "read"
    rate_limit_per_minute = 60
  } | ConvertTo-Json)

$createdBackendKey = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/admin/api-keys" `
  -Headers @{ "X-API-Key" = $adminKey } `
  -ContentType "application/json" `
  -Body (@{
    name = "local-backend"
    scope = "read_write"
    rate_limit_per_minute = 120
  } | ConvertTo-Json)

$readKey = $createdReadKey.key
$readWriteKey = $createdBackendKey.key
$headers = @{ "X-API-Key" = $readWriteKey }
```

`$readKey` and `$readWriteKey` are plaintext secrets returned once. Store them
securely. Use `$readKey` for read-only clients and `$readWriteKey` for sync,
processing, embeddings, and scoring. A `write`-only key can be created, but the
currently mounted backend routes require `read_write`.

The create response does not include a database key ID. `GET /admin/api-keys`
returns key metadata including `id`, but that numeric ID is for management
operations such as revoke/delete. Authenticate API calls with the raw key
value in `X-API-Key`, not with the key ID.

The management endpoints (`/admin/api-keys...`) require the `key_admin` scope. Most operational routes use `read_write`; read routes accept `read` or `read_write`. The full rescore endpoint requires `read_write`; manual score overrides require `key_admin`. See [auth.md](./auth.md).

## Recommended first data run

For a first deployment, temporarily set `WORKFLOW_SCHEDULER_ENABLED=false` and keep `WORKFLOW_WORKER_ENABLED=true`. Restart Uvicorn after changing `.env`. This prevents a due scheduled pipeline from starting while the initial database load is in progress. The scheduler uses Redis timestamps that survive application restarts, so when it is enabled it can enqueue a pipeline immediately if a stage is overdue.

Run PostgreSQL migrations, start Uvicorn, and create separate `read` and
`read_write` keys using the `key_admin` key. Then run the following steps from
Git Bash. `key_admin` itself cannot call `/sync/...`; those routes require
`read_write`. The raw key values are used in `X-API-Key`; numeric key IDs from
`GET /admin/api-keys` are management identifiers only.

```bash
BASE_URL=http://127.0.0.1:8000
KEY_ADMIN='<raw key printed by the bootstrap script>'

curl -sS -X POST "$BASE_URL/admin/api-keys" \
  -H "X-API-Key: $KEY_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"name":"backend-bootstrap","scope":"read_write","rate_limit_per_minute":120}'

curl -sS -X POST "$BASE_URL/admin/api-keys" \
  -H "X-API-Key: $KEY_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"name":"ranking-reader","scope":"read","rate_limit_per_minute":60}'
```

Copy each returned `key` securely and use it below as `READ_WRITE_KEY` and
`READ_KEY`. The create response does not expose the key again:

```bash
READ_WRITE_KEY='<read_write key returned above>'
READ_KEY='<read key returned above>'

# Queue the one-time full import.
curl -sS -X POST "$BASE_URL/sync/initial/all" \
  -H "X-API-Key: $READ_WRITE_KEY"
```

The POST returns `202 Accepted` with a `run_id` and `status_url`; it means the run was accepted, not that it finished. Poll the returned run ID:

```bash
RUN_ID='<run_id from the accepted response>'
curl -sS "$BASE_URL/workflow-runs/$RUN_ID" \
  -H "X-API-Key: $READ_WRITE_KEY"
```

Repeat the GET until `status` is `succeeded`, `partial`, or `failed`. A partial run is terminal but includes incomplete item details in `result`; a terminal failure is in `error`.

Next, queue and wait for each batch **one at a time**:

```bash
curl -sS -X POST "$BASE_URL/process-resume/batch" \
  -H "X-API-Key: $READ_WRITE_KEY"
# Poll that response's run_id until it is terminal.

curl -sS -X POST "$BASE_URL/process-job/batch" \
  -H "X-API-Key: $READ_WRITE_KEY"
# Poll that response's run_id until it is terminal.
```

Once the sync and processing runs succeed, score a posted job and read its rankings:

```bash
JOB_ID='<posted job id>'
curl -sS -X POST "$BASE_URL/jobs/$JOB_ID/rescore" \
  -H "X-API-Key: $READ_WRITE_KEY"
# Poll that response's run_id until it is terminal.

curl -sS "$BASE_URL/jobs/$JOB_ID/candidates" \
  -H "X-API-Key: $READ_KEY"
```

Initial synchronization upserts rows; it does not process resumes/JDs or calculate scores. Do not run it automatically on every Uvicorn restart. After the first import and processing backfill finish, set `WORKFLOW_SCHEDULER_ENABLED=true` and restart Uvicorn to enable periodic incremental sync, processing, and scoring.

### Queued workflow behavior

Sync, resume/job processing, and scoring `POST` requests return **202 Accepted** with a `run_id`; they do not wait for the work to finish. Poll `GET /workflow-runs/{run_id}` for `queued`, `running`, `succeeded`, `partial`, or `failed`, and inspect `result` or `error` at the terminal state.

The scheduler and manual API requests share `workflow_runs`. Up to `WORKFLOW_WORKER_CONCURRENCY` worker loops can execute runs concurrently, while resource-scoped locks prevent overlapping work on the same sync, processing, or scoring resource. Independent queued work may therefore run alongside the initial sync. Check for older active runs before bootstrap and use the initial-sync `run_id` to confirm that specific import completed. The scheduler's due-stage timestamps are stored in Redis and survive Uvicorn restarts; with the scheduler enabled, an overdue scheduled pipeline may start immediately. Disable the scheduler during first-time bootstrap to avoid that race. Disabling it does not cancel runs that are already queued.

Before bootstrap, inspect any older active queue entries and let them finish:

```sql
SELECT id, workflow_type, status, created_at
FROM workflow_runs
WHERE status IN ('queued', 'running')
ORDER BY created_at;
```

For example, the startup logs may show a `scheduled_pipeline` run before the initial-sync request. That pipeline can finish without importing the initial dataset; the later `sync_initial_all` run is a separate workflow. Use the `run_id` returned by the initial-sync POST to verify its own result.

If a client times out before receiving the accepted response, retry with the same unique `Idempotency-Key`. Do not reuse that key for a different workflow or payload.

### Initial and incremental synchronization

The initial endpoint queues candidate sync followed by job sync. After the run succeeds, each result includes `entity`, `mode`, `synced_count`, and `status`. Candidate content synchronization selects rows with `active_status = 1`; `is_rejected` is retained as legacy source data and is not an eligibility filter. Job content synchronization selects:

- jobs with `job_status = 1` and `jobs_posted_status = 'POSTED'`. `ONHOLD`, `EXPIRED`, `DELETED`, and other posting statuses are not imported as JD content.

Job sync also reads only job ID and eligibility-status metadata for changed source jobs and during periodic reconciliation. It updates matching PostgreSQL rows without copying excluded jobs' JD content, so an imported job that becomes inactive or non-POSTED is no longer treated as eligible. This status-only reconciliation does not create missing jobs or reprocess JD content.

Candidate sync also fetches every source candidate's `candidate_id`, `active_status`, `available_for_work`, and `profile_completeness` in a full status snapshot. On both initial and incremental sync it updates these eligibility fields for existing PostgreSQL candidate rows, including candidates no longer returned by the content query. A candidate is eligible only when `active_status=true`, `available_for_work=true`, and `profile_completeness=COMPLETE`; missing or NULL values in these three fields are ineligible. The legacy `is_rejected` column does not affect eligibility. Failed or incomplete snapshots are not applied. Eligibility changes invalidate cached rankings for jobs associated with affected candidates.

The first successful snapshot that sees a job with `job_status != 1` or a posting status other than `POSTED` starts its 24-hour local retention timer. If it becomes active and `POSTED` again, the timer is canceled. After 24 hours, the next successful job sync deletes its `jobs_raw` and `job_processed` data, including the embedding, and clears cached rankings. Candidate score rows are retained as history. Run `python -m alembic upgrade head` before deploying this behavior to create the tracking table.

The candidate source table must provide a resume filename and S3 URL for each candidate you intend to process. The job source table must provide a non-empty job description.

For subsequent imports, use:

```powershell
$incrementalSyncAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/sync/incremental/all" `
  -Headers $headers
$incrementalSyncResult = Wait-WorkflowRun $incrementalSyncAccepted
$incrementalSyncResult
```

Incremental content sync checks source `updated_at` against the saved per-entity cursor in PostgreSQL; job posting-status reconciliation is independent of that content filter. Syncing an updated candidate or job marks its processing pending, invalidates dependent score rows and clears affected ranking caches. The next processing/scoring pass rebuilds those results; content hashes avoid repeating extraction when the resume or JD itself is unchanged. A posting-status-only change does not require reprocessing.

### 2. Process resumes

Resume processing starts from a candidate ID already present in PostgreSQL. It does not accept a file upload:

```powershell
$candidateId = 123
$resumeAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/${candidateId}" `
  -Headers $headers
$resumeResult = Wait-WorkflowRun $resumeAccepted
$resumeResult
```

The service then:

1. Loads that candidate's raw row from PostgreSQL.
2. Requires both `resume_file_url` and `resume_file_name`.
3. Downloads from the bucket embedded in a standard S3 URL; raw keys and custom-host URLs use the configured bucket.
4. Extracts text from a `.pdf` or `.docx` file. Other extensions are unsupported.
5. Cleans the extracted text. For LLM input longer than 24,000 characters, it retains the beginning and ending sections and omits the middle.
6. Computes a SHA-256 hash of the downloaded bytes. If unchanged from the stored hash, it skips extraction and reports `unchanged`.
7. Calls Groq to produce structured resume data including profile/name, designation, experience, skills, education, dated work history, certifications, and summary. Open-ended stated experience is retained as a lower bound.
8. Adds known-skill detection as a fast path; generic normalization and embedding-based matching are also applied during scoring.
9. Generates an embedding from cleaned text when structured extraction succeeds.
10. Stores the raw text, cleaned text, structured JSON, embedding (if generated), hash, parse status, error, and timestamp in `resume_processed`.

Possible single-resume response statuses include:

| Status | Meaning |
|---|---|
| `structured` | Text extracted and structured output stored. |
| `parsed_only` | Text was extracted/stored, but structured extraction did not succeed. |
| `unchanged` | File content hash matches the stored version; no duplicate processing. |
| `no_resume` | Candidate has no usable URL or filename. |
| `unsupported_format` | Filename extension is not PDF or DOCX. |
| `source_missing` | The S3 URL's bucket/key returned `NoSuchKey`; it is quarantined until the source changes or a manual retry is requested. |
| `failed` | Download, extraction, or another processing step failed. |
| `not_found` | Candidate ID does not exist in PostgreSQL. |

Existing extracted data is not automatically refreshed just because prompts or scoring settings change. The processor skips an unchanged file hash; the current endpoint has no force-reextract option. To reapply extraction changes to unchanged content, an operator must intentionally invalidate the stored processing hash and processed flag before processing it again.

For a bulk run, process pending candidate rows sequentially:

```powershell
$resumeBatchAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/batch" `
  -Headers $headers
$resumeBatchResult = Wait-WorkflowRun $resumeBatchAccepted
$resumeBatchResult
```

The completed run result summarizes pending, succeeded, skipped, and failed counts, plus failed details. `structured` and `parsed_only` count as succeeded by the batch. The batch pauses `GROQ_BATCH_DELAY_SECONDS` between candidates.

To speed up file I/O for a large backlog, use:

```powershell
$parallelResumeAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/batch-parallel" `
  -Headers $headers
$parallelResumeResult = Wait-WorkflowRun $parallelResumeAccepted
$parallelResumeResult
```

This parallelizes S3 download, extraction, and cleaning with a concurrency limit of five. Groq structuring and embedding remain sequential and delayed, so this does not increase Groq request concurrency.

### 3. Process job descriptions

Job descriptions are already stored in `jobs_raw` after synchronization. Process a single job by ID:

```powershell
$jobId = 456
$jobAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/${jobId}" `
  -Headers $headers
$jobResult = Wait-WorkflowRun $jobAccepted
$jobResult
```

The service:

1. Loads the raw job and verifies it is active (`job_status = 1`) and its current `jobs_posted_status` is `POSTED`. Inactive or other-status jobs return `job_not_eligible` before Groq or embedding work.
2. Loads `JobRaw.job_description`; returns `no_description` if it is empty or `not_found` for an unknown job ID.
3. Hashes the original text. If unchanged, it rechecks the posting status before reporting `unchanged` and setting `jd_processed=true`.
4. Cleans the text and passes up to 24,000 characters to Groq, preserving its beginning and ending when truncation is needed.
5. Extracts job title, explicitly required and preferred skills, experience range, education requirements, responsibilities, employment type, and summary.
6. Normalizes/deduplicates the extracted skills; known-skill recognition is a fast path and does not promote arbitrary JD mentions to required skills.
7. Marks skills extraction as uncertain when the description is at least 150 characters, structured output exists, and no required skills were found.
8. Generates an embedding when structured output is available.
9. Rechecks posting status before storing the result; if the job is no longer posted, it discards the generated result.
10. Otherwise, stores the cleaned description, structured JSON, vector, hash, status, error, and processing time in `job_processed`, and sets `jobs_raw.jd_processed=true` only when structured extraction succeeds.

Possible single-job statuses are `structured`, `parsed_only`, `unchanged`, `no_description`, `not_found`, and `job_not_eligible`. A `parsed_only` job remains pending but is retried only while its posting status is `POSTED`. Retry stored parsed-only job extractions with:

```powershell
$retryJobsAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/retry-failed" `
  -Headers $headers
$retryJobsResult = Wait-WorkflowRun $retryJobsAccepted
$retryJobsResult
```

Process a pending batch with:

```powershell
$jobBatchAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/batch" `
  -Headers $headers
$jobBatchResult = Wait-WorkflowRun $jobBatchAccepted
$jobBatchResult
```

Job batches are sequential, process only active `POSTED` JDs, and use `GROQ_BATCH_DELAY_SECONDS` between attempts. Single-job processing and failed-structuring retries also skip inactive or non-posted jobs.

As with resumes, unchanged JD content is skipped by hash. Prompt changes alone do not re-extract an already-structured JD; deliberately invalidate its stored processing hash and processed flag before reprocessing if updated extraction is required.

### 4. Generate scores

There are three scoring stages. The job description and candidate resumes must have structured output before they can be used, the job must have `job_status = 1` and `jobs_posted_status = 'POSTED'`, and the candidate must have `active_status=true`, `available_for_work=true`, and `profile_completeness=COMPLETE`. These conditions apply to automatic scoring, direct scoring calls, and ranked results. Missing or NULL values in these candidate eligibility fields are ineligible. `is_rejected` is a legacy column and does not affect candidate eligibility. Non-POSTED/inactive jobs and ineligible candidates are excluded without deleting their score rows immediately.

```powershell
# Stage 1: rule scores for all structured resumes against this job
$ruleScoreAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/generate-score/${jobId}" `
  -Headers $headers
$ruleScoreResult = Wait-WorkflowRun $ruleScoreAccepted
$ruleScoreResult

# Stage 2: LLM review of selected candidates and fallback scores for others
$semanticScoreAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/generate-semantic-score/${jobId}" `
  -Headers $headers
$semanticScoreResult = Wait-WorkflowRun $semanticScoreAccepted
$semanticScoreResult

# Stage 3: combine rule and semantic scores into overall scores
$finalizeScoreAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/finalize-score/${jobId}" `
  -Headers $headers
$finalizeScoreResult = Wait-WorkflowRun $finalizeScoreAccepted
$finalizeScoreResult
```

The rule stage computes skills, experience, education, location, role relevance, project relevance, profile alignment, stability, and progression. It combines only applicable dimensions using the job-category weights (renormalized when the JD omits a section). Skill matching checks normalized names and thresholded embedding similarity against the full resume text; evidence spans and presence facts are saved with the score. Date intervals are merged when deriving experience so overlapping roles are not double-counted, and a stated `N+` is treated as a lower bound.

Role relevance is based on extracted work-history role families, the resume headline, and responsibilities. Project relevance is assessed independently. Candidate profile alignment separately compares the current designation/overview with the job's role family using the local embedding model. A designation that meets `PROFILE_FAMILY_MIN_SIMILARITY` is authoritative; the overview is considered only when the designation does not match a family strongly enough. A candidate with matching skills but a different professional profile therefore receives a separate, lower profile-relevance signal. PostgreSQL pgvector cosine similarity is also calculated and saved as a separate signal. The tunable controls are listed in `.env.example`.

The semantic stage ranks active-candidate pairs using their rule score and embedding similarity. Up to `SEMANTIC_REVIEW_TOP_N_PER_JOB` candidates meeting `SEMANTIC_REVIEW_MIN_RULE_SCORE` receive a Groq semantic review. The remaining candidates get a deterministic blend of rule score and embedding similarity instead of an LLM call. Candidate activity is rechecked around scoring so candidates deactivated during an in-flight call are not given new scores. LLM failures can leave a semantic score empty, so that row will not be finalized until semantic scoring succeeds later.

The final stage computes and preserves the calculated `overall_score`:

```text
overall_score =
    rule_score * RULE_SCORE_WEIGHT
  + semantic_score * SEMANTIC_SCORE_WEIGHT
```

The two final weights are applied directly and are not normalized by the service; configure them to sum to 1 if you expect a 0–100 weighted average.

Finalization then applies the role/profile mismatch cap. The lower available relevance score from work-history role evidence and designation/overview profile alignment is used. The cap is:

```text
max(ROLE_OVERALL_CAP_FLOOR, relevance_score + ROLE_OVERALL_CAP_BONUS)
```

For example, a profile alignment score of `0` is capped at `35` by the default `ROLE_OVERALL_CAP_FLOOR=35` and `ROLE_OVERALL_CAP_BONUS=30`. This cap is applied after the rule/semantic blend. A low relevance score also replaces the recommendation with a role-fit warning through `ROLE_REVIEW_THRESHOLD`; the capped result is stored in `overall_score`.

The semantic review receives the resume text and verified skill-presence facts. The review guard checks skill claims against those facts rather than English-only negation patterns.

Before committing final scores, the service refreshes the job's posting status and rolls back finalization if the status changed away from `POSTED` during scoring. Finalization and ranked retrieval include only eligible candidates. Ranked-candidate retrieval checks job status before consulting the cache and again before returning results, so cached rankings are not served for inactive jobs. Job and candidate eligibility changes invalidate affected cached ranking variants.

For a one-call rule → semantic → final sequence, use the rescore endpoint:

```powershell
$rescoreAccepted = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/jobs/${jobId}/rescore" `
  -Headers $headers
$rescoreResult = Wait-WorkflowRun $rescoreAccepted
$rescoreResult
```

The rescore endpoint only fills missing rule, semantic, and final scores. It does not overwrite existing scores. If a deployment changes scoring logic and existing pairs must use the new logic, back up the score tables, reset the relevant score fields with a reviewed database operation/script, and run the rescore endpoint once per affected job. The current cap/profile changes do not alter resume or JD extraction, so reprocessing those files is not required.

The workflow status is `"completed"` only when rule, semantic, and final
scoring all return `"completed"` and rule scoring does not skip candidates.
Otherwise, the status is `"partial"` and the nested stage results show which
stage was incomplete.

This endpoint queues the rule → semantic → final sequence and requires enough remaining Groq budget. Insufficient budget returns HTTP 429. Use the returned run status to retrieve the nested `rule`, `semantic`, and `final` results. A conflicting reuse of an `Idempotency-Key` returns HTTP 409; ordinary workflow contention stays queued.

### 5. Read ranked candidates

Read only candidates with a non-null finalized `overall_score`. The endpoint returns that calculated score and an `effective_score`; an administrator override is used as the effective score when present:

```powershell
$ranked = Invoke-RestMethod `
  -Method Get `
  -Uri "${baseUrl}/jobs/${jobId}/candidates?page=1&page_size=20&sort_by=overall_score&sort_order=desc" `
  -Headers $headers
$ranked.results
```

Optional query parameters:

- `page` (default `1`)
- `page_size` (default `20`)
- `min_score` (minimum effective score)
- `sort_by`: `overall_score`, `rule_score`, `semantic_score`, or `experience_score`
- `sort_order`: `desc` or `asc`

The response includes only eligible candidates with candidate IDs, calculated and effective scores, matched/missing skills, evidence, strengths/weaknesses, recommendation, score source, and override metadata. Ranked responses are cached in Redis and invalidated when final scores are recalculated or a related job/candidate eligibility changes.

Other read endpoints:

```powershell
Invoke-RestMethod -Method Get -Uri "${baseUrl}/jobs/${jobId}" -Headers $headers
Invoke-RestMethod -Method Get -Uri "${baseUrl}/candidate/${candidateId}" -Headers $headers
Invoke-RestMethod -Method Get -Uri "${baseUrl}/candidate/${candidateId}/scores" -Headers $headers
Invoke-RestMethod -Method Get -Uri "${baseUrl}/groq-budget" -Headers $headers
```

The candidate/job read routes return raw metadata; they do not expose the full structured resume/JD JSON. Inspect `resume_processed` or `job_processed` in PostgreSQL for parse status and structured content.

## Optional: backfill missing embeddings

If structured rows already exist but their embedding column is null, use:

```powershell
Invoke-RestMethod -Method Post -Uri "${baseUrl}/embeddings/backfill/resumes" -Headers $headers
Invoke-RestMethod -Method Post -Uri "${baseUrl}/embeddings/backfill/jobs" -Headers $headers
```

Each endpoint selects structured rows missing embeddings, processes batches of 32, and reports total pending/embedded counts. It is not necessary for records that were successfully processed with embeddings already generated.

## What runs automatically

Starting the API also starts one APScheduler dispatcher that queues independent stage workflows:

| Stage | Setting | Work |
|---|---|---|
| Incremental sync | `SYNC_INTERVAL_MINUTES` (default 5) | Sync candidates, then jobs. |
| Auto processing | `AUTO_PROCESSING_INTERVAL_MINUTES` | Queue pending resume and posted-JD processing. |
| Auto scoring | `AUTO_SCORING_INTERVAL_MINUTES` | Queue scoring for ready candidate-job pairs, up to `MAX_JOBS_PER_SCORING_CYCLE`. |

The processing schedule runs pending records and retries `PARSED_ONLY`/transient `FAILED` records after a 30-minute per-record cooldown. Confirmed missing S3 objects and unsupported formats are not retried automatically unless their source URL/filename changes; submit `POST /process-resume/{candidate_id}` for an explicit retry. The scoring schedule considers active jobs marked `jd_processed=true`, with `jobs_posted_status = 'POSTED'`, and candidate pairs without an overall score. `DAILY_TOKEN_LIMIT` is checked before an auto-scoring cycle; a cycle can be skipped when the configured budget appears exhausted.

The dispatcher checks once per minute and enqueues each due stage as a separate durable workflow. If a scheduled sync is due or still running, due processing and scoring wait for it; otherwise processing and scoring can run concurrently. Scheduled resume processing overlaps S3 download/text extraction for up to five candidates while keeping Groq structuring sequential. Scoring only selects eligible pairs with successfully structured resumes and JDs, so pending or failed processing records do not block ready pairs; completed rule scores are not recalculated, and failed LLM reviews use the configured embedding fallback. Stage timestamps are shared in Redis and retained across application restarts; overdue stages may be queued after startup. Keep the scheduler disabled until initial sync is complete for a new database. Set `WORKFLOW_WORKER_CONCURRENCY` to at least `2` on the worker that runs scheduled stages to allow processing and scoring to overlap.

Partial processing runs are retried at the next normal processing interval; partial scoring runs retry sooner and only revisit incomplete pairs. Exceptions still use the short scheduler retry delay.

Long-running manual requests and due scheduled work are stored in the PostgreSQL `workflow_runs` queue. Up to `WORKFLOW_WORKER_CONCURRENCY` worker loops claim jobs with expiring leases and retry transient failures. Active scheduled workflows of the same type are coalesced. Resource-scoped Redis locks prevent duplicate syncs or scoring for the same job; PostgreSQL claims prevent duplicate resume/JD processing. Scoring concurrency remains bounded by `MAX_CONCURRENT_SCORING_JOBS`. Rule scoring persists in pages bounded by `RULE_SCORE_PAGE_SIZE`, and profile classification reuses the process-local `PROFILE_ROLE_CACHE_SIZE` cache. A busy workflow stays queued instead of causing an HTTP 409. Scheduler stage details remain in `workflow_execution_logs`; queue status and results are in `workflow_runs`.

`GET /ready` checks PostgreSQL, MySQL, and Redis. The API's Prometheus endpoint is `GET /metrics` and requires a `read_write` API key. A standalone worker exposes its metrics at `WORKER_METRICS_HOST:WORKER_METRICS_PORT/metrics`; leave it bound to loopback unless your deployment protects that endpoint.

Inspect recent scheduler executions with:

```sql
SELECT id, trigger_source, started_at, completed_at, status, details, error
FROM workflow_execution_logs
ORDER BY started_at DESC
LIMIT 50;

SELECT id, started_at, details, error
FROM workflow_execution_logs
WHERE status = 'running'
ORDER BY started_at;

SELECT id, workflow_type, status, attempt_count, created_at,
       started_at, completed_at, error
FROM workflow_runs
ORDER BY created_at DESC
LIMIT 50;
```

Posting status is synchronized during each initial or incremental job sync. Since reconciliation runs on the sync schedule, a MySQL status change may remain reflected in PostgreSQL until the next successful sync; the 24-hour cleanup runs as part of that job sync.

## Check processing state and troubleshoot

There are no HTTP endpoints for full structured extraction records or processing flags. Use PostgreSQL read queries or your database administration tool. Example read-only checks:

```sql
SELECT candidate_id, resume_processed, resume_file_name, resume_file_url,
       resume_processing_owner, resume_processing_claimed_at
FROM candidate_raw
WHERE candidate_id = 123;

SELECT candidate_id, parse_status, parse_error, processed_at
FROM resume_processed
WHERE candidate_id = 123;

SELECT job_id, jd_processed, job_title,
       jd_processing_owner, jd_processing_claimed_at
FROM jobs_raw
WHERE job_id = 456;

SELECT job_id, parse_status, parse_error, skills_extraction_uncertain, processed_at
FROM job_processed
WHERE job_id = 456;

SELECT candidate_id, job_id, rule_score, semantic_score, overall_score,
       override_score, COALESCE(override_score, overall_score) AS effective_score,
       score_source
FROM candidate_job_scores
WHERE job_id = 456
ORDER BY COALESCE(override_score, overall_score) DESC NULLS LAST;
```

Common symptoms:

| Symptom | Check |
|---|---|
| API won't start with settings validation errors | Compare `.env` with the required settings in [README.md](./README.md); all no-default settings are mandatory. |
| Protected call returns 401/403 | Send `X-API-Key`; check that key is active and its scope matches the route in [auth.md](./auth.md). |
| Resume returns `no_resume` | Check candidate row has both a URL and filename after sync. |
| Resume returns `unsupported_format` | The filename extension must be `.pdf` or `.docx`. |
| Resume/job is `PARSED_ONLY` | Text was stored but structured extraction failed. Inspect `parse_error`, Groq credentials/model, connectivity, and provider limits. These records remain pending for scheduled/manual retry; jobs can also be retried with `/process-job/retry-failed`. |
| Embedding is missing although extraction succeeded | Check `EMBEDDING_MODEL_NAME`, model availability, and configured dimensions; run the appropriate embedding backfill after correcting configuration. |
| Ranked response is empty | Confirm job and resumes are structured, run all three scoring stages or `/jobs/{job_id}/rescore`, then check for `overall_score IS NOT NULL`. |
| Workflow remains queued | Check `workflow_runs`, Redis availability, and whether another workflow is taking a long time. Workers retry lock contention rather than dropping the request. |
| Rescore returns 429 | Check the Groq daily budget. |
| Redis rate limit isn't applied | Rate-limit checks fail open when Redis is unavailable; check Redis connectivity and service logs. |
| Changed source data has old extraction | Sync now resets processing flags and invalidates dependent scores; wait for the next processing/scoring pass or use the manual workflow endpoint. |

## Operational cautions

> [!IMPORTANT]
> **Deployment checklist for merging developers:**
>
> 1. Apply `python -m alembic upgrade head`.
> 2. Run `python -m app.services.resume_span_embedding_backfill_service`
>    once for an existing database.
> 3. Configure API instances with `WORKFLOW_WORKER_ENABLED=false`.
> 4. Start a separate standalone worker process.
> 5. Keep `WORKFLOW_SCHEDULER_ENABLED=false` until health, metrics,
>    initial sync, initial processing, and a manual workflow are verified.
> 6. Enable the scheduler on exactly one designated API instance only.

- Groq and embeddings can add latency and cost. Batch workflows deliberately serialize Groq calls and pause between records.
- Batch and single-record processing use PostgreSQL claims; abandoned claims become recoverable after `PROCESSING_CLAIM_TIMEOUT_MINUTES` (default 30). Keep this timeout longer than the longest expected single-record attempt, and apply `python -m alembic upgrade head` before deploying the claim fields.
- `POST /process-resume/batch-parallel` parallelizes only resume fetch/extract work; it does not parallelize Groq calls.
- Redis rate limiting is fail-open. Token-budget accounting is also best-effort; do not treat it as a hard provider quota.
- Manual score overrides preserve the calculated `overall_score` and set the effective ranking score. Current rankings still omit rows until a calculated score exists. See [auth.md](./auth.md) for access requirements.
- APScheduler is process-local, but its workflow execution is coordinated across replicas through Redis. Redis must be available for background and manual sync, processing, and scoring.
- On shutdown, the FastAPI lifespan pauses new scheduler ticks and waits for active dispatcher ticks before stopping APScheduler. Active stage workflows are handled by the queue worker's lease and requeue behavior.
- Apply `python -m alembic upgrade head` to create the `workflow_execution_logs` table before deploying this monitoring change.
- Execution history is not automatically pruned; apply the deployment's normal database retention policy to `workflow_execution_logs`.

## Tests

Run tests from the repository root:

```powershell
python -m pytest -q
```
