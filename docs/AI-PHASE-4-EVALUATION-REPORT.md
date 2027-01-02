# AegisCore AI Phase 4 Synthetic Evaluation Report

## Scope

This report records the synthetic deterministic rule and security verification
performed for Phase 4 Tasks 7–10. It is not a production accuracy assessment,
fraud-detection claim, policy approval, or evidence that these rules are
appropriate for real requests. No production policy documents or user data were
used. No live model or external provider was enabled.

## Dataset

The locked dataset is `phase4-deterministic-risk-v1` at
`apps/ai-service/tests/fixtures/risk-v1/locked-evaluation.json`. It is marked
`synthetic_only: true` and is owned by the AegisCore project owner. Its four
cases cover a relative expense outlier, a repeated access-request pattern, a
policy-source conflict, and insufficient evidence. Expected finding codes,
risk levels, and evidence status are checked against the actual deterministic
rule functions and scorer.

## Measured result

All four locked cases matched their expected findings, advisory level, and
evidence status. Repeated evaluation produced the same finding set and score.
Every emitted finding had an evidence reference and execution ID. Unsupported
inputs produced an explicit insufficient-evidence status; the UI hides the
nominal `LOW` score in that state.

These are deterministic mechanics checks, not statistical quality metrics.
The data is too small to estimate false-positive rates, operational usefulness,
or generalization. Risk weights, level boundaries, currency semantics,
historical scope and production release thresholds remain owner-approval gates.

## Security and regression verification

- FastAPI request-context contract tests cover authenticated session resolution,
  revoked session rejection, empty-body enforcement, and discarding a result
  when the Express-authorized request context changes.
- Express internal resolver integration tests cover current-assigned-approver
  authorization, requester and unrelated-approver denial before history access,
  rejection of caller-supplied identity/scope fields, current roles, session
  revocation, exact Origin/CSRF, and credential redaction.
- Existing Phase 3 policy tests cover exact citation validation, restricted
  audience and category/effective-time filtering, conflict evidence, and
  insufficient evidence. Phase 4 policy rule tests reject unstructured prose
  and non-authoritative citations.
- PostgreSQL integration tests exercise duplicate running claims, completed
  replay, failed-attempt retry, immutable findings/evidence, and scoped runtime
  privileges.
- The approver UI tests cover manual invocation, current-approver visibility,
  requester invisibility, evidence rendering, and the insufficient-evidence
  state. The panel does not invoke or change the approval controls.

## Verification run

- AI unit, evaluation, and PostgreSQL integration suites: **170 passed**, with
  9 Alembic configuration deprecation warnings, in the non-root Linux runner.
- API internal session/risk-context integration suite: **17 passed** against a
  fresh disposable PostgreSQL 17 database named `aegiscore_test`.
- API TypeScript typecheck: passed.
- API Prettier formatting check: passed.
- Web test suite: **55 passed**.
- Web TypeScript typecheck: passed.
- Web Prettier formatting check: passed.
- Full AI Ruff lint: passed.
- Full AI Ruff format check: passed (84 files).
- Strict mypy across the complete AI source and test tree: passed (70 files).
- Docker Compose default and opt-in topology checks: passed.
- `git diff --check`: passed.

The AI integration database was `aegiscore_ai_test` on the locally pinned
PostgreSQL 17.12/pgvector image. The API integration database was a separate
`aegiscore_test` on PostgreSQL 17. Both were attached to uniquely labelled,
internal-only Docker networks with exactly one tmpfs mount at
`/var/lib/postgresql/data`, no overlapping persistent mount, and no host port
binding. The test resources were removed after label verification. Existing
Compose containers, volumes, development databases, and PostgreSQL 18 were not
used or changed.

## Task 10 admission and release checks

Risk analysis now has configurable per-user hourly, global hourly, and
per-user concurrent-run limits. The FastAPI route checks admission before
policy retrieval, and the repository repeats the check atomically before a new
execution claim. Existing in-progress requests return the safe conflict
response; completed request/version executions proceed to exact input-hash
replay validation without being blocked by the hourly ceiling. The feature
remains disabled by default. Compose exposes local synthetic defaults, and CI
labels existing unit, evaluation, migration, and security coverage without
duplicating unrelated jobs.

Task 10 verification in the isolated PostgreSQL 17 environment:

- Fresh Alembic upgrade and repeat upgrade: passed; database remained at
  revision `20270102_0010`.
- All rate-limit migration indexes: present after fresh and repeat upgrades.
- Per-user hourly, global hourly, and concurrent-run admission limits: passed.
- Simultaneous per-user admission and atomic admission checks: passed.
- Idempotent replay at the configured hourly limit: passed.
- Sanitized HTTP 429 response: passed.
- Complete AI unit, evaluation, and integration suite: included in the
  **170 passed** result above.
- PostgreSQL test resources had unique ownership labels, one tmpfs mount at
  `/var/lib/postgresql/data`, no persistent mount, and no published host port;
  only resources owned by the test run were removed afterward.
- `git diff --check`: passed.

## Limits and release gates

- The evaluation corpus contains four deliberately synthetic cases and does
  not establish real-world risk quality or explainability acceptance.
- The initial policy retrieval remains the existing synthetic embedding
  mechanics. No production semantic retrieval or policy corpus is enabled.
- The AI feature flag defaults to disabled. The UI panel is read-only and
  currently available only to admins or the current assigned approver for a
  pending request. Express repeats authorization and remains the business
  authority.
- Task 10 rate-limit code and migration passed disposable PostgreSQL 17
  integration verification. The flag must remain disabled until
  owner-approved production controls are established.
- Production historical-data scope, privacy/legal basis, retention and
  deletion, policy audience and rule ownership, currency semantics, risk
  thresholds, and release evaluation gates require the approvals recorded in
  the Phase 4 architecture.
- Production deployment and owner-approved production controls remain pending.

Phase 4 is **not ready for production risk scoring or production policy data**.
