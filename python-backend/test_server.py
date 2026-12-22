import unittest

from agents import HandoffOutputItem

from airline.agents import (
    booking_cancellation_agent,
    flight_information_agent,
    seat_special_services_agent,
    triage_agent,
)
from server import AirlineServer


class HandoffEventTests(unittest.TestCase):
    def test_completed_handoff_records_one_event_and_switches_agents(self):
        server = AirlineServer()
        for source, target in [
            (triage_agent, seat_special_services_agent),
            (triage_agent, booking_cancellation_agent),
            (flight_information_agent, booking_cancellation_agent),
            (booking_cancellation_agent, seat_special_services_agent),
            (triage_agent, flight_information_agent),
        ]:
            with self.subTest(source=source.name, target=target.name):
                item = HandoffOutputItem(
                    agent=source,
                    source_agent=source,
                    target_agent=target,
                    raw_item={
                        "type": "function_call_output",
                        "call_id": "test",
                        "output": target.name,
                    },
                )

                events, active = server._record_events([item], source.name, "test")

                self.assertEqual(active, target.name)
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(event.type, "handoff")
                self.assertEqual(event.agent, source.name)
                self.assertEqual(event.content, f"{source.name} -> {target.name}")
                self.assertEqual(
                    event.metadata,
                    {"source_agent": source.name, "target_agent": target.name},
                )
