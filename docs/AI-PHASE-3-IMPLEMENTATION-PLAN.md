# AegisCore AI Phase 3 Implementation Plan

## Scope and prerequisites

Implement the Phase 3 architecture in
[`AI-PHASE-3-ARCHITECTURE.md`](AI-PHASE-3-ARCHITECTURE.md). Keep the deterministic
stub and synthetic-only corpus throughout this phase. No live LLM or embedding
provider, production policy source, OCR, Risk Agent, Audit Agent, automatic
approval/rejection, or public-schema business-table change is included.

**Pre-existing blocker before database-backed Phase 3 work:** FastAPI's Phase 2
repository factory requires `AI_DATABASE_URL`, but the current Compose AI service
and `apps/ai-service/.env.example` do not configure it. Resolve this as a
separate, owner-approved Phase 2 runtime correction with a least-privilege AI
role. Do not make Phase 3 migrations or routes depend on the API/Prisma
credential. Phase 3 planning does not change that implementation.

Implementation order follows the dependencies below. Tasks 1 and 2 decisions
must be accepted before code. Parser isolation and schema/CI work can then
proceed in parallel. A task has its own commit; do not combine a failed task
with its dependents.

## Task 1 — Policy governance, scope and API contracts

**Goal:** Lock source ownership, audience, lifecycle, citation, retention and
administrator contracts before accepting any document.

**Expected files/modules:** `docs/policy-governance.md` or equivalent decision
record; API contract types under `apps/ai-service/app/policies/`; test fixture
label schema. No core Prisma schema changes.

**Dependencies:** Project owner and designated policy owner decisions; separate
Phase 2 `AI_DATABASE_URL` prerequisite identified above.

**Implementation details:** Define accepted PDF/text profile, upload limits,
policy owner/reviewer, audience model, effective date and conflict rules,
publication/withdrawal authority, source-of-truth hierarchy, review and
correction process, retention/deletion/legal hold, synthetic-only flag, citation
response, and which request roles may see published text. The repository has no
tenant/department attributes; do not imply that role filters provide tenant
isolation. Approver explanations require a fixed Express request-context
authorization contract.

**Security requirements:** No upload, search, or document parse starts until an
admin role, document audience, and data handling contract is explicit. No real
documents in dev, tests, fixtures, or CI.

**Acceptance criteria:** Typed route/payload examples distinguish document,
immutable version, processing state, audience, publication interval, and
citation. Owner decisions and unapproved settings are explicit. A forged or
browser-selected actor/scope cannot change authorization.

**Required tests:** Schema validation for size/media/audience/date/version
fields; API contract tests for role-specific routes and unknown fields.

**Suggested commit:** `docs(ai): define Phase 3 policy governance contracts`

## Task 2 — PostgreSQL/pgvector deployment and migration safety baseline

**Goal:** Make PostgreSQL 17 pgvector available in disposable CI and local
development while preserving the existing persistent data volume and
non-superuser AI migration/runtime roles.

**Expected files/modules:** `docker-compose.yml`, `.github/workflows/ci.yml`,
AI database provisioning/runbook docs, `apps/ai-service/alembic/` migration
preflight tests, disposable migration test harness.

**Dependencies:** Task 1; full image digest and rollout approval from project/
platform owner; resolve the separate Phase 2 runtime DSN/role blocker before
running app migrations.

**Implementation details:** Candidate image is
`pgvector/pgvector:1.0.0-pg17-bookworm`; record the verified full OCI digest,
platform, extension version and base PG minor before implementation. Test same
PostgreSQL major 17 image conversion on a disposable copy and backup/restore.
Fresh CI databases follow guarded Alembic baseline -> privileged one-time
extension bootstrap into `ai` -> Alembic vector migration. The extension
bootstrap is a deployment/DBA operation because pgvector is not marked trusted;
Alembic must only verify it, never install/upgrade/drop it. Keep PostgreSQL 17
and the existing named Compose volume; never `down -v`, reset, or recreate a
database to test an upgrade.

**Security requirements:** Preserve the first raw SQL identity guard for every
AI integration/migration connection (`aegiscore_ai_test`). Use separate DBA,
migration, and restricted runtime identities. Migration role has AI-schema DDL
only and no superuser or public business access. Runtime role gets only required
AI CRUD/execute privileges; no database create, public table access, extension
ownership, provider secret, or Prisma credential.

**Acceptance criteria:** CI pin includes the reviewed full image digest; exact
PostgreSQL and `vector` versions are asserted. Fresh and repeat migration,
prior-revision upgrade, dump/restore, and public-object inventory all pass on
disposable databases. Wrong database name fails before setup SQL. Existing
Compose volume ID is unchanged in rollout rehearsal.

**Required tests:** Database identity guard; privileged bootstrap install and
schema/version check; migration role cannot install extension or access public
tables; runtime role cannot DDL or access `ai.alembic_version`; pgvector query
smoke test; fresh/repeat/upgrade/restore integration tests.

**Suggested commit:** `build(db): add pinned PostgreSQL 17 pgvector test baseline`

## Task 3 — Policy domain, persistence and lifecycle migrations

**Goal:** Add owner-controlled policy versions, processing state, chunks,
embedding-profile metadata, evidence references and append-only policy admin
history under `ai`.

**Expected files/modules:** `apps/ai-service/alembic/versions/` new revision;
`apps/ai-service/app/policies/models.py`, repository/service modules and
`app/db/` grants; `tests/unit/` and `tests/integration/` migration/repository
tests.

**Dependencies:** Tasks 1–2 and verified Phase 2 runtime-role provisioning.

**Implementation details:** Encode immutable source versions and hashes,
publication/effective interval, parser and chunker versions, idempotent
processing keys/leases, stable chunk IDs, model-profile metadata and exact
embedding provenance. Store only a vector after exact extension/profile
preflight. Start with exact distance scans; defer HNSW until an approved profile
and measured corpus size justify a profile-specific index. Add a separate
append-only `ai.policy_admin_event`; do not overload role-specific Prisma
`AdminAuditEvent` or AI run audit.

**Security requirements:** AI schema only; no Prisma/public writes. Protect
immutable content with constraints/triggers and conditional state changes.
Published and effective-date filtering is server-side. Every admin audit event
uses Express-resolved actor ID and contains metadata/hash, not document text.

**Acceptance criteria:** Legal version transitions and unique constraints are
database-enforced; published source/chunks cannot be edited; overlap check is
serialized; withdrawn versions disappear from new retrieval but remain
traceable; no operation can transition or query outside its authorized scope.

**Required tests:** Migration object inventory; transition allow/deny matrix;
two concurrent publish attempts; idempotent version/run creation; immutable
content update rejection; runtime/migration privilege checks; retention-safe
withdrawal and citation lookup.

**Suggested commit:** `feat(ai): persist versioned policy documents and evidence`

## Task 4 — Restricted PDF and text parser worker

**Goal:** Extract bounded text and source page metadata without exposing app or
database credentials to hostile document parsers.

**Expected files/modules:** `apps/ai-service/parser-worker/` isolated image and
entrypoint; bounded task/result schemas under `app/policies/parser.py`;
Compose worker service and spool mounts; parser unit/security tests.

**Dependencies:** Task 1 file contract. Can be implemented in parallel with
Tasks 2–3 after the parser input/output schema is approved.

**Implementation details:** Accept only PDF and UTF-8 text. Use fixed local
parsers; no OCR, external fetch, embedded file extraction, script execution,
shell arguments from content, or generic converter plugin. Run a non-root,
read-only container with no network, no DB/provider/service secrets, bounded
tmpfs, CPU/memory/pids/time, read-only input spool, write-only result spool and
fixed worker concurrency. Validate source digest and strict result JSON in
FastAPI.

**Security requirements:** MIME is not trusted; verify signature and decoder.
Set configurable but conservative byte, page, decompression, text/output and
wall-clock ceilings. Reject encrypted/unsupported PDFs, malformed inputs, and
oversized results. Do not log raw document text or upload bytes.

**Acceptance criteria:** The worker cannot reach network, database, Express,
provider, host files or Docker socket. A malicious PDF cannot exceed declared
resource limits or produce executable HTML/commands. Output preserves page and
section evidence boundaries and is accepted only for its exact digest/version.

**Required tests:** Synthetic valid PDF/TXT; invalid magic/MIME mismatch;
encrypted, malformed, oversized, decompression-bomb-like and hostile-link/PDF
cases; worker network denial and secret absence; timeout/crash/duplicate-task
recovery; output schema/hash mismatch.

**Suggested commit:** `feat(ai): isolate policy document parsing`

## Task 5 — Admin policy APIs, replay and audit workflow

**Goal:** Let only current administrators create, inspect, publish and withdraw
policy versions through a narrow, replay-safe API.

**Expected files/modules:** `apps/ai-service/app/policies/api_models.py`, router
and service; `app/main.py`; `app/auth/express_client.py` only for a fixed
request-context operation if needed; Express `session-resolver.ts` for the
fixed request-context authorization operation; corresponding API/AI tests.

**Dependencies:** Tasks 1, 3, and 4. The Express request-context operation must
be specified before approver-specific RAG; policy admin CRUD itself only needs
the existing fresh session resolver's current `ADMIN` role.

**Implementation details:** Require a client request ID for upload and
publication mutations; bind replay fingerprints to exact version/hash/operation.
Use expected-version/ETag for state changes. Reject caller-supplied actor,
owner, audience, parser state, content hash, and effective status. Stream upload
to quarantine without loading unbounded bodies into memory. Write `policy_admin_event`
in the same DB transaction as publish/withdraw status.

**Security requirements:** Re-resolve cookie/Origin/CSRF for every mutation;
require active `ADMIN` from Express on each call. Admin role revocation takes
effect on the next request. Use no-store, sanitized errors, fixed route set,
rate limits and log redaction. Ordinary roles never see draft/failed/unpublished
text.

**Acceptance criteria:** Same operation/client ID/payload replays one result;
same ID/different payload is conflict; parallel publishes cannot overlap; exact
actor and version appear in append-only audit; no draft data is returned to a
non-admin; no browser-provided scope can broaden visibility.

**Required tests:** Missing/expired/revoked session, invalid CSRF/Origin,
non-admin, forged identity/scope, role removed between upload and publish,
replay/mismatch/concurrency, audit atomicity, cross-user/admin data access.

**Suggested commit:** `feat(ai): add audited admin policy lifecycle API`

## Task 6 — Deterministic section parsing, chunking and ingestion idempotency

**Goal:** Turn approved parser output into stable, reviewable, source-linked
chunks and processing records.

**Expected files/modules:** `apps/ai-service/app/policies/chunking.py`,
repository methods, parser integration tests, policy version review response
models.

**Dependencies:** Tasks 3–5.

**Implementation details:** Normalize line endings and Unicode with a versioned
normalizer. Preserve source page and heading paths; split only at safe section
and bounded size boundaries. Persist chunker version, source text hash, ordinal,
page range and section path. Key processing by immutable source/version and
parser/normalizer/chunker revision; duplicate jobs return prior result. Empty or
unmapped text cannot be published.

**Security requirements:** Bound bytes, characters/tokens, number of chunks,
metadata depth and total database writes. Do not turn document links, macros,
HTML, or extracted instructions into executable actions. Ensure prompt-injection
text remains labelled untrusted and attached to exact evidence offsets.

**Acceptance criteria:** Reprocessing the same source and tool versions yields
the same ordered chunk hashes and citations. New parser/chunker version creates
a new processing result rather than mutating a published version. Every chunk
maps to a version, page/section and source hash.

**Required tests:** Deterministic output, boundary cases, duplicate/restart,
page/heading preservation, normalization, Unicode and oversized corpus, empty
text rejection, cross-version isolation.

**Suggested commit:** `feat(ai): add reproducible policy chunking`

## Task 7 — Embedding interface and filtered pgvector retrieval

**Goal:** Implement provider-independent embedding/retrieval mechanics using
synthetic vectors only and enforce policy access filters before ranking.

**Expected files/modules:** `apps/ai-service/app/policies/embeddings.py`,
`retrieval.py`, profile schemas, repository SQL, tests/evaluation fixtures.

**Dependencies:** Tasks 1–3 and 6. A real embedding model, dimension, metric,
region and data-processing contract are not approved and remain disabled.

**Implementation details:** Define an `EmbeddingProvider` protocol and a
deterministic test-only stub with clearly non-semantic synthetic vectors. Track
immutable profile/version/dimension/metric and chunk content hash. Query only
rows whose model profile matches and whose policy is currently published,
effective and audience-authorized; apply these predicates in SQL before scoring.
Use pgvector exact distance scan for the bounded synthetic corpus. Keep
top-k/context limits fixed and server-configured. Do not introduce an external
embedding call or provider fallback.

**Security requirements:** Validate vector dimensions, finiteness, profile and
content hash. Filter access before returning candidates or evidence IDs. Never
accept scope, profile, distance metric, or limit from the browser without a
strict allowlist and server cap. Runtime role cannot read non-AI tables.

**Acceptance criteria:** Wrong profile/dimension/hash fails closed; no
unpublished, expired, withdrawn or unauthorized chunk is returned; synthetic
vector ordering is deterministic. Tests make no semantic-quality claim. No
HNSW index is added until a separate measured optimization decision.

**Required tests:** Exact query/profile and dimensions; stale embedding hash;
withdrawal/effective-time filters; audience boundaries; zero unauthorized
retrieval; top-k and context caps; no public-schema access.

**Suggested commit:** `feat(ai): add policy embeddings and scoped pgvector search`

## Task 8 — Evidence-grounded explanation contract and approver UI

**Goal:** Present concise policy evidence and conflicts without replacing human
approval or trusting browser request data.

**Expected files/modules:** AI explanation schemas/validator/router in
`apps/ai-service/app/policies/`; fixed Express request-context resolver and
tests; UI under `apps/web/src/features/policy/` and request/approval detail
components; `apps/web/src/services/ai.ts`.

**Dependencies:** Tasks 5 and 7; approved explanation audience/citation policy.

**Implementation details:** For request-specific explanations, require
`requestId`, resolve it through a fixed Express internal operation with the
original authenticated cookie/Origin/CSRF and service identity, and check
owner/current assigned approver/admin access in Express. Return only request
type/category/reason and other explicitly approved minimum fields. No
AI-service Prisma access. The Phase 3 stub returns deterministic extractive
claims or insufficient/conflicting evidence with exact citations. UI cites
document/version/section/pages and labels explanation advisory.

**Security requirements:** Validate every claim against exact retrieved chunks;
each claim has one or more authorized citations. If none or conflict, say so.
Do not provide chain-of-thought, model prompt, broad full-text export, approval
recommendation, or decision action. Escaping only; no rendered document HTML.

**Acceptance criteria:** A citation resolves to immutable version/hash/page/
section. Browser cannot forge request details to retrieve a private scope.
Request visibility is rechecked by Express. Withdrawal is reflected in later
searches. Existing approval and manual request controls remain unchanged.

**Required tests:** Requester/assigned-approver/admin visibility; unauthorized
request ID; stale/closed request; resolver failure; missing, stale or mismatched
citations; prompt injection; conflicting policies; no-evidence fallback; UI
read-only behavior, accessible citations and existing workflow regression.

**Suggested commit:** `feat(web): show cited policy explanations to approvers`

## Task 9 — Synthetic evaluation and security regression suite

**Goal:** Measure mechanics and safety with versioned synthetic policy sources
and questions without claiming unrun quality results.

**Expected files/modules:** `apps/ai-service/tests/evaluation/`,
`tests/fixtures/policy-v1/`, security/integration suites, evaluation and
retention release docs.

**Dependencies:** Tasks 1, 3–8; synthetic labels can be drafted after Task 1.

**Implementation details:** Use distinct development and locked synthetic
corpora. Label retrieval relevance, source spans, no-evidence behavior,
contradictions, effective version, scope, prompt-injection handling and expected
citation IDs. Record content hash, label version and code commit. Numeric
quality/latency/cost thresholds remain explicitly pending owner approval; do not
claim passing quality without running an approved corpus.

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

**Suggested commit:** `test(ai): add synthetic policy retrieval safety gates`

## Task 10 — Compose, CI and release verification

**Goal:** Integrate the parser boundary and pgvector test image while preserving
all existing API, AI, web, auth, request, approval and audit behavior.

**Expected files/modules:** `.github/workflows/ci.yml`, `docker-compose.yml`,
AI/parser Dockerfiles, `.env.docker.example` or AI env example, DB/backup runbook,
smoke and migration tests.

**Dependencies:** Tasks 2–9; Phase 2 runtime DSN and least-privilege role
correction already completed; all owner release decisions resolved for the
features enabled in this task.

**Implementation details:** CI uses PostgreSQL 17 plus exact pgvector tag and
full digest, `aegiscore_ai_test`, a first-operation guard and separate role
checks. Keep existing API DB CI service/test guard. Parser container has no
network and no secrets. FastAPI remains private; Nginx remains the only public
web entry. Add readiness only for actual required service edges. In local
rollout, snapshot and restore-test the current named volume before replacing the
PostgreSQL image; keep the volume ID and database data intact.

**Security requirements:** No CI production credential/provider key. Verify
secret mounts, extension/bootstrap identity, network membership, port
publication, log redaction and no direct FastAPI host access. Never use
`docker compose down -v` or destructive migration on the development database.

**Acceptance criteria:** Full branch CI passes. Compose config and parser image
build succeed. Fresh/repeat/prior-version/restore migration tests pass. Existing
database volume is not reset or deleted. API/web and all prior tests pass;
policy AI remains synthetic-only and no external provider traffic occurs.

**Required tests:** CI AI/API/web jobs; pgvector extension and migration suite;
parser isolation/network denial; Docker topology/health; audit and security
tests; dependency/audit and redacted secret scan; `git diff --check`.

**Suggested commit:** `ci(ai): verify policy retrieval and database safety`

## Dependency order and parallel work

```text
Preflight: separately resolve Phase 2 AI_DATABASE_URL / runtime role gap
                         |
Task 1 governance/contracts + Task 2 pgvector/DB test baseline
              |                       |
              +----> Task 3 schema <---+
Task 1 ----> Task 4 isolated parser (can run in parallel with Task 3)
Task 3 + Task 4 ----> Task 5 admin lifecycle API
Task 3 + Task 4 + Task 5 ----> Task 6 deterministic chunking
Task 6 + approved profile contract ----> Task 7 embedding/retrieval stub
Task 5 + Task 7 + Express request-context op ----> Task 8 citations/UI
Task 1 then Tasks 3–8 ----> Task 9 evaluation/security (tests grow per task)
Tasks 2–9 ----> Task 10 release and full regression verification
```

Tasks 3 and 4 are the primary independent implementation tracks after the
governance and database image decisions. Task 8 must wait for the Express
request-context authorization contract. Task 7 can test vector mechanics with a
stub before a model is selected, but real embeddings, production policy
ingestion, and semantic-quality release cannot proceed without provider/model,
dimension, region, privacy, budget and evaluation approval.

## Release gates

1. The pre-existing Phase 2 AI runtime DSN and role provisioning gap is resolved
   separately and verified with a database-backed conversation operation.
2. Policy owner, audience, source precedence, review/publication, retention,
   deletion and legal-hold rules are approved before any non-synthetic upload.
3. Full pgvector image digest and extension version are pinned. Privileged
   bootstrap is separate from Alembic/runtime identities. Fresh, repeated,
   upgrade and restore rehearsal pass on disposable databases.
4. Parser isolation, limits, prompt-injection handling and no-network/secret
   absence are tested before enabling uploads.
5. All retrieval is prefiltered by authorized audience, publication state and
   effective time; no unsupported explanation claim has zero tolerance.
6. A real provider remains disabled until provider/model/dimension, region,
   data processing terms, training/retention, fallback, budget enforcement and
   owner-approved numeric evaluation gates are documented.
7. Human approvers retain decisions. Existing Express submission, roles,
   authorization, append-only audit and request workflows remain authoritative.
