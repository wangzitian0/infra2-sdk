"""The weekly review: what was done in the last seven days, what is overdue, what is due next.

Each line names a day relative to `as_of` and no id, so the same list gives the same prompt on any
day. A recorded model answer of it replays (`llm.LlmReplayServer` takes a changed prompt as a miss).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

WINDOW_DAYS = 7
SECTIONS = (
    "Done in the last 7 days",
    "Overdue",
    "Due in the next 7 days",
    "Open, no due date",
)


def _day(value: Any) -> date | None:
    if not value:
        return None
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).astimezone(UTC).date()


def _days(count: int) -> str:
    return "1 day" if count == 1 else f"{count} days"


def build_prompt(items: Sequence[Mapping[str, Any]], *, as_of: date, limit: int) -> tuple[str, int]:
    """``(prompt, number of tasks in it)``: at most ``limit`` tasks, in the order of `SECTIONS`."""
    found: list[list[tuple[int, str, str]]] = [[] for _ in SECTIONS]
    for item in items:
        title = str(item.get("title", ""))
        due, finished = _day(item.get("due_at")), _day(item.get("completed_at"))
        if item.get("completed"):
            # A task that was done before the window, or on a day that nobody noted, is old news.
            if finished is not None and 0 <= (age := (as_of - finished).days) <= WINDOW_DAYS:
                found[0].append((-age, title, "today" if age == 0 else f"{_days(age)} ago"))
        elif due is None:
            found[3].append((0, title, ""))
        elif (ahead := (due - as_of).days) < 0:
            found[1].append((ahead, title, f"{_days(-ahead)} late"))
        elif ahead <= WINDOW_DAYS:
            found[2].append((ahead, title, "today" if ahead == 0 else f"in {_days(ahead)}"))

    lines: list[str] = []
    used = 0
    for heading, entries in zip(SECTIONS, found, strict=True):
        take = sorted(entries)[: max(0, limit - used)]
        used += len(take)
        lines.append(f"{heading}:")
        lines += [f"- {title} ({when})" if when else f"- {title}" for _, title, when in take]
        if not take:
            lines.append("- (none)")
    return "\n".join(lines), used
