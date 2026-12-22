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

export function parseSnapshot(data: ThreadState): ThreadState {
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

async function bootstrap() {
  const response = await sessionFetch("/chatkit/bootstrap", {
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error("Could not load conversation state");
  return parseSnapshot(await response.json());
}

// Strict Mode can mount twice while the first bootstrap is still creating a thread.
let pendingBootstrap: Promise<ThreadState> | undefined;

export function fetchBootstrapState() {
  pendingBootstrap ??= bootstrap().finally(() => {
    pendingBootstrap = undefined;
  });
  return pendingBootstrap;
}
