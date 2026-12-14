# Working APIs Reference

This document explains what each HTTP API does in this project, what it needs, what code path it invokes, and what its response means. The descriptions follow the current FastAPI routers and services, not just the short OpenAPI summaries.

- **Base URL for local use:** `http://127.0.0.1:8000`
- **OpenAPI/Swagger UI:** `http://127.0.0.1:8000/docs`
- **OpenAPI JSON:** `http://127.0.0.1:8000/openapi.json`
- **API prefix:** none; the paths below are root-relative.
- **Authentication header:** `X-API-Key: <raw-api-key>`, except `GET /health`.

Most protected endpoints are authenticated and rate-limited before the route handler runs. The exact router scope rules and known authorization mismatch are described in [auth.md](./auth.md). Examples below use `{candidate_id}`, `{job_id}`, and `{key_id}` as placeholders; replace them with actual database IDs.

## API lifecycle at a glance

```text
MySQL -- sync APIs --> PostgreSQL raw records
                         |
          +--------------+----------------+
          |                               |
  resume-processing APIs          job-processing APIs
  S3 -> text -> Groq -> skills     JD text -> Groq -> skills
  -> embedding -> resume_processed -> embedding -> job_processed
          |                               |
          +--------------+----------------+
                         |
             scoring APIs for a job
      rule score -> semantic/fallback -> final score
                         |
          ranked candidate and candidate-history APIs
```

For running the workflow from setup through ranking, see [USAGE_GUIDE.md](./USAGE_GUIDE.md).

## Authentication and scope shorthand

| Shorthand | Meaning |
|---|---|
| **Public** | No API key is required. |
| **Read** | Requires a key scoped `read` or `read_write`. |
| **Backend** | Requires a key scoped `read_write`. |
| **Key admin** | Requires a key scoped `key_admin`. |
| **Blocked scope combination** | The current router and endpoint dependencies cannot be satisfied by one supported key. |

`read_write` expands to read and write access for the current checks. `write` is a valid stored scope but no mounted router currently accepts a write-only key. A missing `X-API-Key` header is rejected by FastAPI request validation; an invalid key returns 401, an insufficient scope returns 403, and a per-key rate limit returns 429.

## API-key administration

These routes are mounted at `/admin` and require `key_admin`.

### `POST /admin/api-keys` — Create API Key

**Purpose:** Create a persisted API credential for a frontend or backend client.

**Request body:**

```json
{
  "name": "backend-worker",
  "scope": "read_write",
  "rate_limit_per_minute": 120
}
```

- `name`: required, 1–100 characters.
- `scope`: defaults to `read`. The implementation accepts `read`, `write`, or `read_write`.
- `rate_limit_per_minute`: integer >= 1; defaults to 60.

**What it does:** Generates a cryptographically random key, stores its SHA-256 hash and display prefix with metadata, and returns the raw key once. It records the acting key as `created_by_id`.

**Successful response:** `message`, plaintext `key`, `scope`, and `rate_limit_per_minute`. Save the key securely; it cannot be retrieved again.

**Errors:** 400 for an unsupported scope; 401/403 for authentication/authorization; 422 for invalid request fields.

**Important:** Although the route's descriptive text mentions `key_admin`, the handler rejects `key_admin` as a requested scope. The first admin key is created by `python -m scripts.create_initial_keys`.

### `GET /admin/api-keys` — List API Keys

**Purpose:** Let an administrator audit existing key records.

**Inputs:** No path, query, or request body.

**What it does:** Returns all keys ordered newest first. Each result contains metadata such as ID, creator ID, name, prefix, scope, status, active state, rate limit, and lifecycle timestamps.

**Secret handling:** Does not return raw API-key secrets.

### `GET /admin/api-keys/{key_id}` — Get API Key

**Purpose:** Inspect one key's metadata, typically to verify its scope/status or find its prefix.

**Inputs:** `key_id` path parameter.

**Success:** One metadata object; never the plaintext key.

**Errors:** 404 if the key ID does not exist; 401/403 for authentication/authorization.

### `POST /admin/api-keys/{key_id}/revoke` — Revoke API Key

**Purpose:** Disable a key while retaining its database record and audit timestamps.

**Inputs:** `key_id` path parameter; no request body.

**What it does:** Sets `is_active=false`, `status=revoked`, and `revoked_at`. Future requests using the key fail authentication.

**Success:** `message`, key `id`, and `status`.

**Errors:** 404 if absent; 409 if lifecycle protections prevent revocation (for example, self-revocation or removing the last active admin key); 401/403 for authentication/authorization.

### `DELETE /admin/api-keys/{key_id}` — Delete API Key

**Purpose:** Permanently remove a key record rather than retaining a revoked record.

**Inputs:** `key_id` path parameter; no request body.

**What it does:** Deletes the row after applying API-key lifecycle protections.

**Success:** `message` and deleted `id`.

**Errors:** 404 if absent; 409 if lifecycle protections prevent deletion; 401/403 for authentication/authorization.

## Candidate read APIs

### `GET /candidate/{candidate_id}` — Get candidate by ID

**Access:** Read.

**Purpose:** Return the synchronized candidate's public/raw profile fields for a client display.

**Inputs:** `candidate_id` path parameter.

**Response fields:** Candidate ID, first/last name, email, current designation, current company, city, state, country, and candidate type. It does not return the full parsed resume JSON or embedding.

**Errors:** 404 if the candidate is not in `candidate_raw`; 401/403 for authentication/authorization.

### `GET /candidate/{candidate_id}/scores` — Get candidate score history

**Access:** Read.

**Purpose:** Show this candidate's finalized scoring results across jobs.

**Inputs:** `candidate_id` path parameter.

**What it does:** Confirms the candidate exists, selects that candidate's score rows with a non-null `overall_score`, and sorts them by overall score descending.

**Response shape:**

```json
{
  "candidate_id": 123,
  "total_jobs_scored": 1,
  "results": [
    {
      "job_id": 456,
      "overall_score": 82.5,
      "rule_score": 80.0,
      "semantic_score": 85.0,
      "matched_skills": ["Python"],
      "missing_skills": [],
      "recommendation": "Example recommendation"
    }
  ]
}
```

The numeric values and recommendation above are illustrative. A row is omitted until it has an overall score.

**Errors:** 404 if the candidate is absent; 401/403 for authentication/authorization.

## Job read API

### `GET /jobs/{job_id}` — Get job by ID

**Access:** Read.

**Purpose:** Return synchronized job metadata for a client display.

**Inputs:** `job_id` path parameter.

**Response fields:** Job ID, title, company, employment type, work type, location, min/max experience, and job status. It does not return processed structured JD JSON or an embedding.

**Errors:** 404 if the job is absent from `jobs_raw`; 401/403 for authentication/authorization.

## Scoring APIs

These routes share the `scoring` tag and are mounted in `app/main.py` with the **Read** dependency. Therefore a `read` key can currently call the three score-generation POST endpoints as well as the read endpoints. Their OpenAPI descriptions say the POST operations require `read_write`, but no endpoint-level dependency enforces that stricter scope. This is a mismatch between the published descriptions and runtime authorization.

### `POST /generate-score/{job_id}` — Generate rule score

**Runtime access:** Read (`read` or `read_write`). The endpoint's OpenAPI description says `read_write`, but the mounted router currently enforces Read.

**Purpose:** Calculate the rule-based match for one job against all candidates with structured resumes.

**Inputs:** `job_id` path parameter; no request body.

**Preconditions:** `jobs_raw.jobs_posted_status` must equal `POSTED`; `job_processed` must have `structured_json`. Candidate rows need structured resumes in `resume_processed`.

**What it does:** Compares required/preferred skills, experience, education, and location. It also reads pgvector embedding similarity and stores a score row/evidence for each processable candidate/job pair.

**Successful response:** Includes `job_id`, `status=completed`, `scored`, and `skipped`.

**Not ready response:** `{"job_id": ..., "status": "job_not_ready"}` if the raw/processed job or JD structure is missing.

**Ineligible response:** `{"job_id": ..., "status": "job_not_eligible"}` if the posting status is not `POSTED`.

**Does not do:** It does not produce the final score; semantic scoring and finalization are separate stages.

### `POST /generate-semantic-score/{job_id}` — Generate semantic score

**Runtime access:** Read (`read` or `read_write`). The endpoint's OpenAPI description says `read_write`, but the mounted router currently enforces Read.

**Purpose:** Add the semantic stage after rule scoring, using Groq for selected candidates and a deterministic fallback for others.

**Inputs:** `job_id` path parameter; no request body.

**Preconditions:** The job must have `jobs_posted_status = 'POSTED'`, structured JSON, and candidate/job score rows with rule scores.

**What it does:** Selects pending rows, ranks candidates using rule score and embedding similarity, and sends only eligible top candidates to the semantic LLM review. Other pending rows receive a blend of rule score and embedding similarity. Results include semantic score, strengths/weaknesses, recommendation, and score source as applicable.

**Responses:** `job_not_ready` if the JD is not ready; otherwise a completed summary with `llm_reviewed`, `llm_failed`, and `fallback_scored`. If nothing is pending, the counts are zero.

**Ineligible response:** `{"job_id": ..., "status": "job_not_eligible"}` if the posting status is not `POSTED`.

**Does not do:** It does not calculate `overall_score`; call finalization afterward.

### `POST /finalize-score/{job_id}` — Finalize score

**Runtime access:** Read (`read` or `read_write`). The endpoint's OpenAPI description says `read_write`, but the mounted router currently enforces Read.

**Purpose:** Produce final overall scores for rows that already have both a rule score and a semantic score.

**Inputs:** `job_id` path parameter; no request body.

**Precondition:** `jobs_posted_status` must equal `POSTED`.

**What it does:** Applies `RULE_SCORE_WEIGHT` and `SEMANTIC_SCORE_WEIGHT`, saves `overall_score`, then invalidates cached rankings for the job. It refreshes posting status before commit and rolls back if the job is no longer posted.

**Successful response:** `job_id`, `status=completed`, and `finalized` row count. Rows missing either input score are not finalized.

**Ineligible response:** `{"job_id": ..., "status": "job_not_eligible"}` if the job is not posted at entry or becomes inactive before finalization commits.

### `GET /jobs/{job_id}/candidates` — Get ranked candidates

**Access:** Read.

**Purpose:** Return finalized candidates for a job in ranked/paginated form.

**Path input:** `job_id`.

**Query parameters:**

| Name | Default | Purpose |
|---|---:|---|
| `page` | 1 | 1-based page number. |
| `page_size` | 20 | Number of results to return on a page. |
| `min_score` | none | Optional minimum `overall_score` filter. |
| `sort_by` | `overall_score` | `overall_score`, `rule_score`, `semantic_score`, or `experience_score`. Unknown values fall back to `overall_score`. |
| `sort_order` | `desc` | `desc` sorts descending; any other value selects ascending in the current implementation. |

**What it does:** Requires the current posting status to be `POSTED`, selects rows with non-null overall scores, applies the score filter and sort, paginates, and returns score evidence and recommendation fields. Posting status is refreshed before cache lookup and rechecked before returning results. Redis may serve a cached response; cache failure falls back to PostgreSQL.

**Response shape:** Job ID, total candidate count, requested page/page size, total pages, and `results`. Each result includes component scores, overall score, matched/missing skills, evidence, strengths, weaknesses, recommendation, score source, and override metadata.

**Inactive job response:** Returns `status=job_not_eligible` with zero candidates and an empty `results` list. Historical job and score rows are retained but are not returned as current rankings.

### `GET /groq-budget` — Get Groq budget status

**Access:** Read.

**Purpose:** Let an operator check the configured daily token limit and tracked usage before running AI-heavy work.

**Inputs:** None.

**Response fields:** `daily_limit`, `used_today`, `remaining`, and `percent_used`.

**Notes:** Usage is tracked through Redis from Groq response token counts. If Redis usage reads fail, the token helper reports zero used; treat the value as operational visibility, not a hard quota guarantee.

## Synchronization APIs

All sync endpoints require **Backend** access and take no request body or path/query parameters.

The source repositories read content rows from MySQL, upsert them into PostgreSQL raw tables, and update the entity sync timestamp. Candidate sync excludes inactive/rejected candidates; JD content sync selects jobs with `job_status = 1`. After each initial or incremental job content sync, a separate full-source query reads every `job_id` and `jobs_posted_status` without a `job_status` filter. It updates only the posting status of matching existing PostgreSQL rows; it does not create missing JDs or trigger reprocessing. Non-`POSTED` jobs are tracked from their first successful status observation and purged on a later sync after 24 hours; their score rows are retained. Only `jobs_posted_status = 'POSTED'` makes a job eligible for scoring or JD processing. See [architecture.md](./architecture.md) for reconciliation and retention details.

### `POST /sync/initial/candidates` — Initial candidate sync

**Purpose:** Import all eligible candidates from MySQL into `candidate_raw`.

**Response:** One sync result with `entity=candidate`, `mode=initial`, `synced_count`, and `status=success`.

### `POST /sync/initial/jobs` — Initial job sync

**Purpose:** Upsert job content selected by the existing `job_status = 1` MySQL query, then reconcile the posting status of all source jobs into matching existing `jobs_raw` records. Status reconciliation does not insert missing jobs or reprocess JD content.

**Response:** One sync result with `entity=job`, `mode=initial`, `synced_count`, and `status=success`. `synced_count` counts content rows upserted, not status-only updates.

### `POST /sync/initial/all` — Initial full sync

**Purpose:** Run initial candidate sync and then initial job sync in sequence.

**Response:** A two-element list of sync results, one for each entity.

### `POST /sync/incremental/candidates` — Incremental candidate sync

**Purpose:** Import eligible candidates whose source `updated_at` is later than the saved candidate cursor.

**Response:** One sync result with `entity=candidate`, `mode=incremental`, and the synced count.

### `POST /sync/incremental/jobs` — Incremental job sync

**Purpose:** Upsert job content whose source `updated_at` is later than the saved job cursor, then reconcile posting statuses from a full, unfiltered source snapshot. Thus a posting-status-only change is synchronized even if the JD content query does not return the row.

**Response:** One sync result with `entity=job`, `mode=incremental`, and the content-row synced count. The cursor advances only after status reconciliation succeeds.

### `POST /sync/incremental/all` — Incremental full sync

**Purpose:** Run candidate incremental sync followed by job incremental sync.

**Response:** A two-element list of sync results. This is also the operation used by the scheduled sync worker.

## Resume processing APIs

All resume-processing routes require **Backend** access.

### `POST /process-resume/{candidate_id}` — Process Resume

**Purpose:** Process one candidate's S3 resume through extraction, structuring, skill normalization, and embedding.

**Inputs:** `candidate_id` path parameter; no request body.

**Requirements:** Candidate must exist in PostgreSQL and have a resume URL and filename. The filename extension must be `.pdf` or `.docx`; the object must be accessible in the configured S3 bucket.

**Processing:** Downloads the file, extracts/cleans text, checks a SHA-256 content hash, calls Groq, merges deterministic skill matches, optionally generates an embedding, stores the result in `resume_processed`, and updates the raw candidate's `resume_processed` flag on structured/parsed-only or unchanged results.

**Response status values:** `structured`, `parsed_only`, `unchanged`, `no_resume`, `unsupported_format`, `failed`, or `not_found`. The response may also include `text_length`, `embedded`, or an error depending on status.

**Important:** This route processes a candidate identified by ID; it is not an upload API.

### `POST /process-resume/batch` — Process Resume Batch

**Purpose:** Process candidates that have `resume_processed=false` and a non-null resume URL.

**Inputs:** None.

**What it does:** Processes candidates sequentially and waits `GROQ_BATCH_DELAY_SECONDS` after each candidate. It isolates per-candidate failures so the batch can continue.

**Response:** Summary with `total_pending`, `succeeded`, `skipped`, `failed`, and `failed_details`. `structured` and `parsed_only` count as succeeded; unchanged/no-resume outcomes are treated as skipped where returned by the service.

### `POST /process-resume/batch-parallel` — Process Resume Batch Parallel

**Purpose:** Improve I/O throughput for pending resume backfills.

**Inputs:** None.

**What it does:** Runs S3 download, text extraction, and cleaning concurrently with a maximum fetch concurrency of five. Groq structuring and embedding still run sequentially with the configured delay.

**Response:** Batch summary with pending/succeeded/skipped/failed counts and failure details. This changes fetch concurrency, not LLM call concurrency.

## Job-processing APIs

All job-processing routes require **Backend** access.

### `POST /process-job/{job_id}` — Process Job

**Purpose:** Parse one job description into structured requirements and generate its embedding.

**Inputs:** `job_id` path parameter; no request body.

**Precondition:** `jobs_posted_status` must equal `POSTED`; the current status is read before processing and checked again before the result is stored.

**Processing:** Loads the raw job description from `jobs_raw`, checks its SHA-256 hash, cleans it, calls Groq for structured JD data, supplements required skills with deterministic skill detection while keeping preferred skills separate, and generates an embedding when structured output is available. Saves the result in `job_processed`.

**Response statuses:** `structured`, `parsed_only`, `unchanged`, `no_description`, `not_found`, or `job_not_eligible`. A structured job is marked `jd_processed=true`; parsed-only output is retained but remains pending for retry/processing.

### `POST /process-job/batch` — Process Job Batch

**Purpose:** Process only posted raw jobs with `jd_processed=false` and a non-null description.

**Inputs:** None.

**What it does:** Processes jobs sequentially and delays between attempts using `GROQ_BATCH_DELAY_SECONDS`.

**Response:** Summary with total pending, succeeded, skipped, failed, and failure details.

### `POST /process-job/retry-failed` — Retry Failed Jobs

**Purpose:** Retry Groq structuring for posted job rows already stored with `parse_status=PARSED_ONLY`.

**Inputs:** None.

**What it does:** Reuses the cleaned JD; it does not fetch or clean the description again. On success it stores structured output and an embedding, changes status to `STRUCTURED`, clears the parse error, and marks the raw job processed. Non-posted jobs are skipped.

**Response:** `total_pending`, `succeeded`, and `failed` counts.

## Embedding backfill APIs

Both require **Backend** access and use chunks of 32 records.

### `POST /embeddings/backfill/resumes` — Backfill Resume Embeddings

**Purpose:** Generate embeddings for `resume_processed` rows that have structured JSON but a null embedding.

**What it does:** Encodes each row's cleaned resume text, commits each successful chunk, and logs/rolls back failed chunks.

**Response:** `total_pending` and `embedded`.

### `POST /embeddings/backfill/jobs` — Backfill Job Embeddings

**Purpose:** Generate embeddings for `job_processed` rows that have structured JSON but a null embedding.

**What it does:** Encodes each row's cleaned JD, commits each successful chunk, and logs/rolls back failed chunks.

**Response:** `total_pending` and `embedded`.

## Scoring-admin APIs

Both routes are mounted with the backend-wide `read_write` requirement. The manual override additionally has a route-level `key_admin` requirement, which currently creates an unsatisfiable scope combination for any single key.

### `POST /jobs/{job_id}/rescore` — Rescore Job Now

**Effective access:** Backend (`read_write`).

**Purpose:** Run the full scoring cycle for one job with one API call.

**Inputs:** `job_id` path parameter; no request body.

**What it does, in order:**

1. Checks the remaining Groq daily token budget.
2. Acquires a Redis per-job rescore lock.
3. Runs rule scoring.
4. Runs semantic scoring and fallback scoring.
5. Finalizes overall scores and invalidates ranked-result cache entries.
6. Releases the lock in a `finally` block.

**Response:** `job_id`, `status=completed`, and nested `rule`, `semantic`, and `final` results. A non-posted job is skipped by each scoring service; its nested stage responses report `status=job_not_eligible`.

**Errors:** HTTP 429 when the configured budget is insufficient or a rescore lock is already held. A missing/unstructured job can return a nested `job_not_ready` result from the rule or semantic stage rather than a route-level not-found response.

### `PATCH /candidate/{candidate_id}/scores/{job_id}` — Override Score

**Effective access:** **Blocked by current scope composition.** The router requires `read_write` and the handler also requires `key_admin`; no supported key passes both.

**Intended purpose:** Store an administrator-supplied score and audit note for one candidate/job score row.

**Request body:**

```json
{
  "override_score": 85,
  "note": "Reviewed by recruiter"
}
```

- `override_score`: required number from 0 to 100.
- `note`: required string, 1–1000 characters.

**If the access mismatch is corrected:** The handler finds the score row, stores override value/note, the key's name, source `manual_override`, and override timestamp. It returns 404 if there is no score row for the pair.

**Current behavior:** Requests from either a `read_write` or `key_admin` key are rejected with 403 at one of the two dependencies. In addition, the stored override does not replace `overall_score`, so current ranked results continue sorting/filtering by the calculated overall score.

## Public health API

### `GET /health` — Health check

**Access:** Public.

**Purpose:** Basic liveness check that confirms the FastAPI process can answer requests. It does not verify connectivity to MySQL, PostgreSQL, Redis, S3, or Groq.

**Response:** `{"status": "ok", "app": "<configured app name>", "env": "<configured environment>"}`.

## Recommended API call order

For a new dataset/job, use a `read_write` key and call:

1. `POST /sync/initial/all` (or the incremental variant after the first sync).
2. `POST /process-resume/{candidate_id}` or `/process-resume/batch`.
3. `POST /process-job/{job_id}` or `/process-job/batch`.
4. `POST /generate-score/{job_id}`.
5. `POST /generate-semantic-score/{job_id}`.
6. `POST /finalize-score/{job_id}`.
7. `GET /jobs/{job_id}/candidates`.

Alternatively, after steps 1–3, `POST /jobs/{job_id}/rescore` runs steps 4–6. See [USAGE_GUIDE.md](./USAGE_GUIDE.md) for PowerShell examples and local run instructions.

## Notes on API responses and implementation

- Most routes do not define a custom response model, so their JSON fields follow the returned service dictionaries described above.
- Processing and scoring APIs are synchronous work initiated by an HTTP request; large batches can take a long time and consume Groq/embedding resources.
- The batch processing APIs report per-row failures in their result summaries; check `logs/app.log` for details.
- `GET /candidate/{candidate_id}` and `GET /jobs/{job_id}` return raw metadata, not full structured extraction records. Full processed content is stored in PostgreSQL tables `resume_processed` and `job_processed`.
- Scheduler jobs invoke sync, processing, and scoring services internally. They do not call the protected HTTP endpoints and are not listed as separate API routes.
