export interface Message {
  id: string;
  content: string;
  role: "user" | "assistant";
  agent?: string;
  timestamp: Date;
}

export interface Agent {
  name: string;
  description: string;
  handoffs: string[];
  tools: string[];
  /** List of input guardrail identifiers for this agent */
  input_guardrails: string[];
}

export type EventType =
  "message" | "handoff" | "tool_call" | "tool_output" | "context_update" | "progress_update";

export interface AgentEvent<Timestamp = Date> {
  id: string;
  type: EventType;
  agent: string;
  content: string;
  timestamp: Timestamp;
  metadata?: {
    source_agent?: string;
    target_agent?: string;
    call_id?: string;
    tool_name?: string;
    tool_args?: unknown;
    tool_result?: unknown;
    context_key?: string;
    context_value?: unknown;
    changes?: Record<string, unknown>;
    icon?: string;
  };
}

export interface GuardrailCheck<Timestamp = Date> {
  id: string;
  name: string;
  input: string;
  reasoning: string;
  passed: boolean;
  timestamp: Timestamp;
}
