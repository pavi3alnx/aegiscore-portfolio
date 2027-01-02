# AegisCore AI Phase 3 Security Review

## Scope and disposition

This review covers the policy-document ingestion, pgvector retrieval, and
evidence explanation design in
[`AI-PHASE-3-ARCHITECTURE.md`](AI-PHASE-3-ARCHITECTURE.md), including the
Task 3 policy schema/lifecycle, Task 4 restricted parser worker, Task 5
deterministic chunking, Task 6 Admin policy API, Task 7 synthetic embedding
and scoped retrieval, and Task 8 cited explanations currently on
`feature/ai-phase-3-implementation`. These Phase 3 changes are not merged or
deployed. Tasks 4–6 implement parser/spool, source-mapped chunking, bounded
Admin upload and lifecycle routes, parser-result persistence, and orchestration
on the feature branch. Task 7's internal retrieval and citation result
mechanics passed the AI suite on disposable PostgreSQL 17. Task 8 implements
the private request-context operation, deterministic extractive endpoint,
persisted citation references, and read-only UI. Explanations are disabled by
default and restricted to the synthetic audience. Live provider integrations
remain out of scope. This review does not approve production data or a live
provider.

**Disposition: Task 3 schema/lifecycle and Task 4 parser isolation are
implemented on the feature branch and passed their targeted synthetic-data
checks; Task 4 is committed and pushed. Task 5 chunking/persistence and Task 6
Admin lifecycle routes are committed and passed targeted checks. Task 7's
provider-free embedding and filtered retrieval mechanics passed the complete AI
unit/evaluation/integration suite. Task 8 passed focused request-context,
citation, UI and disposable PostgreSQL 17 checks. Task 9's synthetic
evaluation and security regression suite passed as recorded in
[`AI-PHASE-3-EVALUATION-REPORT.md`](AI-PHASE-3-EVALUATION-REPORT.md). Remaining
Phase 3 tasks may proceed only under the recorded owner product baseline; the
system is NOT READY for production policy data or live
provider use.** The baseline is in
[`AI-POLICY-GOVERNANCE.md`](AI-POLICY-GOVERNANCE.md). It does not grant legal,
privacy, DBA, or deployment approval. Task-specific security and database gates
still apply. No Phase 3 feature may approve or reject a request.

Task 6 review: every policy route re-resolves the Express session and requires
current `ADMIN`; the feature flag defaults off. Uploads are bounded at Nginx
and FastAPI, and parser output is accepted only under a live source/run/fence
check. Admin lifecycle changes and audit events commit transactionally. The
runtime role has no UPDATE privilege on immutable `policy_document`; document
level concurrency uses transaction-scoped advisory locks. Task 8 adds the
read-only request-detail evidence UI. Full Compose runtime smoke remains
outstanding. Task 6 is code-reviewed and synthetic-test-verified, not
production security approval.

## Existing controls and deployment prerequisite

The current Express resolver validates service identity and TLS, the browser
cookie, exact Origin/CSRF, active user, revocation, and current roles. FastAPI
uses the resolver and a dedicated AI repository. Nginx proxies fixed `/ai/v1/`
paths and is not connected to the private Express resolver network. PostgreSQL
is version 17, and AI integration/migration tests verify the database identity
before fixture or migration setup SQL.

Phase 2 database wiring is merged: Compose injects separate file-based runtime
and migration DSNs; the Alembic role owns the pre-provisioned `ai` schema and
has no database-wide `CREATE`; Alembic checks the configured DB identity first
and refuses to create the schema. The runtime role remains separate from the
Prisma/API role. The correction did not provision roles/schema or create local
secret files; the two documented ignored DSN files were absent in the reviewed
checkout. That is a **deployment prerequisite**, not a pending code-wiring
fix. Existing health/readiness endpoints still do not prove conversation DB
access. Require a safe database-backed runtime smoke after additive admin
provisioning; never use Prisma credentials or the development DB to bypass it.

Task 3 now adds revision `20261229_0003` and strict policy-domain models on the
Phase 3 implementation branch. Fresh/repeat migrations and role-boundary tests
passed on a disposable PostgreSQL 17 database. The branch changes do not
provision or alter the existing Compose database, its volume, or local DSN
files. Task 6 adds policy upload, review, publication, withdrawal, archive, and
conflict-management routes. Task 7 provides internal retrieval and citation
result objects. Task 8 adds request-context resolution, extractive response
generation and persisted answer-evidence references.

The current AI resolver returns current roles but does not authorize a specific
request. Task 8 adds the fixed operation
`POST /internal/v1/requests/policy-context`. Its body contains only a request
ID, with original cookie/Origin/CSRF and service-authenticated internal TLS.
Express enforces request visibility and returns the minimal allowlisted context
with a maximum 30-second validity. The operation uses exactly the existing
`requestHistory` predicate:
requester, current ADMIN, or current APPROVER assigned to the request. It must
label current active-stage versus historical assignment and preserve the
history route's closed-request behavior. This future endpoint must not broaden
access. Do not trust browser request fields or `requesterId`.

## Threats and mitigations

| Severity | Threat                                                                                                 | Required mitigation and verification                                                                                                                                                                                                                                                                                      |
| -------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| High     | Malicious or malformed PDF/DOCX exhausts CPU/memory/disk or attacks parser dependencies                | Separate non-root no-network worker; read-only root; bounded input/output spool, bytes/pages/decompression, CPU, memory, PIDs and time; strict PDF/DOCX/TXT allowlist; fail closed. Test malformed/encrypted/oversized/decompression-heavy files and worker crash.                                                        |
| High     | Prompt injection in policy text makes a model disclose data, call tools or misstate policy             | Treat extracted content as untrusted quoted evidence; no shell, arbitrary HTTP, SQL, URL fetch or model-selected tools; narrow typed input/output; evidence validator; synthetic injection tests. Prompts are not a security control.                                                                                     |
| High     | User retrieves unpublished or restricted policy text through query filters or vector ranking           | Express-derived current identity/role; server-controlled audience; SQL filters for published/effective/authorized versions before ranking; admin-only draft reads. Zero-tolerance cross-scope tests, including forged scope and IDs.                                                                                      |
| High     | Approver forges request fields/ID and receives data or an explanation for a request they cannot access | Fixed private Express context resolver using the original cookie, Origin and CSRF plus service credential/TLS. Express uses the request-history predicate; tests cover unauthorized IDs, roles and forged fields.                                                                                                         |
| High     | An unsupported explanation or citation causes an approval to rely on fabricated policy                 | Task 8 returns exact retrieved snippets with document/version/hash/section/page citations, validates citations, and reports insufficient/conflicting evidence. Human approval remains in Express; no recommendation or decision action is returned. Zero tolerance for ungrounded accepted evidence.                      |
| High     | pgvector extension installation gives Alembic or runtime superuser                                     | Pin/test the image; privileged DBA bootstrap only; the Phase 3 vector-dependent revision verifies extension schema/version and never creates, upgrades or drops it; runtime has no extension ownership or public business access. Negative privilege tests are release gates.                                             |
| High     | A vector migration is run before DBA extension bootstrap                                               | Default Compose migration stops at Phase 2 revision `20261227_0002`. Revision-to-head is a separate opt-in `policy-migrations` profile with the non-superuser migrator. Test the preflight failure and exact extension checks without granting Alembic extension ownership.                                               |
| High     | Admin publishes a version before reviewable chunks and source maps exist                               | Task 5 chunking completes before Task 6 final review/publication. Reject publication unless exact source digest, chunk hashes, and mappings are present.                                                                                                                                                                  |
| Medium   | Stale or mismatched embeddings are used after a policy edit/reprocess                                  | Immutable policy versions/chunks; embed source hash, profile/model version, dimensions and metric; query only matching version/profile/hash. New text or embedding profile creates new rows and processing identity. Test stale-hash/profile rejection.                                                                   |
| Medium   | Effective-date overlap or version race returns the wrong rule                                          | Lock logical document during publication; validate non-overlapping intervals; filter `effective_from <= as_of < effective_until` before scoring; version-specific citation. Test concurrent publish, scheduled effective dates, withdrawal and old-version citation.                                                      |
| Medium   | Repeated upload/retry duplicates documents, chunks or embeddings                                       | Unique idempotency key/fingerprint and processing key over source hash plus parser/chunker/profile versions; lease/fencing and unique constraints; retries reuse exact source/version. Test duplicate and crash/recovery races.                                                                                           |
| Medium   | Document withdrawal or deletion removes evidence needed to explain prior answers                       | Withdraw from new retrieval immediately; retain immutable history and citation metadata under an owner-approved period; conditional deletion and legal-hold process. Retention duration remains pending approval.                                                                                                         |
| Medium   | Shared PostgreSQL role exposes business tables or private policy versions                              | Separate migration/runtime/DBA identities; role grants restricted to `ai`; runtime service methods own every read; no `public` table grant or Prisma access; exact first-operation test DB guard. Inventory grants and attempt cross-schema reads in integration tests.                                                   |
| Medium   | Policy administration is not accountable or audit log can be rewritten                                 | Append-only `ai.policy_admin_event` in the same transaction as publication/withdrawal, actor from Express context, source hash and version IDs; DB trigger/grants deny update/delete. Keep separate from AI run telemetry and existing role-only `AdminAuditEvent`. Test event atomicity and mutation denial.             |
| Medium   | Existing persistent PostgreSQL volume is damaged by changing image or migrations                       | Stay on PG17; exact image digest; backup and restore rehearsal; test upgrade against disposable copy; inspect `PGDATA`, volume identity and extension inventory. Never reset, drop or recreate the Compose data volume.                                                                                                   |
| Medium   | Parser spool path or stale output crosses a task/version boundary                                      | DB lease/fence is authoritative; opaque run UUID, fixed filenames, separate input/output mounts, no-follow opens, resolved-parent checks, strict digest/version/fence validation and DB-aware cleanup. Only one run is present in worker-accessible spool storage; a crash blocks the next run until recovery or cleanup. |
| Medium   | Bounded top-k search misses an unreturned contradictory policy                                         | A conflict label describes only the authorized candidates actually retrieved; it never proves corpus-wide absence. Synthetic explicit-pair coverage is mechanical only; any completeness claim needs a separate approved evaluation strategy.                                                                             |
| Medium   | Profile metadata and vector dimension can diverge                                                      | One immutable synthetic profile uses SQL `vector(8)` plus profile-row constraints; no cross-table CHECK assumption or profile switching. Test wrong dimensions/profile/hash fail closed.                                                                                                                                  |
| Low      | Search reveals document existence, parser errors or secret contents in logs                            | Generic user errors; bounded, role-appropriate metadata; redact cookies, CSRF, credentials, full documents, prompts and vectors; audit only hashes/IDs. Inspect app, proxy and worker logs with synthetic secret markers.                                                                                                 |

## Data and access controls

- All policy documents, versions, chunks, embeddings, processing records and
  evidence references live in `ai`. No new Prisma business model or `public`
  write is justified for Phase 3.
- Admin upload, review, publish and withdraw require a fresh Express-resolved
  active `ADMIN` role and CSRF/Origin validation. A user-selected role,
  `uploaded_by`, audience, effective interval or state is ignored/rejected.
- Generic search stays disabled until a production audience is approved.
  Request-specific retrieval filters published/effective rows by exact category
  and the Express-authorized request context. Admin-only review routes may
  access draft content. There is no current tenant or department attribute; do
  not claim tenant isolation.
- Request-specific explanation uses an Express-authorized minimal context
  projection. FastAPI never queries Prisma or accepts browser-provided business
  data as proof of request access.
- The new fixed operation is `POST /internal/v1/requests/policy-context`,
  private TLS only, body `{ "requestId": "<UUID>" }`. Forward the original
  cookie, exact Origin, CSRF token, correlation ID and fixed service auth. Its
  response is only request ID/version/status, UTC `submittedAt`, type/category/
  reason, caller authorization flags and `validUntil` (at most 30 seconds); amount is
  omitted pending a separately approved retrieval need. The endpoint must
  follow the existing request-history access predicate and preserve historical
  assignment and closed-request behavior. Express alone makes the access
  decision.
- Generic search uses current UTC time and stays disabled until a production
  audience is approved. Request-specific policy `as_of` uses Express's
  `submittedAt` per the approved product baseline.
- Runtime grants are explicit per table/column. UUID keys avoid sequences;
  exact cosine retrieval uses pgvector's `cosine_distance` with a narrow runtime
  `EXECUTE` grant. The synthetic insert path also needs the exact vector
  constructor grant documented below. Additional callable functions require exact
  privileges and negative tests. Policy admin events are append-only via
  privileges and trigger, but remain separate from Express's business audit
  and are not protected from a DB superuser.
- `policy_explanation_run` persists only an actor ID, result status and UTC
  creation time. `policy_answer_evidence` links exactly one conversation run or
  explanation run to exact version/chunk IDs, chunk hash and UTC retrieval time;
  it contains no request ID, request facts, body, prompt, vector or score. No
  browser evidence-read endpoint exists. Exact retention/deletion/legal-hold
  duration is pending approval, so explanations stay disabled by default and
  limited to the synthetic audience in tests.
- Policy admin history is a dedicated append-only AI-schema record. It is not
  `AdminAuditEvent` and must not be described as tamper-resistant against a
  database superuser. AI operational run traces remain separate again.

## pgvector and migration security

The repository's Compose database remains PostgreSQL 17 Alpine on its existing
named persistent volume, without the `vector` extension. The verified
Linux/AMD64 manifest for `pgvector/pgvector:1.0.0-pg17-bookworm` is pinned in CI
and isolated disposable test environments as
`sha256:35519c3e550002c96a1365dbca74da31f128f3fa26000fd69ed86f53c414b389`.
The Compose database image is not changed because an existing-volume
backup/restore and disposable collation/index compatibility rehearsal has not
been completed. Before any future image rollout, compare recorded database and
collation versions and dependent indexes on a disposable restored copy, rebuild
affected indexes before refreshing collation metadata, verify backup/restore,
and run existing business regressions. Never reset, replace, or delete the
named volume as a test step.

The pgvector 1.0.0 control file has no `trusted` setting. PostgreSQL documents
that non-trusted extension installation ordinarily requires privileges on its
component objects and often superuser. A DBA installs `vector` into the already
provisioned `ai` schema, then checks exact `extversion` and namespace. The DBA
credential is never passed to FastAPI or Alembic. Alembic remains non-superuser,
owns only the pre-created `ai` schema, and never installs, updates, or drops
pgvector. The Phase 2 baseline checks only database identity and the existing
`ai` schema; the extension schema/version preflight exists only in the Phase 3
revision that first needs vector objects.

Compose's default `ai-migrate` one-shot service now runs only
`alembic upgrade 20261227_0002` after DB health. The separate
`ai-policy-migrate` service is available only through the
`policy-migrations` profile and is not a dependency of the AI runtime. Safe
order is: on an approved disposable target, provision runtime/migration roles,
the `ai` schema and ignored DSN files; run `docker compose run --rm ai-migrate`
for the pgvector-free Phase 2 baseline; have the DBA install and verify the
extension and exact ACL; run
`docker compose --profile policy-migrations run --rm ai-policy-migrate`; then
enable policy routes and start/recreate the AI services. Default Compose startup
can repeat only the Phase 2 baseline and cannot start the vector revision.
Alembic never installs, upgrades, or drops the extension. Failure recovery is
forward-only unless a verified compatible image/backup restore is used; do not
drop the extension or policy data as rollback.

CI uses an isolated pgvector-enabled PG17 database exactly named
`aegiscore_ai_test`. After first-operation identity guards, create non-superuser
migrator/runtime roles and schema owner. Run as migrator to Phase 2 head
`20261227_0002`; use a separately guarded CI DBA connection to install and
verify pgvector in `ai`, revoke default `PUBLIC` execution from its functions,
and grant runtime execution only on the exact vector constructor and cosine
distance functions; only the Phase 3 revision checks the extension and CI then
runs `alembic upgrade head` as migrator, followed by a
repeat. Keep the API `aegiscore_test` database and its guard separate. CI is
configured to verify fresh, repeat, prior-revision, extension-location/version,
and unchanged-public-object paths. Backup/restore and collation/index rehearsal
of an existing-volume copy remain deployment gates and have not been run.

The Phase 3 migration identity has `CONNECT`, `USAGE, CREATE` only on its owned
`ai` schema; it has no database-wide `CREATE`, superuser/role administration,
or `public` privileges. The runtime identity keeps the existing Phase 2 grants
and receives `CONNECT`, `USAGE` on `ai`, `SELECT, INSERT` on policy document,
version, processing run, chunk, embedding, answer-evidence and admin-event
tables, and `SELECT` only on embedding profiles. Column-level `UPDATE` is
limited to version status/effective/review/publish/withdraw timestamps and
processing status/attempt/lease/fencing/timestamps/safe failure code. No
sequence is used. Exact cosine retrieval invokes pgvector's
`ai.cosine_distance(ai.vector, ai.vector)`. The DBA bootstrap must revoke default
`PUBLIC` execution from extension functions in `ai` and grant runtime `EXECUTE`
only on that function and the exact `ai.vector(ai.vector, integer, boolean)`
constructor needed for vector insertion. Tests must prove insert and distance
queries work, default `PUBLIC` execution is absent, and unrelated vector
functions are denied. Configure default privileges for
`aegiscore_ai_migrator` to revoke `PUBLIC` execution on later migration-created
functions. No blanket schema-function grant is allowed; any additional
function/sequence requires an exact grant and allow/deny test. The runtime has
no `UPDATE/DELETE/TRUNCATE` on
`policy_admin_event`, no `ai.alembic_version` access, and no Prisma/business
table access. Tests must prove allowed operations work and forbidden ones fail.

The Task 3 migration implements that matrix for the pre-provisioned runtime
role named by `AI_RUNTIME_DATABASE_ROLE`; it defaults to
`aegiscore_ai_runtime` and is not created by Alembic. Its actual `UPDATE` list
includes `policy_document_version.reviewed_by` in addition to status, effective
interval, and review/publication timestamps. The disposable test fixture
supplies its own role name and verifies the grants. The DBA's exact pgvector
function ACL remains a bootstrap prerequisite; it is not granted by the
migration.

**Task 3 verification:** the non-root Linux runner passed 20 PostgreSQL 17
integration tests and 74 AI unit/evaluation tests. Ruff lint, Ruff format, and
mypy passed. The host Windows run of the broader unit/evaluation suite could
not run the existing Express-client TLS fixture because OpenSSL was unavailable;
the Linux runner executed that fixture successfully. No Compose database or
existing volume was used.

**Task 4 verification:** an isolated Linux parser suite passed 21 tests; worker
Ruff lint, Ruff format, and strict mypy passed. The AI unit/evaluation suite
passed 74 tests in a Linux container. Both AI and parser-worker images built,
Compose configuration validation passed, and a synthetic TXT spool stage,
parse, result validation, acknowledgement, and cleanup smoke passed using
temporary isolated volumes. The parser container ran non-root with no network,
read-only root, no capabilities, and no secrets. No database integration or
upload/API end-to-end behavior was tested for Task 4. Existing Compose services
and persistent volumes were not used or changed.

**Task 5 verification:** 7 focused chunking unit tests and 81 total AI
unit/evaluation tests passed. Four integration tests passed in a non-root Linux
runner against a separate PostgreSQL 17/pgvector container on an internal
Docker network. JSON inspection and an in-container filesystem check confirmed
one tmpfs mount at `/var/lib/postgresql/data`, no bind/volume mount, and no
published port. The database was exactly `aegiscore_ai_test` and temporary.
Fresh and repeat migrations reached `20261229_0004`; the tests verified
unchanged public objects, database role boundaries, chunk persistence/replay,
stale-fence atomicity, and guarded downgrade. Ruff lint, changed-file Ruff
format, mypy over 41 source files, and `git diff --check` passed. No existing
Compose database, persistent volume, or unrelated service was used or changed.
These tests do not prove the not-yet-built upload route or parser-to-chunk
orchestration.

## Required security tests

1. Upload authorization: missing/expired/revoked cookie, missing or incorrect
   CSRF/Origin, inactive account, non-admin and role removal all fail before
   source bytes or policy rows are read or mutated.
2. Forged `X-Aegis-*`, actor ID, owner, audience, request fields and document
   version cannot grant access or change published state.
3. Express request-context resolver rejects unassigned approvers and inaccessible
   requests; tests distinguish current from historical assignments and closed
   requests; timeout fails closed; only the minimal allowlisted projection is
   returned. Verify `submittedAt`/`validUntil`. Test exact service credential,
   TLS hostname/CA and rotation.
4. Parser worker has no network, DB, provider, service credentials, JWT secret,
   host mount or Docker socket. PDF, DOCX and TXT parser cases exercise
   configured input and output ceilings; container resource limits are set.
   These checks do not prove resistance to every parser exploit.
5. Parser spool tests cover fixed names, no-follow opens, traversal/symlink
   attempts, one active worker-accessible job, terminal-output cleanup before
   another job, duplicate delivery, stale result cleanup, digest/version/fence
   mismatch and crash blocking/recovery. Prompt-injection and embedded links cannot trigger
   tool, shell, SQL, URL or file access. They remain inert source text in
   synthetic test documents.
6. Retrieval filters unauthorized audience, draft, expired, withdrawn, wrong
   version/profile and wrong content hash before ranking. Cross-user/audience
   retrieval count must be zero.
7. Citation validator rejects missing, fabricated, stale, mismatched and
   unauthorized citations. Unsupported claims cannot reach the UI.
8. An explicit competing pair already present in retrieved candidates is both
   cited and marked conflicting; the response never claims top-k proves no
   other conflict exists. No precedence is synthesized and no request is
   approved/rejected. A recorded unresolved category conflict blocks analysis
   before ranking; only an Admin resolution with version precondition and
   evidence references can clear it.
9. Concurrent publish, reprocess, duplicate upload, worker crash, withdrawal and
   deletion races preserve version and idempotency invariants.
10. DB guard is first SQL and rejects non-`aegiscore_ai_test` before fixture,
    bootstrap or migration mutation. Baseline/bootstrap/head and repeat tests
    prove the migrator cannot create `ai`, another schema, or public objects;
    runtime positive/negative table, column and function-execution grants match
    the allowlist and cannot change policy source or audit history outside
    allowed transitions.
    Compose never starts vector migrations before DBA bootstrap.
11. Audit events are atomic with publication/withdrawal and UPDATE/DELETE are
    denied to runtime. Logs contain no document body, full prompt, cookie,
    credential, CSRF token or vector payload.
12. Existing request, approval, session resolver, bearer API, manual form,
    append-only business audit and prior migration regressions remain passing.

## Owner approvals and blockers

| Decision required                                                                                                                                                 | Responsible owner                                                             | Implementation gate                                          | Consequence if unresolved                                                            |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| Name the policy owner/reviewer and identify authoritative sources and conflict evidence                                                                           | Project owner names the policy owner; policy owner supplies source governance | Before accepting any non-synthetic upload                    | Synthetic implementation may proceed; real policy upload/publication stays disabled. |
| Define production audience beyond the exact request-history authorization contract; decide whether amount is needed                                               | Project/security owner and policy owner                                       | Before generic search or adding amount to context            | Generic search stays disabled and amount remains omitted.                            |
| Approve classification, privacy basis, storage encryption, evidence/source retention, deletion and legal hold; `submittedAt` is already the approved product date | Project owner; privacy/legal input as applicable                              | Before storing production policy data or answer evidence     | Production data/evidence storage stays disabled.                                     |
| Approve parser libraries/licenses and operational file/resource limits; PDF/DOCX/TXT support is the approved product profile                                      | Project/engineering owner and security reviewer                               | Before accepting real uploads                                | Synthetic parser tests may proceed; real upload remains disabled.                    |
| Approve PG17 image digest/platform, DBA bootstrap, backup/restore, collation/index checks and rollback                                                            | Project/database/platform owner and DBA                                       | Before pgvector CI/Compose rollout or existing-volume change | Isolated tests may proceed; rollout and volume change remain blocked.                |
| Select production model/provider, dimension, metric, region, data terms, fallback and enforceable budget; synthetic 8D cosine profile is approved                 | Project owner with platform/security input                                    | Before any live call or real policy processing               | Provider-free synthetic implementation only.                                         |
| Assign evaluation dataset/label ownership, locked split, and numeric release thresholds                                                                           | Project/evaluation owner; policy owner labels policy outcomes                 | Before production retrieval or quality claims                | Mechanical synthetic results only; production quality release remains blocked.       |

## Final disposition

The Phase 2 runtime and migration wiring is already merged; local DBA
provisioning and secret files are not. These documents now record the corrected
baseline, pgvector bootstrap ordering, and parser mapping/chunking dependency
before final review/publication. Synthetic parser and isolated mechanics work
can proceed only after their interface/security gates. Production policy ingestion, request-specific
explanations, live embeddings, and semantic-quality claims remain blocked until
the corresponding approvals and release gates are recorded and verified. No
review text authorizes access to real policy data or automatic decisions.

Task 10 adds CI checks for resolved Compose migration order, service topology,
and builds for the API, AI runtime, parser worker, and web images. No local
Compose service was started: the ignored AI runtime/migration DSN files are
absent, and the existing persistent PostgreSQL volume was deliberately left
untouched. Backup/restore and collation/index rehearsal against a disposable
copy of that volume remain deployment gates; CI's fresh synthetic database is
not evidence that the existing volume is compatible.

**Task 10 verification status:** both default and opt-in-profile Compose config
checks passed, as did the topology script and its Ruff, format, and strict-mypy
checks. All five application image targets built under a unique temporary
Compose project name; this created images only and did not start or alter
containers or volumes. The workflow's full GitHub Actions result is pending a
PR run. No local database runtime, backup/restore rehearsal, or existing-volume
collation/index check was performed; the required ignored DSN files and
approved disposable volume copy are unavailable.

Task 9 adds a versioned, synthetic-only development corpus and a disjoint
locked corpus. Its six-case PostgreSQL retrieval result is recorded in the
evaluation report and demonstrates only deterministic filtering, expected
version selection, exact citations and no-evidence behavior for those fixtures.
Dataset governance, numeric production release thresholds, real-policy quality,
and production latency remain unapproved and unverified. No Task 9 result
changes the production-data or provider disposition above.
