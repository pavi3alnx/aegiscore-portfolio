# AegisCore AI Phase 0 architecture review

Review date: 2026-12-25

## Scope and decision

I reviewed [AI-ARCHITECTURE.md](AI-ARCHITECTURE.md), [AI-ROADMAP.md](AI-ROADMAP.md), and [AI-REQUEST-CREATION-DESIGN.md](AI-REQUEST-CREATION-DESIGN.md) as a set, then compared their claims with the React application, Express API, Prisma schema and SQL migrations, Docker Compose, Nginx, GitHub Actions, and tests.

This is a design review. The three design documents are proposals; no AI service, route, schema, migration, dependency, or Docker service exists in the repository. The review does not change the three original documents.

**Phase 1 readiness: conditional no-go for implementation until the high-severity findings below are resolved.** The architectural direction is sound, and a provider-free local prototype is feasible, but the authentication contract and exactly-once confirmation protocol need one consistent, implementable contract first. Phase 1 should also define per-conversation concurrency, retention, and resource limits before exposing stateful endpoints.

## Findings by severity

### High

#### H1. Confirmation idempotency has two competing key authorities

The request-creation endpoint table says POST confirm requires a client Idempotency-Key. The submission protocol says the AI service persists a stable server-generated Express key before the outbound call. The distinction matters: Express receipts are unique by requester/key, hash the normalized request payload, replay matching submissions, and return 409 for a different payload using the same key. A client-controlled key can be changed during a retry; generating a fresh server key in concurrent confirmations can create two requests.

**Correction required:** make the AI service the only owner of the downstream Express key. The confirmation request should identify the immutable draft version, not supply the Express key. In one database compare-and-set/locked transaction, transition that draft version from READY to SUBMITTING and create or retrieve its single stable server-generated key. Enforce uniqueness for the draft version/key. All concurrent confirm calls and all recovery workers must use that exact persisted key and payload. Keep a separate client request ID only for replaying the AI endpoint response; never forward it as the Express key. Do not permit a new key until Express has definitively rejected the previous payload and the requester has produced a new draft version.

#### H2. Conversation lifecycle and draft lifecycle are conflated

The feature design says conversation status and draft status are separate, but the list called “draft statuses” includes conversation-wide values such as CANCELLED and EXPIRED. The diagram also mixes collection, submission, and expiry transitions on one state machine. This leaves unclear whether a submitted conversation can contain a new draft, which object expires, and which status controls retries.

**Correction required:** define two separate enums and transition tables. For example, ConversationStatus could be ACTIVE, SUBMITTED, CANCELLED, EXPIRED; DraftStatus could be COLLECTING, READY, SUBMITTING, SUBMISSION_UNKNOWN, SUBMITTED, and REJECTED/EDITABLE. Define whether one conversation permits one draft or multiple draft versions, and whether a later user request starts a new conversation or creates another draft. Expiry must not silently terminate a submission with an unknown Express outcome.

#### H3. Authentication forwarding is not yet a complete service trust contract

The documents correctly keep Express as identity authority and propose resolving the existing session through GET /api/v1/users/me. In the current code, that endpoint validates either the HttpOnly cookie or a bearer token and returns current user roles plus CSRF state. The API has no AI introspection endpoint, Nginx only proxies /api/, and Compose has no AI service or private-service credentials today.

The design mentions forwarding a browser cookie to Express and optionally adding an internal resolver, but does not settle how FastAPI proves its own service identity, how Express limits resolver use, or how logs and proxy headers are scrubbed at every hop. If FastAPI is directly reachable, client-supplied identity headers or a stolen forwarded cookie could bypass the intended trust boundary.

**Correction required before exposing Phase 1 routes:** choose and document one contract. Prefer a private, authenticated internal session-resolution operation returning a minimal, short-lived identity context; it must validate revocation, active status, roles, origin, and CSRF in Express. If forwarding the user cookie is chosen instead, restrict FastAPI to the private network, call only fixed Express paths, forward only required headers, never log cookie/CSRF/Authorization, and repeat Express authorization on confirmation. Nginx must remove caller-provided identity headers. Test direct-service access, forged headers, CSRF, expiry, and role changes. Do not share the Express JWT signing secret with Python.

### Medium

#### M1. Contradictory user facts need a defined resolution rule

The Request Analyst schema includes ambiguous fields and the flow asks clarifying questions, but the feature design does not explicitly explain what happens when a requester changes a previously supplied fact or gives conflicting values in one or several turns. A simple “latest value wins” strategy can silently choose the wrong amount or type.

**Correction recommended:** retain both conflicting evidence references and mark the field unresolved. Ask a direct confirmation question that presents the competing user-stated values. Only after an explicit answer or draft edit should the resolved value replace the conflict. A user’s direct edit is authoritative for the draft but must remain distinguishable from model extraction. Test same-turn conflicts, later corrections, ambiguous estimates, and conflict across a summarized history.

#### M2. Concurrent turns and multiple conversations need operational rules

The documents include conversation versions, message IDs, and owner scoping, which are good foundations. They do not specify whether multiple conversations per requester are allowed, how many can be active, or how two different messages sent concurrently to one conversation are serialized. Two runs can read the same version, consume model budget twice, and persist answers in an order that does not match the turn sequence. The “duplicate message replay” rule also does not say what a duplicate receives while the original run is still in progress.

**Correction recommended:** explicitly allow multiple independent conversations but apply configurable per-user active-conversation and concurrent-run limits. Acquire a per-conversation lease/row lock or use compare-and-set on conversation version before a graph run. Enforce one active run per conversation, unique message sequence, and unique clientMessageId. A duplicate of an in-flight message should receive a stable 202/in-progress response or pollable run ID; a completed duplicate replays the stored result. Make cancellation and lease expiry safe under worker crash.

#### M3. Expiration and retention behavior is incomplete

The design has expires-at and an Expired state, but the state diagram does not expire Collecting conversations, and only AwaitingClarification and DraftReady have expiry edges. It does not define idle versus absolute lifetime, activity extension, cleanup cadence, treatment of stored message text/checkpoints, or the race between expiry and confirmation. The roadmap calls for a short configurable period but leaves it without a concrete default or owner.

**Correction recommended:** define idle and absolute TTLs, which user activity refreshes idle TTL, retention of submitted provenance, deletion/anonymization scope, and a cleanup job. Use UTC timestamps. Expiration must use a conditional state transition and never delete a SUBMITTING/SUBMISSION_UNKNOWN record until the Express outcome has been reconciled. Expiry should be idempotent and remove matching LangGraph checkpoints, messages, drafts, and derived summaries per the approved policy. Keep the precise duration configurable pending legal/product approval.

#### M4. Token and cost controls are described but not operationalized

The architecture mentions token ceilings, request deadlines, cost/usage limits, and rate/concurrency caps, but gives no enforceable budget model. The roadmap asks owners to approve budgets but does not identify the counters or stop conditions. This is especially relevant because every clarification can trigger more provider calls, and parallel agents can multiply cost.

**Correction recommended:** Phase 1 settings should include per-request input/output token caps, maximum model calls and turns per conversation, retrieved-chunk/context limits, per-user request/concurrency limits, global provider spend or usage ceiling, and a circuit-breaker threshold. Record estimated/actual usage by run and model version. When limits are reached, stop model work and preserve the draft with a standard-form/manual continuation path. Avoid promising hard spend caps unless the provider account can enforce them.

#### M5. Agent isolation is capability-scoped, but runtime isolation is not stated

Agent responsibilities and the typed allowlisted tool registry are separated well. However, the documents do not explicitly say that LangGraph nodes execute in the same Python service/process unless a separate worker is implemented. The policy parser is proposed for a sandbox, but provider/tool execution, CPU/memory ceilings, dependency failures, and process-level blast radius are not defined.

**Correction recommended:** clarify that “agent” means a logical graph node, not an independently isolated security principal. Give each node only typed inputs and an allowlisted capability set; enforce network egress allowlists, per-node deadlines, bounded output, and no shell/arbitrary HTTP/SQL. Run document parsing in a separate restricted worker/container with no provider or database credentials. A separate process/queue for model nodes can wait until measured workload justifies it, but the security boundary must not depend on prompts.

#### M6. Evaluation metrics lack release thresholds and dataset governance

The architecture and roadmap name useful metrics, synthetic examples, regression tests, and human review. They do not define dataset ownership, labeling rules, train/evaluation separation, minimum sample coverage, or release thresholds. “Unsupported-value rate target zero” is a good safety target but is not enough to release extraction or RAG changes.

**Correction recommended:** create a versioned, de-identified or synthetic evaluation set with labels for required fields, ambiguity/conflict, evidence spans, policy version/citation, and expected refusal. Define acceptance gates for field exact-match, unsupported-value rate, clarification recall, citation correctness, cross-scope retrieval, schema-valid output, latency, and cost. Require zero unauthorized retrieval and zero ungrounded accepted draft fields; set the remaining numeric thresholds with product/security owners. Never put production conversations into a repo test fixture.

#### M7. Provider fallback is safe but needs explicit UX/state behavior

The documents correctly prohibit a silent switch to a provider with different data terms and preserve the existing request form as a fallback. They do not distinguish a recoverable provider failure from a model/schema failure in the conversation state or define whether already persisted user turns are retried automatically.

**Correction recommended:** classify provider timeout, 429, 5xx, invalid structured output, and policy refusal separately. Retry only bounded transient failures with jitter; persist run status and reuse the same message idempotency identity. Do not automatically send the same user content to a different provider. Return a clear retry/manual-form choice, preserve prior text/draft, and avoid duplicate assistant turns on retry.

#### M8. Checkpoint and conversation storage can duplicate sensitive text

The documents propose canonical ai.messages and LangGraph Postgres checkpoints. They caution against full raw checkpoints, but do not say exactly which state is allowed in checkpoint payloads. LangGraph state may contain messages or retrieved policy text, producing additional copies with different retention and access behavior.

**Correction recommended:** define an explicit checkpoint allowlist: opaque conversation/run IDs, current structured slots, versions, status, and evidence IDs. Store canonical visible user/assistant messages only in ai.messages. Do not checkpoint full history or retrieved chunks unless a reviewed resume requirement proves necessary. Apply identical ownership checks, encryption, retention, and deletion to checkpoint rows.

#### M9. Current CI and Compose do not exercise the proposed service or vector extension

The documents accurately note that the repository has only web/API CI and stock postgres:17-alpine without pgvector. The roadmap proposes adding service CI and a PG17 vector image later, but does not make the test database identity guard requirement explicit for AI integration tests. The existing API guard checks current_database() is exactly aegiscore_test before fixture access.

**Correction recommended:** add an equivalent first-operation identity guard for every AI database-backed integration suite. CI should use disposable PostgreSQL 17 with the exact pinned pgvector version for vector migrations; no AI suite may use the Compose development database. Compose should expose FastAPI only on the private network, wait for its own readiness, and keep Nginx as the only public web entry. Test fresh migrations and existing-volume upgrade separately.

### Low

#### L1. Phase 1 prerequisites include work that belongs to later RAG phases

The roadmap says Phase 2 can start before pgvector and Phase 3 owns the extension, yet its “Decisions needed before Phase 1” list includes approving the pgvector package/version and backup plan. Phase 1 is described as a provider-free service foundation; it does not need vector storage or embeddings.

**Correction recommended:** move pgvector packaging, embedding model/dimension, document ingestion ownership, and RAG retrieval decisions to the Phase 3 gate. Keep Phase 1 dependencies to auth/service boundary, service ownership, initial data/retention boundary, provider stub/configuration, and CI/database ownership.

#### L2. “AI execution audit” should be distinguished from append-only business audit

The documents state that AI run metadata does not replace business audit, which is correct. Make explicit in implementation requirements that model/agent metadata is operational traceability, not a claim of tamper-resistant, append-only approval history. The current SQL append-only triggers protect request/admin audit tables only.

**Correction recommended:** use a dedicated AI run record policy with restricted mutation, retention, and correlation IDs. Never insert model outputs into existing AuditEvent as if they were user-approved state changes.

## Areas that are strong and consistent

- Agent boundaries are clear: Request Analyst extracts, Policy retrieves/cites, Risk emits advisory signals, Audit uses authorized read-only projections, and Synthesis combines evidence. Express alone owns request validation, assignments, decisions, role changes, and core audit writes.
- Unknown request fields remain null; every accepted extraction needs user-message provenance; human edits are distinct. The design appropriately rejects inferred amounts and does not treat model confidence as permission to fill a missing field.
- Human confirmation is required, and draft records are distinct from submitted Request records. Express remains the final validation and submission boundary.
- The proposal matches the existing request contract: type, category, amount, and reason; positive Decimal(18,2); >10,000 means two stages; server selects eligible approvers. It correctly flags that currency semantics are unresolved.
- Policy documents are treated as untrusted data, with publish approval, parser sandboxing, version/hash, effective date, scope filtering, citations, and no executable tools. These controls should remain release gates.
- The proposed AI schema avoids copying the submitted Request and leaves the existing public Prisma schema and append-only request/admin audit tables under Express ownership.
- Prisma 7 custom SQL/Unsupported vector handling and the missing extension in the current stock PostgreSQL image are called out accurately. PostgreSQL 17 pgvector support is available when the extension is supplied by a compatible image/build; this repository does not currently have that capability.
- Prompt/model/provider version tracking, bounded calls, safe transient retries, provider-term review, content-free logs, and a standard-form fallback are all present in the design direction.

## Consistency summary

| Topic                        | Review                                                                                                |
| ---------------------------- | ----------------------------------------------------------------------------------------------------- |
| Agent boundaries             | Consistent and appropriately advisory; first release should execute only Request Analyst              |
| LangGraph state              | Graph is plausible, but conversation and draft state are conflated; fix H2                            |
| Incomplete information       | Clarification flow and nulls are defined; contradiction resolution is missing; fix M1                 |
| Conversation ownership       | Scoped by current Express identity and requester ID; service trust contract needs resolution; fix H3  |
| Express authority            | Preserved throughout the proposal and compatible with current transactions                            |
| Tool boundary                | Typed/allowlisted and no arbitrary SQL/HTTP; clarify runtime isolation; fix M5                        |
| Draft vs Request             | Properly separated, with request ID reference; statuses need clearer ownership                        |
| Duplicate submission         | Relies on the correct current Express receipt behavior, but AI key ownership conflicts; fix H1        |
| RAG safety and evidence      | Good design controls; implementation still requires pgvector image, document workflow, and evaluation |
| Prisma/database              | Minimal AI-owned schema is plausible; one migration owner and custom SQL are necessary                |
| Failure/retries              | Bounded provider retry and recovery model exists; key and state transitions must be reconciled        |
| Evaluation                   | Useful metrics named; quantitative release gates and dataset governance are missing                   |
| Cost, concurrency, retention | Concepts exist but enforcement/policy is incomplete; fix M2–M4                                        |

## Recommended correction order

1. Resolve H1 and H2 in the feature API/state contract.
2. Approve H3 service authentication and CSRF design with the Express/API owner.
3. Add concurrency, expiry, token/cost ceilings, and provider-failure semantics (M1–M4, M7).
4. Specify checkpoint allowlist, agent capability/runtime isolation, and AI run retention (M5, M8, L2).
5. Define evaluation dataset governance and release gates; extend CI with a guarded disposable database (M6, M9).
6. Move pgvector and RAG-only decisions behind the Phase 3 gate (L1).
7. Then begin Phase 1 service foundation using a stub provider and no pgvector dependency.

## Final Phase 1 readiness decision

**Not ready to begin Phase 1 implementation as currently specified.** The proposals are directionally sound and source-compatible in their business boundary, but H1 can result in duplicate business requests and H3 is the security boundary for every AI route. H2 also leaves lifecycle and retry behavior ambiguous. Resolve those items before adding the service to Compose or exposing routes.

After H1–H3 are resolved, Phase 1 can proceed as a narrow, provider-free foundation: FastAPI health/config, explicit Express session contract, private network, schema/migration ownership, AI database identity guard, and stub-provider tests. It should not add pgvector, policy ingestion, Risk/Audit agents, or production model credentials. M1–M9 should be assigned to implementation gates before the corresponding feature phases; they need not all block the isolated service skeleton once the high-severity items are closed.

The original three design documents remain unchanged. This review records the corrections needed before a revised design or implementation.
