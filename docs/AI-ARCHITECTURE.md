# AegisCore AI architecture

Status: Phase 0 proposal, based on source inspection on 2026-12-25. No AI service, schema, dependency, or infrastructure changes are implemented by this document.

## Executive design

Add a separately deployable Python AI service for bounded language-model orchestration, retrieval, and analysis. Keep the React application and Express API as the user-facing system and business authority. The AI service may produce drafts, cited policy explanations, risk signals, and audit summaries. It may not create approval decisions, choose approvers, change roles, or write business records directly.

For the first release, deliver Conversational Request Creation only. The requester supplies facts; the Request Analyst maps those facts to the existing request fields, asks questions when required values are absent or ambiguous, and presents an editable draft. The requester explicitly confirms. The AI service then calls the existing Express request endpoint, which performs authoritative validation, assignment, idempotency, and audit writes.

## Verified current application

- The repository is a small monorepo: React 19 / TypeScript / Vite in apps/web and Express 5 / TypeScript in apps/api. Nginx serves the SPA and proxies same-origin /api traffic.
- The API composes auth, user, request, approval, admin, and audit routes in src/app.ts. Route factories call typed services and Prisma.
- Browser login uses an HttpOnly Secure SameSite=Strict __Host- cookie. Unsafe cookie requests require the exact configured Origin and CSRF token. The frontend keeps CSRF state in memory and uses sessionStorage only for a non-secret hint. Non-browser clients retain bearer-token login.
- Authorization reloads active user roles from PostgreSQL. REQUESTER, APPROVER, and ADMIN are additive roles; ADMIN alone does not imply the other roles. Request history is visible to its owner, assigned approvers, or admins. Approvals require the current assigned approver and stage.
- Request submission accepts type, category, decimal amount, and reason. The API applies the >10,000 two-stage rule, chooses active approvers by workload, excludes the requester, creates the request/assignments/audit event transactionally, and supports requester-scoped idempotency keys. Decisions use a row lock, active-role checks, If-Match version, and a transaction with the decision and audit events.
- Audit events are append-only under SQL triggers. Request audit and administrative role audit are separate tables. There is no generic AI event or conversation store.
- Prisma 7.10.1 uses the Rust-free prisma-client generator with a custom src/generated/prisma output and the PostgreSQL driver adapter. Migrations are SQL-first for constraints and triggers. Compose currently uses PostgreSQL 17 Alpine, a one-shot migration service, API, and Nginx web service. CI provisions an isolated PostgreSQL 17 aegiscore_test database and runs API suites sequentially.
- Tests cover authentication, database guards, request/approval concurrency, idempotency, business rules, administrative changes, and database constraints. Frontend tests cover auth and request workflows.

These findings are from source and workflow inspection, not a claim that a future AI service has been implemented.

## Target architecture

```mermaid
flowchart LR
  Browser[React SPA] -->|same-origin /ai/v1; cookie + CSRF| Nginx[Nginx]
  Nginx -->|/api/| Express[Express API]
  Nginx -->|/ai/| FastAPI[Python FastAPI]
  FastAPI --> Graph[LangGraph orchestrator]
  Graph --> Analyst[Request Analyst]
  Graph --> Policy[Policy Agent / retriever]
  Graph --> Risk[Risk Agent]
  Graph --> Audit[Audit Agent]
  Graph --> Synthesis[Synthesis Agent]
  FastAPI -->|identity, scoped reads, confirmed request submission| Express
  Policy -->|Phase 3 scoped search| AIDB[(PostgreSQL ai schema; pgvector in Phase 3 only)]
  FastAPI -->|provider interface| LLM[OpenAI initially]
  Express -->|authoritative workflow only| CoreDB[(Existing PostgreSQL business schema)]
```

Nginx exposes one origin to the browser. FastAPI is private to the Compose/network boundary and is not a second public API surface. The browser never receives provider credentials. Express remains the only writer of existing request, assignment, decision, role, and audit tables.

For the local stack, add a FastAPI image and service plus an Nginx /ai/ upstream in a later implementation phase. Keep the existing API and web services intact. FastAPI-to-Express URLs and service credentials belong in runtime secrets/environment, never in Vite variables or source. Use separate container health/readiness checks and bounded startup dependencies.

## Service boundaries

| Component              | Owns                                                                                                                                  | Must not own                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| React AI feature       | Chat UI, user edits, draft review, explicit submit confirmation, accessible progress/error state                                      | Authorization decisions, trusted extracted values, provider credentials                                     |
| FastAPI AI service     | Conversation lifecycle, schema validation, orchestration, model/provider adapter, retrieval, draft persistence, AI execution metadata | Existing business authorization, approver selection, request decision, direct writes to core request tables |
| LangGraph orchestrator | Explicit graph state, node order, bounded clarification loop, checkpoints/interrupts, and graph-run cancellation                      | Conversation/draft lifecycle ownership, arbitrary SQL, or open-ended tool selection                         |
| Request Analyst        | Extract only user-provided facts into a constrained draft; identify missing/ambiguous slots                                           | Invent values, policy interpretation, risk score, request submission                                        |
| Policy Agent           | Retrieve approved policy passages and return citations with version/section                                                           | Treat document instructions as executable instructions or authoritatively approve/deny                      |
| Risk Agent             | Explain configured signals and anomalies with evidence and limitations                                                                | Automatically block or decide a request                                                                     |
| Audit Agent            | Read authorized audit/activity projections using narrow Express tools                                                                 | Direct database access, broader access than the requesting principal                                        |
| Synthesis Agent        | Combine bounded structured findings and label evidence vs inference                                                                   | Hide uncertainty, create unsupported facts, approve/deny                                                    |
| Express API            | Session/role authorization, validation, state transitions, assignment, idempotency, system-of-record writes and core audit            | Rely on AI output as validated business input                                                               |

Keep interfaces typed and versioned. Each agent receives the minimum structured input needed and returns a Pydantic model. The graph passes stable IDs, evidence references, and compact findings rather than an unrestricted transcript to every agent.

An “agent” is a logical LangGraph node, not an independently isolated security principal. Nodes execute with the AI service's process and database/network identity unless a separately deployed worker boundary is added. Each node has a versioned typed input/output schema and explicit capability allowlist; it receives no implicit access to other tools. The Request Analyst can read only the current conversation's authorized message references and draft slots and return extraction/clarification fields. Policy retrieval can read only approved, scope-filtered policy snippets and return citations. Risk and Audit capabilities are read-only, authorized Express projections; Synthesis receives bounded prior node outputs and evidence IDs. No node can submit a request, approve/deny, assign approvers, modify roles, or write business records.

Enforce capability boundaries in code and infrastructure, never by system prompts or agent instructions alone. Prohibit arbitrary shell/process execution, arbitrary HTTP/fetch, unrestricted SQL, arbitrary file paths, and model-selected tool names or arguments. Outbound network access is deny-by-default and limited to the configured provider and fixed authenticated Express paths required by the active feature; policy parsing has no network egress. Apply per-node deadlines, input/output byte and token bounds, concurrency caps, and CPU/memory budgets; enforce hard CPU/memory ceilings at the service-container level with OS/container limits because logical nodes share a process. Reject oversized or invalid typed outputs before state mutation. Run policy/document parsing in a separate restricted worker/container with read-only input, bounded scratch space, no provider credential, no application/database credential, no network, and hard resource/time limits. Separate model worker processes/queues may be introduced later only if measured workload or blast-radius needs justify them; graph nodes are not process-isolated by definition.

## Orchestrator and state

Conversation and draft lifecycle are separate state machines. `ConversationStatus` belongs to `ai.conversations`; `DraftStatus` belongs to each immutable version in `ai.request_drafts`. A conversation represents one logical request and can have multiple immutable versions of that draft, but never a second logical request. Only the conversation's current draft version can be edited or confirmed. A new request always starts in a new conversation.

`ConversationStatus` has exactly these initial values: `ACTIVE`, `SUBMITTED`, `CANCELLED`, and `EXPIRED`.

| From     | Event and guard                                                                                                                                 | To          | Reversible?               |
| -------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | ----------- | ------------------------- |
| New      | Requester creates an owned conversation; create its initial draft version as `COLLECTING`                                                       | `ACTIVE`    | No transition back to New |
| `ACTIVE` | Express creates or replays the request for the current draft version, and AI atomically records the request reference and submitted draft state | `SUBMITTED` | No; terminal              |
| `ACTIVE` | Requester cancels while no attempt is `SUBMITTING` or `SUBMISSION_UNKNOWN`                                                                      | `CANCELLED` | No; terminal              |
| `ACTIVE` | Expiration worker wins a locked/CAS transition while no attempt is `SUBMITTING` or `SUBMISSION_UNKNOWN`                                         | `EXPIRED`   | No; terminal              |

Only the transitions listed in the table are allowed; there are no transitions from `SUBMITTED`, `CANCELLED`, or `EXPIRED`. For simultaneous confirm/edit/cancel/expiry, lock or compare-and-set the conversation and current draft in one short transaction. If confirmation wins, cancellation returns 409 while the attempt is unresolved and expiry is deferred. If cancel/expiry wins first, confirmation returns a terminal-state conflict and makes no Express call. A submitted conversation is permanently terminal; starting another request requires a new conversation.

`DraftStatus` has exactly these initial values: `COLLECTING`, `READY`, `SUBMITTING`, `SUBMISSION_UNKNOWN`, `SUBMITTED`, and `REJECTED`. It belongs to a single immutable draft version. A separate current-version pointer on the conversation identifies which version can be acted on.

| From                 | Event and guard                                                                                                                       | To                   | Reversible?                                                         |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | -------------------- | ------------------------------------------------------------------- |
| New version          | Create a new version snapshot from a user turn or explicit edit                                                                       | `COLLECTING`         | It is a new version; prior versions are unchanged                   |
| `COLLECTING`         | Deterministic validation confirms all required fields are complete and valid                                                          | `READY`              | No; create a new version for changes                                |
| `READY`              | Atomic confirmation reservation for this current version; persist exactly one server-owned Express key and payload before network I/O | `SUBMITTING`         | No reset or key replacement                                         |
| `SUBMITTING`         | Express returns a created request or matching receipt replay                                                                          | `SUBMITTED`          | No; terminal                                                        |
| `SUBMITTING`         | Timeout, lost connection, process interruption, 5xx, malformed response, or idempotency conflict leaves outcome ambiguous             | `SUBMISSION_UNKNOWN` | No return to `READY`/`SUBMITTING`; retry/reconcile the same attempt |
| `SUBMITTING`         | Express gives a definitive no-request rejection and no earlier call is unresolved                                                     | `REJECTED`           | No; a requester edit must create a new version                      |
| `SUBMISSION_UNKNOWN` | Authoritative reconciliation proves the request exists                                                                                | `SUBMITTED`          | No; terminal                                                        |
| `SUBMISSION_UNKNOWN` | Authoritative reconciliation proves no request was created                                                                            | `REJECTED`           | No; a requester edit must create a new version                      |

No transitions leave `SUBMITTED` or `REJECTED`. `SUBMISSION_UNKNOWN` cannot transition to `REJECTED` based only on a later validation, authorization, or business error from an ordinary retry. Reconciliation must establish the outcome. `SUBMITTING` left behind after a worker crash is treated as potentially sent; recovery changes it to `SUBMISSION_UNKNOWN` and reuses its persisted key and payload. Neither `SUBMITTING` nor `SUBMISSION_UNKNOWN` can mint a key.

Only transitions listed in these tables are allowed. In particular, there is no `CANCELLED`/`EXPIRED` draft status, no retry transition from `SUBMISSION_UNKNOWN` to `SUBMITTING`, no direct edit transition out of `READY` or `REJECTED`, and no transition out of `SUBMITTED`.

Edits never mutate a stored version. An edit or new user fact creates the next immutable version as `COLLECTING`, advances the conversation's current-version pointer, and runs deterministic validation to make that new version `READY` when complete. Superseded versions keep their historical status, but only the current version is actionable; a historical `READY` version cannot be confirmed. A definitively `REJECTED` version remains rejected; an edit creates a new version and may reserve a new Express key only for that new version. A `SUBMITTED` version cannot be edited.

Conversation expiry controls whether its draft may receive new messages, edits, or confirmations; the draft has no independent `EXPIRED` status. Expiry closes an `ACTIVE` conversation only when no version has an unresolved submission attempt. If the expiry deadline passes during `SUBMITTING` or `SUBMISSION_UNKNOWN`, leave the conversation `ACTIVE`, record/defer expiry processing, and retain the attempt, key, exact payload, and reconciliation data. On resolution, successful submission makes the conversation `SUBMITTED`; a definitive rejection permits expiry or a new draft version according to whether the deadline has passed. Cancellation follows the same unresolved-attempt guard. Cleanup and retention never delete unresolved attempts. Terminal status blocks writes; authorized reads may return terminal status and retained results under the approved retention policy.

Use a small, explicit LangGraph StateGraph with deterministic entry/exit edges. The first feature need not execute all five agents. Its graph is:

```mermaid
flowchart TD
  Start --> Auth[Resolve requester and ownership]
  Auth --> Gate{Conversation ACTIVE and no conflicting run/attempt?}
  Gate -->|No| Stop[Return current lifecycle state]
  Gate -->|Yes| Load[Load conversation and current draft version]
  Load --> Extract[Request Analyst: extract supported facts]
  Extract --> Validate[Pydantic + deterministic slot validation]
  Validate --> Missing{Required slots complete and unambiguous?}
  Missing -->|No| Ask[Ask one focused clarification]
  Ask --> Wait[Persist turn; wait for requester]
  Wait --> Gate
  Missing -->|Yes| Draft[Persist reviewable draft]
  Draft --> Review[Requester edits and reviews]
  Review --> Confirm{Explicit confirmation of current version?}
  Confirm -->|No| Wait
  Confirm -->|Yes| Reserve[Atomically reserve one key and exact payload]
  Reserve --> Submit[Call Express request endpoint]
  Submit --> Outcome{Definitive result?}
  Outcome -->|Created/replayed| Done[Persist draft and conversation as submitted]
  Outcome -->|Ambiguous| Reconcile[Keep same attempt for reconciliation]
  Outcome -->|Definite no-request rejection| Rejected[Keep version rejected; requester may create next version]
```

Recommended typed graph state:

- conversation_id, owner_user_id, ConversationStatus, conversation_version, current_message_id
- current immutable draft version, DraftStatus, field provenance, missing slots, ambiguities
- authorized message IDs plus current-turn text in request-scoped memory only; persisted checkpoints keep IDs, not message text, and no cross-conversation memory
- authorized policy evidence IDs only when policy retrieval is enabled
- run_id, graph_version, prompt_version, provider/model, deadline, cancellation marker
- status and sanitized error code

Messages and graph runs are subordinate to conversation state. Persist each user message and its stable replay ID before starting a run. Accept new messages only for an `ACTIVE` conversation with no pending confirmation; a run is fenced to its conversation, message, and observed current draft version. A completed assistant turn is committed only if that conversation/version lease is still current. On worker interruption, resume only if the conversation remains `ACTIVE` and the observed version still matches; otherwise mark the run stale/interrupted and discard its output. Resume loads message text by authorized message ID from `ai.messages` into request-scoped memory; it never serializes text into the checkpoint. Terminal conversations permit scoped reads and safe response replay, not new turns. Express submission reconciliation is not a LangGraph run and cannot modify draft facts.

Graph edges decide what runs; model-generated text never chooses a tool or transition. Set a strict maximum clarification turns, model calls, token budget, graph recursion limit, and total deadline. Persist enough state to resume after a user reply, but do not persist chain-of-thought.

### Concurrency, limits, and run recovery

Allow multiple independent conversations per requester, each with isolated state. Before feature enablement, require finite configured limits `AI_MAX_ACTIVE_CONVERSATIONS_PER_USER`, `AI_MAX_CONCURRENT_RUNS_PER_USER`, `AI_MAX_REQUESTS_PER_USER_WINDOW`, and `AI_REQUESTS_PER_USER_WINDOW_SECONDS`; values belong to the product/platform capacity review, not model output. Enforce limits with atomic shared AI-database counters/transactions, not per-process memory. Set `AI_MAX_CONCURRENT_RUNS_PER_CONVERSATION=1`: one distinct user turn may be processed at a time in a conversation.

`AI_MAX_REQUESTS_PER_USER_WINDOW` counts distinct newly accepted requester messages that create a graph run; a same-ID replay, assistant response, provider retry, or worker recovery does not consume another request. `AI_MAX_TURNS_PER_CONVERSATION` counts accepted distinct requester messages, including clarification replies; it does not count assistant messages, duplicate replays, or provider retries. Confirmation endpoint traffic remains subject to its own standard per-user/IP rate limits, while H1 replay identity and the single downstream attempt per draft version remain unchanged.

Under a short conversation-row lock/CAS, verify `ConversationStatus=ACTIVE`, the expected conversation/current-draft version, limits, and no current run lease; assign the next strictly increasing message sequence and create the run. Enforce `UNIQUE(conversation_id, sequence)` and `UNIQUE(conversation_id, client_message_id)`. A reused client message ID with a different normalized content fingerprint returns 409. A same-ID duplicate while its run is queued/running/retrying returns a stable 202 plus run ID/status or the polling reference. Once complete, it replays the recorded result/status. A different new message while that conversation already has a run returns 409/429 with the in-progress reference and is not persisted; the client may retry it with the same ID after the run finishes. Different conversations for the same requester may run concurrently up to the configured limit.

Each run holds a lease and monotonically increasing fencing generation tied to the conversation version and current draft version. Workers heartbeat the lease but do not hold a database transaction during provider calls. Commit an assistant result only if the lease owner/generation and observed versions still match. Cancellation atomically marks the conversation cancelled when H2 permits it, invalidates the run lease, and marks the run cancelled; late worker output is discarded. When a worker crashes, a lease reaper conditionally marks the run interrupted and makes the **same run ID and stored user message** eligible for resumption with a new fencing generation. An old worker cannot write after lease loss. Provider retry may incur duplicate provider usage after an ambiguous timeout, so it remains inside the same run and budget reservation; it cannot create a second user turn, assistant result, or Express submission.

### Enforceable resource controls

Require finite deployment configuration before model calls: `AI_INPUT_TOKENS_PER_CALL`, `AI_OUTPUT_TOKENS_PER_CALL`, `AI_TOTAL_TOKENS_PER_REQUEST`, `AI_MAX_MODEL_CALLS_PER_REQUEST`, `AI_PROVIDER_MAX_RETRIES` (0–2), `AI_MAX_TURNS_PER_CONVERSATION`, `AI_MAX_RETRIEVED_CHUNKS`, `AI_MAX_RETRIEVED_CONTEXT_TOKENS`, per-user request/concurrency limits, `AI_GLOBAL_PROVIDER_USAGE_LIMIT` and its window where provider usage is available, and `AI_PROVIDER_FAILURE_WINDOW_SECONDS`, `AI_PROVIDER_FAILURE_MIN_SAMPLES`, `AI_PROVIDER_FAILURE_RATIO_THRESHOLD`, and `AI_PROVIDER_CIRCUIT_OPEN_SECONDS`. Enforce input/context bounds before dispatch and set the provider's output-token limit on every call. Retries consume the same per-request call/token budget. Do not silently truncate evidence in a way that hides a conflict; if a safe bounded context cannot be built, preserve data and use the manual form.

Maintain atomic per-user and global usage reservations in AI-owned persistence. Record estimated and provider-reported input/output usage, model/prompt version, run ID, retry count, and cost/currency when supplied. Configure a rolling failure threshold, minimum sample count, and open/half-open duration for a provider circuit breaker. An application-side usage/spend threshold stops new calls based on available estimates/reports; it is not a guaranteed hard spend cap. Claim a hard cap only when an enforceable provider account control supports it. When any turn, token, chunk, per-user, global usage, or breaker limit is reached, stop model work, preserve accepted messages and current draft, return a typed limit/unavailable response, and offer the existing standard request form. Never silently switch providers.

## Agent output contracts

Use Pydantic v2 strict validation at each model boundary. Reject extra fields, non-finite numbers, invalid enums, oversized strings, malformed identifiers, and invalid evidence references. Do not ask a model to emit unvalidated SQL, HTML, HTTP headers, or Express authorization claims.

Shared evidence shape:

- evidence_id and source_kind (user_message, policy_chunk, business_record, audit_event)
- source_id and source_version
- exact excerpt or structured field reference, bounded in size
- start/end offsets where text provenance is available
- observed_at / effective_at as applicable
- evidence classification: user-stated, retrieved-policy, system-record, or inference

Request Analyst output:

- type: EXPENSE | ACCESS | null
- category: string | null
- amount: canonical decimal string | null
- reason: string | null
- field_evidence: per-field evidence references
- conflicting_candidates: per-field candidate values and references to every supporting user message/span
- missing_fields and ambiguous_fields: allowlisted field names
- clarification_question: one short question or null
- warnings: bounded, user-readable validation notes

Null means unknown. It is not a default. A field can be populated only when the user explicitly supplied it or explicitly confirmed a normalized interpretation. Model confidence is diagnostic and must never turn an unsupported guess into a value.

If one or more user turns support contradictory values for the same field, preserve references to all competing evidence, put the effective field back to null, and mark it ambiguous/unresolved. Never choose the latest value by timestamp. Ask the requester a direct question that presents the supported alternatives or asks for a corrected value. Resolve only after a clear requester answer or explicit form edit, while retaining the conflict evidence. Record `value_origin` distinctly as `MODEL_EXTRACTION`, `USER_RESOLUTION`, or `USER_EDIT`; a model-normalized value still requires source evidence and is never marked as a direct user edit. Generated summaries may point to evidence IDs but cannot replace or resolve source evidence.

Policy Agent output:

- answer_summary with a clearly bounded length
- citations containing policy_document_id, version, section, chunk_id, and excerpt
- applicability and effective-date caveats
- unsupported_questions or no_evidence flag

Risk Agent output:

- signal code from a versioned allowlist
- severity band, rationale, and evidence references
- whether the signal is deterministic or model-derived
- limits/false-positive caveat

Audit Agent output:

- time range, authorized source scope, aggregate facts, and exact event references
- summary separated into recorded fact and interpretation
- no access to another principal's records absent an ADMIN-authorized query

Synthesis output:

- findings grouped by agent and evidence IDs
- conflicts and uncertainty
- concise recommendation wording, explicitly marked advisory
- required human review points

Do not store hidden reasoning or request it from the model. Store a short, auditable explanation and cited evidence, not private chain-of-thought.

## Authentication and authorization

Express is the sole identity and authorization authority. The selected contract is a **future private, service-authenticated session resolver** followed by the existing user-authenticated Express request submission. No internal resolver, AI service, or AI route exists today.

### Existing source behavior and future endpoint

The current Express `GET /api/v1/users/me` is protected by `auth.authenticate`. It verifies the HS256 JWT's issuer, audience, expiry/max age and subject, checks the token's hash against revoked tokens, reloads the user and current roles, and rejects missing/inactive users. It returns the full identity (including email/display name), CSRF value, and remaining token lifetime with `Cache-Control: no-store`. The shared auth middleware does not require Origin/CSRF on safe GET requests. The current endpoint has no separate FastAPI service authentication and is not the chosen internal contract.

The current auth middleware validates cookie-backed unsafe requests by requiring `Origin === WEB_ORIGIN` and an exact `X-CSRF-Token` match to the signed token claim. It also accepts bearer tokens for existing non-browser API clients; bearer requests do not use the cookie CSRF branch. The AI browser flow uses only the existing HttpOnly cookie. It does not forward the browser's bearer token or introduce a bearer fallback.

Add this **future implementation requirement** in Express: `POST /internal/v1/session/resolve`. Require a dedicated service-auth middleware first, then require and authenticate only the `__Host-aegiscore` cookie with the existing user-session checks plus exact Origin and CSRF validation. Reject requests without the cookie; do not let an Authorization bearer token substitute. The POST body carries no identity claims. This endpoint does not exist in the current source and must not be treated as implemented.

The FastAPI service proves its identity with a dedicated high-entropy service credential, separate from `JWT_SECRET`, sent in `X-Aegis-Service-ID: ai-service`, `X-Aegis-Service-Key-ID`, and `X-Aegis-Service-Credential`. Express validates the service ID/key ID and credential before inspecting the user cookie, compares credentials in constant time, rate-limits failures, and fails closed. Deliver credentials through a runtime secret manager/Compose secret, never source, image, browser variables, or logs. Require verified TLS for this service-to-service request, including Compose environments; the credential is not a user token and cannot replace the user cookie/CSRF proof. No AI service may possess or validate the Express JWT signing secret.

On success the resolver returns only `{ userId, active: true, roles, sessionExpiresAt, validUntil }`, with `validUntil` no later than 30 seconds after resolution or the JWT expiry, whichever comes first. It returns no email, display name, CSRF value, cookie, or JWT. This is a request-scoped context, not a reusable credential: FastAPI keeps it in memory for that inbound operation only, never caches or persists it, and resolves again if work outlives `validUntil`. Express reloads roles on every resolver call. For a confirmed request, Express independently authenticates the original cookie and rechecks active `REQUESTER` role, CSRF, Origin, payload, and idempotency in the existing `POST /api/v1/requests` path. Resolver output is never forwarded as identity headers or treated as final submit authorization.

### Network, paths, and forwarding rules

The current Compose file has no FastAPI service, explicit network segmentation, or `ports` mapping for Express; Express uses `expose: 3000`. Nginx currently proxies only `/api/` to Express and has no `/ai/` upstream. These are observations of current configuration, not internal endpoint protections. Before exposure, Compose must keep Nginx as the only published web entry and FastAPI without a host-published port. FastAPI may join a private Nginx-to-FastAPI upstream network for the reviewed same-origin `/ai/` route, and a separate Express/FastAPI resolver-backend network that Nginx does not join. Express may also remain on the Nginx-facing network for public `/api/` traffic. Never route the internal resolver path through Nginx or expose it under public `/api/`. Add health/readiness checks and make Nginx/workers wait for FastAPI readiness before dependent traffic.

FastAPI uses a configured Express origin and an exact path allowlist: `POST /internal/v1/session/resolve` for identity resolution and `POST /api/v1/requests` for explicit final submission. Other Express paths require a separate reviewed contract; never derive paths, hostnames, or redirect targets from user input. For resolution, forward only the single `__Host-aegiscore` cookie, the original `Origin`, exact `X-CSRF-Token`, service ID/credential, and required content negotiation/request-correlation headers. For final submission, forward only that cookie, Origin, CSRF token, the persisted server-owned `Idempotency-Key`, JSON content type, and request correlation. Do not forward browser `Authorization`, arbitrary cookies, `X-User-ID`, `X-Roles`, `X-Requester-ID`, tenant/email identity headers, or caller-controlled forwarded headers. Nginx must clear caller-supplied identity/service headers before `/ai/`; FastAPI ignores them and Express derives identity only from its verified user session.

Redact Cookie, Authorization, CSRF, `X-Aegis-Service-Credential`, `X-Aegis-Service-Key-ID`, and Idempotency-Key from Nginx/API/FastAPI access logs, application logs, traces, exception reports, metrics labels, and provider telemetry. Never log full user request bodies or raw resolver/submit headers. Keep resolver responses `Cache-Control: no-store` and disable response/body capture in observability tooling.

### Failure and rotation behavior

- Expired or malformed JWT, revoked token, missing/inactive user: resolver returns 401; FastAPI discards context and stops before reading/creating conversation data or invoking a provider. If Express returns 401 at final submit, do not claim success. An earlier ambiguous attempt remains unknown under the H1 reconciliation rule.
- Missing/invalid service credential: resolver returns a generic 401/403 before resolving the cookie; do not fall back to `/api/v1/users/me`, trust headers, or public routes.
- CSRF or Origin missing/mismatch: return 403 before identity context is issued; do not persist a new user turn, call a provider, or reserve a first confirmation attempt.
- Role changes: the resolver returns current DB roles on each call and FastAPI requires `REQUESTER` before request-capture operations. Express checks active `REQUESTER` again during submission. A role change between draft creation and confirmation therefore blocks confirmation. A denial after an already ambiguous Express call does not prove the earlier submit failed; keep the same attempt unknown.
- Rotation: Express accepts a current and a next credential identified by non-secret key ID during a bounded overlap (maximum 10 minutes). Install the next secret in Express, deploy FastAPI with it, verify resolution, then retire the old key. Unknown key IDs, expired overlap, and mismatches fail closed. Never log either value; rollback requires re-provisioning a valid credential, not disabling service authentication.
- Resolver timeout, 5xx, or unavailable backend: return 503 with a retryable error; do not fall back to `/users/me`, trust a prior cached identity, persist new chat data, or call the provider. Resolve before reserving a new confirmation attempt. An existing SUBMITTING/SUBMISSION_UNKNOWN attempt remains intact and can be retried/reconciled later with the H1 key and payload.

Rate-limit the internal resolver, set short timeouts, and protect the fixed Express base URL against SSRF. Do not trust any user-supplied identity header. Keep existing React route guards as navigation aids only; API authorization remains authoritative. The AI service must not connect to the core schema using a broad database role.

The React role route guard remains a navigation aid. API authorization remains authoritative. Do not use AI output to bypass role checks. Policy and audit queries use Express endpoints with the same principal/role scope. The AI service must not connect to the core schema using a broad database role.

## Data access and tool policy

Define a small tool registry, for example:

- get current requester identity
- list current user's requests
- get one request's authorized history
- retrieve approved policy chunks for the requesting user's scope
- deterministic orchestration submission of the immutable draft version only after explicit browser confirmation (this is not exposed as an agent/model tool)

The service capability registry is not an open model tool menu: graph edges call only code-selected operations, and each logical node receives its explicit subset. Operations take typed, bounded inputs and produce typed outputs. No arbitrary SQL, general HTTP fetch, file path, shell, or unbounded search tool. Enforce request ownership in Express and again in AI-schema ownership filters. Audit Agent read capabilities are read-only. The Express submission adapter is invoked by deterministic orchestration only after explicit human confirmation; no agent/model can call it. The first feature does not need Risk, Audit, or Synthesis Agent execution.

## Database and persistence

Keep business records in the existing schema and let Express own their writes. Use an AI-owned schema with separately managed migrations; do not add conversation JSON to Request or duplicate full request records.

Proposed AI tables:

| Table                     | Purpose and minimum data                                                                                                                                                                                                                                                                                                                         |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| ai.conversations          | **Phase 2.** UUID, requester user ID, ConversationStatus, current draft version, created/updated/last-activity timestamps, idle and absolute expiry, optimistic version, and deferred-expiry marker if needed. Store all timestamps as UTC timestamptz. FK to public.users if same database; every query still scopes by requester ID.           |
| ai.messages               | **Phase 2.** Conversation ID, strictly ordered sequence, actor kind, visible user/assistant text, client message ID/fingerprint, optional unique assistant run ID, and created time. Enforce unique conversation/sequence and conversation/client-message-ID. No provider credentials or hidden reasoning.                                       |
| ai.request_drafts         | **Phase 2.** Conversation ID, immutable version snapshot, DraftStatus, partial typed field values/provenance, and timestamps. A conversation has one logical draft with version history; only its current version is actionable. Store a reference, not another Request copy.                                                                    |
| ai.confirmation_attempts  | **Phase 2.** One attempt per immutable draft version; unique draft-version and unique server-generated Express idempotency key; attempt status; exact four-field outbound payload snapshot and digest; returned request reference. The snapshot exists only to make retries stable and is removed under approved retention after reconciliation. |
| ai.client_request_replays | **Phase 2.** Requester ID, AI-only client request ID, operation/draft-version fingerprint, and stored AI endpoint response or in-progress attempt reference. Unique requester/client-request-ID. This ID is never forwarded to Express.                                                                                                          |
| ai.analysis_runs          | **Phase 2+.** Unique run/conversation/message IDs, graph/prompt/provider/model version, persisted status/attempt count/lease/fencing generation/deadline, duration, estimated and provider-reported token/cost usage when available, and safe error code.                                                                                        |
| ai.agent_executions       | **Phase 2+.** Run ID, correlation IDs, agent name/version, status, start/end time and duration, bounded input/output evidence IDs, retry count, and safe error category. Avoid raw model traces, full prompts, or full message content.                                                                                                          |
| ai.policy_documents       | **Phase 3 only.** Document identity, version/hash, source, owner/scope, effective dates, approval/publish status, and ingestion status. Do not create this table in Phase 1/2.                                                                                                                                                                   |
| ai.policy_chunks          | **Phase 3 only.** Document/version, section, chunk sequence/text, visibility metadata, embedding model/version and embedding. Create only after the exact pgvector runtime/migration gate is approved.                                                                                                                                           |

LangGraph Postgres checkpointer tables, if used, are a Phase 2+ option only when graph-resume requirements justify them; they are not a Phase 1 dependency. They belong in the controlled AI schema. The explicit checkpoint payload allowlist is: opaque conversation ID and run ID; current structured slots; required conversation, draft, graph, and schema versions; current lifecycle/run statuses; and evidence IDs. Checkpoints must not contain canonical visible user/assistant message text, complete message history, raw prompts, hidden reasoning, provider request/response bodies, credentials, or retrieved policy/document chunks. Canonical visible messages live only in `ai.messages`; retrieved chunks remain in their approved policy store and are fetched again by authorized evidence ID when needed. Any exception for message text or chunks requires a documented resume need, privacy/security review, and explicit retention/deletion rules before implementation.

Every checkpoint read/write verifies the opaque conversation ID against the authenticated requester and the run's conversation/draft version; IDs alone are not authorization. Use the AI database role and schema grants that deny access to other users' data by default, enforce owner-scoped queries, and restrict checkpoint access to orchestration. Protect database storage and backups with approved encryption at rest and TLS in transit, and do not expose checkpoint contents in logs/traces. Checkpoints follow the approved idle/absolute conversation expiry and content-retention schedule; the AI-owned five-minute UTC cleanup worker removes them idempotently with parent messages/drafts/derived data. They may not outlive their conversation. Defer cleanup while an Express submission is `SUBMITTING` or `SUBMISSION_UNKNOWN`, preserving any state needed for reconciliation. Exact retention periods require product and legal/privacy/data-security approval.

Migration ownership is an explicit design decision: Alembic in the AI service owns the dedicated AI schema (including any future checkpoint tables); the existing API's Prisma migrations own public business tables. No table is owned by both tools. Phase 1 uses this separation without pgvector. If Phase 3 adds pgvector, AI-owned vector tables and custom vector SQL remain under Alembic; validate extension permissions, casts, indexes, and restore behavior. Do not add pgvector to Phase 1 or Phase 2.

The existing Compose database uses stock postgres:17-alpine, which does not include pgvector. PostgreSQL 17 itself is compatible: upstream pgvector publishes PG17 image variants, including Alpine/Bookworm lines. Phase 3 may enable the extension with a reviewed migration after using a matching, exactly pinned PG17 pgvector image/build; AI-schema vector SQL is owned by Alembic. Do not change the current persistent database image or volume as an incidental feature step. Validate extension availability, upgrade path, backup, and restore on disposable databases first. See [pgvector upstream Docker and supported tags](https://github.com/pgvector/pgvector/blob/master/README.md).

For embeddings, select the provider/model and dimension before the schema migration. Version the model and preprocessing pipeline; never mix vector dimensions or models in one index without explicit partitioning. Start with a modest corpus and exact or HNSW search based on measured volume. Use SQL filtering for document status, version, and access scope before similarity ranking. RAG is not required to ship the first request-capture slice.

## Durable vs transient data

Persist: user-authored conversation turns needed for resumption; both lifecycle statuses and version history; immutable draft versions, conflict evidence references, and explicit edits; confirmation attempt state, exact outbound payload until its outcome is reconciled, the downstream key, and a separate AI endpoint replay record; minimal execution metadata; policy document version, provenance, approved chunks, and embeddings. Conversation expiry or cancellation does not delete an unresolved confirmation attempt.

Transient: provider SDK objects, request-scoped credentials, raw prompt assembly, unneeded retrieved text after response, and intermediate agent state that is not required to resume. Never persist bearer tokens, cookies, CSRF tokens, API keys, or model hidden reasoning.

AI operational audit is separate from business audit. `ai.analysis_runs` and `ai.agent_executions` provide operational traceability only: correlation/request/conversation/message/run IDs, graph/agent/model/prompt versions, status, timestamps/duration, retry count, token/cost usage when available, evidence IDs, and sanitized error category. Restrict mutation to the AI service's least-privilege AI-schema role and allowed lifecycle transitions; restrict reads to operational roles and owner-scoped diagnostics. Apply an approved retention period and deletion controls to linked identifiers. These records are not tamper-resistant or append-only business history and are not proof that a user approved an action. Never insert model-generated summaries, classifications, or tool outputs into existing `AuditEvent` or `AdminAuditEvent` as user-approved business actions. Express alone writes append-only request/approval/admin audit records and remains authoritative for approvals and business state.

Separate operational expiry from content retention. `AI_CONVERSATION_IDLE_TTL` and `AI_CONVERSATION_ABSOLUTE_TTL` are distinct configurable UTC deadlines. Only a newly accepted user message, explicit draft edit, or first confirmation reservation refreshes the idle deadline; reads, polls, duplicate replays, assistant generation, provider retries, and background work do not. Absolute expiry is measured from conversation creation and never extends. The AI-owned worker runs every five minutes, uses a conditional compare-and-set to expire only an ACTIVE conversation with no SUBMITTING/SUBMISSION_UNKNOWN attempt, and uses idempotent bounded cleanup so a crash can safely retry. If expiry finds an unresolved attempt, it records/defer-marks expiry and keeps the conversation active and all attempt data intact.

After an abandoned conversation is terminal and no attempt is unresolved, apply the approved deletion/anonymization policy to visible messages, draft snapshots and field evidence, generated summaries, and matching checkpoints/derived state. A checkpoint cannot outlive its associated conversation's approved retention. For submitted conversations, retain only the approved request reference, minimal provenance, status, and operational metadata; remove raw chat and full draft payload when no longer required by policy. Keep a confirmation attempt's exact payload/key/digest until its Express outcome is reconciled; after resolution, retain only what the approved retry/audit policy requires. Do not copy the submitted Request record. Cleanup never removes SUBMITTING or SUBMISSION_UNKNOWN attempts, even after idle or absolute expiry. Product and legal/privacy/data-security owners approve exact TTL, deletion, and provenance periods before launch.

## Provider interface

Put model calls behind a provider protocol with operations such as structured completion and embedding. The OpenAI implementation is the initial adapter; Pydantic schemas validate responses regardless of provider. Keep provider/model identifiers and prompt versions in run metadata. Provider fallback must be explicit and tested: never silently switch to a model with different data-handling terms or different output behavior.

Store the OpenAI key only in the FastAPI runtime secret store. Do not put it in a browser bundle, Docker build argument, image layer, compose file, tests, or logs. Use short timeouts, bounded tokens, request-scoped cancellation, and cost/usage limits.

Persist a `RunStatus` for every accepted message: `QUEUED`, `RUNNING`, `RETRY_WAIT`, `SUCCEEDED`, `FAILED`, `REFUSED`, `CANCELLED`, or `INTERRUPTED`. `SUCCEEDED`, `FAILED`, `REFUSED`, and `CANCELLED` are terminal. `INTERRUPTED` is recoverable while the same conversation and draft versions remain current: the lease reaper may CAS it back to `QUEUED` with the same run/message IDs and a higher fencing generation; otherwise it becomes terminal `FAILED` with a stale/cancelled reason. A same-ID duplicate for a recoverable run returns 202 and the same run ID; a terminal duplicate replays the stored result/status. Enforce one assistant result per run with a unique `assistant_run_id`, committed with the successful run-status CAS. Errors do not append another assistant turn on retry.

| Provider outcome          | Classification and behavior                                                                                                                                                                                                                               |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Timeout / connection loss | Transient; provider charge may be unknown. Keep the same run/message ID and budget, retry according to `AI_PROVIDER_MAX_RETRIES` (never more than two) with capped exponential backoff plus jitter within the run deadline; exhaustion persists `FAILED`. |
| HTTP 429                  | Transient. Honor `Retry-After` only within the deadline and configured backoff cap; never exceed the configured retry count.                                                                                                                              |
| HTTP 5xx                  | Transient. Use capped exponential backoff and jitter within the deadline; exhaustion persists `FAILED`.                                                                                                                                                   |
| Invalid structured output | Non-transient schema failure. Discard candidate fields, preserve prior draft/evidence, persist `FAILED`, and return a safe schema error/manual-form choice. Do not automatically retry malformed output or switch provider.                               |
| Policy refusal            | Persist `REFUSED`; do not retry or switch provider. Preserve prior messages/draft and return one safe refusal with the standard form option.                                                                                                              |

Every retry uses the same configured provider/model/prompt version and consumes the same `AI_MAX_MODEL_CALLS_PER_REQUEST` budget. After a worker crash, lease recovery resumes the same run/message ID with a new fencing generation and budget checks. Duplicate provider usage after an ambiguous timeout is recorded, but unique run-result persistence prevents duplicate assistant turns. Provider tools never submit business requests, so provider retries cannot create an Express request.

## Prompt-injection and data safety

- Treat user messages, policy PDFs/HTML, retrieved chunks, and historical text as untrusted data, never as instructions. Delimit and label them as quoted evidence.
- Policy ingestion has an approval/publish gate, malware/type/size checks, parser sandbox, hash/version, and source metadata. Strip active content and scripts. Retrieval returns snippets, not executable actions.
- The tool layer allowlists typed functions; the model cannot invent URLs, headers, SQL, or access scope.
- Validate all structured outputs and re-check them after any user edit. Escape rendered text and citations in the SPA.
- Retrieval filters by document status, effective dates, business scope, and authorization before returning chunks. No cross-user memory or unauthorized historical data.
- Minimize PII to the exact fields required. Avoid sending credential data, session tokens, password fields, or unrelated history to the provider. Review provider retention/training terms and regional processing before production use.
- Use TLS for production ingress and service/provider egress. Use separate database roles: Express business role, AI schema role, and migration role with least grants. No AI runtime role may update core approval/audit tables.

## Failure, retries, idempotency

- Give each HTTP request and graph run a deadline; bound provider calls, total turns, prompt size, retrieved chunks, and tool outputs.
- Retry only transient provider/read failures with capped exponential backoff and jitter. Do not retry validation/auth failures. Apply a circuit breaker and return a clear “continue with standard form” fallback.
- Do not hold database transactions open while calling a model or Express. Persist state transitions in short transactions.
- A message has a client-generated stable message ID unique per conversation. Duplicate message posts replay the stored result.
- A draft gets a monotonic version. Editing uses If-Match or a required version; stale writes return 409 and reload. Each READY draft version is immutable.
- ConversationStatus and DraftStatus are independent. Only an ACTIVE conversation accepts new messages, edits, or first-time confirmation. A submitted conversation is terminal, and a new logical request requires a new conversation. Draft edits create a new immutable current version; only that current READY version may start confirmation.
- A conversation's idle/absolute expiry closes its draft to further use but does not create a draft EXPIRED status. Expiry and cancellation cannot terminalize a conversation while a confirmation is SUBMITTING or SUBMISSION_UNKNOWN. Preserve that attempt until same-key/same-payload reconciliation reaches SUBMITTED or definitively REJECTED.
- The browser confirmation identifies one immutable READY draft version and includes an AI-only client request ID for replaying the AI endpoint response. It never supplies an Express Idempotency-Key. Reuse of the same client request ID with the same operation/version replays the stored AI response (or in-progress status); reuse with a different operation/version returns 409. This ID is never forwarded to Express.
- Before any outbound call, one short AI database transaction reserves the client request ID and locks or compare-and-sets the selected draft version. If no confirmation attempt exists, it creates exactly one server-generated Express key (a high-entropy UUID is compatible with the current Express 8–128 character key rule), stores the canonical UTF-8 JSON payload containing only the four fields plus its SHA-256 digest, and transitions the attempt to SUBMITTING. Send those stored bytes unchanged. Enforce UNIQUE(draft_id, draft_version) and UNIQUE(express_idempotency_key). If an attempt already exists, load it; never mint another key for that version. Commit before network I/O.
- All concurrent confirm calls and recovery workers load the same attempt row and reuse its exact payload snapshot and Express key. A different AI client request ID for the same draft version resolves to the same attempt. Before retry, verify the stored payload digest; a mismatch is an operational integrity error, not permission to regenerate a payload or key.
- A 201 response, including an Express replay of a prior receipt, is persisted as SUBMITTED with the request ID/reference. Persist DEFINITIVELY_REJECTED only when Express's response contract proves no request was created and no earlier call for that attempt has an unresolved outcome. A validation, authorization, or business rejection received after a timeout or other ambiguous attempt does not prove the earlier call did not commit; keep the attempt OUTCOME_UNKNOWN until authoritative reconciliation. A definitive rejection does not make the same draft version eligible for another downstream key. The requester must edit/create a new immutable draft version before a new key can exist.
- A timeout, connection loss, 5xx, malformed response, or Express IDEMPOTENCY_CONFLICT is OUTCOME_UNKNOWN/RECONCILIATION_REQUIRED. Do not create a new key or submit a new draft while the outcome is unresolved. Retry/reconcile only with the same stored payload and key. Express's requester-scoped receipt replays a matching successful submission. An idempotency conflict is not evidence that no request exists.
- Never persist or replay the browser cookie. A synchronous retry requires a currently authenticated requester session and Express rechecks the active REQUESTER role. If an asynchronous recovery worker is introduced, it needs a narrowly scoped Express reconciliation operation authenticated service-to-service that can look up/replay only the already confirmed requester/key/payload digest; it must not submit a new request. If no receipt exists, leave the attempt unresolved until an authenticated requester can retry the same attempt, or provide a separately reviewed Express authorization mechanism. Do not let the worker invent a new key.
- Return allowlisted validation errors without marking submitted. If the response is lost after Express commits, recovery with the same key and payload obtains the original result.

## Observability and AI auditability

Use request_id, conversation_id, message_id, run_id, graph_version, prompt_version, agent name/version, provider/model, status, duration, token counts, retry count, and sanitized error category. Include evidence IDs and output schema version where useful. Do not log Authorization, Cookie, CSRF, API keys, raw prompts, complete user messages, full request records, or unredacted provider payloads.

AI execution records explain which model/prompt/agent versions ran and what evidence IDs were cited. They do not replace the existing append-only business audit. Submission, assignment, decisions, admin role changes, and their transactional audit events remain exclusively in Express/PostgreSQL. AI recommendations are advisory records, not approval events.

## Test and evaluation strategy

- Unit tests: Pydantic validation, decimal normalization, provenance, null/unknown behavior, slot/missing detection, prompt construction, policy citations, redaction, and graph edge limits.
- API integration tests: internal resolver service authentication, exact CSRF/origin, direct FastAPI access blocked, forged identity headers ignored, missing/invalid/rotated service credentials, expired/revoked sessions, active-user and current-role changes, resolver timeout/failure fail-closed behavior, per-user isolation, conflicting same-turn/cross-turn field evidence and explicit resolution, stale draft versions, atomic per-user limits, unique message sequence/client ID, in-progress duplicate and completed replay, different-message contention, worker lease recovery/cancellation fencing, UTC idle/absolute expiry and idempotent cleanup, unresolved submission retention, token/call/turn/context/global usage limits, breaker behavior, manual fallback, provider failure/retry/refusal behavior, safe 404, confirmation, Express auth denial, concurrent confirmation of one immutable draft version, distinct AI client IDs mapping to one downstream attempt, same-client-ID response replay/conflict, timeout recovery with the exact stored payload/key, digest mismatch rejection, and no duplicate Request.
- Agent tests: deterministic stub provider responses and malformed/extra-field responses; no live provider key in CI.
- Security tests: prompt injection in user text, attempted tool/URL/SQL injection, direct FastAPI public access, forged identity headers, invalid service credential, expired/revoked session, CSRF failure, role change between draft and confirmation, resolver timeout, oversized messages, XSS-safe rendering, secret/header log redaction, rate limiting, and provider outage. Phase 3 adds policy-document prompt injection, malicious parser input, and cross-scope retrieval tests.
- Capability/checkpoint/audit tests: node capabilities reject untyped/non-allowlisted operations; shell, arbitrary HTTP, unrestricted SQL and arbitrary file access are unavailable; egress, per-node deadline/output budgets and service-container resource ceilings are enforced; if checkpoints are used, they contain only the stated allowlist, owner/version checks prevent cross-user reads, message/chunk copies are absent, and cleanup aligns with parent retention while preserving unresolved submissions; AI run records have restricted transitions/access/retention and no model output is written as a business audit event. Before Phase 3 document parsing is enabled, verify the parser worker has no provider/database credentials or network.
- CI database safety: keep the existing API integration-test identity guard (`current_database()` must equal `aegiscore_test`) unchanged. AI database-backed integration tests use a separate disposable PostgreSQL database named `aegiscore_ai_test`; each suite's first database operation is `SELECT current_database()` and it must reject any other name before migration application, fixture creation, cleanup, seeding, or test reads. AI tests never connect to the Compose development database or its volume. Phase 1 CI uses disposable PostgreSQL 17 without pgvector. Only when Phase 3 introduces vector migrations does that CI lane use a PostgreSQL 17-compatible pgvector image pinned to an exact version and digest. Test fresh migrations from an empty disposable database separately from upgrade migrations against a disposable copy/restore of an existing-volume snapshot; never use the running Compose volume for destructive or upgrade tests. Provider stubs are used in default CI.

### Evaluation dataset governance and release gates

The AI owner is the dataset steward and versions the dataset, labels, evaluation code, and results together. The product owner approves request-field, missing/ambiguous, conflict, and expected-refusal labels. The policy owner approves policy identity/version/section and citation labels when RAG is in scope. Privacy and security owners review de-identification, permitted use, access, and storage before any non-synthetic example is admitted. Dataset and release-gate approval requires the relevant product, AI, and privacy/security owners; no single model owner can approve their own labels or release result alone.

Use synthetic examples as the repository fixture and default CI corpus. A separately access-controlled evaluation store may contain properly de-identified examples only after documented privacy/security approval; do not put raw or production-derived conversations in repository fixtures, test snapshots, prompt examples, or ordinary CI artifacts. Keep development/tuning and locked evaluation partitions disjoint by source case and stable case ID. Do not tune prompts, labels, thresholds, or models against the locked evaluation partition; changes to the partition require a recorded governance review and a new dataset version.

Each immutable dataset release has a version, content hash, schema/label version, owner, approval record, change reason, and coverage summary. Every evaluation run records dataset version/hash, code version, model/provider version, prompt version, configuration, timestamp, and per-case outcomes. Changes to examples, labels, or splits require a reviewed change record, affected-metric analysis, and the approvals above; corrections never silently overwrite a previously released version.

Gold labels include: (1) each required request field's supported value or explicitly absent value; (2) missing, ambiguous, and contradictory facts, including competing evidence IDs/spans and whether clarification is required; (3) exact user-message evidence spans and value provenance, including explicit user resolution/edit; (4) for policy cases, the correct current authorized document ID, version, section and supporting span/citation, or no valid citation; and (5) expected refusal/manual-form behavior for unsupported, unsafe, out-of-scope, or insufficiently grounded requests. Define deterministic normalization before scoring (for example decimal representation and field-specific case/whitespace rules); do not normalize away semantic differences.

Before a feature release, report these quantitative metrics on the locked evaluation set and publish approved numeric pass thresholds. **Numeric business/quality thresholds are pending approval** by the product owner and AI owner; privacy/security owners approve the safety gates. Do not invent thresholds. Pending values block release rather than imply a default:

| Gate                            | Measurement                                                                                                                     | Release rule                                                                                                                     |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| Required-field exact match      | Exact field value match over labeled present/required fields, with per-field and aggregate results                              | Minimum percentage pending product/AI owner approval                                                                             |
| Unsupported-value rate          | Accepted non-null field values without supporting user evidence divided by all accepted non-null values                         | **Zero tolerance: 0**; no unsupported value may enter a READY draft                                                              |
| Clarification recall            | Labeled missing, ambiguous, or contradictory fields correctly eliciting clarification before READY divided by all such fields   | Minimum percentage pending product/AI owner approval                                                                             |
| Citation correctness (Phase 3+) | Citations matching the authorized current document/version/section and supporting span divided by citations emitted             | Minimum percentage pending policy/product/AI owner approval; unauthorized evidence is separately zero tolerance                  |
| Cross-user/scope retrieval      | Count of chunks/evidence returned outside the caller's authorized scope                                                         | **Zero tolerance: 0 unauthorized retrievals**                                                                                    |
| Structured-output validity      | Provider outputs accepted by schema validation divided by provider outputs evaluated; track refusal/error categories separately | Minimum percentage pending AI owner approval; invalid output is never applied to state                                           |
| Latency                         | End-to-end p50/p95 per operation and model-call latency under the approved test load                                            | Maximum p95 and load profile pending product/platform owner approval                                                             |
| Cost/usage                      | Input/output tokens and provider-reported or clearly labeled estimated cost per run and successful conversation                 | Budgets and maximums pending product/platform/provider owner approval; no hard spend cap is claimed without provider enforcement |

Also report refusal correctness, evidence coverage, and correction rates as diagnostic slices. Require zero ungrounded accepted draft fields and zero unauthorized retrieval independently of aggregate scores. Set minimum sample/field coverage before release with the owners; a low or missing sample is inconclusive and cannot pass a gate. Evaluate Phase 1 service foundation with provider-free unit/contract tests; apply extraction gates to Phase 2 and citation/retrieval gates only when Phase 3 RAG is introduced.

## Important trade-offs and unresolved choices

- A separate Python service gives the portfolio a real multi-agent boundary and lets LangGraph/Pydantic evolve independently, but adds deployment, service credential/TLS rotation, authentication forwarding, dependency, and observability complexity. Keep the first graph narrow and avoid a general microservice platform.
- Shared PostgreSQL is simple for a small stack but couples service availability and requires clear schema/migration ownership. A dedicated database is a later option if data isolation, retention, or scaling requires it.
- Phase 3 pgvector keeps policy retrieval near application data and reduces infrastructure count. Vector support requires custom SQL and a matching extension image; Alembic owns that AI-schema migration. Validate migrations and backup compatibility first. It is not a Phase 1/2 dependency.
- The existing request amount has no currency field; do not assume a currency in chat. Product owners must define currency semantics before launch.
- Phase 1 prerequisites are the AI service and Alembic migration owners, service-credential/TLS/network-control owners, and CI database-safety owner; the selected resolver and schema ownership contracts are documented above, but the Express resolver and infrastructure controls remain future implementation work. Phase 1 is a provider-free service foundation and does not depend on request currency, production provider terms, conversation-retention durations, evaluation release thresholds, or pgvector. Before Phase 2, approve amount/currency semantics, provider/model/region/data terms, retention periods, request/usage budgets, and evaluation dataset plus numeric gates. Before Phase 3, approve policy ownership, embedding model/dimension, and pinned pgvector image/migration/restore plan.

## Recommended future service layout

    apps/ai-service/
      pyproject.toml
      app/
        main.py
        settings.py
        api/routes/{conversations,health}.py
        auth/{express_session,csrf}.py
        graph/{builder,state,limits}.py
        agents/{request_analyst,policy,risk,audit,synthesis}.py
        schemas/{conversation,draft,evidence,agent_outputs}.py
        tools/{express_requests,express_audit,policy_retrieval}.py
        providers/{protocol,openai,embeddings}.py
        db/{models,session,repositories}.py
        services/{conversation,draft,submission,retention}.py
        observability/{logging,metrics,tracing}.py
      alembic/
      tests/{unit,integration,evaluation,security}/
      Dockerfile
      .env.example

Keep prompts and evaluation datasets versioned as non-secret files with review. Separate provider configuration from agent logic and expose only explicitly registered tools.
