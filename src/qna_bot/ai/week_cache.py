"""The loop that keeps the week-extreme cache warm.

``MarketFeed.refresh_week_extremes`` knows how to compute and store the numbers;
this is the thing that actually calls it, on a schedule, so the numbers are
already there when a question arrives. Without a loop the cache would only ever
fill *after* somebody asked - which is the exact latency being removed.

The schedule is deliberately dumb and robust rather than clever:

* while the week is open, refresh every few minutes and never past Saturday
  18:00 - a nearly-current high is fine for "this week so far", and the last
  pass before the cut-off is the one that matters;
* at the cut-off, run one final pass so the closed week is marked final (its
  numbers are then frozen by the database itself, not by this loop's memory);
* after that, sleep until the next Monday 00:00 Ethiopian, because a closed week
  cannot change. The week that just closed keeps answering as "this week" until
  Monday - the owner's choice - so there is deliberately nothing to refresh in
  the gap, and deriving the boundary from ``current_week()`` here would refresh
  an empty Monday every five minutes for two days.

The decision of *when* to wake is a pure function so it can be tested without
waiting for a Saturday or sleeping for two days.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from . import week_window

logger = logging.getLogger(__name__)

#: How often to recompute while the week is open. Five minutes keeps "this week
#: so far" close enough that nobody can tell it is not live, at a cost of a
#: handful of daily-bar reads per hour - nothing like the per-question fetch the
#: cache replaced.
REFRESH_INTERVAL_SECONDS = 300.0

#: Let the process finish booting, connecting Telegram and settling before
#: spending its first few seconds on market history.
#:
#: Raised from 15 s after a group sync failed with Telethon's "Request was
#: unsuccessful 6 time(s)" minutes after a fresh login. This warm-up is the only
#: new network work in the process and it shares one event loop - and on a free
#: host one CPU - with the userbot's MTProto connection. A background
#: optimisation must never be the reason a login or a sync fails, so it now
#: waits long enough for both to finish.
STARTUP_DELAY_SECONDS = 45.0

#: Wake a moment after a boundary rather than exactly on it, so the comparison
#: inside the warm-up sees the new week and not a clock a millisecond early.
BOUNDARY_GRACE_SECONDS = 30.0

#: How long to wait before retrying a pass that ran at the cut-off but still
#: could not publish the closed week (no Exness credentials yet, a transient
#: outage, a broker holiday with no sessions). Short enough to recover within
#: minutes, long enough that a permanent condition is a slow poll rather than a
#: loop that hammers the broker all weekend.
FINALISE_RETRY_SECONDS = 60.0


def next_wake(
    now: datetime | None = None,
    *,
    closed_week_final: bool = True,
) -> tuple[float, str]:
    """How long to sleep, and why - as a reason string for the log.

    Three states, not two, because "the week is closed" and "the next week is
    open" are separated by a gap: from Saturday 18:00 until Monday 00:00 there
    is no open week at all. Treating that gap as an open week is how a warmer
    ends up refreshing an empty Monday every five minutes for two days.

    ``closed_week_final`` says whether the week that has already closed is
    recorded as final. When it is not (a restart at 18:05, a pass that failed)
    the answer is "wake immediately" so the final pass happens now rather than a
    week later.
    """
    moment = week_window.owner_now(now)
    monday, close = week_window.current_week(now)

    if moment < close:
        # An open week: refresh regularly, but stop at the cut-off rather than
        # sleeping through it - the last pass before 18:00 is the one that
        # decides the closed week's final numbers.
        until_close = (close - moment).total_seconds()
        return max(0.0, min(REFRESH_INTERVAL_SECONDS, until_close)), "open week"

    # Past the cut-off. What is left to do is freeze the week that just ended.
    if not closed_week_final:
        return 0.0, "finalising the closed week"

    # Nothing to compute until Monday. Note that the week being frozen is still
    # what "this week" means, so there is no new week to warm - deriving the
    # boundary from current_week() here would treat the weekend as an open week
    # and refresh an empty Monday every five minutes for two days.
    next_open = week_window.week_open(
        week_window.week_start(moment.date()) + timedelta(days=7)
    )
    return max(1.0, (next_open - moment).total_seconds() + BOUNDARY_GRACE_SECONDS), (
        "week final; waiting for Monday"
    )


class WeekCacheWarmer:
    """Runs the warm-up pass now and then, forever, until stopped."""

    def __init__(
        self,
        feed,
        db: object,
        *,
        interval_seconds: float = REFRESH_INTERVAL_SECONDS,
        startup_delay: float = STARTUP_DELAY_SECONDS,
    ) -> None:
        self._feed = feed
        self._db = db
        self._startup_delay = startup_delay
        # Kept as a knob rather than a constant so a test can drive the loop
        # fast without touching the module-level default.
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task | None = None
        self.last_result = None

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="forex-week-warmup")
        logger.info(
            "Forex week cache warming every %ds (first pass in %ds).",
            int(self._interval_seconds),
            int(self._startup_delay),
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown must not raise
            pass
        self._task = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # -- the loop -------------------------------------------------------
    async def _run(self) -> None:
        try:
            delay = self._startup_delay
            if delay > 0 and await self._wait_for_market_credentials(delay):
                delay = 0.0
            if delay > 0:
                await asyncio.sleep(delay)
            while True:
                await self._refresh_once()
                await asyncio.sleep(await self._sleep_seconds())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never let a warm-up kill the bot
            logger.warning("Week cache warmer stopped unexpectedly: %s", exc)

    async def _wait_for_market_credentials(self, deadline_seconds: float) -> bool:
        """Wait out the quiet period, returning early once the market is usable.

        The startup delay exists so a boot-time burst does not land on the same
        event loop as the login and the first group sync. But a bot with no
        Exness credentials has nothing to fetch at all - and that is exactly the
        state a fresh install is in right after logging in and saving an AI key.
        In that case there is no reason to hold the loop for the full delay; the
        first pass can run early, find no credentials in one database read and
        stand down.

        Returns True when it finished early.
        """
        started = asyncio.get_running_loop().time()
        configured = getattr(self._feed, "configured", None)
        while True:
            elapsed = asyncio.get_running_loop().time() - started
            if elapsed >= deadline_seconds:
                return False
            await asyncio.sleep(min(5.0, max(0.0, deadline_seconds - elapsed)))
            if configured is None:
                return False
            try:
                if not await configured():
                    logger.info(
                        "Week cache warmer: no Exness credentials yet; not "
                        "starting market work during boot."
                    )
                    return True
            except Exception:  # noqa: BLE001 - a probe must never break the loop
                return False

    async def _sleep_seconds(self) -> float:
        delay, reason = next_wake(
            closed_week_final=await self._closed_week_is_final()
        )
        if delay <= 0:
            # "Wake immediately" means run one pass now. If that pass cannot
            # finalise the week either, backing off keeps the retry from becoming
            # a busy loop: a bot with no credentials, or a broker holiday with no
            # sessions to store, would otherwise fetch nothing every second for
            # the whole weekend.
            return FINALISE_RETRY_SECONDS
        if reason.startswith("open week"):
            delay = min(delay, self._interval_seconds)
        return max(1.0, delay)

    async def _closed_week_is_final(self) -> bool:
        """Is the week that just closed already frozen in the database?

        If not - a restart at 18:05, a pass that failed - the loop must wake
        immediately and run the final pass, rather than sleep until Monday and
        leave the closed week unpublished for two days.

        Any failure reads as "not final": one extra pass costs a few seconds,
        whereas wrongly believing a week is final costs the whole cache.
        """
        # The week that just closed is ``current_week`` - not ``previous_week``.
        # With the owner's freeze rule, the closed week keeps serving as "this
        # week" until Monday, so ``previous_week`` is a *different*, already-final
        # week: probing it always answered "yes, final", the loop concluded there
        # was nothing to do, and slept to Monday without ever running the pass
        # that publishes the week it had just closed.
        monday, _ = week_window.current_week()
        checker = getattr(self._db, "week_is_final", None)
        if checker is None:
            return True
        try:
            return bool(await checker(monday.isoformat()))
        except Exception:  # noqa: BLE001 - see docstring
            return False

    async def _refresh_once(self) -> None:
        try:
            # Yield first. Everything this pass does is background work; letting
            # the loop drain whatever is already queued - a login, a group sync,
            # an answer waiting to be posted - costs one scheduling round and
            # keeps a boot-time burst from delaying someone else's request.
            await asyncio.sleep(0)
            self.last_result = await self._feed.refresh_week_extremes(self._db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a warm-up must never break the bot
            logger.warning("Week cache warm-up failed: %s", exc)
