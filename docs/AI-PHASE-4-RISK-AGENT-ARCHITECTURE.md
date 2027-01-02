# AegisCore AI Phase 4 Architecture: Risk Analysis Agent

## Status and scope

Phase 4 adds deterministic, explainable risk analysis for an authenticated
expense or access request. It reuses the Phase 1–3 FastAPI service, Express
identity and authorization, AI-owned `ai` schema, and Phase 3 policy evidence
retrieval. Findings are advisory information for a human approver. They are
not fraud accusations, approval recommendations, or business decisions.

This phase does not add a live LLM, external provider, new database, automatic
approval/rejection, direct FastAPI access to Prisma tables, or a new general
purpose service. The existing synthetic embedding profile remains the only
retrieval implementation. Production policy corpus and live provider use stay
disabled unless their existing Phase 3 gates are approved.

## Existing implementation boundaries

- Express owns browser session authentication, current roles, request data,
  request visibility, approval decisions, and business audit history.
- FastAPI authenticates each browser operation through the private Express
  resolver and uses the restricted AI runtime database identity only in `ai`.
- Phase 3 `POST /internal/v1/requests/policy-context` authorizes request
  history, but returns no amount and no historical aggregates. Risk analysis
  must not infer or query those facts from Prisma.
- Phase 3 retrieval filters policy publication, effective time, exact category,
  and server-derived audience before scoring. The available vector profile is
  deterministic and synthetic; it does not establish semantic relevance.
- The current approver detail UI has a read-only policy evidence panel. Risk
  information must be another read-only panel and must not alter decision
  controls or the existing manual/request workflows.

## Trust and request-context contract

The browser calls only `POST /ai/v1/requests/{requestId}/risk-analysis` through
same-origin Nginx. FastAPI requires the existing HttpOnly session cookie,
exact Origin, and CSRF token; it calls Express session resolution and then one
fixed service-authenticated HTTPS operation:

`POST /internal/v1/requests/risk-context`

This is a **new implementation requirement**, not an existing endpoint. Its
body is exactly `{ "requestId": "<UUID>" }`. Express authenticates the
original cookie, validates Origin/CSRF, checks active identity and current
roles, and permits only an administrator or the currently assigned approver
for a pending request. A historical assignment, requester, or caller-supplied
role does not authorize risk analysis. Express returns a strict minimized
projection with request ID/version/status/type/category/reason/amount and
submitted timestamp, plus bounded aggregate-only historical indicators for
the same requester, same request type and exact category, submitted before
the current request. Historical rows are not returned; no historical IDs,
reasons, names, or individual dates are returned. The query window and cap are
server constants, documented and tested. Express applies authorization before
computing or returning aggregates. The response is no-store and expires within
30 seconds. FastAPI keeps it in memory for one analysis and rejects expired or
request-mismatched context.

FastAPI forwards only the original cookie, exact Origin, CSRF token,
correlation ID, and fixed service-auth headers over the existing verified
internal TLS client. It cannot accept a caller identity, roles, amount,
history, category, audience, policy scope, path, or arbitrary headers. The
Express JWT signing secret is never shared with Python. Express remains the
source of current request authorization and all business facts.

Risk analysis is limited to the currently assigned approver/admin route and
only for an authorized pending request. The final Express decision endpoint
remains separate and authoritative. If the assignment or session changes,
Express denies the next context request and FastAPI discards its in-memory
projection. There is no authorization cache.

## Deterministic analysis contract

Version the ruleset and response schema. Use strict Pydantic v2 input and
output models with unknown fields forbidden. Analysis input is constructed
only from the validated Express projection and Phase 3 retrieval result. No
browser-provided request facts enter the rule engine.

Each finding has:

- Stable `findingCode` and `ruleVersion`.
- `riskLevel`: `LOW`, `MEDIUM`, or `HIGH`.
- A neutral, deterministic reason that describes an observed condition; it
  never labels a person as fraudulent or predicts intent.
- At least one typed evidence reference, including its source, opaque source
  identifier or aggregate window, exact value/quote where safe, and source
  timestamp. Policy evidence carries Phase 3 document/version/chunk hashes and
  exact citation metadata. Historical evidence is an Express-computed
  aggregate, not a row-level disclosure.
- The analysis `executionId` and a UTC `observedAt` timestamp.

The top-level response includes `executionId`, request ID/version, ruleset
version, `riskLevel`, bounded score/explanation, findings, evidence status,
and `advisory: true`. Every finding is reproducible from the versioned rules,
authorized request context, exact policy evidence references, and the
historical aggregate fingerprint. Score is a deterministic aggregation of
rule outputs; it is not a probability.

### Rule families

1. **Financial indicators:** Compare an expense amount only to bounded,
   same-requester, same-type, exact-category historical aggregates returned by
   Express. The current schema has no currency field and product currency
   semantics remain unapproved. Therefore the initial rule may compare values
   only within this identical category/type scope, must label units as
   unspecified, and must not compare across categories or make a currency
   compliance claim. Absolute business thresholds are disabled until approved.
2. **Policy evidence/deviation:** Call the existing SQL-scoped Phase 3
   retrieval with Express-derived category and `submittedAt`. Cite only exact
   retrieved chunks. The first implementation may flag missing or conflicting
   evidence. It may flag a concrete deviation only when a fully validated,
   versioned deterministic policy rule can be parsed from an authoritative
   citation and the request has the required comparable field. Free-form
   policy prose, lexical similarity, or a model cannot be treated as a
   machine-enforceable rule. Never claim that bounded retrieval proves
   corpus-wide compliance or absence of conflict.
3. **Historical patterns:** Use only the aggregate projection above. Initial
   signals are repeated exact amount counts and relative amount outlier
   measures when a sufficient prior sample exists. No historical request body
   is copied into the AI service or returned to the browser.
4. **Missing/contradictory information:** A submitted request already passed
   Express required-field validation. Report a required field only if the
   authorized context is structurally absent/invalid, and fail closed instead
   of scoring. Contradictions can be reported only when two preserved,
   attributable evidence sources disagree (for example, an explicit
   conflicting policy pair). Do not infer a contradiction from vague prose.
5. **Duplicate/unusual patterns:** Use a bounded exact normalized digest
   supplied or computed in Express for same-requester, same-category, earlier
   requests. Return counts/boolean signals only. Do not retain or disclose
   historical reason text in AI tables or response.

Rules whose required evidence is absent produce `insufficient_evidence`, not a
zero-risk claim. No finding is emitted without an evidence reference. A
`LOW`, `MEDIUM`, or `HIGH` level means only the versioned deterministic rule
aggregate; it never replaces the human approver's judgment. Numeric weights,
thresholds, and minimum historical sample sizes are implementation defaults
for synthetic tests and must be owner-approved before production enablement.

## Policy retrieval and evidence

Risk analysis uses `PolicyRetrievalRepository` and Phase 3's existing audience,
effective-time, publication, category, and authoritative filters. It must not
call generic search or broaden the scope. It records exact policy version,
source hash, chunk ID/hash, section/page, and retrieval time for any policy
finding. Missing or conflicting policy evidence is explicit. Bounded top-k
retrieval cannot make a corpus-completeness claim. Retrieved policy text is
untrusted quoted data; it cannot change the rules, tools, evidence scope, or
authorization.

No live model or external embedding call is permitted. Phase 3's
`synthetic-v1` embeddings are mechanics-only and are not production semantic
retrieval. A concrete policy deviation rule must parse a strict machine-readable
rule grammar from the exact admin-reviewed evidence and retain the citation;
unsupported prose is not interpreted.

## Persistence and duplicate prevention

Add only AI-owned rows under the pre-provisioned `ai` schema. Do not modify
Prisma models, public tables, request records, approval records, or business
audit events. A risk execution is keyed by request ID, Express request version,
ruleset version, and a canonical digest of authorized request, history, and
policy evidence inputs. A unique constraint and transaction lock prevent
duplicate concurrent executions for the same key. A completed matching replay
returns the existing result; changed request/evidence/rule inputs create a new
execution. Failed executions store a safe failure code and may be retried under
the same idempotency identity. The API does not expose database credentials or
internal keys.

Persist minimized run metadata and findings with their evidence references,
not raw historical rows, full request reason copies, prompts, vectors, or
unbounded policy text. Recheck the Express context version and validity before
persisting. If it changed or expired, discard the result and return a safe
conflict/authorization response. Runtime grants are explicit and schema-local;
the migration role remains distinct and scoped to `ai`. Downgrades refuse to
delete risk execution evidence. Production retention duration remains an
approval gate; synthetic tests use disposable databases only.

## API and UI behavior

`POST /ai/v1/requests/{requestId}/risk-analysis` is same-origin, no-store,
rate-limited, and requires a fresh Express session plus current authorized
approver/admin context. The request body is empty; it accepts no request facts,
scope, thresholds, or rule selection. Replays use a separate client request ID
only for the AI response and never forward it as a business idempotency key.

The response is read-only and advisory. The approver UI renders the level,
rule-versioned reasons, missing-evidence state, timestamps, and clickable exact
citations. It does not preselect or trigger approve/reject. Existing policy
explanation and decision controls remain unchanged. If disabled, unavailable,
expired, or insufficiently evidenced, show a neutral unavailable/insufficient
state and preserve normal manual approval.

## Security and release gates

- Feature flag `AI_RISK_ANALYSIS_ENABLED` defaults to false. No production
  enablement until policy owner, privacy/retention owner, and project owner
  approve historical aggregate scope, risk thresholds, currency semantics,
  production audience, retention, and release evaluation gates.
- Private Express context route must prove active session, exact Origin/CSRF,
  service credential and TLS, current ADMIN/current assignment, request
  existence, and strict response schema. Test forged identity/scope, request
  version races, role/assignment changes, and resolver failure.
- Deterministic rules accept only validated typed inputs. No shell, arbitrary
  HTTP, unrestricted SQL, direct Prisma access, model-generated decision, or
  policy-text instruction execution.
- All input, output, evidence, and aggregate counts are bounded. Apply per-user
  and global rate limits. Redact cookie, CSRF, service credential, request
  reason, historical values, and policy body from logs.
- Zero tolerance for cross-user access, evidence without a source reference,
  findings without `executionId`/timestamp, and score nondeterminism.
- Synthetic fixtures only. Do not add production requests, policy documents,
  credentials, or de-identified production data to repository fixtures.

## Phase 4 implementation task contract

1. Lock this contract against current source and write typed API examples.
2. Add strict analysis/evidence models and guarded `ai` schema migration.
3. Implement synthetic deterministic financial and request-quality rules.
4. Connect fixed, authorized Phase 3 evidence retrieval and policy-rule parsing.
5. Add the Express-authorized historical aggregate projection and pattern rules.
6. Add deterministic scoring, run identity, evidence validation, and replay
   persistence.
7. Expose the authenticated FastAPI endpoint and focused API contract tests.
8. Add a read-only, current-approver UI panel.
9. Add synthetic evaluation and security regression coverage.
10. Integrate Compose/CI/release checks without starting or replacing existing
    database resources.

Tasks 1–2 gate persistence. Task 3 can proceed on synthetic pure functions.
Task 4 depends on Task 2 and the fixed policy retrieval contract. Task 5's
Express aggregate projection may be developed independently after Task 1 but
must pass its API tests before FastAPI uses it. Tasks 4–5 feed Task 6; Task 7
integrates those contracts. Task 8 depends on Task 7. Task 9 covers Tasks 1–8.
Task 10 follows all tests and requires infrastructure approvals for any runtime
deployment. Each implementation task receives its own commit and verification
before the next dependent task.

## Open decisions

| Decision required                                                    | Owner                                                    | Implementation gate                                 | Consequence if unresolved                                                                  |
| -------------------------------------------------------------------- | -------------------------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Currency/unit semantics and any absolute financial thresholds        | Project/product owner                                    | Before enabling monetary rule output in production  | Relative same-category comparisons only; absolute limits and currency claims stay disabled |
| Historical aggregate scope, window, sample minimum and privacy basis | Project owner/privacy owner                              | Before returning real historical aggregates         | Feature remains synthetic-only; Express endpoint returns no historical aggregate           |
| Production policy audience and rule grammar ownership                | Policy owner/project owner                               | Before production policy deviation findings         | Only synthetic retrieval/evidence tests; no production compliance/deviation claim          |
| Risk weights, level boundaries, evaluation thresholds                | Project owner/approver owner                             | Before presenting scores as operational risk levels | Configured values remain synthetic-test defaults and feature flag stays off                |
| Risk result retention and deletion                                   | Project owner/privacy owner                              | Before persistent production analysis               | Production persistence/feature activation stays off                                        |
| Production deployment, secret/TLS, monitoring and incident response  | Platform/security owner (project owner for this project) | Before Compose/production enablement                | CI and disposable tests only; no production enablement                                     |
