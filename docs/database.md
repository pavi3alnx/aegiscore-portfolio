# Database setup and verification

The API uses PostgreSQL, Prisma ORM 7.10.1, Node.js `>=22.12.0` (from the API package engine constraint), TypeScript, and the PostgreSQL driver adapter. PostgreSQL 18 was used for local verification; other versions have not been verified here.

`apps/api/package.json` temporarily scopes npm overrides to Prisma CLI dependencies: `@prisma/config` uses `effect@3.22.1`, and `prisma` uses `mysql2@3.25.0`. Prisma 7.10.1 pins earlier versions that have security advisories. Remove these overrides once a compatible Prisma 7 release includes the fixed dependencies and the Prisma packages are upgraded together.

## Safe local database setup

Use only a local PostgreSQL service. `aegiscore` is the development database, `aegiscore_demo` is the optional demo database, and `aegiscore_test` is reserved for integration tests. From `apps/api`, copy `.env.example` to `.env` and set:

- `DATABASE_URL` to the dedicated local database (percent-encode reserved characters in username/password components).
- `NODE_ENV=development`.
- `SEED_TARGET_DATABASE` to exactly match the database name in `DATABASE_URL`.
- A local-only `SEED_PASSWORD` only when the target is the isolated `aegiscore_test` database. It must not exceed bcrypt's 72-byte input limit.
- `JWT_SECRET`, `JWT_ISSUER`, `JWT_AUDIENCE`, and optionally `JWT_TTL_SECONDS` for API login.

The seed accepts only these local database names, verifies that `SEED_TARGET_DATABASE` matches the parsed URL, and requires `ALLOW_AEGISCORE_SEED=1` to seed `aegiscore`. The development reset has a separate confirmation flag and rejects non-loopback database hosts. Neither command prints the URL or credentials.

`apps/api/prisma.config.ts` loads `DATABASE_URL` from the environment and points Prisma at `prisma/schema.prisma`, `prisma/migrations`, and the seed command `tsx prisma/seed.ts`. The Prisma generator writes the client to `src/generated/prisma`. From a PowerShell prompt in `apps/api`, install and prepare an existing, explicitly selected local database as follows. `db:migrate` deploys checked-in migrations; it does not create a database, reset data, or use `db push`.

```powershell
npm ci
Copy-Item .env.example .env # only if .env does not already exist
# Edit .env locally; create the chosen PostgreSQL database beforehand.
npm run db:validate
npm run db:generate
npm run db:migrate
```

For the optional demo database, generate local credentials once if needed, then run seed with a process-local target confirmation. The target must match the database name parsed from `DATABASE_URL`:

```powershell
$env:SEED_TARGET_DATABASE = 'aegiscore_demo'
npm run db:demo-credentials # omit --rotate unless password rotation is intended
npm run db:seed
Remove-Item Env:SEED_TARGET_DATABASE
npm run demo:verify # requires the API to be running and uses the local credential file
```

For normal development database `aegiscore`, seed additionally requires process-local `ALLOW_AEGISCORE_SEED=1`; it upserts the ten demo users and creates no requests. For `aegiscore_test`, seed requires a local `SEED_PASSWORD` (bcrypt limit 72 UTF-8 bytes) and creates the four legacy integration users/requests as well as the demo users. Never point integration tests at a shared or production database.

### Package scripts

These commands are defined in `apps/api/package.json`:

| Script                   | Exact command                                                                                                                                                                                                                                                                                 | Purpose                                                                                                                     |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `db:validate`            | `prisma validate`                                                                                                                                                                                                                                                                             | Validate Prisma schema/configuration.                                                                                       |
| `db:generate`            | `prisma generate`                                                                                                                                                                                                                                                                             | Generate Prisma Client from schema.                                                                                         |
| `db:migrate`             | `prisma migrate deploy`                                                                                                                                                                                                                                                                       | Apply pending checked-in migrations.                                                                                        |
| `db:seed`                | `prisma db seed`                                                                                                                                                                                                                                                                              | Run the configured Prisma seed from `prisma.config.ts`.                                                                     |
| `db:demo-credentials`    | `tsx scripts/generate-demo-credentials.ts`                                                                                                                                                                                                                                                    | Create ignored local demo credential file; `--rotate` changes passwords.                                                    |
| `db:reset-development`   | `tsx scripts/reset-development.ts`                                                                                                                                                                                                                                                            | Destructive development-only reset; requires explicit CLI confirmation and guarded local target. Not part of routine setup. |
| `db:demo-reset-fixtures` | `tsx scripts/reset-demo-fixtures.ts`                                                                                                                                                                                                                                                          | Explicitly remove recognized fixture rows from the guarded demo database.                                                   |
| `demo:verify`            | `tsx scripts/verify-demo-logins.ts`                                                                                                                                                                                                                                                           | Verify generated demo credentials against the running login route without printing passwords.                               |
| `test:auth`              | `tsx --test tests/auth.test.ts`                                                                                                                                                                                                                                                               | Authentication and role authorization tests.                                                                                |
| `test:db`                | `tsx --test tests/database.test.ts`                                                                                                                                                                                                                                                           | Database constraints and seeded relationship tests.                                                                         |
| `test:workflow`          | `tsx --test tests/workflow.test.ts`                                                                                                                                                                                                                                                           | Request and approval workflow tests.                                                                                        |
| `test:hardening`         | `tsx --test tests/business-rules.test.ts`                                                                                                                                                                                                                                                     | Business-rule and concurrency hardening tests.                                                                              |
| `test:admin`             | `tsx --test tests/admin-requests.test.ts`                                                                                                                                                                                                                                                     | Admin request and reassignment tests.                                                                                       |
| `typecheck`              | `tsc --noEmit`                                                                                                                                                                                                                                                                                | API TypeScript check.                                                                                                       |
| `format:check`           | `prettier --end-of-line auto --check src/app.ts src/server.ts src/lib/config.ts src/lib/errors.ts src/lib/demo-users.ts src/modules/admin/_.ts src/modules/auth/_.ts src/modules/users/_.ts src/middleware/authorize.ts tests/_.test.ts scripts/_.ts prisma/seed.ts src/modules/requests/_.ts | API source formatting check.                                                                                                |

The seed is transactional and repeatable. On `aegiscore`, it upserts only the ten `example.com` demo users and their expected roles. It creates no requests there. `aegiscore_demo` receives four deliberate examples; `aegiscore_test` also receives its four legacy integration fixture users and requests. Ordinary seed never deletes data.

`npm run db:demo-credentials` creates `apps/api/.demo-credentials.txt`, which is ignored by Git. It stores ten unique secure 12-character passwords locally in role/email/password columns; the command never prints them. `--rotate` intentionally replaces all ten passwords; follow it with seed against the same confirmed local database. The database contains only bcrypt hashes.

`npm run db:reset-development -- --confirm-development-reset` requires `NODE_ENV=development`, `SEED_TARGET_DATABASE=aegiscore`, and a loopback database URL for `aegiscore`. It takes the workflow advisory lock and deletes requests, decisions, assignments, request audit events, receipts, revoked tokens, all user-role joins, and users outside the ten demo identities in one transaction. The audit append-only trigger is temporarily disabled only inside that transaction and re-enabled before commit. Role definitions and the ten expected identities are preserved. Create and validate a backup before running it.

To remove only known legacy fixture data from a demo database before replacing old fixture rows with the new demo examples, inspect the target and run `npm run db:demo-reset-fixtures -- --confirm-fixture-cleanup` with `DATABASE_URL` and `SEED_TARGET_DATABASE` both targeting `aegiscore_demo`. This explicit command refuses other database names and rolls back if fixture IDs/accounts are linked to unrelated records. Ordinary seed never performs cleanup.

## Schema and data integrity

The schema includes User, Role, UserRole, Request, ApprovalAssignment, ApprovalDecision, AuditEvent, RevokedToken, and SubmissionReceipt. Amounts use positive PostgreSQL `decimal(18,2)`. Request UUID is internal; a PostgreSQL sequence generates a unique display reference. UTC instants use `timestamptz(3)`.

Foreign keys restrict deletion. Unique constraints protect roles, request references, request-stage and request-approver assignments, one decision per assignment, and requester-scoped idempotency receipts. SQL checks protect positive amounts, stage and threshold consistency, terminal active-stage state and rejection reasons. Transactional service checks protect active approver eligibility, no self-approval, distinct approvers, sequential stages, last-active-admin retention, and pending-assignment role removal.

Request audit events include actor, action, request, timestamp and before/after workflow snapshots. Administrative role events use a separate table with actor and target user. Database triggers reject UPDATE, DELETE and TRUNCATE; no API mutation route exists. Prisma schema cannot express every SQL check or trigger, so use migrations and do not replace them with `db push`. The reassignment migration adds `APPROVER_REASSIGNED` and stores previous/new approver IDs in existing state snapshots without changing request audit protections.

## Verification commands

From `apps/api`, against a dedicated seeded test database only. Prepare the target explicitly; these commands mutate fixtures and the append-only audit history:

```powershell
npm run db:validate
npm run db:migrate
npm run db:seed
npm run db:seed
npm run demo:verify
npm run test:auth
npm run test:db
npm run test:workflow
npm run test:hardening
npm run test:admin
npm run typecheck
npm run format:check
```

The second seed run checks idempotency; verify the ten demo email count and fixture count remain unchanged. `demo:verify` posts each credential to the real login route and reports only the number verified. Authentication tests temporarily update fixture roles/status and restore them; workflow/hardening tests write append-only audit events and require an isolated database. Do not run these suites against production or shared data.

## Known limitations

The workflow advisory lock is intentionally coarse for the current workload. Submission receipts are retained indefinitely to preserve replay behavior. The process-local rate limiters need shared storage for multiple API instances. Production TLS, runtime-role grants and separate migration ownership require deployment-specific setup and review.

## Administrative audit migration

Migration `20261225010000_admin_audit_events` creates `admin_audit_events` with an actor FK, target-user FK, action enum, JSONB previous/new state, and UTC timestamp. Indexes support time-ordered, actor, and target queries. A dedicated trigger calls the existing append-only rejection function and blocks UPDATE, DELETE, and TRUNCATE. Role replacement writes this row inside the same transaction as the user-role replacement; rejected replacements roll back without an audit row. The existing request `audit_events` model, routes, and trigger are unchanged. No user activation/deactivation API exists yet.

## Docker Compose development stack

The root `docker-compose.yml` runs PostgreSQL 17 with a named persistent volume, a one-shot Prisma migration service, the API, and an Nginx frontend. API startup waits for migrations and database health. Nginx proxies `/api/` to the API on the same origin and serves the frontend CSP. The database host port defaults to 5433 to avoid colliding with a local PostgreSQL instance.

Copy `.env.docker.example` to root `.env`, change the local database password and set `JWT_SECRET` to at least 32 random bytes. Compose passes database credentials as separate fields; API and Prisma tooling URL-encode them when building the connection string, so URL-reserved characters are supported. Start using `docker compose up --build -d`. Then, once per fresh local volume, run `docker compose --profile seed run --rm seed`; credentials go to ignored `apps/api/.compose-data/demo-credentials.txt`. The Compose seed guard requires the internal host `db`, database name `aegiscore_app`, and explicit `ALLOW_COMPOSE_SEED=1`. Stop with `docker compose down`; the named volume persists. Compose does not publish PostgreSQL beyond loopback and does not put secrets in images.

The API image includes Prisma CLI so the dedicated migration service can run `prisma migrate deploy` before API startup. Do not use `prisma db push`; custom CHECK constraints and append-only triggers are migration-managed. The frontend image runs Nginx on port 8080 with a health endpoint and static security headers.

### AI service database identities

The AI service uses two independent PostgreSQL login roles. `aegiscore_ai_runtime` is mounted into FastAPI as a read-only Compose secret file; `aegiscore_ai_migrator` is mounted only into the one-shot `ai-migrate` service. Neither credential is the API/Prisma role, and neither role should be a superuser, database owner, role administrator, or member of the Prisma role. Compose connects the database and AI containers on the internal `ai-database` network. FastAPI does not join the general Compose network for database access.

Provision these identities additively in the selected Compose database. Do not drop, reset, or recreate the database or its volume. Use a trusted PostgreSQL administrator session and independently generated high-entropy passwords; enter them interactively or through an approved local secret manager rather than a command-line argument. The runtime role must have `CONNECT` on the configured database, `USAGE` on `ai`, `SELECT` and `INSERT` on `ai.conversation`, `ai.message`, `ai.draft_version`, `ai.ai_run`, `ai.client_request_replay`, and `ai.submission_attempt`, plus only the column-level `UPDATE` grants used by `ConversationRepository`. It must not have `DELETE`, schema `CREATE`, access to `ai.alembic_version`, or privileges on Prisma business tables. Set its role search path to `pg_catalog, ai`; do not make it a member of any broader role. PostgreSQL's built-in metadata visibility is not a business-table grant.

The migration role is separate and is used only by Alembic. It must not be available to FastAPI. A database administrator must provision the `ai` schema and make the migration role its owner before running either migration service. Alembic checks the target database first, then verifies that the schema exists; it does not create schemas. The migration role receives `CONNECT` on the database and `USAGE, CREATE` on `ai`, with no database-wide `CREATE`, no `public` `CREATE`, and no Prisma business-table privileges. This allows Alembic to create and alter objects only inside the schema it owns. The integration fixture follows the same bootstrap sequence after its first-operation identity guard.

For local Compose, store the two full PostgreSQL DSNs in these ignored files, with a newline-terminated value and no surrounding quotes:

| Identity  | Secret file                                               | Consumer                                                                  |
| --------- | --------------------------------------------------------- | ------------------------------------------------------------------------- |
| Runtime   | `apps/ai-service/.compose-data/ai-runtime-database-url`   | FastAPI via `AI_DATABASE_URL_FILE`                                        |
| Migration | `apps/ai-service/.compose-data/ai-migration-database-url` | `ai-migrate` and `ai-policy-migrate` via `AI_MIGRATION_DATABASE_URL_FILE` |

The tracked `apps/ai-service/.env.example` contains placeholders only. Compose sets `AI_MIGRATION_EXPECTED_DATABASE` to the configured database name and waits for the Phase 2 baseline job before starting FastAPI. The default `ai-migrate` service stops at revision `20261227_0002`, before any pgvector requirement. The vector-dependent migration is an explicit opt-in service and is not run by normal Compose startup.

For a Phase 3 database rollout, use a DBA-approved disposable target first:

1. Provision the restricted runtime and migration roles, the `ai` schema owned by the migrator, and both ignored DSN files. Do not copy credentials into shell arguments or logs.
2. Start only the approved PostgreSQL service and run `docker compose run --rm ai-migrate`. This applies only the Phase 2 baseline.
3. A DBA installs and verifies pgvector 1.0.0 in schema `ai`, then applies and checks the exact runtime function ACL. Alembic and the runtime role must not own or install the extension.
4. Run `docker compose --profile policy-migrations run --rm ai-policy-migrate`. The migration verifies extension schema/version and upgrades to head.
5. Only after migration verification may an operator enable policy routes and start the full application stack. Keep policy flags disabled until then.

Do not use the project Compose volume as an integration database. Existing-volume upgrade testing requires a separately approved backup, restore to a disposable copy, and collation/index review; this repository's CI database is fresh and does not substitute for that deployment gate. The DSNs are read from mounted files; do not print them, put them in logs, or add the ignored directory to Git. Restart/recreate only the required AI services after changing these files. Use distinct role passwords and do not share the Express JWT signing secret.

### Phase 3 disposable pgvector baseline

The AI CI and isolated disposable migration tests use the verified Linux AMD64
manifest `pgvector/pgvector:1.0.0-pg17-bookworm@sha256:35519c3e550002c96a1365dbca74da31f128f3fa26000fd69ed86f53c414b389`.
The image contains pgvector 1.0.0 extension files; it does not install the
extension into a database. Tests first apply the Phase 2 Alembic baseline to
the pre-created `ai` schema, then a separately guarded disposable-test DBA
bootstrap installs and verifies `vector` in `ai`, revokes the extension's
default `PUBLIC` function execution, and grants the runtime role only the
cosine-distance function needed by the Phase 3 query. The Phase 3 vector
migration then checks extension schema/version before creating vector objects.
Alembic never installs, updates, or removes extensions.

The existing Compose `db` service remains on its current PostgreSQL 17 Alpine
image and named volume. Do not switch it to Bookworm until a verified backup
and restore plus database/collation/index compatibility rehearsal succeeds on
a disposable copy. Do not use the Compose development database for AI
integration tests; those tests require the exact `aegiscore_ai_test` identity
guard as their first SQL operation.

### Task 3 policy schema and grants

The Phase 3 implementation branch adds Alembic revision `20261229_0003` after
the Phase 2 baseline. It requires the DBA-installed `vector` 1.0.0 extension in
the pre-provisioned `ai` schema and never installs or changes the extension.
Alembic must connect as the non-superuser owner of `ai`; it has no database-wide
`CREATE` and no `public` or Prisma-table privileges. Before applying this
revision in a deployment, provision the runtime role named by
`AI_RUNTIME_DATABASE_ROLE` (default `aegiscore_ai_runtime`) so the migration can
grant it the policy privileges. Alembic does not create that role or its
credentials.

Revision `20261229_0003` adds only AI-schema objects. The runtime role receives
`SELECT, INSERT` on policy documents, versions, category assignments/conflicts,
processing runs, chunks, embeddings, answer evidence, and policy admin events;
`SELECT` on embedding profiles; and column-level `UPDATE` on version lifecycle
fields (including `reviewed_by`) and processing-run status/lease/fencing fields.
It receives no `DELETE`, `TRUNCATE`, schema `CREATE`, migration-version access,
or public/Prisma access. Policy admin events and source/chunk content are
protected by grants and database guards. The Phase 3 migration does not grant
pgvector function execution; the separately guarded DBA bootstrap grants only
the exact cosine-distance function needed by the runtime.

The disposable PostgreSQL 17 integration test verifies fresh and repeat
migrations, policy objects and revision, the runtime allow/deny privilege
matrix, source and worker-fence lifecycle guards, and refusal to downgrade
populated policy data. No existing Compose service, database, or persistent
volume is changed by that test.
