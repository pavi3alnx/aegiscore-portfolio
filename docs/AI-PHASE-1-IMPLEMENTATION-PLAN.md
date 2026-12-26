# AegisCore AI Phase 1 implementation plan

Status: planning only. No Phase 1 implementation has been started by this document.

## Goal and boundaries

Phase 1 delivers a provider-free FastAPI service foundation, deterministic stub-provider contract, AI-owned Alembic migration path, future Express session resolver, private service networking, and focused CI with a disposable AI test database. It does not expose conversational request creation to users.

Phase 1 explicitly excludes pgvector, RAG/embeddings, policy document ingestion, Risk Agent, Audit Agent, production LLM integration, and automatic approvals or rejections. Do not add LangGraph to the Phase 1 runtime; the first graph is Phase 2 work. Keep the existing React experience, Express request/approval behavior, PostgreSQL volume, API/web services, and existing CI coverage intact.

No public `/ai/` route is needed in Phase 1. Nginx remains the only published web entry, continues to proxy `/api/` as today, and does not join the private FastAPI-to-Express resolver network. Do not add a user-facing FastAPI route until the Phase 2 feature and threat review.

## Repository findings and integration points

These are current-source observations; future endpoints and controls listed later do not exist yet.

| Area                           | Current location and behavior                                                                                                                                                                                                      | Phase 1 integration                                                                                                                                                                                                                                  |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Express composition            | `apps/api/src/app.ts` constructs the app, installs Helmet/JSON handling, exposes `/healthz`, mounts `/api/v1/users/me`, and mounts authenticated request routes.                                                                   | Add a narrowly mounted internal resolver route and separate service-auth middleware. Preserve existing routes and bearer clients.                                                                                                                    |
| User authentication            | `apps/api/src/modules/auth/auth.ts` validates the `__Host-aegiscore` cookie or bearer token, revocation, active user/current roles, and exact Origin/CSRF on unsafe cookie requests.                                               | Resolver must require service authentication and cookie-only user authentication; reuse or extract checks without weakening public API behavior. Never pass `JWT_SECRET` to Python.                                                                  |
| Request submission             | `apps/api/src/modules/requests/routes.ts` and `submission.ts` own the authoritative create/validation/idempotency path at `POST /api/v1/requests`.                                                                                 | No AI submission path in Phase 1. Future calls are limited to this fixed path after explicit requester confirmation.                                                                                                                                 |
| Database safety                | `apps/api/src/lib/test-database.ts` queries `current_database()` and accepts only `aegiscore_test`; database suites call the guard before fixture work.                                                                            | AI database suites use the same fail-closed pattern for exactly `aegiscore_ai_test`, independently of the API guard.                                                                                                                                 |
| Prisma and migration ownership | `apps/api/prisma/schema.prisma`, `apps/api/prisma.config.ts`, and checked-in SQL migrations own public/business schema, checks, and triggers.                                                                                      | Keep Prisma ownership unchanged. Alembic owns only a separate `ai` schema; never let both migration tools own one schema/table.                                                                                                                      |
| Compose                        | Root `docker-compose.yml` has `db`, one-shot Prisma `migrate`, optional `seed`, `api`, and `web`, with a persistent `aegiscore-postgres` volume. API is exposed to Compose, not host-published; web is host-published on loopback. | Add a separate FastAPI service and private resolver network without removing, recreating, resetting, or renaming existing services or volumes. Use separate migration credentials; do not reuse the API's broad database credentials for AI runtime. |
| Nginx                          | `apps/web/nginx.conf` serves the SPA and proxies only `/api/` to Express; its CSP currently allows same-origin connections.                                                                                                        | Leave `/api/` behavior intact. No `/ai/` proxy in Phase 1; the internal resolver path must never be routed through Nginx.                                                                                                                            |
| CI                             | `.github/workflows/ci.yml` has separate web and API jobs. API uses PostgreSQL 17 with `aegiscore_test` and runs Prisma generation, typecheck, formatting, validation/migrations, seed, and API suites.                             | Preserve those jobs. Add only focused resolver coverage to the API job and a separate AI-service job with its own disposable PostgreSQL 17 database named `aegiscore_ai_test`. No pgvector image in Phase 1.                                         |
| Runtime packaging              | `apps/api/Dockerfile` builds/runs the Node API; `apps/web/Dockerfile` builds the SPA and serves it from Nginx.                                                                                                                     | Add `apps/ai-service/Dockerfile`; do not alter API/web build stages except the minimum needed for networking or resolver TLS.                                                                                                                        |

## Minimal Phase 1 architecture

```mermaid
flowchart LR
  Browser[Browser] --> Nginx[Nginx: existing SPA and /api proxy]
  Nginx --> ExpressPublic[Express public API]
  FastAPI[FastAPI foundation: health and provider-free contracts] -->|verified TLS, fixed resolver path, service credential + user cookie/Origin/CSRF| ExpressInternal[Express internal resolver listener]
  ExpressInternal --> CoreDB[(Existing business database via Express)]
  Alembic[One-shot Alembic migration job] -->|migration-only credential| AIDB[(PostgreSQL ai schema)]
  AIService[FastAPI] -. no Phase 1 database access .-> AIDB
  CI[AI CI job] -->|disposable only: aegiscore_ai_test| AIDB
```

FastAPI has no host-published port and no user-facing route in this phase. Compose places FastAPI and the internal Express resolver listener on a dedicated private network that Nginx does not join. Existing Nginx-to-Express traffic remains on the existing Compose network. The service uses `/healthz` for process liveness and `/readyz` for validated local configuration; because Phase 1 has no runtime AI tables or user feature, readiness must not depend on production-provider credentials or a connection made with a broad API database role. A database readiness dependency can be added only with the restricted AI runtime role and persistence feature in Phase 2.

Alembic creates/owns the `ai` schema and its version table. Phase 1 has no conversation, draft, checkpoint, policy, or vector tables. Alembic runs with a dedicated migration identity; the future AI runtime identity must be separately provisioned and limited to the `ai` schema before any runtime persistence is added. CI uses a disposable database owner for migrations. Never point local migration or test commands at the Compose development database as a substitute for the isolated test database.

### Proposed folder structure

```text
apps/ai-service/
  pyproject.toml
  uv.lock
  .python-version
  Dockerfile
  .dockerignore
  app/
    __init__.py
    main.py                 # FastAPI app and liveness/readiness only
    settings.py             # typed settings; fail closed; no implicit credentials
    errors.py               # stable sanitized error envelope
    providers/
      __init__.py
      protocol.py           # typed provider protocol
      stub.py               # deterministic, local fake; no network
    auth/
      express_client.py     # fixed resolver URL/path, TLS verification, redaction
  alembic.ini
  alembic/
    env.py
    script.py.mako
    versions/
      <initial_ai_schema_revision>.py
  tests/
    unit/
    integration/
    security/
```

Do not create empty Phase 2/3 agent, conversation, checkpoint, RAG, or UI modules merely as placeholders. Add modules only with their implementation task.

## Required Python toolchain and dependencies

The project owner selected Python `3.13.18` and `uv` `0.14.0`. Both are recorded in `.python-version`, `pyproject.toml`, `uv.lock`, the AI image build, and focused CI. CI and Docker use locked/synchronized dependencies and fail if the lock is stale.

| Group               | Direct packages                                    | Phase 1 purpose                                                                                                                 |
| ------------------- | -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Runtime             | `fastapi`, `uvicorn`, `pydantic-settings`, `httpx` | HTTP app/server, typed settings, and fixed outbound Express resolver client. `httpx` also supports FastAPI contract tests.      |
| Database/migrations | `SQLAlchemy`, `alembic`, `psycopg[binary]`         | Alembic environment and PostgreSQL 17 migration/test connection. FastAPI runtime must not receive the migration URL/credential. |
| Development/test    | `pytest`, `pytest-asyncio`, `ruff`, `mypy`         | Unit/security/integration tests, lint/format, and static typing.                                                                |

Do not add LangGraph, provider SDKs, embedding packages, vector libraries, document parsers, or cloud credential libraries in Phase 1. The provider protocol is a Python `Protocol`/typed callable and does not need a third-party package.

## Stub-provider contract

The stub is an in-process deterministic implementation selected explicitly by configuration (for example `AI_PROVIDER=stub`, which is the only accepted Phase 1 provider). Given a typed request and fixture input, it returns a fixed, schema-valid response or a deliberate typed failure selected by the test. It makes no HTTP/DNS calls, reads no production credential, does not use ambient cloud credentials, and never writes a business record. Tests assert the selected provider is `stub`; an unknown or production provider setting fails startup rather than falling back silently. Keep test fixtures synthetic and content-safe. Phase 1 does not expose user prompts or request creation.

## Ownership and release authority

The individual project owner confirmed ownership of all Phase 1 responsibilities before implementation. This table records the responsibility boundaries; no separate team is required for the local foundation.

| Responsibility                                                             | Accountable owner                    | Required boundary                                                                                                                                                            |
| -------------------------------------------------------------------------- | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| FastAPI service, settings, stub, health/readiness, error/log policy        | Individual project owner (confirmed) | Owns `apps/ai-service`; no business authorization or core-table writes.                                                                                                      |
| Alembic AI schema and migration review                                     | Individual project owner (confirmed) | Owns only `ai` schema. CI migration access is confined to the disposable test database; persistent AI database roles are a prerequisite before AI database integration.      |
| Express session resolver and auth tests                                    | Individual project owner (confirmed) | Owns `POST /internal/v1/session/resolve`, service-auth checks, cookie-only user auth, Origin/CSRF, current role/active/revocation checks, and focused API tests.             |
| Service credential issue/rotation, certificate authority, TLS verification | Individual project owner (confirmed) | Owns local synthetic credentials and trust files, bounded current/next rotation, and TLS verification tests. Production issuance and deployment remain environment-specific. |
| Private Compose networks and secret mounts                                 | Individual project owner (confirmed) | Keeps FastAPI unpublished, Nginx off the resolver network, and secrets/certificates runtime-mounted and excluded from Git/images.                                            |
| AI CI and disposable test database                                         | Individual project owner (confirmed) | Owns isolated PostgreSQL 17 `aegiscore_ai_test`, first-operation guard, locked Python toolchain, and focused AI job. Existing API CI retains its `aegiscore_test` guard.     |
| Release/security approval                                                  | Individual project owner (confirmed) | Reviews the Phase 1 evidence and owns the release decision; final PR checks must pass before approval.                                                                       |

## Task sequence

Each implementation task below gets its own commit. Do not combine tasks or push a later task before the earlier task is reviewed and verified. Before each future commit, verify the configured Git author is the approved `pavi3alnx` identity; preserve configuration rather than silently changing it. A single PR is created only after all Phase 1 tasks and release gates pass.

### Task 1 — Bootstrap the provider-free FastAPI service

- **Objective:** Add a minimal, typed FastAPI process with deterministic health/readiness, sanitized errors, and an explicit stub-provider contract.
- **Scope:** Create the folder structure, pinned Python/uv toolchain, locked dependency groups, settings validation, `/healthz`, `/readyz`, provider protocol/stub, and unit/security tests. No user-facing route, graph, database session, or model SDK.
- **Expected files/folders:** `apps/ai-service/pyproject.toml`, `uv.lock`, `.python-version`, `.dockerignore`, `app/main.py`, `settings.py`, `errors.py`, `providers/{protocol,stub}.py`, `tests/unit/`, `tests/security/`.
- **Dependencies:** Phase 0 design approval; named AI service owner; Python and uv versions selected. No other implementation task required.
- **Acceptance criteria:** Locked install succeeds offline from lock after dependency cache; app starts only with valid explicit stub configuration; health is content-free; readiness reports sanitized configuration state; invalid/unknown provider setting fails closed; no outbound request or secret is needed; no user/business route exists.
- **Targeted tests:** Health/readiness contract tests; invalid/missing settings; provider protocol schema and deterministic response; deliberate failure mode; patched network/socket test proves stub performs no outbound call; assert health/errors do not echo settings/secrets.
- **Security considerations:** No ambient cloud credentials; no request-body/access-token logging; bounded input/output; no arbitrary tools; image and source exclude `.env`, uv cache, bytecode, test artifacts, and secrets.
- **Commit suggestion:** `feat(ai): add provider-free FastAPI foundation`

### Task 2 — Establish Alembic ownership and the AI database safety guard

- **Objective:** Prove migrations can create/manage only the dedicated AI schema and make unsafe test targets fail before any database mutation.
- **Scope:** Configure Alembic with SQLAlchemy/psycopg, create the `ai` schema and Alembic version table only, add a fail-closed test DB identity guard, and test fresh migration plus upgrade behavior. Enforce the identity check in Alembic's connection path too, so a migration command's first SQL statement is `SELECT current_database()` before schema setup or version-table access. Do not add Phase 2/3 tables or pgvector.
- **Expected files/folders:** `apps/ai-service/alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, `alembic/versions/<initial_ai_schema_revision>.py`, `app/db/` only if migration URL parsing needs a typed helper, `tests/integration/test_database_guard.py`, `tests/integration/test_migrations.py`.
- **Dependencies:** Task 1 for locked toolchain; migration owner/role assigned. Can proceed in parallel with Task 3 after ownership approval.
- **Acceptance criteria:** AI migrations target an explicitly configured migration URL and the `ai` schema only; no Prisma/public business object is altered; every database-backed AI test's first DB operation is `SELECT current_database()` and it requires exactly `aegiscore_ai_test`; Alembic independently executes the same identity query as its first SQL statement before schema/version-table access; mismatch fails with a clear error before migration, fixture setup/cleanup, reads, or writes; a pure guard test proves `aegiscore_ai_test` is accepted and another name rejected without connecting to a development DB; fresh upgrade and repeat upgrade are safe/idempotent.
- **Targeted tests:** Pure accepted/rejected identity tests; integration hook-order test; wrong-database Alembic invocation fails before schema/version-table mutation; fresh empty disposable DB upgrade; second no-op upgrade; verify public schema tables and sample marker rows are unchanged; upgrade a disposable restored copy only (never the existing Compose volume).
- **Security considerations:** Migration credential is separate from AI runtime credentials and API `DATABASE_URL`; tests refuse absent/unknown identity; no fallback to Compose database; migration has no authority over public schema objects.
- **Commit suggestion:** `feat(ai): add isolated Alembic schema and test guard`

### Task 3 — Implement the future Express session resolver

- **Objective:** Add the documented internal identity-resolution operation without changing existing login, `/users/me`, bearer-token clients, or business endpoints.
- **Scope:** Add `POST /internal/v1/session/resolve`, fixed service ID/key-ID/credential checks before user authentication, cookie-only `__Host-aegiscore` authentication, exact Origin/CSRF validation, revocation/active/current-role checks, minimal no-store response with `validUntil <= min(now + 30s, session expiry)`, rate limit, and generic failure responses. Keep the resolver off public `/api` and Nginx routes.
- **Expected files/folders:** `apps/api/src/app.ts`, `src/lib/config.ts`, `src/modules/auth/auth.ts` or a narrowly extracted auth helper, new `src/modules/internal/session-resolver.ts`, `apps/api/.env.example`, `apps/api/tests/internal-session-resolver.test.ts`, `apps/api/package.json` only if a focused test script is needed, `.github/workflows/ci.yml` only to invoke that test.
- **Dependencies:** Express/API owner; approved service header/key-ID contract and key rotation plan. Can be developed independently from Tasks 1–2. Public service listener/TLS wiring is Task 4.
- **Acceptance criteria:** Missing/invalid service credential is rejected before user-cookie resolution; bearer-only requests cannot resolve; expired/revoked/inactive sessions fail; current roles are loaded on every successful call; Origin and CSRF are exact; response contains only the documented minimal context and is not cacheable; resolver is not mounted under public Nginx/API path; current API routes and bearer client behavior remain unchanged.
- **Targeted tests:** New resolver integration suite under existing API `aegiscore_test` guard: missing/invalid/current-next credentials, cookie required, bearer rejected, expired/revoked/inactive session, missing/wrong Origin/CSRF, role change reflected immediately, minimal response/no-store, rate limit, no secret in response/error/log capture. Existing `test:auth` and API typecheck/format checks remain the regression baseline.
- **Security considerations:** Constant-time credential comparison, high-entropy runtime secret, non-secret key ID, current/next overlap no longer than the design limit, no user identity accepted from body/headers, no full cookie/credential/CSRF logging, resolver cannot substitute for Express authorization at later submission.
- **Commit suggestion:** `feat(api): add private AI session resolver`

### Task 4 — Add verified service-to-service TLS and credential delivery

- **Objective:** Make the FastAPI-to-Express resolver call authenticate the service and user session over verified TLS with bounded failure behavior.
- **Scope:** Add a fixed-path async/sync HTTP client in FastAPI, CA/certificate configuration and verification, service credential/key-ID loading from runtime-mounted secrets, timeout and response validation, redaction, and a dedicated internal Express HTTPS listener or equivalently reviewed TLS termination boundary. Keep existing Nginx-to-public-Express traffic unchanged.
- **Expected files/folders:** `apps/ai-service/app/auth/express_client.py`, settings and tests; `apps/api/src/server.ts` plus a dedicated internal TLS server/module if needed; `apps/api/src/lib/config.ts`; runtime secret/certificate example documentation with placeholders only; TLS integration tests. Do not store actual keys/certs in repository.
- **Dependencies:** Tasks 1 and 3; security/platform owner must provide cert/CA and current/next credential procedure. Task 5 mounts the runtime secret and connects networks.
- **Acceptance criteria:** Client accepts only the configured Express origin and fixed resolver path; verifies server certificate and hostname; does not follow redirects; sends only cookie, exact Origin/CSRF, approved service headers, and correlation ID; response lifetime/status is validated; timeout/5xx fails closed; invalid CA/hostname and missing credential fail; no HTTP fallback; secrets are never embedded in image/environment example or emitted in logs.
- **Targeted tests:** Mock transport verifies exact allowed URL/headers and redirect refusal; TLS tests with trusted and untrusted test CA/hostname; invalid/missing credential, timeout/5xx, malformed response, and redaction tests; Express listener binds only to intended container interface/port.
- **Security considerations:** Verified TLS is mandatory even on Compose's private network; service credential is not the JWT secret; private networking is defense in depth, not a TLS replacement; rotation must support bounded current/next overlap and fail closed.
- **Commit suggestion:** `feat(ai): secure internal resolver transport`

### Task 5 — Wire FastAPI and resolver into Compose private networking

- **Objective:** Run the service foundation locally without publishing FastAPI or exposing internal resolver paths through Nginx, while preserving the running application’s persistent database and existing services.
- **Scope:** Add FastAPI image/service, readiness/health check, dedicated internal resolver network shared only by FastAPI and Express, internal TLS port, runtime-mounted service credential and CA/cert files, and safe startup dependencies. Keep current `db`, `migrate`, `seed`, `api`, `web`, `aegiscore-postgres` volume, published ports, and Nginx `/api/` behavior. No `/ai/` proxy.
- **Expected files/folders:** `apps/ai-service/Dockerfile`, root `docker-compose.yml`, `.gitignore` only if new local secret paths need explicit exclusion, `.env.docker.example` with names/placeholders only, and `docs/database.md` or a short AI local setup section for non-secret role/secret provisioning.
- **Dependencies:** Tasks 1 and 4; platform/container owner; confirmed Compose-compatible TLS cert/CA delivery. Task 2 migration can be wired as a separate one-shot service only after dedicated migration credentials are provisioned; never reuse API credentials.
- **Acceptance criteria:** `docker compose config` succeeds with documented placeholders; FastAPI has no `ports:` host mapping and is unreachable from host; Nginx is not on the resolver network and has no resolver route; FastAPI resolves Express only on its fixed internal TLS endpoint; health/readiness gates resolver-dependent traffic; the existing API/web health and `/api/` route continue working; existing named volume is neither deleted nor renamed; no secret is in image layers, tracked files, or logs.
- **Targeted tests:** Compose config validation; build only the AI image and existing API/web images; inspect network membership/host bindings; container-level reachability checks (Nginx cannot reach resolver listener, FastAPI can reach the TLS listener); invalid CA/credential startup/traffic test; verify current API/web and database volume remain operational.
- **Security considerations:** `internal: true` resolver network with only API/FastAPI membership; Nginx cannot send caller-forged identity/service headers to the internal route; Docker secrets or equivalent mounted secret files; no actual credentials in reports; do not run `down -v` or recreate named volumes destructively.
- **Commit suggestion:** `feat(docker): add private AI service network`

### Task 6 — Add focused AI CI and disposable database coverage

- **Objective:** Continuously validate the new Python foundation and migrations without rerunning unrelated web/API suites or touching the Compose development database.
- **Scope:** Add a separate AI CI job with pinned Python/uv, locked sync, lint/format/type checks, unit/security tests, an isolated PostgreSQL 17 service named `aegiscore_ai_test`, fresh Alembic migration tests, container build, dependency audit, and secret scan. Add only the focused resolver test step to the existing API job; retain all current web/API steps and coverage.
- **Expected files/folders:** `.github/workflows/ci.yml`, `apps/ai-service/pyproject.toml`, `uv.lock`, AI tests, `.dockerignore`; optional CI config under `apps/ai-service/` only if a selected tool requires it.
- **Dependencies:** Tasks 1–3; Task 4 transport unit tests can run without Compose. Can be prepared in parallel with Task 5 but integration should wait for Task 5.
- **Acceptance criteria:** AI job provisions a disposable PostgreSQL 17 instance/database distinct from the API job and Compose DB; each AI DB suite first queries `current_database()` and refuses any name except `aegiscore_ai_test` before any other database action; migration tests are fresh and repeatable; no pgvector; Python lock is enforced; only AI/resolver-focused checks are added, with existing CI jobs unchanged otherwise; no production API key or real secret is required.
- **Targeted tests:** `uv sync --locked`; Ruff check/format; mypy; pytest unit/security; DB guard accepted/rejected unit tests; migration integration tests against the disposable DB; build AI container; dependency and secret scans. Existing API job runs only its newly added resolver suite in addition to its pre-existing test commands.
- **Security considerations:** Test DB URL comes only from CI's disposable service; job must not load root `.env` or Compose secret files; failure message identifies expected/actual database name without printing connection URL/credentials; no test seeds or connects to `aegiscore_app`/development.
- **Commit suggestion:** `ci(ai): add isolated service checks and test database`

### Task 7 — Verify cross-service security and migration release gates

- **Objective:** Prove the Phase 1 trust boundary and operational safety end to end before Phase 2 depends on them.
- **Scope:** Add focused integration/security tests and a reviewed checklist for resolver transport, network reachability, service credential rotation, startup/readiness, migration ownership, logs, and existing API regression. No request creation or provider integration.
- **Expected files/folders:** `apps/ai-service/tests/integration/`, `apps/ai-service/tests/security/`, `apps/api/tests/internal-session-resolver.test.ts`, `.github/workflows/ci.yml`, `docs/AI-PHASE-1-IMPLEMENTATION-PLAN.md` only if acceptance evidence/commands need to be recorded (otherwise avoid changing docs beyond implementation status in a later update).
- **Dependencies:** Tasks 1–6; named security/platform and API owners must review evidence.
- **Acceptance criteria:** Direct host access to FastAPI fails; Nginx cannot reach internal resolver; forged user/service identity headers are ignored/rejected; missing/invalid/rotated credentials fail closed; expired/revoked sessions and CSRF errors stop before identity is issued; role changes are reflected; TLS validation cannot be bypassed; resolver timeout/5xx returns safe failure; AI identity guard runs before any fixture/migration mutation; existing application services and database volume are unchanged; log capture contains no secret/session material.
- **Targeted tests:** Compose network security smoke test; API/FastAPI resolver contract tests; rotation overlap/retirement tests; provider-stub no-network tests; fresh migration and disposable-volume-copy upgrade checks; existing API health/login/workflow smoke tests only as regression checks (not a second full suite).
- **Security considerations:** Test secrets/certificates are ephemeral and synthetic; never print credentials or request cookies; do not test destructive migrations against the current development volume; any failed trust, DB identity, or secret-redaction check blocks Phase 1 completion.
- **Commit suggestion:** `test(ai): verify Phase 1 trust and migration gates`

## Dependency order and parallel work

```text
Owner assignments and Python/uv pin decisions (precondition; no code commit)
          |
          +--> Task 1: FastAPI/stub ----+
          |                            +--> Task 4: TLS client/listener --> Task 5: Compose private wiring --+
          +--> Task 2: Alembic/DB guard |                                                        |           |
          +--> Task 3: Express resolver + focused API tests                                     +--> Task 7
                           |                                                                    |
                           +-------------------------> Task 6: focused CI -----------------------+
```

Tasks 1, 2, and 3 can be developed independently after the relevant owners/decisions are assigned. Task 4 requires the Task 1 client settings and Task 3 endpoint/header contract. Task 5 requires the TLS boundary and secret mount design from Task 4. Task 6 can be developed alongside Tasks 4–5 once Task 1–3 interfaces and tests exist; its container/network checks should land after Task 5. Task 7 is the final integration/release gate and depends on all prior tasks. Each task lands in its own commit in the order shown; no commit is pushed before the task is verified/reviewed.

## Focused CI design

- Keep the current `web` job unchanged.
- Keep the existing API job's PostgreSQL `aegiscore_test`, guard, Prisma generation/migrations, and all current API suites unchanged. Add only the dedicated Express resolver test command (or include that test in the existing auth command without rerunning unrelated API suites).
- Add one `ai-service` job with PostgreSQL 17, a separate database exactly named `aegiscore_ai_test`, and no pgvector. Do not point either the job or migration commands at Compose's `aegiscore_app` database.
- Run locked Python sync, formatting/lint, static typing, unit/security tests, AI DB identity guard, Alembic fresh/repeat migration tests, image build, dependency audit, and secret scan. Avoid rerunning frontend tests or all API suites from this job.
- Run an existing-volume upgrade test only against a disposable backup/restore or volume copy in an isolated job/environment. Never mount or mutate the developer's Compose volume in CI or local verification.
- Use synthetic test data and fake provider behavior only. No production provider credentials, API calls, user chat content, or production-derived fixture examples.

## Security and migration release gates

Do not declare Phase 1 complete until all of these pass:

1. The Express resolver verifies its service credential before resolving a cookie, accepts cookie auth only, validates exact Origin/CSRF, revocation, active user, and current roles, and returns only minimal short-lived context. Express public routes and bearer clients still pass their existing tests.
2. FastAPI verifies TLS hostname/CA, calls only the fixed resolver URL/path, sends only approved headers, rejects redirects, fails closed on timeout/errors, and redacts credentials/cookies/CSRF from all logs/traces.
3. Compose has no FastAPI host port; Nginx cannot reach the resolver network/path; no `/ai/` route is exposed; existing API/web/PostgreSQL resources remain intact.
4. Credential/certificate issuance and current/next rotation are documented and tested. Secrets are mounted at runtime, excluded from Git and images, and never logged. No Express JWT signing secret reaches the AI container.
5. Alembic owns only the `ai` schema, uses a dedicated migration identity, does not alter public Prisma objects, and has a separately provisioned runtime role before any Phase 2 persistence. Fresh migrations and disposable-copy upgrade/restore pass.
6. Every database-backed AI test's first database operation is the exact identity query and rejects any name other than `aegiscore_ai_test` before all setup/fixture/cleanup/migration work. API test guard still requires `aegiscore_test`.
7. CI uses locked dependencies, PostgreSQL 17 without pgvector, synthetic data, and no paid model/API secrets. Security tests for direct access, forged headers, credential failures, expired/revoked sessions, CSRF, role changes, resolver failure, and log redaction pass.

## Ownership gaps and implementation blockers

There is no remaining Phase 1 owner or toolchain-selection blocker. The individual project owner accepted all Phase 1 responsibilities, and Python `3.13.18` plus `uv` `0.14.0` are pinned in the service, image, and CI configuration.

The local foundation uses owner-generated synthetic service credentials and an internal CA/leaf certificate mounted at runtime. Production secret-manager, certificate-authority, and deployment provisioning are environment-specific and must be approved before production deployment; they are not claimed as complete by this local Compose implementation.

The AI service has no database credentials and does not connect to the persistent Compose database. AI migrations are exercised only in the isolated disposable PostgreSQL 17 `aegiscore_ai_test` CI/test environment. Before any later phase connects to a persistent AI database, provision a separate migration identity and restricted AI runtime identity, with grants limited to the `ai` schema. Never reuse Prisma/API credentials or apply destructive tests to the existing Compose volume.

No amount/currency, production-provider, retention-duration, evaluation-threshold, pgvector, or Phase 2 business approval blocks this provider-free foundation. Those remain later-phase gates.

## Task 7 release-gate evidence

Task 7 reviewed the existing focused tests from Tasks 1, 3, and 4 and recorded
the live Compose boundary checks below. Those suites already cover the Task 7
resolver, rotation, failure, redaction, TLS, and stub requirements, so no
duplicate test cases were added.

| Gate                                         | Evidence and result                                                                                                                                                                                                                                                                                                                                                                    |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python toolchain and AI unit/security checks | Python `3.13.18`; `uv sync --locked --all-groups`; Ruff check/format; mypy; 32 unit tests passed.                                                                                                                                                                                                                                                                                      |
| AI database identity and migrations          | Disposable PostgreSQL 17 only, database `aegiscore_ai_test`; guard unit tests accept only that exact identity; integration fixture and Alembic each check identity before other SQL; fresh and repeat migration test passed. Data directory was verified as one tmpfs mount, with no host port or persistent overlap.                                                                  |
| Express resolver and rotation                | `npm run test:internal-session`: 13 tests passed against a separate disposable PostgreSQL 17 `aegiscore_test`; current/next, retired/expired credentials, forged identity fields, cookie-only auth, expiry, revocation, CSRF, current role reload, safe errors, and redaction were exercised.                                                                                          |
| Existing API regressions                     | `npm run test:auth`: 14 tests passed; `npm run test:workflow`: 14 tests passed. Both ran after migrations and synthetic fixture seeding against a fresh disposable PostgreSQL 17 `aegiscore_test`.                                                                                                                                                                                     |
| TLS transport                                | `npm run test:internal-transport`: 2 tests passed. Python resolver tests cover fixed path, allowlisted headers, no redirects, timeout/5xx, CA/hostname/expiry checks, and redaction.                                                                                                                                                                                                   |
| Stub and database failure boundaries         | Stub no-network test passed. AI tests prove `SELECT current_database()` is first and wrong database names fail before migration work.                                                                                                                                                                                                                                                  |
| Compose isolation and live health            | AI/API have no host port bindings; AI is only on the internal resolver network, API is on both networks, and web/PostgreSQL are not on the resolver network. A probe from the web/default network could not connect to the resolver. Direct host access to FastAPI failed. API, AI, web, and existing PostgreSQL remained healthy; the existing PostgreSQL container ID was unchanged. |
| Image, dependency audit, and secrets         | Production AI image built; `uv audit` found no known vulnerabilities or adverse statuses; redacted Gitleaks scans of AI source and the changed workflow found no leaks.                                                                                                                                                                                                                |
| Existing-volume AI upgrade                   | Not applicable to this foundation: no AI-owned schema or checkpoint tables existed in the Compose volume before Phase 1. The existing application database/volume was not copied or modified. Revisit upgrade/restore testing when an AI schema with existing data is introduced.                                                                                                      |
| GitHub Actions                               | The feature-branch push does not trigger this workflow (push trigger is `main`; PR trigger is enabled). The focused local checks above passed. The final PR must run and pass the new AI job and existing web/API jobs before Phase 1 is approved.                                                                                                                                     |

## Completion and handoff

After Tasks 1–7 and the release gates pass, capture the exact local/CI commands and test evidence in the implementation report, verify `git status` contains only intended Phase 1 changes, and open one PR. Keep each task in its own prior commit and push each verified task commit separately as requested by the project workflow. The individual project owner reviews the final PR and CI results; do not merge without the owner approval. Phase 2 begins only after the Phase 1 foundation and the separate Phase 2 product/privacy/provider/evaluation approvals are complete.
