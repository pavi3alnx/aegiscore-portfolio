# AegisCore AI Phase 3 Architecture: Policy Intelligence and Evidence Retrieval

## Status and scope

Architecture document for Phase 3. The baseline includes merged `main` commit
`afea49e4a87a05255c4724dd82504bde43788e68` (PR #3), followed by the Phase 3
Task 1 governance and Task 2 pgvector-baseline commits on the implementation
branch. Task 3's policy-domain models and Alembic revision are implemented in
commit `0f783f35ce247077a6105692dd205ca8364a0a7e` and verified against
disposable PostgreSQL 17; they are not yet merged or applied to the Compose
database. Task 4's isolated parser worker and spool contracts are committed and
pushed as `853c35a4d44fae2f78a0f539f135ee41704cd2d1`, and were verified with
synthetic documents and an isolated Docker smoke. Task 5's deterministic
chunker, lease-fenced chunk repository, and source-mapping migration are
implemented and verified on the feature branch. Task 6's Admin-only policy
routes, replay-safe lifecycle operations, extracted-unit persistence, and
worker-to-database orchestration are implemented and verified on the feature
branch. Task 7's deterministic synthetic embedding persistence and SQL-scoped
retrieval mechanics are committed and verified on disposable PostgreSQL 17.
Task 8 adds the fixed Express policy-context resolver, provider-free extractive
evidence endpoint, citation persistence, and read-only request-detail panel.
Request-specific explanations remain disabled by default and are restricted to
the fixed synthetic audience until production audience and evidence-retention
approvals are complete.

Phase 3 adds a governed policy-document catalogue, safe text extraction,
versioned section chunks, an embedding interface, pgvector retrieval, and concise
evidence-grounded explanations for human requesters and approvers. The first
implementation and CI corpus is synthetic. Production policy uploads and external
provider calls remain disabled until the required owner approvals are recorded.

Phase 3 does not add a Risk Agent, Audit Agent, automatic approval or rejection,
live LLM/embedding calls, OCR, arbitrary URL fetching, a second vector database,
or an additional general-purpose microservice.

The project-owner-approved product baseline is recorded in
[`AI-POLICY-GOVERNANCE.md`](AI-POLICY-GOVERNANCE.md). Legal/privacy and
deployment approvals remain distinct gates.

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
- PostgreSQL is `postgres:17-alpine` in Compose, with the persistent named
  `aegiscore-postgres` volume. CI has separate PostgreSQL 17 services for
  `aegiscore_test` and `aegiscore_ai_test`. AI integration fixtures run the
  exact first-operation `SELECT current_database()` guard before creating test
  roles, the schema, or fixture objects.
- Phase 2 database wiring is merged. Compose gives FastAPI
  `AI_DATABASE_URL_FILE` and gives the one-shot `ai-migrate` service
  `AI_MIGRATION_DATABASE_URL_FILE`; they refer to different mounted secret
  files and different PostgreSQL roles. The migrator has `CONNECT` plus
  `USAGE, CREATE` in `ai`, owns that pre-provisioned schema, and has no
  database-wide `CREATE`. Alembic checks the configured expected database
  before any schema query, then refuses to run unless `ai` already exists; it
  never creates the schema. AI integration migration tests use only
  `aegiscore_ai_test` and verify no migration changes to `public`.
- The Compose wiring does not provision roles, schema ownership, or secret
  files. The two documented ignored local DSN files were absent when this plan
  was reviewed. An administrator must provision those additively before a
  local AI runtime smoke test. Do not substitute the Prisma/API DSN or alter
  the existing volume to work around the missing local setup.
- The Task 3 migration defines policy tables and pgvector objects in `ai`, and
  migration tests exercise them only on disposable databases. The existing
  Compose database, named volume, and local data have not been changed. Prisma
  continues to own business models in `public`.
- The running AI runtime exposes the Phase 2 conversation API and, on the
  Phase 3 implementation branch, the Task 6 Admin-only policy lifecycle API.
  The policy-admin feature flag defaults off. Task 7 adds provider-free
  synthetic embedding persistence and a scoped retrieval repository. No
  requester/approver search route, persisted answer citations, or policy
  explanation endpoint is implemented yet; the deterministic synthetic
  provider remains the only embedding provider.
- Express has `REQUESTER`, `APPROVER`, and `ADMIN` roles and an append-only
  `AdminAuditEvent` for user-role replacement. That table requires a target user
  and its current action enum is role-specific, so it is not a suitable policy
  publication log without changing core Prisma business schema.
  Some Phase 0/2 architecture documents retain historical "future work" wording.
  For implementation facts, use the merged source and tests described above; this
  document describes only Phase 3 proposals.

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

The current app has no tenant, department, or policy-classification model. An
administrator assigns each policy version to one or more exact existing
free-text request categories and explicitly marks authoritative sources. AI
cannot select authority or invent/normalize a category. The initial synthetic
fixture may use a global audience only as a test fixture; it is not an approved
production audience. Generic policy search remains disabled until the runtime
audience is approved. An administrator can inspect unpublished versions.

The existing private Express operation
`POST /internal/v1/session/resolve` authenticates a browser session but does not
authorize access to a particular request. Task 8 implements a second fixed
operation:

`POST /internal/v1/requests/policy-context` on the existing private TLS
resolver listener. Its body is exactly `{ "requestId": "<UUID>" }`. FastAPI
forwards only the original `__Host-aegiscore` cookie, exact `Origin`,
`X-CSRF-Token`, correlation ID, and the existing service ID/key-ID/credential
headers over CA- and hostname-verified TLS. It forwards no browser identity,
role, request fields, arbitrary headers, or caller-controlled path. Express
authenticates the active cookie session, validates Origin and CSRF, resolves
current roles, and applies exactly the existing `requestHistory` visibility
predicate in Express before returning this allowlisted response shape:

```json
{
  "requestId": "<UUID>",
  "version": 1,
  "status": "PENDING",
  "submittedAt": "<UTC timestamp>",
  "type": "EXPENSE",
  "category": "<string>",
  "reason": "<string>",
  "caller": {
    "requester": false,
    "administrator": false,
    "currentAssignedApprover": false,
    "historicalAssignment": false
  },
  "validUntil": "<UTC timestamp no more than 30 seconds away>"
}
```

The actual allow rule is: requester, current `ADMIN`, or current `APPROVER`
whose ID appears in that request's assignments, matching `requestHistory`.
Express labels a pending active-stage assignment without a decision as
`CURRENT_ASSIGNED_APPROVER`; any other existing assignment is
`HISTORICAL_ASSIGNED_APPROVER`. Historical assignment and closed-request access
remain allowed exactly where the existing history route allows them. This
preserves current behavior and adds no visibility. Amount is omitted until its
need for retrieval is approved. Express returns `Cache-Control: no-store`;
FastAPI holds this context only in memory for one operation and rejects it after
`validUntil`. FastAPI first resolves the same cookie through the existing
session operation to obtain the opaque actor ID for operational metadata, then
calls the request-context operation with that original cookie. The second call
repeats Express authentication and request authorization. The request context
contains no caller ID and is held only in memory until its short expiry.
Express `Request.submittedAt` is the product-approved effective policy `as_of`
timestamp.

If policy documents need narrower audiences than the current role model
supports, generic search and production ingestion stay off until Express can
resolve those scopes from authoritative identity attributes. The Phase 3
synthetic corpus may test category filtering without claiming production
audience isolation.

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
to an output-only spool. The Task 4 worker accepts PDF, DOCX, and strict UTF-8
TXT. PDF parsing uses `pypdf==7.4.2` (BSD-3-Clause); DOCX uses Python's standard
library `zipfile` and `xml.etree.ElementTree` after archive and XML safety
checks. It has no network, database URL, provider credential, service
credential, JWT secret, or mounted application source. The FastAPI service
owns the spool and validates worker output before persisting it. Compose starts
one worker with a single-job spool; it has no health dependency or HTTP API.
Do not mount the Docker socket into FastAPI. Task 6 connects the bounded upload
route to fenced DB orchestration and the existing worker spool.

### Admin document lifecycle

An administrator uploads PDF, DOCX, or UTF-8 plain text through a bounded
same-origin FastAPI route. MIME declarations are advisory: validate extension
allowlist, file signature/container structure, actual decoder behavior, byte
count, page count, decompressed content, and parser output. DOCX is a ZIP
container and must be checked for archive expansion and unsupported embedded
content. Store the original immutable bytes and a SHA-256 digest under `ai`;
sanitize the display filename and never use it as a path.
Uploads are quarantined until parsing, deterministic chunking, and an admin
review of the source and extracted sections succeeds.

Proposed `PolicyVersionStatus` lifecycle. Parsing and chunking must finish
before an administrator can review a version; publication is never possible
before source-linked chunks are available. Embedding is a separate post-
publication processing stage. A published version is searchable only after its
matching embedding run succeeds.

| From              | Event and guard                                                                                   | To                  | Rule                                                               |
| ----------------- | ------------------------------------------------------------------------------------------------- | ------------------- | ------------------------------------------------------------------ |
| New               | Admin upload passes request-size and media checks                                                 | `UPLOADED`          | Source bytes and digest are immutable                              |
| `UPLOADED`        | The first stage is claimed with a fenced lease                                                    | `PROCESSING`        | Stage records bind exact source and tool/profile versions          |
| `PROCESSING`      | Parse and chunk runs succeed and source maps validate                                             | `REVIEW_REQUIRED`   | Embedding is not required for human review                         |
| `PROCESSING`      | A stage fails permanently or exhausts bounded retries                                             | `PROCESSING_FAILED` | Safe failure code only; this version cannot be published           |
| `REVIEW_REQUIRED` | Admin approves exact source, extracted text, chunks, category assignments, authority and interval | `PUBLISHED`         | Atomic interval check and append-only policy event required        |
| `UPLOADED`        | Admin rejects before processing                                                                   | `REJECTED`          | Terminal; no retrieval                                             |
| `REVIEW_REQUIRED` | Admin rejects after review                                                                        | `REJECTED`          | Terminal; no retrieval                                             |
| `PUBLISHED`       | Admin withdraws                                                                                   | `WITHDRAWN`         | Excluded from new retrieval; historical evidence remains traceable |
| `PUBLISHED`       | A replacement version takes effect                                                                | `PUBLISHED`         | Close the prior interval atomically; never rewrite its content     |

The Task 3 database trigger enforces the `PROCESSING` to `REVIEW_REQUIRED`
gate: at least one chunk must exist, and successful `PARSE` and `CHUNK` runs
must match the immutable version's source digest and declared parser/chunker
versions. Each inserted chunk records its `CHUNK` run, source digest and
fencing token; insertion is rejected unless that run is currently `RUNNING`,
its lease has not expired, its tool version matches both the chunk and the
immutable version's declared chunker version, and its fence and digest match
the version. Reviewability is tied to a chunk produced by that exact
successful `CHUNK` run. An expired worker cannot complete the run until it
reclaims a new fence. This prevents stale workers, mismatched tool versions,
or partial runs from making a version reviewable.

Task 5 adds Alembic revision `20261229_0004` for exact parser-unit mappings on
`ai.policy_chunk`: `source_unit_kind`, `source_unit_start`, and
`source_unit_end`, with checks that page mappings and TXT character offsets
match their source kind. It refuses to upgrade if chunk rows already exist,
because those rows cannot be assigned trustworthy source-unit ranges by guess;
an owner-reviewed backfill is required before upgrading any populated database.
Its downgrade also refuses while chunks exist. This revision remains inside
the pre-provisioned `ai` schema and does not alter Prisma or `public` objects.

Archiving is a separate logical-document operation recorded with an
administrator event. It excludes all its versions from new requests without
changing immutable version bytes or historical evidence. Controlled deletion
is a separate audited operation and is forbidden while a legal hold exists.

Only listed transitions are valid. `PROCESSING_FAILED`, `REJECTED`, and
`WITHDRAWN` are terminal for that version. A retryable stage failure leaves the
version in `PROCESSING`; retry exhaustion or a permanent failure moves it to
`PROCESSING_FAILED`. A correction or reprocessing with changed parser,
normalizer, or chunker output creates a new immutable version. Published source
bytes, extracted text, chunk text, and hashes are never edited in place. The
document row is locked while publishing so effective intervals for one logical
document cannot overlap. Simultaneously effective authoritative versions
assigned to the same category can conflict; retrieval for that category is
blocked until an administrator records a resolution. AI never chooses
precedence.

An unresolved conflict record is an explicit Admin-owned fact, scoped to an
exact category, authoritative versions/evidence and effective interval. The
request-specific query checks for such a record before ranking and returns
`conflicting_sources` without proceeding while one is active. If conflicting
authoritative passages are first observed in the bounded candidate set, return
both citations and stop; top-k cannot prove that no other conflict exists.
Only an Admin may record a resolution, with rationale and evidence references
in the append-only policy event. A new version or effective interval may require
a new conflict record.

Each `policy_processing_run` represents one stage (`PARSE`, `CHUNK`, or
`EMBED`) and is unique for version/source digest/tool versions/profile. Its
states are `QUEUED`, `RUNNING`, `RETRYABLE_FAILED`, `SUCCEEDED`, `FAILED`, and
`CANCELLED`. A compare-and-set claim records a lease and increments a fencing
token. A retry reuses the same run key and source, increments the attempt, and
obtains a new fence. An expired lease may be reclaimed; output from an older
fence is rejected. Transient failures receive bounded retry with jitter;
permanent failures and exhausted retries are terminal. Rejecting an unpublished
version cancels queued/retryable work; a running worker's result is ignored
unless its version, source digest, stage, and fence still match. A succeeded
stage is immutable. Post-publication reprocessing requires a new policy version.

Withdrawal immediately excludes a version from new searches but does not erase
the historical version needed to explain an earlier answer or audit publication.
Exact retention/deletion periods and treatment of legal holds require owner
approval before production documents are accepted.

### Suggested AI-owned data model

All durable policy rows and vector indexes live only in `ai`; do not add policy,
chunk, embedding, or document relations to Prisma's `public` business models.

| Table                           | Purpose and important constraints                                                                                                                                                                                                                                                        |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ai.policy_document`            | Stable logical policy ID and creation metadata. No mutable current-version pointer; current applicability is derived from version status/intervals.                                                                                                                                      |
| `ai.policy_document_version`    | Immutable version number, original bytes, normalized media type, SHA-256, upload actor, server-controlled audience, lifecycle, parser/chunker versions, effective interval, review/publish/withdraw timestamps. Unique `(document_id, version)`.                                         |
| `ai.policy_category_assignment` | Administrator-assigned exact category strings and an explicit authoritative marker bound to a policy version; uniqueness and publication constraints prevent ambiguous assignments.                                                                                                      |
| `ai.policy_category_conflict`   | Admin-recorded unresolved/resolved conflict scoped to category, authoritative version/evidence references and effective interval; an unresolved active row blocks request analysis.                                                                                                      |
| `ai.policy_processing_run`      | Idempotent `PARSE`, `CHUNK`, or `EMBED` stage record keyed by version, source hash, tool versions, and profile; bounded status, attempt, lease/fencing, sanitized failure code, and timestamps.                                                                                          |
| `ai.policy_chunk`               | Immutable chunk ID, version ID, source digest, and exact `CHUNK` run/fencing token, plus ordinal, normalized section path, page range, parser-unit kind/range, TXT character offsets when applicable, text and text hash. Unique `(version_id, ordinal)` and indexes by version/section. |
| `ai.embedding_profile`          | Non-secret model/provider label, immutable model version, dimensions and distance metric. No credentials. A profile change creates a new identity.                                                                                                                                       |
| `ai.policy_chunk_embedding`     | Version/chunk/profile IDs, `vector(8)` synthetic vector, source and chunk hashes, and the exact embedding-run ID/fencing token. Unique `(chunk_id, profile_id, chunk_sha256)`.                                                                                                           |
| `ai.policy_explanation_run`     | Append-only request-explanation actor, outcome and creation time. It contains no request ID, request facts, prompt, query or output text.                                                                                                                                                |
| `ai.policy_answer_evidence`     | Persisted bounded reference to either a conversational AI run or an explanation run, plus exact chunk/version IDs, content hash, and UTC retrieval timestamp; never a duplicate policy body.                                                                                             |
| `ai.policy_admin_event`         | Append-only upload/review/category/authority/publish/withdraw/archive/deletion/conflict-resolution actor, action, document/version IDs, hashes and metadata; no full document text.                                                                                                      |

Phase 3 uses exactly one immutable, non-semantic `synthetic-v1` profile with
dimension 8 and cosine distance. The SQL column is `vector(8)` and the profile row
is constrained to that profile and dimension; this does not rely on a CHECK
constraint reading another table. No runtime profile switching is allowed.
Production model, dimension, metric, provider and region remain unapproved and
out of scope. Use exact distance scans for the bounded synthetic corpus. Add
HNSW only as a separately verified optimization after measured volume and recall
justify it; use a profile-specific index and repeat all authorization-filter
and recall tests. Always filter publication state, effective interval, audience,
and profile/version in SQL before returning candidates.

`policy_answer_evidence` references exactly one of a conversational `run_id` or
`explanation_run_id`; citations are unique per owning run and chunk. Each row
stores the immutable version ID, chunk ID/hash and UTC `retrieved_at`, not chunk
text, full query, prompt, score or vector. `policy_explanation_run` stores only
an actor ID, outcome and creation time; it deliberately has no request ID or
request facts. No browser endpoint reads persisted evidence. The current
response carries the validated exact snippets from the live authorized retrieval.
Runtime access is limited to the AI service. Retention/deletion duration and
legal-hold behavior require policy-owner approval. Production explanations stay
disabled until that decision is approved. These records are AI operational
evidence, not Express business audit events and not tamper-resistant against a
database superuser.

The current Compose database is PostgreSQL 17 Alpine with the existing
persistent volume. The verified Linux AMD64 manifest for
`pgvector/pgvector:1.0.0-pg17-bookworm` is pinned in CI and disposable test
environments as `sha256:35519c3e550002c96a1365dbca74da31f128f3fa26000fd69ed86f53c414b389`.
The current Compose `db` image is not changed: an existing-volume backup/restore
and disposable collation/index compatibility rehearsal has not been completed.
Use no tag-only image reference for the CI/disposable baseline. Record and
assert the target platform, PostgreSQL server minor, extension files and
`extversion`.

The PostgreSQL 17 extension files are installed in the image, but a DBA—not
Alembic or FastAPI—installs the extension into the administrator-provisioned
`ai` schema. The Phase 3 synthetic profile is `synthetic-v1`; it does not call
an external provider. Keep the migration login non-superuser, owner of the
pre-created `ai` schema, and limited to `CONNECT` plus schema-local
`USAGE, CREATE`. It has no database-wide `CREATE`, `public` privileges, role
administration, or Prisma role membership. The existing Phase 2 baseline
migration requires only the pre-provisioned `ai` schema; it does not check for
pgvector. Only the Phase 3 migration that introduces vector-dependent objects
checks that `vector` is installed in `ai` at exactly the approved version.
Alembic never installs, upgrades, or drops the extension.

Runtime access is additive to the existing Phase 2 grants and remains limited
to `ai`. Use UUID primary keys for Phase 3 tables, so this design requires no
new sequences. Grant `CONNECT` and `USAGE ON SCHEMA ai`; grant `SELECT, INSERT`
on `policy_document`, `policy_document_version`, `policy_category_assignment`,
`policy_category_conflict`, `policy_processing_run`, `policy_chunk`,
`policy_chunk_embedding`, `policy_answer_evidence`, and `policy_admin_event`;
grant no runtime writes on `embedding_profile`. Grant
column-level `UPDATE` only on `policy_document_version.status`,
`effective_from`, `effective_until`, `reviewed_by`, `reviewed_at`, `published_at`, and
`withdrawn_at`, and on `policy_processing_run.status`, `attempt`,
`fencing_token`, `lease_expires_at`, `started_at`, `completed_at`,
`safe_failure_code`, and `updated_at`. Database transition/immutability guards
must reject updates outside legal transitions. `policy_admin_event` is
append-only: the runtime role has no `UPDATE`, `DELETE`, or `TRUNCATE` grant,
and a trigger rejects mutation. Runtime cannot read or modify
`ai.alembic_version`, create schema objects, or access Prisma business tables.
The migration reads `AI_RUNTIME_DATABASE_ROLE` (default
`aegiscore_ai_runtime`), validates it as a PostgreSQL identifier, and grants
only the listed object/column privileges to that pre-provisioned role. It does
not create roles or provision credentials. The CI integration fixture supplies
its isolated runtime-role name and verifies the resulting allow/deny matrix.
The planned exact-scan query uses pgvector's `<=>` operator, implemented by
`ai.cosine_distance(ai.vector, ai.vector)`. During DBA bootstrap, revoke the
extension functions' default `PUBLIC` execution in `ai`, then grant the runtime
role `EXECUTE` only on the exact cosine function and the exact
`ai.vector(ai.vector, integer, boolean)` constructor required to insert a
validated vector literal. Test runtime distance scoring and vector insertion,
and verify unrelated vector functions remain unavailable. Do not grant
`EXECUTE` on all functions in the schema. Configure
`ALTER DEFAULT PRIVILEGES FOR ROLE aegiscore_ai_migrator REVOKE EXECUTE ON
FUNCTIONS FROM PUBLIC` so later migration-created functions do not become
publicly executable by default. Each callable function or sequence requires an
exact grant and positive/negative tests in the same change. The migration role
owns DDL objects; runtime does not own policy, embedding, or audit tables.

#### Bootstrap and migration order

1. **Preflight:** use only a disposable database for rehearsal. Take a verified
   backup of the existing volume, restore it into an isolated disposable copy,
   record the named volume identity, PostgreSQL minor, image digest/platform,
   extension inventory, and database/collation versions. Do not reset, replace,
   or delete the existing volume during planning or tests.
2. **Install image, not extension:** pin and deploy the PG17 pgvector image only
   after image and platform review. For local Compose, start only `db` first
   (`docker compose up -d db`) while the separate local-volume and restore gate
   remains outstanding. The default `ai-migrate` service is limited to the
   pgvector-free Phase 2 baseline; vector-dependent migration is a separate
   opt-in Compose profile.
3. **Provision and run the Phase 2 baseline:** add the runtime/migration roles
   and DSN files using the approved secret process; ensure `ai` exists and is
   owned by the migration role. Run the default baseline service with
   `docker compose run --rm ai-migrate`. It applies only
   `alembic upgrade 20261227_0002`; this baseline needs the pre-provisioned
   schema but does not require pgvector. Starting the ordinary Compose stack
   can repeat this baseline safely and cannot invoke the vector revision.
4. **DBA extension bootstrap:** a DBA verifies the database identity and
   installs `vector` into `ai` at the approved version. Verify
   `pg_extension.extversion` and `pg_namespace.nspname` rather than trusting
   `CREATE EXTENSION IF NOT EXISTS`. Revoke default `PUBLIC` execution from
   pgvector functions in `ai`, then grant runtime `EXECUTE` only on
   `ai.vector(ai.vector, integer, boolean)` for validated vector insertion and
   `ai.cosine_distance(ai.vector, ai.vector)` for the planned exact scan. Verify
   both ACLs, a runtime vector insert, and a distance query. Do not give the
   extension bootstrap credential to either application role.
5. **Run Phase 3 migration:** the Phase 3 vector-dependent revision checks the
   installed extension's schema and exact version before creating any
   vector-dependent objects. It fails closed if the DBA bootstrap is missing
   or incorrect; it does not install, upgrade, or remove the extension. Run
   `docker compose --profile policy-migrations run --rm ai-policy-migrate` to
   upgrade to head. The `ai-policy-migrate` service is not in the default
   service set and is not an `ai-service` dependency. Policy routes remain
   disabled until the administrator has completed and verified this step.
   Keep FastAPI's Phase 2 baseline dependency and recover forward on failure.
6. **CI baseline/bootstrap/head:** use a disposable PostgreSQL 17 service and
   exact `aegiscore_ai_test`. The first SQL on every test, migrator, and DBA
   test connection is `SELECT current_database()` and it must equal
   `aegiscore_ai_test`. The guarded fixture creates non-superuser roles and
   pre-creates `ai` owned by the migrator. The sequence is: Phase 2 baseline
   `alembic upgrade 20261227_0002`; guarded DBA/bootstrap installs and verifies
   pgvector in `ai` and applies the function ACL; Phase 3 `alembic upgrade head`;
   repeat `upgrade head` and verify schema, extension, migration, and runtime
   privileges. The Phase 2 baseline must not check pgvector. CI runs Compose
   configuration/topology checks and builds the application images without
   starting the Compose services. Keep the API job's existing `aegiscore_test`
   service and guard separate and unchanged.

Before any Alpine-to-Bookworm volume rollout, compare recorded database and
collation versions on the disposable restored copy, inspect dependent indexes,
and rebuild affected indexes before refreshing collation metadata if required.
The PostgreSQL documentation warns that changed collation definitions can
invalidate indexes and that `REFRESH VERSION` alone does not rebuild them.
Require a successful backup/restore and business regression rehearsal before
any operator considers the existing volume. Rollback is non-destructive: stop
AI routes, retain the volume and extension/data, restore the tested prior image
only if compatible, or recover forward using the pinned pgvector image and a
verified backup. Never drop the extension or downgrade/drop policy tables as a
routine rollback.

### Ingestion, chunking and reprocessing

1. Express resolves an active admin cookie session, exact Origin and CSRF. The
   admin route checks fresh `ADMIN`; upload identity and scope are server-owned.
2. FastAPI streams only up to the configured byte ceiling, validates media
   signatures and creates one immutable version with a digest and replay key.
3. FastAPI atomically claims the `PARSE` run in `ai` with a lease/fence and
   writes one random-ID task envelope to a bounded private spool. It does not
   pass paths or shell arguments from uploaded content.
4. The Task 4 no-network worker parses PDF, DOCX, or strict UTF-8 TXT. PDF uses
   pinned `pypdf==7.4.2`; DOCX parsing uses bounded ZIP inspection and standard
   library XML parsing with DTD/entity declarations rejected. No archive
   member is extracted to disk. Links and embedded content remain inert; OCR,
   scripts, remote references, embedded-file execution and arbitrary converters
   are absent. Enforce byte, page, archive, decompression, text/output, CPU,
   memory, process and wall-clock limits.
5. The implemented Task 4 FastAPI-side contract validates a strict result
   envelope, run/version IDs, source digest, tool version, fencing token,
   output digest, units and size. Task 5 now provides deterministic chunking
   (`policy-chunker-v1`, `nfc-lf-v1`) and a transactionally lease-fenced
   repository. It validates the active `CHUNK` run, source/version/tool identity
   and fence, writes the complete ordered chunk set atomically, then marks the
   run successful. An identical completed replay returns the stored chunks;
   stale fences and conflicting replays write no partial rows. Default bounds
   are 1,800 characters per chunk, 200 characters of overlap, 10,000 chunks,
   and 5 MiB of normalized text; deployments may lower but not raise compiled
   safety ceilings. PDF/DOCX text is NFC/LF normalized and mapped to exact
   parser units; TXT keeps exact source character coordinates. Task 6 persists the
   PARSE result in append-only `ai.policy_extracted_unit` rows, validates the live
   PARSE lease and source fence, and advances through CHUNK before review.
   Duplicate delivery cannot create a second result for the same processing key.
6. An administrator reviews the original and extracted text, completed chunks,
   audience and dates before publication. Only a successful transaction makes
   the exact reviewed version an authorized policy. It is not yet searchable.
7. After publication, a no-network embedding adapter produces the fixed
   `synthetic-v1` vectors. They are test mechanics, not semantic embeddings and
   cannot establish retrieval quality. Search requires a matching successful
   embedding run. Do not send policy content to an external provider.

#### Parser spool protocol

The database `policy_processing_run` lease is authoritative; filesystem
presence does not claim work. FastAPI runs one parser job at a time and creates
an opaque UUID run directory plus a fixed-name manifest. The manifest contains
only run ID, policy-version ID, source digest, stage, tool version and fencing
token and allowlisted media type. It never contains credentials or a
user-selected path. The source is read back from the immutable `ai` version,
then written as the fixed `source.bin` name.

Use separate named input and output spool volumes. FastAPI owns and writes the
input; the worker mounts it read-only. The worker writes only to the output
volume; FastAPI reads it read-only from the worker's mount. The worker runs as a
different non-root UID in a shared spool group. Only one job may exist in the
worker-accessible spool at a time: queued jobs remain in the database, not in
the filesystem; remove a terminal job's input and output before staging the
next job. If a worker crashes, keep only that unresolved run's files and block
other work until recovery or terminal cleanup. Parent directories grant the
worker traversal without directory listing, and files use modes that allow
FastAPI to read results. Opaque run IDs correlate files but are not the sole
cross-job isolation control. Do not mount the host filesystem, application
source, Docker socket, database, or credentials.

Both sides accept only fixed basenames and strict UUID run IDs. Resolve paths
under the pre-created spool root, reject symlinks/non-regular files, open with
no-follow and exclusive-create flags where applicable, and verify the final
resolved parent before use. Output is a bounded strict JSON envelope with the
same run ID, policy-version ID, source digest, parser version, and fence; FastAPI
validates all fields and rechecks the live DB lease before accepting it. Task 6
persists parser output only after this check. The acknowledgement handshake
writes an exact task/fence acknowledgement only after
the caller's durable decision; the worker removes its output, then FastAPI may
remove its input and active lock after verified terminal cleanup. A stale fence
or mismatched digest is rejected. Task 5 verifies the live database lease when
persisting chunks; Task 6 connects parse acceptance, recovery, and chunking to
that fenced workflow. Recovery checks DB state before stale cleanup, never
delete the immutable source version, and replay the same stage key with a new
fence after expiry. Duplicate delivery reuses the existing task/result; only
one worker-visible job is permitted.

PDF objects and extracted text are untrusted data. Never follow a link or run an
instruction found in them. Treat prompt-injection text as quoted evidence, not
system or tool instructions. Keep model capabilities absent or allowlisted and
enforce this in code and network policy, not prompts.

### Retrieval and explanation contract

For generic policy search, the service resolves the user and computes the
server-authorized audience. Its `as_of` is the server's current UTC timestamp.
For an explanation tied to a business request, FastAPI must use only the fixed
Express request-context response above; the browser's request fields are not
trusted. The effective-policy `as_of` is Express's existing `Request.submittedAt`,
returned as UTC `submittedAt`, per the approved product baseline. Amount is not
sent to search unless its need is separately approved. Generic search stays
disabled until a production audience is approved. SQL applies audience,
category, `PUBLISHED`, and `effective_from <= as_of < effective_until` (with a null
`effective_until` treated as unbounded) before exact vector scoring. It then
applies configured top-k, per-document, and context-byte caps. Never load all
policy text and filter it in application memory.

Return a typed response with an explicit `supported`,
`insufficient_evidence`, or `conflicting_sources` state and a bounded list of
exact retrieved evidence snippets. Phase 3 does not generate paraphrased claims
or an approval recommendation. Each snippet cites its exact source: document ID/title,
immutable version number and SHA-256, section path, page range where available,
and chunk/evidence ID. The service validates every citation against the exact
retrieved, authorized version and source text. A quote is copied from the stored
chunk and bounded; it is not synthesized. Do not expose chain-of-thought,
internal prompts, hidden scores, or unrestricted source text.

The Phase 3 implementation returns deterministic extracted evidence snippets
and citations for the fixed synthetic audience, or `insufficient_evidence`;
no live generator is called. A `conflicting_sources` result means a conflict is known among the
authorized candidates actually retrieved and both are cited. Top-k retrieval
cannot prove that no other conflicting policy exists. Never report “no
conflict” or “all applicable policies agree” from a bounded result set. The
synthetic fixture may label an explicit competing pair; this tests mechanics,
not general contradiction detection. Any future completeness claim requires a
separately approved and evaluated conflict-check strategy. Do not state that a
request complies, deserves approval, or should be rejected. Human approvers
retain final authority.

### API and UI integration

Task 6 implements these fixed Admin routes. Every operation resolves a fresh
Express session, requires the current `ADMIN` role, and returns `no-store`
responses. State-changing operations use `X-Client-Request-ID`; version changes
also require a quoted `If-Match` plus matching expected version in the body.

| Route                                                                                              | Access and behavior                                                                                                                          |
| -------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /ai/v1/admin/policies`                                                                       | Bounded raw upload with supported media type and `X-Policy-Filename`; optional `documentId` plus `If-Match` creates a new immutable version. |
| `GET /ai/v1/admin/policies` and `GET /ai/v1/admin/policies/{document_id}`                          | List documents or inspect document/version metadata and append-only policy-admin events.                                                     |
| `GET /ai/v1/admin/policy-versions/{version_id}/processing`, `/extracted`, and `/chunks`            | Inspect processing state, extracted units, chunks, source mappings, digest, and review token.                                                |
| `POST /ai/v1/admin/policy-versions/{version_id}/process`                                           | Start or replay fenced parser and chunk processing for an uploaded version.                                                                  |
| `POST /ai/v1/admin/policy-versions/{version_id}/categories`                                        | Assign exact request categories and authoritative-source status.                                                                             |
| `POST /ai/v1/admin/policy-versions/{version_id}/review`                                            | Explicitly approve or reject the exact version, digest, and review token.                                                                    |
| `POST /ai/v1/admin/policy-versions/{version_id}/publish` and `/withdraw`                           | Conditionally publish or withdraw with audit event and effective interval validation.                                                        |
| `POST /ai/v1/admin/policies/{document_id}/archive` and `/deletion-requests`                        | Archive or initiate a deletion request. Deletion is not physical deletion.                                                                   |
| `GET /ai/v1/admin/policy-conflicts` and `POST /ai/v1/admin/policy-conflicts/{conflict_id}/resolve` | Inspect and resolve explicit conflicts with rationale and exact evidence references.                                                         |
| `GET /ai/v1/policies/search`                                                                       | Disabled until a production audience is approved; only authorized published versions may be returned later.                                  |
| `POST /ai/v1/requests/{requestId}/policy-explanation`                                              | Implemented, disabled by default; uses private Express context and returns advisory synthetic evidence only.                                 |

The API list is not permission to build a generic file, SQL or proxy endpoint.
Use bounded schemas, request IDs for replay, `If-Match`/expected version for
admin lifecycle operations, upload/rate limits, no-store responses, sanitized
errors, and full secret/content redaction. The Admin UI remains a frontend
integration prerequisite. The read-only evidence panel is present on authorized
request detail/approval screens; manual request creation and approval controls
remain unchanged. The UI distinguishes cited evidence from decisions and never
makes an approval action on the user's behalf.

## Failure behavior and operations

- Resolver timeout, invalid service credential, expired/revoked cookie, wrong
  CSRF/Origin, inactive user or missing role: fail closed before policy data is
  read or changed. Never grant stale roles. A request-context result is
  operation-scoped and expires at `validUntil`.
- Parser timeout/crash/oversized output: mark the stage `RETRYABLE_FAILED` with
  a safe code and retry the same stage key with bounded jitter and a new fence.
  If it is permanent or retries are exhausted, mark the run `FAILED` and the
  version `PROCESSING_FAILED`; retain the immutable source under the approved
  retention policy. No partial chunks are publishable. Corrected content or
  changed processing versions require a new immutable version.
- Extension/model profile mismatch, hash mismatch, or corrupt vector: reject the
  search/ingestion safely and alert operators without returning internal data.
- Retrieval outage or no adequate evidence: return a clear unavailable or
  insufficient-evidence state and preserve the normal approval/manual process.
- Provider is disabled. No automatic provider switching or remote fallback is
  permitted. A future provider decision requires a separate approval/release
  gate; Phase 3 completion does not grant that approval.

## Owner approvals and implementation gates

| Decision required                                                                                                   | Responsible owner                                                             | Implementation gate                                          | Consequence if unresolved                                                                                                   |
| ------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| Name the policy owner/reviewer and identify authoritative sources and conflict evidence                             | Project owner names the policy owner; policy owner supplies source governance | Before accepting any non-synthetic upload                    | Synthetic implementation may proceed; real policy upload/publication stays disabled.                                        |
| Define production audience beyond the exact request-history authorization contract; decide whether amount is needed | Project/security owner and policy owner                                       | Before generic search or adding amount to context            | Generic search stays disabled and amount remains omitted.                                                                   |
| Approve classification, privacy basis, storage encryption, evidence/source retention, deletion and legal hold       | Project owner; privacy/legal input as applicable                              | Before storing production policy data or answer evidence     | Production data/evidence storage stays disabled.                                                                            |
| Approve parser libraries/licenses and operational file/resource limits                                              | Project/engineering owner and security reviewer                               | Before accepting real uploads                                | Synthetic parser tests may proceed; real upload remains disabled.                                                           |
| Approve PG17 image digest/platform, DBA bootstrap, backup/restore, collation/index checks and rollback              | Project/database/platform owner and DBA                                       | Before pgvector CI/Compose rollout or existing-volume change | Isolated tests may proceed; rollout and volume change remain blocked.                                                       |
| Production provider/model, dimension, metric, region, data terms, fallback and enforceable budget                   | Project owner with platform/security input                                    | Before any live call or real policy processing               | Provider-free synthetic implementation only. The synthetic 8D cosine profile is already the approved Phase 3 test mechanic. |
| Assign evaluation dataset/label ownership, locked split, and numeric release thresholds                             | Project/evaluation owner; policy owner labels policy outcomes                 | Before production retrieval or quality claims                | Mechanical synthetic results only; production quality release remains blocked.                                              |

## External compatibility references

- [pgvector upstream README and supported PostgreSQL/Docker tags](https://github.com/pgvector/pgvector)
- [PostgreSQL 17 `CREATE EXTENSION` privilege and schema behavior](https://www.postgresql.org/docs/17/sql-createextension.html)
- [pgvector 1.0.0 extension control file](https://github.com/pgvector/pgvector/blob/v1.0.0/vector.control)
