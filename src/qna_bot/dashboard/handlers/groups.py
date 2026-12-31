"""Group selection checklist, search, Telegram sync, and per-group giveaway configuration."""

from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ...storage.database import GroupConfig
from ..context import AppContext, safe_edit_text
from ..filters import NotACommand
from ..keyboards import (
    delay_picker_kb,
    group_config_kb,
    groups_list_kb,
    screenshot_screen_kb,
)
from ..states import GroupStates

logger = logging.getLogger(__name__)

router = Router(name="groups")

_SENDER_CYCLE = ["admins", "humans", "all"]
_STYLE_CYCLE = ["giveaway", "short", "detailed"]
_DETECT_CYCLE = ["giveaway_aggressive", "balanced", "strict"]
_COOLDOWN_CYCLE = [0.0, 1.0, 2.0, 5.0, 10.0, 30.0]
_CONTEXT_CYCLE = [0, 1, 2, 3]


def _next_in_cycle(options: list, current):
    try:
        idx = options.index(current)
        return options[(idx + 1) % len(options)]
    except ValueError:
        return options[0]


async def _render_group_list(
    target: CallbackQuery | Message,
    ctx: AppContext,
    state: FSMContext,
    page: int,
    wizard_mode: bool,
) -> None:
    data = await state.get_data()
    search_query = data.get("group_search_query")
    all_groups = await ctx.db.list_groups()

    if search_query:
        q = str(search_query).lower()
        groups = [
            g for g in all_groups if q in g.title.lower() or (g.username and q in g.username.lower())
        ]
    else:
        groups = all_groups

    enabled_total = sum(1 for g in all_groups if g.enabled)
    header = (
        "<b>Step 4 / 4 — Select Group Chats</b>"
        if wizard_mode
        else "<b>👥 Select &amp; Configure Groups</b>"
    )
    search_line = (
        f"\n🔍 Filter: <code>{html.escape(str(search_query))}</code> ({len(groups)} matches)"
        if search_query
        else ""
    )
    text = (
        f"{header}\n\n"
        f"Active: <b>{enabled_total}</b> / {len(all_groups)} synced groups{search_line}\n"
        "• Tap group name to toggle <b>✅ ON / ⬜ OFF</b>\n"
        "• Tap <b>⚙️</b> to configure per-group giveaway rules"
    )
    kb = groups_list_kb(groups, page=page, wizard_mode=wizard_mode, search_query=search_query)
    if isinstance(target, CallbackQuery):
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


def _group_settings_text(group: GroupConfig) -> str:
    kw = html.escape(group.trigger_keywords) if group.trigger_keywords else "<i>Auto-detect</i>"
    return (
        f"⚙️ <b>Group Settings: {html.escape(group.title)}</b>\n"
        f"<code>ID: {group.chat_id}</code>\n\n"
        "<b>Tips for Telegram Q&amp;A Giveaways:</b>\n"
        "• <b>👑 Admins Only</b> prevents trolls from baiting your account\n"
        "• <b>⚡ Giveaway Style</b> sends bare exact answers (no fluff)\n"
        "• <b>🧮 Instant Local Math</b> answers math in &lt;1ms\n"
        "• <b>🏁 First Comment Race</b> replies \".\" (a full stop) on any\n"
        "   \"first comment\" signal (&lt;1ms, no AI, no delay); it posts on its\n"
        "   own, so use it only when asked. <b>FC trigger words</b> below add\n"
        "   your own signals - matched anywhere in the message, checked first\n"
        "• <b>↩️ Reply to Question</b> replies directly to the host's message\n"
        "• <b>💱 Forex Mode</b> accepts pair shorthand (EURUSD?, GU bias) and\n"
        "   uses FX conventions; it never invents a live price\n"
        "• <b>📈 Live Market Prices</b> fetches real quotes (fx, gold, oil,\n"
        "   indices, yields) so price questions get a number, not a refusal\n"
        "• <b>🖼 Screenshot First Race</b> keeps one picture for this group and\n"
        "   posts it when a host asks (\"screenshot\", \"ss\", \"first ss\"); tap the\n"
        "   button to send or replace it. It posts immediately - both races\n"
        "   skip the human delay, because a delay loses a race. <b>SS trigger\n"
        "   words</b> below add your own signals, matched anywhere and first.\n"
        "• <b>⚽ Identify Censored Players</b> reverse-image searches a "
        "footballer photo whose face is scribbled out, blurred, cropped, or "
        "blacked over and replies with only the player's name when the match "
        "is confident. It is footballer-only - never private people or "
        "general celebrities - and weak matches fall through to the normal "
        "photo answer. Reverse matching tries the free routes first - a "
        "direct Google Lens upload (no key needed), then a SerpApi Google "
        "Lens key if you save one under AI Providers &amp; Models (free "
        "plan: 250 searches/month; their proxies get past blocks that stop "
        "the direct upload), a Google Cloud Vision key (Web Detection; "
        "first 1,000/month free), then keyless no-account routes - TinEye "
        "exact copies, Baidu graph, Bing website visual search - and a "
        "keyless Yandex upload. When this "
        "is on, the photo is sent to those services.\n"
        f"• <b>🏷 Trigger Keywords:</b> {kw}\n"
        "• <b>📢 Only Paired-Channel Posts</b> answers only the mirrored posts of "
        "the\n"
        "   channel paired with this group - the ones that arrive with the "
        "channel's\n"
        "   icon on top - and ignores every other message. It overrides "
        "<b>Who\n"
        "   triggers</b>: the channel's post is answered even under Admins Only.\n"
        "   A group with no paired channel never matches - leave it OFF there."
    )


def _delay_picker_text(group: GroupConfig) -> str:
    current = int(group.human_delay_ms)
    shown = "Off" if current <= 0 else f"{current / 1000:g}s"
    return (
        f"⏳ <b>Human Delay: {html.escape(group.title)}</b>\n\n"
        f"Current: <b>{shown}</b>\n\n"
        "How long the bot waits before posting a reply, measured from the moment "
        "the question arrived. It applies to <b>every</b> reply type — instant "
        "math, Forex formulas, Exness history, model answers and photo "
        "questions — so the number means the same thing everywhere.\n\n"
        "A slower answer already past the delay posts immediately; the delay is "
        "a minimum, not an extra wait.\n\n"
        "<i>Both races - First Comment and Screenshot - ignore this delay "
        "entirely and post the moment they are recognised: a delay loses a "
        "race by construction.</i>\n\n"
        "Pick a delay:"
    )


@router.callback_query(F.data.startswith("gdelay:"))
async def cb_delay_picker(callback: CallbackQuery, ctx: AppContext) -> None:
    """Open the delay picker, or save the chosen value.

    A picker rather than a cycle because the range now runs to 5 s: eleven stops
    tapped one at a time is how the wrong value gets saved during a live
    giveaway.
    """
    parts = (callback.data or "").split(":")
    # gdelay:menu:<cid>:<page>:<mode>  |  gdelay:<cid>:<ms>:<page>:<mode>
    if len(parts) > 1 and parts[1] == "menu":
        chat_id = int(parts[2])
        back_page = int(parts[3])
        mode_flag = parts[4] if len(parts) > 4 else "d"
        group = await ctx.db.get_group(chat_id)
        if not group:
            await callback.answer("Group not found", show_alert=True)
            return
        await callback.answer()
        await safe_edit_text(
            callback,
            _delay_picker_text(group),
            reply_markup=delay_picker_kb(group, back_page, mode_flag),
        )
        return

    chat_id = int(parts[1])
    chosen = int(parts[2])
    back_page = int(parts[3])
    mode_flag = parts[4] if len(parts) > 4 else "d"

    group = await ctx.db.get_group(chat_id)
    if not group:
        await callback.answer("Group not found", show_alert=True)
        return
    group.human_delay_ms = chosen
    await ctx.db.save_group(group)
    await ctx.userbot.reload_cache()
    await callback.answer("Off" if chosen == 0 else f"Delay: {chosen / 1000:g}s")
    await safe_edit_text(
        callback,
        _group_settings_text(group),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


@router.callback_query(F.data.startswith("grp:list:"))
async def cb_group_list(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    await callback.answer()
    parts = (callback.data or "").split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    wizard_mode = len(parts) > 3 and parts[3] == "w"

    groups = await ctx.db.list_groups()
    if not groups and ctx.userbot.is_connected:
        await safe_edit_text(callback, "🔄 Syncing your Telegram groups for the first time...")
        try:
            await ctx.userbot.sync_groups()
        except Exception as exc:
            await safe_edit_text(callback, f"❌ Sync failed: <code>{html.escape(str(exc))}</code>")
            return

    await _render_group_list(callback, ctx, state, page=page, wizard_mode=wizard_mode)


@router.callback_query(F.data.startswith("grp:sync:"))
async def cb_group_sync(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    wizard_mode = (callback.data or "").endswith(":w")
    if not ctx.userbot.is_connected:
        await callback.answer("Userbot is offline! Reconnect in Account menu.", show_alert=True)
        return
    await callback.answer("Syncing groups from Telegram...")
    try:
        await ctx.userbot.sync_groups()
    except Exception as exc:
        await safe_edit_text(callback, f"❌ Sync failed: <code>{html.escape(str(exc))}</code>")
        return
    await _render_group_list(callback, ctx, state, page=0, wizard_mode=wizard_mode)


@router.callback_query(F.data.startswith("grp:tog:"))
async def cb_group_toggle(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    parts = (callback.data or "").split(":")
    chat_id = int(parts[2])
    page = int(parts[3])
    wizard_mode = len(parts) > 4 and parts[4] == "w"

    updated = await ctx.db.toggle_group_enabled(chat_id)
    await ctx.userbot.reload_cache()
    if updated and updated.enabled and updated.sender_filter == "admins":
        # Warm admin cache immediately so the very first giveaway question is instant
        await ctx.userbot.refresh_group_admins(chat_id)

    status_txt = f"{'✅ Enabled' if updated and updated.enabled else '⬜ Disabled'}"
    await callback.answer(status_txt)
    await _render_group_list(callback, ctx, state, page=page, wizard_mode=wizard_mode)


@router.callback_query(F.data == "grp:disable_all")
async def cb_group_disable_all(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    await ctx.db.disable_all_groups()
    await ctx.userbot.reload_cache()
    await callback.answer("All groups disabled")
    await _render_group_list(callback, ctx, state, page=0, wizard_mode=False)


@router.callback_query(F.data.startswith("grp:search:"))
async def cb_group_search(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    mode_flag = (callback.data or "").split(":")[2]
    await state.update_data(group_search_mode=mode_flag)
    await state.set_state(GroupStates.waiting_search_query)
    await safe_edit_text(
        callback,
        "🔍 <b>Search Groups</b>\n\nSend part of the group name or @username:",
    )


@router.message(NotACommand(), GroupStates.waiting_search_query)
async def msg_group_search(message: Message, ctx: AppContext, state: FSMContext) -> None:
    query = (message.text or "").strip()
    data = await state.get_data()
    wizard_mode = data.get("group_search_mode") == "w"
    await state.set_state(None)
    await state.update_data(group_search_query=query)
    await _render_group_list(message, ctx, state, page=0, wizard_mode=wizard_mode)


@router.callback_query(F.data.startswith("grp:clear_search:"))
async def cb_clear_search(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    await callback.answer("Search cleared")
    wizard_mode = (callback.data or "").endswith(":w")
    await state.update_data(group_search_query=None)
    await _render_group_list(callback, ctx, state, page=0, wizard_mode=wizard_mode)


# ----------------------------------------------------------------------
# Per-Group Settings Editor
# ----------------------------------------------------------------------


@router.callback_query(F.data.startswith("grp:cfg:"))
async def cb_group_cfg(callback: CallbackQuery, ctx: AppContext) -> None:
    await callback.answer()
    parts = (callback.data or "").split(":")
    chat_id = int(parts[2])
    back_page = int(parts[3])
    mode_flag = parts[4] if len(parts) > 4 else "d"

    group = await ctx.db.get_group(chat_id)
    if not group:
        await callback.answer("Group not found", show_alert=True)
        return
    await safe_edit_text(
        callback,
        _group_settings_text(group),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


@router.callback_query(F.data.startswith("gcfg:"))
async def cb_group_cfg_update(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    parts = (callback.data or "").split(":")
    chat_id = int(parts[1])
    field = parts[2]
    back_page = int(parts[3])
    mode_flag = parts[4] if len(parts) > 4 else "d"

    group = await ctx.db.get_group(chat_id)
    if not group:
        await callback.answer("Group not found", show_alert=True)
        return

    if field == "keywords":
        await callback.answer()
        await state.update_data(
            kw_chat_id=chat_id, kw_back_page=back_page, kw_mode_flag=mode_flag
        )
        await state.set_state(GroupStates.waiting_trigger_keywords)
        await safe_edit_text(
            callback,
            f"🏷 <b>Trigger Keywords for {html.escape(group.title)}</b>\n\n"
            "Send comma-separated keywords that a message MUST contain to trigger an answer "
            "(example: <code>Q:, Question, Giveaway, Trivia</code>).\n\n"
            "Send <code>clear</code> to return to automatic detection.",
        )
        return

    if field == "fcwords":
        await callback.answer()
        await state.update_data(
            fcw_chat_id=chat_id, fcw_back_page=back_page, fcw_mode_flag=mode_flag
        )
        await state.set_state(GroupStates.waiting_first_comment_triggers)
        await safe_edit_text(callback, _race_words_prompt(group, "first_comment"))
        return

    if field == "sswords":
        await callback.answer()
        await state.update_data(
            ssw_chat_id=chat_id, ssw_back_page=back_page, ssw_mode_flag=mode_flag
        )
        await state.set_state(GroupStates.waiting_screenshot_triggers)
        await safe_edit_text(callback, _race_words_prompt(group, "screenshot"))
        return

    if field == "admins":
        admins = await ctx.userbot.refresh_group_admins(chat_id)
        await callback.answer(f"Cached {len(admins)} group admins!", show_alert=True)
        return

    if field == "enabled":
        group.enabled = not group.enabled
    elif field == "chpost":
        group.channel_posts_only = not group.channel_posts_only
    elif field == "sender":
        group.sender_filter = _next_in_cycle(_SENDER_CYCLE, group.sender_filter)
    elif field == "style":
        group.answer_style = _next_in_cycle(_STYLE_CYCLE, group.answer_style)
    elif field == "detect":
        group.detection_mode = _next_in_cycle(_DETECT_CYCLE, group.detection_mode)
    elif field == "reply":
        group.reply_to_message = not group.reply_to_message
    elif field == "math":
        group.local_math_enabled = not group.local_math_enabled
    elif field == "firstcmt":
        group.first_comment_enabled = not group.first_comment_enabled
    elif field == "screenshot":
        # Two reasons to open the screen instead of flipping the switch:
        #   1. Turning it ON with no picture stored would enable a feature that
        #      can only ever stay silent.
        #   2. Once a picture *is* stored, the picture is what this button is
        #      about - and the screen is the only place to replace or remove it.
        #      It used to fall through to a bare toggle, so the owner tapped
        #      "Screenshot First Race", saw the badge flip, and got no mention of
        #      the screenshot at all: the replace feature was unreachable in
        #      exactly the situation it exists for.
        if await ctx.db.screenshot_info(chat_id) is None or group.screenshot_enabled:
            await callback.answer()
            await _open_screenshot_screen(callback, ctx, state, group, back_page, mode_flag)
            return
        # OFF with a picture stored: turning it on is a real toggle.
        group.screenshot_enabled = True
    elif field == "vision":
        group.vision_enabled = not group.vision_enabled
    elif field == "playerid":
        group.identify_censored_players_enabled = (
            not group.identify_censored_players_enabled
        )
    elif field == "forex":
        group.forex_enabled = not group.forex_enabled
    elif field == "fxlive":
        group.forex_live_data = not group.forex_live_data
    elif field == "cooldown":
        group.cooldown_seconds = _next_in_cycle(_COOLDOWN_CYCLE, group.cooldown_seconds)
    elif field == "delay":
        # Backwards compatibility: an old message's keyboard may still carry the
        # cycling callback. Open the picker instead of silently stepping.
        await callback.answer()
        await safe_edit_text(
            callback,
            _delay_picker_text(group),
            reply_markup=delay_picker_kb(group, back_page, mode_flag),
        )
        return
    elif field == "context":
        group.context_messages = _next_in_cycle(_CONTEXT_CYCLE, group.context_messages)

    await ctx.db.save_group(group)
    await ctx.userbot.reload_cache()
    if group.enabled and group.sender_filter == "admins":
        await ctx.userbot.refresh_group_admins(chat_id)

    await callback.answer("Updated")
    await safe_edit_text(
        callback,
        _group_settings_text(group),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


SCREENSHOT_HELP = (
    "🖼 <b>Screenshot for {title}</b>\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "{status}\n\n"
    "<b>Send the picture as a photo or an image file.</b>\n"
    "A screenshot, a vote card, a receipt, a chart - whatever the hosts accept. "
    "It is stored inside the bot's database, so it survives a restart and is "
    "still there tomorrow.\n\n"
    "When a host in this group asks for one - <code>screenshot</code>, "
    "<code>ss</code>, <code>first ss</code>, <code>send screenshot</code> - the "
    "bot posts this picture. The human delay applies in full.\n\n"
    "<i>Sending a new picture replaces the old one. Nothing is posted until a "
    "host asks.</i>"
)


async def _screenshot_status(ctx: AppContext, chat_id: int) -> str:
    info = await ctx.db.screenshot_info(chat_id)
    if info is None:
        return "📷 <b>No picture saved yet</b> — send one below to store it."
    size_kb = max(1, int(info["byte_size"]) // 1024)
    age = _human_age(str(info.get("updated_at") or ""))
    when = f" · saved {age}" if age else ""
    return f"✅ <b>Saved:</b> {size_kb} KB{when}"


def _human_age(stamp: str) -> str:
    """"saved 5 minutes ago" for the stored picture, from its ISO timestamp.

    A screenshot that was replaced an hour ago and one from last week look
    identical as "412 KB", and knowing which is which is the whole question when
    a host says the bot posted the wrong picture.
    """
    if not stamp:
        return ""
    try:
        from datetime import datetime

        when = datetime.fromisoformat(stamp)
        seconds = max(0, int((datetime.now(when.tzinfo) - when).total_seconds()))
    except Exception:  # pragma: no cover - malformed timestamp is not fatal
        return ""
    for limit, unit in ((60, "second"), (3600, "minute"), (86400, "hour")):
        if seconds < limit:
            divisor = 1 if limit == 60 else (60 if limit == 3600 else 3600)
            value = max(1, seconds // divisor)
            return f"{value} {unit}{'s' if value != 1 else ''} ago"
    days = max(1, seconds // 86400)
    return f"{days} day{'s' if days != 1 else ''} ago"


async def _open_screenshot_screen(
    callback: CallbackQuery,
    ctx: AppContext,
    state: FSMContext,
    group: GroupConfig,
    back_page: int,
    mode_flag: str,
) -> None:
    """Ask for the picture, remembering which group and screen to return to."""
    await state.update_data(
        shot_chat_id=group.chat_id,
        shot_back_page=back_page,
        shot_mode_flag=mode_flag,
    )
    await state.set_state(GroupStates.waiting_screenshot)
    await safe_edit_text(
        callback,
        SCREENSHOT_HELP.format(
            title=html.escape(group.title),
            status=await _screenshot_status(ctx, group.chat_id),
        ),
        reply_markup=screenshot_screen_kb(group.chat_id, back_page, mode_flag),
    )


@router.message(NotACommand(), GroupStates.waiting_screenshot, F.text.strip().lower() == "cancel")
async def msg_screenshot_cancel(message: Message, ctx: AppContext, state: FSMContext) -> None:
    """A typed "cancel" leaves the upload step, as the prompt invites.

    Separate from the generic /cancel handler on purpose. /cancel clears the
    whole FSM, which is right for the login wizard and wrong here: the owner
    who cancels an upload wants their group's settings back, not the dashboard.
    It must also be a *separate* handler, registered before the generic one,
    because "which handler wins" is registration order, not the more specific
    filter.
    """
    data = await state.get_data()
    chat_id = data.get("shot_chat_id")
    back_page = int(data.get("shot_back_page", 0))
    mode_flag = str(data.get("shot_mode_flag", "d"))
    await state.set_state(None)
    group = await ctx.db.get_group(int(chat_id)) if chat_id is not None else None
    if group is None:
        await message.answer("Cancelled. Send /start to open the dashboard.")
        return
    await message.answer(
        _group_settings_text(group),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


@router.callback_query(F.data.startswith("gshot:"))
async def cb_screenshot(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    """Open the upload screen, or remove the stored picture."""
    parts = (callback.data or "").split(":")
    # gshot:open:<cid>:<page>:<mode>  |  gshot:del:<cid>:<page>:<mode>
    action = parts[1] if len(parts) > 1 else "open"
    chat_id = int(parts[2])
    back_page = int(parts[3]) if len(parts) > 3 else 0
    mode_flag = parts[4] if len(parts) > 4 else "d"

    group = await ctx.db.get_group(chat_id)
    if not group:
        await callback.answer("Group not found", show_alert=True)
        return

    if action == "del":
        removed = await ctx.db.delete_screenshot(chat_id)
        # The flag goes off with the picture: "ON but nothing stored" is a
        # setting that silently does nothing, and the owner would have no way to
        # tell a broken feature from one they switched off.
        if removed and group.screenshot_enabled:
            group.screenshot_enabled = False
            await ctx.db.save_group(group)
            await ctx.userbot.reload_cache()
        await callback.answer("Screenshot deleted" if removed else "Nothing stored")
        await _open_screenshot_screen(callback, ctx, state, group, back_page, mode_flag)
        return

    if action == "new":
        # Replace: show what is stored *right now* before asking for a new one,
        # so "replace" is not a blind overwrite. The current picture stays in the
        # database until a new upload actually lands.
        stored = await ctx.db.get_screenshot(chat_id)
        if stored is not None:
            await callback.answer("Send the new picture")
            await _show_current_then_upload(
                callback, ctx, state, group, stored, back_page, mode_flag
            )
            return

    await callback.answer()
    await _open_screenshot_screen(callback, ctx, state, group, back_page, mode_flag)


async def _show_current_then_upload(
    callback: CallbackQuery,
    ctx: AppContext,
    state: FSMContext,
    group: GroupConfig,
    stored: tuple[bytes, str],
    back_page: int,
    mode_flag: str,
) -> None:
    """Post the stored picture with an upload prompt instead of editing text.

    The upload screen is normally a text message. Showing the existing picture
    needs a photo, and a photo cannot be produced by editing a text message - so
    this posts one message (the picture, captioned with the prompt) and leaves
    the FSM in the same ``waiting_screenshot`` state the text screen sets. The
    owner can then send a new picture, or tap a button below it.
    """
    await state.update_data(
        shot_chat_id=group.chat_id,
        shot_back_page=back_page,
        shot_mode_flag=mode_flag,
    )
    await state.set_state(GroupStates.waiting_screenshot)
    if callback.message is None:  # pragma: no cover - callback always has one here
        return
    image, mime = stored
    info = await ctx.db.screenshot_info(group.chat_id)
    size_kb = max(1, int(info["byte_size"]) // 1024) if info else max(1, len(image) // 1024)
    from aiogram.types import BufferedInputFile

    ext = "png" if "png" in (mime or "").lower() else "jpg"
    await callback.message.answer_photo(
        BufferedInputFile(image, filename=f"screenshot.{ext}"),
        caption=(
            f"🔄 <b>Replace the screenshot for {html.escape(group.title)}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"☝️ This is the picture stored now ({size_kb} KB).\n\n"
            "<b>Send the new picture</b> as a photo or an image file and it "
            "replaces this one.\n\n"
            "<i>Nothing changes until you send it — the picture above stays in "
            "place if you change your mind.</i>"
        ),
        reply_markup=screenshot_screen_kb(group.chat_id, back_page, mode_flag),
    )


@router.message(NotACommand(), GroupStates.waiting_screenshot)
async def msg_screenshot(message: Message, ctx: AppContext, state: FSMContext) -> None:
    """Store the picture the owner just sent for this group.

    Accepts a photo or an image sent as a file - hosts receive both, and
    refusing the second only because Telegram wrapped it in a document would be
    an arbitrary rule the owner cannot see. Anything else gets an explanation
    and stays on this screen rather than dropping the state.
    """
    data = await state.get_data()
    chat_id = data.get("shot_chat_id")
    back_page = int(data.get("shot_back_page", 0))
    mode_flag = str(data.get("shot_mode_flag", "d"))
    if chat_id is None:
        await state.set_state(None)
        await message.answer(
            "⚠️ That upload step expired (the bot restarted).\n\n"
            "Open <b>/dashboard → 👥 Groups → your group → 🖼 Screenshot</b> and send it again."
        )
        return

    group = await ctx.db.get_group(int(chat_id))
    if not group:
        await state.set_state(None)
        await message.answer("❌ That group is no longer in the list.")
        return

    document = message.document
    mime = ""
    if message.photo:
        mime = "image/jpeg"
    elif document is not None:
        mime = str(document.mime_type or "")
        if not mime.startswith("image/"):
            await message.answer(
                "🖼 That is not an image.\n\n"
                "Send a <b>photo</b>, or an image file (PNG, JPG). "
                "PDFs and videos cannot be posted as a screenshot."
            )
            return
    else:
        await message.answer(
            "🖼 Send the <b>picture</b> itself, not text.\n\n"
            "A photo, or an image file. Send /cancel to go back."
        )
        return

    # ``message.download()`` does not exist in aiogram 3 - there is no such
    # method on ``Message`` at all. Every upload therefore raised
    # ``AttributeError``, which the ``except`` below swallowed into "I could not
    # download that picture", even though the picture was fine. Downloads live on
    # the Bot: ``bot.download(<Downloadable | file_id>)``.
    #
    # For a photo, Telegram sends several resized copies and the *last* one is
    # the largest. Downloading "the message" would be ambiguous anyway, so the
    # biggest render is chosen explicitly; a document is downloaded as-is.
    target = document if document is not None else (message.photo or [None])[-1]
    if target is None:  # pragma: no cover - guarded by the branches above
        await message.answer("🖼 Send the picture itself, not text.")
        return

    try:
        blob = await message.bot.download(target)
    except Exception as exc:  # noqa: BLE001 - a failed download is not fatal
        logger.warning("Could not download the uploaded screenshot: %s", exc)
        blob = None
    if not blob:
        # Say what actually failed. "Send it as a photo (not as a file)" was
        # wrong advice for a photo, and blaming the format hides the real
        # causes: a >20 MB upload, or the host's bot token lacking access.
        await message.answer(
            "⚠️ <b>I could not fetch that picture from Telegram.</b>\n\n"
            "The upload itself was fine — the download failed on my side. "
            "The usual reasons:\n"
            "• The file is <b>larger than 20 MB</b>, which Telegram will not let a "
            "bot download.\n"
            "• The transfer timed out on a slow connection.\n\n"
            "Try again with a smaller screenshot, or send it as a "
            "<b>photo</b> (Telegram compresses photos, so they stay small)."
        )
        return

    # ``bot.download()`` returns a ``BytesIO``, not ``bytes``. It is truthy, so it
    # sailed past the "did the download work?" check, and ``bytes(BytesIO)``
    # raises ``TypeError: 'bytes' object cannot be interpreted as an integer`` -
    # which landed in the generic handler below as "Could not save that picture.
    # Try again." on every single upload, with nothing wrong with the picture.
    # Take the bytes out of the stream properly, whatever shape it came back in.
    data = blob.getvalue() if hasattr(blob, "getvalue") else bytes(blob)

    try:
        await ctx.db.save_screenshot(int(chat_id), data, mime=mime)
    except ValueError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}.\n\nSend a smaller picture.")
        return
    except Exception as exc:  # noqa: BLE001 - storage must not crash the bot
        logger.exception("Failed storing screenshot: %s", exc)
        # "Try again" was the entire message, so a definite failure looked like a
        # flaky upload and the owner retried forever. Name the error: on a free
        # host the database lives on an ephemeral disk, and a disk that is full
        # or read-only is the usual reason a picture will not store.
        await message.answer(
            "⚠️ <b>I could not store that picture.</b>\n\n"
            f"<code>{html.escape(type(exc).__name__)}: "
            f"{html.escape(str(exc)[:160])}</code>\n\n"
            "The upload itself was fine, so resending it will hit the same wall. "
            "The usual cause is the host's disk: either it is full, or it is "
            "read-only / ephemeral. Send /diag to check storage."
        )
        return

    # Saving the picture switches the feature on: an image with no way to use it
    # is the confusing half of the same mistake the toggle guards against.
    group.screenshot_enabled = True
    await ctx.db.save_group(group)
    await ctx.userbot.reload_cache()
    await state.set_state(None)

    info = await ctx.db.screenshot_info(int(chat_id))
    size_kb = max(1, int(info["byte_size"]) // 1024) if info else 0
    await message.answer(
        f"✅ <b>Screenshot saved for {html.escape(group.title)}</b> ({size_kb} KB)\n\n"
        "🟢 The race is now <b>ON</b> for this group.\n"
        "When a host asks for a screenshot the bot will post this picture, "
        f"waiting {_delay_shown(group)} first (your human delay).\n\n"
        "<i>The bot will not post it unasked.</i>",
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


def _race_words_prompt(group: GroupConfig, which: str) -> str:
    """The screen that asks for one race's own trigger words.

    Spelled out rather than hinted: the whole point of these words is that they
    match differently from the built-ins (anywhere, inside other words), and an
    owner who does not know that will type a phrase and wonder why half of it
    never fires.
    """
    if which == "first_comment":
        state_line = (
            "The race itself is <b>ON</b> - your words fire as soon as they appear."
            if group.first_comment_enabled
            else "The race itself is <b>OFF</b>: turn it on for your words to fire."
        )
        return (
            f"🏁 <b>First Comment trigger words - {html.escape(group.title)}</b>\n\n"
            "Send the words that fire this race, comma-separated "
            "(example: <code>go, gooo, comment</code>).\n\n"
            "They are matched <b>anywhere</b> in the message as a plain run of "
            "letters in order, with no word boundary - so <code>go</code> also "
            "fires on <code>letsgo</code>, <code>going</code> and <code>ego</code> "
            "- and they are checked <b>before</b> the built-in phrases, so a word "
            "you set always wins.\n\n"
            f"{state_line}\n\n"
            "Send <code>clear</code> to go back to the built-in phrases only."
        )
    state_line = (
        "The race itself is <b>ON</b> - your words fire as soon as they appear."
        if group.screenshot_enabled
        else "The race itself is <b>OFF</b>: turn it on for your words to fire."
    )
    return (
        f"🖼 <b>Screenshot trigger words - {html.escape(group.title)}</b>\n\n"
        "Send the words that fire this race, comma-separated "
        "(example: <code>pic, dropit, ss</code>).\n\n"
        "They are matched <b>anywhere</b> in the message as a plain run of "
        "letters in order, with no word boundary - so <code>pic</code> also fires "
        "on <code>picture</code> - and they are checked <b>before</b> the "
        "built-in phrases, so a word you set always wins.\n\n"
        "One exception: a message asking for private data (balance, password, "
        "KYC...) is never answered with the stored picture, whatever the words "
        "are.\n\n"
        f"{state_line}\n\n"
        "Send <code>clear</code> to go back to the built-in phrases only."
    )


def _delay_shown(group: GroupConfig) -> str:
    if int(group.human_delay_ms) <= 0:
        return "no time at all"
    return f"{int(group.human_delay_ms) / 1000:g}s"


@router.message(NotACommand(), GroupStates.waiting_first_comment_triggers)
async def msg_first_comment_triggers(
    message: Message, ctx: AppContext, state: FSMContext
) -> None:
    """Save the owner's first-comment words for one group."""
    await _save_race_triggers(message, ctx, state, "first_comment")


@router.message(NotACommand(), GroupStates.waiting_screenshot_triggers)
async def msg_screenshot_triggers(
    message: Message, ctx: AppContext, state: FSMContext
) -> None:
    """Save the owner's screenshot words for one group."""
    await _save_race_triggers(message, ctx, state, "screenshot")


async def _save_race_triggers(
    message: Message, ctx: AppContext, state: FSMContext, which: str
) -> None:
    """Store one race's trigger words and return to the group settings screen.

    Shared by both states: the only differences are the field, the FSM slot
    prefix and the confirmation line, and three copies of this would drift apart
    the first time the settings screen changes.
    """
    prefix = "fcw" if which == "first_comment" else "ssw"
    raw = (message.text or "").strip()
    data = await state.get_data()
    chat_id = int(data[f"{prefix}_chat_id"])
    back_page = int(data.get(f"{prefix}_back_page", 0))
    mode_flag = str(data.get(f"{prefix}_mode_flag", "d"))
    await state.set_state(None)

    group = await ctx.db.get_group(chat_id)
    if not group:
        await message.answer("❌ Group not found.")
        return

    # The same "clear" spelling the question keywords accept: the owner should
    # not have to learn a second way to undo the same kind of setting.
    words = "" if raw.lower() in ("clear", "none", "-") else raw
    if which == "first_comment":
        group.first_comment_triggers = words
    else:
        group.screenshot_triggers = words
    await ctx.db.save_group(group)
    await ctx.userbot.reload_cache()

    # Show them back the way the matcher will read them: trimmed, lowercased,
    # no empty entries - so what the owner sees is what fires.
    saved_words = (
        group.first_comment_trigger_list()
        if which == "first_comment"
        else group.screenshot_trigger_list()
    )
    saved = ", ".join(saved_words)
    label = "First Comment" if which == "first_comment" else "Screenshot"
    await message.answer(
        (
            f"✅ <b>{label} trigger words saved for {html.escape(group.title)}</b>\n"
            f"<code>{html.escape(saved)}</code>\n\n"
            "Matched anywhere in the message, checked before the built-in "
            "phrases."
            if saved
            else f"✅ <b>{label} trigger words cleared for {html.escape(group.title)}</b>"
            "\nThe built-in phrases are back in charge."
        ),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )


@router.message(NotACommand(), GroupStates.waiting_trigger_keywords)
async def msg_trigger_keywords(message: Message, ctx: AppContext, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    data = await state.get_data()
    chat_id = int(data["kw_chat_id"])
    back_page = int(data.get("kw_back_page", 0))
    mode_flag = str(data.get("kw_mode_flag", "d"))
    await state.set_state(None)

    group = await ctx.db.get_group(chat_id)
    if not group:
        await message.answer("❌ Group not found.")
        return

    group.trigger_keywords = "" if raw.lower() in ("clear", "none", "-") else raw
    await ctx.db.save_group(group)
    await ctx.userbot.reload_cache()

    await message.answer(
        _group_settings_text(group),
        reply_markup=group_config_kb(group, back_page, mode_flag),
    )
