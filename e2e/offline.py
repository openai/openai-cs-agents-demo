"""Run the demo with deterministic SDK responses for each browser conversation."""

import asyncio

from agents import Handoff, set_trace_provider, set_tracing_disabled
from agents.testing import (
    ModelCall,
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
)
from agents.tracing.provider import DefaultTraceProvider

from airline.agents import (
    flight_information_agent,
    seat_special_services_agent,
    triage_agent,
)
from airline.guardrails import guardrail_agent, jailbreak_guardrail_agent
from main import app

__all__ = ["app"]

# Keep the offline runner from initializing an HTTP exporter and proxy clients.
set_trace_provider(DefaultTraceProvider())
set_tracing_disabled(True)


def scripted(reply) -> ScriptedModel:
    # Playwright shares one server across workers and retries. Choose each
    # response from that conversation's input, independent of call order.
    model = ScriptedModel()

    async def respond(call: ModelCall):
        model.enqueue(step)
        item = call.input[-1]
        if item.get("call_id") == "status" and any(
            part.get("content") == "Pause after checking FLT-123." for part in call.input
        ):
            # Keep the turn open after the tool until the browser disconnects.
            await asyncio.Event().wait()
        return [reply(item)]

    step = ModelStep.respond(respond)
    model.enqueue(step)
    return model


def route(item):
    if "seat map" in item["content"]:
        return function_call(
            Handoff.default_tool_name(seat_special_services_agent), {}, call_id="seats"
        )
    return function_call(
        Handoff.default_tool_name(flight_information_agent), {}, call_id="transfer"
    )


def seat_reply(item):
    booking = {"confirmation_number": "LL0EZ6", "flight_number": "FLT-123"}
    if item.get("call_id") == "seats":
        return function_call("display_seat_map", booking, call_id="map")
    if item.get("call_id") == "map":
        return assistant_message("Please choose a seat.", item_id="seat-map")
    if item.get("call_id") == "change":
        return assistant_message("Your seat has been updated.", item_id="seat-change")
    if (
        item.get("content")
        == "Please move me to seat 15A on flight FLT-123 for confirmation LL0EZ6."
    ):
        return function_call("update_seat", {**booking, "new_seat": "15A"}, call_id="change")
    raise AssertionError("Expected a specific seat change request")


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


triage_agent.model = scripted(route)
seat_special_services_agent.model = scripted(seat_reply)
flight_information_agent.model = scripted(flight_reply)
guardrail_agent.model = scripted(relevance)
jailbreak_guardrail_agent.model = scripted(
    lambda _: assistant_message('{"is_safe": true, "reasoning": "Safe"}')
)
