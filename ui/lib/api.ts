import type { Agent, AgentEvent, GuardrailCheck } from "./types";

export const sessionFetch: typeof fetch = (input, init) =>
  fetch(input, { ...init, credentials: "same-origin", cache: "no-store" });

export interface ThreadState {
  thread_id: string;
  current_agent: string;
  agents: Agent[];
  context: Record<string, unknown>;
  events: AgentEvent[];
  guardrails: GuardrailCheck[];
}

async function fetchSnapshot(path: string, signal?: AbortSignal): Promise<ThreadState> {
  const timeout = AbortSignal.timeout(15000);
  const response = await sessionFetch(path, {
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
  if (!response.ok) throw new Error("Could not load conversation state");
  const data = await response.json();
  if (
    typeof data?.thread_id !== "string" ||
    !data.thread_id ||
    typeof data.current_agent !== "string" ||
    !data.context ||
    typeof data.context !== "object" ||
    !Array.isArray(data.agents) ||
    !Array.isArray(data.events) ||
    !Array.isArray(data.guardrails)
  ) {
    throw new Error("Invalid conversation state");
  }
  return {
    ...data,
    events: data.events.map((event: AgentEvent) => ({
      ...event,
      timestamp: new Date(event.timestamp),
    })),
    guardrails: data.guardrails.map((check: GuardrailCheck) => ({
      ...check,
      timestamp: new Date(check.timestamp),
    })),
  };
}

export async function fetchThreadState(threadId: string, signal: AbortSignal) {
  const state = await fetchSnapshot(
    `/chatkit/state?thread_id=${encodeURIComponent(threadId)}`,
    signal
  );
  if (state.thread_id !== threadId) throw new Error("Conversation changed");
  return state;
}

// Strict Mode can mount twice while the first bootstrap is still creating a thread.
let pendingBootstrap: Promise<ThreadState> | undefined;

export function fetchBootstrapState() {
  pendingBootstrap ??= fetchSnapshot("/chatkit/bootstrap").finally(() => {
    pendingBootstrap = undefined;
  });
  return pendingBootstrap;
}
