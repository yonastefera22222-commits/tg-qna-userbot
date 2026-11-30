"""The in-app login code lives in Telegram's **verified** service chat.

When ``auth.sendCode`` answers ``auth.sentCodeTypeApp`` nothing is sent to SMS or
placed in a call: the code is delivered to the chat Telegram's own FAQ calls the
"verified service notifications chat named 'Telegram'", phone ``+42777``, which
core.telegram.org identifies as user id ``777000``.

Three facts drive the code here, and each one used to be a way to lose the code:

1. **The pre-login client cannot fetch that chat.** Reading it needs a signed-in
   user id and an ``access_hash`` for 777000; before ``signIn`` the connection has
   neither, so ``getHistory`` answers ``AUTH_KEY_UNREGISTERED`` and no update for it
   is ever delivered. So the bot must not pretend to be waiting for the code over
   the API — it has to be read by a human, or relayed by a session that *is*
   signed in.
2. **"The Telegram chat" is not a safe identification.** A chat *named* Telegram
   without the blue check and without ``+42777`` is an impostor. Typing a code
   from it is how accounts get taken.
3. **The delivered message is a sentence, not five digits.** Owners copy
   ``Login code: 54321. Do not give this code to anyone…``, so the bot parses it
   instead of demanding a bare number and calling the right code "not recognised".
"""

from __future__ import annotations

import inspect

import pytest

from qna_bot.dashboard.handlers import wizard
from qna_bot.dashboard.keyboards import otp_keypad_kb
from qna_bot.userbot.service_chat import (
    SERVICE_CHAT_PHONE,
    SERVICE_CHAT_USER_ID,
    describe_service_chat,
    extract_login_code,
    impostor_warning,
)

#: What Telegram actually sends to the service chat.
REAL_MESSAGE = (
    "Login code: 54321. Do not give this code to anyone, even if they say they "
    "are from Telegram!"
)


def _buttons(keyboard) -> list:
    return [b for row in keyboard.inline_keyboard for b in row]


# ---------------------------------------------------------------------------
# The chat is identified exactly
# ---------------------------------------------------------------------------


def test_the_service_chat_is_the_documented_account() -> None:
    """Values Telegram documents: +42777 in its FAQ, id 777000 in its API docs."""
    assert SERVICE_CHAT_USER_ID == 777000
    assert SERVICE_CHAT_PHONE == "+42777"


def test_the_instructions_name_the_blue_check_and_the_number() -> None:
    """"The Telegram chat" alone is how an impostor gets the code typed in."""
    text = describe_service_chat()
    assert "blue check" in text.lower()
    assert SERVICE_CHAT_PHONE in text
    assert "service notifications" in text.lower()
    # And it says what it is NOT, so a lookalike is ruled out.
    assert "not a bot" in text.lower()
    assert "merely has" in text.lower()


def test_the_impostor_warning_says_codes_are_never_asked_for() -> None:
    text = impostor_warning()
    assert "never asks" in text.lower()
    assert "do not use" in text.lower()


# ---------------------------------------------------------------------------
# Reading the code out of the delivered message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (REAL_MESSAGE, "54321"),
        ("54321", "54321"),
        ("Code 12345", "12345"),
        ("Your code is 98765", "98765"),
        ("Telegram\n+42777\nLogin code: 40219. Do not give this code to anyone", "40219"),
        # A four-digit code is real on some accounts.
        ("Login code: 4321. Do not give…", "4321"),
    ],
)
def test_the_code_is_read_from_the_delivered_message(message, expected) -> None:
    """Copying the sentence must work; retyping digits is where mistakes happen."""
    assert extract_login_code(message, length=5) == expected or extract_login_code(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "",
        "   ",
        "+42777",  # the service chat's own number is not a code
        "12345678",  # a long id, not a 4-6 digit code
        "Do not give this code to anyone, even if they say they are from Telegram!",
        "Your account 1234 was logged in on 5678 devices",  # ambiguous on purpose
    ],
)
def test_an_ambiguous_message_is_not_guessed(message) -> None:
    """A wrong guess spends one of the few attempts Telegram allows."""
    assert extract_login_code(message, length=5) is None


def test_the_code_is_never_logged_by_the_relay() -> None:
    """The relay logs the length only. A login code in a log is a leaked account."""
    from qna_bot.userbot.manager import UserbotManager

    source = inspect.getsource(UserbotManager._relay_service_chat_code)
    assert "digits" in source
    assert "logger.info" in source
    # The only place the code itself is used is the message to the owner.
    for line in source.splitlines():
        if "logger" in line:
            assert "{code}" not in line, "the code must never reach a log line"


# ---------------------------------------------------------------------------
# The relay only fires for a real, incoming service-chat message mid-login
# ---------------------------------------------------------------------------


class _Msg:
    def __init__(self, text=REAL_MESSAGE, *, out=False):
        self.message = self
        self.raw_text = text
        self.out = out
        self.text = text


class _Event:
    def __init__(self, *, sender_id=777000, text=REAL_MESSAGE, out=False):
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.raw_text = text
        self.message = _Msg(text, out=out)


def _manager(*, pending: bool):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from qna_bot.userbot.manager import UserbotManager

    manager = MagicMock(spec=UserbotManager)
    manager._login = SimpleNamespace(
        has_pending=pending,
        pending=SimpleNamespace(delivery=SimpleNamespace(length=5)),
    )
    manager._notify_owner = AsyncMock()
    # Bind the real method to the stand-in, so the test exercises the logic.
    return manager


async def _run_relay(manager, event):
    from qna_bot.userbot.manager import UserbotManager

    await UserbotManager._relay_service_chat_code(manager, event)


@pytest.mark.asyncio
async def test_a_code_from_the_service_chat_is_relayed_to_the_owner() -> None:
    manager = _manager(pending=True)
    await _run_relay(manager, _Event())

    manager._notify_owner.assert_awaited_once()
    sent = manager._notify_owner.await_args.args[0]
    assert "54321" in sent
    assert "service chat" in sent.lower()
    assert "paste" in sent.lower()


@pytest.mark.asyncio
async def test_nothing_is_relayed_when_no_login_is_in_progress() -> None:
    """Outside a login this is just Telegram chatter; the owner does not need it."""
    manager = _manager(pending=False)
    await _run_relay(manager, _Event())
    manager._notify_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lookalike_sender_is_ignored() -> None:
    """Only 777000 is the verified service chat."""
    manager = _manager(pending=True)
    await _run_relay(manager, _Event(sender_id=123456789))
    manager._notify_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_outgoing_message_is_ignored() -> None:
    manager = _manager(pending=True)
    await _run_relay(manager, _Event(out=True))
    manager._notify_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_message_is_reported_without_a_guess() -> None:
    manager = _manager(pending=True)
    await _run_relay(manager, _Event(text="You have a new login."))

    manager._notify_owner.assert_awaited_once()
    sent = manager._notify_owner.await_args.args[0]
    assert "could not read" in sent.lower()
    assert "+42777" in sent


def test_the_relay_is_wired_into_the_message_handler() -> None:
    """It must actually run, not sit next to the handler as dead code."""
    from qna_bot.userbot.manager import UserbotManager

    source = inspect.getsource(UserbotManager._on_new_message)
    assert "_relay_service_chat_code" in source


# ---------------------------------------------------------------------------
# The UI offers the paste route, because the code arrives inside a sentence
# ---------------------------------------------------------------------------


def test_the_keypad_offers_paste() -> None:
    callbacks = {b.callback_data for b in _buttons(otp_keypad_kb(""))}
    assert "otp:paste" in callbacks


def test_the_paste_action_exists_and_explains_the_chat() -> None:
    source = inspect.getsource(wizard.cb_otp_keypad)
    assert "otp:paste" in source.replace('action == "paste"', "otp:paste")
    assert "describe_service_chat" in source or "Paste the message" in source


@pytest.mark.asyncio
async def test_pasting_the_whole_message_submits_the_code() -> None:
    """The regression: a correct code pasted as a sentence was rejected."""
    from unittest.mock import AsyncMock, MagicMock

    from qna_bot.userbot.login import (
        CodeDelivery,
        DeliveryChannel,
        LoginResult,
        LoginStatus,
    )

    submitted: list[str] = []

    async def submit(code):
        submitted.append(code)
        return LoginResult(LoginStatus.ERROR, "checked")

    message = MagicMock()
    message.text = REAL_MESSAGE
    message.answer = AsyncMock(return_value=message)
    message.edit_text = AsyncMock(return_value=message)
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    state.update_data = AsyncMock()
    state.set_state = AsyncMock()
    ctx = MagicMock()
    ctx.userbot.last_code_delivery = CodeDelivery(
        DeliveryChannel.TELEGRAM_APP, "Code sent inside Telegram", "", 5
    )
    ctx.userbot.pending_phone = "+251912345678"
    ctx.userbot.submit_otp_code = submit

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(wizard, "safe_delete_message", AsyncMock())
        await wizard.msg_otp_fallback(message, ctx, state)

    assert submitted == ["54321"], "the digits must be taken from the pasted message"
