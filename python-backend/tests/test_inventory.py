import json
from datetime import datetime
from unittest import IsolatedAsyncioTestCase

from agents.tool_context import ToolContext
from chatkit.types import ThreadMetadata

from airline.agents import faq_agent, flight_information_agent
from airline.context import AirlineAgentChatContext, create_initial_context
from airline.demo_data import MOCK_ITINERARIES
from airline.seats import OCCUPIED, SEATS, seat_code
from airline.tools import faq_lookup_tool, flight_status_tool, update_seat
from memory_store import MemoryStore


class InventoryTests(IsolatedAsyncioTestCase):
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
            context=self.chat, tool_name=tool.name, tool_call_id="demo", tool_arguments=args
        )
        return await tool.on_invoke_tool(context, args)

    def test_demo_assignments_and_special_service_seats_are_available(self):
        self.assertEqual(len(SEATS), 136)
        self.assertLess(OCCUPIED, SEATS)
        assigned = {"1A", "2A", "15A"}
        for trip in MOCK_ITINERARIES.values():
            assigned.add(trip["seat_number"])
            assigned.update(seat_code(flight["seat"]) for flight in trip["rebook_options"])
        self.assertLess(assigned, SEATS - OCCUPIED)

    async def test_reject_invalid_or_occupied_seat_before_switching_bookings(self):
        for seat in ("1E", "25A", "14B", "4F", "0C", "15A (front row)"):
            with self.subTest(seat=seat):
                result = await self.invoke(update_seat, confirmation_number="LL0EZ6", new_seat=seat)
                self.assertIn("No change", result)
                self.assertEqual(self.chat.state, create_initial_context())

    async def test_faq_matches_the_map(self):
        self.assertIn(faq_agent, flight_information_agent.handoffs)
        result = await self.invoke(faq_lookup_tool, question="How many seats are on the plane?")
        for fact in ("136 seats", "16 business", "120 economy", "4 and 16", "5-8"):
            self.assertIn(fact, result)
        for wifi in ("Wi-Fi", "wifi", "Wi‑Fi"):
            answer = await self.invoke(faq_lookup_tool, question=f"Is there {wifi} on this plane?")
            self.assertIn("Airline-Wifi", answer)

    async def test_flight_lookup_does_not_invent_a_gate(self):
        result = await self.invoke(flight_status_tool, flight_number="UNKNOWN")
        self.assertIn("No status found", result)
        self.assertNotIn("A10", result)
        self.assertEqual(self.chat.state, create_initial_context())
        known = await self.invoke(flight_status_tool, flight_number=" flt-123 ")
        self.assertIn("Gate: A10", known)
