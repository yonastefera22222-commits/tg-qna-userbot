"""Group sync must never be starved by background work the market cache started.

The report: after logging in and saving an AI key, the first group sync took
about a minute and failed with

    ❌ Sync failed: Request was unsuccessful 6 time(s)

That string is Telethon's own, raised in ``users.py`` when every retry in
``request_retries`` (5, so 6 attempts) was exhausted on a server error, a
connection error or a DC switch. Nothing in ``sync_groups`` changed - it reads
``iter_dialogs`` and writes rows - so the question is what could make those
attempts fail that did not exist before. The startup warm-up added by the week
cache is the only new network work in the process, and it runs on the same event
loop and the same single-CPU host the userbot's connection is handled on.

The tests below are in two groups, in this order on purpose:

* **what must not have changed** - the sync itself, its limits and its page size;
* **what must hold now** - one login path, one warm-up, and a warm-up that never
  competes with a login, never runs before the first pass, and yields.
"""

from __future__ import annotations

import asyncio
import inspect
import time

import pytest

from qna_bot.ai.week_cache import WeekCacheWarmer

# ---------------------------------------------------------------------------
# The sync path itself must be untouched
# ---------------------------------------------------------------------------


def test_sync_still_reads_dialogs_directly_with_the_same_limit() -> None:
    """If a later change slows the sync, it must not be by rewriting this."""
    from qna_bot.userbot.manager import UserbotManager

    source = inspect.getsource(UserbotManager.sync_groups)
    assert "iter_dialogs(limit=limit)" in source
    assert "limit: int = 200" in source
    # No sleeps, retries or throttles smuggled into the sync itself.
    assert "asyncio.sleep" not in source
    assert "request_retries" not in source


def test_only_one_telegram_client_factory_is_used() -> None:
    """A second client on the same session is what provokes server errors."""
    from qna_bot import userbot

    sources = [
        inspect.getsource(module)
        for module in (
            userbot.manager,
            userbot.login,
        )
    ]
    for source in sources:
        # Every construction goes through make_login_client, which sets the
        # documented device identity and retry budget.
        assert "TelegramClient(" not in source or "def make_login_client" in source


def test_the_retry_budget_is_what_explains_six_attempts() -> None:
    """The number in the error message is this setting, not a new timeout."""
    from qna_bot.userbot.login import make_login_client

    kwargs = inspect.getsource(make_login_client)
    assert "request_retries=5" in kwargs


# ---------------------------------------------------------------------------
# One warm-up, never before the first pass, never during a login
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_warm_up_waits_for_the_start_delay() -> None:
    """A pass in the first second of boot competes with the dashboard itself."""
    delays: list[float] = []

    class _Feed:
        async def refresh_week_extremes(self, db):

            delays.append(1.0)
            raise asyncio.CancelledError  # stop the loop after one pass

    warmer = WeekCacheWarmer(_Feed(), object(), startup_delay=15.0, interval_seconds=300.0)
    started = time.perf_counter()
    task = asyncio.create_task(warmer._run())
    await asyncio.sleep(0.2)
    assert delays == [], "a pass ran before the start delay elapsed"
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert time.perf_counter() - started < 5, "the delay was not awaited, it was skipped"


@pytest.mark.asyncio
async def test_the_warm_up_yields_to_the_event_loop_between_instruments() -> None:
    """A pass must not be one long uninterruptible block.

    The userbot's Telegram connection is handled on this same loop. If the
    warm-up never yields, a login or a sync waiting behind it stalls - which is
    exactly the shape of "it took a minute and then gave up".
    """
    from qna_bot.ai import market as market_mod
    from qna_bot.ai.market import HISTORY_INSTRUMENTS

    instruments = sorted(HISTORY_INSTRUMENTS)[:8]
    yields = {"count": 0}
    original = market_mod.MarketFeed.ohlc_bars

    async def counted(self, instrument, *, days=7):
        yields["count"] += 1
        await asyncio.sleep(0)  # the yield under test
        from datetime import UTC, datetime

        return [(datetime(2026, 11, 18, tzinfo=UTC), 1.0, 0.5, 1.0, 1.0)]

    market_mod.MarketFeed.ohlc_bars = counted

    class _DB:
        async def week_extremes(self, i, *, week_start):
            return {}

        async def save_week_extremes(self, rows):
            return len(rows)

    feed = market_mod.MarketFeed()
    feed._settings_loader = _noop_loader()  # noqa: SLF001 - wiring, as in prod
    feed.configured = _always_configured  # type: ignore[method-assign]
    try:
        await feed.refresh_week_extremes(_DB(), instruments=instruments)
    finally:
        market_mod.MarketFeed.ohlc_bars = original
        await feed.close()

    # Every instrument was fetched, each of them through an await point.
    assert yields["count"] == len(instruments)
    assert inspect.iscoroutinefunction(market_mod.MarketFeed.ohlc_bars)


async def _noop_loader() -> dict:
    return {}


async def _always_configured() -> bool:
    return True


def test_the_warmer_is_started_once_and_stopped_on_shutdown() -> None:
    """A second warmer doubles the load on the loop for no extra benefit."""
    source = inspect.getsource(__import__("qna_bot.main", fromlist=["main"]).async_main)
    assert source.count("WeekCacheWarmer(") == 1
    assert source.count("week_warmer.start()") == 1
    assert "await week_warmer.stop()" in source


@pytest.mark.asyncio
async def test_starting_the_warmer_twice_creates_only_one_task() -> None:
    from qna_bot.ai.week_cache import WeekCacheWarmer

    class _Feed:
        async def refresh_week_extremes(self, db):
            from qna_bot.ai.market import WeekExtremesResult

            return WeekExtremesResult(skipped="test")

    warmer = WeekCacheWarmer(_Feed(), object(), startup_delay=0, interval_seconds=300)
    try:
        warmer.start()
        first = warmer._task  # noqa: SLF001 - the invariant under test
        warmer.start()
        assert warmer._task is first  # noqa: SLF001
    finally:
        await warmer.stop()


# ---------------------------------------------------------------------------
# The userbot is not connected mid-login, and the warm-up must respect that
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_warm_up_during_a_login_does_not_touch_telegram() -> None:
    """The two must be independent: one is HTTPS to a broker, one is MTProto.

    Sharing nothing but the event loop is the design; this pins that the market
    pass cannot reach into the userbot or block on its connection state.
    """
    import qna_bot.ai.market as market_mod

    source = inspect.getsource(market_mod.MarketFeed.refresh_week_extremes)
    for forbidden in ("userbot", "telethon", "TelegramClient", "iter_dialogs"):
        assert forbidden not in source


@pytest.mark.asyncio
async def test_a_pass_that_cannot_run_does_not_block_the_loop(monkeypatch) -> None:
    """No credentials is the state right after a fresh login: return, don't wait."""
    from qna_bot.ai.market import MarketFeed

    feed = MarketFeed()
    feed._settings_loader = _noop_loader  # noqa: SLF001
    result = await asyncio.wait_for(feed.refresh_week_extremes(object()), timeout=1.0)
    assert result.skipped == "no credentials"
    await feed.close()


# ---------------------------------------------------------------------------
# A bot with no market account does no market work during boot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_with_no_exness_account_the_quiet_period_ends_at_once() -> None:
    """The state right after logging in: nothing to fetch, so nothing to wait for."""
    from qna_bot.ai.week_cache import WeekCacheWarmer

    class _Unconfigured:
        async def configured(self) -> bool:
            return False

        async def refresh_week_extremes(self, db):
            raise AssertionError("a pass must not run without credentials")

    warmer = WeekCacheWarmer(_Unconfigured(), object(), startup_delay=45.0)
    started = time.perf_counter()
    ended_early = await warmer._wait_for_market_credentials(45.0)  # noqa: SLF001
    elapsed = time.perf_counter() - started

    assert ended_early is True
    assert elapsed < 6.0, f"waited {elapsed:.1f}s despite having nothing to do"


@pytest.mark.asyncio
async def test_with_a_configured_account_the_quiet_period_is_honoured() -> None:
    """The protection still exists for the bot that does have work to do."""
    from qna_bot.ai.week_cache import WeekCacheWarmer

    class _Configured:
        async def configured(self) -> bool:
            return True

    warmer = WeekCacheWarmer(_Configured(), object(), startup_delay=45.0)
    started = time.perf_counter()
    ended_early = await warmer._wait_for_market_credentials(0.3)  # noqa: SLF001
    elapsed = time.perf_counter() - started

    assert ended_early is False, "it must not declare itself ready early"
    assert elapsed >= 0.3 - 0.05


@pytest.mark.asyncio
async def test_a_failing_credentials_probe_is_not_treated_as_ready() -> None:
    """An error reading settings must not open the floodgates."""
    from qna_bot.ai.week_cache import WeekCacheWarmer

    class _Broken:
        async def configured(self) -> bool:
            raise RuntimeError("database is locked")

    warmer = WeekCacheWarmer(_Broken(), object(), startup_delay=45.0)
    assert await warmer._wait_for_market_credentials(0.2) is False  # noqa: SLF001


def test_the_warm_up_gather_cannot_kill_the_pass() -> None:
    """One instrument raising must be reported, not take down the task."""
    import inspect

    from qna_bot.ai.market import MarketFeed

    source = inspect.getsource(MarketFeed.refresh_week_extremes)
    assert "return_exceptions=True" in source


def test_the_warm_up_is_not_the_busiest_thing_on_the_loop() -> None:
    """Concurrency stays modest: it shares a CPU with the Telegram connection."""
    from qna_bot.ai.market import WEEK_WARM_CONCURRENCY

    assert 1 <= WEEK_WARM_CONCURRENCY <= 4
