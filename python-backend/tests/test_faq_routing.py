from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from agents import RunConfig, Runner, handoff
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing.provider import DefaultTraceProvider
from chatkit.types import InferenceOptions, UserMessageItem, UserMessageTextContent

from airline.agents import (
    booking_cancellation_agent,
    faq_agent,
    flight_information_agent,
    triage_agent,
)
from server import AirlineServer


def transfer(agent):
    return function_call(handoff(agent).tool_name, {}, call_id=uuid4().hex)


class FAQRoutingTests(IsolatedAsyncioTestCase):
    async def turn(self, text, *steps):
        model = ScriptedModel([[step] for step in steps])
        run_streamed = Runner.run_streamed

        def offline_run(agent, inputs, *, context):
            # Guardrails run their own models. Keep the real handoffs, tools and thread state.
            return run_streamed(
                agent.clone(input_guardrails=[]),
                inputs,
                context=context,
                run_config=RunConfig(model=model, tracing_disabled=True),
            )

        message = UserMessageItem(
            id=self.server.store.generate_item_id("message", self.thread, {}),
            thread_id=self.thread.id,
            created_at=datetime.now(),
            content=[UserMessageTextContent(text=text)],
            inference_options=InferenceOptions(),
        )
        with patch.object(Runner, "run_streamed", offline_run):
            async for _ in self.server.respond(self.thread, message, {}):
                pass
        model.assert_complete()
        state = await self.server.snapshot(self.thread.id, {})
        return state["current_agent"], model.calls[0].system_instructions or ""

    async def asyncSetUp(self):
        # Even with tracing disabled, the SDK would otherwise build an HTTP exporter.
        self.enterContext(
            patch("agents.tracing.setup.GLOBAL_TRACE_PROVIDER", DefaultTraceProvider())
        )
        self.server = AirlineServer()
        self.thread = await self.server.ensure_thread(None, {})
        await self.turn(
            "what is the status of my flight",
            transfer(flight_information_agent),
            function_call("flight_status_tool", {"flight_number": "FLT-123"}, call_id="status"),
            assistant_message("On time."),
        )
        wifi = "is there wifi available on the flight"
        active, _ = await self.turn(
            wifi,
            transfer(triage_agent),
            transfer(faq_agent),
            function_call("faq_lookup_tool", {"question": wifi}, call_id="wifi"),
            assistant_message("Wi-Fi is free."),
        )
        self.assertEqual(active, faq_agent.name)

    async def test_cancel_after_wifi(self):
        cancel = "can u cancel my flight"
        active, prompt = await self.turn(
            cancel,
            transfer(triage_agent),
            transfer(booking_cancellation_agent),
            assistant_message("Please confirm the booking and flight number."),
        )
        # The script exercises the route. Check the prompt actually teaches that choice.
        self.assertIn(f'"{cancel}" -> {handoff(triage_agent).tool_name}', prompt)
        self.assertEqual(active, booking_cancellation_agent.name)

    async def test_policy_after_wifi(self):
        policy = "What is the cancellation policy?"
        active, prompt = await self.turn(
            policy,
            function_call("faq_lookup_tool", {"question": policy}, call_id="policy"),
            assistant_message("I don't know the cancellation policy."),
        )
        self.assertIn(f'"{policy}" -> faq_lookup_tool', prompt)
        self.assertEqual(active, faq_agent.name)
