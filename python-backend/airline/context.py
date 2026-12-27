from __future__ import annotations as _annotations

from chatkit.agents import AgentContext
from chatkit.types import ClientEffectEvent
from pydantic import BaseModel, PrivateAttr


class Booking(BaseModel):
    """The passenger and trip details for one confirmation."""

    passenger_name: str | None = None
    confirmation_number: str | None = None
    seat_number: str | None = None
    flight_number: str | None = None
    account_number: str | None = None  # Account number associated with the customer
    itinerary: list[dict[str, str]] | None = None  # Internal only (not surfaced to UI)
    baggage_claim_id: str | None = None  # Internal only (not surfaced to UI)
    compensation_case_id: str | None = None
    scenario: str | None = None
    vouchers: list[str] | None = None
    special_service_note: str | None = None
    origin: str | None = None
    destination: str | None = None

    def select_flight(self, flight_number: str) -> bool:
        """Keep seat assignments with their own legs when switching flights."""
        legs = {leg["flight_number"]: leg for leg in self.itinerary or []}
        if flight_number not in legs:
            return False
        if flight_number == self.flight_number:
            return True
        target = legs[flight_number]
        if self.flight_number in legs:
            previous = legs[self.flight_number]
            if self.seat_number:
                previous["seat"] = self.seat_number
            if self.special_service_note:
                previous["special_service_note"] = self.special_service_note
        self.flight_number = flight_number
        self.seat_number = target.get("seat")
        self.special_service_note = target.get("special_service_note")
        return True


class AirlineAgentContext(Booking):
    """Keep other bookings private to this conversation when the active one changes."""

    _bookings: dict[str, Booking] = PrivateAttr(default_factory=dict)

    def booking_for(self, confirmation: str) -> Booking | None:
        if (self.confirmation_number or "").strip().upper() == confirmation:
            return self
        return self._bookings.get(confirmation)

    def activate(self, booking: Booking) -> None:
        if booking is self:
            return
        if self.confirmation_number:
            self._bookings[self.confirmation_number.strip().upper()] = Booking(**self.model_dump())
        if booking.confirmation_number:
            self._bookings.pop(booking.confirmation_number, None)
        # ChatKit and the server both hold a reference to this context.
        for name in Booking.model_fields:
            setattr(self, name, getattr(booking, name))


class AirlineAgentChatContext(AgentContext[dict]):
    """
    AgentContext wrapper used during ChatKit runs.
    Holds the persisted AirlineAgentContext in `state`.
    """

    state: AirlineAgentContext
    seat_map: ClientEffectEvent | None = None
    # Shared across handoffs for one turn. The next customer message starts a fresh context.
    rebooking_blocked: bool = False


def create_initial_context() -> AirlineAgentContext:
    """
    Factory for a new AirlineAgentContext.
    Starts empty; values are populated during the conversation.
    """
    ctx = AirlineAgentContext()
    return ctx


def public_context(ctx: AirlineAgentContext) -> dict:
    """
    Return a filtered view of the context for UI display.
    Hides internal fields like itinerary and baggage_claim_id, and only shows vouchers when granted.
    """
    data = ctx.model_dump()
    hidden_keys = {
        "itinerary",
        "baggage_claim_id",
        "compensation_case_id",
        "scenario",
    }
    for key in list(data.keys()):
        if key in hidden_keys:
            data.pop(key, None)
    # Only surface vouchers once granted
    if not data.get("vouchers"):
        data.pop("vouchers", None)
    return data
