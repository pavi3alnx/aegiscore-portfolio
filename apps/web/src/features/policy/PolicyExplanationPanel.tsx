import { useState } from "react";
import { Button, Card, ErrorState } from "../../components/ui";
import { ApiError } from "../../services/api";
import {
  getPolicyExplanation,
  type PolicyExplanation,
} from "../../services/ai";

function statusText(result: PolicyExplanation) {
  switch (result.status) {
    case "supported":
      return "Relevant published policy evidence is shown below.";
    case "insufficient_evidence":
      return "No matching published policy evidence was found.";
    case "conflicting_sources":
      return "Conflicting published policy sources were found. Human review is required.";
  }
}

export function PolicyExplanationPanel({ requestId }: { requestId: string }) {
  const [result, setResult] = useState<PolicyExplanation | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function load() {
    setLoading(true);
    setError("");
    try {
      setResult(await getPolicyExplanation(requestId));
    } catch (failure) {
      setResult(null);
      setError(
        failure instanceof ApiError && failure.status === 404
          ? "Policy explanations are unavailable for this request."
          : failure instanceof Error
            ? failure.message
            : "Policy evidence could not be loaded.",
      );
    } finally {
      setLoading(false);
    }
  }

  return (
    <Card className="space-y-4 p-6">
      <div>
        <h2 className="font-semibold">Policy evidence</h2>
        <p className="mt-2 text-sm text-muted">
          Advisory information only. This panel does not approve or reject the
          request.
        </p>
      </div>
      <Button disabled={loading} onClick={() => void load()}>
        {loading
          ? "Loading policy evidence..."
          : result
            ? "Refresh policy evidence"
            : "View policy evidence"}
      </Button>
      {error && <ErrorState message={error} />}
      {result && (
        <section aria-live="polite" aria-label="Policy explanation results">
          <p role="status" className="text-sm font-medium">
            {statusText(result)}
          </p>
          <p className="mt-2 text-xs text-muted">
            Synthetic retrieval does not produce a calibrated confidence score.
          </p>
          {result.findings.length > 0 && (
            <ol className="mt-4 space-y-4">
              {result.findings.map(({ citation }, index) => (
                <li
                  key={`${citation.policyVersionId}:${citation.chunkId}`}
                  className="rounded-lg border border-line p-4"
                >
                  <h3 className="text-xs font-semibold text-muted">
                    Exact cited source excerpt
                  </h3>
                  <p className="whitespace-pre-wrap text-sm leading-6">
                    {citation.snippet}
                  </p>
                  <dl className="mt-3 grid gap-2 text-xs text-muted">
                    <div>
                      <dt className="inline font-semibold">Policy: </dt>
                      <dd className="inline">{citation.documentTitle}</dd>
                    </div>
                    <div>
                      <dt className="inline font-semibold">Version: </dt>
                      <dd className="inline">
                        {citation.policyVersion} · {citation.sourceSha256}
                      </dd>
                    </div>
                    <div>
                      <dt className="inline font-semibold">Section: </dt>
                      <dd className="inline">{citation.section}</dd>
                    </div>
                    {(citation.pageStart !== null ||
                      citation.pageEnd !== null) && (
                      <div>
                        <dt className="inline font-semibold">Page: </dt>
                        <dd className="inline">
                          {citation.pageStart ?? citation.pageEnd}
                          {citation.pageEnd !== null &&
                          citation.pageEnd !== citation.pageStart
                            ? `–${citation.pageEnd}`
                            : ""}
                        </dd>
                      </div>
                    )}
                  </dl>
                  <span className="sr-only">Evidence item {index + 1}</span>
                </li>
              ))}
            </ol>
          )}
        </section>
      )}
    </Card>
  );
}
