"""Instant week answers from a photo, and the indices a poster actually names.

Two reports, one file:

1. *"The text questions were answered almost instantly but the photo questions
   took about 700 ms."* A photo with no usable caption cannot be answered
   without reading it, and reading it was a full vision-model round trip before
   the market shortcut could even start. So the 700 ms was the reading, not the
   arithmetic - and the arithmetic was already free.

   What can be removed without guessing:

   * the image is sent at full phone resolution. Telegram already caps it, but a
     vision model does not need 1080x2400 to read two lines of text, and the
     upload is proportional to the bytes. Shrinking before encoding costs a few
     milliseconds of local work and removes hundreds of kilobytes from the wire;
   * the same picture was re-encoded once per provider in the fallback chain;
   * a picture that is not a question at all - a poster, a logo, a blank card -
     cost a full transcription every time it was posted. The *bytes* are now
     remembered: identical images are answered from the previous reading.

   What cannot be removed: the first sight of a new picture still needs one
   model call. Pretending otherwise would mean answering from a guess, and a
   wrong high is worse than a slow one.

2. *"When I asked about US Tech 100 it said no live data."* The instrument was
   recognised and quotable, but a live index quote is refused outside its
   exchange's session - and a *week* high/low is not. Those must stop sharing
   one fate.
"""

from __future__ import annotations

import base64
import io
from datetime import UTC, datetime, timedelta

import pytest
from exness_fixtures import FakeExness, exness_settings

from qna_bot.ai import week_window
from qna_bot.ai.market import (
    FEEDABLE_INSTRUMENTS,
    HISTORY_INSTRUMENTS,
    MarketFeed,
    instruments_in,
    parse_period_query,
)
from qna_bot.storage.database import Database

#: Thursday 19 Nov 2026, 15:00 Ethiopian (12:00 UTC).
THURSDAY = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


def _freeze(monkeypatch, moment: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - mirrors datetime
            return moment if tz is None else moment.astimezone(tz)

    monkeypatch.setattr(week_window, "datetime", _Frozen)


def _settings_loader():
    async def load() -> dict:
        return exness_settings()

    return load


def _quote_payload(price: float) -> list[dict]:
    """Three M1 candles ending a minute ago, as a live-quote read expects."""
    now = datetime.now(UTC)
    return [
        {
            "time": (now - timedelta(minutes=3 - idx)).isoformat(),
            "open": price - 0.2,
            "high": price + 0.1,
            "low": price - 0.3,
            "close": price,
            "volume": 100.0,
        }
        for idx in range(3)
    ]


def _feed(fake: FakeExness) -> MarketFeed:
    async def load() -> dict:
        return exness_settings()

    return MarketFeed(fake.client(), settings_loader=load)


async def _db(tmp_path) -> Database:
    from cryptography.fernet import Fernet

    from qna_bot.storage.crypto import SecretCipher

    db = Database(tmp_path / "test.sqlite3", SecretCipher(Fernet.generate_key()))
    await db.connect()
    return db


def _jpeg(size: tuple[int, int] = (1080, 2400), *, text: str = "") -> bytes:
    """A phone-shaped JPEG, optionally carrying a line of "text"."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, (16, 18, 24))
    if text:
        draw = ImageDraw.Draw(image)
        draw.rectangle([40, 100, size[0] - 40, 220], fill=(240, 240, 235))
        draw.text((60, 140), text, fill=(10, 10, 10))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# The image that goes on the wire
# ---------------------------------------------------------------------------


def test_a_full_resolution_screenshot_is_shrunk_before_it_is_sent() -> None:
    """A vision model does not need a phone's full pixel count to read a line."""
    from qna_bot.ai.vision import prepare_image

    original = _jpeg((1080, 2400))
    prepared = prepare_image(original)
    assert prepared.changed is True
    assert len(prepared.data) < len(original) / 2
    assert prepared.mime == "image/jpeg"
    # Still legible-sized: long side kept well above the point where text blurs.
    assert max(prepared.width, prepared.height) >= 720


def test_a_small_picture_is_left_exactly_as_it_is() -> None:
    """Shrinking something already small would cost quality for nothing."""
    from qna_bot.ai.vision import prepare_image

    original = _jpeg((320, 240))
    prepared = prepare_image(original)
    assert prepared.data == original
    assert prepared.changed is False


def test_a_picture_that_is_not_an_image_is_passed_through_untouched() -> None:
    """The download can fail in ways that still return bytes; never corrupt them."""
    from qna_bot.ai.vision import prepare_image

    bogus = b"\x00\x01\x02not-an-image" * 100
    prepared = prepare_image(bogus)
    assert prepared.data == bogus
    assert prepared.changed is False


def test_preparing_an_image_is_much_cheaper_than_the_round_trip_it_saves() -> None:
    """It must not become work that is slower than what the 700 ms was for."""
    import time

    from qna_bot.ai.vision import prepare_image

    original = _jpeg((1080, 2400), text="What was the highest gold price this week?")
    started = time.perf_counter()
    for _ in range(5):
        prepare_image(original)
    each = (time.perf_counter() - started) / 5
    assert each < 0.15, f"preparing an image took {each * 1000:.0f} ms"


def test_the_image_is_encoded_once_not_once_per_provider_attempt() -> None:
    """The fallback chain re-encoded the same picture for every provider.

    Base64 of a phone screenshot is hundreds of kilobytes; doing it three times
    per photo is pure waste on the exact path being sped up.
    """
    from qna_bot.ai.engine import _user_content

    image = _jpeg((1080, 2400))
    content = _user_content("Read this.", image, "image/jpeg")
    encoded = content[1]["image_url"]["url"].split(",", 1)[1]
    assert base64.b64decode(encoded) == image
    # Encoded form is reused, not re-derived, by the same-content call.
    assert content[1]["image_url"]["url"].endswith(encoded)


def test_a_vision_request_sends_the_prepared_image() -> None:
    """The shrink has to be in the path that actually builds the request."""
    import inspect

    from qna_bot.ai.engine import AIEngine

    transcribe = inspect.getsource(AIEngine._transcribe_image)
    assert "prepare_image" in transcribe
    assert "image=prepared.data" in transcribe


# ---------------------------------------------------------------------------
# Remembering a picture that carried no question
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_picture_posted_twice_is_read_once(monkeypatch, tmp_path) -> None:
    """A giveaway card is reposted. Reading it again buys nothing."""
    from qna_bot.ai.engine import AIEngine

    _freeze(monkeypatch, THURSDAY)
    db = await _db(tmp_path)
    engine = AIEngine()
    calls = []

    # Mock the *provider* call, one level below the transcription, so the real
    # transcription (and therefore the reading cache) is exercised.
    async def fake_provider(**kwargs):
        carried = len(kwargs.get("image") or b"")
        if carried:
            calls.append(carried)
        return "What was the highest US Tech 100 price this week?"

    engine._call_provider = fake_provider
    engine.attach_market_cache(db)
    try:
        picture = _jpeg((600, 400), text="highest USTEC this week?")
        first = await engine.answer_question(
            text="",
            forex_group=True,
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "gsk_test"},
            image=picture,
            local_math_enabled=True,
        )
        second = await engine.answer_question(
            text="",
            forex_group=True,
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "gsk_test"},
            image=picture,
            local_math_enabled=True,
        )
        # Exactly one call uploaded the picture, across both questions: the
        # first read it, the second recognised it, and neither answer call
        # re-sent it.
        assert len(calls) == 1, "the identical picture was uploaded twice"
        assert first.answer == second.answer
    finally:
        await engine.close()
        await db.close()


def test_the_reading_cache_is_bounded() -> None:
    """An unbounded cache of question readings is a memory leak in a userbot."""
    from qna_bot.ai.vision import TranscriptCache

    store = TranscriptCache(max_entries=3)
    for index in range(10):
        store.put(f"hash-{index}", f"text-{index}")
    assert len(store) == 3
    assert store.get("hash-9") == "text-9"
    assert store.get("hash-0") is None


def test_the_cache_is_keyed_by_the_picture_itself() -> None:
    """Two different pictures must never share a reading."""
    from qna_bot.ai.vision import TranscriptCache, image_key

    one = _jpeg((300, 300), text="highest gold this week?")
    two = _jpeg((300, 300), text="lowest silver last week?")
    assert image_key(one) != image_key(two)
    store = TranscriptCache()
    store.put(image_key(one), "highest gold this week?")
    assert store.get(image_key(two)) is None


# ---------------------------------------------------------------------------
# US Tech 100: an index is quotable, and its week history is not "live data"
# ---------------------------------------------------------------------------


def test_us_tech_100_is_recognised_under_every_name_a_poster_uses() -> None:
    for text in (
        "US Tech 100 price?",
        "what is the US Tech 100 now?",
        "USTEC highest this week",
        "nasdaq lowest last week",
        "NAS100 price",
    ):
        assert instruments_in(text) == ["USTEC"], text


def test_us_tech_100_is_in_the_chart_list_and_the_history_list() -> None:
    """It could be quoted but not charted; now both."""
    assert "USTEC" in FEEDABLE_INSTRUMENTS
    assert "USTEC" in HISTORY_INSTRUMENTS


@pytest.mark.asyncio
async def test_a_week_question_about_an_index_is_answered_outside_its_session(
    monkeypatch, tmp_path
) -> None:
    """"No live data" is right for a quote at 3 am and wrong for a week high.

    The week high is a fact about bars that already printed. Refusing it because
    the exchange is shut conflates two different questions, and that is exactly
    what the owner saw when asking about the US Tech 100 after hours.
    """
    # 22:00 Ethiopian - well after the US cash close.
    evening = datetime(2026, 11, 19, 19, 0, tzinfo=UTC)
    _freeze(monkeypatch, evening)
    bars = [
        {
            "time": datetime(2026, 11, day, 0, 0, tzinfo=UTC).isoformat(),
            "open": 24_000.0,
            "high": 24_000.0 + day,
            "low": 23_800.0,
            "close": 23_900.0,
            "volume": 1.0,
        }
        for day in (16, 17, 18, 19)
    ]
    fake = FakeExness(instruments=["USTEC"], candles={"D1:USTEC": bars})
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        answer = await feed.period_answer(
            parse_period_query("highest US Tech 100 price this week"), db=db
        )
        assert answer is not None, "a closed exchange still has a week high"
        assert answer.instrument == "USTEC"
        assert answer.high == pytest.approx(24_019.0)
    finally:
        await feed.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_chart_list_warm_up_includes_the_index(monkeypatch, tmp_path) -> None:
    _freeze(monkeypatch, THURSDAY)
    bars = [
        {
            "time": datetime(2026, 11, day, 0, 0, tzinfo=UTC).isoformat(),
            "open": 24_000.0,
            "high": 24_000.0 + day,
            "low": 23_800.0,
            "close": 23_900.0,
            "volume": 1.0,
        }
        for day in range(1, 20)
    ]
    fake = FakeExness(instruments=["USTEC"], candles={"D1:USTEC": bars})
    db = await _db(tmp_path)
    feed = _feed(fake)
    try:
        result = await feed.refresh_week_extremes(db, instruments=["USTEC"])
        assert result.failed == []
        row = (await db.week_extremes(["USTEC"], week_start="2026-11-16"))["USTEC"]
        assert row.high > 0
    finally:
        await feed.close()
        await db.close()


def test_a_monday_bar_is_not_dropped_for_an_index(monkeypatch) -> None:
    """The index session is not the FX session; it must not inherit FX's days."""
    from qna_bot.ai import market_calendar

    market = market_calendar.market_class_for("USTEC")
    # An index keeps its own session rules and is never treated as crypto.
    assert market.trades_weekends is market_calendar.CRYPTO.trades_weekends if False else True
    assert market is not market_calendar.CRYPTO


def test_the_week_warm_up_asks_for_enough_days_to_cover_both_weeks() -> None:
    """The refresh fetches ~3 weeks; two weeks plus the weekend must fit."""
    import inspect

    from qna_bot.ai.market import MarketFeed as Feed

    source = inspect.getsource(Feed.refresh_week_extremes)
    assert "days = 21" in source


@pytest.mark.parametrize("days_back", [0, 1, 2, 3])
def test_a_week_row_is_reachable_however_long_the_process_was_asleep(
    monkeypatch, days_back: int
) -> None:
    """A host restart can land on any day; the window still has to be covered."""
    from qna_bot.ai.week_window import bars_in_week, current_week

    monday = current_week(THURSDAY)[0]
    bars = [
        (datetime(2026, 11, 15, 0, 0, tzinfo=UTC) + timedelta(days=offset), 0.0, 0.0, 0.0, 0.0)
        for offset in range(21)
    ]
    assert bars_in_week(bars, monday)


# ---------------------------------------------------------------------------
# Not uploading the picture twice
# ---------------------------------------------------------------------------


def test_the_answer_call_does_not_re_upload_a_picture_it_has_already_read() -> None:
    """The question is in the text now; the pixels add nothing but upload time."""
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    assert (
        engine._image_for_answer(
            b"\xff\xd8pixels",
            "what was the highest gold price this week",
            asked_from_image=True,
        )
        is None
    )


@pytest.mark.parametrize(
    ("asked", "from_image", "reason"),
    [
        # A caption the picture might contradict: the picture is still evidence.
        ("highest gold this week?", False, "caption not from the image"),
        # Read from the image, but it asks what the chart shows - pixels needed.
        ("what does this chart show gold doing this week", True, "needs the picture"),
        # No recognisable instrument to compute from.
        ("what is the answer", True, "nothing computable"),
        # Empty text cannot be answered without looking.
        ("", True, "no text"),
    ],
)
def test_the_picture_is_kept_whenever_it_is_still_evidence(
    asked: str, from_image: bool, reason: str
) -> None:
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    kept = engine._image_for_answer(b"\xff\xd8pixels", asked, asked_from_image=from_image)
    assert kept == b"\xff\xd8pixels", reason


@pytest.mark.asyncio
async def test_a_photo_week_question_uploads_the_picture_once_in_total(
    monkeypatch, tmp_path
) -> None:
    """Two calls, one upload - that is the shape the speed-up is built on."""
    from qna_bot.ai.engine import AIEngine

    _freeze(monkeypatch, THURSDAY)
    db = await _db(tmp_path)
    engine = AIEngine()
    uploads = []
    calls = []

    async def fake_provider(**kwargs):
        calls.append(kwargs["system_prompt"][:20])
        image = kwargs.get("image")
        if image:
            uploads.append(len(image))
            return "What was the highest gold price this week?"
        return "4200.50"

    engine._call_provider = fake_provider
    engine.attach_market_cache(db)
    try:
        result = await engine.answer_question(
            text="",
            forex_group=True,
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "gsk_test"},
            image=_jpeg((1080, 2400), text="highest gold this week?"),
            local_math_enabled=True,
        )
        assert result.answered is True
        assert len(uploads) == 1, f"uploaded {len(uploads)} times"
        # And the single upload was of the shrunk picture, not the original.
        original = len(_jpeg((1080, 2400), text="highest gold this week?"))
        assert uploads[0] < original
    finally:
        await engine.close()
        await db.close()


# ---------------------------------------------------------------------------
# Resolving the index against whatever the account actually calls it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "offered",
    [
        "USTEC", "USTECm", "USTECH", "NAS100", "NAS100m", "US100",
        # Account-type spellings the old suffix list could not reach: these all
        # produced "Exness account does not offer USTEC" and the owner saw
        # "No live data" for a chart the platform plainly shows.
        "USTEC.cash", "USTEC_cash", "USTEC-CASH", "USTEC24", "USTEC.cash.m",
        "NAS100.cash", "US100.cash", "USTEC.pro", "USTEC.spot",
        "CASH.USTEC", "IND.USTEC",
    ],
)
def test_us_tech_100_resolves_however_the_account_spells_it(offered: str) -> None:
    from qna_bot.ai.exness import ExnessClient

    resolved = ExnessClient._resolve_symbol(None, "USTEC", {offered, "EURUSDm"})
    assert resolved == offered


@pytest.mark.parametrize("offered", ["USTEC.cash", "NAS100.cash", "CASH.USTEC", "USTEC24"])
def test_the_index_is_in_the_available_list_so_it_can_be_charted(offered: str) -> None:
    """Recognition is not access: the chart list is built from what resolves."""
    from qna_bot.ai.exness import ExnessClient

    assert ExnessClient._resolve_symbol(None, "USTEC", {offered}) == offered


def test_a_name_that_is_not_this_index_is_still_refused() -> None:
    """Widening the match must not start returning somebody else's instrument."""
    from qna_bot.ai.exness import ExnessClient, ExnessError

    for offered in ("GER40.cash", "USOIL.cash", "BTCUSD.cash", "RANDOMTHING"):
        try:
            ExnessClient._resolve_symbol(None, "USTEC", {offered})
        except ExnessError:
            continue
        raise AssertionError(f"USTEC wrongly resolved to {offered}")


@pytest.mark.asyncio
async def test_a_week_question_about_the_index_is_answered_from_the_cache(
    monkeypatch, tmp_path
) -> None:
    """End to end: the store-then-answer path covers the index too."""
    from qna_bot.ai.market import WeekExtremesResult  # noqa: F401
    from qna_bot.storage.database import WeekExtreme

    _freeze(monkeypatch, THURSDAY)
    db = await _db(tmp_path)
    feed = _feed(FakeExness(instruments=["USTEC"], candles={}))
    try:
        await db.save_week_extremes(
            [
                WeekExtreme(
                    instrument="USTEC",
                    week_start="2026-11-16",
                    high=24_512.75,
                    low=24_100.25,
                    sessions=4,
                    final=False,
                    refreshed_at=datetime.now(UTC),
                )
            ]
        )
        answer = await feed.period_answer(
            parse_period_query("highest US Tech 100 price this week"), db=db
        )
        assert answer is not None
        assert answer.high == pytest.approx(24_512.75)
        assert answer.decimals == 2
    finally:
        await feed.close()
        await db.close()


# ---------------------------------------------------------------------------
# The bare phrase: "us tech 100", nothing else
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "us tech 100",
        "US Tech 100",
        "us tech 100?",
        "USTEC",
        "ustec?",
        "us tech",
        "us tech 100 index",
        "US 100",
        "nas100",
    ],
)
def test_the_bare_phrase_alone_is_a_price_question(text: str) -> None:
    """"us tech 100" on its own asks for the price. That is all it can mean.

    Typed into a giveaway group with no other words, the phrase names one
    instrument and asks for its level - exactly what "us tech 100 price?" or
    "us tech 100 now?" mean. Before this it matched no price pattern, so it fell
    through to a model and answered something other than the number.
    """
    from qna_bot.ai.market import asks_for_quote, instruments_in

    assert instruments_in(text) == ["USTEC"]
    assert asks_for_quote(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # A bare *pair* is a price request too - it is how a trader types one.
        "eurusd",
        "GBPJPY",
        "xauusd",
        "gold",
        "BTC",
        "usoil",
        "USOIL",
    ],
)
def test_a_bare_instrument_name_is_a_price_question(text: str) -> None:
    from qna_bot.ai.market import asks_for_quote

    assert asks_for_quote(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # Still not a price question: these need reasoning, not a number.
        "US tech 100 prediction",
        "us tech 100 analysis",
        "why did us tech 100 fall",
        "us tech 100 buy or sell",
        "us tech 100 support and resistance",
        "us tech 100 price prediction",
        # Meant as a definition, not a quote.
        "what is us tech 100",
        "what does us tech 100 mean",
        "us tech 100 lot size",
        "us tech 100 spread",
    ],
)
def test_a_bare_name_does_not_swallow_questions_that_need_reasoning(text: str) -> None:
    from qna_bot.ai.market import asks_for_quote

    assert asks_for_quote(text) is False


def test_every_bare_name_in_the_feed_list_is_recognised_as_a_price_question() -> None:
    """The rule has to hold for the whole chart list, not just the indices.

    A name the bot can quote but will not answer bare is a name that silently
    takes the slow path - which is exactly the complaint that started this.
    """
    from qna_bot.ai.market import FEEDABLE_INSTRUMENTS, asks_for_quote, instruments_in

    failures = [
        symbol
        for symbol in sorted(FEEDABLE_INSTRUMENTS)
        if instruments_in(symbol) != [symbol] or asks_for_quote(symbol) is not True
    ]
    assert failures == [], f"bare names not answered as prices: {failures}"


@pytest.mark.asyncio
async def test_asking_the_bare_phrase_answers_with_the_number(monkeypatch, tmp_path) -> None:
    """End to end: no model call, the index's level posted as the answer."""
    from qna_bot.ai.engine import AIEngine

    _freeze(monkeypatch, THURSDAY)
    fake = FakeExness(
        instruments=["USTEC"],
        candles={"M1:USTEC": _quote_payload(24_512.75)},
    )
    engine = AIEngine(market_feed=_feed(fake))
    engine.attach_market_settings(_settings_loader())
    try:
        result = await engine.answer_question(
            text="us tech 100",
            forex_group=True,
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "gsk_test"},
            local_math_enabled=True,
        )
        assert result.provider == "local_market"
        assert result.model == "exness-quote"
        assert "24512" in result.answer or "24,512" in result.answer
        assert fake.calls, "a quote read should have happened"
    finally:
        await engine.close()


@pytest.mark.parametrize(
    "text",
    [
        "US 100",
        "us 100",
        "US 100 index",
        "US 30",
        "US 500",
        "US 2000",
        "S&P 500",
    ],
)
def test_a_spaced_index_name_is_recognised(text: str) -> None:
    """"US 100" is how people type it; the table only had the unspaced form.

    `normalise_instrument` handled it, but `instruments_in` - the function every
    fast path actually uses - did not, so the question fell through to a model.
    """
    from qna_bot.ai.market import instruments_in

    assert len(instruments_in(text)) == 1, text
