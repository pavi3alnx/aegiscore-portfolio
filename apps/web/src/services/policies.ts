import { api } from "./api";

const policyApi = <T>(
  path: string,
  options: Parameters<typeof api<T>>[1] = {},
) => api<T>(path, { ...options, baseUrl: "" });

export type PolicyMediaType =
  | "application/pdf"
  | "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
  | "text/plain";

export type PolicyStatus =
  | "UPLOADED"
  | "PROCESSING"
  | "REVIEW_REQUIRED"
  | "PROCESSING_FAILED"
  | "REJECTED"
  | "PUBLISHED"
  | "WITHDRAWN";

export interface PolicyVersionSummary {
  id: string;
  version: number;
  status: PolicyStatus;
  displayFilename: string;
  mediaType: PolicyMediaType;
  sourceSha256: string;
  parserVersion: string;
  chunkerVersion: string;
  audience: string;
  effectiveFrom: string | null;
  effectiveUntil: string | null;
  createdAt: string;
  archived: boolean;
}

export interface PolicyDocumentSummary {
  id: string;
  createdAt: string;
  archived: boolean;
  versions: PolicyVersionSummary[];
}

export interface PolicyChunkView {
  id: string;
  ordinal: number;
  sectionPath: string;
  sourceUnitKind: "page" | "paragraph" | "line";
  sourceUnitStart: number;
  sourceUnitEnd: number;
  pageStart: number | null;
  pageEnd: number | null;
  sourceStart: number | null;
  sourceEnd: number | null;
  text: string;
  chunkSha256: string;
}

function requestHeaders(clientRequestId: string) {
  return { "X-Client-Request-ID": clientRequestId };
}

export const uploadPolicy = (
  file: File,
  clientRequestId: string,
  documentId?: string,
  expectedParentVersion?: number,
): Promise<{
  documentId: string;
  versionId: string;
  version: number;
  status: PolicyStatus;
  replayed: boolean;
}> =>
  policyApi(
    `/ai/v1/admin/policies${documentId ? `?documentId=${encodeURIComponent(documentId)}` : ""}`,
    {
      method: "POST",
      rawBody: file,
      headers: {
        ...requestHeaders(clientRequestId),
        "Content-Type": file.type,
        "X-Policy-Filename": encodeURIComponent(file.name),
        ...(documentId && expectedParentVersion !== undefined
          ? { "If-Match": `"${expectedParentVersion}"` }
          : {}),
      },
    },
  );

export const listPolicies = (
  options: {
    cursor?: string;
    includeArchived?: boolean;
  } = {},
) => {
  const query = new URLSearchParams();
  if (options.cursor) query.set("cursor", options.cursor);
  if (options.includeArchived) query.set("includeArchived", "true");
  return policyApi<{
    documents: PolicyDocumentSummary[];
    nextCursor: string | null;
  }>(`/ai/v1/admin/policies${query.size ? `?${query}` : ""}`);
};

export const getPolicy = (documentId: string) =>
  policyApi<{
    document: PolicyDocumentSummary;
    events: Array<{
      id: string;
      action: string;
      actorId: string;
      createdAt: string;
      metadata: Record<string, unknown>;
    }>;
  }>(`/ai/v1/admin/policies/${encodeURIComponent(documentId)}`);

export const getPolicyProcessingStatus = (versionId: string) =>
  policyApi<{
    versionId: string;
    status: PolicyStatus;
    runs: Array<{
      id: string;
      stage: "PARSE" | "CHUNK" | "EMBED";
      status: string;
      attempt: number;
      safeFailureCode: string | null;
    }>;
  }>(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/processing`,
  );

export const getPolicyExtractedUnits = (versionId: string) =>
  policyApi<{
    units: Array<{
      sourceIndex: number;
      kind: "page" | "paragraph" | "line";
      sectionPath: string;
      text: string;
      sourceStart: number | null;
      sourceEnd: number | null;
    }>;
  }>(`/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/extracted`);

export const getPolicyChunks = (versionId: string) =>
  policyApi<{
    chunks: PolicyChunkView[];
    sourceSha256: string | null;
    reviewToken: string;
  }>(`/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/chunks`);

export const startPolicyProcessing = (
  versionId: string,
  expectedVersion: number,
  clientRequestId: string,
) =>
  policyApi<{ versionId: string; status: PolicyStatus; replayed: boolean }>(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/process`,
    {
      method: "POST",
      body: { expectedVersion },
      headers: {
        ...requestHeaders(clientRequestId),
        "If-Match": `"${expectedVersion}"`,
      },
    },
  );

export const assignPolicyCategories = (
  versionId: string,
  expectedVersion: number,
  categories: Array<{ category: string; authoritative: boolean }>,
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/categories`,
    {
      method: "POST",
      body: { expectedVersion, categories },
      headers: {
        ...requestHeaders(clientRequestId),
        "If-Match": `"${expectedVersion}"`,
      },
    },
  );

export const reviewPolicy = (
  versionId: string,
  expectedVersion: number,
  expectedSourceSha256: string,
  expectedReviewToken: string,
  rationale: string | null,
  decision: "APPROVE" | "REJECT",
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/review`,
    {
      method: "POST",
      body: {
        expectedVersion,
        expectedSourceSha256,
        expectedReviewToken,
        rationale,
        decision,
      },
      headers: {
        ...requestHeaders(clientRequestId),
        "If-Match": `"${expectedVersion}"`,
      },
    },
  );

export const publishPolicy = (
  versionId: string,
  expectedVersion: number,
  expectedSourceSha256: string,
  expectedReviewToken: string,
  effectiveFrom: string,
  effectiveUntil: string | null,
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/publish`,
    {
      method: "POST",
      body: {
        expectedVersion,
        expectedSourceSha256,
        expectedReviewToken,
        effectiveFrom,
        effectiveUntil,
      },
      headers: {
        ...requestHeaders(clientRequestId),
        "If-Match": `"${expectedVersion}"`,
      },
    },
  );

export const withdrawPolicy = (
  versionId: string,
  expectedVersion: number,
  expectedSourceSha256: string,
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policy-versions/${encodeURIComponent(versionId)}/withdraw`,
    {
      method: "POST",
      body: { expectedVersion, expectedSourceSha256 },
      headers: {
        ...requestHeaders(clientRequestId),
        "If-Match": `"${expectedVersion}"`,
      },
    },
  );

export const archivePolicy = (documentId: string, clientRequestId: string) =>
  policyApi(`/ai/v1/admin/policies/${encodeURIComponent(documentId)}/archive`, {
    method: "POST",
    body: {},
    headers: requestHeaders(clientRequestId),
  });

export const requestPolicyDeletion = (
  documentId: string,
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policies/${encodeURIComponent(documentId)}/deletion-requests`,
    {
      method: "POST",
      body: {},
      headers: requestHeaders(clientRequestId),
    },
  );

export const listPolicyConflicts = () =>
  policyApi<{
    conflicts: Array<{
      id: string;
      category: string;
      policyVersionAId: string;
      evidenceChunkAId: string;
      policyVersionBId: string;
      evidenceChunkBId: string;
      effectiveFrom: string;
      effectiveUntil: string | null;
      createdAt: string;
    }>;
  }>("/ai/v1/admin/policy-conflicts");

export const resolvePolicyConflict = (
  conflictId: string,
  expectedPolicyVersionAId: string,
  expectedPolicyVersionBId: string,
  rationale: string,
  evidenceChunkAId: string,
  evidenceChunkBId: string,
  clientRequestId: string,
) =>
  policyApi(
    `/ai/v1/admin/policy-conflicts/${encodeURIComponent(conflictId)}/resolve`,
    {
      method: "POST",
      body: {
        expectedPolicyVersionAId,
        expectedEvidenceChunkAId: evidenceChunkAId,
        expectedPolicyVersionBId,
        expectedEvidenceChunkBId: evidenceChunkBId,
        rationale,
      },
      headers: requestHeaders(clientRequestId),
    },
  );
