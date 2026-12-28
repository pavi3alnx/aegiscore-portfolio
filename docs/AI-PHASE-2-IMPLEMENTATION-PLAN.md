# AegisCore AI Phase 2 Implementation Plan

## Purpose

This plan breaks the proposed conversational request creation design into reviewable implementation tasks. It is not authorization to implement or enable a production model. Phase 1 must remain functional, and each task must be verified before its own commit. The architecture and security gates in [AI-PHASE-2-ARCHITECTURE.md](AI-PHASE-2-ARCHITECTURE.md) and [AI-PHASE-2-SECURITY-REVIEW.md](AI-PHASE-2-SECURITY-REVIEW.md) apply to every task.

## Phase boundary

Included: authenticated requester conversations, structured extraction, missing/conflicting field clarification, immutable draft versions, explicit review and confirmation, safe idempotent submission through Express, persistence in the AI-owned schema, focused UI, tests, and evaluation governance.

Excluded: RAG, embeddings, pgvector, policy ingestion, Risk Agent, Audit Agent, automatic approvals/rejections, arbitrary tools, and any direct AI write to Express business tables. The Phase 1 stub remains default until separate provider approval.

## Decisions required before user-data/provider release

1. Product owner approves amount and currency semantics, locale, and the four-field contract for both `EXPENSE` and `ACCESS`.
2. Project owner approves message/draft/run retention and deletion periods and privacy basis.
3. Project owner approves provider/model, region, data terms, training settings, budget, fallback, and limits before a live provider is enabled.
4. Evaluation owner (project owner unless reassigned) approves dataset ownership, labels, locked split, coverage, and numeric release thresholds.
5. API owner (project owner in this individual project) approves same-owner exact-receipt replay before the current REQUESTER role check for ambiguous submission recovery. This is required because current Express route/middleware checks the role before looking up a receipt.
6. Confirm or set bounded active conversation, turns, model calls, token, run concurrency, message size, and per-user rate limits. Until numeric values are approved, implementation may use conservative documented configuration defaults for local tests only; production/provider activation is blocked.

## Task 1 — Typed conversational domain and deterministic extraction contract

**Objective:** Define and validate the Phase 2 domain and untrusted model-output shapes without changing request business behavior.

**Scope:** Strict Pydantic types for request fields, field candidate/provenance/evidence, missing/ambiguous/conflict state, extraction result, conversation/draft status enums, and exact conversion to the existing Express payload. Implement a deterministic stub extractor for synthetic inputs. Keep provider selection at `stub`.

**Expected files/folders:** `apps/ai-service/app/conversations/models.py`, `app/conversations/validation.py`, `app/conversations/extraction.py`, provider stub additions under `app/providers/`, unit tests in `tests/unit/test_request_models.py` and `test_extraction.py`.

**Dependencies:** Phase 1 provider protocol and approved existing Express payload. Product decisions about currency are not allowed to expand the payload; unresolved amount semantics must be surfaced as an approval gate.

**Acceptance criteria:** Extra fields rejected; amount stays string and conforms to Express grammar; unknown remains null; conflicts preserve all candidates/evidence and remain unresolved; direct edit and extraction provenance differ; evidence references are verified against canonical message spans; only `{type, category, reason, amount}` can be produced for Express; stub has no network/DB access.

**Targeted verification:** `uv run ruff check app/conversations tests/unit`; `uv run ruff format --check app/conversations tests/unit`; `uv run mypy app`; `uv run pytest tests/unit/test_request_models.py tests/unit/test_extraction.py tests/unit/test_stub.py`.

**Security considerations:** Provider output is untrusted. Validate allowlists and evidence offsets in code. Do not let prompt instructions determine authorization or whether required fields are accepted.

**Commit suggestion:** `feat(ai): define structured request draft models`

## Task 2 — AI-owned conversation persistence and lifecycle migrations

**Objective:** Persist conversation, messages, immutable draft versions, and run/attempt metadata in the AI-owned `ai` schema with enforced lifecycle invariants.

**Scope:** Add Alembic revisions only under `ai`; add async or sync persistence/repository layer using a separate restricted AI runtime DB identity; implement owner-scoped reads, per-conversation row lock/CAS, unique message sequence/client ID, immutable draft versions, independent state machines, UTC idle/absolute TTL fields, and idempotent conditional cleanup. Do not add LangGraph checkpoint persistence unless a reviewed resume requirement proves it necessary.

**Expected files/folders:** `apps/ai-service/alembic/versions/` new revision; `app/db/` AI repository/session modules; `app/conversations/state.py`; `tests/integration/test_conversation_migrations.py`, `test_conversation_repository.py`; `tests/unit/test_lifecycle.py`.

**Dependencies:** Task 1 model contract; owner-approved retention and limit values before production collection. CI's exact `aegiscore_ai_test` first-operation guard and Phase 1 migration pattern remain mandatory.

**Acceptance criteria:** Fresh and repeat Alembic migrations succeed in disposable PostgreSQL 17; no `public` objects are changed; role grants are limited to required `ai` objects; one conversation maps to one logical request; immutable versions cannot be edited; all allowed/forbidden transitions are tested; cleanup cannot delete/expire unresolved submissions; owner checks happen on every access; first DB SQL is identity guard.

**Targeted verification:** `uv run pytest tests/unit/test_lifecycle.py`; `AI_MIGRATION_DATABASE_URL=... AI_MIGRATION_EXPECTED_DATABASE=aegiscore_ai_test uv run alembic upgrade head` only in disposable DB; `uv run pytest tests/integration/test_conversation_migrations.py tests/integration/test_conversation_repository.py`; verify schema/table/index/grant inventory and rerun upgrade for idempotency.

**Security considerations:** Never use Prisma/API DB credentials. Avoid raw message content in operational records. Use owner-scoped queries and conditional state updates; test cross-user denial and lock races.

**Commit suggestion:** `feat(ai): persist owned conversations and draft versions`

## Task 3 — Express submission reconciliation contract

**Objective:** Make the existing Express request API safe for exact same-owner receipt replay after an ambiguous result, without changing business validation or allowing a new request without current authorization.

**Scope:** Review and implement the approved same-owner receipt-before-role-check behavior for a valid authenticated active session, matching requester, downstream key, and exact payload hash. Keep CSRF/Origin and current authentication. A mismatched payload remains conflict; an unseen key still requires active `REQUESTER`. Return only the existing requester's prior receipt result. Preserve receipt/request/audit transaction atomicity.

**Expected files/folders:** `apps/api/src/modules/requests/routes.ts`, `submission.ts`, focused tests under `apps/api/tests/` or the existing API test location, and any route documentation needed to state the invariant. Do not edit Prisma schema unless inspection proves existing receipt fields insufficient; if it does, stop for architecture review rather than broadening schema.

**Dependencies:** Owner approval of this narrow replay contract; Phase 1 auth and submission receipt. This task can be tested independently from FastAPI.

**Acceptance criteria:** Same active user with exact existing key/payload receives the prior receipt even if REQUESTER role was removed after the initial commit; a new key is denied without current role; different payload/key reuse conflicts; revoked/expired/inactive identity fails closed; parallel same-key calls create one request, one set of assignments, one business audit, and one receipt; existing bearer and normal cookie API behavior remains covered.

**Targeted verification:** Focused Express submission/auth tests; API typecheck; API formatting; isolated `aegiscore_test` database identity guard; existing request workflow regression test. Never use Compose development DB.

**Security considerations:** Receipt lookup must be scoped by authenticated requester and key, occur only after active session and CSRF validation, compare canonical payload hash, and expose no other user's data. Do not turn an old receipt into permission to submit a new request.

**Commit suggestion:** `fix(api): reconcile owned idempotent request receipts`

## Task 4 — AI conversation API, run idempotency, and orchestration

**Objective:** Add owner-authenticated FastAPI conversation, message, draft edit, confirmation, and cancellation routes with bounded orchestration and persisted replay behavior.

**Scope:** Implement `/ai/v1` route contracts from the architecture; call Phase 1 Express resolver for each operation; enforce requester role and ownership; implement per-conversation lock/fencing, client request/message ID replay, configurable limits, run records, bounded transient retries, safe errors, extraction/clarification, and `READY` review. Implement confirmation CAS and server-owned Express key/payload persistence before submission. Do not automatically confirm.

**Expected files/folders:** `app/conversations/` service/routes/schemas; `app/api/` dependencies/errors/router as appropriate; `app/auth/` narrowly fixed submission client operation; tests under `tests/unit/`, `tests/integration/`, and `tests/security/`.

**Dependencies:** Tasks 1–3. Must use the existing Phase 1 TLS resolver trust material and the Express replay contract. Provider remains stub unless all provider approvals are done.

**Acceptance criteria:** Browser cannot supply Express key; confirm binds an immutable READY version; atomic uniqueness yields exactly one persisted key/payload; concurrent confirm/recovery reuse them; unknown outcome stays protected; Express is final validator/authorizer; explicit user confirmation is mandatory; duplicate messages/runs/assistant responses do not multiply; owner/isolation and limits are enforced.

**Targeted verification:** Unit state/idempotency/failure tests; FastAPI ASGI tests for every proposed route; disposable PostgreSQL concurrency tests; mock Express contract tests; resolver, CSRF, replay, role-change, timeout, payload-mismatch and log-redaction tests; Ruff, mypy, locked sync.

**Security considerations:** No generic proxy, no model tools, no arbitrary URLs, no direct public-schema access. Redact cookie/CSRF/service key/downstream idempotency key and content. Ensure an unknown response cannot be converted to a fresh key by cancellation, TTL cleanup, worker crash, or user retry.

**Commit suggestion:** `feat(ai): add idempotent conversational request API`

## Task 5 — Nginx and Compose private AI browser ingress

**Objective:** Route same-origin browser AI requests through Nginx while retaining FastAPI's private resolver boundary and existing services.

**Scope:** Add `ai-browser` internal network membership for Nginx and FastAPI, explicit Nginx `/ai/v1/` proxy to FastAPI, readiness/dependency checks, bounded body/timeouts, safe forwarded headers, and no FastAPI host port. Keep Nginx outside `ai-resolver`. Do not disturb the named PostgreSQL volume or existing API/web routes.

**Expected files/folders:** `apps/web/nginx.conf`, `docker-compose.yml`, AI `Dockerfile` only if runtime config must change, `.env.docker.example` for names/placeholders only, Docker integration tests or scripts.

**Dependencies:** Task 4 route prefix and health/readiness contract. Network review may be prepared independently, but integration waits for routes.

**Acceptance criteria:** `docker compose config` succeeds without secret values in source; FastAPI has no host port; `/ai/v1` is same-origin and reaches FastAPI; Nginx cannot reach private Express resolver listener; existing `/api/`, web, API, DB health remain intact; no identity headers are trusted from browser; mounted secrets and TLS configuration unchanged.

**Targeted verification:** Compose config validation; AI image build; inspect container/network JSON and ports; HTTP smoke tests for `/ai/v1`, `/api/v1`, and health; negative network reachability check from Nginx; verify current volume identity and existing API/web health without stopping or deleting resources.

**Security considerations:** Proxy only fixed route prefixes. Strip/reject caller-supplied `X-Aegis-*` identity/service headers; forward only cookie, Origin, CSRF, content type, client request IDs, and required trace IDs. Bound request body, timeouts, and forwarded header sizes. Preserve CSP same-origin `connect-src`.

**Commit suggestion:** `feat(docker): route browser AI traffic privately`

## Task 6 — Requester conversational UI

**Objective:** Provide a clear requester-only conversation and explicit review/confirmation experience while preserving the existing manual form.

**Scope:** Add an AI-assisted route and service client using existing cookie/CSRF API conventions; render messages, clarification, unresolved conflicts, field provenance/evidence summary, current draft version, and an explicit review-and-submit action. Provide manual form fallback for unsupported, failed, expired, or rate-limited AI conversations. Never store tokens or downstream keys in browser storage.

**Expected files/folders:** `apps/web/src/features/ai-conversations/`, `services/ai.ts`, route/navigation/App wiring, focused component tests. Existing `NewRequestPage` remains operational and may link to the assistant but is not replaced.

**Dependencies:** Task 4 API contract; Task 5 Nginx route for browser integration. UI skeleton can be developed against mocked service responses in parallel after contracts are reviewed.

**Acceptance criteria:** Only requester role can enter AI flow; server still checks every request; user sees exact validated fields and conflicts; edit creates a new version; confirmation names a version and uses a client replay ID only; no automatic submission; reload restores owned conversation from server; errors and session expiry offer safe recovery; manual form remains available.

**Targeted verification:** Web typecheck and focused component tests for role guard, missing/contradictory fields, stale version, confirmation, duplicate replay, errors, session expiry, and manual fallback; existing frontend tests remain unchanged and pass.

**Security considerations:** Treat model text as untrusted and render escaped text; avoid HTML rendering. Keep CSRF in memory. Do not expose internal IDs, service details, provider diagnostics, or submission keys.

**Commit suggestion:** `feat(web): add requester conversation workflow`

## Task 7 — Evaluation, security regression, and release evidence

**Objective:** Establish repeatable synthetic evaluation and prove the cross-service request creation, privacy, concurrency, migration, and regression gates.

**Scope:** Add versioned synthetic development/evaluation data, approved labels/gates, focused AI CI, an exact disposable `aegiscore_ai_test` PostgreSQL 17 service with first-operation guard, and integrated security/functional tests. Add only focused Express tests to existing API CI. Do not add pgvector or provider secrets.

**Expected files/folders:** `apps/ai-service/tests/evaluation/`, versioned synthetic fixtures under `tests/fixtures/` (no production conversations), AI evaluation docs, `.github/workflows/ci.yml`, optional scripts under `scripts/` or AI package; API workflow additions only for focused resolver/submission tests.

**Dependencies:** Tasks 1–6. Numeric release thresholds and provider-enabled test plan require owner approval; CI can verify stub and deterministic invariants before then.

**Acceptance criteria:** Development/evaluation splits are distinct and versioned; all labels and approved quantitative gates are present; zero unauthorized retrieval and zero ungrounded accepted draft values; database identity guard precedes fixture/migration SQL; fresh/repeat migration tests and disposable-copy upgrade checks pass; security suite covers forged headers, ownership, CSRF, replay races, role change, unknown outcomes, retry behavior, redaction, limits, Nginx topology, and manual fallback; existing web/API/approval functionality remains intact.

**Targeted verification:** `uv sync --locked`; `uv run ruff check`; `uv run ruff format --check`; `uv run mypy app`; focused pytest unit/integration/security/evaluation suites; fresh/repeat disposable PostgreSQL 17 migrations; API focused tests against disposable `aegiscore_test`; web typecheck/tests; `npm run format:check`; `docker compose config`; isolated Docker smoke/security checks; `git diff --check`; full existing CI on final PR.

**Security considerations:** Synthetic/de-identified fixtures only; no production API key in CI; no Compose development database; redact all sensitive data; CI gates block release on any authorization leak, unsupported accepted field, or unsafe unresolved attempt.

**Commit suggestion:** `test(ai): verify conversational request safety gates`

## Dependency order

```text
Owner decisions (amount/currency, retention, Express receipt replay, provider/evaluation gate)
      |
      +--> Task 1 typed domain and stub
      +--> Task 2 AI persistence/lifecycle (requires Task 1 types)
      +--> Task 3 Express exact-receipt reconciliation (independent; required before confirm)
                |
Task 1 + Task 2 + Task 3 --> Task 4 FastAPI API/orchestration
Task 4 --> Task 5 Compose/Nginx ingress
Task 4 + Task 5 --> Task 6 UI integration (mock UI work can start after Task 4 contract)
Tasks 1–6 + owner-approved evaluation gates --> Task 7 final verification/CI
```

Tasks 1 and 3 can be implemented independently. Task 2 depends on Task 1 schemas. UI mock work may run independently after its response contract is fixed, but integrated browser testing waits on Tasks 4 and 5. No confirmation feature ships until Task 3's replay behavior is approved and tested. Each successful task receives its own commit and verification record; task failure blocks dependent work. A final PR is created only after all tasks and CI pass; it is not merged without owner approval.

## Change and compatibility controls

- Preserve every Phase 1 resolver, TLS, credential rotation, startup health, AI DB identity guard, stub, and CI check.
- Add AI persistence only in `ai`; never alter Prisma models or public business tables for conversation state.
- Do not remove or change the existing manual form, public API bearer compatibility, approval behavior, audit history, or PostgreSQL volume.
- Use Alembic upgrade/rollback planning and disposable databases; never test destructive migration paths on the Compose database.
- Keep the external provider disabled until separate explicit owner approval and the approved evaluation gate.
