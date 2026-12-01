"""The screenshot screen must be reachable once a picture exists.

The previous change added 🔄 Replace to the screenshot screen, but the screen
itself was still behind a door that only opens once:

    if not group.screenshot_enabled and await ctx.db.screenshot_info(...) is None:
        open the screenshot screen
    group.screenshot_enabled = not group.screenshot_enabled

So after a picture was stored - and the save switches the race ON itself - the
``🖼 Screenshot First Race`` button could only ever toggle, forever. The owner's
report: "it just toggles the mode on and off and says nothing about replacing
the screenshot or removing it". The replace feature was unreachable in exactly
the situation it exists for.

These pin three doors into that screen:
1. Toggling ON with no picture  -> ask for one (unchanged, and still correct).
2. Tapping while a picture exists -> open the screen (the screenshot is the
   subject at that point; flipping the switch silently is not what was asked).
3. A per-group "manage" callback that always opens the screen, so the action is
   reachable without touching the toggle at all.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine
from qna_bot.dashboard.context import AppContext
from qna_bot.dashboard.keyboards import group_config_kb
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database, GroupConfig
from qna_bot.userbot.manager import UserbotManager

CHAT_ID = -1001234567890
PNG = b"\x89PNG\r\n\x1a\n" + b"picture" * 40


def _buttons(keyboard) -> list:
    return [b for row in keyboard.inline_keyboard for b in row]


def _state():
    state = MagicMock()
    store: dict = {}
    state.get_data = AsyncMock(side_effect=lambda: dict(store))
    state.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    state.set_state = AsyncMock()
    state.store = store
    return state


class _Callback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.message.answer = AsyncMock()
        self.message.answer_photo = AsyncMock()
        self.answer_text: str | None = None
        self.answer_alert: str | None = None
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()

    async def answer(self, text: str | None = None, show_alert: bool = False, **_kw) -> None:
        if show_alert:
            self.answer_alert = text
        else:
            self.answer_text = text

    @property
    def shown_text(self) -> str:
        if self.message.answer_photo.await_args is not None:
            return self.message.answer_photo.await_args.kwargs.get("caption", "")
        if self.message.edit_text.await_args is not None:
            return self.message.edit_text.await_args.args[0]
        if self.bot.edit_message_text.await_args is not None:
            return self.bot.edit_message_text.await_args.kwargs.get("text", "")
        return ""


async def _ctx(tmp_path):
    db = Database(tmp_path / "bot.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    await db.upsert_group_metadata(CHAT_ID, "Gold Signals")
    env = MagicMock()
    env.db_path = tmp_path / "bot.db"
    userbot = MagicMock(spec=UserbotManager)
    userbot.reload_cache = AsyncMock()
    return AppContext(env=env, db=db, ai=AIEngine(), userbot=userbot)


# ---------------------------------------------------------------------------
# 1. The settings screen offers a "manage the picture" action
# ---------------------------------------------------------------------------


def test_settings_screen_has_a_manage_screenshot_button() -> None:
    group = GroupConfig(chat_id=CHAT_ID, title="G")
    callbacks = {b.callback_data for b in _buttons(group_config_kb(group, 0, "d"))}
    assert f"gshot:open:{CHAT_ID}:0:d" in callbacks


# ---------------------------------------------------------------------------
# 2. Tapping the toggle with a stored picture opens the screen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tapping_the_toggle_with_a_picture_opens_the_screen(tmp_path) -> None:
    """It used to flip the switch and say nothing about the picture."""
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        group = await ctx.db.get_group(CHAT_ID)
        group.screenshot_enabled = True
        await ctx.db.save_group(group)

        callback = _Callback(f"gcfg:{CHAT_ID}:screenshot:0:d")
        await cb_group_cfg_update(callback, ctx, _state())

        # The screen (with Replace/Remove) is shown, not a bare toggle.
        assert "screenshot for" in callback.shown_text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_opening_the_screen_does_not_change_the_mode(tmp_path) -> None:
    """Opening a screen is not a toggle: the flag must be left alone."""
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        group = await ctx.db.get_group(CHAT_ID)
        group.screenshot_enabled = True
        await ctx.db.save_group(group)

        await cb_group_cfg_update(_Callback(f"gcfg:{CHAT_ID}:screenshot:0:d"), ctx, _state())

        after = await ctx.db.get_group(CHAT_ID)
        assert after is not None and after.screenshot_enabled is True
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_toggling_on_without_a_picture_still_asks_for_one(tmp_path) -> None:
    """The original reason for the special case must survive."""
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        callback = _Callback(f"gcfg:{CHAT_ID}:screenshot:0:d")
        await cb_group_cfg_update(callback, ctx, _state())
        assert "screenshot for" in callback.shown_text.lower()
        after = await ctx.db.get_group(CHAT_ID)
        assert after is not None and after.screenshot_enabled is False
    finally:
        await ctx.ai.close()
        await ctx.db.close()


# ---------------------------------------------------------------------------
# 3. The manage action always opens the screen, picture or not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_opens_the_screen_when_a_picture_exists(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        callback = _Callback(f"gshot:open:{CHAT_ID}:0:d")
        await cb_screenshot(callback, ctx, _state())
        assert "screenshot for" in callback.shown_text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_manage_offers_replace_and_remove(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_screenshot

    ctx = await _ctx(tmp_path)
    try:
        await ctx.db.save_screenshot(CHAT_ID, PNG)
        callback = _Callback(f"gshot:open:{CHAT_ID}:0:d")
        await cb_screenshot(callback, ctx, _state())
        callbacks = {b.callback_data for b in _buttons(callback.message.edit_text.await_args.kwargs["reply_markup"])}
        assert f"gshot:new:{CHAT_ID}:0:d" in callbacks
        assert f"gshot:del:{CHAT_ID}:0:d" in callbacks
    finally:
        await ctx.ai.close()
        await ctx.db.close()


# ---------------------------------------------------------------------------
# 4. Nothing else about the toggle changes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["enabled", "math", "reply", "firstcmt", "vision"])
async def test_other_toggles_still_just_toggle(tmp_path, field: str) -> None:
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    ctx = await _ctx(tmp_path)
    try:
        before = await ctx.db.get_group(CHAT_ID)
        await cb_group_cfg_update(_Callback(f"gcfg:{CHAT_ID}:{field}:0:d"), ctx, _state())
        after = await ctx.db.get_group(CHAT_ID)
        assert before is not None and after is not None
        marker = {
            "enabled": "enabled",
            "math": "local_math_enabled",
            "reply": "reply_to_message",
            "firstcmt": "first_comment_enabled",
            "vision": "vision_enabled",
        }[field]
        assert getattr(after, marker) != getattr(before, marker)
    finally:
        await ctx.ai.close()
        await ctx.db.close()
