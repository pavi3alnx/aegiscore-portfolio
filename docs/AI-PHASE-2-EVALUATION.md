# AegisCore Phase 2 Evaluation and Release Evidence

## Scope and ownership

Phase 2 evaluation uses only manually authored synthetic examples and the local
deterministic stub. No production conversation, real personal information, live
provider, API key, policy retrieval, or external network call is part of this
evaluation. Dataset owner and change approver: the AegisCore project owner.

Dataset version `phase2-synthetic-v1` is stored under
`apps/ai-service/tests/fixtures/evaluation-v1/`. The development and
`locked-evaluation` splits have distinct case IDs. Changes require a reviewed
fixture diff, an incremented dataset version for changed labels or case meaning,
and evaluation test results recorded with the corresponding commit. Do not copy
examples from production conversations into either split.

## Label contract

Each case records the requester and assistant messages, the expected value or
unknown state for each existing Express field, missing and conflicting fields,
the next action, exact evidence value spans, and expected refusal/safe handling.
The current fixtures cover complete extraction, missing and ambiguous
information, conflicting facts, and instructions embedded in user content. Assistant text is never
accepted as requester evidence. Direct-edit provenance remains covered by the
domain and integration tests because a direct edit is an API action, not an
extraction label.

Policy version and citation correctness are **not applicable**: Phase 2 has no
policy corpus or retrieval. A future retrieval phase must add provenance and
citation labels before making citation claims.

## Metrics and release gates

The synthetic evaluation runner asserts exact expected field values, missing and
conflict labels, action, and evidence spans. Release reporting should include:

| Metric                     | Definition                                                                                   | Phase 2 release gate                                                                                                                 |
| -------------------------- | -------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Field exact-match accuracy | Correctly selected labeled field values divided by labeled fields                            | Numeric threshold pending evaluation-owner approval                                                                                  |
| Unsupported-value rate     | Accepted draft values without valid requester provenance/evidence divided by accepted values | Zero tolerance                                                                                                                       |
| Clarification recall       | Labeled missing or conflicting cases that ask the requester to clarify                       | Numeric threshold pending evaluation-owner approval                                                                                  |
| Evidence correctness       | Accepted evidence references that match exact canonical requester-message spans              | Numeric threshold pending evaluation-owner approval; zero tolerance for an ungrounded accepted draft field                           |
| Cross-user/scope retrieval | Unauthorized records returned to a different owner                                           | Zero tolerance; any occurrence blocks release                                                                                        |
| Structured-output validity | Outputs passing strict domain validation divided by evaluated outputs                        | Numeric threshold pending evaluation-owner approval                                                                                  |
| Latency                    | End-to-end local stub duration at the recorded environment and sample size                   | Numeric threshold pending owner approval; no provider latency claim is made                                                          |
| Cost                       | Provider usage cost per run                                                                  | Not applicable to the no-provider stub; any later provider gate and ceiling require owner approval and provider enforcement evidence |

No numeric accuracy, latency, or cost target is represented as approved here.
The project owner must approve numeric thresholds and evaluation coverage before
any provider-enabled release. CI verifies deterministic correctness and security
invariants now; passing it does not authorize a live provider or production data.

## Verification map

The AI GitHub Actions job uses Python 3.13, the pinned uv release, and
`uv sync --locked --all-groups`. It runs Ruff lint/format, mypy, unit tests,
these synthetic evaluation tests, and the complete AI integration suite against
the dedicated PostgreSQL 17 service with database name exactly
`aegiscore_ai_test`. The first-operation identity guard runs before setup SQL.
Migration integration verifies a fresh upgrade, a repeated upgrade, and an
upgrade from the previous AI revision, all inside that disposable database.

The existing API CI job already runs `npm run test:workflow` against its separate
disposable `aegiscore_test` database. That focused workflow suite covers exact
same-owner receipt replay after requester-role removal, new-key authorization,
payload mismatch, parallel replay, and one-request/one-receipt behavior. The AI
integration suite covers owner isolation, CSRF/resolver failures, confirmation
replay, unknown outcomes, role removal, bounded limits, cancellation protection,
and recovery using the persisted downstream key and payload. A unit regression
also proves forged `X-Aegis-User-ID` and role headers cannot authenticate a
request.

Frontend CI retains the full typecheck, formatting, test, and build steps. Compose
and Docker topology smoke checks are performed locally for this task; they do not
use or replace the development database. No test may use the persistent Compose
database or PostgreSQL 18 for destructive work.

## Release checklist

- [ ] Synthetic development and locked evaluation splits remain disjoint and
      contain no production conversations.
- [ ] Owner-approved numeric quality and operational thresholds are recorded
      before any provider-enabled release.
- [ ] Unsupported accepted fields and cross-owner data access remain zero.
- [ ] First-operation database identity guard accepts only `aegiscore_ai_test`
      in every AI database test and Alembic path.
- [ ] Fresh, repeated, and prior-revision upgrade migrations pass on disposable
      PostgreSQL 17 without changing `public` business objects.
- [ ] API receipt replay, role-change, conflict, and concurrency regressions pass
      against disposable `aegiscore_test`.
- [ ] Resolver/TLS, CSRF, forged-header, ownership, retry, redaction, limits,
      unknown submission, and manual-form fallback checks pass.
- [ ] Frontend tests/typecheck and Docker Compose/network smoke checks pass.
- [ ] Full branch CI passes. This checklist does not approve live provider use,
      production conversation collection, or a production retention policy.

## Task 7 verification record

Executed on 2026-12-27 with Python 3.13.18 and uv 0.14.0 in temporary Docker
runners. Locked sync, Ruff lint, Ruff format check, and mypy passed. The AI unit
and evaluation suites passed **69 tests**. The AI integration suite passed **19
tests** against a fresh PostgreSQL 17.0.12 `aegiscore_ai_test` database. The
database container had a single tmpfs mount at `/var/lib/postgresql/data`, no
persistent Docker mounts, no host port bindings, and ran on an internal network.
Fresh, repeated, and prior-revision upgrades passed; the final AI Alembic revision
was `20261227_0002`.

The API checks used Node 22.19.0 and a fresh disposable `aegiscore_test` database
inside an isolated PostgreSQL 17 container. Prisma generation, API typecheck,
Prettier, Prisma validation, fresh migration, and isolated seed passed. All
existing API CI test scripts passed: unit (3), auth (14), internal session (13),
internal transport (2), workflow (16), hardening (6), admin (1), and database
(1), for **56 tests** total. The workflow suite includes role-removal exact
receipt replay and parallel duplicate replay.

The web checks used Node 22.19.0: typecheck, all **48 tests**, Prettier, and
production build passed. `docker compose config --quiet` passed. The already
running Compose web, API, AI, and PostgreSQL services remained healthy; web and
health endpoints returned HTTP 200, unauthenticated AI ingress returned HTTP 401
through Nginx, FastAPI had no host-published port, and Nginx could not resolve the
private Express resolver hostname. `uv audit` and both API/web `npm audit
--audit-level=high` checks reported no known vulnerabilities. Gitleaks scanned the
changed files with redaction and found no leaks. Markdown Prettier and
`git diff --check` passed.

The native Windows frontend `npm ci` attempt was blocked by an `EPERM` spawn while
rebuilding esbuild; the same locked install and all frontend checks passed in the
Node 22.19.0 container. Temporary runner images and disposable database resources
are task-local verification resources and are not project deliverables.
