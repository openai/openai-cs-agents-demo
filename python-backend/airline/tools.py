from __future__ import annotations as _annotations

import json
import random
import string
from copy import deepcopy

from agents import FunctionTool, ModelBehaviorError, RunContextWrapper, function_tool
from agents.tool_context import ToolContext
from chatkit.types import ClientEffectEvent, ProgressUpdateEvent

from .context import AirlineAgentChatContext
from .demo_data import (
    active_itinerary,
    apply_itinerary_defaults,
    get_itinerary_for_flight,
    select_booking,
)
from .seats import CABINS, EXIT_ROWS, OCCUPIED, SEATS, seat_code, seating_faq


@function_tool(
    name_override="faq_lookup_tool", description_override="Lookup frequently asked questions."
)
async def faq_lookup_tool(question: str) -> str:
    """Lookup answers to frequently asked questions."""
    q = question.lower()
    if "bag" in q or "luggage" in q:
        return _baggage_answer(q)
    if "compensation" in q or "delay" in q or "voucher" in q:
        return (
            "For lengthy delays we provide duty-of-care: hotel and meal vouchers plus ground transport where needed. "
            "If the delay is over 3 hours or causes a missed connection, we also open a compensation case and can offer miles or travel credit. "
            "A Refunds & Compensation agent can submit the case and share the voucher details with you."
        )
    if "wifi" in q.replace("-", "").replace("‑", "").replace(" ", ""):
        return "We have free wifi on the plane, join Airline-Wifi"
    if any(
        term in q for term in ("seat", "exit row", "economy plus", "business class", "capacity")
    ):
        return seating_faq()
    return "I'm sorry, I don't know the answer to that question."


@function_tool(
    name_override="get_trip_details",
    description_override="Infer the disrupted Paris->New York->Austin trip from user text and hydrate context.",
)
async def get_trip_details(
    context: RunContextWrapper[AirlineAgentChatContext], message: str
) -> str:
    """
    If the user mentions Paris, New York, or Austin, hydrate the context with the disrupted mock itinerary.
    Otherwise, hydrate the on-time mock itinerary. Returns the detected flight and confirmation.
    """
    text = message.lower()
    keywords = ["paris", "new york", "austin"]
    scenario_key = "disrupted" if any(k in text for k in keywords) else "on_time"
    apply_itinerary_defaults(context.context.state, scenario_key=scenario_key)
    ctx = context.context.state
    if scenario_key == "disrupted":
        ctx.origin = ctx.origin or "Paris (CDG)"
        ctx.destination = ctx.destination or "Austin (AUS)"
    segments = ctx.itinerary or []
    segment_summaries = []
    for seg in segments:
        segment_summaries.append(
            f"{seg.get('flight_number')} {seg.get('origin')} -> {seg.get('destination')} "
            f"status: {seg.get('status')}"
        )
    summary = "; ".join(segment_summaries) if segment_summaries else "No segment details available"
    return (
        f"Hydrated {scenario_key} itinerary: flight {ctx.flight_number}, confirmation "
        f"{ctx.confirmation_number}, origin {ctx.origin}, destination {ctx.destination}. {summary}"
    )


def _booking_argument_error(
    context: ToolContext[AirlineAgentChatContext], tool: FunctionTool
) -> str | None:
    # Non-strict callers can send conflicting identifiers that the SDK silently drops.
    if not context.tool_arguments:
        return "Missing booking details. No change was made."
    pairs = json.loads(context.tool_arguments, object_pairs_hook=list)
    keys = {key for key, _ in pairs}
    if len(keys) != len(pairs) or keys.difference(tool.params_json_schema["properties"]):
        return "Unexpected or duplicate booking details. No change was made."
    return None


def _select_tool_booking(
    context: ToolContext[AirlineAgentChatContext],
    tool: FunctionTool,
    confirmation_number: str,
    flight_number: str | None,
) -> str | None:
    if error := _booking_argument_error(context, tool):
        return error
    return select_booking(context.context.state, confirmation_number, flight_number)


@function_tool
async def update_seat(
    context: ToolContext[AirlineAgentChatContext],
    confirmation_number: str,
    new_seat: str,
    flight_number: str | None = None,
) -> str:
    """Assign a seat on the named booking. Pass the customer's flight if specified."""
    state = context.context.state
    seat = new_seat.strip().upper()
    if not confirmation_number.strip() or not seat:
        return "A confirmation number and seat are required. No change was made."
    if seat not in SEATS:
        return (
            "That seat is not on this plane. No change was made. Please choose a seat on the map."
        )
    if seat in OCCUPIED:
        return f"Seat {seat} is occupied. No change was made. Please choose an available seat."
    error = _select_tool_booking(context, update_seat, confirmation_number, flight_number)
    if error:
        return error
    previous = state.seat_number
    trip = f"on flight {state.flight_number} for confirmation {state.confirmation_number}"
    if previous and seat_code(previous) == seat:
        return f"Seat {seat} was already assigned {trip}. No change was made."

    state.seat_number = seat
    if previous:
        return f"Changed seat from {previous} to {seat} {trip}."
    return f"Assigned seat {seat} {trip}."


@function_tool(
    name_override="flight_status_tool", description_override="Lookup status for a flight."
)
async def flight_status_tool(
    context: RunContextWrapper[AirlineAgentChatContext], flight_number: str
) -> str:
    """Lookup the status for a flight using mock itineraries."""
    flight_number = flight_number.strip().upper()
    await context.context.stream(
        ProgressUpdateEvent(text=f"Checking status for {flight_number}...")
    )
    ctx_state = context.context.state
    match = get_itinerary_for_flight(flight_number)
    if match:
        scenario_key, itinerary = match
        segments = itinerary.get("segments", [])
        rebook_options = itinerary.get("rebook_options", [])
        segment = next(
            (
                seg
                for seg in segments
                if seg.get("flight_number", "").lower() == flight_number.lower()
            ),
            None,
        )
        if segment:
            # A status inquiry must not replace an existing booking or book an alternate.
            if not ctx_state.confirmation_number:
                select_booking(ctx_state, itinerary["confirmation_number"], flight_number)
            route = f"{segment.get('origin', 'Unknown')} to {segment.get('destination', 'Unknown')}"
            details = [
                f"Flight {flight_number} ({route})",
                f"Status: {segment.get('status', 'On time')}",
            ]
            if segment.get("gate"):
                details.append(f"Gate: {segment['gate']}")
            if segment.get("departure") and segment.get("arrival"):
                details.append(f"Scheduled {segment['departure']} -> {segment['arrival']}")
            if scenario_key == "disrupted" and segment.get("flight_number") == "PA441":
                details.append(
                    "This delay will cause a missed connection to NY802. Reaccommodation is recommended."
                )
            await context.context.stream(
                ProgressUpdateEvent(text=f"Found status for flight {flight_number}")
            )
            return " | ".join(details)
        replacement = next(
            (
                seg
                for seg in rebook_options
                if seg.get("flight_number", "").lower() == flight_number.lower()
            ),
            None,
        )
        if replacement:
            route = f"{replacement.get('origin', 'Unknown')} to {replacement.get('destination', 'Unknown')}"
            seat = replacement.get("seat", "auto-assign")
            await context.context.stream(
                ProgressUpdateEvent(text=f"Found alternate flight {flight_number}")
            )
            return (
                f"Replacement flight {flight_number} ({route}) is available. "
                f"Departure {replacement.get('departure')} arriving {replacement.get('arrival')}. Available seat {seat}."
            )
    await context.context.stream(ProgressUpdateEvent(text=f"Could not find flight {flight_number}"))
    return f"No status found for flight {flight_number}. Please check the flight number."


def _baggage_answer(q: str) -> str:
    if any(word in q for word in ("missing", "lost", "delayed", "didn't arrive")):
        return (
            "File a claim at the airport baggage desk and keep the reference number for tracking."
        )
    if any(word in q for word in ("fee", "overweight", "cost")):
        return "Overweight bag fee is $75."
    return (
        "One carry-on (under 50 pounds, 22 x 14 x 9 inches) and one checked bag "
        "(up to 50 lbs) are included. If a bag is delayed or missing, file a baggage "
        "claim at the airport baggage desk and keep the reference number for tracking."
    )


@function_tool
async def baggage_tool(query: str) -> str:
    """Look up baggage allowances, fees and instructions for missing or delayed bags."""
    return _baggage_answer(query.lower())


@function_tool(
    name_override="get_matching_flights",
    description_override="Find replacement flights when a segment is delayed or cancelled.",
)
async def get_matching_flights(
    context: RunContextWrapper[AirlineAgentChatContext],
    origin: str | None = None,
    destination: str | None = None,
) -> str:
    """Return mock matching flights for a disrupted itinerary."""
    await context.context.stream(ProgressUpdateEvent(text="Scanning for matching flights..."))
    ctx_state = context.context.state
    scenario_key, itinerary = active_itinerary(ctx_state)
    apply_itinerary_defaults(ctx_state, scenario_key=scenario_key)
    options = itinerary.get("rebook_options", [])
    if not options:
        await context.context.stream(
            ProgressUpdateEvent(text="No alternates needed — trip on time")
        )
        return "All flights are operating on time. No alternate flights are needed."
    filtered = [
        opt
        for opt in options
        if (origin is None or origin.lower() in opt.get("origin", "").lower())
        and (destination is None or destination.lower() in opt.get("destination", "").lower())
    ]
    await context.context.stream(
        ProgressUpdateEvent(text=f"Found {len(filtered)} matching flight option(s)")
    )
    if not filtered:
        return "No matching flights found for this route."

    lines = []
    for opt in filtered:
        lines.append(
            f"{opt.get('flight_number')} {opt.get('origin')} -> {opt.get('destination')} "
            f"dep {opt.get('departure')} arr {opt.get('arrival')} | seat {opt.get('seat', 'auto-assign')} | {opt.get('note', '')}"
        )
    if scenario_key == "disrupted":
        lines.append(
            "These options arrive in Austin the next day. Overnight hotel and meals are covered."
        )
    ctx_state.itinerary = ctx_state.itinerary or deepcopy(itinerary.get("segments", []))
    return "Matching flights:\n" + "\n".join(lines)


def _rebooking_error(context: RunContextWrapper[AirlineAgentChatContext], error: Exception) -> str:
    # The SDK can reject malformed arguments before entering book_new_flight.
    if not isinstance(error, ModelBehaviorError):
        raise error
    context.context.rebooking_blocked = True
    return "Invalid rebooking details. No change was made."


@function_tool(
    name_override="book_new_flight",
    description_override="Book the requested flight. Use null only for automatic selection.",
    failure_error_function=_rebooking_error,
)
async def book_new_flight(
    context: ToolContext[AirlineAgentChatContext], flight_number: str | None = None
) -> str:
    """Book a replacement flight using mock inventory and update context."""
    if context.context.rebooking_blocked:
        return "Wait for the customer to choose another flight. No change was made."
    if error := _booking_argument_error(context, book_new_flight):
        context.context.rebooking_blocked = True
        return error

    ctx_state = context.context.state
    # Resolving an itinerary can set the scenario before we validate the requested flight.
    scenario_key, itinerary = active_itinerary(ctx_state.model_copy())
    options = itinerary["rebook_options"]
    if flight_number is None:
        selection = options[0] if options else None
    else:
        requested = flight_number.strip().upper()
        selection = next(
            (opt for opt in options if opt["flight_number"].upper() == requested), None
        )
        if selection is None:
            context.context.rebooking_blocked = True
            return "That flight is not available for rebooking. No change was made."

    await context.context.stream(ProgressUpdateEvent(text="Booking replacement flight..."))
    ctx_state.scenario = scenario_key
    apply_itinerary_defaults(ctx_state, scenario_key=scenario_key)
    if selection is None:
        seat = ctx_state.seat_number or "auto-assign"
        confirmation = ctx_state.confirmation_number or "".join(
            random.choices(string.ascii_uppercase + string.digits, k=6)
        )
        ctx_state.confirmation_number = confirmation
        await context.context.stream(ProgressUpdateEvent(text="Booked placeholder flight"))
        return f"Booked flight TBD with confirmation {confirmation}. Seat assignment: {seat}."
    segments = ctx_state.itinerary or deepcopy(itinerary["segments"])
    updated_itinerary = [
        seg
        for seg in segments
        if not (
            scenario_key == "disrupted"
            and seg.get("origin", "").startswith("New York")
            and seg.get("destination", "").startswith("Austin")
        )
    ]
    updated_itinerary.append(
        {
            "flight_number": selection["flight_number"],
            "origin": selection.get("origin", ""),
            "destination": selection.get("destination", ""),
            "departure": selection.get("departure", ""),
            "arrival": selection.get("arrival", ""),
            "status": "Confirmed replacement flight",
            "gate": "TBD",
            "seat": selection.get("seat") or "auto-assign",
        }
    )
    ctx_state.itinerary = updated_itinerary
    ctx_state.select_flight(selection["flight_number"])
    confirmation = ctx_state.confirmation_number or "".join(
        random.choices(string.ascii_uppercase + string.digits, k=6)
    )
    ctx_state.confirmation_number = confirmation
    await context.context.stream(
        ProgressUpdateEvent(
            text=f"Rebooked to {selection['flight_number']} with seat {ctx_state.seat_number}",
        )
    )
    return (
        f"Rebooked to {selection['flight_number']} from {selection.get('origin')} to {selection.get('destination')}. "
        f"Departure {selection.get('departure')}, arrival {selection.get('arrival')} (next day arrival in Austin). "
        f"Seat assigned: {ctx_state.seat_number}. Confirmation {confirmation}."
    )


@function_tool(
    name_override="assign_special_service_seat",
    description_override="Assign front row or special service seating for medical needs.",
)
async def assign_special_service_seat(
    context: ToolContext[AirlineAgentChatContext],
    confirmation_number: str,
    seat_request: str = "front row for medical needs",
    flight_number: str | None = None,
) -> str:
    """Assign a special service seat and record the request."""
    ctx_state = context.context.state
    error = _select_tool_booking(
        context, assign_special_service_seat, confirmation_number, flight_number
    )
    if error:
        return error
    preferred_seat = "1A" if "front" in seat_request.lower() else "2A"
    ctx_state.seat_number = preferred_seat
    ctx_state.special_service_note = seat_request
    return (
        f"Secured {seat_request} seat {preferred_seat} on flight {ctx_state.flight_number}. "
        f"Confirmation {ctx_state.confirmation_number} noted with special service flag."
    )


@function_tool(
    name_override="issue_compensation",
    description_override="Create a compensation case and issue hotel/meal vouchers.",
)
async def issue_compensation(
    context: RunContextWrapper[AirlineAgentChatContext],
    reason: str = "Delay causing missed connection",
) -> str:
    """Open a compensation case and attach vouchers."""
    await context.context.stream(ProgressUpdateEvent(text="Opening compensation case..."))
    ctx_state = context.context.state
    scenario_key, itinerary = active_itinerary(ctx_state)
    apply_itinerary_defaults(ctx_state, scenario_key=scenario_key)
    case_id = ctx_state.compensation_case_id or f"CMP-{random.randint(1000, 9999)}"
    ctx_state.compensation_case_id = case_id
    voucher_values = list(itinerary.get("vouchers", {}).values())
    if voucher_values:
        ctx_state.vouchers = voucher_values
    else:
        ctx_state.vouchers = ctx_state.vouchers or []
    vouchers_text = (
        "; ".join(ctx_state.vouchers)
        if ctx_state.vouchers
        else "Documented compensation with no vouchers required."
    )
    await context.context.stream(ProgressUpdateEvent(text=f"Issued vouchers for case {case_id}"))
    return (
        f"Opened compensation case {case_id} for: {reason}. "
        f"Issued: {vouchers_text}. Keep receipts for any hotel or meal costs and attach them to this case."
    )


@function_tool(
    name_override="display_seat_map",
    description_override="Display an interactive seat map to the customer so they can choose a new seat.",
)
async def display_seat_map(
    context: ToolContext[AirlineAgentChatContext],
    confirmation_number: str,
    flight_number: str | None = None,
) -> str:
    """Open the map for a validated booking. A selection is a separate user request."""
    chat = context.context
    chat.seat_map = None
    error = _select_tool_booking(context, display_seat_map, confirmation_number, flight_number)
    if error:
        return error
    state = chat.state
    chat.seat_map = ClientEffectEvent(
        name="display_seat_map",
        data={
            "thread_id": chat.thread.id,
            "confirmation_number": state.confirmation_number,
            "flight_number": state.flight_number,
            "selected": seat_code(state.seat_number) if state.seat_number else None,
            "cabins": CABINS,
            "occupied": sorted(OCCUPIED),
            "exit_rows": EXIT_ROWS,
        },
    )
    return f"Seat map ready for {state.flight_number}. Ask the customer to select a seat. No change was made."


@function_tool
async def cancel_flight(
    context: ToolContext[AirlineAgentChatContext],
    confirmation_number: str,
    flight_number: str,
) -> str:
    """Cancel the flight and confirmation explicitly confirmed by the customer."""
    state = context.context.state
    error = _select_tool_booking(context, cancel_flight, confirmation_number, flight_number)
    if error:
        return error
    return f"Flight {state.flight_number} successfully cancelled for confirmation {state.confirmation_number}"
