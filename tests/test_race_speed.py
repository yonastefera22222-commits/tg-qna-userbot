"""Both races, measured: nothing waits, nothing extra is fetched, nothing is
uploaded twice.

"Optimise the first comment and first screenshot speed to the maximum
possibility" is three separate promises, and each one is a test here:

* **no delay** - the human delay is not consulted at all, whatever it is set
  to (5 s in every test in this file, because that is the setting a giveaway
  group actually uses);
* **no extra round trip** - resolving the picture a message replies to costs a
  Telegram round trip, and "first comment" / "ss" are exactly the caption-shaped
  texts that used to trigger it *before* the matcher ever ran;
* **no repeated upload** - the screenshot's bytes reach Telegram once per
  picture, not once per ask, and a handle that stops working costs one
  re-upload rather than a missing picture.
"""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from qna_bot.ai.engine import AIEngine, AnswerResult
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.manager import UserbotManager, _uploads_unchanged

CHAT_ID = -1001234567890
SENDER_ID = 4242


def _png(size: tuple[int, int], color: str = "white") -> bytes:
    sink = io.BytesIO()
    Image.new("RGB", size, color).save(sink, "PNG")
    return sink.getvalue()


#: A picture Telethon would upload exactly as stored: RGB, small, readable.
VALID_PNG = _png((64, 64))
#: A different picture that is *also* cacheable - so the test proves the
#: fingerprint, not the size rule, is what forces a re-upload.
OTHER_PNG = _png((64, 64), color="red")
#: Bigger than Telethon's pre-upload resize rule (2560 px on the long side).
OVERSIZED_PNG = _png((3000, 100))

#: What ``client.upload_file`` hands back: a handle, not bytes.
HANDLE = object()

_ids = iter(range(1000, 100000))


async def _manager(tmp_path, *, stored: bytes = VALID_PNG):
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    ai = AIEngine()
    mgr = UserbotManager(db, ai)
    group = await db.upsert_group_metadata(CHAT_ID, "Giveaway Arena")
    group.enabled = True
    group.sender_filter = "all"
    # The setting a giveaway group really has - and the reason speed matters.
    group.human_delay_ms = 5000
    group.first_comment_enabled = True
    group.screenshot_enabled = True
    await db.save_group(group)
    await db.save_screenshot(CHAT_ID, stored, mime="image/png")
    await db.set_provider_key("groq", "k")
    await mgr.reload_cache()
    mgr._global_enabled = True
    return db, ai, mgr


def _event(text: str, *, reply_to: int | None = None):
    event = MagicMock()
    event.out = False
    event.is_private = False
    event.chat_id = CHAT_ID
    event.id = next(_ids)
    event.sender_id = SENDER_ID
    event.raw_text = text
    event.message.from_id = None
    event.message.photo = None
    event.message.document = None
    event.message.reply_to_msg_id = reply_to
    event.get_sender = AsyncMock()
    event.get_reply_message = AsyncMock(return_value=None)
    event.download_media = AsyncMock(return_value=None)
    sent: list[str] = []
    event.reply = AsyncMock(side_effect=lambda t: sent.append(t))
    event.respond = AsyncMock(side_effect=lambda t: sent.append(t))
    event.client = MagicMock()
    event.client.send_file = AsyncMock()
    event.client.upload_file = AsyncMock(return_value=HANDLE)
    return event, sent


# ---------------------------------------------------------------------------
# No extra round trip on the way to a race
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,kind",
    [("first comment", "comment"), ("1st cmt", "comment"), ("ss", "screenshot")],
)
async def test_a_reply_that_is_a_race_signal_costs_no_round_trip(
    tmp_path, text: str, kind: str
) -> None:
    """The reply-picture lookup used to run *before* the matcher.

    Every one of these texts is caption-shaped, so the lookup fired - a full
    Telegram round trip in front of a race measured in milliseconds - and if
    the replied-to message had a picture, the race never fired at all.
    """
    db, ai, mgr = await _manager(tmp_path)
    try:
        event, sent = _event(text, reply_to=777)
        # Any call is the regression: the race must be decided on this
        # message's own words, without asking Telegram anything.
        event.get_reply_message = AsyncMock(side_effect=AssertionError("round trip"))
        event.client.upload_file = AsyncMock(return_value=HANDLE)

        await mgr._on_new_message(event)

        assert event.get_reply_message.await_count == 0
        if kind == "comment":
            assert sent == ["."]
        else:
            assert event.client.send_file.call_count == 1
        await ai.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_reply_that_is_a_question_still_fetches_the_picture(tmp_path) -> None:
    """The lookup was moved, not deleted: the AI path still needs it.

    "what is the answer" under a card is the shape the reply-picture feature
    exists for, and it must keep resolving the message it replies to.
    """
    db, ai, mgr = await _manager(tmp_path)
    try:
        ai.answer_question = AsyncMock(  # type: ignore[method-assign]
            return_value=AnswerResult(
                answered=True, answer="42", provider="groq", model="m", latency_ms=1
            )
        )
        target = MagicMock()
        target.photo = MagicMock()
        target.document = None

        async def _reply():
            return target

        event, _ = _event("what is the answer", reply_to=777)
        event.get_reply_message = AsyncMock(side_effect=_reply)

        await mgr._on_new_message(event)

        assert event.get_reply_message.await_count == 1
        await ai.close()
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# The screenshot is uploaded once per picture, not once per ask
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_second_ask_does_not_upload_the_picture_again(tmp_path) -> None:
    """The upload is the slow part; the picture has not changed."""
    db, ai, mgr = await _manager(tmp_path)
    try:
        first, _ = _event("ss")
        await mgr._on_new_message(first)
        assert first.client.upload_file.await_count == 1
        assert first.client.send_file.call_args.args[1] is HANDLE

        second, _ = _event("ss")
        second.client.upload_file = AsyncMock(return_value=HANDLE)
        await mgr._on_new_message(second)

        assert (
            second.client.upload_file.await_count == 0
        ), "the same picture was uploaded a second time"
        assert second.client.send_file.call_args.args[1] is HANDLE
        await ai.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_replaced_picture_is_uploaded_again(tmp_path) -> None:
    """The handle is keyed to the bytes: a new screenshot must never post the
    old one."""
    db, ai, mgr = await _manager(tmp_path)
    try:
        first, _ = _event("ss")
        await mgr._on_new_message(first)
        assert first.client.upload_file.await_count == 1

        await db.save_screenshot(CHAT_ID, OTHER_PNG, mime="image/png")
        # Nothing else changes: same group, same ask, different picture.
        second, _ = _event("ss")
        second.client.upload_file = AsyncMock(return_value=HANDLE)
        await mgr._on_new_message(second)

        assert second.client.upload_file.await_count == 1, (
            "a replaced screenshot must be uploaded in its own right"
        )
        await ai.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_rejected_cached_handle_is_replaced_not_repeated(tmp_path) -> None:
    """Telegram stops accepting an old handle: cost one re-upload, not a
    missing screenshot."""
    db, ai, mgr = await _manager(tmp_path)
    try:
        first, _ = _event("ss")
        await mgr._on_new_message(first)
        assert CHAT_ID in mgr._screenshot_uploads

        fresh = object()
        second, _ = _event("ss")
        second.client.upload_file = AsyncMock(return_value=fresh)
        second.client.send_file = AsyncMock(
            side_effect=[RuntimeError("FILE_REFERENCE_EXPIRED"), None]
        )
        await mgr._on_new_message(second)

        assert second.client.send_file.call_count == 2
        # First attempt with the stale handle, second with a fresh upload.
        assert second.client.send_file.call_args_list[0].args[1] is HANDLE
        assert second.client.send_file.call_args_list[1].args[1] is fresh
        assert second.client.upload_file.await_count == 1
        assert mgr._screenshot_uploads[CHAT_ID][1] is fresh
        await ai.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_picture_telethon_would_reencode_is_posted_the_plain_way(
    tmp_path,
) -> None:
    """Outside Telethon's no-op rule nothing is cached, so nothing can drift."""
    db, ai, mgr = await _manager(tmp_path, stored=b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    try:
        event, _ = _event("ss")
        await mgr._on_new_message(event)

        assert (
            event.client.upload_file.await_count == 0
        ), "a picture Telethon would re-encode must not be uploaded directly"
        assert isinstance(event.client.send_file.call_args.args[1], io.BytesIO)
        assert mgr._screenshot_uploads == {}
        await ai.close()
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# The rule that makes the reuse safe, and the delay that no longer applies
# ---------------------------------------------------------------------------


def test_only_what_telethon_would_upload_unchanged_is_cacheable() -> None:
    assert _uploads_unchanged(VALID_PNG) is True
    assert _uploads_unchanged(OVERSIZED_PNG) is False  # > 2560 px
    assert _uploads_unchanged(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40) is False  # unreadable
    assert _uploads_unchanged(b"") is False


@pytest.mark.asyncio
async def test_the_races_ignore_a_five_second_delay(tmp_path, monkeypatch) -> None:
    """One test for the whole point: 5 s configured, no wait on either race."""
    slept: list[float] = []

    async def _sleep(seconds: float, *_a, **_kw) -> None:
        slept.append(seconds)

    monkeypatch.setattr("qna_bot.userbot.human_delay.asyncio.sleep", _sleep)

    db, ai, mgr = await _manager(tmp_path)
    try:
        comment, sent = _event("first comment")
        await mgr._on_new_message(comment)
        shot, _ = _event("ss")
        await mgr._on_new_message(shot)

        assert sent == ["."]
        assert shot.client.send_file.call_count == 1
        assert slept == [], "a race slept while a 5 s delay was configured"
        await ai.close()
    finally:
        await db.close()
