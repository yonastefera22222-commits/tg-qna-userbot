"""Week windows and the Saturday 18:00 cut-off, as pure functions.

Why this module exists at all
-----------------------------
"What was the highest X this week / last week" is a question about *calendar
weeks*, and here a calendar week has an owner-defined end: **Saturday 18:00
Ethiopian local time**. Not UTC, not the broker's session clock, not the bot's
clock - the owner's wall clock, because the owner is the one reading the poster.

That distinction is not cosmetic. Addis Ababa is UTC+3, so 18:00 local is 15:00
UTC. Treating the cut-off as 18:00 UTC would keep a *closed* week "live" for
three more hours, and every high/low recomputed in that window would silently
answer a question about a week that had already ended.

Everything about boundaries is fiddly in exactly the way that produces
off-by-one answers, so it lives here as pure functions with no clock of its own
(``now`` is always passed in). The feed, the precomputed cache and the
formatter all ask this module and never re-derive a boundary.

The two facts this encodes:

* A "week" is **Monday 00:00 -> Saturday 18:00**, Ethiopian time. Sunday belongs
  to no window: nothing trades then, so the practical week ends Saturday
  evening.
* Once Saturday 18:00 passes, the week is **closed** and its numbers must not
  move again. A cached high recomputed after that boundary is a bug.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

#: The owner's clock. Ethiopia observes no daylight saving, so this is a fixed
#: UTC+3 all year - but it is still asked as a timezone rather than assumed, so
#: a rule change upstream shows up here instead of as a wrong high.
OWNER_TZ = ZoneInfo("Africa/Addis_Ababa")
OWNER_TZ_NAME = "Africa/Addis_Ababa"

#: Saturday, 18:00, on the owner's clock. Monday == 0, so Saturday == 5.
WEEK_CLOSE_WEEKDAY = 5
WEEK_CLOSE_HOUR = 18


def owner_now(now: datetime | None = None) -> datetime:
    """``now`` (naive or any tz) expressed on the owner's clock."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(OWNER_TZ)


def week_start(day: date) -> date:
    """The Monday of ``day``'s week."""
    return day - timedelta(days=day.weekday())


def week_close(monday: date) -> datetime:
    """Saturday 18:00 Ethiopian time that closes the week starting ``monday``."""
    saturday = monday + timedelta(days=WEEK_CLOSE_WEEKDAY)
    return datetime.combine(saturday, time(hour=WEEK_CLOSE_HOUR), tzinfo=OWNER_TZ)


def week_open(monday: date) -> datetime:
    """Monday 00:00 Ethiopian time that opens the week starting ``monday``."""
    return datetime.combine(monday, time(0), tzinfo=OWNER_TZ)


def current_week(now: datetime | None = None) -> tuple[date, datetime]:
    """``(monday, close)`` for the week "this week" means right now.

    Saturday evening and Sunday are the awkward part, and the owner settled
    them: once Saturday 18:00 passes, the week that just ended **keeps being
    "this week"** until Monday. Its numbers are final and are served unchanged;
    nobody reading "the high this week" at 19:00 on a Saturday expects to be
    told there is no data because a new week has not started trading yet.

    The companion rule is in :func:`previous_week`: while a closed week is still
    serving as "this week", "last week" steps back one more week, so the two
    phrases never describe the same seven days.
    """
    moment = owner_now(now)
    monday = week_start(moment.date())
    return monday, week_close(monday)


def week_is_closed(monday: date, now: datetime | None = None) -> bool:
    """True when ``monday``'s week has passed its Saturday-18:00 cut-off.

    A closed week's numbers are final: the cache serves them unchanged and a
    refresh must never extend them past the cut-off.
    """
    return owner_now(now) >= week_close(monday)


def is_week_closed(now: datetime | None = None) -> bool:
    """True when the week named by :func:`current_week` has already been closed."""
    return week_is_closed(week_start(owner_now(now).date()), now)


def previous_week(now: datetime | None = None) -> tuple[date, datetime]:
    """``(monday, close)`` for the week before the one "this week" names.

    Exactly one week back, in every state - which is only true because
    :func:`current_week` keeps the closed week serving as "this week". After the
    cut-off the two phrases stay adjacent instead of overlapping: "this week" is
    the week that just ended, "last week" is the one before it. Rolling "this
    week" forward at 18:00 would have made both mean the same seven days.
    """
    monday = current_week(now)[0] - timedelta(days=7)
    return monday, week_close(monday)


def week_label(monday: date) -> str:
    """``"16–21 Nov 2026"`` - the window as a person would write it."""
    saturday = monday + timedelta(days=WEEK_CLOSE_WEEKDAY)
    if monday.month == saturday.month:
        return f"{monday.day}–{saturday.day} {saturday:%b %Y}"
    return f"{monday.day} {monday:%b} – {saturday.day} {saturday:%b %Y}"


def bars_in_week(
    bars: list[tuple[datetime, float, float, float, float]],
    monday: date,
    *,
    include_saturday: bool = False,
) -> list[tuple[datetime, float, float, float, float]]:
    """Bars inside ``monday``'s week, honouring the Saturday 18:00 cut-off.

    ``include_saturday`` is for crypto, which really does print a Saturday
    session. For everything else a Saturday bar is the broker carrying Friday's
    close forward, and counting it would make a Friday range look wider than it
    was.
    """
    start = week_open(monday)
    end = week_close(monday)
    selected = []
    for bar in bars:
        stamp = bar[0]
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        local = stamp.astimezone(OWNER_TZ)
        if local < start or local >= end:
            continue
        if local.weekday() == WEEK_CLOSE_WEEKDAY and not include_saturday:
            continue
        selected.append(bar)
    return selected
