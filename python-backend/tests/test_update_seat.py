import json
from unittest import IsolatedAsyncioTestCase

from agents.tool_context import ToolContext

from airline.context import AirlineAgentChatContext, AirlineAgentContext
from airline.tools import update_seat


class UpdateSeatTests(IsolatedAsyncioTestCase):
    async def change_seat(self, state, confirmation, seat):
        args = json.dumps({"confirmation_number": confirmation, "new_seat": seat})
        context = ToolContext(
            context=AirlineAgentChatContext.model_construct(state=state),
            tool_name=update_seat.name,
            tool_call_id="seat-change",
            tool_arguments=args,
        )
        return await update_seat.on_invoke_tool(context, args)

    async def test_changed_then_unchanged_seat(self):
        state = AirlineAgentContext(confirmation_number="IR-D204", seat_number="14C")
        result = await self.change_seat(state, "IR-D204", "12C")
        self.assertIn("from 14C to 12C", result)
        self.assertEqual(state.seat_number, "12C")

        result = await self.change_seat(state, "IR-D204", "12C")
        self.assertIn("already", result)
        self.assertIn("12C", result)

    async def test_unassigned_seat_does_not_use_itinerary_default_as_previous_seat(self):
        state = AirlineAgentContext(confirmation_number="IR-D204")
        result = await self.change_seat(state, "IR-D204", "14C")
        self.assertNotIn("already", result)
        self.assertIn("14C", result)
        self.assertEqual(state.seat_number, "14C")

    async def test_different_confirmation_does_not_report_previous_seat(self):
        state = AirlineAgentContext(confirmation_number="IR-D204", seat_number="14C")
        result = await self.change_seat(state, "LL0EZ6", "12C")
        self.assertNotIn("14C", result)
        self.assertIn("12C", result)
        self.assertIn("LL0EZ6", result)
