# AegisCore AI Phase 3 Architecture: Policy Intelligence and Evidence Retrieval

## Status and scope

Planning document for Phase 3. It is grounded in the merged Phase 1 and Phase 2
source at `main` commit `0c29dd7` and does not claim that policy routes, parser
isolation, pgvector, policy tables, or provider integrations already exist.

Phase 3 adds a governed policy-document catalogue, safe text extraction,
versioned section chunks, an embedding interface, pgvector retrieval, and concise
evidence-grounded explanations for human requesters and approvers. The first
implementation and CI corpus is synthetic. Production policy uploads and external
provider calls remain disabled until the required owner approvals are recorded.

Phase 3 does not add a Risk Agent, Audit Agent, automatic approval or rejection,
live LLM/embedding calls, OCR, arbitrary URL fetching, a second vector database,
or an additional general-purpose microservice.

## Verified repository baseline

- The application is a React 19 / TypeScript / Vite web app, Express 5 API, and
  separate Python 3.13 FastAPI AI service. The API uses Prisma 7.10.1 with the
  PostgreSQL driver adapter; AI persistence uses psycopg and raw SQL, with
  Alembic owning only AI schema migrations.
- Express owns session authentication and live role resolution. The private
  service-authenticated HTTPS resolver checks the browser cookie, exact Origin,
  CSRF token, active user, token revocation, and current roles. FastAPI uses the
  returned short-lived context and does not receive the JWT signing secret.
- Nginx is the public browser entry. It proxies `/api/` to Express and `/ai/v1/`
  to FastAPI. FastAPI has no host-published port. `ai-browser` and `ai-resolver`
  are separate internal networks; Nginx is not on `ai-resolver`.
- PostgreSQL is currently `postgres:17-alpine` in Compose, with the named
  `aegiscore-postgres` data volume. CI has separate PostgreSQL 17 services for
  `aegiscore_test` and `aegiscore_ai_test`. AI integration fixtures create
  separate migration/runtime roles after an exact first-operation database
  identity check.
- Alembic's migration environment connects with raw psycopg, checks the
  configured database name before SQLAlchemy dialect discovery, then creates
  `ai` and stores `ai.alembic_version` there. Phase 2 tables and application
  persistence are under `ai`; no vector extension or policy table exists.
- The AI integration fixture's temporary migrator currently receives
  `CONNECT, CREATE ON DATABASE aegiscore_ai_test`; that permission is broader
  than the target Phase 3 model. Production/test bootstrap should pre-create
  `ai` owned by the migration identity, then limit the non-superuser migrator
  to `CREATE` within `ai` and revoke database-level `CREATE`. Verify the
  existing `CREATE SCHEMA IF NOT EXISTS ai` Alembic preflight still works with
  this narrower role; if it does not, make a reviewed minimal bootstrap change
  rather than granting broad privileges indefinitely.
- The AI runtime exposes the Phase 2 conversation API and uses the deterministic
  `StubExtractor`/provider path. Its API and ORM types do not include policy
  documents, chunks, embeddings, citations, or policy administration.
- Express has `REQUESTER`, `APPROVER`, and `ADMIN` roles and an append-only
  `AdminAuditEvent` for user-role replacement. That table requires a target user
  and its current action enum is role-specific, so it is not a suitable policy
  publication log without changing core Prisma business schema.
- **Pre-existing runtime blocker:** `app.main` requires `AI_DATABASE_URL` when a
  persisted conversation route opens a repository connection, but current
  `docker-compose.yml` and `apps/ai-service/.env.example` do not provide it.
  Health checks do not prove conversation persistence works. Resolve and verify
  this Phase 2 runtime wiring and restricted AI database identity in a separate
  approved correction before Phase 3 database-backed endpoints are enabled.
  This plan does not absorb that fix or use the Compose database for destructive
  tests.

The Phase 2 architecture document still describes its routes as future work even
though source now contains them. Future implementation reviews must use source
for implemented behavior and this plan for Phase 3 proposals; update the Phase 2
document status separately rather than silently treating its old status text as
current source evidence.

## Architecture decisions

### Service and authorization boundaries

Keep browser policy routes same-origin under `/ai/v1/`. FastAPI remains the
separate AI service and owns policy workflow orchestration and data access in
`ai`. Express remains the identity and authorization authority. Every
state-changing policy operation performs a fresh call to the existing private
Express session resolver; only Express-returned active identity and current roles
are trusted. Require the current `ADMIN` role for upload, metadata edits,
review-state changes, publish, and withdraw. Do not accept identity, role,
scope, or actor values from the browser. Admin role changes therefore take effect
on the next operation, without a FastAPI role cache.

The current app has no tenant, department, or policy-classification model. The
initial synthetic design uses a server-controlled `ALL_ACTIVE_USERS` audience
for published policy and permits all authenticated app roles to retrieve only
those published versions. An administrator can inspect unpublished versions.
An approver-specific explanation must not trust request fields posted by the
browser: before retrieving with request context, FastAPI calls a new fixed,
service-authenticated Express operation that rechecks the same cookie, Origin,
CSRF, active session, and current request visibility (owner, assigned approver,
or admin) and returns only the minimum request fields needed for policy search.
That internal operation does not exist today and is an explicit Phase 3
implementation requirement. If owner-approved policy documents need narrower
audiences than the current role model supports, production ingestion stays off
until Express can resolve those scopes from authoritative identity attributes.

No policy endpoint is a generic Express proxy. Add only fixed path/client
operations. Use the existing CA/hostname-verified TLS and service credential
rotation. Never forward arbitrary headers or paths; never share the JWT signing
secret with Python. Express remains authoritative for business requests,
approval decisions, user roles, and existing append-only business audit records.

### Component view

```mermaid
flowchart LR
  Browser[Requester / Approver / Admin browser] -->|same-origin /ai/v1| Nginx[Nginx public entry]
  Nginx -->|fixed AI routes| FastAPI[FastAPI policy API]
  FastAPI -->|fresh session and request access checks| Express[Express API / private resolver]
  FastAPI -->|least-privilege ai schema only| DB[(PostgreSQL 17 + pgvector)]
  FastAPI -->|bounded input/output spool; no network| Parser[Restricted parser worker]
  Admin[Admin browser] -->|upload / review / publish| FastAPI
  FastAPI -->|active, authorized chunks only| Retriever[Policy retrieval and citation validator]
  Retriever --> FastAPI
```

The parser worker is the only new isolated execution boundary. It receives a
bounded file in an input-only spool and emits bounded plain-text/section metadata
to an output-only spool. It has no network, database URL, provider credential,
service credential, JWT secret, or mounted application source. The FastAPI
service owns the spool and validates worker output before persisting it. Use a
single worker/concurrency limit initially; do not expose a generic worker HTTP
API or mount the Docker socket into FastAPI.

### Admin document lifecycle

An administrator uploads PDF or UTF-8 plain text through a bounded same-origin
FastAPI route. MIME declarations are advisory: validate extension allowlist,
magic bytes, actual decoder behavior, byte count, page count, decompressed
content, and parser output. Store the original immutable bytes and a SHA-256
digest under `ai`; sanitize the display filename and never use it as a path.
Uploads are quarantined until parsing, deterministic chunking, and an admin
review of the source and extracted sections succeeds.

Proposed `PolicyVersionStatus` lifecycle:

| From                            | Event and guard                                                                      | To                                                  | Rule                                                      |
| ------------------------------- | ------------------------------------------------------------------------------------ | --------------------------------------------------- | --------------------------------------------------------- |
| New                             | Admin upload passes request-size and media checks                                    | `UPLOADED`                                          | Source bytes and digest are immutable                     |
| `UPLOADED`                      | Worker lease is claimed for the exact version/digest                                 | `PROCESSING`                                        | Retry uses the same version and processing-version key    |
| `PROCESSING`                    | Parser/chunker output validates and maps to source pages/sections                    | `REVIEW_REQUIRED`                                   | No retrieval before explicit admin review                 |
| `PROCESSING`                    | Bounded parse/validation fails                                                       | `REJECTED`                                          | Store a safe error code; never publish partial output     |
| `REVIEW_REQUIRED`               | Admin reviews source, extracted text, chunk boundaries, scope and effective interval | `PUBLISHED`                                         | Atomic overlap check and audit event required             |
| `UPLOADED` or `REVIEW_REQUIRED` | Admin rejects/withdraws the candidate                                                | `REJECTED` or `WITHDRAWN`                           | No ordinary-user retrieval                                |
| `PUBLISHED`                     | Admin withdraws, or a replacement version takes effect                               | `WITHDRAWN` or historical `PUBLISHED` interval ends | Preserve cited version; exclude it from current retrieval |

Only listed transitions are valid. Published source bytes, extracted text,
chunk text, and content hashes are never edited in place. A correction is a new
version. The document row is locked while publishing so effective intervals for
one logical document cannot overlap. Simultaneously effective versions of
different policies remain possible; retrieval must cite all material competing
evidence and must not invent a precedence rule. An admin must resolve a
contradiction through policy governance, not an AI answer.

Withdrawal immediately excludes a version from new searches but does not erase
the historical version needed to explain an earlier answer or audit publication.
Exact retention/deletion periods and treatment of legal holds require owner
approval before production documents are accepted.

### Suggested AI-owned data model

All durable policy rows and vector indexes live only in `ai`; do not add policy,
chunk, embedding, or document relations to Prisma's `public` business models.

| Table                        | Purpose and important constraints                                                                                                                                                                                    |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ai.policy_document`         | Stable logical document ID, sanitized title, server-controlled audience, created time, and current publication pointer/metadata.                                                                                     |
| `ai.policy_document_version` | Immutable version number, original bytes, normalized media type, SHA-256, upload actor, lifecycle, parser/chunker versions, effective interval, review/publish/withdraw timestamps. Unique `(document_id, version)`. |
| `ai.policy_processing_run`   | Idempotent stage record keyed by version, source hash, parser version, chunker version, and embedding profile; bounded status, lease/fencing, sanitized failure code and timestamps.                                 |
| `ai.policy_chunk`            | Immutable chunk ID, version ID, ordinal, normalized section path, page start/end, text and text hash. Unique `(version_id, ordinal)` and indexes by version/section.                                                 |
| `ai.embedding_profile`       | Non-secret model/provider label, immutable model version, dimensions and distance metric. No credentials. A profile change creates a new identity.                                                                   |
| `ai.policy_chunk_embedding`  | Chunk ID, profile ID, vector, source chunk hash and created time. Unique `(chunk_id, profile_id, source_hash)`; reject dimension/profile mismatch.                                                                   |
| `ai.policy_answer_evidence`  | Optional bounded operational reference from a run to exact chunk/version IDs and retrieval timestamp; never a duplicate policy body.                                                                                 |
| `ai.policy_admin_event`      | Append-only upload/review/publish/withdraw actor, action, document/version IDs, source hash, scope/effective metadata, timestamp and correlation ID; no full document text.                                          |

Use `vector` with a profile-bound dimension check and exact vector distance
search for the initial bounded corpus. Do not choose a production embedding
dimension, distance metric, or HNSW index until an embedding profile has owner
approval and retrieval benchmarks. Add HNSW only as a separately verified
optimization after volume and recall results justify it; it must use a
model/profile-specific partial index or equivalent so dimensions and metrics
cannot be mixed. Always filter publication state, effective interval, audience,
and policy version in SQL before scoring/returning candidates.

The current Compose database is PostgreSQL 17. Upstream pgvector 1.0.0 supports
PostgreSQL 15 and newer and publishes a PostgreSQL 17 Bookworm image tag. Phase 3
should use the exact `1.0.0-pg17-bookworm` tag with a reviewed full OCI digest in
Compose and CI; do not rely on a floating tag. PostgreSQL major remains 17, but
moving the existing Alpine-based service to the Bookworm image must be exercised
on a disposable copy and with a verified backup/restore before touching the
existing named volume. Never remove or reset that volume.

The upstream `vector.control` does not mark the extension trusted, and
PostgreSQL requires elevated privilege for non-trusted extension creation. Keep
the Alembic identity non-superuser and limited to DDL in `ai`. A platform/DBA
bootstrap step installs the packaged extension once into the already-created
`ai` schema, verifies `extversion` and schema, and records the approved image
digest. Alembic then fails closed if the extension is absent, in the wrong
schema, or at an unapproved version; it must never attempt extension install,
upgrade, or drop. The runtime role receives only the `ai` schema/table/sequence
privileges needed by policy and conversation methods. It receives no
`public` business-table privileges, database create privilege, superuser, or
extension ownership.

Migration ordering is explicit: on a fresh disposable DB, the existing
identity-guarded bootstrap pre-creates `ai` owned by the migration identity and
the existing Alembic environment establishes the current revision; the
privileged bootstrap installs vector; then the next Alembic revision adds
policy tables and vector columns. The migrator has no database-level `CREATE`
grant. Existing-volume upgrade tests
must use a disposable physical/logical copy, not the Compose development DB.
Fresh install, repeated upgrade, prior-revision upgrade, restore, privilege
inventory, extension location/version, and unchanged public-object inventory
are separate release checks.

### Ingestion, chunking and reprocessing

1. Express resolves an active admin cookie session, exact Origin and CSRF. The
   admin route checks fresh `ADMIN`; upload identity and scope are server-owned.
2. FastAPI streams only up to the configured byte ceiling, validates media
   signatures and creates one immutable version with a digest and replay key.
3. FastAPI writes a random-ID task envelope to a bounded private spool. It does
   not pass paths or shell arguments from uploaded content.
4. The no-network worker parses PDF text or strict UTF-8 text only. Disable
   scripts, attachments, remote references, embedded-file execution and OCR.
   Reject encrypted PDFs and unsupported or malformed features. Enforce byte,
   page, decompression, output, CPU, memory, process, and wall-clock limits.
5. FastAPI validates worker output schema, source digest, page map, Unicode and
   size, then stores parse result and deterministic section-aware chunks. A
   stable processing key makes duplicate tasks/restarts reuse one result.
6. A no-network embedding adapter produces vectors. In Phase 3 tests it is a
   deterministic synthetic stub only; it is not a semantic model and cannot
   establish retrieval quality. Do not send real policy content to a provider.
7. An admin reviews original and extracted text, section/page links, chunks,
   audience and dates before publication. Only a successful transaction makes
   the version searchable.

PDF objects and extracted text are untrusted data. Never follow a link or run an
instruction found in them. Treat prompt-injection text as quoted evidence, not
system or tool instructions. Keep model capabilities absent or allowlisted and
enforce this in code and network policy, not prompts.

### Retrieval and explanation contract

For generic policy search, the service resolves the user and computes the
server-authorized audience. For an explanation tied to a business request, it
first calls the future fixed Express request-context resolver; the browser's
request fields are not trusted. It derives a minimal query from allowed request
type/category/reason (and amount only if the approved policy search contract
needs it). It applies audience, `PUBLISHED`, and effective-time predicates in
the database before vector scoring, then applies a configured top-k, per-document
cap, and context-byte ceiling. Never load all policy text and filter it in
application memory.

Return a typed response with a short answer, an explicit `supported`,
`insufficient_evidence`, or `conflicting_sources` state, and a list of claims.
Every nontrivial claim cites at least one exact source: document ID/title,
immutable version number and SHA-256, section path, page range where available,
and chunk/evidence ID. The service validates every citation against the exact
retrieved, authorized version and source text. A quote is copied from the stored
chunk and bounded; it is not synthesized. Do not expose chain-of-thought,
internal prompts, hidden scores, or unrestricted source text.

The stub path can return a deterministic extractive explanation and citations
for synthetic test passages, or `insufficient_evidence`; no live generator is
called. When two applicable passages conflict, return both citations, label the
conflict, and defer interpretation to the human/policy owner. Do not state that
a request complies, deserves approval, or should be rejected. Human approvers
retain final authority.

### API and UI integration

Proposed FastAPI routes, all future Phase 3 work:

| Route                                                                               | Access and behavior                                                                                           |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `POST /ai/v1/admin/policies`                                                        | Fresh Express session, CSRF/Origin, current `ADMIN`; create one upload/version with a client replay ID.       |
| `GET /ai/v1/admin/policies` and `GET /ai/v1/admin/policies/{id}/versions/{version}` | `ADMIN` only; include draft/failed status and safe parser output for review.                                  |
| `POST /ai/v1/admin/policies/{id}/versions/{version}/publish`                        | `ADMIN`; version precondition, effective interval check, transaction and append-only policy admin event.      |
| `POST /ai/v1/admin/policies/{id}/versions/{version}/withdraw`                       | `ADMIN`; conditional transition and audit event.                                                              |
| `GET /ai/v1/policies/search`                                                        | Authenticated role; only currently published versions in that role's approved server-derived audience.        |
| `POST /ai/v1/requests/{requestId}/policy-explanation`                               | Fresh session plus future Express request-context authorization; returns advisory explanation/citations only. |

The API list is not permission to build a generic file, SQL or proxy endpoint.
Use bounded schemas, request IDs for replay, `If-Match`/expected version for
admin lifecycle operations, rate limits, no-store responses, sanitized errors,
and full secret/content redaction. Add an admin policy page under existing
role-protected navigation and a read-only evidence panel on authorized request
detail/approval screens. Keep the manual request form and approval controls
unchanged. The UI must distinguish evidence from explanation and never make an
approval action on the user's behalf.

## Failure behavior and operations

- Resolver timeout, invalid service credential, expired/revoked cookie, wrong
  CSRF/Origin, inactive user or missing role: fail closed before policy data is
  read or changed. Preserve a local draft upload as failed/retryable only if the
  version is still owner-authorized; never grant stale roles.
- Parser timeout/crash/oversized output: mark the processing attempt failed with
  a safe code, retain the immutable source under the approved retention policy,
  and allow an admin-triggered idempotent retry. Do not publish partial chunks.
- Extension/model profile mismatch, hash mismatch, or corrupt vector: reject the
  search/ingestion safely and alert operators without returning internal data.
- Retrieval outage or no adequate evidence: return a clear unavailable or
  insufficient-evidence state and preserve the normal approval/manual process.
- Provider is disabled. No automatic provider switching or remote fallback is
  permitted. A future provider decision requires a separate approval/release
  gate; Phase 3 completion does not grant that approval.

## External compatibility references

- [pgvector upstream README and supported PostgreSQL/Docker tags](https://github.com/pgvector/pgvector)
- [PostgreSQL 17 `CREATE EXTENSION` privilege and schema behavior](https://www.postgresql.org/docs/17/sql-createextension.html)
- [pgvector 1.0.0 extension control file](https://github.com/pgvector/pgvector/blob/v1.0.0/vector.control)
