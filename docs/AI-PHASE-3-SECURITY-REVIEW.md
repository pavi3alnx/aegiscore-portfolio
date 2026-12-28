# AegisCore AI Phase 3 Security Review

## Scope and disposition

This review covers the proposed policy-document ingestion, pgvector retrieval,
and evidence explanation design in
[`AI-PHASE-3-ARCHITECTURE.md`](AI-PHASE-3-ARCHITECTURE.md). It is based on
repository source at `main` commit `0c29dd7`; it does not claim that policy
features exist. No implementation or live provider is approved by this document.

**Disposition:** The synthetic-only design can proceed to implementation after
the Phase 2 database runtime wiring gap and Task 1 owner decisions are resolved.
Production policy ingestion and external model/embedding use are blocked until
all data, governance, provider, retention and evaluation approvals below are
recorded. No Phase 3 release may make approval or rejection decisions.

## Existing controls and material baseline gap

The current Express resolver validates service identity, TLS transport, the
browser cookie, exact Origin/CSRF through `auth.authenticate`, active user,
revocation and current roles. FastAPI uses the resolver and a dedicated AI
repository. Nginx proxies fixed `/ai/v1/` paths and is not connected to the
private Express resolver network. PostgreSQL is version 17 and the AI test suite
checks `aegiscore_ai_test` before setup SQL.

The actual Compose AI service does not set `AI_DATABASE_URL`, although
`apps/ai-service/app/main.py` requires it when a persisted route obtains its
repository. `apps/ai-service/.env.example` also omits it. Existing health checks
do not establish that database-backed Phase 2 operations work. This is a
**high-priority prerequisite** to Phase 3 database functionality. Resolve it in
a separate Phase 2 correction with a least-privilege AI role; do not mask it by
using Prisma credentials or the development database.

The current AI integration fixture grants its migrator `CREATE` on the whole
`aegiscore_ai_test` database. That is broader than the intended schema boundary.
The Phase 3 role design must pre-provision `ai` under a controlled bootstrap,
make the migrator its owner with schema-local DDL only, and remove
database-level `CREATE`. Test Alembic's existing `CREATE SCHEMA IF NOT EXISTS`
preflight under those grants. This review does not claim that the current
migrator grants are already schema-only.

The current AI resolver returns current roles but does not authorize a specific
request assignment. Request-specific policy explanations therefore need a new
fixed Express request-context operation that rechecks current request
visibility. The endpoint does not currently exist. Do not trust request fields
or `requesterId` supplied by the browser.

## Threats and mitigations

| Severity | Threat                                                                                                 | Required mitigation and verification                                                                                                                                                                                                                                                                          |
| -------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| High     | Malicious or malformed PDF exhausts CPU/memory/disk or attacks parser dependencies                     | Separate non-root no-network worker; read-only root; bounded input/output spool, bytes/pages/decompression, CPU, memory, PIDs and time; strict PDF/TXT allowlist; fail closed. Test malformed/encrypted/oversized/decompression-heavy files and worker crash.                                                 |
| High     | Prompt injection in policy text makes a model disclose data, call tools or misstate policy             | Treat extracted content as untrusted quoted evidence; no shell, arbitrary HTTP, SQL, URL fetch or model-selected tools; narrow typed input/output; evidence validator; synthetic injection tests. Prompts are not a security control.                                                                         |
| High     | User retrieves unpublished or restricted policy text through query filters or vector ranking           | Express-derived current identity/role; server-controlled audience; SQL filters for published/effective/authorized versions before ranking; admin-only draft reads. Zero-tolerance cross-scope tests, including forged scope and IDs.                                                                          |
| High     | Approver forges request fields/ID and receives data or an explanation for a request they cannot access | Require fixed internal Express request-context resolution using the original cookie, Origin and CSRF plus service credential/TLS. Express checks owner/current assigned approver/admin visibility and returns only an allowlisted projection. Endpoint is future work; no claims that it exists.              |
| High     | An unsupported explanation or citation causes an approval to rely on fabricated policy                 | Every claim must cite exact retrieved chunk, document version/hash, section and page range; deterministic validation; explicit insufficient/conflicting state; no answer from missing evidence. Human approval remains in Express. Zero tolerance for ungrounded accepted claims.                             |
| High     | pgvector extension installation gives Alembic or runtime superuser                                     | Pin/test the image; privileged DBA bootstrap only; Alembic verifies installed extension/schema/version and never creates, upgrades or drops it; runtime has no extension ownership or public business access. Negative privilege tests are release gates.                                                     |
| Medium   | Stale or mismatched embeddings are used after a policy edit/reprocess                                  | Immutable policy versions/chunks; embed source hash, profile/model version, dimensions and metric; query only matching version/profile/hash. New text or embedding profile creates new rows and processing identity. Test stale-hash/profile rejection.                                                       |
| Medium   | Effective-date overlap or version race returns the wrong rule                                          | Lock logical document during publication; validate non-overlapping intervals; filter `effective_from <= as_of < effective_until` before scoring; version-specific citation. Test concurrent publish, scheduled effective dates, withdrawal and old-version citation.                                          |
| Medium   | Repeated upload/retry duplicates documents, chunks or embeddings                                       | Unique idempotency key/fingerprint and processing key over source hash plus parser/chunker/profile versions; lease/fencing and unique constraints; retries reuse exact source/version. Test duplicate and crash/recovery races.                                                                               |
| Medium   | Document withdrawal or deletion removes evidence needed to explain prior answers                       | Withdraw from new retrieval immediately; retain immutable history and citation metadata under an owner-approved period; conditional deletion and legal-hold process. Retention duration remains pending approval.                                                                                             |
| Medium   | Shared PostgreSQL role exposes business tables or private policy versions                              | Separate migration/runtime/DBA identities; role grants restricted to `ai`; runtime service methods own every read; no `public` table grant or Prisma access; exact first-operation test DB guard. Inventory grants and attempt cross-schema reads in integration tests.                                       |
| Medium   | Policy administration is not accountable or audit log can be rewritten                                 | Append-only `ai.policy_admin_event` in the same transaction as publication/withdrawal, actor from Express context, source hash and version IDs; DB trigger/grants deny update/delete. Keep separate from AI run telemetry and existing role-only `AdminAuditEvent`. Test event atomicity and mutation denial. |
| Medium   | Existing persistent PostgreSQL volume is damaged by changing image or migrations                       | Stay on PG17; exact image digest; backup and restore rehearsal; test upgrade against disposable copy; inspect `PGDATA`, volume identity and extension inventory. Never reset, drop or recreate the Compose data volume.                                                                                       |
| Low      | Search reveals document existence, parser errors or secret contents in logs                            | Generic user errors; bounded, role-appropriate metadata; redact cookies, CSRF, credentials, full documents, prompts and vectors; audit only hashes/IDs. Inspect app, proxy and worker logs with synthetic secret markers.                                                                                     |

## Data and access controls

- All policy documents, versions, chunks, embeddings, processing records and
  evidence references live in `ai`. No new Prisma business model or `public`
  write is justified for Phase 3.
- Admin upload, review, publish and withdraw require a fresh Express-resolved
  active `ADMIN` role and CSRF/Origin validation. A user-selected role,
  `uploaded_by`, audience, effective interval or state is ignored/rejected.
- Ordinary policy retrieval returns only currently published, effective,
  server-authorized audience rows. Admin-only review routes may access draft
  content. There is no current tenant or department attribute; do not claim
  tenant isolation. If narrower policy scope is required, implementation waits
  for an authoritative Express identity/access model.
- Request-specific explanation uses an Express-authorized minimal context
  projection. FastAPI never queries Prisma or accepts browser-provided business
  data as proof of request access.
- Policy admin history is a dedicated append-only AI-schema record. It is not
  `AdminAuditEvent` and must not be described as tamper-resistant against a
  database superuser. AI operational run traces remain separate again.

## pgvector and migration security

The repository currently runs PostgreSQL 17 Alpine with a named persistent
volume and no `vector` extension. Upstream documents pgvector support for
PostgreSQL 15+ and publishes a `1.0.0-pg17-bookworm` image tag. Pin the full
reviewed OCI digest in Compose and CI. The image base changes from Alpine to
Bookworm even though the server major remains 17, so require a disposable-copy
upgrade and backup/restore rehearsal before using the existing volume.

Upstream pgvector 1.0.0's control file does not mark the extension trusted.
PostgreSQL's extension rules require elevated privileges for a non-trusted
extension. A deployment DBA installs the extension in the protected `ai`
schema after the schema exists. Pre-provision `ai` under a controlled bootstrap
and give the non-superuser Alembic role schema-local DDL only; it then creates
policy tables and checks the approved extension version/location, but cannot
install, update or drop the extension. The application runtime has only the
minimum `ai` grants. Tests must prove each role cannot exceed its purpose.

The AI integration fixture and Alembic path must keep `SELECT current_database()`
as their first SQL operation. Only exact `aegiscore_ai_test` is accepted. CI
uses a disposable pgvector-enabled PostgreSQL 17 service; upgrade tests operate
on disposable database copies, never the development volume. Fresh, repeat,
prior-revision and restore paths are separately tested.

## Required security tests

1. Upload authorization: missing/expired/revoked cookie, missing or incorrect
   CSRF/Origin, inactive account, non-admin and role removal all fail before
   source bytes or policy rows are read or mutated.
2. Forged `X-Aegis-*`, actor ID, owner, audience, request fields and document
   version cannot grant access or change published state.
3. Express request-context resolver rejects unassigned approvers and inaccessible
   requests; timeout fails closed; only the minimal allowlisted projection is
   returned. Test exact service credential, TLS hostname/CA and rotation.
4. Parser worker has no network, DB, provider, service credentials, JWT secret,
   host mount or Docker socket. Hostile PDFs cannot escape resource ceilings.
5. Prompt-injection and embedded links cannot trigger tool, shell, SQL, URL or
   file access. They remain inert source text in synthetic test documents.
6. Retrieval filters unauthorized audience, draft, expired, withdrawn, wrong
   version/profile and wrong content hash before ranking. Cross-user/audience
   retrieval count must be zero.
7. Citation validator rejects missing, fabricated, stale, mismatched and
   unauthorized citations. Unsupported claims cannot reach the UI.
8. Conflicting policy passages are both cited and marked conflicting; the
   system does not synthesize precedence or approve/reject a request.
9. Concurrent publish, reprocess, duplicate upload, worker crash, withdrawal and
   deletion races preserve version and idempotency invariants.
10. DB guard rejects non-`aegiscore_ai_test` before fixture mutation; migration
    and runtime roles cannot read/write `public`; runtime cannot alter policy
    source or audit history outside allowed transitions.
11. Audit events are atomic with publication/withdrawal and UPDATE/DELETE are
    denied to runtime. Logs contain no document body, full prompt, cookie,
    credential, CSRF token or vector payload.
12. Existing request, approval, session resolver, bearer API, manual form,
    append-only business audit and prior migration regressions remain passing.

## Owner approvals and blockers

| Decision                                                                                                               | Owner                                                     | Gate                                                        |
| ---------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- | ----------------------------------------------------------- |
| Resolve missing Phase 2 `AI_DATABASE_URL` and provision restricted AI runtime identity                                 | Project/API/database owner                                | Before any Phase 3 database-backed operation                |
| Name policy owner; approve source authority, review, publication, effective date, conflict and withdrawal rules        | Project/product owner and policy owner                    | Before non-synthetic upload                                 |
| Approve audience/access model and whether all current roles may read published global policies                         | Project/security owner                                    | Before policy text is searchable                            |
| Approve document classification, PII/legal basis, storage encryption, original-file retention, deletion and legal hold | Project owner; privacy/legal advice as applicable         | Before production policy data is ingested                   |
| Approve parser library/license and upload/page/decompression ceilings                                                  | Project/engineering owner; security reviewer              | Before parser worker is exposed                             |
| Approve exact PG17 image digest, extension version, bootstrap owner and backup/restore procedure                       | Project/database/platform owner                           | Before pgvector migration or Compose DB image change        |
| Approve embedding model/provider, dimension, metric, region, terms, training/retention and budget                      | Project owner, with platform/security input as applicable | Before live embeddings or production ingestion              |
| Approve evaluation corpus, labels, locked split, citation/retrieval gates and sample coverage                          | Policy owner/evaluation owner                             | Before production policy retrieval                          |
| Approve numeric retrieval relevance, citation correctness, latency and cost thresholds                                 | Project/policy/evaluation owners                          | Before release claims; no thresholds are asserted as passed |

## Final disposition

Proceed with implementation planning only after recording the Task 1 decisions.
Synthetic parser, lifecycle, migration, retrieval-mechanics and citation tests
can be built without external credentials. The Phase 2 runtime database URL/role
gap must be resolved separately first. Production policy ingestion, live
embeddings, generated explanations, and any semantic-quality claim remain
blocked until provider, privacy, governance, pgvector rollout and evaluation
gates are approved and verified.
