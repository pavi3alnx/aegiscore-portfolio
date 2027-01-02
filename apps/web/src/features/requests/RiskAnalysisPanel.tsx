import { useState } from "react";
import { Button, Card, ErrorState } from "../../components/ui";
import { ApiError } from "../../services/api";
import { getRiskAnalysis, type RiskAnalysis } from "../../services/ai";

function evidenceLabel(kind: string) {
  switch (kind) {
    case "REQUEST_FIELD":
      return "Submitted request field";
    case "HISTORY_AGGREGATE":
      return "Authorized historical aggregate";
    case "POLICY_CHUNK":
      return "Published policy citation";
    case "POLICY_CONFLICT":
      return "Conflicting policy citations";
    default:
      return "Evidence";
  }
}

function statusText(result: RiskAnalysis) {
  switch (result.evidenceStatus) {
    case "complete":
      return "The deterministic checks completed with the evidence shown below.";
    case "partial":
      return "Only partial evidence was available. Review the cited signals with care.";
    case "insufficient":
      return "There is not enough evidence for a risk conclusion.";
  }
}

export function RiskAnalysisPanel({ requestId }: { requestId: string }) {
  const [result, setResult] = useState<RiskAnalysis | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function analyze() {
    setLoading(true);
    setError("");
    try {
      setResult(await getRiskAnalysis(requestId));
    } catch (failure) {
      setResult(null);
      setError(
        failure instanceof ApiError && failure.status === 404
          ? "Risk analysis is unavailable for this request."
          : failure instanceof ApiError && failure.status === 409
            ? "The request changed or an analysis is already running. Refresh the request before trying again."
            : failure instanceof Error
              ? failure.message
              : "Risk analysis could not be loaded.",
      );
    } finally {
      setLoading(false);
    }
  }

  return (
    <Card className="space-y-4 p-6">
      <div>
        <h2 className="font-semibold">Risk analysis</h2>
        <p className="mt-2 text-sm text-muted">
          Deterministic advisory signals only. This analysis does not approve,
          reject, or accuse anyone. The human approver remains responsible for
          the decision.
        </p>
      </div>
      <Button disabled={loading} onClick={() => void analyze()}>
        {loading
          ? "Analyzing request..."
          : result
            ? "Refresh risk analysis"
            : "Analyze request risk"}
      </Button>
      {error && <ErrorState message={error} />}
      {result && (
        <section aria-live="polite" aria-label="Risk analysis results">
          <p role="status" className="text-sm font-medium">
            {statusText(result)}
          </p>
          {result.evidenceStatus !== "insufficient" && (
            <dl className="mt-3 grid gap-2 text-sm sm:grid-cols-3">
              <div>
                <dt className="text-xs font-semibold uppercase text-muted">
                  Advisory level
                </dt>
                <dd className="mt-1 font-semibold">{result.riskLevel}</dd>
              </div>
              <div>
                <dt className="text-xs font-semibold uppercase text-muted">
                  Deterministic score
                </dt>
                <dd className="mt-1">{result.score} / 100 points</dd>
              </div>
              <div>
                <dt className="text-xs font-semibold uppercase text-muted">
                  Ruleset
                </dt>
                <dd className="mt-1 break-all">{result.rulesetVersion}</dd>
              </div>
            </dl>
          )}
          <p className="mt-3 break-all text-xs text-muted">
            Execution {result.executionId} · Request version{" "}
            {result.requestVersion}
          </p>
          {result.findings.length > 0 && (
            <ol className="mt-4 space-y-4">
              {result.findings.map((finding) => (
                <li
                  key={`${finding.executionId}:${finding.code}`}
                  className="rounded-lg border border-line p-4"
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <h3 className="font-semibold">{finding.code}</h3>
                    <span className="text-xs font-semibold text-muted">
                      {finding.level} · {finding.ruleVersion}
                    </span>
                  </div>
                  <p className="mt-2 text-sm leading-6">{finding.reason}</p>
                  <p className="mt-2 text-xs text-muted">
                    Observed {new Date(finding.observedAt).toLocaleString()}
                  </p>
                  <ul className="mt-3 space-y-2">
                    {finding.evidence.map((evidence) => {
                      const policyEvidence =
                        evidence.kind === "POLICY_CHUNK" ||
                        evidence.kind === "POLICY_CONFLICT";
                      return (
                        <li
                          key={`${evidence.kind}:${evidence.reference}:${evidence.observedAt}`}
                          className="rounded bg-surface px-3 py-2 text-xs"
                        >
                          <span className="font-semibold">
                            {evidenceLabel(evidence.kind)}:
                          </span>{" "}
                          {policyEvidence ? (
                            <a className="underline" href="#policy-evidence">
                              {evidence.section || "Policy section"}
                              {evidence.policyVersion
                                ? `, version ${evidence.policyVersion}`
                                : ""}
                            </a>
                          ) : (
                            <span>{evidence.reference}</span>
                          )}
                          {evidence.value && (
                            <span className="mt-1 block break-words">
                              {evidence.value}
                            </span>
                          )}
                          {evidence.chunkSha256 && (
                            <span className="mt-1 block break-all text-muted">
                              Citation hash {evidence.chunkSha256}
                            </span>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </li>
              ))}
            </ol>
          )}
        </section>
      )}
    </Card>
  );
}
