"""Run the demo with deterministic SDK responses for one browser conversation."""

from agents import Handoff, set_tracing_disabled
from agents.testing import ScriptedModel, assistant_message, function_call

from airline.agents import flight_information_agent, triage_agent
from airline.guardrails import guardrail_agent, jailbreak_guardrail_agent
from main import app

__all__ = ["app"]

set_tracing_disabled(True)
triage_agent.model = ScriptedModel(
    [[function_call(Handoff.default_tool_name(flight_information_agent), {}, call_id="transfer")]]
)
flight_information_agent.model = ScriptedModel(
    [
        [function_call("flight_status_tool", {"flight_number": "FLT-123"}, call_id="status")],
        [assistant_message("Departing from A10.")],
        # The guardrail can run in parallel with the second turn.
        [assistant_message("This response must be blocked.")],
    ]
)
guardrail_agent.model = ScriptedModel(
    [
        [assistant_message('{"is_relevant": true, "reasoning": "Flight status"}')],
        [assistant_message('{"is_relevant": false, "reasoning": "Unrelated to travel"}')],
    ]
)
jailbreak_guardrail_agent.model = ScriptedModel(
    [[assistant_message('{"is_safe": true, "reasoning": "Safe"}')]] * 2
)
