from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from agents import (
    HandoffOutputItem,
    InputGuardrailResult,
    InputGuardrailTripwireTriggered,
    ItemHelpers,
    MessageOutputItem,
    Runner,
    RunResultStreaming,
    ToolCallItem,
    ToolCallOutputItem,
)
from agents.exceptions import AgentsException, MaxTurnsExceeded
from chatkit.agents import stream_agent_response
from chatkit.server import ChatKitServer
from chatkit.types import (
    Action,
    AssistantMessageContent,
    AssistantMessageItem,
    ClientEffectEvent,
    ProgressUpdateEvent,
    ThreadItemDoneEvent,
    ThreadMetadata,
    ThreadStreamEvent,
    UserMessageItem,
    WidgetItem,
)
from pydantic import BaseModel

from airline.agents import (
    booking_cancellation_agent,
    faq_agent,
    flight_information_agent,
    refunds_compensation_agent,
    seat_special_services_agent,
    triage_agent,
)
from airline.context import (
    AirlineAgentChatContext,
    AirlineAgentContext,
    create_initial_context,
    public_context,
)
from memory_store import MemoryStore

logger = logging.getLogger(__name__)


class AgentEvent(BaseModel):
    id: str
    type: str
    agent: str
    content: str
    metadata: dict[str, Any] | None = None
    timestamp: float | None = None


class GuardrailCheck(BaseModel):
    id: str
    name: str
    input: str
    reasoning: str
    passed: bool
    timestamp: float


def _get_agent_by_name(name: str):
    """Return the agent object by name."""
    agents = {
        triage_agent.name: triage_agent,
        faq_agent.name: faq_agent,
        seat_special_services_agent.name: seat_special_services_agent,
        flight_information_agent.name: flight_information_agent,
        booking_cancellation_agent.name: booking_cancellation_agent,
        refunds_compensation_agent.name: refunds_compensation_agent,
    }
    return agents.get(name, triage_agent)


def _get_guardrail_name(g) -> str:
    """Extract a friendly guardrail name."""
    name_attr = getattr(g, "name", None)
    if isinstance(name_attr, str) and name_attr:
        return name_attr
    guard_fn = getattr(g, "guardrail_function", None)
    if guard_fn is not None and hasattr(guard_fn, "__name__"):
        return guard_fn.__name__.replace("_", " ").title()
    fn_name = getattr(g, "__name__", None)
    if isinstance(fn_name, str) and fn_name:
        return fn_name.replace("_", " ").title()
    return str(g)


def _build_agents_list() -> list[dict[str, Any]]:
    """Build a list of all available agents and their metadata."""

    def make_agent_dict(agent):
        return {
            "name": agent.name,
            "description": getattr(agent, "handoff_description", ""),
            "handoffs": [
                getattr(h, "agent_name", getattr(h, "name", ""))
                for h in getattr(agent, "handoffs", [])
            ],
            "tools": [
                getattr(t, "name", getattr(t, "__name__", "")) for t in getattr(agent, "tools", [])
            ],
            "input_guardrails": [
                _get_guardrail_name(g) for g in getattr(agent, "input_guardrails", [])
            ],
        }

    return [
        make_agent_dict(triage_agent),
        make_agent_dict(faq_agent),
        make_agent_dict(seat_special_services_agent),
        make_agent_dict(flight_information_agent),
        make_agent_dict(booking_cancellation_agent),
        make_agent_dict(refunds_compensation_agent),
    ]


def _user_message_to_text(message: UserMessageItem) -> str:
    parts: list[str] = []
    for part in message.content:
        text = getattr(part, "text", "")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _parse_tool_args(raw_args: Any) -> Any:
    if isinstance(raw_args, str):
        try:
            return json.loads(raw_args)
        except (ValueError, RecursionError):
            return raw_args
    return raw_args


@dataclass
class ConversationState:
    input_items: list[Any] = field(default_factory=list)
    context: AirlineAgentContext = field(default_factory=create_initial_context)
    current_agent_name: str = triage_agent.name
    events: list[AgentEvent] = field(default_factory=list)
    guardrails: list[GuardrailCheck] = field(default_factory=list)


async def _agent_events(
    context: AirlineAgentChatContext, result: RunResultStreaming
) -> AsyncGenerator[ThreadStreamEvent]:
    """Let ChatKit finish consuming the SDK stream even when the client disconnects."""
    events: asyncio.Queue[ThreadStreamEvent | None] = asyncio.Queue(maxsize=1)
    stopping = False

    # ChatKit 1.6 merges two async iterators, but if the SDK raises out of
    # stream_events it leaves the context reader running. Finish both readers
    # normally, then propagate the original error to respond for UI cleanup.
    failure: Exception | None = None

    async def stream_events():
        nonlocal failure
        try:
            async for item in result.stream_events():
                yield item
        except Exception as exc:  # noqa: BLE001 - re-raised after the converter drains
            failure = exc

    async def forward() -> None:
        source = cast(RunResultStreaming, SimpleNamespace(stream_events=stream_events))
        try:
            async for event in stream_agent_response(context, source):
                if not stopping:
                    await events.put(event)
        except BaseException:
            result.cancel()
            raise
        finally:
            if not stopping:
                await events.put(None)

    task = asyncio.create_task(forward())
    try:
        while (event := await events.get()) is not None:
            yield event
    finally:
        stopping = True
        if not task.done():
            result.cancel()
            if not events.empty():
                events.get_nowait()  # release a blocked producer
        await asyncio.shield(task)
    if failure is not None:
        raise failure


class AirlineServer(ChatKitServer[dict[str, Any]]):
    store: MemoryStore

    def __init__(self) -> None:
        self.store = MemoryStore()
        super().__init__(self.store)
        self._state: dict[str, ConversationState] = {}
        self._listeners: dict[str, list[asyncio.Queue]] = {}
        self._last_event_index: dict[str, int] = {}

    def _state_for_thread(self, thread_id: str) -> ConversationState:
        if thread_id not in self._state:
            self._state[thread_id] = ConversationState()
        return self._state[thread_id]

    async def _ensure_thread(
        self, thread_id: str | None, context: dict[str, Any]
    ) -> ThreadMetadata:
        if thread_id is not None:
            return await self.store.load_thread(thread_id, context)
        new_thread = ThreadMetadata(
            id=self.store.generate_thread_id(context), created_at=datetime.now()
        )
        await self.store.save_thread(new_thread, context)
        self._state_for_thread(new_thread.id)
        return new_thread

    async def ensure_thread(self, thread_id: str | None, context: dict[str, Any]) -> ThreadMetadata:
        """Public wrapper to ensure a thread exists."""
        return await self._ensure_thread(thread_id, context)

    def forget_thread(self, thread_id: str) -> None:
        """Drop runner data when ChatKit deletes a thread without active listeners."""
        self._state.pop(thread_id, None)
        self._last_event_index.pop(thread_id, None)

    def _record_guardrails(
        self,
        input_text: str,
        guardrail_results: list[InputGuardrailResult],
    ) -> list[GuardrailCheck]:
        # A tripwire can cancel a pending sibling. Only report completed checks.
        timestamp = time.time() * 1000
        return [
            GuardrailCheck(
                id=uuid4().hex,
                name=result.guardrail.get_name(),
                input=input_text,
                reasoning=getattr(result.output.output_info, "reasoning", ""),
                passed=not result.output.tripwire_triggered,
                timestamp=timestamp,
            )
            for result in guardrail_results
        ]

    @staticmethod
    def _truncate(val: Any, limit: int = 200) -> Any:
        if isinstance(val, str) and len(val) > limit:
            return val[:limit] + "…"
        return val

    async def _broadcast_delta(
        self, thread: ThreadMetadata, delta_events: list[AgentEvent]
    ) -> None:
        """Send a delta-only payload (used for transient progress updates)."""
        listeners = self._listeners.get(thread.id, [])
        if not listeners:
            return
        payload = json.dumps({"events_delta": [e.model_dump() for e in delta_events]}, default=str)
        for q in list(listeners):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _record_events(
        self,
        run_items: list[Any],
        current_agent_name: str,
        thread_id: str,
    ) -> tuple[list[AgentEvent], str]:
        events: list[AgentEvent] = []
        active_agent = current_agent_name
        for item in run_items:
            now_ms = time.time() * 1000
            if isinstance(item, MessageOutputItem):
                text = self._truncate(ItemHelpers.text_message_output(item))
                events.append(
                    AgentEvent(
                        id=uuid4().hex,
                        type="message",
                        agent=item.agent.name,
                        content=text,
                        timestamp=now_ms,
                    )
                )
            elif isinstance(item, HandoffOutputItem):
                source = item.source_agent.name
                target = item.target_agent.name
                events.append(
                    AgentEvent(
                        id=uuid4().hex,
                        type="handoff",
                        agent=source,
                        content=f"{source} -> {target}",
                        metadata={"source_agent": source, "target_agent": target},
                        timestamp=now_ms,
                    )
                )
                active_agent = target
            elif isinstance(item, ToolCallItem):
                tool_name = getattr(item.raw_item, "name", None)
                raw_args = getattr(item.raw_item, "arguments", None)
                ev = AgentEvent(
                    id=uuid4().hex,
                    type="tool_call",
                    agent=item.agent.name,
                    content=self._truncate(tool_name or ""),
                    metadata={"tool_args": self._truncate(_parse_tool_args(raw_args))},
                    timestamp=now_ms,
                )
                events.append(ev)
            elif isinstance(item, ToolCallOutputItem):
                ev = AgentEvent(
                    id=uuid4().hex,
                    type="tool_output",
                    agent=item.agent.name,
                    content=self._truncate(str(item.output)),
                    metadata={"tool_result": self._truncate(item.output)},
                    timestamp=now_ms,
                )
                events.append(ev)

        return events, active_agent

    async def respond(
        self,
        thread: ThreadMetadata,
        input_user_message: UserMessageItem | None,
        context: dict[str, Any],
    ) -> AsyncIterator[ThreadStreamEvent]:
        # There are no client tool results to resume in this demo. Never replay a past turn.
        if input_user_message is None:
            return
        state = self._state_for_thread(thread.id)
        user_text = _user_message_to_text(input_user_message)
        # Only commit accepted turns to model history. ChatKit keeps the visible transcript.
        input_items = state.input_items.copy()
        input_items.append({"content": user_text, "role": "user"})

        previous_context = public_context(state.context)
        chat_context = AirlineAgentChatContext(
            thread=thread,
            store=self.store,
            request_context=context,
            state=state.context,
        )
        streamed_items_seen = 0

        # Tell the client which thread to bind runner updates to before streaming starts.
        yield ClientEffectEvent(
            name="runner_bind_thread", data={"thread_id": thread.id, "ts": time.time()}
        )

        result = Runner.run_streamed(
            _get_agent_by_name(state.current_agent_name),
            input_items,
            context=chat_context,
        )
        # Only the starting agent runs input checks. A handoff can change current_agent.
        required_checks = result.current_agent.input_guardrails
        try:
            stream = _agent_events(chat_context, result)
            context["agent_stream"] = stream
            async for event in stream:
                if (
                    isinstance(event, ProgressUpdateEvent)
                    or getattr(event, "type", "") == "progress_update_event"
                ):
                    # Ignore progress updates for the Runner panel; ChatKit will handle them separately.
                    continue
                # If this is a run-item event, convert and broadcast immediately.
                if hasattr(event, "item"):
                    try:
                        run_item = event.item
                        new_events, active_agent = self._record_events(
                            [run_item], state.current_agent_name, thread.id
                        )
                        if new_events:
                            state.events.extend(new_events)
                            state.current_agent_name = active_agent
                            await self._broadcast_state(thread, context)
                            yield ClientEffectEvent(
                                name="runner_state_update",
                                data={"thread_id": thread.id, "ts": time.time()},
                            )
                            yield ClientEffectEvent(
                                name="runner_event_delta",
                                data={
                                    "thread_id": thread.id,
                                    "ts": time.time(),
                                    "events": [e.model_dump() for e in new_events],
                                },
                            )
                    except Exception:
                        logger.exception("Failed to send a runner update")
                yield event
                new_items = result.new_items[streamed_items_seen:]
                if new_items:
                    new_events, active_agent = self._record_events(
                        new_items, state.current_agent_name, thread.id
                    )
                    state.events.extend(new_events)
                    state.current_agent_name = active_agent
                    streamed_items_seen += len(new_items)
                    await self._broadcast_state(thread, context)
                    yield ClientEffectEvent(
                        name="runner_state_update",
                        data={"thread_id": thread.id, "ts": time.time()},
                    )
                    yield ClientEffectEvent(
                        name="runner_event_delta",
                        data={
                            "thread_id": thread.id,
                            "ts": time.time(),
                            "events": [e.model_dump() for e in new_events],
                        },
                    )
        except MaxTurnsExceeded:
            await self._broadcast_state(thread, context)
        except InputGuardrailTripwireTriggered:
            state.guardrails = self._record_guardrails(user_text, result.input_guardrail_results)
            await self._broadcast_state(thread, context)
            yield ClientEffectEvent(
                name="runner_state_update",
                data={"thread_id": thread.id, "ts": time.time()},
            )
            refusal = "Sorry, I can only answer questions related to airline travel."
            yield ThreadItemDoneEvent(
                item=AssistantMessageItem(
                    id=self.store.generate_item_id("message", thread, context),
                    thread_id=thread.id,
                    created_at=datetime.now(),
                    content=[AssistantMessageContent(text=refusal)],
                )
            )
            return
        # A nested classifier can exhaust its turns or be cancelled without a tripwire.
        # Never carry unchecked input into a later, approved turn.
        passed_checks = [
            r.guardrail for r in result.input_guardrail_results if not r.output.tripwire_triggered
        ]
        if any(check not in passed_checks for check in required_checks):
            raise AgentsException("Input checks did not complete.")
        state.input_items = result.to_input_list()
        remaining_items = result.new_items[streamed_items_seen:]
        new_events, active_agent = self._record_events(
            remaining_items, state.current_agent_name, thread.id
        )
        state.events.extend(new_events)
        try:
            state.current_agent_name = result.last_agent.name
        except AgentsException:
            state.current_agent_name = active_agent
        state.guardrails = self._record_guardrails(user_text, result.input_guardrail_results)

        new_context = public_context(state.context)
        changes = {
            k: new_context[k] for k in new_context if previous_context.get(k) != new_context[k]
        }
        if changes:
            state.events.append(
                AgentEvent(
                    id=uuid4().hex,
                    type="context_update",
                    agent=state.current_agent_name,
                    content="",
                    metadata={"changes": changes},
                    timestamp=time.time() * 1000,
                )
            )
        await self._broadcast_state(thread, context)
        yield ClientEffectEvent(
            name="runner_state_update",
            data={"thread_id": thread.id, "ts": time.time()},
        )
        if new_events:
            yield ClientEffectEvent(
                name="runner_event_delta",
                data={
                    "thread_id": thread.id,
                    "ts": time.time(),
                    "events": [e.model_dump() for e in new_events],
                },
            )

    async def action(
        self,
        thread: ThreadMetadata,
        action: Action[str, Any],
        sender: WidgetItem | None,
        context: dict[str, Any],
    ) -> AsyncIterator[ThreadStreamEvent]:
        # No client-handled actions in this demo.
        if False:
            yield

    async def snapshot(self, thread_id: str | None, context: dict[str, Any]) -> dict[str, Any]:
        thread = await self._ensure_thread(thread_id, context)
        state = self._state_for_thread(thread.id)
        return {
            "thread_id": thread.id,
            "current_agent": state.current_agent_name,
            "context": public_context(state.context),
            "agents": _build_agents_list(),
            "events": [e.model_dump() for e in state.events],
            "guardrails": [g.model_dump() for g in state.guardrails],
        }

    # -- Streaming state updates to UI listeners ---------------------------------
    def has_listeners(self, thread_id: str) -> bool:
        return bool(self._listeners.get(thread_id))

    def _register_listener(self, thread_id: str) -> asyncio.Queue:
        # The endpoint sends the initial snapshot. Only retain the latest update.
        q: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._listeners.setdefault(thread_id, []).append(q)
        return q

    def register_listener(self, thread_id: str) -> asyncio.Queue:
        """Public wrapper for listener registration."""
        return self._register_listener(thread_id)

    def _unregister_listener(self, thread_id: str, queue: asyncio.Queue) -> None:
        listeners = self._listeners.get(thread_id, [])
        if queue in listeners:
            listeners.remove(queue)
        if not listeners and thread_id in self._listeners:
            self._listeners.pop(thread_id, None)

    def unregister_listener(self, thread_id: str, queue: asyncio.Queue) -> None:
        """Public wrapper for listener cleanup."""
        self._unregister_listener(thread_id, queue)

    async def _broadcast_state(self, thread: ThreadMetadata, context: dict[str, Any]) -> None:
        listeners = self._listeners.get(thread.id, [])
        if not listeners:
            return
        snap = await self.snapshot(thread.id, context)
        # Compute delta of new events since last broadcast to reduce payloads
        last_idx = self._last_event_index.get(thread.id, 0)
        total_events = len(snap.get("events", []))
        delta = (
            snap.get("events", [])[last_idx:]
            if total_events >= last_idx
            else snap.get("events", [])
        )
        self._last_event_index[thread.id] = total_events
        payload_obj = {
            **snap,
            "events_delta": delta,
        }
        payload = json.dumps(payload_obj, default=str)
        for q in list(listeners):
            if q.full():
                q.get_nowait()
            q.put_nowait(payload)
