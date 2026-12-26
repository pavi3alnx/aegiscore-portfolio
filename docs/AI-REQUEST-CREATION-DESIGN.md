# Conversational Request Creation design

Status: detailed Phase 0 proposal. This feature is not implemented. It adds no AI route, database object, migration, or frontend code yet.

## Goal and invariants

Let a signed-in requester describe an expense or access need in natural language, resolve missing details, review an editable structured draft, and explicitly submit it through the existing Express API.

The feature must preserve these invariants:

- The requester is the only authority for facts in their draft. AI may normalize phrasing but cannot invent an amount, request type, category, justification, approver, or policy exception.
- Unknown values stay null and are shown as missing. A missing required value leads to a question, not a default.
- No request is submitted until the requester sees the final structured values and confirms.
- The AI service does not write public Request, ApprovalAssignment, ApprovalDecision, AuditEvent, or AdminAuditEvent tables.
- Express rechecks the active user and REQUESTER role, validates every field, selects approvers, applies stage rules, enforces idempotency, and writes the business audit in one transaction.
- Chat is a helper. The existing request form stays available as a deterministic fallback.

## Current request contract to preserve

The Express request endpoint accepts only:

| Field    | Current rule                                                      |
| -------- | ----------------------------------------------------------------- |
| type     | EXPENSE or ACCESS                                                 |
| category | Meaningful nonblank text, maximum 100 characters                  |
| reason   | Meaningful nonblank text, maximum 2,000 characters                |
| amount   | Positive decimal string, up to 16 integer and 2 fractional digits |

The current API uses Decimal(18,2). Amounts over 10,000 require two stages; amounts at or below 10,000 require one. ACCESS currently uses the same amount threshold as EXPENSE, and no currency field exists. AI must not infer a currency or assume that an access request is free. Product owners must settle the amount/currency semantics before enabling chat in a real organization.

## End-to-end flow

```mermaid
sequenceDiagram
  actor R as Requester
  participant UI as React
  participant N as Nginx
  participant AI as FastAPI
  participant E as Express
  participant DB as AI PostgreSQL schema
  participant M as Model provider
  R->>UI: Describe request
  UI->>N: POST message + cookie + Origin + CSRF
  N->>AI: Same-origin /ai/v1 call
  AI->>E: POST future internal resolver + service credential + cookie/Origin/CSRF
  E-->>AI: Request-scoped user ID, active flag, current roles, expiry
  AI->>DB: Verify conversation owner; persist message
  AI->>M: Structured extraction with bounded context
  M-->>AI: Pydantic-shaped candidate fields
  AI->>AI: Validate schema, provenance, missing slots
  AI->>DB: Persist assistant turn or draft version
  AI-->>UI: Clarifying question or editable draft
  R->>UI: Edit fields and explicitly confirm
  UI->>AI: Confirm exact draft version
  AI->>E: POST existing request endpoint with same session/Origin/CSRF and stable key
  E->>E: Re-authenticate user, recheck role/CSRF, validate, assign, idempotency and audit transaction
  E-->>AI: Created request or stable validation error
  AI->>DB: Mark submitted with request reference
  AI-->>UI: Request reference and link to existing details
```

This diagram includes a future internal resolver; it is not present in current source. Model requests are not made inside an open database transaction. AI persistence transactions are short. Express does not accept agent identity; final submission uses the original authenticated requester session.

## Endpoint proposal

All routes are proposed same-origin under /ai/v1 and require a fresh resolver-backed active user context. Mutating browser routes require exact configured Origin and CSRF validation. The initial user-facing scope is REQUESTER.

| Method and path                                     | Purpose                                      | Request / response behavior                                                                                                                                                                                                                            |
| --------------------------------------------------- | -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| POST /ai/v1/conversations                           | Start a conversation                         | Creates an owner-scoped ACTIVE conversation and initial COLLECTING draft version with expiry; returns both statuses and version                                                                                                                        |
| GET /ai/v1/conversations/{conversationId}           | Resume/read an owned conversation            | Returns bounded message history, current draft version, ConversationStatus, DraftStatus, version, and any safe attempt result; other-owner IDs return 404                                                                                              |
| POST /ai/v1/conversations/{conversationId}/messages | Add a user turn                              | Requires an ACTIVE conversation with no pending confirmation and clientMessageId UUID for idempotent replay; returns one clarification, validation note, or reviewable new draft version                                                               |
| PATCH /ai/v1/conversations/{conversationId}/draft   | Apply explicit user edits                    | Requires an ACTIVE conversation and If-Match draft version; accepts only type/category/amount/reason; creates a new immutable version                                                                                                                  |
| POST /ai/v1/conversations/{conversationId}/confirm  | Confirm/reconcile exactly this draft version | Requires ACTIVE conversation, immutable draftVersion, and X-Client-Request-ID; only current READY can start submission, while existing SUBMITTING/UNKNOWN attempts may be safely replayed/reconciled; browser never supplies Express's Idempotency-Key |
| POST /ai/v1/conversations/{conversationId}/cancel   | Abandon an owned conversation                | Idempotently sets ConversationStatus to CANCELLED only when no attempt is SUBMITTING or SUBMISSION_UNKNOWN; returns 409 while one is pending and creates no business request                                                                           |

The exact naming and response envelope should be reviewed with API maintainers before implementation. Use one consistent envelope with requestId, conversationId, `conversationStatus`, current `draftVersion`, `draftStatus`, and a discriminated result such as clarification, draft, submitted, or recoverable_error. A 409 response includes the current lifecycle statuses and version without changing them. Never put session tokens or CSRF secrets in response JSON from AI routes.

## Browser, FastAPI, and Express trust contract

This is the selected future contract; the current repository has no FastAPI service or Express internal resolver. The existing `GET /api/v1/users/me` is user-facing, returns email/display name and the CSRF value as well as roles, and does not validate CSRF on GET. Do not use it as a service-authenticated internal resolver.

1. The browser calls same-origin `/ai/v1` with the existing HttpOnly `__Host-aegiscore` cookie, exact `Origin`, and `X-CSRF-Token` on unsafe requests. The AI browser flow accepts cookie sessions only; existing bearer-token support for non-browser Express clients remains unchanged and is not forwarded to FastAPI.
2. FastAPI validates the configured origin and calls future Express `POST /internal/v1/session/resolve` over verified TLS. It adds `X-Aegis-Service-ID: ai-service`, `X-Aegis-Service-Key-ID`, and a distinct high-entropy `X-Aegis-Service-Credential`; it forwards only the named user cookie, original Origin, exact CSRF header, and bounded correlation/content-negotiation headers. No user identity is accepted in the body or headers.
3. Express checks the service ID and credential first, then requires cookie auth and calls the existing JWT/revocation/active-user/current-role checks plus exact Origin and CSRF validation. It returns only user ID, active=true, current roles, session expiry, and `validUntil` capped at 30 seconds or session expiry. It returns no email, display name, cookie, JWT, or CSRF value. FastAPI uses this only in memory for the current request, never caches/persists it, and resolves again if work outlives `validUntil`.
4. Express returns generic 401/403 for invalid service credential, expired/revoked cookie, inactive user, or invalid CSRF/Origin as appropriate. FastAPI fails closed. Resolver outage/timeout returns 503 before new conversation data is read/written or provider work begins; never fall back to `/users/me`, stale identity, or caller-supplied headers.
5. FastAPI calls only fixed configured Express paths: the resolver above and `POST /api/v1/requests` for explicit confirmation. For submission it forwards the original cookie, Origin, CSRF, JSON content type, the persisted server-owned `Idempotency-Key`, and correlation only. Express repeats authentication, active REQUESTER authorization, CSRF/Origin checks, validation, and transactional submission. It ignores any FastAPI identity context or caller-supplied `X-User-ID`/`X-Roles` claims.

Protect the resolver with a private backend network not shared with Nginx, no public/host-published FastAPI port, and no Nginx route to `/internal/v1/session/resolve`. Future Nginx `/ai/` forwarding must clear caller-supplied identity/service headers. Forward only allowlisted headers; never forward Authorization, arbitrary cookies, forwarded identity claims, or user-selected paths/hosts. Redact Cookie, Authorization, CSRF, service credential/key ID, and Express Idempotency-Key from proxy/service logs, traces, errors, metrics, and provider telemetry. Return `Cache-Control: no-store` and disable body/header capture.

Compose keeps Nginx as the only published web entry. FastAPI has no host-published port and receives browser AI traffic only through a private Nginx upstream; the resolver backend network is separate and not shared with Nginx, and the internal resolver path is never routed by Nginx. Add a FastAPI health/readiness check and require readiness before Nginx or workers send dependent requests. These are future Compose requirements, not current services.

Rotate service credentials with a bounded overlap: provision the next key in Express, deploy FastAPI with that key, verify resolver calls, then retire the old key; Express may accept current/next keys for at most 10 minutes. Missing, invalid, or retired credentials fail closed. Express is the final authority: role changes between draft and confirm are checked on the fresh resolver call and again on submission. If Express becomes unavailable, preserve drafts; leave any existing ambiguous attempt unresolved and retry later with its same H1 key/payload.

X-Client-Request-ID is generated by the client for one AI confirmation operation and is used only to replay that AI endpoint's response. The AI service records the ID with the requester, operation, immutable draft version, request fingerprint, and response/in-progress attempt. Repeating the same ID and fingerprint replays or returns the in-progress result; using the same ID with a different operation/version/fingerprint returns 409. This identifier is never sent to Express. Express's Idempotency-Key is generated and persisted only by the AI service.

Expected errors: 401 unauthenticated/expired session; 403 insufficient role or invalid CSRF; 404 unknown or non-owned conversation; 409 stale conversation/draft version, terminal state, or idempotency conflict; 413 message too large; 422 invalid user edit; 429 rate/concurrency limit; 503 bounded provider or Express dependency failure. Do not reveal whether another user's conversation ID exists.

## Conversation and draft state

Each status belongs to a different object. `ConversationStatus` belongs to the conversation aggregate. `DraftStatus` belongs to one immutable version of that conversation's single logical request draft. Versions are snapshots, not separate logical requests. The conversation stores the current draft version; only the current version may be edited forward or confirmed. A submitted conversation is terminal; a new request requires a new conversation.

`ConversationStatus` is exactly `ACTIVE`, `SUBMITTED`, `CANCELLED`, or `EXPIRED`.

| From     | Event and guard                                                                                                       | To          | Reversible?               |
| -------- | --------------------------------------------------------------------------------------------------------------------- | ----------- | ------------------------- |
| New      | Requester creates a conversation and initial `COLLECTING` draft version                                               | `ACTIVE`    | No transition back to New |
| `ACTIVE` | Express creates or replays the request; AI records the request reference and submitted draft in one local transaction | `SUBMITTED` | No; terminal              |
| `ACTIVE` | Requester cancels while no attempt is `SUBMITTING` or `SUBMISSION_UNKNOWN`                                            | `CANCELLED` | No; terminal              |
| `ACTIVE` | Expiry worker wins a locked/CAS transition while no attempt is `SUBMITTING` or `SUBMISSION_UNKNOWN`                   | `EXPIRED`   | No; terminal              |

Only the transitions listed in the table are allowed; none leaves a terminal status. Conversation locks/CAS serialize confirmation, edit, cancel, and expiry. If confirmation wins, cancellation returns 409 while its outcome is unresolved and expiry is deferred. If cancellation/expiry wins first, confirmation cannot call Express. A successful request makes the conversation `SUBMITTED`, regardless of an earlier expiry deadline. A definitively rejected attempt leaves the conversation `ACTIVE` unless its expiry deadline has passed, in which case it may become `EXPIRED`.

`DraftStatus` is exactly `COLLECTING`, `READY`, `SUBMITTING`, `SUBMISSION_UNKNOWN`, `SUBMITTED`, or `REJECTED`. It belongs to a specific immutable draft version. A separate current-version pointer determines which version is actionable.

| From                 | Event and guard                                                                                         | To                   | Reversible?                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------- | -------------------- | ------------------------------------------------------ |
| New version          | Append a new snapshot for the initial facts, a later user turn, or an explicit edit                     | `COLLECTING`         | Existing versions are unchanged                        |
| `COLLECTING`         | Deterministic validation confirms all required fields are complete and valid                            | `READY`              | No; changes require another version                    |
| `READY`              | Confirm the current version; atomically persist its single Express key and exact payload before sending | `SUBMITTING`         | No reset or key replacement                            |
| `SUBMITTING`         | Express creates or replays the matching request                                                         | `SUBMITTED`          | No; terminal                                           |
| `SUBMITTING`         | Timeout, connection loss, process interruption, 5xx, malformed response, or idempotency conflict        | `SUBMISSION_UNKNOWN` | No return to `READY`; reconcile/retry the same attempt |
| `SUBMITTING`         | Express definitively proves no request was created and no earlier call is unresolved                    | `REJECTED`           | No; edit creates a new version                         |
| `SUBMISSION_UNKNOWN` | Authoritative reconciliation proves request exists                                                      | `SUBMITTED`          | No; terminal                                           |
| `SUBMISSION_UNKNOWN` | Authoritative reconciliation proves no request was created                                              | `REJECTED`           | No; edit creates a new version                         |

No transition leaves `SUBMITTED` or `REJECTED`. `SUBMISSION_UNKNOWN` cannot be cleared by a later ordinary validation, authorization, or business error after an ambiguous call. A crashed `SUBMITTING` attempt is treated as possibly sent and recovers as `SUBMISSION_UNKNOWN` with the original key and payload. Neither state may generate a new downstream key. A definitive `REJECTED` version remains rejected; requester correction creates a new immutable version and only that new version may receive a new key. A successful version cannot be edited.

Only transitions listed in these tables are allowed. There is no `CANCELLED`/`EXPIRED` draft status, no retry transition from `SUBMISSION_UNKNOWN` to `SUBMITTING`, no direct edit transition out of `READY` or `REJECTED`, and no transition out of `SUBMITTED`.

Editing or adding facts never changes an existing version's fields. It appends a new immutable version, advances the current-version pointer, and validates that version. Superseded versions keep their historical status, but even a historical READY version is no longer confirmable. The version/status/attempt reservation transaction ensures that either confirmation wins and editing is blocked, or the edit wins and a stale confirmation returns 409 without contacting Express.

Conversation expiration controls draft usability; there is no independent draft-expiry status. The approved conversation idle/absolute expiry closes the draft to new messages, edits, and first-time confirmation. If expiry passes while the current version is `SUBMITTING` or `SUBMISSION_UNKNOWN`, keep the conversation `ACTIVE`, defer expiration, and preserve all attempt data. A cancellation call during an unresolved attempt returns 409 and does not persist a cancellation intent. Once reconciliation returns `SUBMITTED`, set conversation status to `SUBMITTED`; after definitive `REJECTED`, expire if the deadline passed or permit a new version if it has not. Cleanup never deletes an unresolved attempt or its exact payload/key. Terminal conversation status blocks mutations; authorized read-only status/result access follows the retention policy.

Conversation lifecycle diagram:

```mermaid
stateDiagram-v2
  [*] --> ACTIVE: conversation created
  ACTIVE --> SUBMITTED: current draft is SUBMITTED
  ACTIVE --> CANCELLED: requester cancels with no unresolved attempt
  ACTIVE --> EXPIRED: deadline passes with no unresolved attempt
  note right of ACTIVE: expiry/cancel is deferred during SUBMITTING or SUBMISSION_UNKNOWN
```

Draft version state diagram:

```mermaid
stateDiagram-v2
  [*] --> COLLECTING: new immutable version
  COLLECTING --> READY: deterministic validation passes
  READY --> SUBMITTING: atomic confirm reservation
  SUBMITTING --> SUBMITTED: Express created/replayed
  SUBMITTING --> SUBMISSION_UNKNOWN: ambiguous outcome or interrupted worker
  SUBMITTING --> REJECTED: definitive no-request rejection
  SUBMISSION_UNKNOWN --> SUBMITTED: same-key reconciliation confirms request
  SUBMISSION_UNKNOWN --> REJECTED: authoritative reconciliation proves no request
  note right of SUBMISSION_UNKNOWN: retries keep the same key and payload
  note right of REJECTED: requester edit appends a new COLLECTING version
```

Conversation record:

- UUID, requester user ID, ConversationStatus, current draft version pointer, optimistic version, created/updated/last-activity timestamps, idle/absolute expiry and deferred-expiry marker. Store timestamps as UTC `timestamptz`.
- A client message ID unique within the conversation. Confirmation client request IDs are separately scoped to requester and operation.
- No tenant ID today because the inspected application has no tenant model. Add a tenant key only with a real organization boundary and authorization model.

Message and run records:

- UUID, conversation ID, strictly increasing sequence, speaker (USER or ASSISTANT), content, client message ID and normalized content fingerprint for user turns, created-at. Enforce `UNIQUE(conversation_id, sequence)` and `UNIQUE(conversation_id, client_message_id)`.
- Store only visible user/assistant text and required bounded metadata. Do not store hidden reasoning, provider credentials, cookies, or raw tool payloads.
- Assistant messages include a unique run ID (`UNIQUE(assistant_run_id)`) so a retry cannot append a second final assistant message. They may contain typed UI actions but must not contain executable commands.
- Messages are append-only and belong to one conversation. Accept user messages only while the conversation is `ACTIVE` and no confirmation is `SUBMITTING`/`SUBMISSION_UNKNOWN`. Persist the user turn and its idempotency identity before graph work. Persist an assistant turn only if the conversation and version/run lease still match; discard stale graph output after cancel/expiry or a newer version. Terminal conversations allow authorized reads and safe replay of stored results, not new messages.
- LangGraph runs are work records, not lifecycle owners. A run is scoped to a conversation, message, and observed draft version. Resume a crashed run only if the conversation remains `ACTIVE` and its compare-and-set version still matches; otherwise mark the run interrupted/stale and do not apply its output. Submission reconciliation does not invoke LangGraph or alter draft facts.

Allow multiple independent conversations per requester; each has isolated history and a single logical request draft. Configure finite `AI_MAX_ACTIVE_CONVERSATIONS_PER_USER`, `AI_MAX_CONCURRENT_RUNS_PER_USER`, `AI_MAX_REQUESTS_PER_USER_WINDOW`, and `AI_REQUESTS_PER_USER_WINDOW_SECONDS`, plus exactly one active graph run per conversation (`AI_MAX_CONCURRENT_RUNS_PER_CONVERSATION=1`). Require these values to be set before enabling chat; enforce counters atomically in shared AI persistence, not in one worker's memory. Under a short per-conversation row lock/CAS, check ownership, ACTIVE status, expected conversation/current-draft version, limits, and current run lease before allocating the next message sequence and creating its run. Do not hold a transaction while the provider runs.

A duplicate with the same `clientMessageId` and fingerprint returns stable 202 plus the existing run ID/status while queued/running/retrying; after completion it replays the saved assistant result or terminal run error. Reuse of the same ID with different content returns 409. A different new message arriving while that conversation has an active run returns 409/429 with its in-progress run reference and is not persisted; the browser can retry with the same new message ID after completion. Different conversations can run concurrently up to the per-user limit.

Each run has a lease and monotonically increasing fencing generation tied to the observed conversation/current-draft version. Workers heartbeat; results commit only if the lease/generation/version still match. User cancellation under H2 atomically invalidates the lease and cancels the graph run; late output is ignored. A lease reaper conditionally marks a crashed run `INTERRUPTED` and requeues the same run ID and already-persisted message under a new generation. Old workers cannot commit after lease loss. Provider retries after uncertain timeout may incur extra provider usage, but stay under the same run and budget and cannot create another message, assistant result, or Express submission.

An agent is a logical LangGraph node, not a separate security principal or process. Each node receives only a typed, versioned input and explicit allowlisted capabilities; code enforces that boundary regardless of prompt or model instructions. For this first feature, Request Analyst receives only the current conversation's authorized message references and draft slots. It cannot access arbitrary history or invoke Express business operations. Prohibit arbitrary shell/process execution, HTTP requests, file paths, SQL, and model-selected tools. Enforce deny-by-default network egress limited to the approved provider and fixed authenticated Express paths, plus per-node deadlines, input/output bounds, concurrency, and CPU/memory budgets. Because nodes share a process, enforce hard CPU/memory ceilings at the AI service-container level; the separate parser worker has its own hard resource/time limits. Policy/document parsing, if added later, runs in a restricted worker/container with no provider/database credentials and no network egress. Separate model worker processes are a later measured scaling/isolation choice, not an assumption about current graph nodes.

If LangGraph checkpoints are enabled in Phase 2+, use them only when the reviewed graph-resume requirement justifies them; they are not required for the Phase 1 service skeleton. The payload allowlist is limited to opaque conversation/run IDs, current structured slots, required conversation/draft/graph/schema versions, current lifecycle/run statuses, and evidence IDs. Canonical visible user/assistant messages are stored only in `ai.messages`; do not copy complete message history or retrieved document chunks into checkpoints. A separately reviewed resume requirement is needed before either exception, with an explicit privacy and deletion rule. Checkpoint access verifies the authenticated owner against the referenced conversation and confirms run/version binding; an opaque ID is not authorization. Resume re-reads message content by authorized message ID into request-scoped memory rather than checkpointing the text. Restrict database and component access to the AI schema, encrypt storage/backups at rest and transport in transit, and redact checkpoint values from logs/traces. Checkpoints share the parent's approved expiry/retention and five-minute idempotent cleanup. Cleanup is deferred while an Express attempt is `SUBMITTING`/`SUBMISSION_UNKNOWN`, and no checkpoint may outlive its conversation.

Maintain a dedicated AI operational run record separate from Express business audit. Store correlation/request/conversation/message/run IDs; graph, node, provider/model, prompt and schema versions; status; start/end time and duration; retries; estimated/provider-reported token and cost usage when available; evidence IDs; and sanitized error category. Restrict mutations to the AI service's least-privilege AI-schema role and allowed run-state transitions; restrict reads and retain/delete records under the approved operations/privacy policy. This metadata is operational traceability, not tamper-resistant or append-only business audit. Never write model output into Express `AuditEvent` or `AdminAuditEvent` as a user-approved action. Express continues to own approval decisions, business state, and append-only business audit writes.

Draft record:

- Conversation ID and monotonic draft version.
- Nullable type, category, amount decimal string, and reason until confirmed.
- Per-field provenance: user message ID, exact short text span or source, and whether requester later edited/confirmed the value.
- Missing/ambiguous field list and validation errors; for conflicts, retain every candidate value/evidence reference and keep the effective field null.
- `value_origin` distinguishes `MODEL_EXTRACTION`, `USER_RESOLUTION`, and `USER_EDIT`. A model-normalized value still points to user-message evidence; direct edits/resolutions are explicitly user-authored and never mislabeled as model extraction.
- DraftStatus and last edit time. Every persisted version is an immutable field snapshot; state transitions do not mutate its fields. A new user fact/edit creates a new version. Only the current READY version can start confirmation; confirmation-attempt state is separately stored and uniquely tied to that version.
- Submitted request ID/reference and result timestamp after successful Express response.

Avoid copying the full final request into AI storage. The core Request row is the system of record. Keep a reference and the minimum approved provenance needed to explain how the draft was constructed.

## Pydantic request and extraction schemas

Use strict Pydantic v2 models with extra fields forbidden. Normalize Unicode/text consistently, but preserve user-visible text. Use Decimal from the canonical string; never convert money through binary float.

### Message input

- conversation_id: UUID from route
- client_message_id: UUID, stable across client retries
- text: nonempty string, explicit maximum (proposed 8,000 characters)
- expected_conversation_version: positive integer

Reject attachments and links in the first release unless a separate safe-upload design is approved. Do not fetch user-provided URLs.

### Draft extraction result

- request_type: EXPENSE | ACCESS | null
- category: string | null
- amount: decimal string | null
- reason: string | null
- field_evidence: map from known field name to one or more evidence references
- conflicting_candidates: per-field candidate value/evidence references; the effective field remains null while conflict is unresolved
- missing_fields: list from the fixed field allowlist
- ambiguous_fields: list from the fixed field allowlist
- clarification_question: string | null, maximum 500 characters
- response_text: optional short explanation, maximum 1,500 characters
- schema_version and prompt_version

Every non-null field must have a provenance link. If the model cannot provide a valid user-message evidence span, discard that field and mark it unknown. A user edit is provenance of kind USER_EDIT, not model evidence.

Deterministic validators apply after model output:

- Type must be one of the current API enum values.
- Category and reason must satisfy the Express meaningful text and length rules.
- Amount must be a canonical positive decimal string with no more than 16 integer and 2 fraction digits; reject zero, exponent notation, signs, NaN, Infinity, and ambiguous currency formats.
- No additional keys are accepted.
- Required fields remain missing until they pass these checks.
- The final exact values are shown to the requester before confirmation.

Do not use confidence thresholds to auto-fill unknown values. Confidence can help prioritize a clarification question but cannot override missing evidence or validation.

## Information collection and follow-up

After each user message:

1. Resolve identity and verify conversation ownership before reading messages.
2. Persist the user message idempotently.
3. Build a bounded context from structured draft state and recent turns. Older history may be summarized, but the summary is labeled generated and cannot be treated as source evidence without original message references.
4. Ask the Request Analyst for typed fields, evidence spans, ambiguities, and missing slots.
5. Validate each field and provenance. Preserve user edits unless the requester explicitly changes them.
6. If evidence in one turn or across turns supports contradictory values, retain all candidate evidence references, set that effective field to null, and mark it ambiguous/unresolved. Never use “latest value wins.” Ask the requester to choose a supported alternative or provide a corrected value.
7. Resolve a conflict only after a clear requester response or an explicit PATCH choice/edit. Keep the original conflict evidence on the new immutable draft version. If the response remains ambiguous, keep the field unresolved and ask again. A generated summary cannot resolve a conflict or replace its source messages.
8. Ask one focused question for the highest-value missing field, and a separate question for each real ambiguity. Avoid repeated questions when a valid answer is already present.
9. When all required fields are valid and no required field is unresolved, show the draft card and transition that version from `COLLECTING` to `READY`.

Examples:

- “I need a laptop for a new employee” does not supply amount. Ask for amount and do not estimate.
- “Please buy a monitor for about five hundred” has an uncertain amount and potentially undefined currency; ask the requester to provide the exact supported amount semantics.
- If request type cannot be established from an explicit, unambiguous statement, ask whether it is EXPENSE or ACCESS.
- Do not invent category taxonomy; category is free-form in the current API.
- Do not claim policy compliance without a retrieved, approved and current policy source.

Bound the clarification loop, for example at 8 requester turns or a configured session deadline. If the request remains incomplete, preserve it as incomplete until expiry or cancellation and show the standard request form option.

## Operational limits and retention

Before enabling the feature, configure finite `AI_MAX_ACTIVE_CONVERSATIONS_PER_USER`, `AI_MAX_CONCURRENT_RUNS_PER_USER`, `AI_MAX_REQUESTS_PER_USER_WINDOW`, `AI_REQUESTS_PER_USER_WINDOW_SECONDS`, and `AI_MAX_CONCURRENT_RUNS_PER_CONVERSATION=1`. `AI_MAX_REQUESTS_PER_USER_WINDOW` counts distinct newly accepted requester messages that create graph runs; same-ID replay, assistant response, provider retry, and worker recovery do not consume another request. `AI_MAX_TURNS_PER_CONVERSATION` counts accepted distinct requester messages, including clarification replies, and excludes assistant messages, duplicate replays, and provider retries. Confirmation traffic has its own standard per-user/IP rate limits. Enforce active-conversation and request windows with shared atomic AI-database counters. Return 429 with a safe retry time/reference when a per-user limit is reached. Do not persist a distinct new message rejected because the conversation already has an active run; let the requester retry the same client message ID after that run completes.

Use separate configurable `AI_CONVERSATION_IDLE_TTL` and `AI_CONVERSATION_ABSOLUTE_TTL` values. No exact duration is pre-approved here. Store UTC timestamps (`timestamptz`). The absolute deadline is based on `created_at` and never extends. Refresh the idle deadline only for a newly accepted user message, an explicit draft edit, or first confirmation reservation. Reads, polling, duplicate message/confirmation replay, assistant generation, model retries, and background jobs do not refresh it.

The AI-owned expiry/retention worker runs every five minutes using database UTC time. It conditionally transitions only an `ACTIVE` conversation with no `SUBMITTING`/`SUBMISSION_UNKNOWN` attempt. If a deadline passes while an attempt is unresolved, keep the conversation ACTIVE, set a deferred-expiry marker, and preserve the attempt key, exact payload, digest, messages needed for reconciliation, and checkpoints. Cancellation returns 409 during an unresolved attempt. After reconciliation, success makes the conversation SUBMITTED; definitive rejection permits normal expiry if the deadline passed. All transitions and cleanup are idempotent and retryable.

After approved retention, cleanup covers visible user/assistant messages, immutable draft snapshots and evidence references, generated summaries, LangGraph checkpoints, and derived conversation data. Checkpoints cannot outlive their conversation. Submitted conversations retain only the policy-approved request reference, minimum provenance/status, and operational metadata; raw chat and full payload are removed when no longer required. An unresolved submission attempt is never expired or deleted. The product owner plus legal/privacy and data-security owners must approve exact idle/absolute TTLs, post-expiry message/draft/checkpoint deletion periods, and submitted provenance retention before launch.

Enforce finite settings before provider dispatch: `AI_INPUT_TOKENS_PER_CALL`, `AI_OUTPUT_TOKENS_PER_CALL`, `AI_TOTAL_TOKENS_PER_REQUEST`, `AI_MAX_MODEL_CALLS_PER_REQUEST`, `AI_MAX_TURNS_PER_CONVERSATION`, `AI_MAX_RETRIEVED_CHUNKS`, and `AI_MAX_RETRIEVED_CONTEXT_TOKENS`. Enforce per-call and total limits before dispatch, pass the output-token limit to the provider, and charge retries to the same run budget. If the bounded context would omit evidence needed to explain a conflict, do not truncate it silently; return the form fallback.

Record estimated and provider-reported input/output tokens, provider/model/prompt version, run ID, retry count, and cost/currency when supplied. Use atomic shared usage reservations. Configure `AI_GLOBAL_PROVIDER_USAGE_LIMIT` and its window where usage can be accounted for, plus `AI_PROVIDER_FAILURE_WINDOW_SECONDS`, `AI_PROVIDER_FAILURE_MIN_SAMPLES`, `AI_PROVIDER_FAILURE_RATIO_THRESHOLD`, and `AI_PROVIDER_CIRCUIT_OPEN_SECONDS` for rolling failure detection and open/half-open behavior. An application-side estimated usage/spend threshold stops new calls but is not a guaranteed hard cap. Claim a hard spend cap only if an enforceable provider account control provides it. When a user, token, call, turn, context, global usage, or circuit-breaker limit is reached, stop model work, preserve accepted messages/current draft, and present the existing manual New Request form. Never switch providers silently.

## Draft editing and confirmation

The UI uses a familiar form for the four current request fields. The requester can change any field. PATCH accepts only those fields and a version, creates a new immutable version, and records `USER_EDIT` provenance separately from extraction. Selecting an option to resolve a displayed conflict records `USER_RESOLUTION` and retains references to all competing evidence. The service validates again atomically. If the version is stale, return 409 and reload rather than overwrite.

Before confirmation, show:

- request type, category, amount with explicitly defined currency semantics, and reason;
- any policy evidence with document version/section when policy retrieval is available;
- that normal approval rules still apply;
- a clear confirmation action and a separate edit/cancel action.

Confirmation binds to the exact draft version and exact normalized payload. A client cannot submit arbitrary additional Express fields, assignment IDs, stages, status, or approver IDs.

## Submission and recovery protocol

The browser confirmation identifies an immutable READY draft version and carries X-Client-Request-ID only for AI endpoint response replay. It does not send an Express Idempotency-Key. Use a distinct AI request replay record with a uniqueness constraint on requester plus client request ID. The replay fingerprint includes the operation and draft version. A matching retry replays the saved response or in-progress attempt; a changed fingerprint returns 409. Never forward this client ID to Express.

1. Begin a short AI database transaction. Reserve/resolve the client request replay record, scope the immutable draft version by requester and conversation, then lock the version row or compare-and-set its status.
2. If an attempt already exists for this draft version, retrieve it. Otherwise, after verifying READY status and complete deterministic validation, generate one server-owned, high-entropy Express Idempotency-Key. Persist a confirmation attempt with the immutable draft ID/version, canonical UTF-8 JSON payload containing only type/category/amount/reason, SHA-256 digest of those exact bytes, key, status SUBMITTING, and timestamps. Send the stored bytes unchanged. Enforce UNIQUE(draft_id, draft_version) and UNIQUE(express_idempotency_key). Commit before network I/O.
3. If another confirmation races with this transaction, it loses the compare-and-set/unique insert, reloads the existing attempt, and reuses exactly that payload and key. A different X-Client-Request-ID for the same draft version still resolves to the same attempt. No request path or worker may mint a second downstream key for one version.
4. Outside the transaction, call Express POST /api/v1/requests with only the stored payload snapshot, the same currently authenticated requester session, Origin, CSRF header, and stored Express Idempotency-Key. Verify the payload digest before sending. Express rechecks the active REQUESTER role and performs authoritative validation, assignment, idempotency, and transactional audit.
5. On 201, including a receipt replay, persist SUBMITTED and the request ID/reference; return the saved AI endpoint result for the client request ID.
6. Mark an attempt DEFINITIVELY_REJECTED only when Express's response contract proves that this attempt created no request and no earlier attempt for the same key/version has an unresolved outcome. A validation/auth/business response received after a timeout or other ambiguous attempt does not by itself prove that the earlier call did not commit; keep the attempt SUBMISSION_UNKNOWN until authoritative reconciliation. A definitive rejection returns safe field-level feedback but never makes the same draft version eligible for a replacement key. A requester edit creates a new immutable draft version, for which a new downstream key may be generated.
7. Treat timeout, connection loss, 5xx, malformed response, or Express IDEMPOTENCY_CONFLICT as SUBMISSION_UNKNOWN/RECONCILIATION_REQUIRED. Do not mark the attempt rejected, create a new key, or allow a changed submission while the outcome is unresolved. Retry only the exact stored payload with the exact stored key. Express's matching requester-scoped receipt replays a prior committed request; an idempotency conflict is not proof that no request exists.

Never persist or replay the browser cookie. A synchronous retry requires a current authenticated requester session, and Express rechecks role. A recovery worker may reconcile using the same attempt key, payload, and digest only through a separately reviewed, narrowly scoped service-authenticated Express operation; it may look up/replay the confirmed attempt but must not create a fresh request. If no receipt exists, keep the attempt unresolved until the requester can retry the same attempt with a valid session or a separately reviewed Express authorization mechanism is available. If AI persistence fails after Express succeeds, the durable attempt key and exact payload remain the recovery reference. Do not rely on the browser to remember either value.

## Authorization and cross-user isolation

- Resolve user identity and roles from Express. FastAPI does not issue or independently verify the browser JWT.
- Scope all conversation, message, draft and run reads/writes by both conversation ID and requester ID.
- Use private service networking and an allowlisted Express base URL. Do not use arbitrary URL tools or trust user-controlled forwarding headers.
- Verify CSRF and origin on every unsafe AI route. Express validates them again on confirmation.
- Require REQUESTER for conversation creation and request confirmation. The role is rechecked by Express during submission.
- Use 404 for both missing and non-owned conversations. Do not leak user email, role inventory or record existence.
- Use per-user, per-IP and global rate/concurrency caps; size and time limits apply before model work.
- AI tools retrieving history must use existing Express access predicates. For the first feature, the Request Analyst only needs the current conversation and user-provided text.

## Failure and recovery behavior

Persist one analysis run per accepted client message with `RunStatus`: `QUEUED`, `RUNNING`, `RETRY_WAIT`, `SUCCEEDED`, `FAILED`, `REFUSED`, `CANCELLED`, or `INTERRUPTED`. `SUCCEEDED`, `FAILED`, `REFUSED`, and `CANCELLED` are terminal. A worker lease and fencing generation control who can commit. Lease expiry after a crash marks the run INTERRUPTED; while the conversation remains ACTIVE and the observed conversation/draft versions are current, a conditional recovery transition requeues the same run ID/message ID with a new fencing generation. Otherwise transition it to terminal FAILED with a stale/cancelled reason. A duplicate for a recoverable interrupted run returns 202 and the same run ID; terminal duplicates replay the stored result/status. Cancellation invalidates the lease; late output is discarded.

Provider outcomes are handled as follows:

| Outcome                   | Classification and behavior                                                                                                                                                                      |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Timeout / connection loss | Transient; provider charge may be unknown. Retry at most twice with capped exponential backoff and jitter within the same run deadline and budget. Exhaustion persists FAILED.                   |
| HTTP 429                  | Transient; honor `Retry-After` only when it fits the deadline and configured backoff cap. Retry at most twice; otherwise persist FAILED.                                                         |
| HTTP 5xx                  | Transient; retry at most twice with capped exponential backoff and jitter, then persist FAILED.                                                                                                  |
| Invalid structured output | Non-transient schema failure: discard candidate fields, preserve prior draft/evidence, persist FAILED, and return a safe schema error/manual-form option. No automatic retry or provider switch. |
| Policy refusal            | Persist REFUSED, do not retry or switch provider, preserve prior messages/draft, and return one safe refusal/manual-form option.                                                                 |

`AI_PROVIDER_MAX_RETRIES` may be configured from zero through two; call retries consume `AI_MAX_MODEL_CALLS_PER_REQUEST`. Each retry uses the same provider, model, prompt version, run ID, and client message ID. A same-ID duplicate during QUEUED/RUNNING/RETRY_WAIT gets stable 202 with run ID/status; a terminal duplicate replays the saved result or error. A retry does not append another user or assistant message: the final assistant response/refusal is committed at most once under unique `assistant_run_id`; schema/transport failures replay their terminal typed error. A requester choosing to try again after a terminal failure sends a new explicit turn with a new client message ID. Provider output never invokes Express submission.

| Failure                              | Behavior                                                                                                                                 |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- |
| Invalid session / expired cookie     | Stop before reading conversation; return 401 and let React session restoration/logout behavior run                                       |
| Resolver unavailable or timeout      | Return 503 before new conversation reads/writes or model work; never use stale identity or fall back to public /users/me                 |
| CSRF/origin mismatch                 | Reject before persistence or model call                                                                                                  |
| Provider timeout, 429 or 5xx         | Retry same run/message at most twice with bounded jitter/backoff, same model and budget; then persist FAILED and offer retry/manual form |
| Invalid structured output            | Discard candidate fields; preserve prior draft/evidence; persist FAILED; return safe schema error/manual-form choice                     |
| Policy refusal                       | Persist REFUSED; preserve prior messages/draft; return one safe refusal/manual-form choice; do not retry/switch provider                 |
| Express validation error             | Only a proven no-request result with no earlier ambiguous call marks that version REJECTED; edits append a new version                   |
| Express auth/role rejection          | A response after an ambiguous attempt does not resolve its outcome; preserve SUBMISSION_UNKNOWN and same key/payload                     |
| Stale draft version                  | 409 with current draft version; require reload/merge and new confirmation                                                                |
| Duplicate message                    | Same ID/fingerprint in progress returns 202 and run ID; terminal duplicate replays one stored result/error; payload mismatch returns 409 |
| Duplicate confirmation request       | Replay by X-Client-Request-ID; all client IDs for the same draft version map to one stored Express attempt                               |
| Definitive Express rejection         | Keep the attempt rejected; allow a new key only for a requester-edited new immutable draft version                                       |
| Confirmation timeout or key conflict | Mark outcome unknown; keep the same exact payload/key and block any new downstream key until reconciled                                  |
| Service outage                       | Existing deterministic New Request page remains usable                                                                                   |
| Retention expiry                     | Expire only with no SUBMITTING/UNKNOWN attempt; otherwise defer terminal expiry and retain reconciliation data                           |

Use bounded request deadline, graph recursion/turn limit, model token ceiling, and request cancellation. Do not hold a database connection/transaction while waiting for a provider.

## Human-readable evidence and UI

Label provenance in the draft UI, for example “From your message” or “You edited this field”. Show cited policy name, version, section, and link only when that source is authorized and approved. Mark risk or policy comments advisory. Do not show a single opaque confidence score as if it were a guarantee.

Assistant output is untrusted text. Render escaped text only; no HTML/Markdown execution, active links or embedded scripts. Keyboard and screen-reader behavior should match existing forms. Show clear loading, retry, validation, expiry, and cancellation states.

## Privacy and retention

Request text may contain financial and personal information. Before the first provider call:

- Agree on legal basis, provider data processing terms, model training/retention defaults, region, and deletion behavior.
- Send only necessary current conversation facts; do not send unrelated account, request, audit or credential data.
- Redact logs. Store only visible turns and minimal provenance needed for draft recovery.
- Define a short configurable expiry for abandoned conversations and a separate retention decision for submitted-draft provenance.
- Encrypt external transport and use database access controls. Do not store provider request headers, session cookies, bearer tokens, CSRF values, or raw secrets.
- Provide clear UX that the requester is using AI and should not enter passwords, secrets, or unnecessary sensitive data.

## Evaluation dataset and release gates

Use a versioned synthetic dataset for repository fixtures and default CI. Do not put raw or production-derived conversations in fixtures, test snapshots, prompt examples, or ordinary CI artifacts. Properly de-identified examples require privacy/security approval and stay in a separately access-controlled evaluation store. Keep development/tuning and locked evaluation partitions disjoint by case ID and source case; do not tune prompts, labels, or thresholds on the locked partition. Every dataset release is immutable and records version/content hash, label/schema version, steward, approval, change reason, and coverage. Dataset corrections or additions require review and a new version; each evaluation result records dataset hash, code, model/provider, prompt, configuration, and per-case outcomes.

The AI owner stewards the dataset and evaluation code. The product owner approves request field, missing/ambiguous, contradiction, and expected refusal labels; policy owners approve document/version/section/citation labels for later RAG; privacy/security owners approve de-identification, access, and permitted use. Relevant owners review dataset and gate changes before release.

Gold labels identify supported or absent values for every required field; missing/ambiguous/contradictory facts and competing evidence spans; the correct clarification requirement; exact evidence spans and whether provenance is model extraction, user resolution, or user edit; correct policy document/version/section/supporting citation or no valid citation; and expected refusal/manual-form behavior. Apply deterministic field-specific normalization before scoring and preserve semantic distinctions.

Report field exact-match accuracy, unsupported-value rate, clarification recall, structured-output validity, latency p50/p95, and tokens/cost per run and successful conversation. When RAG is introduced, also report citation correctness and cross-user/scope retrieval. Release requires owner-approved numeric thresholds for quality, latency, cost, and sample coverage; those numeric thresholds are pending approval and block release until approved. Unsupported accepted field values, ungrounded accepted draft fields, and unauthorized retrieval have zero tolerance; invalid structured output is never applied to state. Citation/retrieval gates apply to the RAG phase and are not a Phase 1 dependency.

## Required tests before release

- Extraction tests: absent amount, zero, decimals, negative, ambiguous currency, multi-fact messages, same-turn and cross-turn contradictions, explicit conflict resolution, corrections, unsupported types, and hallucination attempts. Assert conflict fields stay null until requester resolution and latest-value-wins never occurs.
- Provenance tests: every accepted field links to a user message or explicit edit/resolution; `MODEL_EXTRACTION`, `USER_RESOLUTION`, and `USER_EDIT` remain distinguishable; all competing evidence references survive resolution; fabricated offsets/IDs clear the field.
- Validation tests: same maxima and decimal semantics as Express; no extra fields or assignment/status data.
- Conversation tests: owner isolation, multiple independent conversations, configured active-conversation/run/request limits, non-owner 404, each allowed/forbidden ConversationStatus and DraftStatus transition, terminal-state enforcement, expiry/cancel/confirm CAS races, expiry deferred while an attempt is unresolved, immutable version supersession, new conversation for a second request, unique message sequence/client ID constraints, in-progress 202 and completed replay, payload mismatch 409, one run per conversation, cancellation fencing, lease expiry/recovery, stale graph output rejection, and optimistic version conflict.
- Confirmation tests: no submission before confirmation; browser does not provide the Express key; concurrent confirms and distinct AI client IDs for one immutable version produce one downstream attempt; same client ID replays only for the same fingerprint; changed fingerprint returns 409; same-key/same-payload retry after response loss produces one request; digest mismatch and Express idempotency conflict do not create a new key; a new key is created only after a definitive no-request rejection with no unresolved earlier outcome and a new draft version; a role rejection after an ambiguous attempt does not clear the unknown outcome; and Express role rejection prevents a new submission.
- Operations tests: idle versus absolute TTL, which accepted actions refresh idle time, UTC boundary behavior, five-minute expiry worker CAS races, idempotent/retried cleanup of messages/drafts/summaries/checkpoints, unresolved attempt retention past both TTLs, per-call/total token and model-call caps, turn/chunk/context limits, per-user/global usage thresholds, circuit-breaker open/half-open behavior, and manual fallback without data loss.
- Provider-failure tests: timeout/429/5xx bounded jittered retry using the same run/message/model/prompt, exhausted retry status, invalid structured output discarded without auto-retry, refusal persisted without retry/provider switch, worker crash during retry, usage recorded, duplicate assistant suppression, and prior message/draft preservation.
- Security tests: prompt injection in messages, malicious links, oversized inputs, XSS, direct FastAPI public access, forged identity headers, missing/invalid/rotated service credentials, expired/revoked sessions, CSRF/origin failures, role change between draft and confirm, resolver timeout/outage, provider/tool injection, and redaction of cookie/Authorization/CSRF/service credential/idempotency key from logs and traces.
- Capability/checkpoint/audit tests: each node rejects untyped or non-allowlisted capabilities; shell, arbitrary HTTP, unrestricted SQL and arbitrary file access are unavailable; network egress and per-node time/output/resource limits are enforced; if checkpoints are enabled, payloads contain only the allowlist, owner/version checks prevent cross-requester reads, message/chunk copies are absent, and expiry cleanup removes checkpoints with parent data while deferring unresolved submission attempts; AI run records use restricted transitions/access and retention, and no model output is written as a business audit event. The separate credential-free/no-network parser-worker test is a Phase 3 gate, before document ingestion is enabled.
- Database safety tests: every AI database-backed suite makes `SELECT current_database()` its first database operation, accepts only `aegiscore_ai_test`, and fails before migration application, fixture creation/cleanup/seeding/mutation, or test reads otherwise. AI tests use only the dedicated disposable CI database, never the Compose development database; preserve the existing API guard requiring `aegiscore_test`. Phase 1 CI uses PostgreSQL 17 without pgvector; only Phase 3 vector-migration CI uses an exact pinned PG17-compatible pgvector version/digest. Test fresh migrations separately from upgrade/restore against a disposable existing-volume copy.
- End-to-end tests with fake provider and a disposable seeded `aegiscore_ai_test` database. Assert request, assignment, receipt, and audit row outcomes through Express; verify AI service has no write capability on core tables.
- Evaluation tests: disjoint development/locked evaluation cases, immutable dataset version/hash, label consistency, required-field exact-match, unsupported-value, clarification-recall, structured-output, latency/cost metrics, and (in Phase 3 only) citation correctness and zero unauthorized scope retrieval. Fail the release gate if owner-approved numeric thresholds or minimum coverage are not met; zero-tolerance safety failures always block.
- UI tests for keyboard/accessibility, session expiry, correction, refusal, retry, and standard-form fallback.

## Decisions required before implementation

### Before Phase 1 service foundation

1. Assign the AI service owner and Alembic migration operator/role; Express/Prisma continues to own public business tables.
2. Assign service credential delivery/rotation, verified service-to-service TLS/network controls, and disposable CI database/identity-guard owners. The Express resolver contract is selected, but the endpoint and infrastructure controls remain future implementation requirements.

### Before Phase 2 request creation

1. Define currency and amount meaning for both request types.
2. Approve exact conversation/message retention and deletion policy.
3. Approve provider/model, region, data terms, budget, and fallback policy before any live provider call.
4. Approve the evaluation dataset owner, synthetic corpus/labels/locked split, numeric quality/latency/cost thresholds, and minimum sample coverage.
5. Keep the first user-facing release focused on request fields; policy lookup and embeddings remain Phase 3.
