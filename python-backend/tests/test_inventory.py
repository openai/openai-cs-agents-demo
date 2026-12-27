import json
from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agents.tool_context import ToolContext
from chatkit.types import ThreadMetadata

from airline.agents import faq_agent, flight_information_agent
from airline.context import AirlineAgentChatContext, create_initial_context
from airline.demo_data import MOCK_ITINERARIES, apply_itinerary_defaults
from airline.seats import OCCUPIED, SEATS, seat_code
from airline.tools import (
    book_new_flight,
    display_seat_map,
    faq_lookup_tool,
    flight_status_tool,
    get_matching_flights,
    update_seat,
)
from memory_store import MemoryStore


class InventoryTests(IsolatedAsyncioTestCase):
    def new_chat(self):
        return AirlineAgentChatContext(
            thread=ThreadMetadata(id="test", created_at=datetime.now()),
            store=MemoryStore(),
            request_context={},
            state=create_initial_context(),
        )

    def setUp(self):
        self.chat = self.new_chat()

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

    async def test_map_matches_the_active_booking_and_real_seat_tool(self):
        result = await self.invoke(
            display_seat_map, confirmation_number="ll0ez6", flight_number="flt-123"
        )
        self.assertIn("No change", result)
        effect = self.chat.seat_map
        assert effect is not None
        self.assertEqual(effect.name, "display_seat_map")
        data = effect.data
        self.assertEqual(data["thread_id"], self.chat.thread.id)
        self.assertEqual(data["selected"], "23A")
        self.assertEqual(set(data["occupied"]), OCCUPIED)
        self.assertEqual(data["exit_rows"], [4, 16])
        seats = {
            f"{row}{letter}"
            for cabin in data["cabins"]
            for row in cabin["rows"]
            for letter in cabin["letters"]
        }
        self.assertEqual(seats, SEATS)
        change = await self.invoke(
            update_seat,
            confirmation_number=data["confirmation_number"],
            flight_number=data["flight_number"],
            new_seat="15A",
        )
        self.assertIn("Changed seat from 23A to 15A", change)
        self.assertEqual(self.chat.state.seat_number, "15A")

    async def test_no_map_for_invalid_or_unbooked_flight(self):
        for confirmation, flight in [
            ("UNKNOWN", "FLT-123"),
            ("LL0EZ6", "PA441"),
            ("IR-D204", "NY950"),
        ]:
            with self.subTest(confirmation=confirmation, flight=flight):
                result = await self.invoke(
                    display_seat_map, confirmation_number=confirmation, flight_number=flight
                )
                self.assertIn("No change", result)
                self.assertIsNone(self.chat.seat_map)
                self.assertEqual(self.chat.state, create_initial_context())

    async def test_rebooking_respects_route_filters(self):
        self.chat.state.scenario = "disrupted"
        for filters in ({"origin": "JFK", "destination": "SEA"}, {"origin": "LAX"}):
            with self.subTest(filters=filters):
                result = await self.invoke(get_matching_flights, **filters)
                self.assertEqual(result, "No matching flights found for this route.")

        for filters in ({}, {"origin": "jfk", "destination": "Austin"}):
            with self.subTest(filters=filters):
                result = await self.invoke(get_matching_flights, **filters)
                self.assertIn("NY950", result)
                self.assertIn("NY982", result)

    async def test_rebooking_uses_the_requested_flight_or_defaults_when_omitted(self):
        for args, flight, seat in (
            ({"flight_number": "NY982"}, "NY982", "3C"),
            ({"flight_number": "ny982"}, "NY982", "3C"),
            ({"flight_number": " ny982 "}, "NY982", "3C"),
            ({"flight_number": None}, "NY950", "2A (front row)"),
            ({}, "NY950", "2A (front row)"),
        ):
            with self.subTest(args=args):
                self.chat.state = create_initial_context()
                result = await self.invoke(book_new_flight, **args)
                self.assertIn(f"Rebooked to {flight}", result)
                self.assertEqual(self.chat.state.flight_number, flight)
                self.assertEqual(self.chat.state.seat_number, seat)
                self.assertEqual(
                    [leg["flight_number"] for leg in self.chat.state.itinerary or []],
                    ["PA441", flight],
                )

    async def test_unavailable_replacement_leaves_the_booking_unchanged(self):
        for scenario, flight in (
            (None, "NY999"),
            ("disrupted", "NY999"),
            ("disrupted", ""),
            ("disrupted", " "),
            ("on_time", "NY982"),
        ):
            with self.subTest(scenario=scenario, flight=flight):
                self.chat = self.new_chat()
                if scenario:
                    apply_itinerary_defaults(self.chat.state, scenario)
                before = self.chat.state.model_copy(deep=True)
                with patch.object(AirlineAgentChatContext, "stream") as stream:
                    result = await self.invoke(book_new_flight, flight_number=flight)
                stream.assert_not_awaited()
                self.assertIn("not available", result)
                self.assertIn("No change", result)
                self.assertEqual(self.chat.state, before)

    async def test_rebooking_infers_missing_scenario_without_resetting_the_trip(self):
        for args in ({}, {"flight_number": None}, {"flight_number": "NY982"}):
            with self.subTest(args=args):
                self.chat.state = create_initial_context()
                state = self.chat.state
                apply_itinerary_defaults(state, "disrupted")
                state.scenario = None
                state.compensation_case_id = "CMP-1234"
                state.vouchers = ["Hotel"]
                state.special_service_note = "front row"
                state.seat_number = "1A"

                await self.invoke(book_new_flight, **args)

                self.assertEqual(state.scenario, "disrupted")
                self.assertEqual(state.flight_number, args.get("flight_number") or "NY950")
                self.assertEqual(state.compensation_case_id, "CMP-1234")
                self.assertEqual(state.vouchers, ["Hotel"])
                assert state.itinerary
                self.assertEqual(state.itinerary[0]["special_service_note"], "front row")
                self.assertEqual(state.itinerary[0]["seat"], "1A")

    async def test_rebooked_map_marks_the_actual_seat_code(self):
        await self.invoke(book_new_flight, flight_number="NY950")
        await self.invoke(display_seat_map, confirmation_number="IR-D204", flight_number="NY950")
        effect = self.chat.seat_map
        assert effect is not None
        self.assertEqual(effect.data["selected"], "2A")
        self.assertNotIn("2A", effect.data["occupied"])
