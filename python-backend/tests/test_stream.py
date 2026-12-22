"""Exercise the real ChatKit converter with a deterministic Agents stream."""

import asyncio
import json
from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agents import (
    GuardrailFunctionOutput,
    HandoffOutputItem,
    InputGuardrailResult,
    InputGuardrailTripwireTriggered,
    RawResponsesStreamEvent,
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
from server import AirlineServer


class DemoRun:
    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()
        self.cancelled = False
        self.error = None
        self.input_guardrail_results = []
        self.new_items = []
        self.last_agent = flight_information_agent
        self.final_output = "On time."
        self.partial = False

    def start(self, agent, inputs, *, context):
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
        self.state = self.server._state_for_thread(self.thread.id)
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
        self.demo.new_items = [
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
            ToolCallItem(
                agent=target,
                raw_item=ResponseFunctionToolCall(
                    call_id="call",
                    name="flight_status_tool",
                    arguments="not JSON",
                    type="function_call",
                ),
            ),
            ToolCallOutputItem(
                agent=target,
                raw_item={"type": "function_call_output", "call_id": "call", "output": "On time."},
                output="On time.",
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
        self.assertEqual(len(self.state.input_items), 2)

    async def test_failure_does_not_replay_inputs_or_leave_pending_tasks(self):
        for error in [MaxTurnsExceeded("private"), RuntimeError("private"), None]:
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
                self.assertEqual(self.state.input_items, [])
                self.assertIsNone(self.state.context.flight_number)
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
        self.assertFalse(self.state.responding)
        self.assertEqual(self.state.input_items, [])
        self.assertIsNone(self.state.context.flight_number)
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
        self.assertFalse(self.state.responding)
        self.assertEqual(asyncio.all_tasks() - before, set())

    async def test_partial_item_completed_by_final_text(self):
        self.demo.partial = True
        events = await self.collect()
        completed = [e.item.id for e in events if isinstance(e, ThreadItemDoneEvent)]
        self.assertEqual(completed, ["partial"])

    async def test_guardrail_broadcast_includes_only_the_failed_check(self):
        listener = self.server.register_listener(self.thread.id)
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
        self.assertEqual(self.state.input_items, [])
        self.assertIsNone(self.state.context.flight_number)
        self.assertEqual(listener.qsize(), 1)
        snapshot = json.loads(listener.get_nowait())
        self.assertEqual([g["passed"] for g in snapshot["guardrails"]], [False])
        self.assertEqual(asyncio.all_tasks() - before, set())
        self.server.unregister_listener(self.thread.id, listener)
        self.assertFalse(self.server._listeners)
