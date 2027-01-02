# AegisCore AI Phase 3 Implementation Plan

## Scope and prerequisites

Implement the Phase 3 architecture in
[`AI-PHASE-3-ARCHITECTURE.md`](AI-PHASE-3-ARCHITECTURE.md). Keep the deterministic
stub and synthetic-only corpus throughout this phase. No live LLM or embedding
provider, production policy source, OCR, Risk Agent, Audit Agent, automatic
approval/rejection, or public-schema business-table change is included.
Project-owner-approved policy decisions are recorded in
[`AI-POLICY-GOVERNANCE.md`](AI-POLICY-GOVERNANCE.md); legal/privacy and
deployment prerequisites remain separate gates.

**Current baseline:** Phase 2 runtime DSN wiring and schema-scoped migration
privileges are merged in `afea49e4a87a05255c4724dd82504bde43788e68`. Compose
mounts separate runtime and migration DSNs, FastAPI uses the restricted runtime
role, and Alembic requires an administrator-provisioned `ai` schema. The
correction does not provision local database roles/schema or create ignored DSN
files. Those deployment prerequisites remain pending; the local Compose DSN
files were absent when reviewed. No AI service may fall back to Prisma/API
credentials or the public schema.

**Implementation status on `feature/ai-phase-3-implementation`:** Tasks 1 and 2
are committed and pushed. Task 3 is committed as
`0f783f35ce247077a6105692dd205ca8364a0a7e`; its fresh/repeat PostgreSQL 17,
privilege, and AI unit/evaluation checks passed. Task 4 is committed and pushed
as `853c35a4d44fae2f78a0f539f135ee41704cd2d1`. Task 5 chunking and source-mapped
persistence, and Task 6 Admin lifecycle APIs, are committed and verified. The
parser worker uses
`pypdf==7.4.2` (BSD-3-Clause) for PDF and standard-library ZIP/XML parsing for
DOCX; TXT is strict UTF-8. Worker tests, isolated spool smoke, worker checks,
and Linux AI unit/evaluation tests have passed as recorded below. Task 5 adds
deterministic chunking, source-unit mapping, and lease-fenced chunk persistence.
Task 6 adds Admin-only routes, immutable parser-unit persistence, parse-to-chunk
orchestration, and policy lifecycle transactions; targeted AI, API, and web
checks passed. Task 7 synthetic embedding persistence and SQL-scoped retrieval
are committed and verified; its AI unit, evaluation, and PostgreSQL 17
integration suite passed (115 tests). Task 8 adds the private request-context
resolver, fixed synthetic-only extractive evidence route, citation persistence,
and read-only request-detail UI. Its feature flag defaults off; production
audience and evidence-retention approvals remain gates.
Task 9's versioned synthetic dataset and locked SQL-retrieval evaluation are
implemented and verified; see
[`AI-PHASE-3-EVALUATION-REPORT.md`](AI-PHASE-3-EVALUATION-REPORT.md).

Implementation order follows the dependency graph below. Task 1 decisions and
Task 2's disposable database baseline are gates. Once they pass, parser
isolation and schema work can proceed in parallel; chunking precedes final admin
review/publication. A task has its own commit; do not combine a failed task
with its dependents.

## Task 1 — Policy governance, scope and API contracts

**Goal:** Lock source ownership, audience, lifecycle, citation, retention and
administrator contracts before accepting any document.

**Expected files/modules:** `docs/AI-POLICY-GOVERNANCE.md` decision
record; API contract types under `apps/ai-service/app/policies/`; test fixture
label schema. No core Prisma schema changes.

**Dependencies:** The project-owner product baseline is recorded; a named
policy owner and external approvals remain gates for real policy data. Phase 2
runtime wiring is implemented; actual database role/schema/DSN provisioning is
a deployment gate before any database-backed operation.

**Implementation details:** Record the approved PDF/DOCX/TXT product profile
and the remaining parser library/license and engineering limits as gates.
Record who will serve as policy owner/reviewer, source-of-truth evidence,
review/correction process, retention/deletion/legal hold, synthetic-only flag,
citation response, and any audience beyond exact existing Express request
history access. Category assignment and authoritative selection are Admin
actions. Conflicting authoritative evidence blocks retrieval for that category
until Admin records a resolution. Define the fixed
Express request-context contract before Task 8: `POST
/internal/v1/requests/policy-context` on the private TLS listener; body only
`requestId`; forward the original cookie, exact Origin, CSRF token, correlation
ID and fixed service-auth headers. Express returns the allowlisted request
projection, `submittedAt`, request version/status and a `validUntil` no more
than 30 seconds away after its own current authorization. Use the exact
existing `requestHistory` predicate: requester, current ADMIN, or current
APPROVER assigned to the request. Distinguish active-stage and historical
assignment and preserve closed-request behavior. Use Express `submittedAt` as
the approved policy date. Omit amount pending an approved retrieval need. The
repository has no tenant/department attributes; do not imply that role filters
provide tenant isolation.

**Security requirements:** No upload, search, or document parse starts until an
admin role, document audience, and data handling contract is explicit. No real
documents in dev, tests, fixtures, or CI.

**Acceptance criteria:** Typed route/payload examples distinguish document,
immutable version, processing-run state, exact category assignments,
authoritative selection, explicit unresolved/resolved category-conflict record,
publication interval, request-context relationship,
`submittedAt` policy date and citation evidence. A forged or browser-selected
actor/scope cannot change authorization. Express context access is regression-
tested against the existing `requestHistory` predicate, including historical
assignments and closed requests; no access is broadened. Product decisions and
unresolved external approvals are separate in the governance record.

**Required tests:** Schema validation for size/media/audience/date/version
fields; API contract tests for role-specific routes and unknown fields.

**Suggested commit:** `docs(ai): define Phase 3 policy governance contracts`

## Task 2 — PostgreSQL/pgvector deployment and migration safety baseline

**Goal:** Establish the PostgreSQL 17 pgvector baseline in CI and isolated
disposable environments while preserving the existing persistent data volume
and non-superuser AI migration/runtime roles. The current Compose `db` image
stays unchanged until an existing-volume backup/restore and disposable
collation/index compatibility rehearsal passes.

**Expected files/modules:** `.github/workflows/ci.yml`, AI database
provisioning/runbook docs, `apps/ai-service/alembic/` migration preflight tests,
disposable migration test harness. Compose runtime image replacement is gated
and is not part of this safe baseline task.

**Dependencies:** Task 1; project/database owner approval of image digest and
platform. The Phase 2 DSN wiring is already merged. Actual runtime/migrator role,
`ai` schema ownership, and secret-file provisioning must be completed
additively before a database-backed Compose smoke test.

**Implementation details:** Use
`pgvector/pgvector:1.0.0-pg17-bookworm@sha256:35519c3e550002c96a1365dbca74da31f128f3fa26000fd69ed86f53c414b389`,
the verified Linux AMD64 manifest, in CI and isolated disposable environments.
Record digest, platform, PG server minor, and `vector` extension version. Do
not switch the existing named volume directly. First rehearse on a disposable
restored copy,
including database/collation version inventory, dependent-index inspection,
index rebuild if needed, backup/restore, and business regression checks.

The default `ai-migrate` Compose service runs only
`alembic upgrade 20261227_0002` when the DB is healthy. The vector migration is
available through the separate `policy-migrations` profile as
`ai-policy-migrate`; it is not an AI runtime dependency. The safe local order is:
start only `db` for an approved disposable rehearsal; verify backup and database
identity; provision the two roles, schema owner, and ignored DSN files; run
`docker compose run --rm ai-migrate`; have a DBA install/verify `vector` in
`ai`; then run
`docker compose --profile policy-migrations run --rm ai-policy-migrate` for
`upgrade head`. Policy routes remain disabled until that succeeds. The Phase 2
baseline does not check for pgvector. The Phase 3 revision that first requires
vector objects performs the extension location/version check before creating
those objects. Alembic is non-superuser, owns only the pre-provisioned `ai`
schema, and never installs, upgrades, or drops pgvector. The DBA bootstrap
credential is never mounted into either migration service or FastAPI.

CI uses a disposable PostgreSQL 17 service and database exactly named
`aegiscore_ai_test`. After the first SQL identity guard accepts that name, the
fixture creates the non-superuser test roles and administrator-provisions `ai`
owned by the migrator. CI then runs the Phase 2 baseline as migrator with
`alembic upgrade 20261227_0002`; a separately guarded CI DBA connection installs
and verifies pgvector in `ai` and applies the function ACL; the Phase 3 revision
checks the extension and CI runs `alembic upgrade head` as migrator; CI repeats
`upgrade head` and verifies results. Extension verification is not part of the
Phase 2 baseline. Keep the existing API job on its separate `aegiscore_test`
database and test guard.

**Security requirements:** Each database-backed test/migration/bootstrap path
checks `SELECT current_database()` before any mutation; the AI integration
database must be exactly `aegiscore_ai_test`. Use separate DBA, migration, and
runtime identities. The migration role has `CONNECT` and schema-local
`USAGE, CREATE` only; no database-wide `CREATE`, superuser, role administration,
or `public` access. Preserve Phase 2 runtime grants and add only the explicit
Task 3 policy-object grants. Runtime receives no extension ownership, provider
secret, or Prisma credential.

**Acceptance criteria:** Image digest/platform, PG version, and extension
version are asserted. Fresh baseline/bootstrap/head, repeat upgrade,
prior-revision upgrade, dump/restore, privilege inventory, and unchanged
`public` object inventory pass only on disposable databases. Wrong DB identity
fails before setup SQL. The rollout rehearsal records and preserves the
existing Compose volume identity; no existing volume is reset or replaced.
Rollback is a documented non-destructive restore/forward-recovery procedure,
including collation/index handling; routine rollback never drops extension or
policy data.

**Required tests:** First-operation identity guard on fixture, migrator, and
DBA bootstrap connections; extension install/version/schema check; migration
role cannot install/update/drop extension or access/mutate `public`; runtime
positive and negative privilege matrix; vector query smoke; fresh/repeat/
prior-revision/restore integration tests; image platform and extension
inventory checks.

**Suggested commit:** `build(db): add pinned PostgreSQL 17 pgvector test baseline`

## Task 3 — Policy domain, persistence and lifecycle migrations

**Status on `feature/ai-phase-3-implementation`:** Implemented and verified;
the task-specific commit and push are pending this final review. The revision
`20261229_0003` creates the policy domain tables and synthetic pgvector profile
inside the pre-provisioned `ai` schema. `app/policies/models.py` provides strict
domain models. It does not add policy routes, repositories, parser execution,
retrieval, or production provider calls; those remain in later tasks.

The migration uses the pre-existing, separately provisioned runtime role named
by `AI_RUNTIME_DATABASE_ROLE` (default `aegiscore_ai_runtime`). It grants only
the documented table and column privileges, adds database lifecycle/source
guards, and never creates roles or installs the extension. On a fresh and
repeat PostgreSQL 17 migration test, the baseline ran before DBA extension
bootstrap, the Phase 3 migration checked the bootstrapped extension, schema and
revision checks passed, runtime privilege allow/deny checks passed, and the
policy lifecycle regression passed. The integration suite passed 20 tests;
the AI unit/evaluation suite passed 74 tests in the Linux non-root runner.

**Goal:** Add owner-controlled policy versions, processing state, chunks,
embedding-profile metadata, evidence references and append-only policy admin
history under `ai`.

**Implemented files:** `apps/ai-service/alembic/versions/20261229_0003_policy_schema.py`,
`apps/ai-service/app/policies/models.py`, `apps/ai-service/tests/unit/test_policy_models.py`,
and migration/lifecycle coverage in `apps/ai-service/tests/integration/test_migrations.py`.
`AI_RUNTIME_DATABASE_ROLE` wiring is present in the CI job, Compose migration
service and `.env.example`. Policy repositories and HTTP routes are deferred to
their dependent tasks.

**Dependencies:** Tasks 1–2 and a verified disposable runtime/migration role
fixture. Local Compose role/schema/DSN provisioning is a separate deployment
precondition, not a code prerequisite to unit tests.

**Implementation details:** Encode the version and processing-run state
machines separately; store immutable source versions/hashes, publication and
effective interval, parser/chunker versions, exact category assignments and
Admin-owned conflict records, idempotent per-stage keys,
attempt/lease/fencing, stable chunk IDs, model-profile metadata and exact
embedding provenance. Use UUID IDs (no sequences). The only Phase 3 vector is
the Task 2 `synthetic-v1` `vector(8)` profile; dimension is enforced by the
column typmod and profile-row constraint, not a cross-table CHECK. Add a
separate append-only `ai.policy_admin_event`; do not overload Prisma
`AdminAuditEvent` or AI operational audit.

Define exact runtime grants in the migration: preserve existing Phase 2
conversation grants; add `CONNECT` and `USAGE` on `ai`; `SELECT, INSERT` on
policy document/version, processing run, chunk, chunk embedding, answer evidence,
and admin event; `SELECT` only on embedding profile; `UPDATE` only on version
status/effective/review/publish/withdraw timestamps and processing status/
attempt/lease/fencing/timestamps/safe failure code. Do not grant table-level
UPDATE, DELETE, or TRUNCATE. `policy_admin_event` remains append-only by both
privileges and trigger. The exact-scan `<=>` operator invokes
`ai.cosine_distance(ai.vector, ai.vector)`: the DBA bootstrap revokes default
`PUBLIC` execution from pgvector functions in `ai`, then grants runtime
`EXECUTE` only on that distance function and the exact
`ai.vector(ai.vector, integer, boolean)` constructor required for validated
vector insertion. Verify both runtime operations and ensure unrelated vector
functions remain unavailable. Do not grant `EXECUTE` on all schema functions.
Set default privileges for
`aegiscore_ai_migrator` to revoke `PUBLIC` execution on subsequently created
functions. Sequences and additional callable functions need exact grants plus
allow/deny tests in the same task.
Alembic/migration identity owns DDL; runtime does not own tables and cannot
read `ai.alembic_version`.

**Security requirements:** AI schema only; no Prisma/public writes. Protect
immutable content with constraints/triggers and conditional state changes.
Published and effective-date filtering is server-side. Every admin audit event
uses Express-resolved actor ID and contains metadata/hash, not document text.

**Acceptance criteria:** Separate legal version/run transitions and unique
constraints are database-enforced. Retryable processing failures do not change
the immutable source; lease recovery fences stale results. Published source and
chunks cannot be edited. Effective-interval overlap is serialized. Withdrawn
versions disappear from new retrieval but exact evidence remains traceable.
Runtime privileges match the documented per-table/per-column matrix, and no
new grant reaches `public`, Prisma models, or `ai.alembic_version`.

**Required tests:** Migration object inventory; version/run transition
allow/deny matrices; stale-fence rejection and crash recovery; idempotent
version/run creation; immutable source/chunk update rejection; two concurrent
publication attempts; runtime positive grants and negative DDL/public/
Alembic/audit mutation tests; retention-safe withdrawal and citation lookup.

**Verified for this task:** Fresh baseline, missing-extension failure gate,
DBA bootstrap, fresh upgrade, repeated upgrade, prior-revision downgrade and
re-upgrade, policy object/revision inventory, privilege matrix, lifecycle
transitions, parse/chunk prerequisites, stale chunk fencing, embedding
dimension/provenance, exact conflict evidence references, racing publication
transactions, and refusal to downgrade populated policy data. Citation lookup
is not implemented here; it remains in the later retrieval task.

**Suggested commit:** `feat(ai): persist versioned policy documents and evidence`

## Task 4 — Restricted PDF and text parser worker

**Goal:** Extract bounded text and source page metadata without exposing app or
database credentials to hostile document parsers.

**Expected files/modules:** `apps/ai-service/parser-worker/` isolated image and
entrypoint; bounded task/result schemas under `app/policies/parser.py`;
Compose worker service and spool mounts; parser unit/security tests.

**Dependencies:** Task 1 parser input/output contract and Task 2's Compose
network/image baseline. It can proceed in parallel with Task 3 after those
interfaces are accepted.

**Implementation details:** Accept PDF, DOCX and UTF-8 text. The implemented
worker pins `pypdf==7.4.2` (BSD-3-Clause) for PDF. DOCX uses the Python standard
library `zipfile` and `xml.etree.ElementTree`; it checks member paths, duplicate
names, encryption flags, entry count, expansion ratio, total uncompressed size,
and rejects DTD/entity declarations before parsing. No archive members are
extracted to disk. TXT uses strict UTF-8. Use fixed local parsers; no OCR,
external fetch, embedded file extraction, script execution, shell arguments
from content, or generic converter plugin. Run a separate
non-root, read-only container with no network, no DB/provider/service secrets,
bounded tmpfs, CPU/memory/pids/time and concurrency one. The database processing
run owns the lease; the file spool never claims work. FastAPI writes a
fixed-schema manifest with opaque run/version IDs, source digest, parser
version, stage and fencing token. Use separate named input/output spool mounts:
worker input is read-only, worker output is writable, API output is read-only.
Only one job may exist in worker-accessible spool storage: queued work stays in
the database; terminal-job files are removed before staging the next job; a
crash leaves only its unresolved run in the spool and blocks other work until
recovery or terminal cleanup. Opaque UUIDs correlate files but are not the sole
cross-job isolation control. Use fixed basenames, UUID run directories,
traverse-only parent permissions, no-follow/exclusive file opens, regular-file
checks and resolved-parent checks;
do not accept paths from a document or API caller. FastAPI verifies run ID,
version, digest, parser version and current fence before accepting output. It
cleans stale files only after checking the database lease/status. On crash,
rebuild input from the immutable database source and retry the same stage key
with a new fence; stale worker output is rejected.

**Security requirements:** MIME is not trusted; verify signature and decoder.
Set configurable but conservative byte, page, decompression, text/output and
wall-clock ceilings. Reject encrypted/unsupported PDFs, malformed inputs, and
oversized results. Do not log raw document text or upload bytes.

**Acceptance criteria:** The worker cannot reach network, database, Express,
provider, host files or Docker socket. Queued tasks are absent from spool
storage; terminal files are removed before another run, while a crash blocks
new work until its single unresolved run is recovered or cleaned. A malicious PDF cannot
exceed declared resource limits or produce executable HTML/commands. Output
preserves page and section evidence boundaries and is accepted only for its
exact digest/version/tool/fence.

**Required tests:** Synthetic valid PDF/DOCX/TXT; invalid signature/MIME mismatch;
encrypted, malformed, oversized, decompression-bomb-like, archive traversal,
symlink, hostile-link/PDF, timeout and oversized-output cases; worker network
denial and secret absence; duplicate delivery, stale-fence and recovery;
output schema/hash mismatch.

**Task 4 verification performed:** 21 parser-worker tests passed in a
non-root, no-network, read-only-root Linux container; worker Ruff lint, Ruff
format, and strict mypy passed. A synthetic TXT end-to-end spool stage, worker
parse, API-side result validation, acknowledgement, and cleanup smoke passed
with isolated temporary volumes. Worker and AI service Docker images built;
Compose configuration validation passed. The AI unit/evaluation suite passed
74 tests in a Linux container. No AI PostgreSQL migration/integration tests,
HTTP upload routes, database lease persistence, or full Compose application
startup were performed for Task 4. Production uploads remain gated by the
recorded owner/security decisions.

**Suggested commit:** `feat(ai): isolate policy document parsing`

## Task 5 — Deterministic section parsing, chunking and ingestion idempotency

**Goal:** Turn exact parser output into stable, reviewable, source-linked chunks
before any final administrator review or publication.

**Expected files/modules:** `apps/ai-service/app/policies/chunking.py`,
`apps/ai-service/app/policies/repository.py`, migration
`20261229_0004_chunk_source_mapping.py`, and unit/integration tests. Task 6
adds the policy HTTP route integration and parser-result persistence.

**Dependencies:** Tasks 3 and 4.

**Implementation details:** Use `policy-chunker-v1` and `nfc-lf-v1`. PDF and
DOCX units are NFC/LF normalized; TXT preserves exact character coordinates.
Group by parser unit kind and section; do not coalesce PDF pages. Split at safe
whitespace/section boundaries with default 1,800-character chunks and 200
characters of overlap. Enforce 10,000 chunks and 5 MiB normalized-text ceilings
that callers may lower but not raise. Stable UUID5 IDs bind the immutable policy
version, source digest, chunker version, ordinal, and chunk digest. Persist
source-unit kind/range, page range or TXT offsets, section, exact text and hash.
The repository locks the processing run, requires the current unexpired CHUNK
lease/fence, inserts the complete set transactionally, and marks the run
SUCCEEDED. Exact completed replays return persisted rows; stale fences and
conflicting replays fail without partial writes. Migration 0004 adds the source
mapping columns only when `ai.policy_chunk` is empty; it refuses populated-row
upgrades or downgrades rather than inventing mappings. An owner-reviewed
backfill is required before upgrading any populated database. Parse-result
persistence and automatic PARSE-to-CHUNK orchestration are not included here.

**Security requirements:** Bound bytes, characters/tokens, number of chunks,
metadata depth and total database writes. Do not turn document links, macros,
HTML, or extracted instructions into executable actions. Keep prompt-injection
text labelled untrusted and attached to exact evidence spans.

**Acceptance criteria:** Reprocessing the same source and tool versions yields
the same ordered chunk hashes and citations. A changed parser/chunker version
creates a new immutable processing result/version; it cannot mutate published
content. Every chunk maps to an exact version, source digest, page/section and
text hash. The admin review API cannot publish until these mappings are complete.

**Required tests:** Deterministic output, boundaries, duplicate/restart, stale
fence, page/heading preservation, normalization, Unicode, oversized corpus,
empty text rejection, exact source mapping and cross-version isolation.

**Task 5 verification performed:** 7 focused chunking unit tests passed; the
full AI unit/evaluation suite passed 81 tests. Four integration tests passed in
a non-root Linux runner against a separate PostgreSQL 17/pgvector container on
an internal Docker network. That database was named exactly
`aegiscore_ai_test`, used one tmpfs mount at `/var/lib/postgresql/data`, had no
published port or persistent mount, and was discarded after the test. The
integration suite verified the Phase 2 baseline before DBA extension bootstrap,
fresh and repeat migration to revision `20261229_0004`, the `ai` objects and
unchanged `public` objects, migration/runtime privilege boundaries, chunk
persist/replay, stale-fence atomicity, and refusal to downgrade while rows exist.
Ruff lint and changed-file format checks passed; mypy passed for all 41 app/test
source files; `git diff --check` passed. No existing Compose service, volume, or
database was used or changed.

**Suggested commit:** `feat(ai): add reproducible policy chunking`

## Task 6 — Admin policy APIs, replay and audit workflow

**Goal:** Let only current administrators upload and inspect drafts, then
review and publish complete source-mapped versions through a narrow, replay-safe
API.

**Expected files/modules:** `apps/ai-service/app/policies/api_models.py`,
`admin_api.py`, `admin_repository.py`, `ingestion.py`, and
`ingestion_repository.py`; migrations `20261229_0005` and `20261229_0006`;
`app/main.py`; Nginx forwarding, Compose feature flag, web service contract,
and AI/API/web tests. The fixed
request-context Express operation is not part of this task; Task 8 implements
it from the Task 1 approved contract.

**Dependencies:** Tasks 1, 3, 4 and 5. The existing Express session resolver is
sufficient for admin operations; request-specific explanation is still gated
on Task 8's separate Express operation.

**Implementation details:** Require a client request ID for upload and every
state-changing operation; bind replay fingerprints to exact version/hash/
operation. Use expected-version/ETag for review, publish, reject and withdraw.
Reject caller-supplied actor, owner, audience, parser state, content hash, or
effective status. Bound uploads at Nginx and FastAPI to the configured 20 MiB
development ceiling and persist immutable source bytes before processing.
Permit draft inspection after parse/chunk mapping. The UI retrieves complete
chunks and source mappings; review requests bind the exact version, source
digest, and server-validated review token. Write `policy_admin_event` in the same transaction as each
admin state change. Published versions are searchable only after Task 7 has a
matching successful embedding run.

Include Admin operations to list recorded category conflicts and resolve one
with an expected version, rationale, exact policy/evidence references, and an
append-only event in the same transaction. AI cannot infer or select the
resolution.

**Security requirements:** Re-resolve cookie/Origin/CSRF for every mutation;
require active `ADMIN` from Express on each call. Admin role revocation takes
effect on the next request. Use no-store, sanitized errors, fixed route set,
rate limits and log redaction. Ordinary roles never see draft/failed/unpublished
text. Express-provided identity is the sole audit actor.

**Acceptance criteria:** Same operation/client ID/payload replays one result;
same ID/different payload conflicts; parallel publication cannot overlap;
review and publish refer to the exact source digest/chunk hashes/version; actor
and version appear in append-only audit; no draft data is returned to a
non-admin; no browser-provided scope broadens visibility. Rejected versions
cannot be published and withdrawn versions cannot be restored in place. An
unresolved active conflict blocks category analysis before ranking; only an
Admin-authored resolution with rationale and evidence references clears it.

**Required tests:** Missing/expired/revoked session, invalid CSRF/Origin,
non-admin, forged identity/scope, role removal between upload and publish,
replay/mismatch/concurrency, publication-before-chunk rejection, audit
atomicity, cross-user/admin data access, and withdrawal visibility.

**Suggested commit:** `feat(ai): add audited admin policy lifecycle API`

**Implementation status:** The API and PostgreSQL lifecycle coverage are
implemented on the feature branch. The existing Express resolver authorizes
each request; `AI_POLICY_ADMIN_ENABLED` defaults to false. Task 6 adds the
typed web service contract but not an Admin page, which remains a frontend
integration prerequisite before an administrator-facing release. Search,
embeddings, and explanations are not part of Task 6.

## Task 7 — Embedding interface and filtered pgvector retrieval

**Goal:** Implement provider-independent embedding/retrieval mechanics using
synthetic vectors only and enforce policy access filters before ranking.

**Expected files/modules:** `apps/ai-service/app/policies/embeddings.py`,
`retrieval.py`, profile schemas, repository SQL, tests/evaluation fixtures.

**Dependencies:** Tasks 1–3, 5 and 6. A real embedding model, dimension, metric,
region and data-processing contract are not approved and remain disabled.

**Implementation details:** Define an `EmbeddingProvider` protocol and one
deterministic test-only `synthetic-v1` profile: dimension 8, fixed in the SQL
`vector(8)` typmod, cosine metric, and no runtime profile switching. Track immutable
profile/version and chunk content hash. Embedding runs begin only for published
versions; query only rows whose matching embed run succeeded and whose policy
version is published, effective at the authorized `as_of`, and in the
server-derived audience. Apply predicates in SQL before exact scoring. Use
pgvector exact distance scan for the bounded synthetic corpus. Keep top-k,
per-document and context-byte limits fixed and server-configured. Do not
introduce an external embedding call or provider fallback.

**Security requirements:** Validate vector dimensions, finiteness, profile and
content hash. Filter access before returning candidates or evidence IDs. Never
accept scope, profile, distance metric, or limit from the browser without a
strict allowlist and server cap. Runtime role cannot read non-AI tables.

**Acceptance criteria:** Wrong profile/dimension/hash fails closed; no
unpublished, expired, withdrawn, embed-incomplete or unauthorized chunk is
returned; synthetic vector ordering is deterministic. A bounded top-k response
does not claim corpus-wide conflict absence or completeness. Tests make no
semantic-quality claim. No HNSW index is added until a separate measured
optimization decision.

**Required tests:** Exact query/profile/dimension; invalid/non-finite vector;
stale embedding hash; incomplete embedding run; withdrawal/effective-time
filters; audience boundaries; zero unauthorized retrieval; top-k and context
caps; documented conflicting pair present in the candidate set; no claim that
an absent conflict was disproven; recorded unresolved conflict blocks before
ranking; no public-schema access; exact vector-constructor and distance
function grants with unrelated extension functions denied.

**Suggested commit:** `feat(ai): add policy embeddings and scoped pgvector search`

## Task 8 — Evidence-grounded explanation contract and approver UI

**Goal:** Present concise policy evidence and conflicts without replacing human
approval or trusting browser request data.

**Expected files/modules:** AI explanation schemas/validator/router in
`apps/ai-service/app/policies/`; fixed Express request-context resolver and
tests; UI under `apps/web/src/features/policy/` and request/approval detail
components; `apps/web/src/services/ai.ts`.

**Dependencies:** Tasks 1, 6 and 7; the request-context decision is implemented
as a fixed Express operation. Production audience/citation and evidence
retention approvals remain deployment gates. The implemented feature is
disabled by default and limited to the synthetic audience.

**Implemented contract:** The fixed private Express
`POST /internal/v1/requests/policy-context` operation. Its body contains only
`requestId`; the AI client forwards the original `__Host-aegiscore` cookie,
exact Origin, CSRF token, correlation ID and existing service ID/key-ID/
credential headers over verified internal TLS. Express authenticates and
authorizes the request, then returns only `requestId`, version/status,
UTC `submittedAt`, type, category, reason, caller flags, and
`validUntil <= now + 30 seconds`. FastAPI uses it in memory for one operation,
never caches or persists the context, and rejects it after expiry. Express uses
exactly the existing request-history predicate: requester, current ADMIN, or
current APPROVER assigned to the request. It distinguishes current active-stage
assignment from historical assignment and preserves existing closed-request
history access. FastAPI first calls the existing session operation to obtain
the opaque actor ID for operational metadata, then calls the request-context
operation; both calls verify the same original cookie and current session.
`submittedAt` is the approved policy date; amount is never returned or searched.
No AI-service Prisma access. The route uses server-derived type/category/reason,
the fixed `synthetic-task8` audience and Express `submittedAt` for retrieval.
It returns exact retrieved snippets with document/version/hash/section/page
citations and supported/insufficient/conflicting status. It does not generate
paraphrases, scores, confidence, a model recommendation or a decision action.
`AI_POLICY_EXPLANATIONS_ENABLED` defaults to false.

Migration `20261230_0007` adds `ai.policy_explanation_run` with only opaque actor
ID, result status and creation time. `policy_answer_evidence` now has exactly
one owner reference: existing conversational `run_id` or new
`explanation_run_id`. Explanation citations persist immutable policy version,
chunk ID/hash and UTC retrieval time. Neither request ID nor request facts,
query, output text, prompt or vector are persisted. Runtime permissions are
schema-local and limited to SELECT/INSERT; no browser evidence-read endpoint
exists. Production evidence remains disabled until retention and legal-hold
decisions are approved.

**Security requirements:** Validate each exact snippet against the exact
authorized retrieved chunk, version, source hash and chunk hash. If evidence is
absent, return insufficient evidence. If a conflict is detected among
retrieved candidates, return that state and cite the conflicting candidates.
Do not provide chain-of-thought, model prompt, broad full-text export, approval
recommendation, or decision action. Escaping only; no rendered document HTML.

**Acceptance criteria:** A citation resolves to immutable version/hash/page/
section and a persisted answer-evidence row with exact version/chunk IDs and UTC
retrieval time. Express request-context authorization exactly matches existing
request-history visibility; forged fields/roles and expired context are denied.
Historical assignments and closed requests retain the behavior of
`requestHistory`. Withdrawal is reflected in later searches. The response is
advisory and exact/extractive. Existing approval and manual request controls
remain unchanged. The feature defaults off and no production audience is
enabled.

**Required tests:** Requester/assigned-approver/admin visibility; current vs
historical assignment; closed-request behavior; unauthorized request ID; exact
UTC `submittedAt` and context expiry; resolver auth/timeout/credential failure;
forged context fields; missing, stale or mismatched citations; persisted
evidence access/retention; prompt injection; known conflicting pair; no-evidence
fallback; UI read-only behavior, accessible citations and existing workflow
regression.

**Suggested commit:** `feat(web): show cited policy explanations to approvers`

## Task 9 — Synthetic evaluation and security regression suite

**Goal:** Measure mechanics and safety with versioned synthetic policy sources
and questions without claiming unrun quality results.

**Expected files/modules:** `apps/ai-service/tests/evaluation/`,
`tests/fixtures/policy-v1/`, security/integration suites, evaluation and
retention release docs.

**Dependencies:** Tasks 1–8; synthetic labels can be drafted after Task 1 and
expanded alongside implementation without production data.

**Implementation details:** The named policy/evaluation owner owns distinct,
versioned development and locked synthetic corpora. Label retrieval relevance,
exact source spans, no-evidence behavior, explicit competing pairs, effective
version, scope, prompt-injection handling and expected citation IDs. Record
content hash, dataset/label version and code commit. Numeric quality/latency/
cost thresholds remain pending owner approval; do not claim passing quality
without running an approved corpus. A bounded top-k test cannot certify that no
unretrieved conflicting policy exists.

**Security requirements:** No production policies, real personal information,
credentials, private policy content or de-identified production examples in Git
fixtures. Fail closed on any unauthorized retrieval or unsupported claim.

**Acceptance criteria:** Dataset split is disjoint and versioned. Deterministic
tests cover every threat and lifecycle invariant. Release report separates
mechanical stub coverage from future semantic quality evaluation.

**Required tests:** Retrieval relevance fixture mechanics; evidence/citation
exactness; unsupported claim and absent evidence; competing policies and
effective version; cross-scope denial; hostile embedded instructions; upload and
parser resource limits; idempotency and withdrawal behavior.

**Task 9 verification:** The AI unit, evaluation and PostgreSQL 17 integration
suite passed 127 tests in the isolated non-root runner. Its locked synthetic
SQL-retrieval corpus contained six cases: the three supported cases retrieved
the expected exact policy versions, the three unsupported cases returned no
citations, precision@5 and recall@5 were both 100%, and the measured local
retrieval p95 was 14.60 ms. These are mechanics-only results for this small
synthetic corpus, not evidence of production semantic quality or a production
latency guarantee. The full API regression sequence passed against a separate
disposable `aegiscore_test` database. Ruff lint, Ruff format, strict mypy and
`git diff --check` passed. The evaluation report records command scope and
remaining release gates.

**Suggested commit:** `test(ai): add synthetic policy retrieval safety gates`

## Task 10 — Compose, CI and release verification

**Goal:** Integrate the parser boundary and pgvector test image while preserving
all existing API, AI, web, auth, request, approval and audit behavior.

**Expected files/modules:** `.github/workflows/ci.yml`, `docker-compose.yml`,
AI/parser Dockerfiles, `.env.docker.example` or AI env example, DB/backup runbook,
smoke and migration tests.

**Dependencies:** Tasks 2–9; Phase 2 runtime DSN wiring and schema-scoped
migration correction are merged. Local role/schema/DSN-file provisioning,
pgvector image/bootstrap approval, and all owner gates for enabled features
must be complete before the corresponding runtime rollout.

**Implementation details:** CI uses PostgreSQL 17 pgvector image pinned by full
OCI digest and explicit `linux/amd64` runner platform, `aegiscore_ai_test`, the
first-operation guard, and separate extension-bootstrap/migrator/runtime role
checks. The guarded migration integration test executes baseline
`20261227_0002`, DBA bootstrap, migration to head, repeat head, and prior-revision
re-upgrade in order. CI also validates the resolved default and opt-in Compose
profiles/topology and builds the API, AI, parser-worker, and web images. Keep
the existing API DB CI service and test guard unchanged. Parser container has
no network or secrets. FastAPI remains private; Nginx remains the only public
web entry. Default `ai-migrate` is restricted to the Phase 2 baseline; the
vector migration is a separate opt-in service after DBA bootstrap. For local
rollout, start only `db` before DBA bootstrap, verify snapshot/restore and
collation/index state on a disposable copy, then run the profile-gated
`ai-policy-migrate`. Keep the existing volume ID and data intact.

**Security requirements:** No CI production credential/provider key. Verify
secret mounts, extension/bootstrap identity, network membership, port
publication, log redaction and no direct FastAPI host access. Never use
`docker compose down -v` or destructive migration on the development database.

**Acceptance criteria:** Full branch CI passes with separate AI/API/Web results.
Compose config/topology checks and all application image builds succeed. Fresh
baseline/bootstrap/head, repeat/prior-version migration tests pass against the
disposable test database. A full local Compose runtime and an existing-volume
backup/restore/collation rehearsal remain blocked until the ignored DSN files,
DBA provisioning, and an approved disposable copy are available. No existing
database volume is reset, removed, replaced, or used as a test database. API/web
and all prior workflows pass; policy AI remains synthetic-only and no external
provider traffic occurs.

**Required tests:** CI AI/API/web jobs; pgvector extension and migration suite;
parser isolation/network denial; Docker topology/health; audit and security
tests; dependency/audit and redacted secret scan; `git diff --check`.

**Task 10 local verification:** Default and `policy-migrations` Compose
configuration validation passed. `scripts/verify-compose-topology.py` passed,
including profile separation, baseline/head commands, secret-role separation,
private port/network boundaries, parser restrictions, and API/AI/web health
dependencies. Ruff, Ruff format, and strict mypy passed for that script. Compose
built the API, AI runtime, policy migrator, parser worker, and web images under
a unique project name; no containers were started. The full local Compose
runtime remains unverified because the ignored AI runtime and migration DSN
files are absent. Existing-volume backup/restore and collation/index rehearsal
were not run because no approved disposable copy is available. Full GitHub CI
has not run yet; the feature-branch workflow only starts on main pushes or PRs.

**Suggested commit:** `ci(ai): verify policy retrieval and database safety`

## Required approvals and owners

| Decision required                                                                                                   | Responsible owner                                                             | Implementation gate                                          | Consequence if unresolved                                                                                                   |
| ------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| Name the policy owner/reviewer and identify authoritative sources and conflict evidence                             | Project owner names the policy owner; policy owner supplies source governance | Before accepting any non-synthetic upload                    | Synthetic implementation may proceed; real policy upload/publication stays disabled.                                        |
| Define production audience beyond the exact request-history authorization contract; decide whether amount is needed | Project/security owner and policy owner                                       | Before generic search or adding amount to context            | Generic search stays disabled and amount remains omitted.                                                                   |
| Approve classification, privacy basis, storage encryption, evidence/source retention, deletion and legal hold       | Project owner; privacy/legal input as applicable                              | Before storing production policy data or answer evidence     | Production data/evidence storage stays disabled.                                                                            |
| Approve parser libraries/licenses and operational file/resource limits                                              | Project/engineering owner and security reviewer                               | Before accepting real uploads                                | Synthetic parser tests may proceed; real upload remains disabled.                                                           |
| Approve PG17 image digest/platform, DBA bootstrap, backup/restore, collation/index checks and rollback              | Project/database/platform owner and DBA                                       | Before pgvector CI/Compose rollout or existing-volume change | Isolated tests may proceed; rollout and volume change remain blocked.                                                       |
| Production provider/model, dimension, metric, region, data terms, fallback and enforceable budget                   | Project owner with platform/security input                                    | Before any live call or real policy processing               | Provider-free synthetic implementation only. The synthetic 8D cosine profile is already the approved Phase 3 test mechanic. |
| Assign evaluation dataset/label ownership, locked split, and numeric release thresholds                             | Project/evaluation owner; policy owner labels policy outcomes                 | Before production retrieval or quality claims                | Mechanical synthetic results only; production quality release remains blocked.                                              |

## Dependency order and parallel work

```text
Phase 2 DSN/role wiring is merged; provision roles/schema/ignored DSNs before
any local Compose AI runtime smoke
                         |
Task 1 governance/contracts + Task 2 pgvector/DB baseline
              |                       |
              +----> Task 3 schema <---+
Task 1 + Task 2 ----> Task 4 isolated parser
Task 3 + Task 4 ----> Task 5 parser mapping and deterministic chunking
Task 5 ----> Task 6 admin upload/draft review/final publication API
Task 2 + Task 3 + Task 6 ----> Task 7 synthetic embedding and filtered retrieval
Task 1 + Task 6 + Task 7 ----> Task 8 request context, citations and UI
Tasks 1–8 ----> Task 9 evaluation/security (tests grow per task)
Tasks 2–9 ----> Task 10 release and full regression verification
```

Tasks 3 and 4 are the primary independent implementation tracks after Tasks 1
and 2. Task 5 is a hard prerequisite for Task 6 publication because review must
show exact chunks and source maps. Task 7 follows publication; only published
versions with a successful profile-matched embedding run are searchable. Task 8
uses the exact Task 1 Express request-context contract. A synthetic profile can
test mechanics, but real embeddings, production policy ingestion, and
semantic-quality release remain blocked on provider/model, dimension, region,
privacy, budget and evaluation approval.

## Release gates

1. Phase 2 runtime/migration DSN wiring and schema-scoped Alembic privileges
   are present; for local deployment, an administrator additively provisions
   roles, `ai` ownership and ignored DSN files, followed by a database-backed
   conversation smoke test. Never use the Prisma role as a substitute.
2. Policy owner, audience, source precedence, review/publication, retention,
   deletion and legal-hold rules are approved before any non-synthetic upload.
3. Full pgvector OCI digest and target platform are pinned. Privileged DBA
   bootstrap is separate from Alembic/runtime identities. Baseline/bootstrap/
   head, repeated, prior-version, restore and collation/index rehearsals pass on
   disposable databases; full Compose startup cannot race the bootstrap.
4. Parser isolation, limits, prompt-injection handling and no-network/secret
   absence are tested before enabling uploads.
5. Retrieval is prefiltered by authorized audience, publication state, profile,
   embedding completion and approved effective time. No unsupported claim is
   returned; top-k results never claim to prove absence of conflicts.
6. A real provider remains disabled until provider/model/dimension, region,
   data processing terms, training/retention, fallback, budget enforcement and
   owner-approved numeric evaluation gates are documented.
7. Human approvers retain decisions. Existing Express submission, roles,
   authorization, append-only audit and request workflows remain authoritative.
