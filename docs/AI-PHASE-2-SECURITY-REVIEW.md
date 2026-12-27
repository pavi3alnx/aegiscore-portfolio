# AegisCore AI Phase 2 Security Review

## Review scope

This is a design review for the proposed conversational request creation phase. It is based on the merged Phase 1 source and accepted Phase 0 design documents. It does not claim that Phase 2 routes, schema, UI, Express reconciliation behavior, or provider integration exist. The review covers browser/session trust, AI service boundaries, request data handling, immutable drafts, submission safety, database access, model/provider failure, and release tests.

## Security outcome

The proposed design can preserve the Phase 1 trust model if implementation follows the release gates below. It is **not ready for live provider activation or production conversation data** until the listed owner approvals and Express reconciliation contract are complete. Stub-only implementation with synthetic data may proceed after the task-specific design contracts are accepted.

## Assets and trust boundaries

| Asset or boundary        | Existing/proposed protection                                                                                                               | Residual concern                                                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Browser session          | Existing `__Host-aegiscore` HttpOnly cookie; CSRF token held in web memory; exact Origin checked through Express resolver.                 | New `/ai/v1` routes are future work; they must resolve identity for each state-changing operation and must not trust browser identity headers.  |
| Express service identity | Phase 1 fixed internal resolver uses a mounted high-entropy credential, key ID, TLS CA/hostname validation, and separate private listener. | Submission transport needs its own fixed operation in the existing client boundary; do not expand it into a generic proxy.                      |
| Requester identity/roles | Resolver returns active user and current roles with short validity. Express repeats auth and authorization at final submission.            | Phase 2 must handle role changes after an ambiguous committed submission using same-owner receipt replay. Current middleware checks role first. |
| Conversation and drafts  | Proposed owner-scoped records in AI-owned `ai` schema; immutable versions and conditional transitions.                                     | No Phase 2 table or runtime role exists yet; grants, privacy retention, and migrations need review.                                             |
| Request business data    | Existing Express validates exactly `type`, `category`, `reason`, `amount`, creates assignments and business audit in a transaction.        | Amount/currency semantics remain a product decision; AI must not add fields or reinterpret current policy.                                      |
| Provider input/output    | Phase 1 stub is local deterministic code; future live provider would receive minimum user-provided facts.                                  | Provider, region, data terms, retention, training, budget, fallback, and evaluation thresholds are unapproved.                                  |
| Internal network         | Existing Nginx is public entry; Express/FastAPI resolver network is private and Nginx is excluded.                                         | Phase 2 needs a separate Nginx-to-FastAPI ingress network without joining Nginx to resolver network.                                            |

## Findings by severity

### High — Express can leave an ambiguous submission unreconciled after a role change

Current `apps/api/src/modules/requests/routes.ts` applies `requireRoles("REQUESTER")` before `submitRequest`. The submission transaction also checks active requester role before looking up `SubmissionReceipt`. If Express commits request/receipt and the response is lost, then the role is removed before retry, a same-key exact replay can receive authorization failure before the receipt is read. FastAPI must retain `SUBMISSION_UNKNOWN`, and cannot safely infer that no request exists.

**Required correction before confirmation release:** owner-approved Express behavior must authenticate an active user session and validate CSRF/Origin, then permit a read-only replay of an existing receipt only when authenticated requester ID, key, and canonical payload hash all match. A new key still requires current `REQUESTER` role. A mismatch is conflict; revoked, expired, or inactive identities fail closed. The replay returns only that requester's existing receipt. Tests must prove no second request, assignment set, or business audit is created. If this narrow contract is not accepted, an alternative authoritative Express reconciliation operation must be designed and tested before confirmation ships.

### High — The current Express route is business-authoritative, so AI must not create a parallel write path

The AI service currently has no request submission route, and its internal client only calls session resolution. The future submission client must call only the fixed Express request operation. It must forward the exact persisted payload and server-generated key; it must not call Prisma, write `public`, create assignments, or write `AuditEvent`/`AdminAuditEvent`.

### High — Browser-supplied identity and idempotency values must not be trusted

Only Express resolver output may establish user ID/current role. Nginx and FastAPI reject/strip caller-supplied `X-Aegis-*` identity/service headers. Browser confirmation carries immutable draft version plus separate `X-Client-Request-ID`; FastAPI generates the downstream Express key. Persist key and exact canonical payload atomically before calling Express. Unique constraints and conditional transitions prevent concurrent keys for one draft version.

### High — Prompt injection and unsupported fields can corrupt user requests if model output is treated as authority

All user messages and provider outputs are untrusted. No tool calls, shell, arbitrary HTTP, unrestricted SQL, document retrieval, URL fetch, approval, rejection, or direct request write is exposed to the model. Pydantic strict schemas plus deterministic validation and evidence-offset verification enforce the four-field allowlist. Missing values stay unknown; contradictory values preserve candidate evidence and require explicit requester resolution. A field with no valid provenance/evidence cannot enter a READY draft. Model instructions alone are not a security boundary.

### High — Sensitive data may be sent to a provider before terms and limits are approved

No production provider call is allowed until provider/model, processing region, data retention/training terms, legal/privacy basis, budget, fallback, and evaluation gates are approved. Send only the minimum allowed request facts. Do not send session cookies, CSRF, service credentials, internal identity context, database URLs, or unnecessary profile details. Do not claim a hard provider spend cap unless the selected provider enforces it.

### Medium — Conversation ownership, concurrency, replay, and lifecycle must be enforced atomically

Every conversation read/write re-resolves the session and checks owner. Opaque IDs are not authorization. Use row locks or CAS/fencing for per-conversation updates. Unique constraints enforce message sequence/client ID, draft version, client replay ID, and submission attempt. Duplicate in-progress operations return the existing run; completed duplicates replay stored responses; they do not invoke another model call or append another assistant message. Cancellation and expiry cannot erase an unresolved Express attempt. Recovery workers reuse the exact key and payload.

### Medium — Retention and cleanup policy is not yet approved

Idle TTL and absolute TTL must be distinct UTC timestamps. Only approved user activity refreshes idle TTL; polling, provider retry, and recovery do not. Cleanup uses conditional transitions and is idempotent. `SUBMITTING` and `SUBMISSION_UNKNOWN` are never deleted or expired until reconciled. Exact periods and deletion scope for messages, drafts, summaries, runs, evidence references, and checkpoints require owner approval before production collection. Keep no unrestricted full-history checkpoints; canonical messages belong in the designated message store.

### Medium — AI DB privileges and schema ownership need deployment verification

Alembic owns only `ai` with a migration identity distinct from the restricted AI runtime identity. Runtime access is limited to required AI objects; it has no `public` write or Prisma role. Every database-backed suite and Alembic path checks `SELECT current_database()` first and accepts only `aegiscore_ai_test`. CI uses disposable PostgreSQL 17 with no development DB credentials. Fresh and repeat migrations, plus upgrade tests on disposable copies, are required.

### Medium — Provider failures and retries can duplicate assistant output or business requests

Persist run and attempt statuses. Retry only bounded transient timeout/429/5xx failures with jitter. Invalid structured output and policy refusal are not blind transient retries. Never silently switch provider. Message and client request idempotency keys are reused; only one assistant result is committed for a run. Submission retries use the same persisted Express key/payload. Unknown outcome stays unknown until the Express receipt proves success or a definitive rejection proves no submission.

### Low — Operational traces can become a shadow business audit or leak prompt content

AI run metadata may include correlation/run IDs, versions, status, timing, usage, safe error category, and evidence IDs. It is operational and restricted; it is not tamper-resistant business audit. Never create existing `AuditEvent` or `AdminAuditEvent` records for model proposals. Express writes business audit only for actual submission and approval actions. Redact content, cookies, CSRF, service credentials, downstream keys, and full payloads from logs/traces.

## Required security contract

### Authentication and authorization

- Browser calls same-origin Nginx `/ai/v1`; cookie remains HttpOnly and CSRF remains in memory.
- FastAPI resolves the session through the existing private Express operation for every mutation and rechecks owner/role. Context lifetime remains at most 30 seconds; do not cache across operations.
- Express repeats session, Origin, CSRF, active-user and `REQUESTER` checks on final submission, subject only to exact matching receipt replay after role removal as described in the High finding.
- Bearer-token clients of existing Express API remain supported; AI browser operations are cookie-only and the AI service does not receive or issue bearer tokens.
- FastAPI endpoint access is not sufficient authorization by itself. Nginx is the only public web entry; FastAPI has no host port.

### Request and draft integrity

- Only the existing four fields can be submitted; no AI-added hidden data is allowed.
- Strict typed schemas reject extra keys, malformed amount, invalid enum, overlong or blank text, bad evidence IDs, offsets outside source messages, and stale version tokens.
- Evidence is a server-verified reference to the exact owned canonical message slice. Direct user edits are distinguishable from extraction.
- Contradictions are preserved and unresolved until requester action. Unknown values remain null.
- Only an explicit requester confirmation of one immutable READY version can call Express.

### Submission and recovery

- Browser client request ID is for AI response replay only. Downstream Express key is generated by AI service, persisted once alongside canonical payload/digest, unique per draft version, and never exposed to browser.
- Confirmation transaction changes `READY` to `SUBMITTING` and stores attempt before network I/O.
- All duplicate requests, timeout retries, and workers reuse the same key and exact payload. Unknown outcomes cannot create replacement attempts.
- Express remains authoritative for business validation, authorization, request creation, assignments, receipt, and business audit.
- Only definite rejection with no receipt plus a later user-created draft version permits a different downstream key.

### Infrastructure and egress

- Add a distinct internal `ai-browser` network only for Nginx and FastAPI. Keep `ai-resolver` membership limited to FastAPI and Express. No FastAPI host `ports`; no Nginx access to Express private TLS resolver.
- Nginx proxies only `/ai/v1/` to the fixed FastAPI upstream, preserves CSP same-origin policy, applies body/timeout limits, and does not pass identity/service headers from the browser.
- The Express client uses fixed URLs/paths, CA/hostname-verified TLS, no redirects, bounded response size/timeouts, and `trust_env=False`; no arbitrary URL or generic proxy.
- Drop unnecessary capabilities, use read-only image/root filesystem where possible, non-root user, resource limits, and health/readiness checks consistent with Phase 1.

### Database and retention

- AI runtime identity: required CRUD only in `ai`; no `public` or Prisma access. Alembic identity: DDL only in `ai`. Separate secrets and rotation.
- No DB-backed test performs fixture setup before the exact identity check. A wrong database name fails before mutation.
- Restrict message and draft retrieval to owner-scoped service methods. Encrypt transport and storage according to approved deployment baseline. Do not put message bodies in default logs or traces.
- Retention, deletion, backup scope, and unresolved submission retention are documented and tested before collecting real conversations. Unresolved attempts are retained until reconciled.

## Required threat and regression tests

1. Direct host access to FastAPI fails; only Nginx reaches the browser route; Nginx cannot reach resolver TLS port.
2. Forged user ID, role, service ID, key ID, or internal headers cannot establish identity; missing/invalid credential, untrusted CA, hostname mismatch, redirect, and expired credentials fail closed.
3. Missing/wrong CSRF or Origin, expired/revoked session, inactive user, role removal before confirmation, and resolver timeout return safe errors without draft ownership leakage.
4. Cross-user conversation/draft/message IDs are denied, including after UUID guessing and stale client replay.
5. Conflicting evidence persists until explicit user resolution; direct edit provenance is retained; unsupported values cannot reach READY or Express.
6. Parallel message, run, edit, confirm, cancellation, lease recovery, and cleanup operations preserve sequence, version, and idempotency invariants.
7. Express same-owner key/payload replay creates no duplicate request or audit; wrong payload conflicts; role removed after successful commit still returns only own receipt; new key without role fails; revoked/inactive users fail.
8. Lost response, timeout, 429/5xx, malformed provider result, refusal, and cancellation do not create duplicate assistant messages or business requests; no silent provider switch.
9. Prompt-injection strings cannot access tools, secrets, other conversations, SQL, arbitrary URLs, or approval actions. Log inspection confirms no cookie, CSRF, credentials, key, full prompt, or payload leakage.
10. CI DB guard is the first SQL for every suite/migration, accepts only `aegiscore_ai_test`, and fresh/repeat migrations preserve only intended AI schema objects.
11. Manual request form works after AI/provider/rate/expiry failure; existing authentication, bearer API compatibility, request/approval workflows, and admin audit behavior remain intact.

## Owner approvals and release blockers

| Decision                                                                 | Owner                                                                          | Gate                                                                                              |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------- |
| Amount and currency semantics; request type requirements                 | Project/product owner                                                          | Before final product language or live provider use; Express still validates its current contract. |
| Provider/model, region, data terms, training/retention, budget, fallback | Project owner, with external platform/security input if deployment requires it | Before any live provider call or production conversation input.                                   |
| Conversation/message/draft/run retention and deletion policy             | Project owner; privacy/legal input if applicable                               | Before collecting production conversation data.                                                   |
| Evaluation dataset ownership, labels, locked split, numeric thresholds   | Project owner/evaluation owner                                                 | Before provider-enabled release; synthetic stub tests can precede it.                             |
| Express same-owner exact-receipt replay after role change                | Project/API owner; security review                                             | Before shipping confirm/reconciliation. Current route behavior does not satisfy this case.        |
| Production secret/certificate distribution and monitoring                | Deployment/platform owner; project owner in local project                      | Before non-local deployment; Phase 1 local Compose mounts are not production provisioning.        |

## Final disposition

The architecture is suitable for a stub-first, synthetic-data implementation after the task interfaces and Express receipt-replay contract are accepted. The principal release blocker is reliable reconciliation when a request committed but the response was lost and requester authorization changed. Production provider use is separately blocked by unapproved data, privacy, cost, and evaluation decisions. Do not weaken Phase 1 authentication, resolver isolation, database guards, or idempotency to work around these blockers.
