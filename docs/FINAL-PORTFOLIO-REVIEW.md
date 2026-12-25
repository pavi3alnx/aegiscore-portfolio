# Final AegisCore portfolio review

Review date: 2026-12-25

This review re-read [the audit](PORTFOLIO-AUDIT.md) and [the implementation report](PORTFOLIO-IMPROVEMENTS.md), then inspected the source, migrations, tests, Compose file, workflow, documentation, and Git working tree directly. The repository has no commits, so `git diff` has no tracked baseline. The review covered the untracked initial-commit candidate shown by `git status`. The focused fixes described below were applied without unrelated refactoring.

## Verified functionality

### Code reviewed

- Browser login branches on the request Origin. An allowed browser Origin gets an HttpOnly, Secure, SameSite=Strict `__Host-` cookie and CSRF value; the JSON response omits the JWT. Requests with a disallowed Origin are rejected. Requests without Origin retain the bearer-token response used by non-browser clients.
- Cookie-authenticated unsafe requests require both the exact configured Origin and the JWT-bound CSRF value. Logout authenticates first, revokes the token hash until expiry, and clears the cookie. `/users/me` returns the current database user, cookie CSRF value, and remaining token lifetime. Bearer clients continue to use `Authorization: Bearer` and do not require cookie CSRF.
- There is no CORS middleware or `Access-Control-Allow-Origin` configuration. The web container serves the SPA and proxies `/api/` on the same origin. Nginx supplies CSP and other browser response headers; Helmet is active on the API. API proxy trust is a configured hop count bounded to 0–3; Compose sets one hop because Nginx is the direct proxy.
- Admin role changes recheck the active administrator inside the transaction, take the common transaction advisory lock, enforce last-admin and pending-assignment rules, and insert an admin event in the same transaction when roles change. The migration adds restrictive actor/target foreign keys and a statement-level trigger that rejects update, delete, and truncate.
- Idempotent request submission is serialized with the transaction advisory lock, scopes receipts by requester and key, hashes normalized validated input, replays the saved response for an equal payload, and returns conflict for a different payload. Role changes, reassignment, decisions, and login have rate limits. The default rate-limit state is process-local.
- The frontend uses no bearer token in browser storage. It keeps CSRF state in module memory and always validates the HttpOnly cookie through `/users/me` on startup, whether or not the non-secret `sessionStorage` hint exists. `ProtectedRoute` applies client-side role checks; API authorization reloads active users and roles from the database and remains authoritative.
- `.gitignore` excludes `.env` files, generated Prisma client output, and both demo credential paths. `git check-ignore` confirmed the root/local API env paths and credential/generated paths are ignored. The checked-in `.env.docker.example` is intentionally unignored and contains placeholder values.

### Executed and verified during this review

- API typecheck and formatting check passed. Prisma validation passed.
- API unit and database safety suites: 3 tests passed, including acceptance of `aegiscore_test`, rejection of a different name, and URL encoding of reserved credential characters.
- All API suites passed against a newly created, seeded disposable PostgreSQL 18 `aegiscore_test` database: auth (14), workflow (14), hardening (6), admin (1), database (1), and unit/safety (3), for 39 total tests. Each database-backed suite queried `current_database()` before reading or changing fixtures. The temporary cluster and generated credentials were removed. The existing development database was not used.
- Frontend typecheck passed. Frontend suite: 2 files, 38 tests passed, including valid cookie restoration with and without the session hint, rejected invalid/expired session, and restoration after page refresh. Frontend formatting check passed.
- Compose configuration validation passed with the seed profile enabled. A synthetic reserved-character password was supplied in process memory; Compose preserved it as a separate `DATABASE_PASSWORD` field for all API services and did not construct a raw `DATABASE_URL`. Only a pass/fail result was recorded.
- `git diff --check` passed. It has no tracked baseline in this no-commit repository; formatting and tests cover the newly changed source files.

## Security review findings

- No critical authentication bypass was found in the reviewed API code. Cookie CSRF validation is enforced in authentication middleware before route handling, and bearer compatibility is preserved.
- There is no restrictive `Access-Control-Allow-Origin` response. The same-origin proxy avoids browser CORS dependence. If deployment topology changes, the trusted proxy hop count and forwarded-header behavior must be revisited.
- The web CSP uses `style-src 'unsafe-inline'`; scripts remain same-origin and inline scripts are disallowed. This permits inline styles but keeps the more important script injection policy restrictive. TLS and HSTS are deployment concerns because the local Compose endpoint is HTTP.
- The password-looking value was removed from the static login mockup. No credential files were opened or modified.
- Compose now passes database host, port, name, user, and password as separate environment fields. API and Prisma configuration build the connection URL with encoded user, password, database, and schema components. A synthetic reserved-character password passed the helper and Compose interpolation checks.
- `.env.docker.example` values are placeholders and startup rejects the placeholder JWT secret. Do not use the example unchanged. No real credential values were read or included in this review.

## Migration and database findings

- Fresh PostgreSQL 18 migration execution succeeded for all seven migrations in order. This verifies the full migration chain from an empty database, including custom functions, enum changes, indexes, constraints, and the new admin audit trigger.
- The admin audit trigger reuses the `reject_audit_mutation()` function created by the earlier workflow audit migration. That dependency is valid in the checked-in migration order and was exercised by successful migration application.
- Admin audit writes are transactionally coupled to role replacement. Actor and target deletion are restricted; the table is append-only through SQL triggers. Events are skipped for a no-op role set replacement.
- Every database-backed API suite now calls a shared guard as its first database operation. It reads `current_database()` and throws before fixture reads or mutations unless the result is exactly `aegiscore_test`. The guard’s unit tests prove the expected name is accepted and another name is rejected. All database-backed suites also passed against an isolated database with the live guard enabled.
- No reset, seed, destructive migration, or test was performed against the normal development database. The only seed run targeted the newly created disposable `aegiscore_test` database after its identity was verified by the seed guard.

## Docker Compose and CI review

- Compose orders database health before migration, migration completion before API, and API health before web. PostgreSQL is bound to loopback; the API is exposed only inside the Compose network. The web and API health checks use local endpoints.
- Environment wiring for database credentials, JWT, web origin, and proxy hops is internally consistent for the documented one-proxy local stack. The API and migration tooling construct an encoded URL from separate database fields. The seed profile gates writes to the intended `db` host and `aegiscore_app` database and stores generated credentials in an ignored host directory.
- Compose YAML interpolation validation passed, but Docker images and live service behavior were not exercised because the Docker daemon was unavailable.
- The GitHub Actions workflow uses PostgreSQL 17 with database `aegiscore_test`, migrates and seeds it, then runs the API suites sequentially. The web and API jobs run lockfile-based install, type/format checks, and tests/build/audit as appropriate. The workflow was source-reviewed but not executed on GitHub.

## Issues fixed in this update

1. **Integration test database guard:** added a shared database identity helper and invoked it first in all database-backed API suites. Added explicit accept/reject tests. The complete API suite passed against a fresh disposable `aegiscore_test` database.
2. **Cookie session restoration:** startup now checks `/users/me` regardless of the session hint. Session and CSRF handling remain in memory plus the non-secret hint; bearer tokens remain absent from browser storage. Added tests for hinted and hint-free valid cookies, invalid/expired cookies, and refresh restoration.
3. **Mockup value:** removed the hardcoded password-looking input value from the static login reference.
4. **Compose database URL handling:** Compose passes DB components separately, and a shared API helper percent-encodes credential and path components before constructing the URL. Added a reserved-character unit test and a Compose interpolation validation.

### Files changed

- API: `src/lib/database-url.ts`, `src/lib/prisma.ts`, `src/lib/test-database.ts`, `prisma.config.ts`, `package.json`, and the five database-backed API suites plus `tests/database-safety.test.ts`.
- Frontend: `src/features/auth/AuthProvider.tsx` and `src/foundation.test.tsx`.
- Configuration and docs: `docker-compose.yml`, `.env.docker.example`, `README.md`, `docs/database.md`, `docs/ui-reference/aegiscore_login.html`, and this review report.

The remaining limitations—process-local rate limits, indefinite idempotency receipt retention, unavailable Docker runtime verification, and no GitHub Actions run—remain documented. Docker service startup and the remote workflow were not executed.

## Final readiness assessment

The four identified issues are fixed and the required local verification passed without touching the normal development database. The repository is **ready for its initial commit**. Docker runtime behavior and GitHub Actions still need environment-level verification when those environments are available. This review was prepared before the initial local commit; no push, deployment, or pull request was made.
