"""Inline keyboard builders for the Setup Wizard, Group Selector, and Dashboard."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ..ai.providers import PROVIDERS, chat_providers
from ..storage.database import GroupConfig

GROUPS_PER_PAGE = 7


#: The human delay values offered in the picker, in milliseconds.
#:
#: A picker rather than a cycle: nine stops is far too many to tap through one
#: at a time, and "tap five times and hope" is how the wrong delay gets saved
#: during a live giveaway. 500 ms steps up to 5 s.
HUMAN_DELAY_CHOICES = (0, 500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000)


def _delay_label(human_delay_ms: int) -> str:
    """Describe the delay by what it does, not just by its number.

    The setting is measured from the message arriving to the reply being posted,
    for every answer type. Saying so on the button is cheaper than the support
    question "does this apply to the instant answers too?".
    """
    if human_delay_ms <= 0:
        return "⏳ Delay: Off"
    seconds = human_delay_ms / 1000.0
    pretty = f"{seconds:g}s"
    return f"⏳ Delay: {pretty} (all replies)"


def main_dashboard_kb(global_enabled: bool, notify_on: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="⏸ Pause Responder" if global_enabled else "▶️ Resume Responder",
        callback_data="dash:toggle_global",
    )
    b.button(text="🔄 Refresh", callback_data="dash:home")
    b.button(text="👥 Select & Configure Groups", callback_data="grp:list:0")
    b.button(text="📡 Channel Q&A Mode", callback_data="chq:menu")
    b.button(text="🤖 AI Providers & Models", callback_data="ai:menu")
    b.button(text="🧪 Test Q&A Simulator", callback_data="dash:sim")
    b.button(text="📊 Stats & Recent Logs", callback_data="dash:stats")
    b.button(
        text=f"📣 Alerts: {'ON' if notify_on else 'OFF'}",
        callback_data="dash:toggle_notify",
    )
    b.button(text="⚙️ Account & Setup", callback_data="dash:account")
    b.adjust(2, 1, 1, 1, 2, 2)
    return b.as_markup()


def channel_mode_kb(enabled: bool) -> InlineKeyboardMarkup:
    """Controls for the separate channel-source / DM-destination mode."""
    b = InlineKeyboardBuilder()
    b.button(
        text="🔴 Turn OFF" if enabled else "🟢 Turn ON",
        callback_data="chq:toggle",
    )
    b.button(text="✏️ Set source channel", callback_data="chq:set_source")
    b.button(text="🎯 Set destination account", callback_data="chq:set_destination")
    b.button(text="⬅️ Back", callback_data="dash:home")
    b.adjust(1, 1, 1, 1)
    return b.as_markup()


def wizard_welcome_kb(has_env_creds: bool, is_connected: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if is_connected:
        b.button(text="✅ Keep Connected Account → AI Setup", callback_data="wiz:ai_step")
        b.button(text="🔄 Switch Telegram Account", callback_data="wiz:step1_creds")
    else:
        if has_env_creds:
            b.button(text="⚡ Use API ID & Hash from .env", callback_data="wiz:use_env_creds")
        b.button(text="🚀 Start Guided Setup", callback_data="wiz:step1_creds")
    b.adjust(1)
    return b.as_markup()


def wizard_login_method_kb(one_phone_qr: bool = True) -> InlineKeyboardMarkup:
    """Login methods, ordered by how likely they are to end in a live session.

    The old order put email first on the theory that it is "the one channel
    third-party apps still get". It is not: Telegram only sends an email code
    once a login email has been set up for the account, so for most accounts
    that button is another waiting screen. Meanwhile the QR route was labelled
    "needs a second device" - true for the *camera*, but when this deployment
    serves the one-phone browser page (``one_phone_qr``) the same phone can
    approve the login and no code is involved at all.

    Order:
    1) QR - needs no delivery, and on a public deployment needs no second phone.
    2) Phone + keypad - the right choice when Telegram does deliver.
    3) Pasted StringSession - no delivery, but needs a machine to make it.
    4) Email - kept, but honest about being a setup step.
    """
    b = InlineKeyboardBuilder()
    qr_label = (
        "📷 QR / One-Phone Login (no code)"
        if one_phone_qr
        else "📷 QR Code (scan with another device)"
    )
    b.button(text=qr_label, callback_data="wiz:login_qr")
    b.button(text="📱 Login with Phone + OTP Keypad", callback_data="wiz:login_phone")
    b.button(text="🔑 Paste Existing StringSession", callback_data="wiz:login_session")
    b.button(text="📧 Login With Email Code", callback_data="wiz:emailcode")
    b.button(text="⬅️ Re-enter API Credentials", callback_data="wiz:step1_creds")
    b.adjust(1)
    return b.as_markup()


def otp_keypad_kb(current_digits: str) -> InlineKeyboardMarkup:
    """Inline numeric keypad so users NEVER send raw Telegram OTP codes as plain chat text."""
    b = InlineKeyboardBuilder()
    for d in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
        b.button(text=d, callback_data=f"otp:d:{d}")
    b.button(text="⌫", callback_data="otp:back")
    b.button(text="0", callback_data="otp:d:0")
    b.button(text="🗑 Clear", callback_data="otp:clear")
    b.button(
        text=f"✅ Submit ({len(current_digits)} digits)" if current_digits else "✅ Submit",
        callback_data="otp:submit",
    )
    # The in-app channel puts the code in Telegram's verified service chat as a
    # sentence, so pasting it is the reliable way to enter it.
    b.button(text="📋 Paste the code", callback_data="otp:paste")
    b.button(text="🔄 Resend Code", callback_data="otp:resend")
    b.button(text="❓ No code received?", callback_data="otp:help")
    # The route that cannot fail to deliver, right after the keypad itself.
    # This is what a third-party api_id actually needs: Telegram stops sending
    # codes to clients using their own API ID (in-app copy withheld since early
    # 2026, Telethon #4730), and no client-side change can reverse that. The
    # login has to happen without a code.
    b.button(text="📷 Use QR Login Instead", callback_data="wiz:login_qr")
    b.button(text="🔑 Paste a StringSession", callback_data="wiz:login_session")
    # Kept as a route, but no longer in front of the no-code ones: Telegram only
    # delivers an email code after a login email is set up, so it is a dead end
    # for most accounts - which is why it must not look like the easy way out.
    b.button(text="📧 Try an email code instead", callback_data="wiz:emailcode")
    b.button(text="❌ Cancel", callback_data="wiz:login_method")
    b.adjust(3, 3, 3, 3, 1, 2, 1, 1, 1, 1, 1)
    return b.as_markup()


def provider_picker_kb(
    prefix: str,
    configured_keys: dict[str, str],
    include_none: bool = False,
    back_cb: str | None = None,
    answer_providers_only: bool = False,
) -> InlineKeyboardMarkup:
    """Provider buttons for a picker.

    ``answer_providers_only`` is for the primary/fallback pickers: OCR.space
    reads pictures but cannot answer a question, so appointing it as the model
    that replies would break every message. The key manager lists everything,
    because that is where its key gets added.
    """
    b = InlineKeyboardBuilder()
    specs = chat_providers() if answer_providers_only else list(PROVIDERS.values())
    for spec in specs:
        slug = spec.slug
        status = " ✅" if slug in configured_keys else ""
        b.button(text=f"{spec.emoji} {spec.name}{status}", callback_data=f"{prefix}:{slug}")
    if include_none:
        b.button(text="🚫 Disable Fallback", callback_data=f"{prefix}:none")
    if back_cb:
        b.button(text="⬅️ Back", callback_data=back_cb)
    b.adjust(1)
    return b.as_markup()


def model_picker_kb(
    provider: str,
    prefix: str,
    active_model: str | None = None,
    extra_models: list[str] | None = None,
    back_cb: str = "ai:menu",
    include_live_fetch: bool = True,
) -> tuple[InlineKeyboardMarkup, list[str]]:
    """Build model picker with safe short index callbacks (<64 bytes even for long model IDs)."""
    spec = PROVIDERS[provider]
    b = InlineKeyboardBuilder()
    model_ids: list[str] = []

    if extra_models is not None:
        for idx, model_id in enumerate(extra_models):
            model_ids.append(model_id)
            mark = "✅ " if model_id == active_model else ""
            b.button(text=f"{mark}{model_id}", callback_data=f"{prefix}:idx:{idx}")
    else:
        for idx, preset in enumerate(spec.presets):
            model_ids.append(preset.model_id)
            mark = "✅ " if preset.model_id == active_model else ""
            b.button(
                text=f"{mark}{preset.label}",
                callback_data=f"{prefix}:idx:{idx}",
            )

    if include_live_fetch:
        b.button(text="🔄 Fetch Live Models from API", callback_data=f"{prefix}:live:{provider}")
    b.button(text="✏️ Enter Custom Model ID", callback_data=f"{prefix}:custom:{provider}")
    b.button(text="⬅️ Back", callback_data=back_cb)
    b.adjust(1)
    return b.as_markup(), model_ids


def groups_list_kb(
    groups: list[GroupConfig],
    page: int,
    *,
    wizard_mode: bool = False,
    search_query: str | None = None,
) -> InlineKeyboardMarkup:
    total = len(groups)
    total_pages = max(1, (total + GROUPS_PER_PAGE - 1) // GROUPS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * GROUPS_PER_PAGE
    chunk = groups[start : start + GROUPS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    mode_flag = "w" if wizard_mode else "d"

    for g in chunk:
        icon = "✅" if g.enabled else "⬜"
        short_title = g.title[:26] + ("…" if len(g.title) > 26 else "")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {short_title}",
                    callback_data=f"grp:tog:{g.chat_id}:{page}:{mode_flag}",
                ),
                InlineKeyboardButton(
                    text="⚙️",
                    callback_data=f"grp:cfg:{g.chat_id}:{page}:{mode_flag}",
                ),
            ]
        )

    # Pagination row
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="◀️ Prev", callback_data=f"grp:list:{page - 1}:{mode_flag}"
                )
            )
        nav_row.append(
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop")
        )
        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="Next ▶️", callback_data=f"grp:list:{page + 1}:{mode_flag}"
                )
            )
        rows.append(nav_row)

    # Utility row
    util_row = [
        InlineKeyboardButton(text="🔄 Sync Groups", callback_data=f"grp:sync:{mode_flag}"),
        InlineKeyboardButton(
            text="❌ Clear Search" if search_query else "🔍 Search",
            callback_data=f"grp:clear_search:{mode_flag}"
            if search_query
            else f"grp:search:{mode_flag}",
        ),
    ]
    rows.append(util_row)

    if wizard_mode:
        rows.append(
            [
                InlineKeyboardButton(
                    text="✅ Finish Setup & Open Dashboard",
                    callback_data="wiz:finish",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(text="🚫 Disable All", callback_data="grp:disable_all"),
                InlineKeyboardButton(text="⬅️ Dashboard", callback_data="dash:home"),
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _race_words_label(raw: str) -> str:
    """Short label for a race's trigger words: the words, or what it falls back to."""
    if not raw:
        return "built-in"
    return raw[:16] + "\u2026" if len(raw) > 16 else raw


def group_config_kb(group: GroupConfig, back_page: int, mode_flag: str) -> InlineKeyboardMarkup:
    sender_labels = {
        "admins": "👑 Admins Only",
        "humans": "👥 Humans Only",
        "all": "🌐 Everyone (+Bots)",
    }
    style_labels = {
        "giveaway": "⚡ Giveaway (Ultra-Short)",
        "short": "💬 Short (1 sentence)",
        "detailed": "📖 Detailed",
    }
    detect_labels = {
        "giveaway_aggressive": "🔥 Giveaway Aggressive",
        "balanced": "⚖️ Balanced",
        "strict": "🔒 Strict (? required)",
    }

    cid = group.chat_id
    b = InlineKeyboardBuilder()
    b.button(
        text=f"Status: {'🟢 ENABLED' if group.enabled else '🔴 DISABLED'}",
        callback_data=f"gcfg:{cid}:enabled:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"Who triggers: {sender_labels.get(group.sender_filter, group.sender_filter)}",
        callback_data=f"gcfg:{cid}:sender:{back_page}:{mode_flag}",
    )
    # Placed with the trigger controls because it *is* one: it decides what the
    # group answers at all, and when it is ON it overrides "Who triggers" - the
    # channel's post must pass under Admins Only, and nothing else passes even
    # under Everyone. Saying that on the button is cheaper than a support
    # question about why Who triggers stopped working.
    b.button(
        text=f"📢 Only Paired-Channel Posts: {'ON' if group.channel_posts_only else 'OFF'}",
        callback_data=f"gcfg:{cid}:chpost:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"Answer style: {style_labels.get(group.answer_style, group.answer_style)}",
        callback_data=f"gcfg:{cid}:style:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"Detection: {detect_labels.get(group.detection_mode, group.detection_mode)}",
        callback_data=f"gcfg:{cid}:detect:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"↩️ Reply to question: {'ON' if group.reply_to_message else 'OFF'}",
        callback_data=f"gcfg:{cid}:reply:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"🧮 Instant Local Math: {'ON' if group.local_math_enabled else 'OFF'}",
        callback_data=f"gcfg:{cid}:math:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"🏁 First Comment Race: {'ON' if group.first_comment_enabled else 'OFF'}",
        callback_data=f"gcfg:{cid}:firstcmt:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"🖼 Screenshot First Race: {'ON' if group.screenshot_enabled else 'OFF'}",
        callback_data=f"gcfg:{cid}:screenshot:{back_page}:{mode_flag}",
    )
    # The owner's own words for each race. Kept on separate buttons rather than
    # one "custom triggers" screen: the two lists are edited independently, and
    # a button that opens the wrong box costs a live giveaway round trip.
    # Deliberately labelled "FC/SS trigger words" and not "First Comment
    # words": the settings tests find the race *toggle* by substring, and a
    # second button carrying the same words would be the one they find.
    b.button(
        text=f"🏁 FC trigger words: {_race_words_label(group.first_comment_triggers)}",
        callback_data=f"gcfg:{cid}:fcwords:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"🖼 SS trigger words: {_race_words_label(group.screenshot_triggers)}",
        callback_data=f"gcfg:{cid}:sswords:{back_page}:{mode_flag}",
    )
    # A separate, unambiguous door to the picture itself. The toggle above opens
    # the screen too, but a button called "Screenshot First Race" reads as an
    # on/off switch, so the replace/remove actions need a label that says what it
    # does - otherwise they are only found by accident.
    b.button(
        text="🖼 Change / Remove Screenshot",
        callback_data=f"gshot:open:{cid}:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"📷 Answer Photo Questions: {'ON' if group.vision_enabled else 'OFF'}",
        callback_data=f"gcfg:{cid}:vision:{back_page}:{mode_flag}",
    )
    b.button(
        text=(
            f"⚽ Identify Censored Players: "
            f"{'ON' if group.identify_censored_players_enabled else 'OFF'}"
        ),
        callback_data=f"gcfg:{cid}:playerid:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"💱 Forex Trading Mode: {'ON' if group.forex_enabled else 'OFF'}",
        callback_data=f"gcfg:{cid}:forex:{back_page}:{mode_flag}",
    )
    if group.forex_enabled:
        b.button(
            text=f"📈 Live Market Prices: {'ON' if group.forex_live_data else 'OFF'}",
            callback_data=f"gcfg:{cid}:fxlive:{back_page}:{mode_flag}",
        )
    b.button(
        text=f"⏱ Cooldown: {group.cooldown_seconds:g}s",
        callback_data=f"gcfg:{cid}:cooldown:{back_page}:{mode_flag}",
    )
    b.button(
        text=_delay_label(group.human_delay_ms),
        callback_data=f"gdelay:menu:{cid}:{back_page}:{mode_flag}",
    )
    kw_label = group.trigger_keywords[:18] + "…" if len(group.trigger_keywords) > 18 else (group.trigger_keywords or "Auto")
    b.button(
        text=f"🏷 Keywords: {kw_label}",
        callback_data=f"gcfg:{cid}:keywords:{back_page}:{mode_flag}",
    )
    b.button(
        text=f"🧠 Context msgs: {group.context_messages}",
        callback_data=f"gcfg:{cid}:context:{back_page}:{mode_flag}",
    )
    b.button(
        text="🔄 Refresh Group Admins",
        callback_data=f"gcfg:{cid}:admins:{back_page}:{mode_flag}",
    )
    b.button(
        text="⬅️ Back to Groups",
        callback_data=f"grp:list:{back_page}:{mode_flag}",
    )
    # Rows stated explicitly rather than with a single adjust(): the list now has
    # two conditional buttons, and a positional adjust() shifts every row after
    # a conditional one, which is how "add a button" becomes "regroup the whole
    # screen". One button per row for the wide toggles, then real pairs.
    b.adjust(1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1)
    return b.as_markup()


def screenshot_screen_kb(
    chat_id: int, back_page: int, mode_flag: str
) -> InlineKeyboardMarkup:
    """Keyboard for the screenshot upload screen for one group.

    ``🔄 Replace`` is the reason this screen is worth opening with a picture
    already stored: without it, changing a picture meant deleting it first, and
    deleting it switches the race off - three steps and a feature silently
    turned off in the middle. It sits above the destructive button, which goes
    last.
    """
    b = InlineKeyboardBuilder()
    b.button(
        text="🔄 Replace the screenshot",
        # Same upload step as "open": it asks for a picture and changes nothing
        # until a new one actually arrives.
        callback_data=f"gshot:new:{chat_id}:{back_page}:{mode_flag}",
    )
    b.button(
        text="🗑 Remove saved screenshot",
        callback_data=f"gshot:del:{chat_id}:{back_page}:{mode_flag}",
    )
    b.button(
        text="⬅️ Back to Group Settings",
        # The existing settings screen, reused rather than reimplemented.
        callback_data=f"grp:cfg:{chat_id}:{back_page}:{mode_flag}",
    )
    b.adjust(1, 1, 1)
    return b.as_markup()


def delay_picker_kb(
    group: GroupConfig, back_page: int, mode_flag: str
) -> InlineKeyboardMarkup:
    """Every delay value on its own button, current one marked.

    Two columns keeps all eleven options on one screen, which a single-column
    list of this length would not: a settings screen that needs scrolling hides
    the option the owner is looking for.
    """
    cid = group.chat_id
    b = InlineKeyboardBuilder()
    for choice in HUMAN_DELAY_CHOICES:
        mark = "✅ " if int(group.human_delay_ms) == choice else ""
        label = "Off" if choice == 0 else f"{choice / 1000:g}s"
        b.button(
            text=f"{mark}{label}",
            callback_data=f"gdelay:{cid}:{choice}:{back_page}:{mode_flag}",
        )
    b.button(
        text="⬅️ Back",
        callback_data=f"grp:cfg:{cid}:{back_page}:{mode_flag}",
    )
    b.adjust(2, 2, 2, 2, 2, 1, 1)
    return b.as_markup()


_SPEED_LABELS = {"fast": "⚡ Fastest", "balanced": "⚖️ Balanced", "smart": "🧠 Smart"}
SPEED_CYCLE = ("fast", "balanced", "smart")


def ai_menu_kb(
    has_fallback: bool, speed_mode: str = "fast", *, exness_ready: bool = False
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🔄 Switch Primary Provider", callback_data="ai:pick_primary")
    b.button(text="🧠 Change Primary Model", callback_data="ai:pick_primary_model")
    b.button(
        text=f"🚀 Response Speed: {_SPEED_LABELS.get(speed_mode, speed_mode)}",
        callback_data="ai:speed",
    )
    b.button(
        text="🛡 Change Fallback Provider" if has_fallback else "🛡 Add Fallback Provider",
        callback_data="ai:pick_fallback",
    )
    b.button(text="🔑 Add / Update API Keys", callback_data="ai:manage_keys")
    b.button(
        text="📈 Exness Prices: " + ("CONNECTED" if exness_ready else "NOT CONNECTED"),
        callback_data="exn:menu",
    )
    b.button(text="⚡ Benchmark All Configured Providers", callback_data="ai:benchmark")
    b.button(text="⬅️ Dashboard", callback_data="dash:home")
    b.adjust(1)
    return b.as_markup()


def exness_menu_kb(configured: dict[str, bool]) -> InlineKeyboardMarkup:
    """Credential entry for the Exness Trader API, one field per button."""
    b = InlineKeyboardBuilder()
    b.button(
        text=("✅ " if configured["api_key"] else "⬜ ") + "1. API Key",
        callback_data="exn:set:api_key",
    )
    b.button(
        text=("✅ " if configured["private_key"] else "⬜ ") + "2. Private Signing Key",
        callback_data="exn:set:private_key",
    )
    b.button(
        text=("✅ " if configured["account_id"] else "⬜ ") + "3. Trading Account ID",
        callback_data="exn:set:account_id",
    )
    b.button(
        text=("✅ " if configured["gateway_url"] else "⬜ ") + "4. Gateway Host",
        callback_data="exn:set:gateway_url",
    )
    b.button(text="🔌 Test Connection", callback_data="exn:test")
    b.button(text="⬅️ AI Providers", callback_data="ai:menu")
    b.adjust(1)
    return b.as_markup()


def account_menu_kb(is_connected: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if not is_connected:
        b.button(text="🔌 Reconnect Saved Session", callback_data="acc:reconnect")
    b.button(
        text="☁️ Backup This Deployment (BOT_STATE_B64)",
        callback_data="acc:export_render",
    )
    b.button(
        text="🔑 Get Session String (survives restarts)",
        callback_data="acc:session_string",
    )
    b.button(
        text="🎁 Share Setup With Someone (no credentials)",
        callback_data="acc:export_share",
    )
    b.button(text="🧭 Re-run Full Setup Wizard", callback_data="wiz:restart")
    b.button(text="🚪 Log Out Userbot Account", callback_data="acc:logout_confirm")
    b.button(text="⬅️ Dashboard", callback_data="dash:home")
    b.adjust(1)
    return b.as_markup()


def cancel_to_dashboard_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Back to Dashboard", callback_data="dash:home")
    return b.as_markup()
