import json
from datetime import datetime
from unittest import IsolatedAsyncioTestCase

from agents import RunContextWrapper
from agents.tool_context import ToolContext
from chatkit.types import ThreadMetadata

from airline.agents import on_seat_booking_handoff
from airline.context import AirlineAgentChatContext, create_initial_context
from airline.tools import book_new_flight, update_seat
from memory_store import MemoryStore


class SeatChangeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = AirlineAgentChatContext(
            thread=ThreadMetadata(id="test", created_at=datetime.now()),
            store=MemoryStore(),
            request_context={},
            state=create_initial_context(),
        )

    async def invoke(self, tool, **kwargs):
        args = json.dumps(kwargs)
        context = ToolContext(
            context=self.chat,
            tool_name=tool.name,
            tool_call_id="test",
            tool_arguments=args,
        )
        return await tool.on_invoke_tool(context, args)

    async def test_move_and_repeat_after_handoff(self):
        await on_seat_booking_handoff(RunContextWrapper(context=self.chat))
        moved = await self.invoke(
            update_seat, confirmation_number="IR-D204", new_seat="12C"
        )
        self.assertIn("from 14C to 12C", moved)
        self.assertEqual(self.chat.state.seat_number, "12C")

        repeated = await self.invoke(
            update_seat, confirmation_number="IR-D204", new_seat="12C"
        )
        self.assertIn("already assigned", repeated)
        self.assertIn("12C", repeated)

    async def test_rebooked_seat_label_is_not_part_of_the_seat_code(self):
        await self.invoke(book_new_flight, flight_number="NY950")
        self.assertEqual(self.chat.state.seat_number, "2A (front row)")
        result = await self.invoke(
            update_seat, confirmation_number="IR-D204", new_seat="2A"
        )
        self.assertIn("already assigned", result)
        self.assertEqual(self.chat.state.seat_number, "2A (front row)")

    async def test_applying_defaults_does_not_invent_a_previous_seat(self):
        self.chat.state.confirmation_number = "IR-D204"
        result = await self.invoke(
            update_seat, confirmation_number="IR-D204", new_seat="14C"
        )
        self.assertIn("Assigned seat 14C", result)
        self.assertEqual(self.chat.state.seat_number, "14C")

    async def test_different_confirmation_does_not_inherit_the_previous_seat(self):
        await on_seat_booking_handoff(RunContextWrapper(context=self.chat))
        result = await self.invoke(
            update_seat, confirmation_number="LL0EZ6", new_seat="12C"
        )
        self.assertNotIn("14C", result)
        self.assertIn("Assigned seat 12C", result)
        self.assertEqual(self.chat.state.confirmation_number, "LL0EZ6")

    async def test_case_and_whitespace_do_not_turn_a_repeat_into_a_move(self):
        await on_seat_booking_handoff(RunContextWrapper(context=self.chat))
        result = await self.invoke(
            update_seat, confirmation_number=" ir-d204 ", new_seat=" 14c "
        )
        self.assertIn("already assigned", result)
        self.assertEqual(self.chat.state.seat_number, "14C")

    async def test_blank_input_leaves_booking_untouched(self):
        for confirmation, seat in [(" ", "12C"), ("IR-D204", " ")]:
            result = await self.invoke(
                update_seat, confirmation_number=confirmation, new_seat=seat
            )
            self.assertIn("required", result)
            self.assertEqual(self.chat.state, create_initial_context())
