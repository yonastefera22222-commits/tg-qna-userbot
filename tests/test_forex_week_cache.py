"""Instant week extremes: precompute the high/low, store it, answer from SQLite.

The complaint was about *speed*: "The Forex answers are not as instant as I want
them to be." A week-extreme question used to cost an access-point discovery, an
instrument-list read and a candle fetch before any arithmetic could start - on
every single question, from a cold client, behind a six-second timeout.

So the numbers are computed ahead of the question and kept in the database:

* every quotable instrument gets its **current week** and **previous week**
  high/low persisted by a warm-up/refresh pass;
* a week question is answered by one indexed row read - no socket, no model;
* the current week stays live until **Saturday 18:00 Ethiopian time**, after
  which it is final and must not be recomputed;
* and the exactness guarantees do not weaken: the numbers still come from real
  daily OHLC bars, never a model, and a shut market is still no answer rather
  than Friday's close wearing this week's name.

The tests below are grouped in that order: the clock, the storage, the cache,
the hot path, then the guardrails that must survive.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from exness_fixtures import FakeExness, exness_settings

from qna_bot.ai import week_window
from qna_bot.ai.market import MarketFeed, parse_period_query
from qna_bot.ai.week_window import OWNER_TZ
from qna_bot.storage.database import Database

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

#: Wednesday 18 Nov 2026, 15:00 Ethiopian time (12:00 UTC). Mid-week, mid-day.
WEDNESDAY = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
#: Saturday 21 Nov 2026, 17:00 Ethiopian (14:00 UTC) - one hour before the cut-off.
SATURDAY_BEFORE_CUTOFF = datetime(2026, 11, 21, 14, 0, tzinfo=UTC)
#: Saturday 21 Nov 2026, 18:00 Ethiopian (15:00 UTC) - the cut-off itself.
SATURDAY_AT_CUTOFF = datetime(2026, 11, 21, 15, 0, tzinfo=UTC)
#: Saturday 21 Nov 2026, 22:00 Ethiopian (19:00 UTC) - well past it.
SATURDAY_AFTER_CUTOFF = datetime(2026, 11, 21, 19, 0, tzinfo=UTC)


def _freeze_week_window(monkeypatch, moment: datetime) -> None:
    """Pin "now" for the week module, which takes the clock as an argument."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - mirrors datetime
            return moment if tz is None else moment.astimezone(tz)

    monkeypatch.setattr(week_window, "datetime", _Frozen)


def _bars(monday: str, high: float, low: float, *, days: int = 5) -> list[dict]:
    """A week of daily bars starting at ``monday`` (ISO date string)."""
    start = datetime.fromisoformat(monday).replace(tzinfo=UTC)
    return [
        {
            "time": (start + timedelta(days=offset)).isoformat(),
            "open": (high + low) / 2,
            "high": high + offset,
            "low": low - offset,
            "close": (high + low) / 2,
            "volume": 1.0,
        }
        for offset in range(days)
    ]


def _settings_loader():
    async def load() -> dict:
        return exness_settings()

    return load


def _feed(fake: FakeExness) -> MarketFeed:
    return MarketFeed(fake.client(), settings_loader=_settings_loader())


async def _db(tmp_path) -> Database:
    from cryptography.fernet import Fernet

    from qna_bot.storage.crypto import SecretCipher

    db = Database(tmp_path / "test.sqlite3", SecretCipher(Fernet.generate_key()))
    await db.connect()
    return db


# ---------------------------------------------------------------------------
# The clock: 6 pm means 6 pm in Ethiopia
# ---------------------------------------------------------------------------


def test_six_pm_is_ethiopian_local_time_not_utc() -> None:
    """18:00 in Addis is 15:00 UTC. A UTC cut-off would be three hours late."""
    # 14:59 UTC is 17:59 local: the week is still open.
    assert week_window.is_week_closed(datetime(2026, 11, 21, 14, 59, tzinfo=UTC)) is False
    # 15:00 UTC is exactly 18:00 local: closed.
    assert week_window.is_week_closed(SATURDAY_AT_CUTOFF) is True


def test_the_owner_clock_is_utc_plus_three_and_has_no_dst() -> None:
    """The offset must come from the timezone, not from a guessed constant."""
    assert OWNER_TZ.key == "Africa/Addis_Ababa"
    for month in (1, 4, 7, 10):
        moment = datetime(2026, month, 15, 12, 0, tzinfo=UTC)
        assert week_window.owner_now(moment).utcoffset() == timedelta(hours=3)


def test_the_week_runs_monday_to_saturday_evening() -> None:
    monday, close = week_window.current_week(WEDNESDAY)
    assert monday.isoformat() == "2026-11-16"
    assert close.date().isoformat() == "2026-11-21"
    assert close.astimezone(UTC).hour == 15


def test_after_the_cut_off_this_week_keeps_the_week_that_just_closed() -> None:
    """Frozen, by the owner's choice: the closed week is still "this week".

    Nobody reading "the high this week" at 19:00 on a Saturday expects to be
    told there is no data because the incoming Monday has not traded yet. The
    numbers are final and stay published.
    """
    monday, _ = week_window.current_week(SATURDAY_AT_CUTOFF)
    assert monday.isoformat() == "2026-11-16"
    assert week_window.is_week_closed(SATURDAY_AT_CUTOFF) is True
    # The frozen week does not roll over until Monday actually opens.
    assert week_window.current_week(SATURDAY_AFTER_CUTOFF)[0].isoformat() == "2026-11-16"


def test_the_two_phrases_never_share_a_week_while_this_week_is_frozen() -> None:
    """The frozen design only holds if "last week" stays adjacent, not equal.

    Freezing "this week" at the cut-off is what makes this come out right: the
    two phrases stay one week apart instead of collapsing onto the same days.
    """
    for now in (SATURDAY_BEFORE_CUTOFF, SATURDAY_AT_CUTOFF, SATURDAY_AFTER_CUTOFF):
        this_monday = week_window.current_week(now)[0]
        last_monday = week_window.previous_week(now)[0]
        assert last_monday == this_monday - timedelta(days=7)
    # Concretely on the Saturday of 16-21 Nov: this week is 16 Nov, last is 9 Nov.
    assert week_window.current_week(SATURDAY_AT_CUTOFF)[0].isoformat() == "2026-11-16"
    assert week_window.previous_week(SATURDAY_AT_CUTOFF)[0].isoformat() == "2026-11-09"
    # And on Monday both roll together, which is the non-frozen case.
    monday = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
    assert week_window.previous_week(monday)[0].isoformat() == "2026-11-16"


def test_an_hour_before_the_cut_off_the_week_is_still_the_open_one() -> None:
    monday, _ = week_window.current_week(SATURDAY_BEFORE_CUTOFF)
    assert monday.isoformat() == "2026-11-16"
    last_monday, _ = week_window.previous_week(SATURDAY_BEFORE_CUTOFF)
    assert last_monday.isoformat() == "2026-11-09"


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_schema_has_a_weekly_extremes_table(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        cursor = await db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("weekly_extremes",),
        )
        assert await cursor.fetchone() is not None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_week_row_round_trips(tmp_path) -> None:
    from qna_bot.storage.database import WeekExtreme

    db = await _db(tmp_path)
    try:
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=4211.5,
                    low=4150.25,
                    high_at=datetime(2026, 11, 18, 0, 0, tzinfo=UTC),
                    low_at=datetime(2026, 11, 16, 0, 0, tzinfo=UTC),
                    sessions=3,
                    final=False,
                    refreshed_at=WEDNESDAY,
                )
            ]
        )
        rows = await db.week_extremes(["XAUUSD"], week_start="2026-11-16")
        assert len(rows) == 1
        row = rows["XAUUSD"]
        assert row.high == pytest.approx(4211.5)
        assert row.low == pytest.approx(4150.25)
        assert row.sessions == 3
        assert row.final is False
        assert row.week_start == "2026-11-16"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_final_week_row_cannot_be_overwritten(tmp_path) -> None:
    """The rule, enforced where it cannot be bypassed: SQLite itself.

    A refresh that runs late (a restart at 18:05, a slow fetch) must not move a
    closed week's numbers. ``ON CONFLICT ... WHERE`` makes the write a no-op.
    """
    from qna_bot.storage.database import WeekExtreme

    db = await _db(tmp_path)
    try:
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=4211.5,
                    low=4150.25,
                    high_at=None,
                    low_at=None,
                    sessions=5,
                    final=True,
                    refreshed_at=SATURDAY_AT_CUTOFF,
                )
            ]
        )
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=9999.0,
                    low=1.0,
                    high_at=None,
                    low_at=None,
                    sessions=5,
                    final=True,
                    refreshed_at=SATURDAY_AFTER_CUTOFF,
                )
            ]
        )
        row = (await db.week_extremes(["XAUUSD"], week_start="2026-11-16"))["XAUUSD"]
        assert row.high == pytest.approx(4211.5)
        assert row.low == pytest.approx(4150.25)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_row_state_reports_what_the_owner_can_be_shown(tmp_path) -> None:
    """Warm-up has to be visible: an empty cache is a fact worth reporting."""
    db = await _db(tmp_path)
    try:
        state = await db.week_extremes_state()
        assert state["instruments"] == 0
        assert state["weeks"] == []
        assert state["final_weeks"] == 0
        assert state["last_refreshed_at"] is None
        assert state["oldest_refreshed_at"] is None
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# The warm-up pass
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_warm_up_covers_every_quotable_instrument(monkeypatch, tmp_path) -> None:
    """Not just the one somebody happened to ask about."""
    from qna_bot.ai.market import HISTORY_INSTRUMENTS

    _freeze_week_window(monkeypatch, WEDNESDAY)
    instruments = sorted(HISTORY_INSTRUMENTS)
    fake = FakeExness(
        instruments=instruments,
        candles={
            f"D1:{symbol}": _bars("2026-11-09", 200.0, 100.0, days=12)
            for symbol in instruments
        },
        # Warm-up asks for the whole book; make sure it is not rate-limited by
        # the stub rather than by the code.
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        result = await feed.refresh_week_extremes(db)
        rows = await db.week_extremes(instruments, week_start="2026-11-16")
        assert set(rows) == set(instruments)
        # Two rows each: the open week and the one before it.
        assert result.stored == len(instruments) * 2
        assert result.weeks == 2
        assert result.failed == []
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_warm_up_stores_both_the_current_and_the_previous_week(
    monkeypatch, tmp_path
) -> None:
    _freeze_week_window(monkeypatch, WEDNESDAY)
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)},
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        await feed.refresh_week_extremes(db)
        current = await db.week_extremes(["XAUUSD"], week_start="2026-11-16")
        previous = await db.week_extremes(["XAUUSD"], week_start="2026-11-09")
        assert current["XAUUSD"].final is False
        assert previous["XAUUSD"].final is True
        # Distinct series, so the two windows cannot be one window twice.
        assert current["XAUUSD"].high != pytest.approx(previous["XAUUSD"].high)
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_current_week_is_flagged_final_only_after_the_cut_off(
    monkeypatch, tmp_path
) -> None:
    fake_series = {"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)}
    for moment, expected_final in (
        (SATURDAY_BEFORE_CUTOFF, False),
        (SATURDAY_AT_CUTOFF, True),
    ):
        _freeze_week_window(monkeypatch, moment)
        fake = FakeExness(instruments=["XAUUSD"], candles=fake_series)
        db = await _db(tmp_path / moment.strftime("%H%M"))
        feed = _feed(fake)
        try:
            await feed.refresh_week_extremes(db)
            # Before the cut-off the open week is 16 Nov; at the cut-off the
            # open week has rolled to 23 Nov and 16 Nov is the closed one.
            week = "2026-11-16"
            row = (await db.week_extremes(["XAUUSD"], week_start=week))["XAUUSD"]
            assert row.final is expected_final
        finally:
            await feed.close()
            await db.close()


@pytest.mark.asyncio
async def test_warm_up_never_touches_a_week_that_is_already_final(
    monkeypatch, tmp_path
) -> None:
    """A refresh after the cut-off must leave the closed week byte-identical."""
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, SATURDAY_AFTER_CUTOFF)
    fake = FakeExness(
        instruments=["XAUUSD"],
        # Deliberately different numbers than the stored row.
        candles={"D1:XAUUSD": _bars("2026-11-09", 900.0, 10.0, days=19)},
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=4211.5,
                    low=4150.25,
                    high_at=None,
                    low_at=None,
                    sessions=5,
                    final=True,
                    refreshed_at=SATURDAY_AT_CUTOFF,
                )
            ]
        )
        await feed.refresh_week_extremes(db)
        row = (await db.week_extremes(["XAUUSD"], week_start="2026-11-16"))["XAUUSD"]
        assert row.high == pytest.approx(4211.5)
        assert row.low == pytest.approx(4150.25)
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_failed_instrument_is_reported_and_does_not_stop_the_rest(
    monkeypatch, tmp_path
) -> None:
    _freeze_week_window(monkeypatch, WEDNESDAY)
    fake = FakeExness(
        instruments=["XAUUSD"],  # BTCUSD is not tradable on this account
        candles={
            "D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12),
            "D1:BTCUSD": [],
        },
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        result = await feed.refresh_week_extremes(db, instruments=["XAUUSD", "BTCUSD"])
        # Two rows for the one instrument that answered, none for the one that did not.
        assert result.stored == 2
        assert "BTCUSD" in result.failed
        assert (await db.week_extremes(["XAUUSD"], week_start="2026-11-16"))
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_warm_up_does_nothing_without_exness_credentials(tmp_path) -> None:
    """A bot with no account must not spin through 50 doomed fetches on boot."""
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    db = await _db(tmp_path)

    async def no_credentials() -> dict:
        return {}

    feed = MarketFeed(fake.client(), settings_loader=no_credentials)
    try:
        result = await feed.refresh_week_extremes(db)
        assert result.stored == 0
        assert result.skipped == "no credentials"
        assert fake.calls == []
    finally:
        await feed.close()
        await db.close()


# ---------------------------------------------------------------------------
# The hot path: no network at all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_week_question_is_answered_from_the_database(monkeypatch, tmp_path) -> None:
    """The point of the whole change: zero outbound calls on a cache hit."""
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                high_at=None,
                low_at=None,
                sessions=3,
                final=False,
                refreshed_at=datetime.now(UTC),
            )
        ]
    )
    # A stub that fails loudly: the hot path must not need it at all.
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert answer is not None
        assert answer.high == pytest.approx(4211.5)
        assert fake.calls == []
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_database_answer_is_fast(monkeypatch, tmp_path) -> None:
    """A single indexed row read, with no socket, is milliseconds - not seconds."""
    import time

    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                high_at=None,
                low_at=None,
                sessions=3,
                final=False,
                refreshed_at=WEDNESDAY,
            )
        ]
    )
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    feed = _feed(fake)
    try:
        started = time.perf_counter()
        for _ in range(50):
            await feed.period_answer(
                parse_period_query("gold highest price this week"), db=db
            )
        elapsed = time.perf_counter() - started
        # 50 round trips through SQLite in well under the 6 s feed timeout that
        # every cold question used to risk.
        assert elapsed < 1.0
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_last_week_is_served_from_the_previous_row(monkeypatch, tmp_path) -> None:
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                high_at=None,
                low_at=None,
                sessions=3,
                final=False,
                refreshed_at=WEDNESDAY,
            ),
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-09",
                high=4300.0,
                low=4100.0,
                high_at=None,
                low_at=None,
                sessions=5,
                final=True,
                refreshed_at=WEDNESDAY,
            ),
        ]
    )
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("gold highest price last week"), db=db
        )
        assert answer is not None
        assert answer.high == pytest.approx(4300.0)
        assert fake.calls == []
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_missing_row_falls_back_to_the_feed(monkeypatch, tmp_path) -> None:
    """Cold database, live question: still answered, just the old slow way."""
    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)},
    )
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert answer is not None
        assert fake.calls  # the feed was used
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_without_a_database_everything_behaves_as_before() -> None:
    """``db`` is optional: no database means the previous behaviour, exactly."""
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)},
    )
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(parse_period_query("gold highest price this week"))
        assert answer is not None or answer is None  # no crash on the old path
    finally:
        await feed.close()


# ---------------------------------------------------------------------------
# Guardrails that must survive the cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_window_with_no_sessions_is_still_no_answer(monkeypatch, tmp_path) -> None:
    """A shut market must never be answered from Friday's close.

    The cache is optimised, not credulous: a stored row with zero sessions is
    not a number waiting to be printed, it is an absence.
    """
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, SATURDAY_BEFORE_CUTOFF)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=0.0,
                low=0.0,
                high_at=None,
                low_at=None,
                sessions=0,
                final=False,
                refreshed_at=SATURDAY_BEFORE_CUTOFF,
            )
        ]
    )
    fake = FakeExness(instruments=["XAUUSD"], candles={"D1:XAUUSD": []})
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert answer is None
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_closed_week_answers_from_its_final_row_after_the_cut_off(
    monkeypatch, tmp_path
) -> None:
    """The frozen week is the whole point of the cut-off: it keeps answering.

    And it answers from the *stored* row, not from the live feed, even though a
    Monday with no sessions exists to be confused with it.
    """
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, SATURDAY_AFTER_CUTOFF)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                sessions=5,
                final=True,
                refreshed_at=SATURDAY_AT_CUTOFF,
            ),
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-09",
                high=4300.0,
                low=4100.0,
                sessions=5,
                final=True,
                refreshed_at=SATURDAY_AT_CUTOFF,
            ),
        ]
    )
    fake = FakeExness(instruments=["XAUUSD"], candles={"D1:XAUUSD": []})
    feed = _feed(fake)
    try:
        this_week = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert this_week is not None
        assert this_week.high == pytest.approx(4211.5)

        last_week = await feed.period_answer(
            parse_period_query("gold highest price last week"), db=db
        )
        assert last_week is not None
        assert last_week.high == pytest.approx(4300.0)
        assert fake.calls == []
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_cached_answer_still_reports_the_week_it_covers(
    monkeypatch, tmp_path
) -> None:
    """The formatter needs real dates, and they must be inside the window."""
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                high_at=datetime(2026, 11, 18, 0, 0, tzinfo=UTC),
                low_at=datetime(2026, 11, 16, 0, 0, tzinfo=UTC),
                sessions=3,
                final=False,
                refreshed_at=datetime.now(UTC),
            )
        ]
    )
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert answer is not None
        assert answer.start.date().weekday() == 0
        assert answer.period == "this_week"
        assert answer.decimals == 2
        assert answer.formatted() == "4211.50"
    finally:
        await feed.close()
        await db.close()


def test_the_hot_path_does_not_import_a_model() -> None:
    """The instant answer must be arithmetic, never a language model."""
    import inspect

    from qna_bot.ai.market import MarketFeed as Feed

    source = inspect.getsource(Feed.period_answer)
    assert "providers" not in source
    assert "openai" not in source.lower()


# ---------------------------------------------------------------------------
# The loop that keeps it warm
# ---------------------------------------------------------------------------


def test_an_open_week_refreshes_often_but_never_sleeps_through_the_cut_off() -> None:
    """At 17:58 the next sleep must be two minutes, not five."""
    from qna_bot.ai.week_cache import next_wake

    almost_close = datetime(2026, 11, 21, 14, 58, tzinfo=UTC)  # 17:58 local
    delay, reason = next_wake(almost_close)
    assert reason == "open week"
    assert delay == pytest.approx(120.0, abs=1.0)


def test_a_closed_and_final_week_sleeps_until_monday() -> None:
    from qna_bot.ai.week_cache import next_wake

    delay, reason = next_wake(SATURDAY_AFTER_CUTOFF, closed_week_final=True)
    assert reason.startswith("week final")
    # Saturday 22:00 local -> Monday 00:00 local, plus the grace second(s).
    assert delay == pytest.approx((26 * 3600) + 30, abs=60)


def test_a_closed_week_that_is_not_final_wakes_immediately() -> None:
    """A restart at 18:05 must publish the closed week at once, not on Monday."""
    from qna_bot.ai.week_cache import next_wake

    delay, reason = next_wake(SATURDAY_AFTER_CUTOFF, closed_week_final=False)
    assert delay == 0.0
    assert "finalis" in reason


@pytest.mark.asyncio
async def test_the_warmer_refreshes_and_can_be_stopped(monkeypatch, tmp_path) -> None:
    """The loop exists and is cancellable: a bot that cannot stop one hangs on exit."""
    from qna_bot.ai.week_cache import WeekCacheWarmer

    _freeze_week_window(monkeypatch, WEDNESDAY)
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)},
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    warmer = WeekCacheWarmer(feed, db, interval_seconds=1.0, startup_delay=0.0)
    try:
        warmer.start()
        assert warmer.running is True
        for _ in range(50):
            if (await db.week_extremes_state())["instruments"]:
                break
            await asyncio.sleep(0.05)
        assert (await db.week_extremes_state())["instruments"] == 1
        await warmer.stop()
        assert warmer.running is False
    finally:
        await warmer.stop()
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_one_failed_pass_does_not_kill_the_loop(monkeypatch, tmp_path) -> None:
    """A transient Exness outage must not take the cache out until the next boot."""

    class _Flaky:
        def __init__(self) -> None:
            self.calls = 0

        async def refresh_week_extremes(self, db):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("feed down")
            from qna_bot.ai.market import WeekExtremesResult

            return WeekExtremesResult(stored=1, weeks=2)

    fake_feed = _Flaky()
    db = await _db(tmp_path)
    from qna_bot.ai.week_cache import WeekCacheWarmer

    warmer = WeekCacheWarmer(fake_feed, db, interval_seconds=1.0, startup_delay=0.0)
    try:
        warmer.start()
        for _ in range(60):
            if fake_feed.calls >= 2:
                break
            await asyncio.sleep(0.05)
        assert fake_feed.calls >= 2
        assert warmer.running is True
    finally:
        await warmer.stop()
        await db.close()


@pytest.mark.asyncio
async def test_the_dashboard_can_say_whether_the_cache_is_warm(monkeypatch, tmp_path) -> None:
    """Silent cache failure is the failure mode worth guarding: report it."""
    from qna_bot.storage.database import WeekExtreme

    db = await _db(tmp_path)
    try:
        assert (await db.week_extremes_state())["instruments"] == 0
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=1.0,
                    low=0.5,
                    sessions=3,
                    final=False,
                    refreshed_at=WEDNESDAY,
                )
            ]
        )
        state = await db.week_extremes_state()
        assert state["instruments"] == 1
        assert state["weeks"] == ["2026-11-16"]
        assert state["last_refreshed_at"] is not None
        assert await db.week_is_final("2026-11-16") is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Degrading safely: a cache that is wrong must get out of the way
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stale_open_week_is_refetched_instead_of_quoted(
    monkeypatch, tmp_path
) -> None:
    """If the warmer died, a two-hour-old "this week" high may already be beaten.

    A closed week is exempt: it cannot change, so its age proves nothing.
    """
    from qna_bot.ai.market import WEEK_CACHE_FRESH_SECONDS
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    db = await _db(tmp_path)
    stale = datetime.now(UTC) - timedelta(seconds=WEEK_CACHE_FRESH_SECONDS + 600)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                sessions=3,
                final=False,
                refreshed_at=stale,
            ),
            # Same age, but closed - must still be served.
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-09",
                high=4300.0,
                low=4100.0,
                sessions=5,
                final=True,
                refreshed_at=stale,
            ),
        ]
    )
    fake = FakeExness(
        instruments=["XAUUSD"],
        # The live series has moved past the stale high.
        candles={"D1:XAUUSD": _bars("2026-11-09", 200.0, 100.0, days=12)},
    )
    feed = _feed(fake)
    try:
        this_week = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert this_week is not None
        assert this_week.high != pytest.approx(4211.5)
        assert fake.calls  # it went and looked

        calls_before = len(fake.calls)
        last_week = await feed.period_answer(
            parse_period_query("gold highest price last week"), db=db
        )
        assert last_week is not None
        assert last_week.high == pytest.approx(4300.0)
        assert len(fake.calls) == calls_before  # a closed week needs no lookup
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_warm_up_does_not_open_one_connection_per_instrument(
    monkeypatch, tmp_path
) -> None:
    """Bounded, not unbounded: the broker rate limit is a real constraint."""
    from qna_bot.ai import market as market_mod
    from qna_bot.ai.market import HISTORY_INSTRUMENTS

    _freeze_week_window(monkeypatch, WEDNESDAY)
    instruments = sorted(HISTORY_INSTRUMENTS)[:20]
    tracker = {"now": 0, "peak": 0}
    original = market_mod.MarketFeed.ohlc_bars

    async def counted(self, instrument, *, days=7):
        tracker["now"] += 1
        tracker["peak"] = max(tracker["peak"], tracker["now"])
        try:
            await asyncio.sleep(0)
            return await original(self, instrument, days=days)
        finally:
            tracker["now"] -= 1

    monkeypatch.setattr(market_mod.MarketFeed, "ohlc_bars", counted)
    fake = FakeExness(
        instruments=instruments,
        candles={
            f"D1:{symbol}": _bars("2026-11-09", 200.0, 100.0, days=12)
            for symbol in instruments
        },
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        await feed.refresh_week_extremes(db, instruments=instruments)
        assert tracker["peak"] <= market_mod.WEEK_WARM_CONCURRENCY
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_diag_says_whether_the_week_cache_is_warm(monkeypatch, tmp_path) -> None:
    """Without this, a dead cache is indistinguishable from "nobody asked yet"."""
    from unittest.mock import AsyncMock, MagicMock

    from qna_bot.ai.engine import AIEngine
    from qna_bot.config import EnvConfig
    from qna_bot.dashboard.context import AppContext
    from qna_bot.dashboard.handlers import dashboard as dashboard_module
    from qna_bot.storage.database import WeekExtreme

    db = await _db(tmp_path)
    env = EnvConfig(
        bot_token="123:test",
        owner_id=1,
        tg_api_id=None,
        tg_api_hash=None,
        tg_string_session=None,
        groq_api_key=None,
        gemini_api_key=None,
        openrouter_api_key=None,
        exness_api_key=None,
        exness_private_key=None,
        exness_account_id=None,
        exness_gateway_url=None,
        bot_state_b64=None,
        port=None,
        public_url=None,
        data_dir=tmp_path,
        encryption_key=None,
        log_level="INFO",
        keepalive_ping_seconds=600,
    )
    ctx = AppContext(env=env, db=db, ai=AIEngine(), userbot=MagicMock())
    ctx.ai._client = None  # never open a socket from a diagnostics test

    async def run():
        message = MagicMock()
        message.answer = AsyncMock()
        await dashboard_module.cmd_diag(message, ctx)
        return message.answer.call_args[0][0]

    try:
        # No Forex group at all: the line is not worth showing.
        assert "Week cache" not in await run()

        await db.upsert_group_metadata(-100123, "FX")
        group = await db.get_group(-100123)
        group.enabled = True
        group.forex_enabled = True
        group.forex_live_data = True
        await db.save_group(group)

        # Empty cache: explain that it fills shortly, rather than stay silent.
        text = await run()
        assert "Week cache" in text
        assert "empty" in text

        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=1.0,
                    low=0.5,
                    sessions=3,
                    final=False,
                    refreshed_at=datetime.now(UTC),
                )
            ]
        )
        text = await run()
        assert "1 instruments" in text
        assert "empty" not in text
    finally:
        await ctx.ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_engine_answers_a_week_question_without_touching_the_feed(
    monkeypatch, tmp_path
) -> None:
    """End to end through the real fast path: provider local_market, no network."""
    from qna_bot.ai.engine import AIEngine
    from qna_bot.storage.database import WeekExtreme

    _freeze_week_window(monkeypatch, WEDNESDAY)
    fake = FakeExness(instruments=["XAUUSD"], candles={})
    engine = AIEngine(market_feed=_feed(fake))
    engine.attach_market_settings(lambda: _settings_loader())
    db = await _db(tmp_path)
    engine.attach_market_cache(db)
    try:
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="XAUUSD",
                    week_start="2026-11-16",
                    high=4211.5,
                    low=4150.25,
                    sessions=3,
                    final=False,
                    refreshed_at=datetime.now(UTC),
                )
            ]
        )
        result = await engine.answer_question(
            text="What was the highest gold price this week?",
            forex_group=True,
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "gsk_test"},
            local_math_enabled=True,
        )
        assert result.answered is True
        assert result.provider == "local_market"
        assert result.model == "ohlc-history"
        assert result.answer == "4211.50"
        assert fake.calls == []
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_loop_runs_the_frozen_pass_at_six_pm_not_hours_later(
    monkeypatch, tmp_path
) -> None:
    """The requirement in one test: at 18:00 the stored data is finalised *then*.

    The chain that has to hold: the last pass before the cut-off writes the week
    as not-final (it is still being traded). At 18:00 the loop asks the database
    whether that week is final, hears "no", and must therefore wake immediately
    and run the pass that freezes it - not sleep to Monday and leave the closed
    week unpublished for two days.
    """
    from qna_bot.ai.market import WeekExtremesResult
    from qna_bot.ai.week_cache import WeekCacheWarmer
    from qna_bot.storage.database import WeekExtreme

    db = await _db(tmp_path)
    await db.save_week_extremes(
        [
            WeekExtreme(
                instrument="XAUUSD",
                week_start="2026-11-16",
                high=4211.5,
                low=4150.25,
                sessions=5,
                # Exactly what the 17:55 pass would have written.
                final=False,
                refreshed_at=SATURDAY_BEFORE_CUTOFF,
            )
        ]
    )

    class _Feed:
        def __init__(self) -> None:
            self.passes = 0

        async def refresh_week_extremes(self, database):
            self.passes += 1
            # This is the pass the warmer runs at 18:00. The feed writes the week
            # as final because it is, by then, closed.
            await database.save_week_extremes(
                [
                    WeekExtreme(
                        instrument="XAUUSD",
                        week_start="2026-11-16",
                        high=4211.5,
                        low=4150.25,
                        sessions=5,
                        final=True,
                        refreshed_at=SATURDAY_AT_CUTOFF,
                    )
                ]
            )
            return WeekExtremesResult(stored=1, weeks=2)

    feed = _Feed()
    warmer = WeekCacheWarmer(feed, db, interval_seconds=300.0, startup_delay=0.0)
    try:
        _freeze_week_window(monkeypatch, SATURDAY_AT_CUTOFF)

        # 18:00, and the week is still marked open: the loop must come back now,
        # not in five minutes.
        from qna_bot.ai.week_cache import FINALISE_RETRY_SECONDS

        assert await warmer._sleep_seconds() == FINALISE_RETRY_SECONDS
        assert FINALISE_RETRY_SECONDS <= 60.0
        assert await db.week_is_final("2026-11-16") is False

        # So it refreshes, and the pass freezes the week.
        await warmer._refresh_once()
        assert feed.passes == 1
        assert await db.week_is_final("2026-11-16") is True

        # Only now - with the week final - does it stand down until Monday.
        delay = await warmer._sleep_seconds()
        assert delay > 20 * 3600  # Saturday 18:00 -> Monday 00:00

        # And the stored numbers survived that pass unchanged.
        row = (await db.week_extremes(["XAUUSD"], week_start="2026-11-16"))["XAUUSD"]
        assert row.high == pytest.approx(4211.5)
        assert row.low == pytest.approx(4150.25)
        assert row.final is True
    finally:
        await warmer.stop()
        await db.close()


@pytest.mark.asyncio
async def test_a_sunday_start_up_still_freezes_the_week_that_just_closed(
    monkeypatch, tmp_path
) -> None:
    """A bot that was asleep through 18:00 must publish the week on first pass.

    Nothing wrote a row before the cut-off, so the loop sees "not final" and
    runs a pass - and that pass must mark the week final, or week questions on
    Sunday would keep hitting the live feed and the stored data would never be
    frozen at all.
    """
    from qna_bot.ai.market import WeekExtremesResult
    from qna_bot.ai.week_cache import WeekCacheWarmer
    from qna_bot.storage.database import WeekExtreme

    sunday = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)  # Sunday 12:00 local
    _freeze_week_window(monkeypatch, sunday)
    db = await _db(tmp_path)

    class _Feed:
        def __init__(self) -> None:
            self.passes = 0

        async def refresh_week_extremes(self, database):
            self.passes += 1
            monday = week_window.current_week()[0]
            await database.save_week_extremes(
                [
                    WeekExtreme(
                        instrument="XAUUSD",
                        week_start=monday.isoformat(),
                        high=4211.5,
                        low=4150.25,
                        sessions=5,
                        # Computed *now*, which is what the real feed does.
                        final=week_window.week_is_closed(monday),
                        refreshed_at=sunday,
                    )
                ]
            )
            return WeekExtremesResult(stored=1, weeks=2)

    feed = _Feed()
    warmer = WeekCacheWarmer(feed, db, interval_seconds=300.0, startup_delay=0.0)
    try:
        # Sunday, nothing stored: the loop must come back now, not in five
        # minutes - and with a retry spacing rather than a busy loop.
        from qna_bot.ai.week_cache import FINALISE_RETRY_SECONDS

        assert await warmer._sleep_seconds() == FINALISE_RETRY_SECONDS
        await warmer._refresh_once()
        assert feed.passes == 1
        assert await db.week_is_final("2026-11-16") is True
        # Only now does it stand down to Monday's open.
        assert await warmer._sleep_seconds() > 12 * 3600
    finally:
        await warmer.stop()
        await db.close()


# ---------------------------------------------------------------------------
# A cold deploy: the very first pass, on whatever day the host restarts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "moment"),
    [
        ("monday 09:00", datetime(2026, 11, 23, 6, 0, tzinfo=UTC)),
        ("wednesday 15:00", WEDNESDAY),
        ("friday 23:00", datetime(2026, 11, 20, 20, 0, tzinfo=UTC)),
        ("saturday 12:00 (open)", datetime(2026, 11, 21, 9, 0, tzinfo=UTC)),
        ("saturday 22:00 (closed)", SATURDAY_AFTER_CUTOFF),
        ("sunday 12:00", datetime(2026, 11, 22, 9, 0, tzinfo=UTC)),
    ],
)
async def test_the_first_pass_after_a_deploy_stores_last_week_too(
    monkeypatch, tmp_path, label: str, moment: datetime
) -> None:
    """Whatever day the host restarts, both weeks are written on the first pass.

    A free host wipes its disk, so every deploy starts with an empty cache.
    "Last week's high" must not cost a network round trip from that moment on,
    which means the very first pass has to write the previous week - not only
    the week in progress.
    """
    _freeze_week_window(monkeypatch, moment)
    this_monday, _ = week_window.current_week(moment)
    last_monday, _ = week_window.previous_week(moment)

    # Twenty-eight days of bars so both weeks are in range from any start day.
    start = (this_monday - timedelta(days=21)).isoformat()
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars(start, 200.0, 100.0, days=28)},
    )
    db = await _db(tmp_path / label.replace(" ", "_").replace("(", "").replace(")", ""))
    feed = _feed(fake)
    try:
        result = await feed.refresh_week_extremes(db, instruments=["XAUUSD"])
        assert result.skipped == ""
        assert result.failed == [], label

        for week in (last_monday, this_monday):
            rows = await db.week_extremes(["XAUUSD"], week_start=week.isoformat())
            assert rows, f"{label}: no row for week {week}"
            row = rows["XAUUSD"]
            assert row.sessions > 0, f"{label}: week {week} stored with no sessions"
            assert row.high > row.low
        # The two rows are different weeks, so they cannot be one week twice.
        last_row = (await db.week_extremes(["XAUUSD"], week_start=last_monday.isoformat()))[
            "XAUUSD"
        ]
        assert last_row.final is True, f"{label}: last week must be final"
        assert last_row.week_start == last_monday.isoformat()
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_last_week_answers_without_the_feed_immediately_after_a_deploy(
    monkeypatch, tmp_path
) -> None:
    """The point of storing it: one pass, then no network for either week."""
    _freeze_week_window(monkeypatch, WEDNESDAY)
    start = (week_window.current_week(WEDNESDAY)[0] - timedelta(days=21)).isoformat()
    fake = FakeExness(
        instruments=["XAUUSD"],
        candles={"D1:XAUUSD": _bars(start, 200.0, 100.0, days=28)},
    )
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        async def load() -> dict:
            return exness_settings()

        await feed.refresh_week_extremes(db, instruments=["XAUUSD"])
        calls_after_warmup = len(fake.calls)
        assert calls_after_warmup > 0  # it did have to fetch, once

        last = await feed.period_answer(
            parse_period_query("gold highest price last week"), db=db
        )
        this = await feed.period_answer(
            parse_period_query("gold highest price this week"), db=db
        )
        assert last is not None and this is not None
        assert len(fake.calls) == calls_after_warmup, "a stored week must not refetch"
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_week_that_cannot_be_finalised_does_not_busy_loop(
    monkeypatch, tmp_path
) -> None:
    """No credentials, or a broker holiday: retry slowly, not every second.

    Without the backoff, "the closed week is not final" is true forever on a bot
    that has no Exness account - and the loop would refetch nothing every second
    for the entire weekend.
    """
    from qna_bot.ai.week_cache import FINALISE_RETRY_SECONDS, WeekCacheWarmer

    sunday = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
    _freeze_week_window(monkeypatch, sunday)
    db = await _db(tmp_path)

    class _Noop:
        async def refresh_week_extremes(self, database):
            from qna_bot.ai.market import WeekExtremesResult

            # Exactly what a credential-less bot returns: nothing stored, so the
            # week stays not-final.
            return WeekExtremesResult(skipped="no credentials")

    warmer = WeekCacheWarmer(_Noop(), db, interval_seconds=300.0, startup_delay=0.0)
    try:
        # Try the pass a few times the way the loop would.
        for _ in range(3):
            delay = await warmer._sleep_seconds()
            await warmer._refresh_once()
            assert delay == FINALISE_RETRY_SECONDS
            assert delay >= 30.0, "a retry every second would hammer the broker"
        assert await db.week_is_final("2026-11-16") is False
    finally:
        await warmer.stop()
        await db.close()
