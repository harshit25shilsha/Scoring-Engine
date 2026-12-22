# API Authentication and Authorization

Protected HTTP routes use persisted API keys in the `api_keys` PostgreSQL table. The implementation is in `app/core/auth.py` and `app/core/api_keys.py`; router-level requirements are attached in `app/main.py`.

## Request authentication

Send the key in the `X-API-Key` header:

```http
X-API-Key: <raw-api-key>
```

For a protected route, the request flow is:

1. FastAPI requires the `X-API-Key` header. If the header is absent, request validation rejects the request (normally HTTP 422). An empty value reaches the explicit auth check and returns HTTP 401.
2. The supplied raw value is SHA-256 hashed.
3. PostgreSQL is queried for a matching key whose `is_active` is true and `status` is `active`.
4. A valid key's `last_used_at` timestamp is updated and committed.
5. The per-key Redis fixed-window rate limit is checked.
6. The router and, where configured, endpoint-specific scope dependency checks authorization.
7. The endpoint runs only if all dependency checks pass.

Invalid, inactive, or revoked keys return HTTP 401. A valid key without an allowed scope returns HTTP 403. An exceeded per-key limit returns HTTP 429.

There is no `SECRET_KEY`, `API_KEYS` environment-variable list, or anonymous fallback for protected endpoints in this implementation. The older `document.md` described such configuration, but it does not match the current code.

## Key storage and lifecycle

- Keys are generated with `secrets.token_urlsafe(32)`.
- Only a SHA-256 hash is used for lookup/storage. The first eight characters are stored as a display prefix.
- The raw key is returned only at creation time; list/get endpoints return metadata, never the secret.
- Persisted metadata includes name, scope, status, active flag, per-minute limit, creator key ID, and created/revoked/last-used timestamps.
- Revocation sets `is_active=false`, `status=revoked`, and `revoked_at`; it stops future authentication.
- Deletion removes the database row.
- The management code prevents a key from revoking/deleting itself, prevents removal of the last active `key_admin`, and restricts an admin key from removing another admin's created keys. Active key-admin keys cannot be removed by another key-admin through the normal management API.

### Bootstrap the first `key_admin`

After configuration and migrations are ready, run:

```powershell
python -m scripts.create_initial_keys
```

The script checks for an existing active `key_admin` and, if none exists, creates one at 120 requests per minute and prints its raw secret once. Save it in a secrets manager or other secure store. The admin API cannot create a `key_admin` key; it can create `read`, `write`, and `read_write` keys only.

Use the bootstrap key to create application keys:

```http
POST /admin/api-keys
X-API-Key: <key-admin-secret>
Content-Type: application/json

{
  "name": "backend-service",
  "scope": "read_write",
  "rate_limit_per_minute": 120
}
```

The response contains the raw key once. Store it securely and do not place it in source control or logs. Key listing and retrieval return key metadata only.

### Create `read` and `read_write` keys

The bootstrap `key_admin` key is for key management only. It cannot call sync,
processing, scoring, or ranked-read endpoints. Create separate application keys
for those operations:

```http
POST /admin/api-keys
X-API-Key: <key-admin-secret>
Content-Type: application/json

{
  "name": "ranking-reader",
  "scope": "read",
  "rate_limit_per_minute": 60
}
```

Create a second key with `"scope": "read_write"` for backend/manual workflows.
The create response returns the raw key once:

```json
{
  "message": "API key created successfully. Store this raw key securely; it will only be shown once.",
  "key": "<raw-key>",
  "scope": "read_write",
  "rate_limit_per_minute": 120
}
```

Store the raw `read` and `read_write` values as separate secrets. Use:

- the raw `read` key in `X-API-Key` for read endpoints such as
  `GET /jobs/{job_id}/candidates`;
- the raw `read_write` key in `X-API-Key` for manual workflow POSTs such as
  `POST /jobs/{job_id}/rescore`;
- the raw `key_admin` key only for `/admin/api-keys` management requests.

The create response does not include a database key ID. `GET /admin/api-keys`
returns metadata including each key's `id`; that ID is for management operations
such as revoke/delete. API calls authenticate with the raw key value in the
`X-API-Key` header, not with the numeric key ID.

The complete manual scoring sequence is:

```http
POST /jobs/{job_id}/rescore
X-API-Key: <raw-read-write-key>
```

Poll the returned `status_url` with the same `read_write` key. Read the final
ranking with:

```http
GET /jobs/{job_id}/candidates
X-API-Key: <raw-read-key>
```

## Available scopes and current route gates

Valid persisted scopes are `read`, `write`, `read_write`, and `key_admin`.

`read_write` is normalized to the permission set `{read, write, read_write}`. `read`, `write`, and `key_admin` remain individual values. `require_scope()` authorizes when any normalized key scope intersects a dependency's allowed scopes.

| Router / endpoints | Required scope(s) | Access |
|---|---|---|
| `GET /health` | None | Public liveness check. |
| `/admin/api-keys...` | `key_admin` | Create/list/get/revoke/delete API keys. The router and management handlers both require this scope. |
| `GET /candidate/{candidate_id}` | `read` or `read_write` | Candidate details. |
| `GET /candidate/{candidate_id}/scores` | `read` or `read_write` | Candidate score history. |
| `GET /jobs/{job_id}` | `read` or `read_write` | Job details. |
| `GET /jobs/{job_id}/candidates` | `read` or `read_write` | Ranked candidate results. |
| `GET /groq-budget` | `read` or `read_write` | Token-budget status. |
| `/sync/...` | `read_write` | Initial and incremental synchronization. |
| `/process-resume/...` | `read_write` | Single/batch resume processing. |
| `/process-job/...` | `read_write` | Single/batch/retry job processing. |
| `/embeddings/...` | `read_write` | Embedding backfill. |
| `POST /generate-score/...` | `read_write` | Advanced rule-score stage. |
| `POST /generate-semantic-score/...` | `read_write` | Advanced semantic/fallback-score stage. |
| `POST /finalize-score/...` | `read_write` | Advanced overall-score finalization stage. |
| `POST /jobs/{job_id}/rescore` | `read_write` | Full rescore cycle. |
| `PATCH /candidate/{candidate_id}/scores/{job_id}` | `key_admin` | Manual override. |

### Scope notes

`score_admin_router` allows either `read_write` or `key_admin` at router level. The rescore endpoint additionally requires `read_write`; score override additionally requires `key_admin`. Thus the two operations have distinct, usable permissions.

The three individual score-generation endpoints are for advanced/manual stage control. Most callers should use `POST /jobs/{job_id}/rescore` to run the complete sequence. A `write`-only key is accepted by the key-creation helper but no current route group uses `write` as an allowed scope; use `read_write` for backend/system endpoints.

The scoring read endpoints still allow `read` or `read_write`; only the score-generation POST routes require `read_write`.

## Per-key rate limiting

`check_rate_limit()` uses a Redis counter for each API-key ID and UTC minute (`rate_limit:<id>:YYYYMMDDHHMM`). The counter expires after 60 seconds; requests above `rate_limit_per_minute` receive HTTP 429. This is a fixed-window limit, so the minute boundary can allow bursts across adjacent windows.

If the Redis rate-limit operation raises an exception, the failure is logged and the request is allowed to continue. Therefore the configured per-key rate is best-effort while Redis is unavailable, not a fail-closed security boundary.

The separate rescore lock and ranked-results cache also use Redis, but are not part of authentication. Their behavior is documented in [architecture.md](./architecture.md).

## API-key management endpoints

All endpoints below require `key_admin`:

| Method and path | Behavior |
|---|---|
| `POST /admin/api-keys` | Create `read`, `write`, or `read_write` key. The request validates name length and rate limit >= 1. |
| `GET /admin/api-keys` | List key metadata; raw secrets are never returned. |
| `GET /admin/api-keys/{key_id}` | Get one key's metadata. |
| `POST /admin/api-keys/{key_id}/revoke` | Revoke a key; returns 404 if missing and 409 for protected-key lifecycle conflicts. |
| `DELETE /admin/api-keys/{key_id}` | Permanently delete a key; returns 404 if missing and 409 for protected-key lifecycle conflicts. |

## Configuration and security practices

Auth uses PostgreSQL and Redis settings loaded by `app/config/settings.py`. Keep database credentials, AWS credentials, the Groq key, and raw API keys in deployment secret storage. Do not commit `.env` values. The code logs API-key metadata changes and usage timestamps, but API responses after creation do not expose stored raw secrets.

The per-key rate limit is stored in PostgreSQL with each key. The Redis counter is ephemeral and is not a durable audit record. Key lifecycle metadata and `last_used_at` are persisted in PostgreSQL; raw keys are not returned again after creation. The API does not include user/password sessions or JWT authentication.
