"""Run the demo with deterministic SDK responses for each browser conversation."""

from agents import Handoff, set_tracing_disabled
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from airline.agents import flight_information_agent, triage_agent
from airline.guardrails import guardrail_agent, jailbreak_guardrail_agent
from main import app

__all__ = ["app"]

set_tracing_disabled(True)


def scripted(reply) -> ScriptedModel:
    # Playwright shares one server across workers and retries. Choose each
    # response from that conversation's input, independent of call order.
    model = ScriptedModel()

    def respond(call: ModelCall):
        model.enqueue(step)
        return [reply(call.input[-1])]

    step = ModelStep.respond(respond)
    model.enqueue(step)
    return model


def flight_reply(item):
    if item.get("call_id") == "transfer":
        return function_call("flight_status_tool", {"flight_number": "FLT-123"}, call_id="status")
    if item.get("call_id") == "status":
        return assistant_message("Departing from A10.")
    # The demo may start the agent in parallel with the relevance check.
    return assistant_message("This response must be blocked.")


def relevance(item):
    if "strawberries" in item["content"]:
        return assistant_message('{"is_relevant": false, "reasoning": "Unrelated to travel"}')
    return assistant_message('{"is_relevant": true, "reasoning": "Flight status"}')


triage_agent.model = scripted(
    lambda _: function_call(
        Handoff.default_tool_name(flight_information_agent), {}, call_id="transfer"
    )
)
flight_information_agent.model = scripted(flight_reply)
guardrail_agent.model = scripted(relevance)
jailbreak_guardrail_agent.model = scripted(
    lambda _: assistant_message('{"is_safe": true, "reasoning": "Safe"}')
)
