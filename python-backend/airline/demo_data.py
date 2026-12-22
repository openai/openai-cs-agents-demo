from __future__ import annotations as _annotations

from copy import deepcopy
from typing import TypedDict

from .context import AirlineAgentContext, Booking


class Itinerary(TypedDict):
    name: str
    passenger_name: str
    confirmation_number: str
    seat_number: str
    baggage_tag: str
    segments: list[dict[str, str]]
    rebook_options: list[dict[str, str]]
    vouchers: dict[str, str]


MOCK_ITINERARIES: dict[str, Itinerary] = {
    "disrupted": {
        "name": "Paris to New York to Austin",
        "passenger_name": "Morgan Lee",
        "confirmation_number": "IR-D204",
        "seat_number": "14C",
        "baggage_tag": "BG20488",
        "segments": [
            {
                "flight_number": "PA441",
                "origin": "Paris (CDG)",
                "destination": "New York (JFK)",
                "departure": "2024-12-09 14:10",
                "arrival": "2024-12-09 17:40",
                "status": "Delayed 5 hours due to weather, expected departure 19:55",
                "gate": "B18",
            },
            {
                "flight_number": "NY802",
                "origin": "New York (JFK)",
                "destination": "Austin (AUS)",
                "departure": "2024-12-09 19:10",
                "arrival": "2024-12-09 22:35",
                "status": "Connection missed because of first leg delay",
                "gate": "C7",
            },
        ],
        "rebook_options": [
            {
                "flight_number": "NY950",
                "origin": "New York (JFK)",
                "destination": "Austin (AUS)",
                "departure": "2024-12-10 09:45",
                "arrival": "2024-12-10 12:30",
                "seat": "2A (front row)",
                "note": "Partner flight secured with auto-reaccommodation for disrupted travelers",
            },
            {
                "flight_number": "NY982",
                "origin": "New York (JFK)",
                "destination": "Austin (AUS)",
                "departure": "2024-12-10 13:20",
                "arrival": "2024-12-10 16:05",
                "seat": "3C",
                "note": "Backup option if the morning flight is full",
            },
        ],
        "vouchers": {
            "hotel": "Overnight hotel covered up to $180 near JFK Terminal 5 partner hotel",
            "meal": "$60 meal credit for the delay",
            "ground": "$40 ground transport credit to the hotel",
        },
    },
    "on_time": {
        "name": "On-time commuter flight",
        "passenger_name": "Taylor Lee",
        "confirmation_number": "LL0EZ6",
        "seat_number": "23A",
        "baggage_tag": "BG55678",
        "segments": [
            {
                "flight_number": "FLT-123",
                "origin": "San Francisco (SFO)",
                "destination": "Los Angeles (LAX)",
                "departure": "2024-12-09 16:10",
                "arrival": "2024-12-09 17:35",
                "status": "On time and operating as scheduled",
                "gate": "A10",
            }
        ],
        "rebook_options": [],
        "vouchers": {},
    },
}


def _booking(ctx: AirlineAgentContext, scenario: str) -> Booking:
    data = MOCK_ITINERARIES[scenario]
    confirmation = data["confirmation_number"]
    current = ctx.booking_for(confirmation)
    if current and current.scenario == scenario and current.itinerary:
        return current
    segments = deepcopy(data["segments"])
    return Booking(
        scenario=scenario,
        passenger_name=data["passenger_name"],
        confirmation_number=confirmation,
        flight_number=segments[0]["flight_number"],
        seat_number=current.seat_number
        if current and not current.scenario
        else data["seat_number"],
        itinerary=segments,
        origin=segments[0]["origin"],
        destination=segments[-1]["destination"],
    )


def apply_itinerary_defaults(ctx: AirlineAgentContext, scenario_key: str | None = None) -> None:
    """Load a demo scenario for trip discovery or rebooking."""
    ctx.activate(_booking(ctx, scenario_key or ctx.scenario or "disrupted"))


def select_booking(
    ctx: AirlineAgentContext, confirmation_number: str, flight_number: str | None
) -> str | None:
    """Validate against booked legs before changing the active trip. Return an error on failure."""
    confirmation = confirmation_number.strip().upper()
    for key, data in MOCK_ITINERARIES.items():
        if data["confirmation_number"] == confirmation:
            booking = _booking(ctx, key)
            break
    else:
        return "No booking found for that confirmation. No change was made."

    flight = flight_number.strip().upper() if flight_number is not None else booking.flight_number
    if not flight or not booking.select_flight(flight):
        return "That flight is not on this booking. No change was made."

    ctx.activate(booking)
    return None


def get_itinerary_for_flight(flight_number: str | None) -> tuple[str, Itinerary] | None:
    """Return (scenario_key, itinerary) if the flight is present in a mock itinerary."""
    if not flight_number:
        return None
    for key, itinerary in MOCK_ITINERARIES.items():
        for segment in itinerary.get("segments", []):
            if segment.get("flight_number", "").lower() == flight_number.lower():
                return key, itinerary
        for segment in itinerary.get("rebook_options", []):
            if segment.get("flight_number", "").lower() == flight_number.lower():
                return key, itinerary
    return None


def active_itinerary(ctx: AirlineAgentContext) -> tuple[str, Itinerary]:
    """Resolve the active itinerary for the current context."""
    if ctx.scenario and ctx.scenario in MOCK_ITINERARIES:
        return ctx.scenario, MOCK_ITINERARIES[ctx.scenario]
    match = get_itinerary_for_flight(ctx.flight_number)
    if match:
        ctx.scenario = match[0]
        return match
    ctx.scenario = "disrupted"
    return ctx.scenario, MOCK_ITINERARIES["disrupted"]
