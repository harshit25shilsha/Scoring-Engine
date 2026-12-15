# Run and Use Scoring Engine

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

Apply the PostgreSQL schema migrations:

```powershell
alembic upgrade head
```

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

## Create API keys for use

Use the bootstrap key to create a backend key. Replace the sample name/rate as needed:

```powershell
$adminKey = "<raw key printed by create_initial_keys>"
$createdKey = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/admin/api-keys" `
  -Headers @{ "X-API-Key" = $adminKey } `
  -ContentType "application/json" `
  -Body (@{
    name = "local-backend"
    scope = "read_write"
    rate_limit_per_minute = 120
  } | ConvertTo-Json)

$apiKey = $createdKey.key
$headers = @{ "X-API-Key" = $apiKey }
```

`$apiKey` is a plaintext secret returned once. Store it securely. Use a separate `read` key for a read-only client. A `write`-only key can be created, but the currently mounted backend routes require `read_write`, so use `read_write` for sync, processing, embeddings, and scoring.

The management endpoints (`/admin/api-keys...`) require the `key_admin` scope. Most operational routes use `read_write`; read routes accept `read` or `read_write`. A known scope mismatch currently makes the manual score-override endpoint inaccessible to any single valid key; see [auth.md](./auth.md).

## Recommended first data run

For a first run, explicitly execute the stages in order. This avoids depending on background intervals while the database is being populated:

1. Synchronize source candidates and jobs.
2. Process candidate resumes.
3. Process job descriptions.
4. Generate candidate/job scores.
5. Read the rankings.

Initial synchronization is idempotent at the source ID level: repeated imports upsert the same candidate/job rows.

### 1. Import candidates and jobs

Use a backend `read_write` key:

```powershell
$syncResult = Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/sync/initial/all" `
  -Headers $headers
$syncResult
```

This calls candidate sync first, then job sync. Each result includes `entity`, `mode`, `synced_count`, and `status`. Content synchronization selects:

- candidates with `active_status = 1` and not rejected;
- jobs with `job_status = 1`.

After the JD content upsert, job sync separately fetches the latest `job_id` and `jobs_posted_status` for every source job, including jobs where `job_status = 0`. It updates only the status of matching existing PostgreSQL rows; it does not create missing historical JD rows or reprocess JD content. Incremental job sync performs this full status reconciliation even when the changed job is not returned by the content query.

The first successful snapshot that sees a job in any status other than `POSTED` starts its 24-hour local retention timer. If it returns to `POSTED`, the timer is canceled. After 24 hours, the next successful job sync deletes its `jobs_raw` and `job_processed` data, including the embedding, and clears cached rankings. Candidate score rows are retained as history. Run `alembic upgrade head` before deploying this behavior to create the tracking table.

The candidate source table must provide a resume filename and S3 URL for each candidate you intend to process. The job source table must provide a non-empty job description.

For subsequent imports, use:

```powershell
Invoke-RestMethod -Method Post -Uri "${baseUrl}/sync/incremental/all" -Headers $headers
```

Incremental content sync checks source `updated_at` against the saved per-entity cursor in PostgreSQL; job posting-status reconciliation is independent of that content filter. Syncing changed rows does not automatically clear their `resume_processed`/`jd_processed` flags. If already-processed content changes and needs updated extracted data, explicitly call its single-record processing endpoint. A posting-status-only change does not require reprocessing.

### 2. Process resumes

Resume processing starts from a candidate ID already present in PostgreSQL. It does not accept a file upload:

```powershell
$candidateId = 123
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/${candidateId}" `
  -Headers $headers
```

The service then:

1. Loads that candidate's raw row from PostgreSQL.
2. Requires both `resume_file_url` and `resume_file_name`.
3. Downloads the S3 object using the configured bucket and the key derived from the URL/path.
4. Extracts text from a `.pdf` or `.docx` file. Other extensions are unsupported.
5. Cleans the extracted text. For LLM input longer than 24,000 characters, it retains the beginning and ending sections and omits the middle.
6. Computes a SHA-256 hash of the downloaded bytes. If unchanged from the stored hash, it skips extraction and reports `unchanged`.
7. Calls Groq to produce structured resume data: profile/name, designation, experience, skills, education, work history, certifications, and summary.
8. Adds deterministic skill detection and canonicalization to the LLM skill list.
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
| `failed` | Download, extraction, or another processing step failed. |
| `not_found` | Candidate ID does not exist in PostgreSQL. |

For a bulk run, process pending candidate rows sequentially:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/batch" `
  -Headers $headers
```

The response summarizes pending, succeeded, skipped, and failed counts, plus failed details. `structured` and `parsed_only` count as succeeded by the batch. The batch pauses `GROQ_BATCH_DELAY_SECONDS` between candidates.

To speed up file I/O for a large backlog, use:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-resume/batch-parallel" `
  -Headers $headers
```

This parallelizes S3 download, extraction, and cleaning with a concurrency limit of five. Groq structuring and embedding remain sequential and delayed, so this does not increase Groq request concurrency.

### 3. Process job descriptions

Job descriptions are already stored in `jobs_raw` after synchronization. Process a single job by ID:

```powershell
$jobId = 456
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/${jobId}" `
  -Headers $headers
```

The service:

1. Loads the raw job and verifies its current `jobs_posted_status` is `POSTED`. Other statuses return `job_not_eligible` before Groq or embedding work.
2. Loads `JobRaw.job_description`; returns `no_description` if it is empty or `not_found` for an unknown job ID.
3. Hashes the original text. If unchanged, it rechecks the posting status before reporting `unchanged` and setting `jd_processed=true`.
4. Cleans the text and passes up to 24,000 characters to Groq, preserving its beginning and ending when truncation is needed.
5. Extracts job title, required/preferred skills, experience range, education requirements, responsibilities, employment type, and summary.
6. Supplements required skills with deterministic known-skill matches, keeping LLM-preferred skills out of the required set.
7. Marks skills extraction as uncertain when the description is at least 150 characters, structured output exists, and no required skills were found.
8. Generates an embedding when structured output is available.
9. Rechecks posting status before storing the result; if the job is no longer posted, it discards the generated result.
10. Otherwise, stores the cleaned description, structured JSON, vector, hash, status, error, and processing time in `job_processed`, and sets `jobs_raw.jd_processed=true` only when structured extraction succeeds.

Possible single-job statuses are `structured`, `parsed_only`, `unchanged`, `no_description`, `not_found`, and `job_not_eligible`. A `parsed_only` job remains pending but is retried only while its posting status is `POSTED`. Retry stored parsed-only job extractions with:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/retry-failed" `
  -Headers $headers
```

Process a pending batch with:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/process-job/batch" `
  -Headers $headers
```

Job batches are sequential, process only `POSTED` JDs, and use `GROQ_BATCH_DELAY_SECONDS` between attempts. Single-job processing and failed-structuring retries also skip non-posted jobs.

### 4. Generate scores

There are three explicit scoring stages. The job description and candidate resumes must have structured output before they can be used, and the job must have `jobs_posted_status = 'POSTED'`. This exact field is the scoring-eligibility source of truth; `job_status` is not an additional scoring condition. Automatic and direct scoring stages check eligibility. A non-posted job is skipped, while its historical job and score rows are retained.

```powershell
# Stage 1: rule scores for all structured resumes against this job
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/generate-score/${jobId}" `
  -Headers $headers

# Stage 2: LLM review of selected candidates and fallback scores for others
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/generate-semantic-score/${jobId}" `
  -Headers $headers

# Stage 3: combine rule and semantic scores into overall scores
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/finalize-score/${jobId}" `
  -Headers $headers
```

The rule stage computes skills, experience, education, and location scores, then combines active dimensions using their configured weights. PostgreSQL pgvector cosine similarity is also calculated and saved as a separate signal.

The semantic stage ranks pairs using their rule score and embedding similarity. Up to `SEMANTIC_REVIEW_TOP_N_PER_JOB` candidates meeting `SEMANTIC_REVIEW_MIN_RULE_SCORE` receive a Groq semantic review. The remaining candidates get a deterministic blend of rule score and embedding similarity instead of an LLM call. LLM failures can leave a semantic score empty, so that row will not be finalized until semantic scoring succeeds later.

The final stage computes:

```text
overall_score =
    rule_score * RULE_SCORE_WEIGHT
  + semantic_score * SEMANTIC_SCORE_WEIGHT
```

The two final weights are applied directly and are not normalized by the service; configure them to sum to 1 if you expect a 0–100 weighted average.

Before committing final scores, the service refreshes the job's posting status and rolls back finalization if the status changed away from `POSTED` during scoring. Ranked-candidate retrieval checks status before consulting the cache and again before returning results, so cached rankings are not served for inactive jobs. Status changes invalidate the job's cached ranking variants.

For a one-call rule → semantic → final sequence, use the rescore endpoint:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "${baseUrl}/jobs/${jobId}/rescore" `
  -Headers $headers
```

This endpoint requires enough remaining Groq budget and acquires the shared workflow Redis lock. Insufficient budget returns HTTP 429; a running workflow returns HTTP 409, and unavailable lock coordination returns HTTP 503. It is often the simplest way to rescore one job after processing its new/changed data.

### 5. Read ranked candidates

Read only candidates with a non-null finalized `overall_score`:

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
- `min_score` (minimum overall score)
- `sort_by`: `overall_score`, `rule_score`, `semantic_score`, or `experience_score`
- `sort_order`: `desc` or `asc`

The response includes candidate IDs, scores, matched/missing skills, evidence, strengths/weaknesses, recommendation, score source, and override metadata. Ranked responses are cached in Redis and invalidated when final scores are recalculated.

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

Starting the API also starts one coordinated APScheduler dispatcher:

| Stage | Setting | Work |
|---|---|---|
| Incremental sync | `SYNC_INTERVAL_MINUTES` (default 2) | Sync candidates, then jobs. |
| Auto processing | `AUTO_PROCESSING_INTERVAL_MINUTES` | Sync first, then process pending resumes and jobs. |
| Auto scoring | `AUTO_SCORING_INTERVAL_MINUTES` | Sync and process first, then score posted jobs with missing candidate-pair overall scores, up to `MAX_JOBS_PER_SCORING_CYCLE`. |

The processing schedule runs pending records and retries `PARSED_ONLY`/`FAILED` extraction records. The scoring schedule considers jobs marked `jd_processed=true`, with `jobs_posted_status = 'POSTED'`, and candidate pairs without an overall score. `DAILY_TOKEN_LIMIT` is checked before an auto-scoring cycle; a cycle can be skipped when the configured budget appears exhausted.

The dispatcher checks once per minute and runs due stages in sync → processing → scoring order. A due downstream stage runs its prerequisites first, so sync or processing can run earlier than its own interval. Stage timestamps are shared in Redis, retained across application restarts, and updated after each stage attempt. If processing reports failed items, due scoring is deferred and retried at its next interval after the prerequisite processing pass. Run initial sync and first processing manually when bringing up a new database.

Scheduled work and manual sync, processing, and scoring endpoints share a renewable Redis execution lock across application replicas. If another workflow holds the lock, manual requests receive HTTP 409; if Redis is unavailable or lock ownership is lost, requests fail with HTTP 503 rather than proceeding without coordination. Scheduler activity is logged with `[scheduler]` prefixes. Due workflow runs are also recorded in PostgreSQL with start/end times, status (`success`, `partial`, `failed`, or `skipped`), stage summaries, and failure details. Idle dispatcher ticks are not stored; lock-contention skips are stored. A monitoring-write failure is logged and does not prevent workflow execution.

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

SELECT candidate_id, job_id, rule_score, semantic_score, overall_score, score_source
FROM candidate_job_scores
WHERE job_id = 456
ORDER BY overall_score DESC NULLS LAST;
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
| Rescore returns 429 | Check the Groq daily budget. A concurrent sync/process/score workflow returns 409. |
| Redis rate limit isn't applied | Rate-limit checks fail open when Redis is unavailable; check Redis connectivity and service logs. |
| Changed source data has old extraction | Sync does not reset processing flags; invoke the single-record processing endpoint explicitly. |

## Operational cautions

- Groq and embeddings can add latency and cost. Batch workflows deliberately serialize Groq calls and pause between records.
- Batch and single-record processing use PostgreSQL claims; abandoned claims become recoverable after `PROCESSING_CLAIM_TIMEOUT_MINUTES` (default 30). Keep this timeout longer than the longest expected single-record attempt, and apply `alembic upgrade head` before deploying the claim fields.
- `POST /process-resume/batch-parallel` parallelizes only resume fetch/extract work; it does not parallelize Groq calls.
- Redis rate limiting is fail-open. Token-budget accounting is also best-effort; do not treat it as a hard provider quota.
- The manual score override currently stores audit metadata but does not change `overall_score`; its route also has an incompatible pair of scopes. See [auth.md](./auth.md).
- APScheduler is process-local, but its workflow execution is coordinated across replicas through Redis. Redis must be available for background and manual sync, processing, and scoring.
- On shutdown, the FastAPI lifespan pauses new scheduler ticks and waits for the active coordinated workflow to finish before stopping APScheduler. This can delay shutdown while a long batch is active.
- Apply `alembic upgrade head` to create the `workflow_execution_logs` table before deploying this monitoring change.
- Execution history is not automatically pruned; apply the deployment's normal database retention policy to `workflow_execution_logs`.

## Tests

Run tests from the repository root:

```powershell
python -m pytest -q
```
