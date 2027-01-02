# AegisCore AI Phase 4 Synthetic Evaluation Report

## Scope

This report records the synthetic deterministic rule and security verification
performed for Phase 4 Tasks 7–9. It is not a production accuracy assessment,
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

- AI unit, evaluation, and PostgreSQL integration suites: **165 passed**, with
  9 Alembic configuration deprecation warnings, in the non-root Linux runner.
- API internal session/risk-context integration suite: **17 passed** against a
  fresh disposable PostgreSQL 17 database named `aegiscore_test`.
- API TypeScript typecheck: passed.
- API Prettier formatting check: passed.
- Web test suite: **55 passed**.
- Web TypeScript typecheck: passed.
- Web Prettier formatting check: passed.
- Ruff lint and format checks for the changed AI files: passed.
- Strict mypy for the AI risk implementation and evaluation/API test files:
  passed.
- `git diff --check`: passed.

The AI integration database was `aegiscore_ai_test` on the locally pinned
PostgreSQL 17.12/pgvector image. The API integration database was a separate
`aegiscore_test` on PostgreSQL 17. Both were attached to uniquely labelled,
internal-only Docker networks with exactly one tmpfs mount at
`/var/lib/postgresql/data`, no overlapping persistent mount, and no host port
binding. The test resources were removed after label verification. Existing
Compose containers, volumes, development databases, and PostgreSQL 18 were not
used or changed.

## Limits and release gates

- The evaluation corpus contains four deliberately synthetic cases and does
  not establish real-world risk quality or explainability acceptance.
- The initial policy retrieval remains the existing synthetic embedding
  mechanics. No production semantic retrieval or policy corpus is enabled.
- The AI feature flag defaults to disabled. The UI panel is read-only and
  currently available only to admins or the current assigned approver for a
  pending request. Express repeats authorization and remains the business
  authority.
- Enforceable per-user and global risk-analysis rate limits are not yet wired
  into the FastAPI route. Task 10 must add and test those limits before anyone
  enables `AI_RISK_ANALYSIS_ENABLED`; the default-off flag remains mandatory.
- Production historical-data scope, privacy/legal basis, retention and
  deletion, policy audience and rule ownership, currency semantics, risk
  thresholds, and release evaluation gates require the approvals recorded in
  the Phase 4 architecture.
- Compose and CI release integration remains Task 10 and has not been verified
  by this report.

Phase 4 is **not ready for production risk scoring or production policy data**.
