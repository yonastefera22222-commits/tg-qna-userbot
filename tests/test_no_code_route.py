"""The QR screen must hand a one-phone owner a link that exists.

Three separate dead ends are pinned here, all of which the owner experienced as
"still not getting any OTP messages":

1. **The one-phone link was not on the screen.** The QR screen only renders
   ``🌐 Log In On This Phone`` when a *browser* attempt already exists.
   ``page_url()`` returns ``None`` whenever there is no attempt, which is
   exactly the state the first visit is in - so the screen offered six buttons
   and every one of them led back to a code a single phone cannot scan. The
   route existed, one button ("Send Me the Login Link") deep, and the caption
   never mentioned it.

2. **The caption sent one-phone users to the email code.** Email was explicitly
   ruled out by the owner ("forget about the email login I just want the phone
   number otp to work"), and it is the one route that does not end in a
   logged-in userbot. On a one-phone deployment the caption must lead with the
   browser page, and when the deployment has no public URL it must say so
   instead of pointing at a route that does not exist.

3. **Switching to QR left the half-finished phone attempt alive.** ``msg_phone``
   has already called ``auth.sendCode`` at that point, so the account is holding
   an unconsumed ``phone_code_hash`` and a live auth key while a second login is
   started. Nothing on the QR screen cancels it - but nothing may cancel the QR
   session either (``cancel_pending_login`` closes both), so the fix is to leave
   it alone and say so.

The promise itself is pinned too: Telegram withholds codes from third-party
``api_id``s entirely (Telethon #4730), so no screen may claim a code is waiting
when the attempt has no deliverable channel.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from qna_bot.dashboard.handlers import wizard
from qna_bot.dashboard.handlers.wizard import _qr_caption, _qr_kb
from qna_bot.userbot.login import LoginResult, LoginStatus

TOKEN_URL = "tg://login?token=AQAAAA-b_cd123"
PAGE_URL = "https://bot.example.com/login/abc123"


def _buttons(keyboard) -> list:
    return [b for row in keyboard.inline_keyboard for b in row]


def _fresh_qr_env(*, public_url: str | None = "https://bot.example.com"):
    """A first visit: no browser attempt exists yet, so ``page_url()`` is None."""
    browser = SimpleNamespace(
        start=AsyncMock(return_value=(LoginResult(LoginStatus.CODE_SENT, "ok"), TOKEN_URL)),
        page_url=MagicMock(return_value=None),
    )
    message = SimpleNamespace(
        answer_photo=AsyncMock(),
        edit_text=AsyncMock(),
        answer=AsyncMock(),
    )
    userbot = SimpleNamespace(
        start_qr_login=AsyncMock(
            return_value=(LoginResult(LoginStatus.CODE_SENT, "Scan this"), TOKEN_URL)
        ),
        qr_code=MagicMock(return_value=b"\x89PNG\r\n\x1a\npayload"),
    )
    ctx = SimpleNamespace(
        browser_login=browser,
        userbot=userbot,
        env=SimpleNamespace(public_url=public_url),
        db=SimpleNamespace(get_setting=AsyncMock(return_value=None)),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"api_id": 12345, "api_hash": "a" * 32}),
        set_state=AsyncMock(),
        update_data=AsyncMock(),
        clear=AsyncMock(),
    )
    callback = SimpleNamespace(
        answer=AsyncMock(),
        message=message,
        bot=SimpleNamespace(edit_message_text=AsyncMock()),
    )
    return ctx, state, callback


def _render_fresh_qr(*, public_url: str | None = "https://bot.example.com"):
    ctx, state, callback = _fresh_qr_env(public_url=public_url)
    asyncio.run(wizard.cb_login_qr(callback, ctx, state))
    kwargs = callback.message.answer_photo.await_args.kwargs
    return ctx, kwargs["reply_markup"], kwargs["caption"]


# ---------------------------------------------------------------------------
# 1. A fresh QR screen must put the one-phone route on the screen
# ---------------------------------------------------------------------------


def test_fresh_qr_screen_offers_the_one_phone_link() -> None:
    """The very first QR visit must not lead only to routes needing two devices.

    ``page_url()`` is ``None`` until a browser attempt exists, and on a fresh
    deployment there is none. Before the fix the keyboard carried no URL button
    at all, so the only one-phone route was a callback that was never named
    anywhere on the screen.
    """
    _ctx, keyboard, _caption = _render_fresh_qr()
    # Either the link is right there, or a button exists that hands it over.
    has_link = bool([b for b in _buttons(keyboard) if b.url])
    has_link_button = any(b.callback_data == "wiz:loginlink" for b in _buttons(keyboard))
    assert has_link or has_link_button


def test_fresh_qr_caption_names_the_one_phone_route() -> None:
    """A button nobody is told about is how this stayed invisible for months."""
    _ctx, _keyboard, caption = _render_fresh_qr()
    lowered = caption.lower()
    assert "this phone" in lowered
    # It must name the button that actually exists on this screen.
    assert "send me the login link" in lowered


def test_fresh_qr_screen_does_not_start_a_second_login() -> None:
    """Starting the browser flow *and* a QR login cancels the QR token.

    Telegram rejects the second ``auth.exportLoginToken`` when one
    ``api_id`` opens two live logins (ENTITY_BOUNDS_INVALID), and the screen
    then says "Telegram did not issue a QR token" instead of showing an image.
    The link is started on demand instead.
    """
    ctx, _keyboard, _caption = _render_fresh_qr()
    ctx.browser_login.start.assert_not_awaited()


def test_qr_screen_without_a_public_url_is_honest() -> None:
    """No PUBLIC_URL means no page can exist; the caption must say so."""
    _ctx, keyboard, caption = _render_fresh_qr(public_url=None)
    assert not [b for b in _buttons(keyboard) if b.url]
    assert "public_url" in caption.lower().replace(" ", "_")


def test_qr_screen_without_a_public_url_does_not_promise_one_phone() -> None:
    _ctx, _keyboard, caption = _render_fresh_qr(public_url=None)
    assert "cannot be done from one phone" in caption.lower()


# ---------------------------------------------------------------------------
# 2. The one-phone route must be the headline, not the email detour
# ---------------------------------------------------------------------------


def test_caption_never_sends_one_phone_users_to_email() -> None:
    """Email was ruled out by the owner and does not log the userbot in."""
    for page_url in (PAGE_URL, None):
        caption = _qr_caption(TOKEN_URL, page_url=page_url)
        assert "email" not in caption.lower()


def test_caption_with_a_page_leads_with_the_one_phone_route() -> None:
    caption = _qr_caption(TOKEN_URL, page_url=PAGE_URL)
    lowered = caption.lower()
    assert "this phone" in lowered
    # The one-phone wording must arrive before the camera instructions.
    assert lowered.find("this phone") < lowered.find("link desktop device")


def test_caption_without_a_page_says_a_second_device_is_required() -> None:
    """Honest fallback: with no page, one phone genuinely cannot do it."""
    lowered = _qr_caption(TOKEN_URL).lower()
    assert "second device" in lowered
    assert "cannot be done from one phone" in lowered


def test_caption_without_a_page_does_not_name_a_missing_public_url_button() -> None:
    """``_qr_caption`` alone cannot know; the handler passes it. Guard the guess."""
    assert "public_url" in _qr_caption(TOKEN_URL).lower().replace(" ", "_")


def test_caption_still_hides_the_token() -> None:
    caption = _qr_caption(TOKEN_URL, page_url=PAGE_URL)
    assert TOKEN_URL not in caption
    assert "token=AQAAAA" not in caption


def test_kb_still_leads_with_the_one_phone_link() -> None:
    first_row = _qr_kb(TOKEN_URL, PAGE_URL).inline_keyboard[0]
    assert first_row[0].url == PAGE_URL


# ---------------------------------------------------------------------------
# 3. Never promise a code that no channel can deliver
# ---------------------------------------------------------------------------


def test_in_app_notice_does_not_claim_the_code_is_waiting() -> None:
    """It may say *where* an in-app code goes, but not that one has arrived."""
    from qna_bot.userbot.login import CodeDelivery, DeliveryChannel

    delivery = CodeDelivery(
        channel=DeliveryChannel.TELEGRAM_APP,
        title="the Telegram app",
        detail="",
        length=5,
        next_channel=None,
    )
    text = wizard._no_code_this_attempt_text("+251912345678", delivery)
    lowered = text.lower()
    assert "is waiting" not in lowered
    assert "has been sent" not in lowered
    assert "was sent" not in lowered
    # The routes that need no code are what keep this from being a dead end.
    assert "qr" in lowered
    assert "42777" in text


def test_phone_step_decides_from_what_telegram_answered() -> None:
    """``msg_phone`` must not print "code sent" for an undeliverable attempt."""
    src = inspect.getsource(wizard.msg_phone)
    assert "_no_sms_will_come" in src or "last_code_delivery" in src


# ---------------------------------------------------------------------------
# 4. One login at a time, or Telegram cancels both
# ---------------------------------------------------------------------------


def test_starting_the_page_does_not_open_a_second_login() -> None:
    """Two live logins on one api_id cancel each other.

    The page handler wants the *browser* login, so a live QR attempt is closed
    first; an existing browser attempt is reused rather than restarted (its
    token is bound to the connection that asked for it).
    """
    from qna_bot.dashboard.handlers import wizard

    existing_page = "https://bot.example.com/login/existing"
    manager = SimpleNamespace(
        current=object(),
        start=AsyncMock(side_effect=AssertionError("must reuse the live attempt")),
        page_url=MagicMock(return_value=existing_page),
    )
    ctx = SimpleNamespace(
        browser_login=manager,
        env=SimpleNamespace(public_url="https://bot.example.com"),
        userbot=SimpleNamespace(cancel_qr_login=AsyncMock()),
    )
    assert asyncio.run(wizard._start_browser_login(ctx, 1, "a" * 32)) == existing_page
    manager.start.assert_not_awaited()
    ctx.userbot.cancel_qr_login.assert_not_awaited()


def test_starting_the_page_closes_the_qr_attempt_first() -> None:
    from qna_bot.dashboard.handlers import wizard

    calls: list[str] = []

    async def _cancel() -> None:
        calls.append("cancel_qr")

    async def _start(api_id, api_hash):
        calls.append("start")
        return LoginResult(LoginStatus.CODE_SENT, "ok"), TOKEN_URL

    manager = SimpleNamespace(
        current=None,
        start=AsyncMock(side_effect=_start),
        page_url=MagicMock(return_value=PAGE_URL),
    )
    ctx = SimpleNamespace(
        browser_login=manager,
        env=SimpleNamespace(public_url="https://bot.example.com"),
        userbot=SimpleNamespace(cancel_qr_login=AsyncMock(side_effect=_cancel)),
    )
    assert asyncio.run(wizard._start_browser_login(ctx, 1, "a" * 32)) == PAGE_URL
    assert calls == ["cancel_qr", "start"]
