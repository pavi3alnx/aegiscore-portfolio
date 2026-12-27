import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { AIConversationPage } from "./features/ai-conversations/AIConversationPage";
import { ProtectedRoute } from "./routes/ProtectedRoute";
import { registerUnauthorized, setCsrfToken } from "./services/api";
import type { ConversationSnapshot, DraftView } from "./services/ai";

const auth = vi.hoisted(() => ({
  user: {
    id: "requester-one",
    displayName: "Requester",
    email: "requester@example.com",
    roles: ["REQUESTER"] as string[],
  } as {
    id: string;
    displayName: string;
    email: string;
    roles: string[];
  } | null,
}));
vi.mock("./features/auth/AuthProvider", () => ({ useAuth: () => auth }));

const fetchMock = vi.fn();
const conversationId = "11111111-1111-4111-8111-111111111111";
const draftId = "22222222-2222-4222-8222-222222222222";

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const candidate = (value: string) => ({
  value,
  provenance: "model_extraction" as const,
  evidence: [
    {
      message_id: "33333333-3333-4333-8333-333333333333",
      start_offset: 0,
      end_offset: value.length,
    },
  ],
  edit_operation_id: null,
});

function draft(overrides: Partial<DraftView> = {}): DraftView {
  return {
    id: draftId,
    version: 2,
    status: "COLLECTING",
    fields: {
      type: { candidates: [candidate("EXPENSE")], conflict_resolution: null },
      category: {
        candidates: [candidate("software")],
        conflict_resolution: null,
      },
      reason: { candidates: [], conflict_resolution: null },
      amount: {
        candidates: [candidate("45.00"), candidate("75.00")],
        conflict_resolution: null,
      },
    },
    missingFields: ["reason"],
    conflictingFields: ["amount"],
    submission: null,
    ...overrides,
  };
}

function snapshot(
  overrides: Partial<ConversationSnapshot> = {},
): ConversationSnapshot {
  return {
    conversation: {
      id: conversationId,
      status: "ACTIVE",
      rowVersion: 1,
      idleExpiresAt: "2026-12-27T12:00:00Z",
      absoluteExpiresAt: "2026-12-28T12:00:00Z",
    },
    messages: [
      {
        id: "33333333-3333-4333-8333-333333333333",
        sequence: 1,
        clientMessageId: "44444444-4444-4444-8444-444444444444",
        role: "assistant",
        content: "I found conflicting amounts. Which one is correct?",
        createdAt: "2026-12-27T10:00:00Z",
      },
    ],
    draft: draft(),
    ...overrides,
  };
}

function readyDraft(overrides: Partial<DraftView> = {}): DraftView {
  return draft({
    status: "READY",
    fields: {
      type: { candidates: [candidate("EXPENSE")], conflict_resolution: null },
      category: {
        candidates: [candidate("software")],
        conflict_resolution: null,
      },
      reason: {
        candidates: [candidate("annual renewal")],
        conflict_resolution: null,
      },
      amount: { candidates: [candidate("45.00")], conflict_resolution: null },
    },
    missingFields: [],
    conflictingFields: [],
    submission: {
      type: "EXPENSE",
      category: "software",
      reason: "annual renewal",
      amount: "45.00",
    },
    ...overrides,
  });
}

function mount(path = `/requests/assistant/${conversationId}`) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/requests/assistant" element={<AIConversationPage />} />
        <Route
          path="/requests/assistant/:conversationId"
          element={<AIConversationPage />}
        />
        <Route path="/requests/new" element={<h1>Manual request form</h1>} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  setCsrfToken("c".repeat(43));
  auth.user = {
    id: "requester-one",
    displayName: "Requester",
    email: "requester@example.com",
    roles: ["REQUESTER"],
  };
});

describe("AI requester conversation", () => {
  it("blocks non-requester roles before making AI requests", () => {
    auth.user = {
      id: "approver-one",
      displayName: "Approver",
      email: "approver@example.com",
      roles: ["APPROVER"],
    };
    render(
      <MemoryRouter initialEntries={[`/requests/assistant/${conversationId}`]}>
        <Routes>
          <Route element={<ProtectedRoute roles={["REQUESTER"]} />}>
            <Route
              path="/requests/assistant/:conversationId"
              element={<AIConversationPage />}
            />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(
      screen.getByRole("heading", { name: "Access restricted" }),
    ).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("restores the owner conversation from its URL and displays missing and conflicting values", async () => {
    fetchMock.mockResolvedValueOnce(response(snapshot()));
    mount();
    expect(await screen.findByText(/Still needed: reason/)).toBeVisible();
    expect(
      screen.getByText(
        /Conflicting details need your direct resolution: amount/,
      ),
    ).toBeVisible();
    expect(screen.getByText("45.00")).toBeVisible();
    expect(screen.getByText("75.00")).toBeVisible();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(
      `/ai/v1/conversations/${conversationId}`,
    );
  });

  it("creates a new immutable draft version for a direct field resolution", async () => {
    const updated = readyDraft({
      id: "55555555-5555-4555-8555-555555555555",
      version: 3,
    });
    fetchMock
      .mockResolvedValueOnce(response(snapshot()))
      .mockResolvedValueOnce(response({ draft: updated }));
    mount();
    const amount = await screen.findByLabelText("Amount");
    await userEvent.clear(amount);
    await userEvent.type(amount, "60.00");
    await userEvent.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );
    await screen.findByText("Version 3 · READY");
    expect(fetchMock.mock.calls[1][0]).toBe(
      `/ai/v1/conversations/${conversationId}/draft`,
    );
    expect(fetchMock.mock.calls[1][1].method).toBe("PATCH");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      expectedVersion: 2,
      edits: { amount: "60.00" },
    });
    expect(
      fetchMock.mock.calls[1][1].headers["X-Client-Request-ID"],
    ).toBeTruthy();
  });

  it("replays a draft edit with the same client request ID after a lost response", async () => {
    const updated = readyDraft({
      id: "55555555-5555-4555-8555-555555555555",
      version: 3,
    });
    fetchMock
      .mockResolvedValueOnce(response(snapshot()))
      .mockResolvedValueOnce(
        response({ error: { message: "Service unavailable" } }, 503),
      )
      .mockResolvedValueOnce(response({ draft: updated }));
    mount();
    await userEvent.type(await screen.findByLabelText("Amount"), "60.00");
    const save = screen.getByRole("button", {
      name: "Save as a new draft version",
    });
    await userEvent.click(save);
    await screen.findByRole("alert");
    await userEvent.click(save);
    await screen.findByText("Version 3 · READY");
    expect(fetchMock.mock.calls[1][1].headers["X-Client-Request-ID"]).toBe(
      fetchMock.mock.calls[2][1].headers["X-Client-Request-ID"],
    );
    expect(fetchMock.mock.calls[1][1].body).toBe(
      fetchMock.mock.calls[2][1].body,
    );
  });

  it("keeps the same client message ID when replaying a failed browser request", async () => {
    fetchMock
      .mockResolvedValueOnce(response(snapshot()))
      .mockResolvedValueOnce(
        response({ error: { message: "Service unavailable" } }, 503),
      )
      .mockResolvedValueOnce(
        response({ runId: "run-one", status: "completed" }),
      )
      .mockResolvedValueOnce(response(snapshot()));
    mount();
    const input = await screen.findByLabelText("Your message");
    await userEvent.type(input, "Please use the amount from my invoice.");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await screen.findByRole("alert");
    await userEvent.click(
      screen.getByRole("button", { name: "Retry same message" }),
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    const first = JSON.parse(fetchMock.mock.calls[1][1].body);
    const replay = JSON.parse(fetchMock.mock.calls[2][1].body);
    expect(first.clientMessageId).toBe(replay.clientMessageId);
    expect(first.content).toBe(replay.content);
  });

  it("reports a stale draft edit and keeps the manual form available", async () => {
    fetchMock
      .mockResolvedValueOnce(response(snapshot()))
      .mockResolvedValueOnce(
        response({ error: { message: "Reload the latest draft" } }, 409),
      );
    mount();
    const amount = await screen.findByLabelText("Amount");
    await userEvent.type(amount, "60.00");
    await userEvent.click(
      screen.getByRole("button", { name: "Save as a new draft version" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Reload the latest draft",
    );
    expect(
      screen.getByRole("link", { name: "Manual request form" }),
    ).toHaveAttribute("href", "/requests/new");
  });

  it("requires explicit review before confirming the immutable draft", async () => {
    fetchMock
      .mockResolvedValueOnce(response(snapshot({ draft: readyDraft() })))
      .mockResolvedValueOnce(
        response({
          state: "submitted",
          requestId: "request-one",
          requestStatus: "PENDING_APPROVAL",
        }),
      )
      .mockResolvedValueOnce(
        response(
          snapshot({
            conversation: { ...snapshot().conversation, status: "SUBMITTED" },
            draft: readyDraft({ status: "SUBMITTED" }),
          }),
        ),
      );
    mount();
    const confirm = await screen.findByRole("button", {
      name: "Confirm and submit this version",
    });
    expect(confirm).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(confirm);
    expect(
      await screen.findByText(/Request submitted to Express/),
    ).toBeVisible();
    const request = fetchMock.mock.calls[1];
    expect(request[0]).toBe(`/ai/v1/conversations/${conversationId}/confirm`);
    expect(JSON.parse(request[1].body)).toEqual({ draftVersionId: draftId });
    expect(request[1].headers["X-Client-Request-ID"]).toBeTruthy();
    expect(request[1].headers["Idempotency-Key"]).toBeUndefined();
    expect(request[1].headers.Authorization).toBeUndefined();
    expect(request[1].headers["X-CSRF-Token"]).toBe("c".repeat(43));
    expect(request[1].credentials).toBe("same-origin");
  });

  it("uses a new AI replay ID to reconcile an unknown Express result", async () => {
    const unknown = snapshot({
      draft: readyDraft({ status: "SUBMISSION_UNKNOWN" }),
    });
    const submitted = snapshot({
      conversation: { ...snapshot().conversation, status: "SUBMITTED" },
      draft: readyDraft({ status: "SUBMITTED" }),
    });
    fetchMock
      .mockResolvedValueOnce(response(snapshot({ draft: readyDraft() })))
      .mockResolvedValueOnce(response({ state: "submission_unknown" }, 202))
      .mockResolvedValueOnce(response(unknown))
      .mockResolvedValueOnce(
        response({ state: "submitted", requestId: "request-one" }, 201),
      )
      .mockResolvedValueOnce(response(submitted));
    mount();
    await userEvent.click(await screen.findByRole("checkbox"));
    await userEvent.click(
      screen.getByRole("button", { name: "Confirm and submit this version" }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "outcome is not yet known",
    );
    expect(
      screen.queryByRole("link", { name: "Manual request form" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Open the manual request form" }),
    ).not.toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Check submission status" }),
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    const first = fetchMock.mock.calls[1][1];
    const second = fetchMock.mock.calls[3][1];
    expect(first.headers["X-Client-Request-ID"]).not.toBe(
      second.headers["X-Client-Request-ID"],
    );
    expect(JSON.parse(first.body)).toEqual(JSON.parse(second.body));
  });

  it("keeps manual form fallback available when the session expires", async () => {
    const unauthorized = vi.fn();
    const unregister = registerUnauthorized(unauthorized);
    fetchMock.mockResolvedValueOnce(
      response({ error: { message: "Session is not valid" } }, 401),
    );
    mount();
    expect(
      await screen.findByRole("heading", { name: "Request assistant" }),
    ).toBeVisible();
    expect(
      await screen.findByRole("link", {
        name: "Continue with the manual request form",
      }),
    ).toHaveAttribute("href", "/requests/new");
    expect(unauthorized).toHaveBeenCalledOnce();
    unregister();
  });

  it("retries conversation creation with the same client request ID", async () => {
    fetchMock
      .mockResolvedValueOnce(
        response({ error: { message: "Network unavailable" } }, 503),
      )
      .mockResolvedValueOnce(
        response({ conversationId, draftVersionId: draftId, replayed: true }),
      )
      .mockResolvedValueOnce(response(snapshot()));
    mount("/requests/assistant");
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Start assistant conversation" }),
    );
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Retry start" }));
    await screen.findByText(/Still needed: reason/);
    expect(fetchMock.mock.calls[0][0]).toBe("/ai/v1/conversations");
    expect(fetchMock.mock.calls[0][1].body).toBe(
      fetchMock.mock.calls[1][1].body,
    );
  });
});
