"""Replacing a group's saved screenshot.

The upload screen was reachable only through one narrow route: the
``🖼 Screenshot First Race`` toggle, and only while it was OFF and no picture
existed. Once a picture was stored the only button on that screen was
``🗑 Remove saved screenshot``, so changing a picture meant deleting it first -
and deleting it switches the race off. "Change the screenshot" therefore cost
three steps and silently turned the feature off in the middle.

These pin the direct route: the screen that shows the stored picture offers
``🔄 Replace the screenshot``, and taking it asks for a new picture without
touching the current one until a new upload actually lands.
"""

from __future__ import annotations

import inspect
import io
from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine
from qna_bot.dashboard.context import AppContext
from qna_bot.dashboard.keyboards import screenshot_screen_kb
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.manager import UserbotManager

CHAT_ID = -1001234567890
PNG = b"\x89PNG\r\n\x1a\n" + b"picture" * 40
NEW_PNG = b"\x89PNG\r\n\x1a\n" + b"replacement" * 40


def _buttons(keyboard) -> list:
    return [b for row in keyboard.inline_keyboard for b in row]


def _state(data: dict | None = None):
    state = MagicMock()
    store = dict(data or {})
    state.get_data = AsyncMock(side_effect=lambda: dict(store))
    state.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    state.set_state = AsyncMock()
    state.store = store
    return state


async def _ctx(tmp_path) -> AppContext:
    db = Database(tmp_path / "bot.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    await db.upsert_group_metadata(CHAT_ID, "Gold Signals")
    env = MagicMock()
    env.db_path = tmp_path / "bot.db"
    userbot = MagicMock(spec=UserbotManager)
    userbot.reload_cache = AsyncMock()
    return AppContext(env=env, db=db, ai=AIEngine(), userbot=userbot)


# ---------------------------------------------------------------------------
# The screen offers the action
# ---------------------------------------------------------------------------


def test_upload_screen_offers_replace() -> None:
    callbacks = {b.callback_data for b in _buttons(screenshot_screen_kb(CHAT_ID, 0, "d"))}
    assert f"gshot:new:{CHAT_ID}:0:d" in callbacks


@pytest.mark.asyncio
async def test_status_shows_when_the_picture_was_saved(tmp_path) -> None:
    """"412 KB" alone cannot answer "is this the one I just replaced?"."""
    from qna_bot.dashboard.handlers.groups import _screenshot_status

    ctx = await _ctx(tmp_path)
    try:
        assert "No picture saved" in await _screenshot_status(ctx, CHAT_ID)
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        status = await _screenshot_status(ctx, CHAT_ID)
        assert "KB" in status
        assert "saved" in status.lower()
        assert "ago" in status.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


def test_replace_is_above_remove() -> None:
    """Destructive actions go last, not first."""
    callbacks = [b.callback_data for b in _buttons(screenshot_screen_kb(CHAT_ID, 0, "d"))]
    assert callbacks.index(f"gshot:new:{CHAT_ID}:0:d") < callbacks.index(
        f"gshot:del:{CHAT_ID}:0:d"
    )


def test_replace_button_says_what_it_does() -> None:
    button = next(
        b
        for b in _buttons(screenshot_screen_kb(CHAT_ID, 0, "d"))
        if b.callback_data == f"gshot:new:{CHAT_ID}:0:d"
    )
    assert "replace" in button.text.lower()


# ---------------------------------------------------------------------------
# The action asks for a picture and changes nothing yet
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replace_opens_the_upload_step_for_that_group(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        state = _state()
        callback = SimpleCallback()
        await cb_screenshot(callback, ctx, state)

        assert state.store["shot_chat_id"] == CHAT_ID
        state.set_state.assert_awaited()
        text = " ".join(
            str(part)
            for part in (
                callback.answer_text,
                callback.edit_text,
                callback.message.answer_photo.await_args.kwargs.get("caption", "")
                if callback.message.answer_photo.await_args
                else "",
            )
        )
        assert "send" in text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_replace_shows_the_picture_being_replaced(tmp_path) -> None:
    """A blind overwrite is not a replace: show what is stored right now."""
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        callback = SimpleCallback()
        await cb_screenshot(callback, ctx, _state())

        callback.message.answer_photo.assert_awaited_once()
        sent = callback.message.answer_photo.await_args
        # the stored bytes go out as the picture...
        assert sent.args[0].data == PNG
        # ...with a caption that invites the replacement
        assert "replace" in sent.kwargs["caption"].lower()
        assert "send the new picture" in sent.kwargs["caption"].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_replace_keeps_the_current_picture_until_a_new_one_arrives(tmp_path) -> None:
    """Asking to replace must not delete what is stored."""
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        await cb_screenshot(SimpleCallback(), ctx, _state())
        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None and stored[0] == PNG
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_replace_does_not_switch_the_race_off(tmp_path) -> None:
    """The whole point: changing the picture is not a toggle."""
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        group = await ctx.db.get_group(CHAT_ID)
        group.screenshot_enabled = True
        await ctx.db.save_group(group)

        await cb_screenshot(SimpleCallback(), ctx, _state())

        after = await ctx.db.get_group(CHAT_ID)
        assert after is not None and after.screenshot_enabled is True
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_uploading_the_replacement_overwrites_cleanly(tmp_path) -> None:
    """One picture per group: the new one replaces the old, no leftovers."""
    from qna_bot.dashboard.handlers.groups import msg_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        group = await ctx.db.get_group(CHAT_ID)
        group.screenshot_enabled = True
        await ctx.db.save_group(group)

        message = MagicMock()
        message.photo = [MagicMock(file_id="a"), MagicMock(file_id="b")]
        message.document = None
        message.text = None
        message.bot = MagicMock()
        message.bot.download = AsyncMock(return_value=io.BytesIO(NEW_PNG))
        message.answer = AsyncMock()

        await msg_screenshot(
            message,
            ctx,
            _state({"shot_chat_id": CHAT_ID, "shot_back_page": 0, "shot_mode_flag": "d"}),
        )

        stored = await ctx.db.get_screenshot(CHAT_ID)
        assert stored is not None and stored[0] == NEW_PNG
        info = await ctx.db.screenshot_info(CHAT_ID)
        assert info is not None and int(info["byte_size"]) == len(NEW_PNG)
        assert "screenshot saved" in message.answer.call_args[0][0].lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


# ---------------------------------------------------------------------------
# The settings screen says a picture exists and can be changed
# ---------------------------------------------------------------------------


def test_group_settings_text_mentions_the_picture() -> None:
    src = inspect.getsource(
        __import__(
            "qna_bot.dashboard.handlers.groups", fromlist=["_group_settings_text"]
        )._group_settings_text
    )
    assert "Screenshot" in src


class SimpleCallback:
    """Just enough CallbackQuery for cb_screenshot's gshot:new branch."""

    def __init__(self) -> None:
        self.data = f"gshot:new:{CHAT_ID}:0:d"
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.message.answer = AsyncMock()
        self.message.answer_photo = AsyncMock()
        self.answer_text: str | None = None
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()

    async def answer(self, text: str | None = None, **_kwargs) -> None:
        self.answer_text = text

    @property
    def edit_text(self) -> str:
        if self.message.edit_text.await_args is not None:
            return self.message.edit_text.await_args.args[0]
        if self.bot.edit_message_text.await_args is not None:
            return self.bot.edit_message_text.await_args.kwargs.get("text", "")
        return ""
