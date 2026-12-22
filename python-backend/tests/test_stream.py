"""Exercise the real ChatKit converter with a deterministic Agents stream."""

import asyncio
import json
import time
from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agents import (
    GuardrailFunctionOutput,
    HandoffOutputItem,
    InputGuardrailResult,
    InputGuardrailTripwireTriggered,
    RawResponsesStreamEvent,
    RunItemStreamEvent,
    ToolCallItem,
    ToolCallOutputItem,
)
from agents.exceptions import MaxTurnsExceeded
from chatkit.types import (
    ErrorEvent,
    InferenceOptions,
    ProgressUpdateEvent,
    ThreadItemDoneEvent,
    UserMessageItem,
    UserMessageTextContent,
)
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputItemAddedEvent,
    ResponseOutputMessage,
)

from airline.agents import flight_information_agent, triage_agent
from main import Session, chatkit_state_stream, subscribe
from server import AirlineServer


def flight_call(call_id="call", arguments="{}"):
    return (
        "tool_called",
        ToolCallItem(
            agent=flight_information_agent,
            raw_item=ResponseFunctionToolCall(
                id="fc_test",
                call_id=call_id,
                name="flight_status_tool",
                arguments=arguments,
                type="function_call",
            ),
        ),
    )


class DemoRun:
    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()
        self.cancelled = False
        self.error = None
        self.input_guardrail_results = []
        self.steps = []
        self.last_agent = flight_information_agent
        self.final_output = "On time."
        self.partial = False

    def start(self, agent, inputs, *, context, max_turns):
        self.current_agent = agent
        self.input_guardrail_results = [
            InputGuardrailResult(
                guardrail=guardrail,
                output=GuardrailFunctionOutput(output_info=None, tripwire_triggered=False),
            )
            for guardrail in agent.input_guardrails
        ]
        self.inputs = inputs
        self.context = context
        return self

    def cancel(self):
        self.cancelled = True
        self.finish.set()

    async def stream_events(self):
        self.context.state.flight_number = "FLT-123"
        self.started.set()
        await self.context.stream(ProgressUpdateEvent(text="Looking up FLT-123"))
        for name, item in self.steps:
            yield RunItemStreamEvent(name=name, item=item)
        await self.finish.wait()
        if self.partial:
            yield RawResponsesStreamEvent(
                data=ResponseOutputItemAddedEvent(
                    output_index=0,
                    sequence_number=1,
                    type="response.output_item.added",
                    item=ResponseOutputMessage(
                        id="partial",
                        role="assistant",
                        type="message",
                        status="in_progress",
                        content=[],
                    ),
                )
            )
        if isinstance(self.error, InputGuardrailTripwireTriggered):
            self.input_guardrail_results = [self.error.guardrail_result]
        if self.error:
            raise self.error

    def to_input_list(self):
        return [*self.inputs, {"role": "assistant", "content": self.final_output}]


class StreamTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = AirlineServer()
        self.thread = await self.server.ensure_thread(None, {})
        self.message = UserMessageItem(
            id="demo",
            created_at=datetime.now(),
            thread_id=self.thread.id,
            content=[UserMessageTextContent(text="Status?")],
            inference_options=InferenceOptions(),
        )
        self.demo = DemoRun()
        self.enterContext(patch("server.Runner.run_streamed", self.demo.start))

    async def collect(self):
        return [event async for event in self.server.respond(self.thread, self.message, {})]

    async def test_progress_plain_text_handoff_and_tools_once(self):
        target = flight_information_agent
        self.demo.steps = [
            (
                "handoff_occured",
                HandoffOutputItem(
                    agent=triage_agent,
                    source_agent=triage_agent,
                    target_agent=target,
                    raw_item={
                        "type": "function_call_output",
                        "call_id": "transfer",
                        "output": target.name,
                    },
                ),
            ),
            flight_call(arguments="not JSON"),
            (
                "tool_output",
                ToolCallOutputItem(
                    agent=target,
                    raw_item={
                        "type": "function_call_output",
                        "call_id": "call",
                        "output": "On time.",
                    },
                    output="On time.",
                ),
            ),
        ]
        events = await self.collect()
        self.assertTrue(any(isinstance(e, ProgressUpdateEvent) for e in events))
        self.assertEqual(
            [e.item.content[0].text for e in events if isinstance(e, ThreadItemDoneEvent)],
            ["On time."],
        )
        snapshot = await self.server.snapshot(self.thread.id, {})
        self.assertEqual(snapshot["current_agent"], "Flight Information Agent")
        names = {a["name"] for a in snapshot["agents"]}
        self.assertTrue(all(set(a["handoffs"]) <= names for a in snapshot["agents"]))
        self.assertEqual(
            [e["type"] for e in snapshot["events"]],
            ["handoff", "tool_call", "tool_output", "context_update"],
        )
        self.assertEqual(snapshot["events"][1]["metadata"]["tool_args"], "not JSON")
        self.assertEqual(snapshot["events"][2]["metadata"]["call_id"], "call")
        self.assertEqual(len((await self.server._state_for_thread(self.thread.id)).input_items), 2)

    async def test_tool_visible_before_next_model_response_and_rolled_back_on_stop(self):
        self.demo.steps = [flight_call("pending")]
        self.demo.finish.clear()
        stream = self.server.respond(self.thread, self.message, {})
        try:
            await anext(stream)  # bind
            async with asyncio.timeout(2):
                async for event in stream:
                    if getattr(event, "name", None) == "runner_state_update":
                        break
            self.assertEqual(
                [e.content for e in (await self.server._state_for_thread(self.thread.id)).events],
                ["flight_status_tool"],
            )
            self.assertFalse(self.demo.finish.is_set())
        finally:
            await stream.aclose()
        self.assertEqual((await self.server._state_for_thread(self.thread.id)).events, [])

    async def test_failure_does_not_replay_inputs_or_leave_pending_tasks(self):
        for error in [
            MaxTurnsExceeded("private"),
            RuntimeError("private"),
            asyncio.CancelledError(),
            None,
        ]:
            with self.subTest(error=error):
                self.demo.error = error
                self.demo.final_output = ""
                self.demo.partial = True
                before = asyncio.all_tasks()
                events = await self.collect()
                self.assertEqual(events[-1].type, "error")
                self.assertFalse(events[-1].allow_retry)
                self.assertNotIn("private", str(events))
                self.assertIn("thread.item.removed", [event.type for event in events])
                self.assertEqual(
                    (await self.server._state_for_thread(self.thread.id)).input_items, []
                )
                self.assertIsNone(
                    (await self.server._state_for_thread(self.thread.id)).context.flight_number
                )
                self.assertEqual(asyncio.all_tasks() - before, set())

    async def test_cancel_mid_run_and_reject_overlapping_turn(self):
        before = asyncio.all_tasks()
        self.demo.finish.clear()
        pending = asyncio.create_task(self.collect())
        await self.demo.started.wait()
        concurrent = await self.collect()
        self.assertIsInstance(concurrent[0], ErrorEvent)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=2)
        self.assertTrue(self.demo.cancelled)
        self.assertFalse(self.thread.id in self.server._responding)
        self.assertEqual((await self.server._state_for_thread(self.thread.id)).input_items, [])
        self.assertIsNone(
            (await self.server._state_for_thread(self.thread.id)).context.flight_number
        )
        self.assertEqual(asyncio.all_tasks() - before, set())
        await self.collect()
        self.assertEqual(self.demo.inputs, [{"content": "Status?", "role": "user"}])

    async def test_close_while_sending_progress_drains_sdk(self):
        self.demo.finish.clear()
        before = asyncio.all_tasks()
        stream = self.server.respond(self.thread, self.message, {})
        await anext(stream)  # bind
        self.assertIsInstance(await anext(stream), ProgressUpdateEvent)
        await asyncio.wait_for(stream.aclose(), timeout=2)
        self.assertTrue(self.demo.cancelled)
        self.assertFalse(self.thread.id in self.server._responding)
        self.assertEqual(asyncio.all_tasks() - before, set())

    async def test_partial_item_completed_by_final_text(self):
        self.demo.partial = True
        events = await self.collect()
        completed = [e.item.id for e in events if isinstance(e, ThreadItemDoneEvent)]
        self.assertEqual(completed, ["partial"])

    async def test_slow_listener_keeps_latest_state_without_stale_replay(self):
        session = Session(time.monotonic() + 60, server=self.server)
        subscription = subscribe(self.thread.id, session)
        queue = await anext(subscription)
        response = await chatkit_state_stream(self.thread.id, session, queue)
        stream = response.body_iterator

        async def read():
            event = await asyncio.wait_for(anext(stream), timeout=2)
            return json.loads(str(event).removeprefix("data: "))

        self.assertEqual((await read())["events"], [])
        await self.collect()
        self.demo.steps = [flight_call("second")]
        await self.collect()
        snapshot = await read()
        self.assertEqual(len(snapshot["events"]), 2)
        self.assertEqual(
            snapshot["events"], (await self.server.snapshot(self.thread.id, {}))["events"]
        )
        self.assertEqual(snapshot["events_delta"], snapshot["events"])
        await stream.aclose()
        await subscription.aclose()
        self.assertFalse(await self.server.store.has_listeners(self.thread.id))
        renewed = subscribe(self.thread.id, session)
        response = await chatkit_state_stream(self.thread.id, session, await anext(renewed))
        stream = response.body_iterator
        self.assertEqual((await read())["events"], snapshot["events"])
        await stream.aclose()
        await renewed.aclose()

    async def test_guardrail_broadcast_includes_only_the_failed_check(self):
        session = Session(time.monotonic() + 60, server=self.server)
        listener = subscribe(self.thread.id, session)
        response = await chatkit_state_stream(self.thread.id, session, await anext(listener))
        stream = response.body_iterator
        await anext(stream)
        self.demo.error = InputGuardrailTripwireTriggered(
            InputGuardrailResult(
                guardrail=triage_agent.input_guardrails[0],
                output=GuardrailFunctionOutput(output_info=None, tripwire_triggered=True),
            )
        )
        before = asyncio.all_tasks()
        events = await self.collect()
        self.assertEqual(events[-2].name, "runner_state_update")
        self.assertIn("airline travel", events[-1].item.content[0].text)
        self.assertEqual((await self.server._state_for_thread(self.thread.id)).input_items, [])
        self.assertIsNone(
            (await self.server._state_for_thread(self.thread.id)).context.flight_number
        )
        snapshot = json.loads(
            (await asyncio.wait_for(anext(stream), timeout=2)).removeprefix("data: ")
        )
        self.assertEqual([g["passed"] for g in snapshot["guardrails"]], [False])
        self.assertEqual(asyncio.all_tasks() - before, set())
        await stream.aclose()
        await listener.aclose()
        self.assertFalse(await self.server.store.has_listeners(self.thread.id))
