"""Perceived speed vs logged speed: dispatch must never queue, and the
numbers the owner sees must be the arrival-to-posted time.

Telethon awaits its NewMessage handler inline, so the old registration ran
every download/model wait on the update loop: one slow answer in any chat
delayed every later message everywhere — races included — while the logs
reported only the model call's own milliseconds.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine, AnswerResult
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.manager import UserbotManager

CHAT_ID = -1001234567890
SENDER_ID = 4242


def _event(text: str = "hello", *, msg_id: int = 101):
    event = MagicMock()
    event.out = False
    event.is_private = False
    event.chat_id = CHAT_ID
    event.id = msg_id
    event.sender_id = SENDER_ID
    event.raw_text = text
    event.message.out = False
    event.message.from_id = None
    event.get_sender = AsyncMock()
    sent: list[str] = []
    event.reply = AsyncMock(side_effect=lambda t: sent.append(t))
    event.respond = AsyncMock(side_effect=lambda t: sent.append(t))
    return event, sent


async def _manager(tmp_path):
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    ai = AIEngine()
    mgr = UserbotManager(db, ai)
    group = await db.upsert_group_metadata(CHAT_ID, "Giveaway Arena")
    group.enabled = True
    group.sender_filter = "all"
    group.first_comment_enabled = True
    await db.save_group(group)
    await mgr.reload_cache()
    mgr._global_enabled = True
    return db, ai, mgr


async def _drain(mgr: UserbotManager) -> None:
    for _ in range(200):
        if not mgr._inflight_tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("in-flight message tasks did not drain")


def _spy_log_answer(db: Database) -> list[dict]:
    logged: list[dict] = []
    orig = db.log_answer

    async def spy(**kwargs):
        logged.append(kwargs)
        return await orig(**kwargs)

    db.log_answer = spy  # type: ignore[assignment]
    return logged


@pytest.mark.asyncio
async def test_dispatch_returns_immediately_and_runs_messages_concurrently(tmp_path) -> None:
    """The second message must start while the first is still blocked —
    that queueing is what made races lose to equally-fast models."""
    db, _ai, mgr = await _manager(tmp_path)
    try:
        started: list[int] = []
        gate = asyncio.Event()

        async def slow_worker(event, received_at=None):
            started.append(event.id)
            await gate.wait()

        mgr._on_new_message = slow_worker  # type: ignore[assignment]

        ev1, _ = _event(msg_id=201)
        ev2, _ = _event(msg_id=202)
        await mgr._dispatch_message(ev1)
        await mgr._dispatch_message(ev2)
        await asyncio.sleep(0)  # let both spawned tasks reach the gate
        assert sorted(started) == [201, 202]
        gate.set()
        await _drain(mgr)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_dispatch_dedupes_redelivery_while_inflight(tmp_path) -> None:
    db, _ai, mgr = await _manager(tmp_path)
    try:
        started: list[int] = []
        gate = asyncio.Event()

        async def slow_worker(event, received_at=None):
            started.append(event.id)
            await gate.wait()

        mgr._on_new_message = slow_worker  # type: ignore[assignment]

        ev, _ = _event(msg_id=301)
        await mgr._dispatch_message(ev)
        await mgr._dispatch_message(ev)  # same update delivered twice
        await asyncio.sleep(0)
        assert started == [301]
        gate.set()
        await _drain(mgr)
        assert mgr._inflight_msg_ids == set()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_first_comment_logs_end_to_end_latency_not_zero(tmp_path) -> None:
    """Races used to log latency_ms=0 while the group waited on queueing,
    DB reads and the send itself. The logged number is now arrival->posted."""
    db, _ai, mgr = await _manager(tmp_path)
    try:
        logged = _spy_log_answer(db)
        event, sent = _event("first comment")
        group = await db.get_group(CHAT_ID)
        await mgr._answer_first_comment(
            event,
            group,
            CHAT_ID,
            "first comment",
            (CHAT_ID, 777),
            received_at=time.monotonic() - 0.25,
        )
        assert sent == ["."]
        assert logged[0]["latency_ms"] >= 250
        detail = str(mgr.recent_decisions[-1]["detail"])
        assert "first_comment" in detail and "ms" in detail
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_normal_answer_logs_total_alongside_ai_latency(tmp_path) -> None:
    """The dashboard average now measures what the group experienced:
    arrival to posted, with the model-only time kept in the detail line."""
    db, ai, mgr = await _manager(tmp_path)
    try:
        logged = _spy_log_answer(db)
        ai.answer_question = AsyncMock(  # type: ignore[assignment]
            return_value=AnswerResult(
                answered=True,
                answer="Nairobi",
                provider="groq",
                model="m",
                latency_ms=5,
            )
        )
        event, sent = _event("What is the capital of Kenya?")
        await mgr._on_new_message(event, received_at=time.monotonic() - 0.3)
        assert sent == ["Nairobi"]
        detail = str(mgr.recent_decisions[-1]["detail"])
        assert "end-to-end" in detail
        # The breakdown must show where the non-provider time went: this
        # event was fabricated 300ms in the past, so "pre" carries it.
        assert "pre " in detail and "ai " in detail and "wait " in detail and "send " in detail
        assert logged[0]["latency_ms"] >= 300
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_humans_filter_uses_cached_sender_without_fetch(tmp_path) -> None:
    """The humans-only check needs only the bot flag, which even a cached
    min User carries. Forcing Telethon's get_sender() fetch for it put a
    full Telegram round trip ahead of every answer in that mode."""
    from telethon.tl.types import User

    db, _ai, mgr = await _manager(tmp_path)
    try:
        group = mgr._enabled_groups[CHAT_ID]
        group.sender_filter = "humans"
        event, _sent = _event("What is the capital of Kenya?")
        event.sender = User(id=SENDER_ID, access_hash=123, first_name="Botty", bot=True)
        event.get_sender = AsyncMock(side_effect=AssertionError("must not fetch"))
        await mgr._on_new_message(event)
        event.get_sender.assert_not_awaited()
        assert mgr.recent_decisions[-1]["outcome"] == "skip:is_bot"
    finally:
        await db.close()


def _size(w: int, h: int):
    return SimpleNamespace(w=w, h=h, size=w * h)


def test_download_thumb_picks_smallest_legible_size() -> None:
    """Vision prep caps at 1024px, so downloading the 2560px original only
    moves bytes that are thrown away. The smallest size at/above the cap
    is the download that matters."""
    msg = SimpleNamespace(
        photo=SimpleNamespace(
            sizes=[_size(90, 90), _size(800, 600), _size(1280, 720), _size(2560, 1440)]
        )
    )
    chosen = UserbotManager._download_thumb(msg)
    assert chosen is not None
    assert chosen.w == 1280


def test_download_thumb_falls_back_to_largest_below_cap() -> None:
    small = SimpleNamespace(photo=SimpleNamespace(sizes=[_size(90, 90), _size(800, 600)]))
    assert UserbotManager._download_thumb(small) is None
    assert UserbotManager._download_thumb(SimpleNamespace(photo=None)) is None
    assert UserbotManager._download_thumb(None) is None
