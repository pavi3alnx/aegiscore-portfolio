# AegisCore

AegisCore is an independent portfolio project for submitting and reviewing expense and access requests through a staged approval workflow. It demonstrates a typed React client, a modular Express API, PostgreSQL data modeling, transactional business rules, authentication, and audit history. It has not been deployed or independently production-certified.

## Features

- Request submission with server-selected approvers and idempotency keys.
- One approval stage for amounts up to 10,000 and two distinct stages above 10,000.
- Requester history, approver inbox, request decisions, and state history.
- Administrator request review, approver reassignment, role management, and separate request/administrative audit views.
- Optimistic concurrency using request versions and `If-Match`.
- Decimal-safe monetary values and database constraints for core workflow invariants.
- Append-only SQL triggers for request and administrative audit events.

## Architecture

```text
React + TypeScript SPA (Vite)
        │ same-origin /api requests
        ▼
Express 5 + TypeScript API ─── Prisma ─── PostgreSQL
        │                              └── migrations and SQL protections
        └── authentication, validation, RBAC, workflow and audit modules
```

The frontend is organized by workflow features and calls the API through `apps/web/src/services`. The API composes versioned routes from auth, users, requests, and admin modules. Prisma is injected into route/service factories. PostgreSQL constraints and triggers complement application validation and transaction checks.

## Engineering decisions

- Amounts enter as decimal strings and use Prisma `Decimal`; JavaScript floating-point amounts are not used for approval thresholds.
- Request, assignment, decision, and audit writes share transactions. Row locks, a transaction advisory lock, unique constraints, and request versions protect concurrent workflow changes.
- Submission idempotency is scoped by requester and key. Replays with the same normalized payload return the original result; reuse with a different payload returns a conflict.
- Request audit and administrative audit use separate models because administrative role changes do not belong to a particular request.
- Browser login uses an HttpOnly secure same-site cookie, a CSRF token held in memory, and same-origin checks for unsafe cookie-authenticated requests. Non-browser clients can use bearer tokens.
- The production-like Compose stack puts Nginx in front of the API so the browser uses one origin. Database migration is a one-shot service before API startup.

See [architecture](docs/architecture.md), [API contracts](docs/API.md), [database design and setup](docs/database.md), [ERD](docs/ERD.md), and [permission matrix](docs/permission-matrix.md).

## Run locally with Docker Compose

Requirements: Docker Engine with Compose and a PowerShell or POSIX shell.

1. Copy `.env.docker.example` to `.env` in the repository root.
2. Set unique local `POSTGRES_PASSWORD` and `JWT_SECRET` values. Use at least 32 random bytes for `JWT_SECRET`. Compose passes database credentials as separate fields and API tooling URL-encodes them. Do not commit `.env`.
3. Start PostgreSQL, apply migrations, and start the API and frontend:

   ```sh
   docker compose up --build -d
   ```

4. Create local demo users in the isolated `aegiscore_app` database:

   ```sh
   docker compose --profile seed run --rm seed
   ```

   The generated credentials are saved to the ignored file `apps/api/.compose-data/demo-credentials.txt`. Protect it like a password list. The seed command only permits the exact Compose database target and only creates/reconciles the named demo identities.

5. Open `http://localhost:8080`. Check the web endpoint at `http://localhost:8080/healthz` and API readiness with `docker compose ps`.

Stop the services with `docker compose down`. PostgreSQL data stays in the named `aegiscore-postgres` volume. This preserves local data when containers stop or rebuild. Do not remove the volume unless intentionally discarding the local database.

## Development without Docker

The API requires PostgreSQL and the environment variables in `apps/api/.env.example`. The frontend uses `apps/web/.env.example`; Vite proxies `/api` to `API_PROXY_TARGET`. Install dependencies with `npm ci` inside each app directory. From `apps/api`, run `npm run db:generate` before API typechecking or startup; the generated Prisma client is intentionally ignored by Git. Then run `npm run dev` in both apps. For database setup, test database safety, and seed requirements, follow [database setup](docs/database.md). Never point integration suites at a shared or production database.

## Checks

Run these frontend commands from `apps/web`:

```sh
npm run typecheck
npm run format:check
npm test
npm run build
```

From `apps/api`, run `npm run db:generate` before `npm run typecheck`, then run `npm run format:check`, `npm run db:validate`, and `npm run test:unit` (no database).

The API database-backed suites are `test:auth`, `test:workflow`, `test:hardening`, `test:admin`, and `test:db`; run them only against an isolated, migrated and seeded `aegiscore_test` database. GitHub Actions provisions a disposable PostgreSQL service for these suites. CI also runs lockfile-based install, typechecks, format checks, Prisma validation/generation, frontend tests/build, and dependency audits.

## Security and scope

The app uses bcrypt password hashes, short-lived signed JWTs, database-backed role checks, token revocation, bounded request bodies, Helmet headers, request/login and sensitive-write rate limits, and admin-only audit access. Cookie-authenticated mutations require exact configured Origin and CSRF token matches. The frontend CSP is set by the Nginx container configuration.

The in-memory rate limiter is appropriate only for a single API process; horizontally scaled deployments need a shared store. XSS can still act as the current user even though it cannot read the HttpOnly session cookie. HTTPS termination, key rotation, database runtime-role grants, backup/restore, monitoring, and deployment-specific hardening require separate operational work. User activation/deactivation and user provisioning are not currently supported through the API.

## Portfolio improvements

The implementation notes and verified check results are in [docs/PORTFOLIO-IMPROVEMENTS.md](docs/PORTFOLIO-IMPROVEMENTS.md). The original audit remains available at [docs/PORTFOLIO-AUDIT.md](docs/PORTFOLIO-AUDIT.md) as the before-state record.
