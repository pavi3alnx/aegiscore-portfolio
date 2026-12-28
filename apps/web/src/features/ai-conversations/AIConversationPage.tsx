import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowRight, LoaderCircle, Sparkles } from "lucide-react";
import { Button, Card, ErrorState, PageHeading } from "../../components/ui";
import {
  addConversationMessage,
  cancelConversation,
  confirmConversationDraft,
  createConversation,
  editConversationDraft,
  getConversation,
  getConversationRun,
  type ConversationSnapshot,
  type DraftFields,
  type DraftView,
  type FieldName,
} from "../../services/ai";

type EditValues = Record<FieldName, string>;

function selectedValue(slot: DraftFields[FieldName]): string {
  if (slot.conflict_resolution) return slot.conflict_resolution.value;
  const distinct = [
    ...new Set(slot.candidates.map((candidate) => candidate.value)),
  ];
  return distinct.length === 1 ? distinct[0] : "";
}

function valuesForDraft(draft: DraftView): EditValues {
  return {
    type: selectedValue(draft.fields.type),
    category: selectedValue(draft.fields.category),
    reason: selectedValue(draft.fields.reason),
    amount: selectedValue(draft.fields.amount),
  };
}

function FieldEvidence({
  label,
  slot,
  messages,
}: {
  label: string;
  slot: DraftFields[FieldName];
  messages: ConversationSnapshot["messages"];
}) {
  const candidates = slot.candidates;
  if (!candidates.length) return null;
  return (
    <ul
      className="mt-2 space-y-1 text-xs text-muted"
      aria-label={`${label} sources`}
    >
      {candidates.map((candidate, index) => (
        <li
          key={`${candidate.edit_operation_id || candidate.evidence[0]?.message_id || "candidate"}-${index}`}
        >
          <span className="font-medium text-ink">{candidate.value}</span>
          <span>
            {" "}
            —{" "}
            {candidate.provenance === "direct_user_edit"
              ? "your direct edit"
              : "from your message"}
          </span>
          {candidate.evidence.length > 0 && (
            <span>
              {" "}
              (message evidence:{" "}
              {candidate.evidence
                .map((item) => {
                  const source = messages.find(
                    (message) => message.id === item.message_id,
                  );
                  return (
                    source?.content.slice(item.start_offset, item.end_offset) ||
                    "source message"
                  );
                })
                .join("; ")}
              )
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}

export function AIConversationPage() {
  const { conversationId } = useParams<{ conversationId: string }>();
  const navigate = useNavigate();
  const [snapshot, setSnapshot] = useState<ConversationSnapshot | null>(null);
  const [loading, setLoading] = useState(Boolean(conversationId));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [createError, setCreateError] = useState("");
  const [composer, setComposer] = useState("");
  const [editValues, setEditValues] = useState<EditValues>({
    type: "",
    category: "",
    reason: "",
    amount: "",
  });
  const [confirmChecked, setConfirmChecked] = useState(false);
  const [confirmResult, setConfirmResult] = useState<{
    state: string;
  } | null>(null);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const createRequestId = useRef<string | null>(null);
  const messageRetry = useRef<{ id: string; content: string } | null>(null);
  const editRequestId = useRef<string | null>(null);
  const confirmRequestId = useRef<string | null>(null);

  const refresh = useCallback(
    async (showLoading = true) => {
      if (!conversationId) return;
      if (showLoading) setLoading(true);
      try {
        const result = await getConversation(conversationId);
        setSnapshot(result);
        setEditValues(valuesForDraft(result.draft));
        setError("");
      } catch (cause) {
        setError(
          cause instanceof Error
            ? cause.message
            : "The conversation could not be loaded.",
        );
      } finally {
        if (showLoading) setLoading(false);
      }
    },
    [conversationId],
  );

  function updateEdit(name: FieldName, value: string) {
    editRequestId.current = null;
    setEditValues((current) => ({ ...current, [name]: value }));
  }

  useEffect(() => {
    if (conversationId) void refresh();
  }, [conversationId, refresh]);

  async function startConversation() {
    setBusy(true);
    setCreateError("");
    createRequestId.current ??= crypto.randomUUID();
    try {
      const created = await createConversation(createRequestId.current);
      createRequestId.current = null;
      navigate(`/requests/assistant/${created.conversationId}`, {
        replace: true,
      });
    } catch (cause) {
      setCreateError(
        cause instanceof Error
          ? cause.message
          : "The assistant could not start.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function pollRun(runId: string) {
    if (!conversationId) return;
    setActiveRunId(runId);
    setBusy(true);
    setError("");
    try {
      for (let attempt = 0; attempt < 20; attempt += 1) {
        const run = await getConversationRun(conversationId, runId);
        if (
          ["succeeded", "failed", "refused", "cancelled"].includes(run.status)
        ) {
          setActiveRunId(null);
          await refresh(false);
          if (run.status !== "succeeded") {
            setError(
              "The assistant could not finish this turn. Your saved messages and draft remain available; you can continue manually.",
            );
          }
          messageRetry.current = null;
          setComposer("");
          return;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 300));
      }
      setError(
        "The assistant is still processing. Check progress again or use the manual request form.",
      );
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "Progress could not be checked.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function sendMessage(event?: FormEvent) {
    event?.preventDefault();
    if (!conversationId || !snapshot || busy) return;
    const content = messageRetry.current?.content ?? composer.trim();
    if (!content) return;
    const pending = messageRetry.current ?? {
      id: crypto.randomUUID(),
      content,
    };
    messageRetry.current = pending;
    setBusy(true);
    setError("");
    try {
      const result = await addConversationMessage(conversationId, {
        clientMessageId: pending.id,
        content: pending.content,
        expectedDraftVersion: snapshot.draft.version,
      });
      if (result.status !== "completed") {
        await pollRun(result.runId);
        return;
      }
      messageRetry.current = null;
      setComposer("");
      await refresh(false);
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "Your message could not be sent.",
      );
      // Retain the same client message ID so a network retry replays this turn.
    } finally {
      setBusy(false);
    }
  }

  async function saveDraft(event: FormEvent) {
    event.preventDefault();
    if (!conversationId || !snapshot || busy) return;
    const changes: Partial<Record<FieldName, string>> = {};
    for (const name of ["type", "category", "reason", "amount"] as const) {
      if (
        editValues[name].trim() !== selectedValue(snapshot.draft.fields[name])
      ) {
        changes[name] = editValues[name].trim();
      }
    }
    if (!Object.keys(changes).length) {
      setError("Change at least one field before saving a new draft version.");
      return;
    }
    setBusy(true);
    setError("");
    editRequestId.current ??= crypto.randomUUID();
    try {
      const result = await editConversationDraft(
        conversationId,
        editRequestId.current,
        {
          expectedVersion: snapshot.draft.version,
          edits: changes,
        },
      );
      setSnapshot({ ...snapshot, draft: result.draft });
      setEditValues(valuesForDraft(result.draft));
      setConfirmChecked(false);
      setConfirmResult(null);
      editRequestId.current = null;
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "The draft could not be saved.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function confirmDraft(reconcile = false) {
    if (!conversationId || !snapshot || busy) return;
    if (!reconcile && !confirmChecked) return;
    confirmRequestId.current ??= crypto.randomUUID();
    const clientRequestId = confirmRequestId.current;
    setBusy(true);
    setError("");
    try {
      const result = await confirmConversationDraft(
        conversationId,
        clientRequestId,
        snapshot.draft.id,
      );
      if (result.state !== "in_progress") confirmRequestId.current = null;
      setConfirmResult({ state: result.state });
      setConfirmChecked(false);
      await refresh(false);
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "The confirmation result could not be checked.",
      );
      // Reuse this client request ID if the browser did not receive a response.
    } finally {
      setBusy(false);
    }
  }

  async function cancelDraft() {
    if (!conversationId || !snapshot || busy) return;
    setBusy(true);
    setError("");
    try {
      await cancelConversation(
        conversationId,
        crypto.randomUUID(),
        snapshot.conversation.rowVersion,
      );
      await refresh(false);
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "The conversation could not be cancelled.",
      );
    } finally {
      setBusy(false);
    }
  }

  if (!conversationId) {
    return (
      <>
        <PageHeading
          title="Request assistant"
          description="Prepare a request with guided questions, then review every field before you choose to submit."
        />
        <Card className="max-w-3xl p-6 sm:p-8">
          <div className="flex items-start gap-4">
            <span className="rounded-lg bg-blue-50 p-3 text-action">
              <Sparkles aria-hidden="true" />
            </span>
            <div>
              <h2 className="text-lg font-semibold">
                Start a new request conversation
              </h2>
              <p className="mt-2 text-sm leading-6 text-muted">
                The assistant can help organize request details. It will not
                submit anything until you review the exact draft and confirm it.
              </p>
              {createError && (
                <div className="mt-4">
                  <ErrorState message={createError} />
                </div>
              )}
              <div className="mt-5 flex flex-wrap gap-3">
                <Button
                  primary
                  disabled={busy}
                  onClick={() => void startConversation()}
                >
                  {busy ? (
                    <LoaderCircle className="animate-spin" size={16} />
                  ) : (
                    <Sparkles size={16} />
                  )}
                  {createError ? "Retry start" : "Start assistant conversation"}
                </Button>
                <Link className="btn" to="/requests/new">
                  Use the manual request form
                </Link>
              </div>
            </div>
          </div>
        </Card>
      </>
    );
  }

  if (loading)
    return (
      <p role="status" className="p-6 text-sm text-muted">
        Loading your conversation…
      </p>
    );
  if (!snapshot) {
    return (
      <>
        <PageHeading
          title="Request assistant"
          description="This conversation could not be restored."
        />
        <ErrorState message={error || "The conversation is unavailable."} />
        <Link className="btn mt-4" to="/requests/new">
          Continue with the manual request form
        </Link>
      </>
    );
  }

  const active = snapshot.conversation.status === "ACTIVE";
  const editable =
    active &&
    ["COLLECTING", "READY", "REJECTED"].includes(snapshot.draft.status);
  const ready =
    active &&
    snapshot.draft.status === "READY" &&
    snapshot.draft.submission !== null;
  const reconcilable =
    active &&
    ["SUBMITTING", "SUBMISSION_UNKNOWN"].includes(snapshot.draft.status);
  const canCancel = active && !reconcilable;

  return (
    <>
      <PageHeading
        title="Request assistant"
        description="Your messages and draft are saved to this account. Review the current version before any submission."
        action={
          !reconcilable ? (
            <Link className="btn" to="/requests/new">
              Manual request form
            </Link>
          ) : undefined
        }
      />
      {error && (
        <div>
          <ErrorState message={error} />
          {snapshot && (
            <Button
              className="mt-3"
              disabled={busy}
              onClick={() => void refresh()}
            >
              Reload latest conversation
            </Button>
          )}
        </div>
      )}
      {confirmResult && (
        <div
          role="status"
          className="rounded-lg border border-line bg-white p-4 text-sm"
        >
          {confirmResult.state === "submitted" ? (
            <>
              Request submitted to Express. Express controls validation and
              approval.
            </>
          ) : confirmResult.state === "rejected" ? (
            <>
              Express rejected this exact draft. You can edit it to create a new
              version before confirming again.
            </>
          ) : confirmResult.state === "in_progress" ? (
            <>
              Confirmation is in progress. Check again to replay the same
              operation safely.
            </>
          ) : (
            <>
              The submission outcome is not yet known. Check again to reconcile
              the same saved submission safely.
            </>
          )}
        </div>
      )}
      {snapshot.draft.status === "SUBMISSION_UNKNOWN" && !confirmResult && (
        <div
          role="status"
          className="rounded-lg border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900"
        >
          The Express result is still being reconciled. This draft cannot be
          edited or cancelled while its outcome is unknown.
        </div>
      )}
      {snapshot.draft.status === "REJECTED" && !confirmResult && (
        <div
          role="status"
          className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-900"
        >
          Express rejected this draft version. Edit a field to create a new
          version before trying again.
        </div>
      )}
      {snapshot.conversation.status !== "ACTIVE" && (
        <div
          role="status"
          className="rounded-lg border border-line bg-white p-4 text-sm"
        >
          This conversation is {snapshot.conversation.status.toLowerCase()}.
          Start a new conversation for another request.
        </div>
      )}
      <div className="grid items-start gap-6 xl:grid-cols-[minmax(0,1.4fr)_minmax(320px,1fr)]">
        <Card className="overflow-hidden">
          <div className="border-b border-line px-5 py-4">
            <h2 className="font-semibold">Conversation</h2>
            <p className="mt-1 text-xs text-muted">
              The assistant’s text is guidance. Request values need evidence or
              your direct edit.
            </p>
          </div>
          <ol
            aria-label="Conversation messages"
            className="max-h-[32rem] space-y-4 overflow-y-auto p-5"
          >
            {snapshot.messages.map((message) => (
              <li
                key={message.id}
                className={`max-w-[90%] rounded-lg p-3 text-sm leading-6 ${message.role === "user" ? "ml-auto bg-blue-50" : "bg-slate-50"}`}
              >
                <p className="mb-1 text-xs font-semibold text-muted">
                  {message.role === "user" ? "You" : "Assistant"}
                </p>
                <p className="whitespace-pre-wrap break-words">
                  {message.content}
                </p>
              </li>
            ))}
            {snapshot.messages.length === 0 && (
              <li className="text-sm text-muted">
                Tell the assistant what request you need to prepare. Unknown
                details will stay empty.
              </li>
            )}
          </ol>
          {active && !reconcilable && (
            <form
              onSubmit={(event) => void sendMessage(event)}
              className="border-t border-line p-4"
            >
              <label
                htmlFor="assistant-message"
                className="mb-2 block text-sm font-semibold"
              >
                Your message
              </label>
              <textarea
                id="assistant-message"
                className="field min-h-24"
                maxLength={4000}
                value={messageRetry.current?.content ?? composer}
                onChange={(event) => {
                  messageRetry.current = null;
                  setComposer(event.target.value);
                }}
                disabled={busy}
                placeholder="Describe the request and include only details you know."
              />
              {activeRunId && (
                <Button
                  className="mt-3"
                  type="button"
                  disabled={busy}
                  onClick={() => void pollRun(activeRunId)}
                >
                  Check progress
                </Button>
              )}
              <Button
                primary
                className="mt-3 ml-2"
                type="submit"
                disabled={
                  busy || !(messageRetry.current?.content ?? composer).trim()
                }
              >
                {busy ? (
                  <LoaderCircle className="animate-spin" size={16} />
                ) : (
                  <ArrowRight size={16} />
                )}
                {messageRetry.current ? "Retry same message" : "Send message"}
              </Button>
            </form>
          )}
        </Card>

        <Card className="p-5 sm:p-6">
          <div className="flex items-start justify-between gap-3">
            <div>
              <h2 className="font-semibold">Request draft</h2>
              <p className="mt-1 text-xs text-muted">
                Version {snapshot.draft.version} · {snapshot.draft.status}
              </p>
            </div>
            {snapshot.draft.missingFields.length === 0 &&
              snapshot.draft.conflictingFields.length === 0 && (
                <span className="rounded-full bg-green-50 px-2.5 py-1 text-xs font-semibold text-green-800">
                  Ready to review
                </span>
              )}
          </div>
          {snapshot.draft.missingFields.length > 0 && (
            <p className="mt-4 rounded-md bg-amber-50 p-3 text-sm text-amber-900">
              Still needed: {snapshot.draft.missingFields.join(", ")}. The
              assistant will not guess these values.
            </p>
          )}
          {snapshot.draft.conflictingFields.length > 0 && (
            <p className="mt-3 rounded-md bg-amber-50 p-3 text-sm text-amber-900">
              Conflicting details need your direct resolution:{" "}
              {snapshot.draft.conflictingFields.join(", ")}.
            </p>
          )}

          <form
            onSubmit={(event) => void saveDraft(event)}
            className="mt-5 space-y-4"
          >
            <div>
              <label
                className="block text-sm font-semibold"
                htmlFor="draft-type"
              >
                Request type
              </label>
              <select
                id="draft-type"
                className="field mt-2"
                value={editValues.type}
                onChange={(event) => updateEdit("type", event.target.value)}
                disabled={!editable || busy}
              >
                <option value="">Choose a type</option>
                <option value="EXPENSE">EXPENSE</option>
                <option value="ACCESS">ACCESS</option>
              </select>
              <FieldEvidence
                label="Request type"
                slot={snapshot.draft.fields.type}
                messages={snapshot.messages}
              />
            </div>
            <div>
              <label
                className="block text-sm font-semibold"
                htmlFor="draft-category"
              >
                Category
              </label>
              <input
                id="draft-category"
                className="field mt-2"
                value={editValues.category}
                onChange={(event) => updateEdit("category", event.target.value)}
                maxLength={100}
                disabled={!editable || busy}
              />
              <FieldEvidence
                label="Category"
                slot={snapshot.draft.fields.category}
                messages={snapshot.messages}
              />
            </div>
            <div>
              <label
                className="block text-sm font-semibold"
                htmlFor="draft-amount"
              >
                Amount
              </label>
              <input
                id="draft-amount"
                className="field mt-2"
                inputMode="decimal"
                value={editValues.amount}
                onChange={(event) => updateEdit("amount", event.target.value)}
                maxLength={19}
                disabled={!editable || busy}
              />
              <FieldEvidence
                label="Amount"
                slot={snapshot.draft.fields.amount}
                messages={snapshot.messages}
              />
            </div>
            <div>
              <label
                className="block text-sm font-semibold"
                htmlFor="draft-reason"
              >
                Reason
              </label>
              <textarea
                id="draft-reason"
                className="field mt-2 min-h-24"
                value={editValues.reason}
                onChange={(event) => updateEdit("reason", event.target.value)}
                maxLength={2000}
                disabled={!editable || busy}
              />
              <FieldEvidence
                label="Reason"
                slot={snapshot.draft.fields.reason}
                messages={snapshot.messages}
              />
            </div>
            {editable && (
              <Button type="submit" disabled={busy}>
                Save as a new draft version
              </Button>
            )}
          </form>

          {ready && snapshot.draft.submission && (
            <section
              aria-labelledby="review-title"
              className="mt-6 border-t border-line pt-5"
            >
              <h3 id="review-title" className="font-semibold">
                Review exact submission details
              </h3>
              <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                <dt className="text-muted">Type</dt>
                <dd>{snapshot.draft.submission.type}</dd>
                <dt className="text-muted">Category</dt>
                <dd className="break-words">
                  {snapshot.draft.submission.category}
                </dd>
                <dt className="text-muted">Amount</dt>
                <dd>{snapshot.draft.submission.amount}</dd>
                <dt className="text-muted">Reason</dt>
                <dd className="break-words">
                  {snapshot.draft.submission.reason}
                </dd>
              </dl>
              <label className="mt-4 flex items-start gap-2 text-sm leading-5">
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={confirmChecked}
                  onChange={(event) => setConfirmChecked(event.target.checked)}
                  disabled={busy}
                />
                I reviewed these exact details and want Express to validate and
                submit this request.
              </label>
              <Button
                primary
                className="mt-4"
                disabled={busy || !confirmChecked}
                onClick={() => void confirmDraft()}
              >
                {busy ? (
                  <LoaderCircle className="animate-spin" size={16} />
                ) : null}
                Confirm and submit this version
              </Button>
            </section>
          )}
          {reconcilable && (
            <Button
              className="mt-5"
              disabled={busy}
              onClick={() => void confirmDraft(true)}
            >
              {busy ? (
                <LoaderCircle className="animate-spin" size={16} />
              ) : null}
              Check submission status
            </Button>
          )}
          {snapshot.draft.status === "SUBMITTED" && !confirmResult && (
            <Button
              className="mt-5"
              disabled={busy}
              onClick={() => void confirmDraft(true)}
            >
              Load submitted request result
            </Button>
          )}
          {canCancel && (
            <Button
              className="mt-4"
              disabled={busy}
              onClick={() => void cancelDraft()}
            >
              Cancel this conversation
            </Button>
          )}
          <p className="mt-5 text-xs leading-5 text-muted">
            Express performs the final validation, authorization, request
            creation, and audit. AI cannot approve or reject requests.
          </p>
        </Card>
      </div>
      {!reconcilable && (
        <p className="text-sm text-muted">
          Prefer the standard workflow?{" "}
          <Link
            className="font-semibold text-action underline"
            to="/requests/new"
          >
            Open the manual request form
          </Link>
          .
        </p>
      )}
    </>
  );
}
