import { api } from "./api";

export type ConversationStatus =
  "ACTIVE" | "SUBMITTED" | "CANCELLED" | "EXPIRED";
export type DraftStatus =
  | "COLLECTING"
  | "READY"
  | "SUBMITTING"
  | "SUBMISSION_UNKNOWN"
  | "SUBMITTED"
  | "REJECTED";
export type RequestType = "EXPENSE" | "ACCESS";
export type FieldName = "type" | "category" | "reason" | "amount";

export interface EvidenceReference {
  message_id: string;
  start_offset: number;
  end_offset: number;
}

export interface FieldCandidate {
  value: string;
  provenance: "direct_user_edit" | "model_extraction";
  evidence: EvidenceReference[];
  edit_operation_id: string | null;
}

export interface FieldSlot {
  candidates: FieldCandidate[];
  conflict_resolution: FieldCandidate | null;
}

export interface DraftFields {
  type: FieldSlot;
  category: FieldSlot;
  reason: FieldSlot;
  amount: FieldSlot;
}

export interface DraftSubmission {
  type: RequestType;
  category: string;
  reason: string;
  amount: string;
}

export interface ConversationMessage {
  id: string;
  sequence: number;
  clientMessageId: string;
  role: "user" | "assistant";
  content: string;
  createdAt: string;
}

export interface DraftView {
  id: string;
  version: number;
  status: DraftStatus;
  fields: DraftFields;
  missingFields: FieldName[];
  conflictingFields: FieldName[];
  submission: DraftSubmission | null;
}

export interface ConversationSnapshot {
  conversation: {
    id: string;
    status: ConversationStatus;
    rowVersion: number;
    idleExpiresAt: string;
    absoluteExpiresAt: string;
  };
  messages: ConversationMessage[];
  draft: DraftView;
}

export interface CreateConversationResponse {
  conversationId: string;
  draftVersionId: string;
  replayed: boolean;
}

export interface MessageResponse {
  runId: string;
  status: string;
  replayed?: boolean;
  message?: ConversationMessage | null;
  draft?: DraftView;
}

export interface RunResponse {
  runId: string;
  status: string;
  messages: ConversationMessage[];
}

export interface ConfirmResponse {
  state: "submitted" | "rejected" | "submission_unknown" | "in_progress";
  requestId?: string;
  requestStatus?: string;
  httpStatus?: number;
}

export type PolicyExplanationStatus =
  "supported" | "insufficient_evidence" | "conflicting_sources";

export interface PolicyExplanationCitation {
  documentId: string;
  documentTitle: string;
  policyVersionId: string;
  policyVersion: number;
  sourceSha256: string;
  chunkId: string;
  chunkSha256: string;
  section: string;
  pageStart: number | null;
  pageEnd: number | null;
  snippet: string;
}

export interface PolicyExplanation {
  runId: string;
  status: PolicyExplanationStatus;
  advisory: true;
  findings: { text: string; citation: PolicyExplanationCitation }[];
}

function aiApi<T>(path: string, options: Parameters<typeof api<T>>[1] = {}) {
  return api<T>(path, { ...options, baseUrl: "/ai/v1" });
}

export const createConversation = (clientRequestId: string) =>
  aiApi<CreateConversationResponse>("/conversations", {
    method: "POST",
    body: { clientRequestId },
  });

export const getConversation = (conversationId: string) =>
  aiApi<ConversationSnapshot>(
    `/conversations/${encodeURIComponent(conversationId)}`,
  );

export const addConversationMessage = (
  conversationId: string,
  body: {
    clientMessageId: string;
    content: string;
    expectedDraftVersion: number;
  },
) =>
  aiApi<MessageResponse>(
    `/conversations/${encodeURIComponent(conversationId)}/messages`,
    { method: "POST", body },
  );

export const getConversationRun = (conversationId: string, runId: string) =>
  aiApi<RunResponse>(
    `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(runId)}`,
  );

export const editConversationDraft = (
  conversationId: string,
  clientRequestId: string,
  body: { expectedVersion: number; edits: Partial<Record<FieldName, string>> },
) =>
  aiApi<{ draft: DraftView }>(
    `/conversations/${encodeURIComponent(conversationId)}/draft`,
    {
      method: "PATCH",
      body,
      headers: { "X-Client-Request-ID": clientRequestId },
    },
  );

export const confirmConversationDraft = (
  conversationId: string,
  clientRequestId: string,
  draftVersionId: string,
) =>
  aiApi<ConfirmResponse>(
    `/conversations/${encodeURIComponent(conversationId)}/confirm`,
    {
      method: "POST",
      body: { draftVersionId },
      headers: { "X-Client-Request-ID": clientRequestId },
    },
  );

export const cancelConversation = (
  conversationId: string,
  clientRequestId: string,
  expectedRowVersion: number,
) =>
  aiApi<{ conversationId: string; status: "CANCELLED" }>(
    `/conversations/${encodeURIComponent(conversationId)}/cancel`,
    {
      method: "POST",
      body: { expectedRowVersion },
      headers: { "X-Client-Request-ID": clientRequestId },
    },
  );

export const getPolicyExplanation = (requestId: string) =>
  aiApi<PolicyExplanation>(
    `/requests/${encodeURIComponent(requestId)}/policy-explanation`,
    { method: "POST" },
  );
