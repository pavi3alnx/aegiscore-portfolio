import { afterEach, describe, expect, it, vi } from "vitest";
import { setCsrfToken } from "./api";
import { reviewPolicy, uploadPolicy } from "./policies";

describe("policy administration service contract", () => {
  afterEach(() => {
    setCsrfToken(null);
    vi.unstubAllGlobals();
  });

  it("uploads to the same-origin AI route with a version precondition", async () => {
    setCsrfToken("c".repeat(43));
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          documentId: "document-one",
          versionId: "version-two",
          version: 2,
          status: "UPLOADED",
          replayed: false,
        }),
        { status: 201 },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await uploadPolicy(
      new File(["Synthetic policy."], "policy.txt", { type: "text/plain" }),
      "request-one",
      "document-one",
      1,
    );

    expect(fetchMock).toHaveBeenCalledWith(
      "/ai/v1/admin/policies?documentId=document-one",
      expect.objectContaining({
        method: "POST",
        credentials: "same-origin",
        headers: expect.objectContaining({
          "X-Client-Request-ID": "request-one",
          "X-CSRF-Token": "c".repeat(43),
          "If-Match": '"1"',
        }),
      }),
    );
  });

  it("submits the source digest and review token expected by the AI API", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ status: "REVIEW_REQUIRED" }), {
        status: 200,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await reviewPolicy(
      "version-one",
      1,
      "a".repeat(64),
      "b".repeat(64),
      "Reviewed synthetic source map.",
      "APPROVE",
      "request-two",
    );

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "/ai/v1/admin/policy-versions/version-one/review",
    );
    expect(JSON.parse(String(init.body))).toEqual({
      expectedVersion: 1,
      expectedSourceSha256: "a".repeat(64),
      expectedReviewToken: "b".repeat(64),
      rationale: "Reviewed synthetic source map.",
      decision: "APPROVE",
    });
  });
});
