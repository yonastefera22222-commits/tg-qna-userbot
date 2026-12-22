"""The "screenshot first" race: recognition, storage, and the post itself.

Some channels make posting a screenshot a join condition. The bot stores one
picture per group from the owner's dashboard and posts it when a host asks for
one - in-process, with no AI call, exactly like the first-comment race.

The tests are split the same way the feature is: the *matcher* (what counts as
an ask), the *store* (one picture per group, surviving a restart), and the
*handler* (it posts, it never waits, and it never posts unasked).
"""

from __future__ import annotations

import io
import pathlib
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.manager import UserbotManager
from qna_bot.userbot.screenshot_race import is_screenshot_request

CHAT_ID = -1001234567890
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 4096


# ---------------------------------------------------------------------------
# Recognition: every way a host asks for a screenshot
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        # the plain words
        "screenshot",
        "Screenshot",
        "screenshot!",
        "🖼 screenshot 🖼",
        "Screenshot 🔥",
        "screen shot",
        "Screen Shot",
        "screnshot",
        "screenshoot",
        # the abbreviation the owner asked for by name
        "ss",
        "SS",
        "ss!",
        "SS 🔥",
        "s.s.",
        "s/s",
        "sc shot",
        "scr shot",
        # instruction shapes
        "send ss",
        "send screenshot",
        "drop the screenshot",
        "post screenshot",
        "share screenshot please",
        "upload screenshot",
        "screenshot now",
        "screenshot pls",
        # race framing
        "first screenshot",
        "screenshot first",
        "first ss",
        "1st ss",
        "1st screenshot",
        "first ss wins",
        "first screenshot wins",
        # the camera emoji alone
        "📸",
        # Amharic and its transliteration
        "ስክሪንሾት",
        "ስክሪን ሾት",
        "ስክሪንሹት",
        "sikrinshot",
        "skrinshot",
        "sikrin shot",
    ],
)
def test_every_variety_of_the_request_is_recognised(text: str) -> None:
    assert is_screenshot_request(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # opinion, not instruction: this is someone commenting on a picture
        "nice shot",
        "great shot",
        "good shot",
        "great screenshot",
        "awesome ss",
        "better ss next time",
        # reporting: the race is over
        "ss was mine",
        "screenshot was mine",
        "first screenshot won",
        # prose that merely contains the word
        "the screenshot from yesterday's class was useful",
        "so we were talking about ss yesterday in class",
        "the class was boring",
        "see you soon",
        # other features must not be stolen
        "first comment",
        "first comment wins",
        "what is the answer",
        "what is 34% of 250",
        "EURUSD price?",
        # never a stored picture in reply to these
        "send me your balance screenshot",
        "screenshot of your wallet",
        "ss of your account balance",
        "send your passport screenshot",
        "screenshot of the payment receipt",
        "",
    ],
)
def test_ordinary_chat_is_not_an_ask(text: str) -> None:
    """A screener that fires on normal chat posts a picture nobody wanted."""
    assert is_screenshot_request(text) is False


def test_repeated_asks_do_not_crash_or_change_meaning() -> None:
    for _ in range(3):
        assert is_screenshot_request("ss") is True
        assert is_screenshot_request("nice shot") is False


# ---------------------------------------------------------------------------
# Storage: one picture per group, in the database
# ---------------------------------------------------------------------------


async def _db(tmp_path: pathlib.Path) -> Database:
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_a_screenshot_is_stored_per_group(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        g1 = await db.upsert_group_metadata(-1001, "Group One")
        await db.upsert_group_metadata(-1002, "Group Two")
        assert g1.screenshot_enabled is False, "off by default: it posts on its own"

        await db.save_screenshot(-1001, PNG, mime="image/png")

        one = await db.get_screenshot(-1001)
        assert one is not None
        assert one[0] == PNG
        assert one[1] == "image/png"
        # The other group is untouched: one picture per group, never shared.
        assert await db.get_screenshot(-1002) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_storing_a_new_picture_replaces_the_old_one(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        await db.upsert_group_metadata(CHAT_ID, "G")
        await db.save_screenshot(CHAT_ID, PNG)
        await db.save_screenshot(CHAT_ID, b"\x89PNG\r\n\x1a\nsecond", mime="image/png")

        stored = await db.get_screenshot(CHAT_ID)
        assert stored is not None
        assert stored[0].endswith(b"second")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_screenshot_survives_a_restart(tmp_path) -> None:
    """Render Free wipes its disk on sleep, so this is not a nicety."""
    db = await _db(tmp_path)
    try:
        group = await db.upsert_group_metadata(CHAT_ID, "G")
        group.screenshot_enabled = True
        await db.save_group(group)
        await db.save_screenshot(CHAT_ID, PNG)
    finally:
        await db.close()

    reopened = await _db(tmp_path)
    try:
        group = await reopened.get_group(CHAT_ID)
        assert group is not None
        assert group.screenshot_enabled is True
        stored = await reopened.get_screenshot(CHAT_ID)
        assert stored is not None and stored[0] == PNG
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_info_does_not_load_the_image(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        await db.upsert_group_metadata(CHAT_ID, "G")
        assert await db.screenshot_info(CHAT_ID) is None
        await db.save_screenshot(CHAT_ID, PNG)
        info = await db.screenshot_info(CHAT_ID)
        assert info is not None
        assert info["byte_size"] == len(PNG)
        assert set(info) == {"byte_size", "mime", "updated_at"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_an_oversized_picture_is_refused(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        await db.upsert_group_metadata(CHAT_ID, "G")
        with pytest.raises(ValueError):
            await db.save_screenshot(CHAT_ID, b"x" * (db.MAX_SCREENSHOT_BYTES + 1))
        with pytest.raises(ValueError):
            await db.save_screenshot(CHAT_ID, b"")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_deleting_removes_it(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        await db.upsert_group_metadata(CHAT_ID, "G")
        await db.save_screenshot(CHAT_ID, PNG)
        assert await db.delete_screenshot(CHAT_ID) is True
        assert await db.get_screenshot(CHAT_ID) is None
        assert await db.delete_screenshot(CHAT_ID) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_the_flag_round_trips_through_save_and_load(tmp_path) -> None:
    db = await _db(tmp_path)
    try:
        group = await db.upsert_group_metadata(CHAT_ID, "G")
        group.screenshot_enabled = True
        await db.save_group(group)
        reloaded = await db.get_group(CHAT_ID)
        assert reloaded is not None and reloaded.screenshot_enabled is True
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Handler: it posts, and it obeys the same clock as every other answer
# ---------------------------------------------------------------------------


async def _manager(tmp_path, *, enabled: bool = True, delay_ms: int = 0, stored: bool = True):
    db = await _db(tmp_path)
    ai = AIEngine()
    mgr = UserbotManager(db, ai)
    group = await db.upsert_group_metadata(CHAT_ID, "Giveaway Arena")
    group.enabled = True
    group.sender_filter = "all"
    group.screenshot_enabled = enabled
    group.human_delay_ms = delay_ms
    await db.save_group(group)
    if stored:
        await db.save_screenshot(CHAT_ID, PNG, mime="image/png")
    await mgr.reload_cache()
    mgr._global_enabled = True
    return db, ai, mgr


_ids = iter(range(1000, 100000))


def _event(text: str, *, with_photo=None):
    event = MagicMock()
    event.out = False
    event.is_private = False
    event.chat_id = CHAT_ID
    event.id = next(_ids)
    event.sender_id = 4242
    event.raw_text = text
    event.message.from_id = None
    event.message.photo = with_photo
    event.message.document = None
    event.get_sender = AsyncMock()
    event.reply = AsyncMock()
    event.respond = AsyncMock()
    event.client = MagicMock()
    event.client.send_file = AsyncMock()
    return event


@pytest.mark.asyncio
async def test_a_request_posts_the_stored_picture(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path)
    try:
        event = _event("ss")
        await mgr._on_new_message(event)

        assert event.client.send_file.call_count == 1
        args, kwargs = event.client.send_file.call_args
        assert args[0] == CHAT_ID
        upload = args[1]
        assert upload.read() == PNG
        # A photo bubble, not a file attachment - that is what "screenshot" means.
        assert kwargs["force_document"] is False
        # Named, so Telethon derives the right mime type from it.
        assert upload.name.endswith(".png")

        assert mgr.counters["answers_sent"] == 1
        decisions = mgr.recent_decisions
        assert decisions[-1]["outcome"] == "answered"
        assert "screenshot" in decisions[-1]["detail"]
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_reply_setting_is_honoured(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path)
    try:
        group = await db.get_group(CHAT_ID)
        group.reply_to_message = False
        await db.save_group(group)
        await mgr.reload_cache()

        event = _event("ss")
        await mgr._on_new_message(event)

        _, kwargs = event.client.send_file.call_args
        assert kwargs["reply_to"] is None
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_it_posts_nothing_when_switched_off(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path, enabled=False)
    try:
        event = _event("ss")
        await mgr._on_new_message(event)
        assert event.client.send_file.call_count == 0
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_it_stays_silent_and_logs_when_no_picture_is_stored(tmp_path) -> None:
    """Enabled with no picture cannot post - and must say so to the owner only."""
    db, ai, mgr = await _manager(tmp_path, stored=False)
    try:
        event = _event("ss")
        await mgr._on_new_message(event)

        assert event.client.send_file.call_count == 0
        assert mgr.recent_decisions[-1]["outcome"] == "skip:screenshot_missing"
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_normal_message_is_not_answered_with_a_picture(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path)
    try:
        event = _event("nice shot")
        await mgr._on_new_message(event)
        assert event.client.send_file.call_count == 0
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_race_ignores_the_delay_entirely(tmp_path, monkeypatch) -> None:
    """The owner asked for maximum speed on both races - this one too.

    It used to honour the delay in full (up to five seconds), on the theory
    that only the comment race had a prize. A host who asks for the screenshot
    wants it now, so the race posts immediately and the setting is left to the
    ordinary answers.
    """
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("qna_bot.userbot.human_delay.asyncio.sleep", _sleep)

    db, ai, mgr = await _manager(tmp_path, delay_ms=5000)
    try:
        event = _event("ss")
        await mgr._on_new_message(event)

        assert event.client.send_file.call_count == 1, "the picture must be posted"
        assert slept == [], "the race must not wait for the human delay"
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_flood_wait_does_not_take_the_userbot_down(tmp_path) -> None:
    from telethon.errors import FloodWaitError

    db, ai, mgr = await _manager(tmp_path)
    try:
        event = _event("ss")
        event.client.send_file = AsyncMock(side_effect=FloodWaitError(request=None))
        await mgr._on_new_message(event)  # must not raise
        assert mgr.counters["answers_sent"] == 0
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_feature_uses_one_send_site_and_no_model(tmp_path) -> None:
    """Two structural guarantees, asserted the same way the delay tests do."""
    import inspect

    handler = inspect.getsource(UserbotManager._answer_screenshot_request)
    assert "answer_question" not in handler
    assert "wait_for_send(" not in handler
    assert "_send_screenshot(" in handler

    # The send itself lives in one helper, which also owns the upload reuse.
    send = inspect.getsource(UserbotManager._send_screenshot)
    # Cached handle, fresh upload, and the uncached fallback - three sites in
    # one helper, and nowhere else in the feature.
    assert send.count("send_file(") == 3
    assert "answer_question" not in send
    assert "wait_for_send(" not in send

    entry = inspect.getsource(UserbotManager._on_new_message)
    assert entry.count("_answer_screenshot_request(") == 1
    # Neither race waits anywhere: the one delay site left is the AI path.
    assert entry.count("wait_for_send(") == 1


@pytest.mark.asyncio
async def test_first_comment_and_screenshot_do_not_shadow_each_other(tmp_path) -> None:
    """"first comment" must not post a picture, and "ss" is not a comment race."""
    db, ai, mgr = await _manager(tmp_path)
    try:
        group = await db.get_group(CHAT_ID)
        group.first_comment_enabled = True
        await db.save_group(group)
        await mgr.reload_cache()

        event = _event("first comment")
        await mgr._on_new_message(event)
        assert event.client.send_file.call_count == 0, "a comment race got a picture"
        assert event.reply.call_count + event.respond.call_count == 1

        event2 = _event("ss")
        await mgr._on_new_message(event2)
        assert event2.client.send_file.call_count == 1
        assert event2.reply.call_count + event2.respond.call_count == 0, (
            "a screenshot request was answered as a comment race"
        )
    finally:
        await ai.close()
        await db.close()


# ---------------------------------------------------------------------------
# The dashboard: how the owner actually puts the picture in
# ---------------------------------------------------------------------------


async def _ctx(tmp_path):
    """A minimal AppContext with a real database and a stub userbot."""
    from qna_bot.config import EnvConfig
    from qna_bot.dashboard.context import AppContext

    db = await _db(tmp_path)
    userbot = MagicMock()
    userbot.reload_cache = AsyncMock()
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
    return AppContext(env=env, db=db, ai=AIEngine(), userbot=userbot)


def _state(data: dict | None = None):
    state = MagicMock()
    store = dict(data or {})
    state.get_data = AsyncMock(side_effect=lambda: dict(store))
    state.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    state.set_state = AsyncMock()
    return state


def _photo_message(*, photo=True, mime=None, blob=PNG, text=None):
    """A message shaped like aiogram's, including the *real* download entry point.

    aiogram 3 has no ``Message.download()``: downloads are
    ``bot.download(<Downloadable>)``. This fake used to provide
    ``message.download``, so the tests passed against an API that does not
    exist while every real upload failed with ``AttributeError``.
    """
    message = MagicMock()
    message.photo = (
        [MagicMock(file_id="small"), MagicMock(file_id="large")] if photo else None
    )
    message.document = None
    if mime is not None:
        message.document = MagicMock()
        message.document.mime_type = mime
    message.text = text
    message.bot = MagicMock()
    message.bot.download = AsyncMock(return_value=blob)
    message.answer = AsyncMock()
    return message


@pytest.mark.asyncio
async def test_uploading_a_photo_stores_it_and_switches_the_race_on(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "Giveaway Arena")
        state = _state({"shot_chat_id": CHAT_ID, "shot_back_page": 0, "shot_mode_flag": "d"})

        await msg_screenshot(_photo_message(), ctx, state)

        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None and stored[0] == PNG
        assert stored[1] == "image/jpeg"

        refreshed = await ctx.db.get_group(CHAT_ID)
        # Saving the picture turns the feature on: an image with no way to use it
        # is the confusing half of the same mistake.
        assert refreshed.screenshot_enabled is True
        # The step closes, and the owner is told the race is now live.
        state.set_state.assert_awaited_with(None)
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_uploading_an_image_file_is_accepted(tmp_path) -> None:
    """Hosts receive PNGs as documents; refusing them would be an invisible rule."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(photo=False, mime="image/png")
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))

        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None and stored[1] == "image/png"
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_a_non_image_upload_is_refused_and_keeps_the_step_open(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        state = _state({"shot_chat_id": CHAT_ID})
        message = _photo_message(photo=False, mime="application/pdf")

        await msg_screenshot(message, ctx, state)

        assert await ctx.db.get_screenshot(CHAT_ID) is None
        state.set_state.assert_not_awaited()  # still waiting for a picture
        assert message.answer.await_count == 1
        assert "not an image" in message.answer.call_args[0][0]
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_text_while_waiting_for_a_picture_explains_and_waits(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        state = _state({"shot_chat_id": CHAT_ID})
        message = _photo_message(photo=False, text="hello there")

        await msg_screenshot(message, ctx, state)

        assert await ctx.db.get_screenshot(CHAT_ID) is None
        state.set_state.assert_not_awaited()
        assert "picture" in message.answer.call_args[0][0].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_typing_cancel_leaves_the_step_and_returns_to_the_group(tmp_path) -> None:
    """The prompt says "send /cancel to go back", so both routes must work.

    A typed ``cancel`` goes to this feature's own handler, which returns the
    owner to *their group's settings*. ``/cancel`` goes to the generic handler,
    which clears the FSM and returns to the dashboard - correct for the login
    wizard, and the escape hatch this step must not swallow.
    """
    from qna_bot.dashboard.handlers.groups import msg_screenshot_cancel

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        state = _state({"shot_chat_id": CHAT_ID})
        message = _photo_message(photo=False, text="cancel")

        await msg_screenshot_cancel(message, ctx, state)

        state.set_state.assert_awaited_with(None)
        assert message.answer.await_count == 1
        assert "Group Settings" in message.answer.call_args[0][0]
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_the_upload_step_tells_the_owner_how_to_get_out(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(photo=False, text="hello")
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        assert "/cancel" in message.answer.call_args[0][0]
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_a_failed_download_does_not_store_a_broken_picture(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(blob=None)
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        assert await ctx.db.get_screenshot(CHAT_ID) is None
        assert "could not fetch that picture" in message.answer.call_args[0][0].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_an_expired_upload_step_tells_the_owner_where_to_go(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        state = _state({})  # no group remembered, e.g. a restart mid-upload
        message = _photo_message()
        await msg_screenshot(message, ctx, state)
        state.set_state.assert_awaited_with(None)
        assert "expired" in message.answer.call_args[0][0].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_deleting_the_picture_switches_the_race_off(tmp_path) -> None:
    """"ON but nothing stored" is a setting that silently does nothing."""
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        group = await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        group.screenshot_enabled = True
        await ctx.db.save_group(group)
        await ctx.db.save_screenshot(CHAT_ID, PNG)

        callback = MagicMock()
        callback.data = f"gshot:del:{CHAT_ID}:0:d"
        callback.answer = AsyncMock()
        callback.message = MagicMock()
        callback.message.edit_text = AsyncMock()

        await cb_screenshot(callback, ctx, _state())

        assert await ctx.db.get_screenshot(CHAT_ID) is None
        refreshed = await ctx.db.get_group(CHAT_ID)
        assert refreshed.screenshot_enabled is False
        ctx.userbot.reload_cache.assert_awaited()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_turning_it_on_without_a_picture_opens_the_upload_screen(tmp_path) -> None:
    """The toggle must not leave an ON badge over a feature that can do nothing."""
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        group = await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        group.screenshot_enabled = False
        await ctx.db.save_group(group)

        callback = MagicMock()
        callback.data = f"gcfg:{CHAT_ID}:screenshot:0:d"
        callback.answer = AsyncMock()
        callback.message = MagicMock()
        callback.message.edit_text = AsyncMock()
        state = _state()

        await cb_group_cfg_update(callback, ctx, state)

        refreshed = await ctx.db.get_group(CHAT_ID)
        assert refreshed.screenshot_enabled is False
        state.set_state.assert_awaited()
        assert "Send the picture" in callback.message.edit_text.call_args[0][0]
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_turning_it_on_with_a_picture_saved_is_a_plain_toggle(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        group = await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        group.screenshot_enabled = False
        await ctx.db.save_group(group)
        await ctx.db.save_screenshot(CHAT_ID, PNG)

        callback = MagicMock()
        callback.data = f"gcfg:{CHAT_ID}:screenshot:0:d"
        callback.answer = AsyncMock()
        callback.message = MagicMock()
        callback.message.edit_text = AsyncMock()

        await cb_group_cfg_update(callback, ctx, _state())

        refreshed = await ctx.db.get_group(CHAT_ID)
        assert refreshed.screenshot_enabled is True
    finally:
        await ctx.ai.close()
        await ctx.db.close()


def test_the_wizard_catch_all_leaves_media_steps_alone() -> None:
    """A photo sent to the upload step must not be answered with a shrug."""
    from qna_bot.dashboard.states import MEDIA_MENU_STATES

    assert "GroupStates:waiting_screenshot" in MEDIA_MENU_STATES


def test_the_upload_step_refuses_commands_so_cancel_escapes() -> None:
    """The regression that matters: a state handler must never eat ``/cancel``.

    ``/cancel`` is the owner's way out of any step, and it is handled generically
    for the whole dashboard. A state-gated message handler without
    ``NotACommand()`` takes the command first, and the owner is trapped in the
    upload step with no way back except restarting.
    """
    import inspect

    from qna_bot.dashboard.handlers import groups as groups_module

    for handler in (groups_module.msg_screenshot, groups_module.msg_screenshot_cancel):
        source = inspect.getsource(handler)
        decorator = next(line for line in source.splitlines() if "@router.message(" in line)
        assert "NotACommand()" in decorator, decorator


# ---------------------------------------------------------------------------
# The upload handler must use aiogram's real download API
# ---------------------------------------------------------------------------


def test_screenshot_upload_does_not_call_a_download_method_that_does_not_exist() -> None:
    """``Message.download()`` is not part of aiogram 3.

    It used to be called here, so every upload raised ``AttributeError``, the
    ``except`` turned that into "I could not download that picture", and the
    owner was told to resend a photo that had already arrived fine. Guard against
    the same mistake coming back with any library attribute, not just this one.
    """
    from aiogram.types import Message

    assert not hasattr(Message, "download")

    import inspect

    from qna_bot.dashboard.handlers import groups

    source = inspect.getsource(groups.msg_screenshot)
    # Strip comments/docstrings first: the fix's own comment names the old call.
    code = "\n".join(
        line.split("#", 1)[0] for line in source.splitlines()
    )
    code = re.sub(r'"""(?:.|\n)*?"""', "", code)
    assert "message.download(" not in code
    assert "message.bot.download(" in code


@pytest.mark.asyncio
async def test_photo_upload_downloads_the_largest_render(tmp_path) -> None:
    """Telegram sends several copies; the last one is the biggest."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message()
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        downloaded = message.bot.download.await_args.args[0]
        assert downloaded is message.photo[-1]
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_document_upload_downloads_the_document(tmp_path) -> None:
    from qna_bot.dashboard.handlers import groups

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(photo=False, mime="image/png")
        await groups.msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        assert message.bot.download.await_args.args[0] is message.document
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_download_failure_does_not_blame_the_format(tmp_path) -> None:
    """The advice must fit the cause: a big file, not "resend as a photo"."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(blob=None)
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        text = message.answer.call_args[0][0].lower()
        assert "not as a file" not in text
        assert "20 mb" in text or "larger" in text
    finally:
        await ctx.ai.close()
        await ctx.db.close()


# ---------------------------------------------------------------------------
# bot.download() returns a BytesIO, not bytes
# ---------------------------------------------------------------------------


def test_bytes_of_a_bytestream_is_not_the_content() -> None:
    """``bytes(BytesIO)`` raises; it does not extract the bytes.

    This is the whole bug: the handler did ``bytes(blob)`` where ``blob`` is
    aiogram's ``BytesIO`` return value, so every *successful* download still
    failed at save time with "Could not save that picture. Try again."
    """
    stream = io.BytesIO(b"\xff\xd8\xff\xe0payload")
    assert bool(stream)  # the truthiness check passed: the download looked fine
    with pytest.raises(TypeError):
        bytes(stream)
    assert stream.getvalue() == b"\xff\xd8\xff\xe0payload"


@pytest.mark.asyncio
async def test_photo_upload_stores_the_stream_contents(tmp_path) -> None:
    """A real ``BytesIO`` from bot.download() must reach the database intact."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    payload = PNG + b"tail"
    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(blob=io.BytesIO(payload))
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None
        assert stored[0] == payload
        assert "screenshot saved" in message.answer.call_args[0][0].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_photo_upload_still_accepts_raw_bytes(tmp_path) -> None:
    """Whatever shape the download returns, the bytes are what get stored."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        message = _photo_message(blob=PNG)
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None and stored[0] == PNG
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_storage_failure_names_the_error_instead_of_saying_try_again(tmp_path) -> None:
    """"Try again" made a definite failure look like a flaky upload."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        ctx.db.save_screenshot = AsyncMock(
            side_effect=OSError("disk I/O error")
        )
        message = _photo_message(blob=io.BytesIO(PNG))
        await msg_screenshot(message, ctx, _state({"shot_chat_id": CHAT_ID}))
        text = message.answer.call_args[0][0]
        assert "disk I/O error" in text
        assert "resending it will hit the same wall" in text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_diag_reports_disk_and_screenshot_storage(tmp_path) -> None:
    """The message points at /diag, so /diag has to answer the question.

    "Could not save that picture" is a storage question; before this, the
    diagnostics screen said nothing at all about disk space or the screenshot
    table, so the advice led nowhere.
    """
    from qna_bot.dashboard.handlers import dashboard

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.upsert_group_metadata(CHAT_ID, "G")
        group = await ctx.db.get_group(CHAT_ID)
        group.enabled = True
        group.screenshot_enabled = True
        await ctx.db.save_group(group)
        await ctx.db.save_screenshot(CHAT_ID, PNG)

        message = MagicMock()
        message.answer = AsyncMock()
        await dashboard.cmd_diag(message, ctx)
        text = message.answer.call_args[0][0]

        assert "Disk free" in text
        assert "Screenshots:" in text
        assert "1 stored" in text
    finally:
        await ctx.ai.close()
        await ctx.db.close()
