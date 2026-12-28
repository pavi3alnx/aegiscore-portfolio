# AegisCore Phase 3 Policy Governance Decisions

## Status and authority

This record captures the project owner's approved product baseline for Phase 3.
It is not legal, privacy, compliance, deployment, or database-administrator
approval. The production-data gates below remain closed until their named
owners complete them.

## Approved product decisions

| Area                   | Decision                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Policy administration  | Only users with the current Express `ADMIN` role may upload, inspect, assign categories, mark an authoritative version, review, publish, schedule, withdraw, archive, or initiate controlled deletion. No separate Policy Manager role is introduced.                                                                                                                                                                                                                                                                   |
| Category assignment    | An administrator assigns each policy version to one or more exact approval-category strings. Category values remain the existing free-text business field; AI must not normalize or invent a category.                                                                                                                                                                                                                                                                                                                  |
| Authority and conflict | An administrator explicitly marks the authoritative policy/version. AI cannot choose authority. Conflicting authoritative evidence in a category blocks analysis for that category until an administrator records a resolution; AI does not reconcile the conflict.                                                                                                                                                                                                                                                     |
| Versioning             | Source versions are immutable. A correction or update creates a new version; prior versions remain traceable. An administrator may schedule an effective timestamp. A request explanation uses the version effective at the request's Express `submittedAt`.                                                                                                                                                                                                                                                            |
| Withdrawal and archive | Withdrawal immediately excludes a version from new retrieval while preserving historical traceability. Archived policies are excluded from new requests. Deletion is controlled and audited; a legal hold prevents deletion.                                                                                                                                                                                                                                                                                            |
| Request authorization  | The new Express context operation must match the current `GET /requests/:id/history` authorization predicate exactly: active Express identity is the requester, an admin, or a current `APPROVER` whose user ID appears in that request's assignments. The response separately labels current active assignment and historical assignment. It does not grant a new role or broader request visibility. Closed-request access follows the existing history route; the context operation is not a new authorization path. |
| Request context        | Express remains the authority for request identity, request status/version, and `submittedAt`. FastAPI accepts only the fixed request ID operation and uses the short-lived allowlisted projection for one explanation. No browser-supplied request fields are authoritative.                                                                                                                                                                                                                                           |
| Human authority        | Explanations and evidence are advisory. Human approvers make decisions through the existing Express workflow. No AI approval/rejection or business request mutation is allowed.                                                                                                                                                                                                                                                                                                                                         |
| File formats           | The product baseline allows PDF, DOCX, and TXT. The parser must validate actual content and supported structure, not trust extension or declared MIME. OCR and external fetch remain out of scope.                                                                                                                                                                                                                                                                                                                      |
| Evidence               | Every displayed citation resolves to a real immutable document version and page/section source location. Missing or low-confidence evidence produces `insufficient_evidence`; no unsupported recommendation is emitted. Bounded top-k results never prove corpus-wide absence of conflict.                                                                                                                                                                                                                              |

The current source has no category registry, policy-document model, policy
audience field, or policy routes. Category assignment and authority therefore
belong to the future AI-owned policy administration model, with Express session
and role resolution; they are not existing behavior.

An administrator-recorded unresolved conflict is scoped to the exact category,
authoritative policy versions/evidence, and effective interval. It blocks
request-specific analysis for that category before retrieval. Resolution is an
Admin-authored state change with actor, rationale, evidence/version references,
and an append-only policy event. A new effective version or newly recorded
contradictory evidence may require a new conflict record. If a contradiction is
first detected among retrieved candidates without an existing conflict record,
the service returns `conflicting_sources` with both citations and no further
analysis. Bounded top-k retrieval cannot establish that no unreturned conflict
exists, so the service never makes a corpus-wide no-conflict claim.

## Engineering contract for the request context

Task 8 may implement only the fixed private operation
`POST /internal/v1/requests/policy-context` with body `{ "requestId": UUID }`.
The caller must prove the existing AI service identity over verified internal
TLS and forward the original session cookie, exact Origin, CSRF token, and
correlation ID. Express performs its existing cookie/session, active-user,
Origin, CSRF, and request-history authorization checks. It returns an
allowlisted projection: request ID, version, status, UTC `submittedAt`, type,
category, reason, caller flags (`isRequester`, `isAdmin`,
`isCurrentAssignedApprover`, `hasHistoricalAssignment`), and `validUntil` no
more than 30 seconds after issuance. Amount is omitted until its need is
approved. FastAPI does not cache or persist the projection.

The source implementation does not yet expose this endpoint. This contract is
a future implementation requirement. Before code is written, its Express
authorization test must prove the predicate is identical to `requestHistory`;
the new operation must not change that existing route or business access.

## Unresolved external and operational approvals

| Decision required                                                                                                                         | Responsible owner                                                                           | Gate                                                                           | Consequence if unresolved                                                                                               |
| ----------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| Name the policy owner/reviewer and identify authoritative policy sources, precedence evidence, and who may resolve a conflict             | Project owner names the policy owner; policy owner supplies sources and conflict resolution | Before accepting any policy upload                                             | Admin policy workflows may be implemented with synthetic fixtures, but real policy upload/publication remains disabled. |
| Define runtime policy audience beyond the exact request-history authorization contract, and decide whether amount is needed for retrieval | Project/security owner and policy owner                                                     | Before enabling generic search or adding amount to request context             | Generic policy search stays disabled; amount remains omitted.                                                           |
| Approve data classification, privacy basis, encryption baseline, production retention/deletion/legal-hold periods                         | Project owner; privacy/legal input where applicable                                         | Before production policy data or request-answer evidence is stored             | Production data ingestion and evidence persistence remain disabled; use synthetic data only.                            |
| Approve parser libraries/licenses and production file/resource limits                                                                     | Project/engineering owner and security reviewer                                             | Before accepting real uploads                                                  | Parser may be exercised only with synthetic test files; real uploads remain disabled.                                   |
| Approve PostgreSQL image digest/platform, DBA extension bootstrap, collation checks, backup/restore and rollout                           | Project/database/platform owner and DBA                                                     | Before pgvector-enabled CI/Compose rollout or any existing-volume image change | Continue isolated disposable tests only; existing volume and production rollout are blocked.                            |
| Approve production provider/model, region, data terms, retention/training, fallback and enforceable budget                                | Project owner with platform/security input                                                  | Before any live provider call or production policy processing                  | Keep deterministic synthetic profile and provider-free implementation.                                                  |
| Assign evaluation ownership, locked dataset split and numeric release thresholds                                                          | Project owner/evaluation owner; policy owner labels policy outcomes                         | Before making production quality claims or enabling production retrieval       | Report mechanical synthetic results only; production quality release remains blocked.                                   |

No row above is an approval by implication. Record each later approval with
owner, date, scope, and evidence in the relevant change/release record.
