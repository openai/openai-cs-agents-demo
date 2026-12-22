import assert from "node:assert/strict";
import { test } from "node:test";
import { fetchBootstrapState, parseSnapshot, type ThreadState } from "../lib/api.ts";

const snapshot = {
  thread_id: "thr_a",
  agents: [],
  current_agent: "Triage Agent",
  context: {},
  events: [],
  guardrails: [],
} satisfies ThreadState<number>;

test("reject incomplete snapshots before rendering the panel", () => {
  assert.throws(() => parseSnapshot({ thread_id: "thr_a" }), /Invalid conversation state/);
});

test("runner events and guardrail timestamps are parsed once", () => {
  const state = parseSnapshot({
    ...snapshot,
    events: [
      { id: "handoff", type: "handoff", agent: "Triage Agent", content: "Transfer", timestamp: 10 },
    ],
    guardrails: [
      {
        id: "guard",
        name: "relevance",
        input: "Flight status",
        reasoning: "Travel",
        passed: true,
        timestamp: 20,
      },
    ],
  } satisfies ThreadState<number>);
  assert.equal(state.events[0].timestamp.getTime(), 10);
  assert.equal(state.guardrails[0].timestamp.getTime(), 20);
});

test("concurrent bootstraps share a session and a failed request can be retried", async (t) => {
  const mockFetch: typeof fetch = async (_, options) => {
    assert.equal(options?.credentials, "same-origin");
    assert.equal(options?.cache, "no-store");
    return Response.json(snapshot);
  };
  const request = t.mock.method(globalThis, "fetch", mockFetch);
  request.mock.mockImplementationOnce(async () => new Response(null, { status: 503 }));
  const pending = fetchBootstrapState();
  assert.equal(pending, fetchBootstrapState());
  await assert.rejects(pending, /Could not load/);
  assert.deepEqual(await fetchBootstrapState(), snapshot);
  assert.equal(request.mock.callCount(), 2);
});

test("the proxy supports a configured backend with a base path", async () => {
  const saved = process.env.CHATKIT_BACKEND_URL;
  try {
    process.env.CHATKIT_BACKEND_URL = "https://api.example.org/demo/";
    const { default: config } = await import("../next.config.ts");
    assert.deepEqual(await config.rewrites(), [
      { source: "/chat", destination: "https://api.example.org/demo/chat" },
      { source: "/chatkit", destination: "https://api.example.org/demo/chatkit" },
      { source: "/chatkit/:path*", destination: "https://api.example.org/demo/chatkit/:path*" },
    ]);
  } finally {
    if (saved === undefined) delete process.env.CHATKIT_BACKEND_URL;
    else process.env.CHATKIT_BACKEND_URL = saved;
  }
});
