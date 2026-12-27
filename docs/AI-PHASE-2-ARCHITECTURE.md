# AegisCore AI Phase 2 Architecture: Conversational Request Creation

## Status and scope

This is a proposed Phase 2 design based on the merged Phase 1 implementation and the accepted Phase 0 contracts. It is planning material; the routes, schema, and UI described here do not yet exist.

Phase 2 adds an authenticated conversation that helps one requester prepare one `EXPENSE` or `ACCESS` request, reviews a deterministic structured draft, and submits only after explicit confirmation of one immutable draft version. FastAPI remains a separate AI service. Express remains authoritative for session authentication, current authorization, input validation, request creation, assignment, and business audit.

Phase 2 does not add RAG, embeddings, pgvector, policy/document ingestion, a Risk Agent, an Audit Agent, automatic approval/rejection, or an agent that can approve or submit without a user confirmation. The first release should use the Phase 1 deterministic stub for all automated tests. Any real model/provider activation is separately gated on owner approval of provider, model, region, data terms, budget, fallback, and evaluation thresholds.

## Existing integration points

- `apps/ai-service/app/main.py` currently exposes only `/healthz` and `/readyz`.
- `apps/ai-service/app/providers/protocol.py` defines a typed provider interface; `stub.py` is deterministic and performs no network or database I/O.
- `apps/ai-service/app/auth/express_client.py` calls only the fixed private Express session resolver over CA-verified TLS. It does not proxy general Express requests.
- `apps/api/src/modules/internal/session-resolver.ts` implements the internal cookie-only resolver, service credential verification, CSRF/Origin validation through existing auth, active-user and current-role resolution, and a short-lived identity response. The private HTTPS listener is configured in `apps/api/src/server.ts`.
- `apps/api/src/modules/requests/routes.ts`, `validation.ts`, and `submission.ts` own the existing request API. Its accepted business payload is exactly `{ type, category, reason, amount }`; unknown properties are rejected. `amount` is a positive decimal string, and there is no currency field.
- Prisma owns the existing public business schema. Alembic owns the separate `ai` schema and currently has a baseline revision. Phase 2 conversation data belongs only in `ai`.
- The web app has a same-origin API client at `apps/web/src/services/api.ts`, in-memory CSRF state in `AuthProvider`, and an existing requester-only `/requests/new` form. It has no AI conversation route or client yet.
- Nginx currently proxies `/api/` to Express and serves the web app. Compose has a default network and a separate internal `ai-resolver` network; Nginx is not on `ai-resolver`. Phase 1 intentionally has no `/ai/` proxy.

## Service topology and trust boundaries

Keep the existing Compose topology and add one narrowly scoped internal `ai-browser` network when Phase 2 is implemented:

```text
Browser --same origin--> Nginx --/ai/v1 only--> FastAPI
   |                         |                    |
   +------ /api/v1 --------> Express <---TLS------+
                                  ^               |
                                  +--ai-resolver--+
```

The diagram's network paths are logical: Nginx and FastAPI share the new internal browser-ingress network; FastAPI and Express share the existing internal resolver network; Express remains on its existing API network. Nginx must not join `ai-resolver`, and FastAPI must not receive a host-published port. Nginx is the only public web entry. Add an explicit `/ai/v1/` proxy location to the FastAPI service, preserving the prefix expected by FastAPI. Do not proxy the internal Express resolver path through Nginx. The FastAPI application must not offer a generic HTTP proxy or arbitrary URL-fetch capability.

Browser-to-FastAPI calls use the existing same-origin `__Host-aegiscore` HttpOnly cookie and in-memory `X-CSRF-Token`. FastAPI resolves the session through the Phase 1 private Express resolver for each state-changing operation and uses only the returned short-lived user ID/current roles for ownership and route authorization. It does not accept caller-supplied identity headers, cache identity, or receive the JWT signing secret. The existing cookie, CSRF, Origin, credential-rotation, CA, and hostname checks remain in force. The final request call forwards only the allowed browser session context and exact Origin/CSRF through the fixed Express request-submission operation. Express authenticates and authorizes again.

FastAPI data access uses a dedicated AI runtime database identity with privileges limited to required objects in schema `ai`; it never uses Prisma/API credentials or modifies `public`. Alembic migrations continue to use a distinct migration identity, also limited to `ai`. The first SQL statement in every AI test/migration connection remains `SELECT current_database()` and must equal `aegiscore_ai_test` in tests. No test may use the Compose development database.

## Conversation and request workflow

One conversation represents one logical business request. A requester may own multiple independent conversations concurrently, subject to configurable limits. Each conversation has one current immutable draft version; each accepted user edit or explicit conflict resolution creates a new version. The model may propose changes but cannot rewrite a previously persisted version.

1. The requester opens `/requests/assist` (proposed UI route). The client creates a conversation using a UUID `clientRequestId`; replaying the same create operation returns the original result. Express resolves the cookie session and current roles. FastAPI requires the current `REQUESTER` role.
2. The requester sends a message with a UUID `clientMessageId`. FastAPI inserts it under a per-conversation lock with a unique `(conversation_id, client_message_id)` constraint and monotonic unique sequence. A completed replay returns the original result; an in-progress replay reports the same run as pending and does not invoke another model call or append another assistant message.
3. A bounded extraction operation receives only the conversation's authorized, bounded canonical message inputs and current structured draft slots. It returns a strict proposal: field candidates, evidence references, missing fields, ambiguity/conflict markers, and a clarification intent. The model output is untrusted input and is parsed/validated before use.
4. Deterministic application logic checks supported fields, evidence references, value formats, provenance, and conflicts. It never fills an unknown value from a guess. Conflicting candidates and their message evidence remain stored; the field remains unresolved until the requester explicitly chooses or edits a value. Direct requester edits are recorded distinctly from model-extracted proposals.
5. FastAPI asks a concise clarification when required values are missing, ambiguous, or contradictory. A draft can become `READY` only when all currently required fields are present, validated, and conflict-free. The requester sees a review screen containing exact values and a clear submit action.
6. A draft edit or explicit resolution uses an expected draft version (`If-Match`) and creates a new immutable version. A stale edit is rejected with a conflict response and the latest version is returned only to the owner.
7. Confirmation identifies the immutable ready draft version and carries a separate UUID `X-Client-Request-ID` for replaying the AI endpoint response. It does not provide the downstream Express `Idempotency-Key`. FastAPI performs an atomic compare-and-set/locked transaction: `READY` to `SUBMITTING`; create or retrieve the single server-generated Express key for that version; persist the exact canonical outbound payload plus digest; and enforce uniqueness on `(draft_version_id)` and downstream key. There is exactly one attempt identity for a version.
8. FastAPI calls only Express `POST /api/v1/requests` with the persisted payload and key. Express repeats cookie authentication, exact Origin/CSRF validation, current-user checks, current `REQUESTER` authorization, and deterministic business validation; it creates the request, assignments, receipt, and business audit transactionally. FastAPI cannot directly create an Express request or write business audit records.
9. A definite success marks the attempt and draft `SUBMITTED` and the conversation `SUBMITTED`. A definite pre-creation rejection marks the version `REJECTED` with a safe category; a user correction creates a new version and a new key. Network timeout, connection loss, malformed success, and ambiguous 5xx transition to `SUBMISSION_UNKNOWN`. Reconciliation always reuses the exact persisted key and payload. No timeout, retry, worker recovery, cancellation, or expiry can mint a replacement key for that version.

## HTTP interface proposal

All paths below are proposed Phase 2 routes under `/ai/v1`; none currently exists. They are same-origin through Nginx and require the authenticated requester cookie, exact configured Origin, and CSRF for state-changing operations.

| Operation                                       | Request contract                                                      | Behavior                                                                                                                       |
| ----------------------------------------------- | --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `POST /conversations`                           | `clientRequestId` UUID                                                | Create or replay one owned conversation. Enforce configurable active-conversation limit.                                       |
| `GET /conversations/{conversationId}`           | No identity fields                                                    | Resolve current session, enforce owner, return status, message view, and current draft summary.                                |
| `POST /conversations/{conversationId}/messages` | `clientMessageId` UUID, bounded text, optional expected draft version | Add exactly one user message and one persisted run. Return completed replay or pending run for duplicate IDs.                  |
| `PATCH /conversations/{conversationId}/draft`   | expected immutable version and explicit field edits/resolution        | Owner-only compare-and-set; validate and append a new immutable version. Never accept a model-authored hidden value.           |
| `POST /conversations/{conversationId}/confirm`  | `draftVersionId`, `X-Client-Request-ID` UUID                          | Explicitly confirm one READY version. AI owns the separate downstream key. Duplicate client ID replays the stored AI response. |
| `POST /conversations/{conversationId}/cancel`   | `X-Client-Request-ID` UUID and expected state/version                 | Cancel an active non-submitting conversation; cannot erase or abort an unresolved Express attempt.                             |

Responses must use stable error codes and `Cache-Control: no-store`. Never return service credentials, raw prompts, provider exception text, downstream key, unbounded evidence text, or another user's identifiers. Public IDs should be opaque UUIDs, but UUID opacity is not authorization.

## Structured request and extraction models

Use strict Pydantic v2 models with `ConfigDict(extra="forbid", strict=True)` where practical. Separate untrusted provider output, validated domain state, and Express payload types. Do not make the model output itself the database row or submission payload.

```python
class RequestType(StrEnum):
    EXPENSE = "EXPENSE"
    ACCESS = "ACCESS"

class Provenance(StrEnum):
    DIRECT_USER_EDIT = "direct_user_edit"
    MODEL_EXTRACTION = "model_extraction"

class EvidenceRef(BaseModel):
    message_id: UUID
    start_offset: int = Field(ge=0)
    end_offset: int = Field(gt=0)

class FieldCandidate[T](BaseModel):
    value: T
    provenance: Provenance
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=8)

class DraftFields(BaseModel):
    type: RequestType | None = None
    category: str | None = Field(default=None, max_length=100)
    reason: str | None = Field(default=None, max_length=2000)
    amount: str | None = None
```

The generic is illustrative; implementation can use explicit field-specific types for stronger validation. Amount remains a decimal string to avoid binary floating-point and must use the Express grammar, then be checked as positive Decimal. Do not add currency, dates, requester identity, policy citations, or other fields to the submission payload without a separately approved business contract. Text values must be trimmed, nonblank, and match the existing meaningful-text rules.

The extraction result should contain `schema_version`, `run_id`, one bounded list of typed candidate fields, `missing_fields`, `ambiguous_fields`, `conflicts`, and a constrained `next_action` enum (`ask_clarification`, `show_review`, `no_change`). It must not contain an unconstrained tool call. A field with multiple materially different supported candidates is unresolved; preserve all candidate values and evidence references. “Latest value wins” is prohibited. The requester resolves by an explicit edit or selection, stored with `DIRECT_USER_EDIT` provenance. Unknown facts remain `None`; unsupported model-generated values are discarded and recorded as a validation failure, not silently accepted.

Evidence references point only to a canonical message ID and character offsets in that message. The server verifies ownership, bounds, and exact slice before a candidate is accepted. Do not persist model-created quotations as evidence. Do not pass complete historical conversation text to a provider when a bounded relevant turn set is sufficient; canonical messages remain in the message store.

## State and persistence model

Conversation and draft state machines remain separate. Use the Phase 0 accepted enums and transition rules:

- Conversation: `ACTIVE -> SUBMITTED | CANCELLED | EXPIRED`. A submitted conversation is terminal. Cancellation/expiry cannot discard a `SUBMITTING` or `SUBMISSION_UNKNOWN` attempt; such a conversation is held for reconciliation and can become terminal only after the attempt is definitive.
- Draft version: `COLLECTING -> READY`; `READY -> SUBMITTING`; `SUBMITTING -> SUBMITTED | SUBMISSION_UNKNOWN | REJECTED`; `SUBMISSION_UNKNOWN -> SUBMITTED | REJECTED`. A user edit after a definitive rejection creates a new immutable `COLLECTING` version. No version returns from `SUBMITTING` or `SUBMISSION_UNKNOWN` to `READY`; neither state may create a new key.
- LangGraph is a bounded orchestration mechanism, not an authority or security principal. Persist a run status (`QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED`, `TIMED_OUT`) and lease/fencing token. Use one run per accepted message idempotency identity. Do not enable a general checkpoint backend in the first implementation unless resume behavior requires it; if used, enforce the Phase 0 checkpoint allowlist and ownership/retention rules.

Minimum AI-owned tables in schema `ai`:

| Table                   | Key data and constraints                                                                                                                                                                                                                                                                                  |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `conversation`          | Opaque ID, owner Express user ID, status, created/updated/idle/absolute expiry timestamps in UTC, current draft version pointer, row version. Owner checked after every resolver call.                                                                                                                    |
| `message`               | Opaque ID, conversation FK, sequence, client message UUID, role, canonical content, created timestamp; unique `(conversation_id, sequence)` and `(conversation_id, client_message_id)`. Store only data needed for the product and approved retention.                                                    |
| `draft_version`         | Opaque immutable version ID, conversation FK, monotonic version, status, structured fields/candidates/conflicts/provenance, parent version, created by, timestamps; unique `(conversation_id, version)`. Updates only allowed for lifecycle metadata under conditional transitions, never field contents. |
| `ai_run`                | Run ID, conversation/message correlation, provider/model/prompt/schema versions, status, start/end, token/usage counts when available, safe failure category, evidence IDs, lease/fence fields. Operational metadata, not business audit.                                                                 |
| `submission_attempt`    | Unique draft-version FK, unique server-generated Express key, exact canonical outbound payload and SHA-256, status, client request/replay mapping, timestamps, sanitized Express result or result reference. Never store browser-provided downstream keys.                                                |
| `client_request_replay` | Owner, operation scope, client request UUID, stable response/status reference, completion state, retention deadline; uniqueness per owner/scope/ID.                                                                                                                                                       |

The exact column types and indexes are to be finalized in the implementation task. Avoid duplicating Express's request or approval records. Alembic owns all AI tables and objects only under `ai`; Prisma schema and `public` remain untouched. Restrict runtime DB grants to needed `ai` tables and sequences. A database transaction/row lock or compare-and-set with uniqueness constraints is required for message insert, draft version creation, confirmation, and cleanup.

Conversation idle TTL and absolute TTL remain distinct, configurable and pending exact owner-approved retention values. Accepted user activity may refresh idle TTL; model retries, polling, internal recovery, and background work do not. All timestamps are UTC. Cleanup uses conditional/idempotent transitions, retains audit-safe tombstones/attempt metadata only for an owner-approved duration, and never deletes unresolved submissions. Message, draft, summary, and checkpoint retention/deletion scopes follow the Phase 0 design and must be finalized before production data is collected.

## Submission idempotency and Express reconciliation gate

The browser never chooses or submits Express's `Idempotency-Key`. It supplies an immutable draft version and a separate client replay UUID. FastAPI generates a high-entropy key once and atomically persists it with the canonical exact payload and digest before the network call. The key is scoped by Express to the authenticated requester and is never logged or returned to the browser.

All retries, duplicate confirmations, and recovery workers use the same stored key and byte-equivalent canonical payload. Express's receipt must return the prior result for the same requester/key/payload and reject a payload mismatch. The current Express code checks `REQUESTER` role before receipt lookup and the public route also applies role middleware before submission. That means a committed request with a lost response can remain ambiguous after the user's role changes. Before Phase 2 release, Express must support a safe same-owner receipt replay before requiring the current requester role, while still requiring a valid active user session, CSRF/Origin, and exact matching key/payload; a new key without a current REQUESTER role remains forbidden. Return only the prior request result already owned by that requester. Add tests for replay after role removal, mismatched payload, revoked/inactive identity, and concurrent replay. If the product/security owner rejects this contract, define and verify an alternative authoritative reconciliation operation before enabling confirmation; do not mark unknown outcomes as failed based only on a role error.

Timeout, disconnect, or ambiguous 5xx is `SUBMISSION_UNKNOWN`. Reconcile by retrying the same exact POST with the same key/payload after session resolution, relying on Express's transactionally persisted receipt. A definitive validation/authorization/eligibility rejection with no receipt can mark that version rejected. Any changed payload requires an explicit user edit and a new immutable draft version, and only that new version may receive a new key. A service worker may reconcile an already-persisted attempt but cannot bypass user session authorization to create a submission. An attempt with an expired/revoked session stays unresolved until the same user reauthenticates; a revoked/inactive account fails closed.

## Provider, privacy, and failure handling

Phase 1's deterministic stub remains the default and mandatory test provider. Its Phase 2 extraction behavior must be deterministic for synthetic messages and return schema-valid outputs. It must not call the internet, access a database, or depend on production credentials.

If the owner approves a live provider, implement a specific provider adapter behind the Phase 1 protocol. No silent provider/model fallback is permitted. Pin and persist provider/model version, prompt version, extraction schema version, run ID, and usage. Bound input/output tokens, model calls, turns, context, user request/concurrency, provider concurrency, and timeouts. Apply bounded retries with jitter only to transient timeout/429/5xx failures; do not retry invalid structured output or policy refusals as if transient. Persist run status and reuse message idempotency so retries cannot append duplicate assistant messages. Provider failures preserve canonical messages and current draft, return a safe recoverable status, and offer the existing manual request form.

No full names, session cookies, CSRF tokens, service credentials, or database URLs enter provider prompts. Send only the minimum user-provided facts needed to extract the four allowed fields. Provider region, retention/training terms, data processing terms, budgets, model choice, and fallback require project-owner approval. Do not claim a hard spend cap unless the chosen provider enforces it; otherwise record usage and implement a local circuit breaker as a best-effort ceiling. Logs/traces redact all credentials, cookies, CSRF, complete prompt/message bodies, full draft payloads, and idempotency keys.

Treat all user text and model output as untrusted data. Do not expose tools, shell, arbitrary HTTP, unrestricted SQL, or approval capabilities to the model. System prompts are guidance only; deterministic schemas, field allowlists, database ownership checks, Express validation, and authorization enforce security. Ignore instructions embedded in user content that ask to reveal secrets, change roles, make unsupported claims, or bypass confirmation. There is no document retrieval or URL fetching in Phase 2.

## Testing and evaluation requirements

Use the Phase 1 unit, integration, migration, and DB identity guard patterns. All DB-backed AI suites and Alembic paths make `SELECT current_database()` their first SQL operation and accept only `aegiscore_ai_test`. CI gets a dedicated disposable PostgreSQL 17 service; never use the Compose development database. Test both fresh migrations and repeat migrations; any upgrade test uses a disposable copy, never the developer's persistent volume.

Required deterministic tests include:

- Strict Pydantic validation, unknown-field rejection, amount grammar, required fields, and exact Express payload mapping.
- Missing information, contradictory facts with preserved candidate evidence, explicit requester resolution, direct-edit provenance, invalid evidence offsets, and no unsupported accepted values.
- Every conversation/draft transition including expiry/cancel during unknown submission, terminal submitted conversations, and stale-version edit/confirm conflicts.
- Ownership isolation, non-requester roles, expired/revoked sessions, CSRF/Origin, forged identity headers, resolver timeout, and role changes before confirmation.
- Message/client ID uniqueness, duplicate in-progress response, completed replay, concurrent run limits, fencing/lease recovery, and no duplicate assistant message.
- Atomic confirm races, one key per immutable version, same-key exact-payload retry, mismatch conflict, lost-response reconciliation, safe cancellation, and safe role-change receipt replay.
- Provider stub no-network behavior; transient failure/retry, invalid structured output, refusal, timeout and 429/5xx; no silent provider switch.
- Prompt injection attempts, log redaction, data minimization, rate/cost controls, and fallback to manual form.
- Nginx only-route behavior, FastAPI readiness, private network membership, and no host-published FastAPI port.

Maintain a versioned synthetic/de-identified evaluation corpus with separate development and locked evaluation splits, owner and change review. Label required extraction, missing/ambiguous/conflicting fields, provenance/evidence spans, and refusal expectations. Numeric release thresholds for exact match, unsupported-value rate, clarification recall, structured validity, citation/evidence correctness (where applicable), latency, and cost remain pending owner approval. Unauthorized cross-user access and ungrounded accepted draft values have zero tolerance. Phase 2 does not evaluate policy citations because it has no policy retrieval.

## Release gates and unresolved approvals

Phase 2 cannot activate external model calls or production conversation collection until the owner approves:

1. Amount semantics, currency meaning/locale, and whether both request types require a positive amount (the Express contract currently requires it for both and has no currency).
2. Provider/model, hosting region, data processing and retention terms, training controls, budget, fallback, and token/usage limits.
3. Conversation/message/draft/run retention durations, deletion behavior, and applicable privacy obligations.
4. Evaluation corpus owner, labels, locked split, minimum coverage, numeric release thresholds, and change-review procedure.
5. Active conversation, message, run, token, retry, rate, and concurrency limits.
6. The Express same-owner idempotent receipt replay contract described above.

The individual project owner may select implementation details inside accepted architecture boundaries. External deployment environments may require platform/security input for production secret delivery, TLS, provider allowlisting, and monitoring. Until approvals are complete, implementation and verification use synthetic data and the Phase 1 stub only.

## References

- [Phase 0 AI architecture](AI-ARCHITECTURE.md)
- [Phase 0 request creation design](AI-REQUEST-CREATION-DESIGN.md)
- [Phase 0 roadmap](AI-ROADMAP.md)
- [Phase 1 implementation plan](AI-PHASE-1-IMPLEMENTATION-PLAN.md)
