"""Shared cabin inventory for the demo flights, seat tool and map."""

from typing import TypedDict


class Cabin(TypedDict):
    name: str
    rows: list[int]
    letters: str


CABINS: list[Cabin] = [
    {"name": "Business Class", "rows": list(range(1, 5)), "letters": "ABCD"},
    {"name": "Economy Plus", "rows": list(range(5, 9)), "letters": "ABCDEF"},
    {"name": "Economy", "rows": list(range(9, 25)), "letters": "ABCDEF"},
]
EXIT_ROWS = [4, 16]
OCCUPIED = {
    "2B",
    "5A",
    "5F",
    "7B",
    "7E",
    "9A",
    "9F",
    "10C",
    "10D",
    "12A",
    "12F",
    "14B",
    "14E",
    "16A",
    "16F",
    "18C",
    "18D",
    "20A",
    "20F",
    "22B",
    "22E",
    "24A",
    "24F",
}
SEATS = {
    f"{row}{letter}" for cabin in CABINS for row in cabin["rows"] for letter in cabin["letters"]
}


def seat_code(seat: str) -> str:
    # The NY950 fixture includes the display label in its assignment.
    return seat.strip().upper().removesuffix(" (FRONT ROW)").rstrip()


def seating_faq() -> str:
    business, plus, _ = CABINS
    business_count = len(business["rows"]) * len(business["letters"])
    return (
        f"There are {len(SEATS)} seats on the plane. "
        f"There are {business_count} business class seats and {len(SEATS) - business_count} economy seats. "
        f"Exit rows are rows {EXIT_ROWS[0]} and {EXIT_ROWS[1]}. "
        f"Rows {plus['rows'][0]}-{plus['rows'][-1]} are Economy Plus, with extra legroom."
    )
