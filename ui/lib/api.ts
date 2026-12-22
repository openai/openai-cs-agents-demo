import type { Agent, AgentEvent, GuardrailCheck } from "./types";

export const sessionFetch: typeof fetch = (input, init) =>
  fetch(input, { ...init, credentials: "same-origin", cache: "no-store" });

export interface ThreadState<Timestamp = Date> {
  thread_id: string;
  current_agent: string;
  agents: Agent[];
  context: Record<string, unknown>;
  events: AgentEvent<Timestamp>[];
  guardrails: GuardrailCheck<Timestamp>[];
}

function isSnapshot(data: unknown): data is ThreadState<number> {
  if (!data || typeof data !== "object") return false;
  const fields = data as Record<string, unknown>;
  return (
    typeof fields.thread_id === "string" &&
    fields.thread_id.length > 0 &&
    typeof fields.current_agent === "string" &&
    fields.context !== null &&
    typeof fields.context === "object" &&
    Array.isArray(fields.agents) &&
    Array.isArray(fields.events) &&
    Array.isArray(fields.guardrails)
  );
}

export function parseSnapshot(data: unknown): ThreadState {
  if (!isSnapshot(data)) {
    throw new Error("Invalid conversation state");
  }
  return {
    ...data,
    events: data.events.map((event) => ({
      ...event,
      timestamp: new Date(event.timestamp),
    })),
    guardrails: data.guardrails.map((check) => ({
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
