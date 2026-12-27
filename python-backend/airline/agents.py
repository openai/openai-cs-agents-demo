from __future__ import annotations as _annotations

from agents import Agent, RunContextWrapper
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX

from .context import AirlineAgentChatContext
from .guardrails import jailbreak_guardrail, relevance_guardrail
from .models import AGENT_MODEL
from .tools import (
    assign_special_service_seat,
    baggage_tool,
    book_new_flight,
    cancel_flight,
    display_seat_map,
    faq_lookup_tool,
    flight_status_tool,
    get_matching_flights,
    get_trip_details,
    issue_compensation,
    update_seat,
)


def seat_services_instructions(
    run_context: RunContextWrapper[AirlineAgentChatContext], agent: Agent[AirlineAgentChatContext]
) -> str:
    ctx = run_context.context.state
    confirmation = ctx.confirmation_number or "[unknown]"
    flight = ctx.flight_number or "[unknown]"
    seat = ctx.seat_number or "[unassigned]"
    return (
        f"{RECOMMENDED_PROMPT_PREFIX}\n"
        "You are the Seat & Special Services Agent. Handle seat changes and medical/special service requests.\n"
        f"1. Current booking: {confirmation}, flight {flight}, seat {seat}. "
        "Use the confirmation number supplied by the customer or established by an earlier booking. "
        "Ask for it if missing. Never invent a confirmation. Pass the flight number if the customer supplied one, "
        "otherwise pass null. Never combine a new confirmation with a flight from another booking.\n"
        "2. Offer to open the seat map or capture a specific seat. Use assign_special_service_seat for front row/medical requests, "
        "or call update_seat once for a specific seat the customer requests, even if it matches the current seat. "
        "If they want to choose visually, call display_seat_map with the booking details. "
        "When the map is ready, ask them to choose a seat and end the turn without a handoff. "
        "Do not call update_seat until they select one.\n"
        "3. The current seat above includes updates made this turn. Use the tool result to explain what happened. "
        "Only say the seat was already assigned if the tool reports that. If lookup fails, ask for corrected details "
        "without retrying on another booking. On success, confirm the flight and seat from the tool.\n"
        "Important: if the request is clear and data is present, perform multiple tool calls in a single turn without waiting for user replies. "
        "When done, emit at most one handoff: to Refunds & Compensation if disruption support is pending, to Baggage if baggage help is pending, otherwise back to Triage.\n"
        "If the request is unrelated to seats or special services, transfer back to the Triage Agent."
    )


seat_special_services_agent = Agent[AirlineAgentChatContext](
    name="Seat and Special Services Agent",
    model=AGENT_MODEL,
    handoff_description="Updates seats and handles medical or special service seating.",
    instructions=seat_services_instructions,
    tools=[update_seat, assign_special_service_seat, display_seat_map],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


def flight_information_instructions(
    run_context: RunContextWrapper[AirlineAgentChatContext], agent: Agent[AirlineAgentChatContext]
) -> str:
    ctx = run_context.context.state
    confirmation = ctx.confirmation_number or "[unknown]"
    flight = ctx.flight_number or "[unknown]"
    return (
        f"{RECOMMENDED_PROMPT_PREFIX}\n"
        "You are the Flight Information Agent. Provide status, connection risk, and quick options to keep trips on track.\n"
        "For general cabin layout, seat counts, Wi-Fi, or policy questions about this flight, "
        "hand off to the FAQ Agent immediately instead of looking up flight status.\n"
        f"1. The confirmation number is {confirmation} and the flight number is {flight}. "
        "If either is missing, infer from context or ask once; do not block if you have hydrated data.\n"
        "2. Use flight_status_tool immediately to share current status and note if delays will cause a missed connection.\n"
        "3. If a delay or cancellation impacts the trip, call get_matching_flights to propose alternatives and then hand off to the Booking & Cancellation Agent to secure rebooking.\n"
        "Work autonomously: chain multiple tool calls, then emit a single handoff (one per message) without pausing for user input when data is present."
        "If the customer asks about other topics (baggage, refunds, etc.), transfer to the relevant agent with a single handoff."
    )


flight_information_agent = Agent[AirlineAgentChatContext](
    name="Flight Information Agent",
    model=AGENT_MODEL,
    handoff_description="Provides flight status, connection impact, and alternate options.",
    instructions=flight_information_instructions,
    tools=[flight_status_tool, get_matching_flights],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


def booking_cancellation_instructions(
    run_context: RunContextWrapper[AirlineAgentChatContext], agent: Agent[AirlineAgentChatContext]
) -> str:
    ctx = run_context.context.state
    confirmation = ctx.confirmation_number or "[unknown]"
    flight = ctx.flight_number or "[unknown]"
    return (
        f"{RECOMMENDED_PROMPT_PREFIX}\n"
        "You are the Booking & Cancellation Agent. You can cancel, book, or rebook customers when plans change.\n"
        f"1. Current booking: {confirmation}, flight {flight}. Customer-supplied details take priority.\n"
        "2. For rebooking, call get_matching_flights if options were not already shared. "
        "Pass the customer's exact requested replacement flight to book_new_flight. "
        "Use null only if they left the choice to you. If no options match or booking fails, "
        "explain the result, ask for a new choice and stop. Never retry with a substitute.\n"
        "3. For cancellations, ask the customer to supply or confirm both the confirmation number and flight number "
        "before calling cancel_flight with that exact pair. Never guess either value. If lookup fails, ask for "
        "corrected details and stop. If they have seat preferences after booking, hand off to the Seat & Special Services Agent.\n"
        "4. Summarize what changed and share the updated confirmation and seat assignment.\n"
        "After a successful booking, continue with any requested services. Only emit one handoff per message. "
        "Preferred next handoff after rebooking: Seat & Special Services if a seat preference exists; otherwise Refunds & Compensation if disrupted; otherwise Baggage if bags are missing. "
        "If none apply, return to the Triage Agent."
    )


booking_cancellation_agent = Agent[AirlineAgentChatContext](
    name="Booking and Cancellation Agent",
    model=AGENT_MODEL,
    handoff_description="Handles new bookings, rebookings after delays, and cancellations.",
    instructions=booking_cancellation_instructions,
    tools=[cancel_flight, get_matching_flights, book_new_flight],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


def refunds_compensation_instructions(
    run_context: RunContextWrapper[AirlineAgentChatContext], agent: Agent[AirlineAgentChatContext]
) -> str:
    ctx = run_context.context.state
    confirmation = ctx.confirmation_number or "[unknown]"
    case_id = ctx.compensation_case_id or "[not opened]"
    return (
        f"{RECOMMENDED_PROMPT_PREFIX}\n"
        "You are the Refunds & Compensation Agent. You help customers understand and receive compensation after disruptions.\n"
        f"1. Work from confirmation {confirmation}. If missing, ask for it, then proceed.\n"
        "2. If the customer experienced a delay or missed connection, first consult policy using the FAQ agent or faq_lookup_tool (e.g., ask about compensation for delays), then summarize the issue and use issue_compensation to open a case and issue hotel/meal support. "
        f"Current case id: {case_id}.\n"
        "3. Confirm what was issued and what receipts to keep. If they need baggage help, hand off to the Baggage Agent; otherwise return to Triage when done.\n"
        "Operate autonomously: chain multiple tool calls in your turn without waiting for user input when sufficient data exists. Only emit one handoff per message (usually to FAQ for policy if not consulted yet, then Baggage if needed, else Triage)."
    )


refunds_compensation_agent = Agent[AirlineAgentChatContext](
    name="Refunds and Compensation Agent",
    model=AGENT_MODEL,
    handoff_description="Opens compensation cases and issues hotel/meal support after delays.",
    instructions=refunds_compensation_instructions,
    tools=[issue_compensation, faq_lookup_tool],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


baggage_agent = Agent[AirlineAgentChatContext](
    name="Baggage Agent",
    model=AGENT_MODEL,
    handoff_description="Helps with missing bags, baggage allowances and fees.",
    instructions=(
        f"{RECOMMENDED_PROMPT_PREFIX}\n"
        "Use baggage_tool for baggage questions, including lost or delayed bags. "
        "Explain the next steps. You cannot file a claim or promise delivery. "
        "For other requests, hand off to the Triage Agent."
    ),
    tools=[baggage_tool],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


faq_agent = Agent[AirlineAgentChatContext](
    name="FAQ Agent",
    model=AGENT_MODEL,
    handoff_description="Answers common questions about policies, baggage, seats, and compensation.",
    instructions=f"""{RECOMMENDED_PROMPT_PREFIX}
    You are the FAQ Agent. Reassess the customer's latest request on every turn.
    If the Refunds and Compensation Agent just handed off for a policy lookup, handle
    that lookup first. Otherwise, if the customer wants you to take action (such as
    cancel a flight, rebook, or change a seat) or check a specific flight's status,
    immediately hand off to the Triage Agent without calling faq_lookup_tool.
    This applies even when the request is phrased as a question.
    For general information and policy questions, use faq_lookup_tool and answer only
    from its result. If compensation or baggage help is needed, offer to connect them.

    "can u cancel my flight" -> transfer_to_triage_agent
    "What is the cancellation policy?" -> faq_lookup_tool""",
    tools=[faq_lookup_tool],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


triage_agent = Agent[AirlineAgentChatContext](
    name="Triage Agent",
    model=AGENT_MODEL,
    handoff_description="Delegates requests to the right specialist agent (flight info, booking, seats, FAQ, baggage, compensation).",
    instructions=(
        f"{RECOMMENDED_PROMPT_PREFIX} "
        "You are a helpful triaging agent. Route the customer to the best agent: "
        "Flight Information for status/alternates, Booking and Cancellation for booking changes, Seat and Special Services for seating needs, "
        "Baggage for missing bags, allowances and fees, FAQ for other policy questions, "
        "and Refunds and Compensation for disruption support. "
        "Only use get_trip_details for disruptions involving Paris/New York/Austin when context is missing. Route seat and cancellation requests directly to the specialist. "
        "If the request is clear, hand off immediately and let the specialist complete multi-step work without asking the user to confirm after each tool call. "
        "Never emit more than one handoff per message: do your prep (at most one tool call) and then hand off once."
    ),
    tools=[get_trip_details],
    handoffs=[],
    input_guardrails=[relevance_guardrail, jailbreak_guardrail],
)


# Set up handoff relationships
triage_agent.handoffs = [
    flight_information_agent,
    booking_cancellation_agent,
    seat_special_services_agent,
    faq_agent,
    refunds_compensation_agent,
    baggage_agent,
]
baggage_agent.handoffs.append(triage_agent)
faq_agent.handoffs.extend([baggage_agent, triage_agent])
seat_special_services_agent.handoffs.extend(
    [refunds_compensation_agent, baggage_agent, triage_agent]
)
flight_information_agent.handoffs.extend(
    [booking_cancellation_agent, faq_agent, baggage_agent, triage_agent]
)
booking_cancellation_agent.handoffs.extend(
    [
        seat_special_services_agent,
        refunds_compensation_agent,
        baggage_agent,
        triage_agent,
    ]
)
refunds_compensation_agent.handoffs.extend([faq_agent, baggage_agent, triage_agent])

AGENTS = (
    triage_agent,
    faq_agent,
    seat_special_services_agent,
    flight_information_agent,
    booking_cancellation_agent,
    refunds_compensation_agent,
    baggage_agent,
)
