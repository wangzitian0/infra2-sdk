"""The demo of the Canary Todo: a flat being renovated, eight weeks behind and two weeks ahead.

Days are relative to the day of the run, so the list is always "this week". Standard library only:
`journey.py --seed` sends it to the App through its API.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

PROJECT = "renovation"

# (title, due day, day it was done or None); days count from today.
TASKS: tuple[tuple[str, int, int | None], ...] = (
    ("Measure every room", -56, -56),
    ("Set the budget", -54, -53),
    ("Choose the contractor", -50, -47),
    ("Sign the contract", -46, -46),
    ("Get the demolition permit", -44, -42),
    ("Move the furniture to storage", -42, -42),
    ("Demolish the old kitchen", -39, -38),
    ("Remove the bathroom tiles", -38, -37),
    ("Take the rubble to the tip", -36, -35),
    ("Plan sockets and switches", -34, -34),
    ("Run the new wiring", -30, -28),
    ("Move the water pipes", -28, -26),
    ("Pressure-test the pipes", -26, -25),
    ("Order the floor tiles", -24, -23),
    ("Order the windows", -22, -18),
    ("Plaster the walls", -20, -17),
    ("Level the floor", -16, -15),
    ("Choose the paint colours", -14, -12),
    ("Waterproof the bathroom", -10, -9),
    ("Fit the new windows", -9, -6),
    ("Water test in the bathroom", -6, -5),
    ("Lay the bathroom tiles", -4, -3),
    ("Pay the second instalment", -3, -2),
    ("Order the kitchen cabinets", -2, -1),
    ("Choose the lamps", -4, None),
    ("Pick the shower glass", -2, None),
    ("Measure for the worktop", 1, None),
    ("Grout the tiles", 2, None),
    ("Paint the ceiling", 3, None),
    ("Paint the walls", 5, None),
    ("Take the delivery of the appliances", 6, None),
    ("Install the cabinets", 9, None),
    ("Fit the worktop", 10, None),
    ("Connect the sink and the hob", 11, None),
    ("Hang the doors", 12, None),
    ("Fit lamps and switches", 13, None),
    ("Deep clean", 14, None),
    ("Move the furniture back", 14, None),
)


def _stamp(today: date, offset: int) -> str:
    noon = datetime.combine(today + timedelta(days=offset), time(12), tzinfo=UTC)
    return noon.strftime("%Y-%m-%dT%H:%M:%SZ")


def demo_tasks(today: date) -> list[dict[str, Any]]:
    """The bodies of `POST /api/todos` that make the demo, as of ``today``."""
    return [
        {
            "title": title,
            "project": PROJECT,
            "due_at": _stamp(today, due),
            "completed": done is not None,
            **({} if done is None else {"completed_at": _stamp(today, done)}),
        }
        for title, due, done in TASKS
    ]
