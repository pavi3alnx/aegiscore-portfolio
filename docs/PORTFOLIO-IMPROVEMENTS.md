# Portfolio implementation report

Date: 2026-12-25

This report records implementation work completed against [the portfolio audit](PORTFOLIO-AUDIT.md). The repository remains an independent portfolio project. No deployment, pull request, or commit was made.

## Implemented

### Project identity and documentation

- Replaced inherited assessment-repository framing with an AegisCore portfolio README and a portfolio-scoped final review.
- Updated API, architecture, database, ERD, and permission documentation for the current workflow, cookie session, proxy, migration, admin history, and known operational limits.
- Added Docker setup, development setup, test commands, and security scope to the README.

### Administrative audit history

- Added `AdminAuditEvent` and `USER_ROLES_REPLACED` to Prisma, with actor and target relationships, before/after role snapshots, indexed queries, and append-only database protection.
- Role replacement records a row in the same transaction as the change, and skips a record when the requested roles match the current roles.
- Added an ADMIN-only paginated audit endpoint with actor and target filters, plus a corresponding frontend history view.
- Kept this stream separate from request-level audit history. User activation/deactivation and user provisioning endpoints do not exist, so no events for those actions are recorded.

### Browser authentication and HTTP security

- Browser login uses a Secure, HttpOnly, SameSite=Strict host cookie. The JSON response does not expose the JWT. Browser mutations require the configured Origin and an in-memory CSRF token.
- Kept bearer-token login for non-browser clients. The SPA retains no credential in local or session storage; it uses only a session hint and fetches the current session state on reload.
- Added configurable proxy trust limited to 0–3 hops, Helmet headers, Nginx CSP and related response headers, plus login, logout, and sensitive-write rate limits.
- Added `/healthz` database readiness check. Rate limiting uses the process-local default store, so a scaled deployment needs a shared store.

### Delivery and reliability

- Added GitHub Actions jobs for API and web checks, with a disposable PostgreSQL service for integration suites.
- Added multi-stage API and web Dockerfiles and Compose services for PostgreSQL, migration, API, and same-origin Nginx frontend.
- Gated demo seeding to the intended Compose database and wrote generated demo credentials under an ignored API-local directory.
- Moved bcrypt hashing outside the interactive seed transaction after an isolated run demonstrated that hashing could exceed the transaction timeout.
- Documented that idempotency keys have no automated retention cleanup and that their records remain for the lifetime of the database.

## Verification

- API: typecheck, Prettier check, Prisma schema validation and generation passed.
- API unit and database-backed suites: 37 tests passed across unit, auth, workflow, hardening, admin, and database suites. These ran against a newly created disposable local PostgreSQL cluster and `aegiscore_test`; the existing local database was not used or changed.
- Web: typecheck and production build passed; 36 tests passed; Prettier check passed.
- Docker Compose configuration validation passed with `.env.docker.example`.
- Dependency audits completed offline: API reported 0 vulnerabilities (238 production and 328 total dependency entries); web reported 0 vulnerabilities (11 production and 241 total dependency entries).
- `git diff --check` passed.

The GitHub Actions workflow was not run on GitHub. The local Docker daemon was unavailable, so container image builds and Compose startup were not exercised. Docker deployment instructions are therefore configuration-reviewed, not runtime-verified here.

## Operational boundaries

- The stack is a local portfolio/demo setup, not a production deployment. Production use needs deployment-specific HTTPS termination, secret/key rotation, database least-privilege grants, backups and restore drills, monitoring, and shared rate-limit storage where multiple API instances run.
- The database volume is persistent. `docker compose down` preserves its contents; deleting the volume destroys that local database.
- Integration tests must only target an isolated `aegiscore_test` database. The Compose application database is `aegiscore_app`, separate from the test target.
- The repository has no initial commit. An `origin` remote was visible during final inspection and was left unchanged; no network operation was performed.
