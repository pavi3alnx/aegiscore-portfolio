# AegisCore AI Phase 3 Synthetic Evaluation Report

## Scope

This report records Task 9 verification on the Phase 3 implementation branch.
It covers only synthetic fixtures and the deterministic retrieval mechanics
implemented for Phase 3. It is not a production quality assessment, policy
approval, or evidence that semantic retrieval is suitable for real requests.
No production policy documents or user data were used.

## Dataset

The evaluation owner is the AegisCore project owner. Dataset version
`phase3-policy-retrieval-v1` is stored under
`apps/ai-service/tests/fixtures/policy-v1/` and declares `synthetic_only: true`.
The development and locked-evaluation splits have disjoint case IDs, document
keys, and source-content hashes. The unit test enforces those separation rules,
valid UTC effective intervals, supported/insufficient-evidence labels, and
referential integrity between expected documents and cases.

The locked split has six cases covering historical and current policy-version
selection, a restricted audience, no evidence, hostile instruction text inside
a source, and category-scope denial. Tests retain the source text only as
quoted evidence; embedded instructions do not become tool instructions.

## Measured result

The locked corpus ran through the actual PostgreSQL retrieval repository in a
disposable PostgreSQL 17 database. The test embeds fixture rows with the
synthetic 8-dimensional profile, then evaluates SQL-filtered retrieval.

| Measure                |   Result | Interpretation                                                                            |
| ---------------------- | -------: | ----------------------------------------------------------------------------------------- |
| Cases                  |        6 | Small deterministic fixture set                                                           |
| Supported cases        |        3 | Expected policy evidence exists                                                           |
| Unsupported cases      |        3 | Expected result is insufficient evidence with no citation                                 |
| Precision@5            |     100% | All returned citations in these fixtures matched expected document versions               |
| Recall@5               |     100% | All expected document versions in these fixtures were returned                            |
| Unauthorized citations |        0 | No evidence was returned for restricted-audience, no-evidence, or category-mismatch cases |
| Local retrieval p95    | 14.60 ms | Observed in this single disposable test run; not a production SLO or capacity benchmark   |

The run also verifies exact citation source text, source-content digest, and
authoritative flag. Threshold assertions are limited to this mechanical
synthetic test; the numeric production quality and latency gates remain pending
owner approval as stated in the architecture and security review.

## Verification run

- AI unit, evaluation, and PostgreSQL 17 integration suite: **127 passed**,
  with 8 warnings, in the non-root Linux test runner.
- API regression suites: passed against an isolated disposable database named
  `aegiscore_test`; no Compose development database or Windows PostgreSQL
  service was used.
- Ruff lint: passed.
- Ruff format check: passed (55 files already formatted).
- Strict mypy: passed (55 source files).
- `git diff --check`: passed.
- Web tests and typecheck: passed during Task 8 verification (53 tests); Task 9
  did not change web source.

The AI PostgreSQL test container used a pinned PostgreSQL 17/pgvector image on
a unique internal Docker network, a single tmpfs mount at
`/var/lib/postgresql/data`, no persistent mount, and no published host port.
Task-owned resources were removed after verification. Existing application
containers, volumes, databases, and PostgreSQL 18 were not used or changed.

## Limits and release gates

- The corpus is too small and deliberately deterministic to establish semantic
  retrieval quality, robustness across real policy language, or production
  performance.
- The hostile-text fixture proves retrieval/citation handling for one synthetic
  string; it does not prove general prompt-injection resistance for a live
  model. No live model is enabled.
- Broader parser, lifecycle, authorization, citation, API, and workflow tests
  are maintained in their task suites; this report does not claim that six
  retrieval cases replace them.
- Policy owner assignment, production audience, privacy/legal basis, retention
  and deletion approval, production dataset governance, numeric release gates,
  provider terms, and deployment prerequisites remain separate gates.
- Task 10 deployment and full CI/release verification remain outstanding.

Phase 3 remains **not ready for production policy data or live provider use**.
