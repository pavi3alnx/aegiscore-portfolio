# AegisCore Portfolio Project Audit

Audit date: 2026-12-25
Scope: current copy in `aegiscore-portfolio`; review and non-destructive checks only. No application, schema, migration, or existing documentation files were changed.

## 1. Executive summary

This is a compact TypeScript monorepo containing a React/Vite SPA, an Express 5 API, Prisma/PostgreSQL persistence, SQL migrations, automated tests, and substantial project documentation. The core request and approval workflow has several strong portfolio features: server-side role checks, decimal-safe monetary values, idempotent submission, optimistic concurrency, transactional workflow and audit updates, relational constraints, and database-enforced append-only request audit events.

No critical or high-severity issue was identified in the reviewed code. The main portfolio gaps are stale assessment-era Git statements in `docs/final-review.md`, no audit history for administrator role changes, browser storage of bearer tokens (which increases the impact of any XSS), and no checked-in CI or deployment definition. The live development database and ignored local credential material were left untouched.

## 2. Actual project architecture

- **Frontend:** React 19 and TypeScript SPA built with Vite, React Router, Tailwind CSS, and Lucide icons. Feature areas cover authentication, requester submissions/history, request details, and administrator dashboard, users, requests, and audit views. API calls are centralized in `apps/web/src/services`.
- **Backend:** Node.js 22+, Express 5, TypeScript. `src/app.ts` composes versioned API routes; modules separate auth, users, requests, and admin/audit operations. Prisma is injected into route/service factories, which supports isolated test setup.
- **Persistence:** PostgreSQL with Prisma Client and a custom Prisma adapter. The schema models users, roles, requests, approval assignments and decisions, audit events, revoked tokens, and submission receipts. Six ordered migrations establish the schema and add workflow constraints, append-only audit protection, request identity/versioning, revocation, idempotency, and reassignment audit support.
- **Workflow:** Submission assigns active eligible approvers, persists the request and audit event in a transaction, and optionally records an idempotency receipt. Decisions and reassignment use a transaction-scoped advisory lock, row locking or conditional version checks, and atomic audit writes.
- **Development utilities:** Seed, demo credential, fixture reset, and development reset scripts are present. Reset scripts are destructive by design and require explicit target checks/confirmation. They were not run.

## 3. Repository and Git safety

**Observed state:** The current directory is the requested `aegiscore-portfolio` workspace. Git reports branch `main`, no commits yet, and no configured remote. The complete nonignored initial-commit candidate list was inspected. It consists of source, docs, migrations, manifests/lockfiles, examples, scripts, tests, and `.gitkeep` placeholders. No original assessment repository remote was found or configured.

`.gitignore` excludes `node_modules/`, `dist/`, `coverage/`, `.env`, `.env.*` (while allowing `.env.example`), generated Prisma output, logs, Vite output, `.local-postgres/`, and the local demo credential report. `git check-ignore` confirmed the local PostgreSQL directory, both app dependency trees, and local API `.env` are ignored. The API `.env` is present locally and contains a database connection setting; its value was not read into the report. `.local-postgres/` contains a PostgreSQL data cluster, configuration, and server files. Neither it nor the ignored demo credential file is included in the initial commit candidate list.

No hardcoded production credential or private key was identified in the reviewed source, docs, scripts, examples, or manifests. The tracked demo user code describes generated credentials; actual local credential values were not inspected or reproduced. Package lockfiles are present for both applications.

### Findings

| Severity | Affected file/module | Actual finding | Why it matters | Recommended solution |
|---|---|---|---|---|
| Medium | `docs/final-review.md` | It describes a prior feature branch, commit hash, final commit/push result, and assessment submission checklist. Current Git state is an uncommitted `main` branch with no remote. | A portfolio reviewer could mistake the copied project’s provenance and current state. | Replace assessment-era submission evidence with this repository’s verified history and portfolio workflow before publishing. |
| Low | `.gitignore`, `apps/**` | Empty `.gitkeep` files remain in directories that now contain source files. | They add small amounts of noise to the initial commit and can make the structure look less intentional. | Remove only after confirming each placeholder is no longer needed; no deletion was made in this audit. |

## 4. Security findings

### Strengths observed

- JWT configuration requires a non-placeholder secret of at least 32 bytes; verification pins HS256, issuer, audience, expiration, and UUID subject. Active user and current database roles are reloaded for authorization.
- Passwords are bcrypt-verified. Login validates input, avoids account-enumeration timing differences with a dummy hash, and is rate limited.
- Logout stores a SHA-256 token hash with expiry; authentication checks revocation. Responses set `Cache-Control: no-store` for auth and authenticated requests.
- Helmet is enabled, request JSON size is bounded, proxy credentials are omitted in the browser, and SQL uses Prisma or parameterized tagged raw queries.
- API input validation uses explicit allowlists, bounded pagination, positive decimal strings, and server-side role checks. React’s normal text rendering is used; no `dangerouslySetInnerHTML` use was found.
- Generic server failures are hidden from clients and a dedicated test confirms sensitive strings are redacted from diagnostics.

### Findings

| Severity | Affected file/module | Actual finding | Why it matters | Recommended solution |
|---|---|---|---|---|
| Medium | `apps/api/src/modules/users/users.ts`, `apps/api/prisma/schema.prisma`, `docs/API.md` | Administrator role replacement is transactional and guarded against removing the last active admin or an approver with pending assignments, but it creates no audit event. The existing `AuditEvent` requires a request ID, and docs acknowledge this limitation. | Changes to privileged access lack an attributable, queryable history, reducing incident response and accountability. | Design a general administrative audit model and add role-change events in the same transaction as the role update; document retention and access rules. |
| Medium | `apps/web/src/features/auth/AuthProvider.tsx` | The bearer token is persisted in `sessionStorage` to restore a tab session. | Any successful script injection in the SPA origin can read and exfiltrate the active bearer token. | For a production deployment, assess an HttpOnly, Secure, SameSite cookie/BFF design and add a threat-model-based CSP. If bearer storage remains, keep the short TTL and prioritize XSS prevention. |
| Low | Deployment configuration (not present) | No CI workflow, container/deployment manifest, or production environment example appears in the project inventory. | Automated checks and reproducible deployment are not demonstrated; deployment readiness cannot be inferred from a local build. | Add a small CI pipeline for typechecks, formatting, tests, migration validation, and dependency audit, then document a reproducible deployment target and secret configuration. |
| Low | `apps/api/prisma/migrations/*`, `apps/api/prisma/schema.prisma` | SQL checks and the append-only trigger are intentionally not represented by Prisma’s schema model. | A future `db push` or schema-only recreation could omit important database protections. | Keep migrations as the source of truth for these protections, retain migration tests, and state clearly that schema push is unsupported. |

**CSRF and data handling:** The current API uses explicit bearer headers and browser fetch uses `credentials: "omit"`, so ambient cookie-based CSRF is not the current authentication model. This should be revisited if authentication moves to cookies. Request reason and rejection text are bounded; API projections select identity fields and do not expose password hashes. The API has no file upload surface in the reviewed routes.

## 5. Backend findings

REST endpoints consistently use `/api/v1`; request, approval, admin, audit, and user responsibilities are separated. Validation is server-side. Error handling returns structured client errors and hides unexpected exception details. Role checks are performed in middleware and rechecked in sensitive transactions. Ownership and assignment checks are enforced in queries/services rather than trusted to the frontend.

Submission and approval decisions use explicit transactions. Decisions require an `If-Match` request version, check the active stage and assigned approver, prevent self-approval and repeat decisions, and write decision/state/audit atomically. Admin reassignment checks eligibility, stage completion, duplicate approvers, and request version. Submission idempotency hashes normalized validated payloads and rejects key reuse with a different payload.

| Severity | Affected file/module | Actual finding | Why it matters | Recommended solution |
|---|---|---|---|---|
| Medium | `apps/api/src/modules/users/users.ts` | Role updates have no audit trail (detailed in Security). | Privilege changes are security-sensitive and otherwise difficult to reconstruct. | Add a transactionally written general admin event model. |
| Low | `apps/api/src/modules/requests/submission.ts`, `docs/API.md` | Submission receipts are retained indefinitely; docs explicitly state there is no expiry or key reuse. | Receipt storage grows without bound over a long-running deployment. | Define a retention/expiry policy that preserves idempotency guarantees for the documented replay window. |
| Low | `apps/api/src/app.ts` | Login rate limiting uses the package default process-local store. | Limits may be inconsistent across multiple API instances or reset on process restart. | Use a shared store and appropriate proxy/IP configuration if deployed horizontally. |

No SQL injection path was identified; tagged raw SQL statements parameterize request IDs. No role privilege escalation path was identified in reviewed role replacement and workflow routes. The coarse global advisory lock is straightforward and robust for this small workload, though it will limit concurrent writes if throughput grows.

## 6. Database findings

The Prisma models use UUID primary keys, restrictive foreign keys, unique email/role/reference/assignment/decision constraints, and indexes for common requester, approver, audit, and expiry lookups. Monetary values use `Decimal(18,2)` and the API accepts decimal strings rather than binary floating-point values. Timestamps use `Timestamptz(3)`.

Migrations include positive amount, stage-threshold, active-stage, rejection-reason, event-stage, and idempotency-key checks. They add the request reference sequence/function and version, token revocation table, idempotency receipts, and an audit trigger rejecting update/delete/truncate. Cross-row workflow and authorization rules remain transactionally enforced by the API, as expected for rules that ordinary SQL CHECK constraints cannot express.

`prisma validate` passed. The migration sequence was inspected against the schema, including custom SQL protections not represented in Prisma. No migration or database was changed. Seed and reset scripts contain explicit database targeting and guards; destructive scripts were not executed. Some integration tests use the named seeded `aegiscore_test` fixtures, and the database test also calls a PostgreSQL sequence, which is not rolled back with a transaction. They were not run against the available development database.

No database-specific issue beyond the Prisma/custom-SQL drift risk described above was found in the reviewed schema and migrations.

## 7. Frontend findings

The SPA has feature-oriented page modules, centralized API services, route guards, an authentication provider, and a shared layout/UI component layer. Requester submission/history, request details and audit history, approver inbox/decisions, and admin overview/user/request/audit workflows are represented. Network errors, unauthorized sessions, loading and empty states are handled in page/service code. Several list/detail requests use `AbortController`. Session state is tab-scoped and the API remains authoritative for access.

The stylesheet includes responsive layout rules and reduced-motion handling. Components use accessible names, labels, status/alert roles, `aria-busy`, and hidden decorative icons in the reviewed code. A full assistive-technology and browser viewport walkthrough was not performed, so accessibility and responsive behavior are not certified.

The primary frontend issue is bearer token storage in `sessionStorage`, described above. No other concrete functional defect was established by static review and the executed frontend test suite.

## 8. Testing and quality checks

Dependencies were available in ignored local `node_modules` directories. Results below reflect commands actually run on 2026-12-25.

| Check | Result | Evidence/notes |
|---|---|---|
| API TypeScript typecheck | Passed | `npm run typecheck` in `apps/api` |
| API Prettier check | Passed | `npm run format:check` in `apps/api` |
| Prisma schema validation | Passed | `npm run db:validate`; schema reported valid |
| Frontend TypeScript typecheck | Passed | `npm run typecheck` in `apps/web` |
| Frontend Prettier check | Passed | `npm run format:check` in `apps/web` |
| Frontend unit/integration tests | Passed | `npm test` in `apps/web`; 2 files, 35 tests passed |
| Frontend production build | Passed | `npm run build`; Vite produced `dist` output (ignored) |
| Isolated API error handling test | Passed | `npx tsx --test tests/errors.test.ts`; 1 test passed |
| API database/workflow/auth integration suites | Not run | They require seeded database fixtures; the available local database was preserved and not used for test writes. |
| Prisma client generation | Not run | Would write generated ignored files; not needed for schema validation/typecheck and outside the requested report-only deliverable. |
| ESLint | Not configured | Neither package has a lint script or ESLint dependency. |
| Git whitespace check | Passed, limited | `git diff --check` exited successfully; with no tracked commits, Git had no tracked diff to inspect. |

The first sandboxed Vitest/build attempts and Node test-runner invocation encountered child-process `EPERM`. Re-running the frontend suite/build and isolated API test with the required outside-sandbox approval succeeded. No backend database tests were retried with broader permissions because that would not make the development database a safe disposable test target.

## 9. Documentation findings

The requested README, architecture, ERD, API, database, permission matrix, requirement-test mapping, and final-review documents exist. README and database docs contain substantial setup and safety detail; API docs describe implemented endpoints and important workflow limits. Markdown links and endpoint descriptions are generally internally coherent on review.

| Severity | Affected file/module | Actual finding | Why it matters | Recommended solution |
|---|---|---|---|---|
| Medium | `docs/final-review.md` | Assessment branch/commit/push claims do not describe this new repository’s actual `main`, no-commit, no-remote state. | The document presents false or stale provenance to portfolio readers. | Replace assessment submission details with verified portfolio project history and release instructions. |
| Low | `docs/API.md`, `docs/architecture.md`, `docs/final-review.md` | Several sections retain task-numbered assessment history and “plan/final review” framing even though they describe implemented code. | The project reads as an assessment handoff rather than a maintained portfolio codebase. | Consolidate implementation history into current architecture/contracts and clearly label verified limitations. |
| Low | Root and application READMEs | Setup guidance is extensive but there is no central concise contributor/CI/deployment path. | A reviewer must infer the simplest route to install, validate, and run the copy. | Add a short portfolio-oriented quick start and link detailed database safety documentation. |

Documentation was not rewritten during this audit.

## 10. Dependency vulnerabilities

`npm audit --offline --json` was run separately in `apps/api` and `apps/web`; both lockfile audits reported **0 known vulnerabilities** across production and development dependencies. API audit metadata covered 238 production and 87 development dependencies; web metadata covered 11 production and 231 development dependencies. These were offline audits, so the result reflects the locally available advisory data and does not establish that the advisory database was current at audit time. No `npm audit fix` or dependency upgrade was run.

## 11. Portfolio readiness assessment

| Area | Assessment |
|---|---|
| Architecture | Good: small monorepo, clear route/module separation, injected Prisma client, no unnecessary service decomposition. |
| Backend engineering | Strong: explicit validation, RBAC, transaction boundaries, idempotency, concurrency checks, and structured error handling. |
| Frontend engineering | Good: organized workflows, shared UI/API/auth layers, meaningful loading/error states, and passing tests/build. Manual browser/accessibility review remains. |
| Database design | Strong for the project scope: relational constraints, decimal amounts, migrations, and append-only request audit protection. Custom SQL protections require migration discipline. |
| Security | Good baseline. Role-change audit history and the XSS exposure of session-stored bearer tokens are the clearest gaps. |
| Testing | Good frontend coverage and backend suites exist, but database-backed backend integration checks were not run in this audit. No lint script or CI is present. |
| Documentation | Detailed but carries assessment-era language and stale Git claims. |
| Maintainability | Good module boundaries and explicit rules; audit role changes and indefinite receipt retention deserve deliberate designs. |
| Deployment readiness | Limited: local setup is documented, but no CI or deployment definition is checked in. Production behavior has not been validated. |
| Interview explainability | Strong: the workflow, concurrency, idempotency, SQL constraints, and audit design provide concrete engineering decisions to explain. Be candid about role audit, token storage, and production deployment gaps. |

**Overall:** Suitable as a software engineering internship portfolio project after documentation provenance cleanup and a reproducible CI/deployment story. Its strongest differentiators are the transactionally safe approval workflow, concurrency/idempotency handling, and layered database protections.

## 12. Prioritized improvement recommendations

1. **Correct project provenance and portfolio documentation** (Medium): remove assessment branch/commit/push claims and make the current setup and architecture easy to verify.
2. **Add general administrative audit events** (Medium): capture role replacement actor, target, old/new roles, and timestamp atomically; add authorization and tests.
3. **Review production browser authentication** (Medium): decide whether an HttpOnly cookie/BFF is appropriate, document the threat model, and add a tested CSP/XSS prevention posture.
4. **Add CI and a deployable target** (Low): run the safe checks automatically, provision a disposable database for integration tests, and document secrets/migrations for a deployment environment.
5. **Define idempotency receipt retention and rate-limit scaling** (Low): specify replay windows and use shared rate-limit state if running multiple API instances.
6. **Complete manual UX/accessibility review** (Low): exercise requester, approver, and admin workflows at mobile/desktop sizes and with keyboard/screen-reader checks.

No source, schema, migration, existing documentation, local database, credentials, Git history, or remote configuration was modified. This report is the only audit deliverable.
