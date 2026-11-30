"""Why Telegram was not sending any OTP, and what actually fixes it.

The report was "Telegram is not sending me any OTPs after I send the bot my
number". Four separate defects were found by driving the real login session and
the real wizard handlers against a Telegram-like fake, plus one piece of dead
code whose story had hidden the truth about how delivery is chosen.

1. **The email route was a dead end when it was offered first.** "Login With
   Email Code (most reliable)" is the first button on the login-method screen,
   but moving the code onto an inbox happens *inside* a Telegram login:
   ``account.sendVerifyEmailCode`` needs a live ``phone_code_hash``. Pressing it
   first asked for an email address and then answered "No login in progress.
   Send your phone number again." - after the address had been typed.

2. **``/logindiagnose`` made the problem worse.** It asked Telegram for a real
   code, which invalidates the code the owner is holding, replaces the live
   attempt's hash and spends the rate limit that later makes everything stop
   arriving. Diagnostics must read the answer, never request another one.

3. **A valid code could be rejected locally.** Telegram's codes are normally 5
   digits, but 4- and 6-digit ones exist, and resending switches channel and can
   leave a length from the previous answer. Any mismatch was refused before
   Telegram ever saw the digits, which is indistinguishable from "the code does
   not work".

4. **A valid code could also be blocked by the *email* length check**, and the
   attempt that survives a restart had no test proving the session is written at
   all - so a regression there would only show up as "the code stopped working".

And the dead code: a ``CodeSettings`` block with a long explanation of "which
channels to allow". It had no caller, and its premise was wrong - see the
module-level note in ``login.py``. Removing it is part of the fix, so nobody
reintroduces it believing it does something.
"""

from __future__ import annotations

import ast
import inspect
import pathlib

import pytest
from telethon.tl import types as T
from telethon.tl.types import auth as A

from qna_bot.dashboard.handlers import wizard
from qna_bot.userbot.login import (
    CodeDelivery,
    DeliveryChannel,
    LoginResult,
    LoginStatus,
    PhoneLoginSession,
)

LOGIN_MODULE = pathlib.Path(__file__).resolve().parents[1] / "src/qna_bot/userbot/login.py"

def _parseable_session() -> str:
    """A StringSession string Telethon can actually parse.

    ``restore()`` feeds the stored value back into ``StringSession()``, which
    raises ``ValueError`` on anything unparseable and is then read as "nothing to
    resume". A made-up token would make this test pass for the wrong reason.
    """
    import base64
    import ipaddress
    import struct

    raw = struct.pack(
        ">B4sH256s", 2, ipaddress.ip_address("149.154.167.51").packed, 443, b"\x33" * 256
    )
    return "1" + base64.urlsafe_b64encode(raw).decode()


# ---------------------------------------------------------------------------
# The dead CodeSettings block must stay dead
# ---------------------------------------------------------------------------


def test_no_hand_built_code_settings_can_come_back() -> None:
    """There is no way to choose the delivery channel from ``CodeSettings``.

    TDLib's ``SendCodeHelper.cpp`` maps ``allow_app_hash`` to
    ``allow_sms_retriever_api_`` (Android SMS Retriever), and Telegram Desktop
    sends every flag unset - exactly what Telethon's own ``send_code_request``
    builds. A hand-built block cannot switch a channel; it can only change what
    Telegram's anti-spam sees.
    """
    source = LOGIN_MODULE.read_text()
    tree = ast.parse(source)
    names = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert "code_settings" not in names, "the dead code_settings() helper is back"
    assert "CodeSettings" not in names, "a hand-built CodeSettings block is back"


def test_the_reason_is_documented_where_it_was() -> None:
    """The false story was persuasive; the correction must sit in the same place."""
    source = LOGIN_MODULE.read_text()
    assert "Android SMS-Retriever" in source
    assert "ignored unless ``allow_flashcall`` is set" in source


# ---------------------------------------------------------------------------
# 4. The attempt that survives a restart really is written down
# ---------------------------------------------------------------------------


def test_store_session_reads_the_callback_from_the_attribute() -> None:
    """Pin the (behaviour-preserving) simplification, so it is not re-confused.

    The old line was ``save, self._save_session = self._save_session,
    self._save_session``: a self-assignment that reads like a bug and cost real
    time to rule out. It never was one, and the session *was* being saved, so this
    only asserts the clearer form stays.
    """
    source = inspect.getsource(PhoneLoginSession._store_session)
    assert "self._save_session, self._save_session" not in source
    assert "save = self._save_session" in source


@pytest.mark.asyncio
async def test_a_restart_keeps_the_session_and_the_code_can_finish(monkeypatch) -> None:
    """End to end: request -> restart -> the same attempt is still there."""

    class _Client:
        api_id = 12345
        api_hash = "a" * 32

        def is_connected(self) -> bool:
            return True

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

        @property
        def session(self):
            class _S:
                def save(self) -> str:
                    # A *parseable* StringSession string: restore() feeds this
                    # back into StringSession(), which raises ValueError on
                    # anything else and is then treated as "nothing to resume".
                    # An arbitrary fake value would pass for the wrong reason.
                    return _parseable_session()

            return _S()

        async def send_code_request(self, phone, **kw):
            return T.auth.SentCode(
                type=A.SentCodeTypeApp(length=5),
                phone_code_hash="HASH-1",
                next_type=A.CodeTypeSms(),
                timeout=60,
            )

        async def sign_in(self, **kw):
            return object()

        async def __call__(self, req):  # pragma: no cover - not used here
            raise AssertionError(type(req).__name__)

    monkeypatch.setattr("qna_bot.userbot.login.make_login_client", lambda *a, **k: _Client())

    store: dict[str, str] = {}

    async def save(value):
        if value:
            store["s"] = value
        else:
            store.pop("s", None)

    async def load():
        return store.get("s")

    first = PhoneLoginSession()
    first.set_session_store(load, save)
    result = await first.request_code(12345, "a" * 32, "+251912345678")
    assert result.status is LoginStatus.CODE_SENT

    import asyncio

    await asyncio.sleep(0)
    assert store.get("s"), "the restart-survivable session was not saved"

    snapshot = first._last_snapshot
    assert snapshot is not None

    # -- the process is replaced here --

    second = PhoneLoginSession()
    second.set_session_store(load, save)
    second.seed_snapshot({**snapshot, "api_id": 12345, "api_hash": "a" * 32})
    assert await second.restore() is True, "an interrupted attempt must be resumable"
    assert second.pending is not None
    assert second.pending.phone_code_hash == "HASH-1"


# ---------------------------------------------------------------------------
# 3. Never refuse a code locally unless a digit is definitely missing
# ---------------------------------------------------------------------------


def _delivery(length: int | None = 5) -> CodeDelivery:
    return CodeDelivery(DeliveryChannel.SMS, "Code sent by SMS", "", length)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("announced", "entered", "allowed"),
    [
        (5, "12345", True),
        (5, "1234", False),   # a digit is definitely missing
        (5, "123456", True),  # longer than announced: let Telegram decide
        (6, "123456", True),
        (4, "1234", True),
        (None, "1234", True),  # flash-call pattern: no length known
        (None, "123", False),  # nothing announced and too short to be a code
    ],
)
async def test_code_length_is_only_enforced_when_a_digit_is_missing(
    monkeypatch, announced, entered, allowed
) -> None:
    """Rejecting a real code locally looks exactly like 'the code is wrong'."""

    class _Client:
        api_id = 12345
        api_hash = "a" * 32

        def __init__(self) -> None:
            self.sign_in_calls = 0

        def is_connected(self) -> bool:
            return True

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

        def session(self):
            class _S:
                def save(self) -> str:
                    return "s"

            return _S()

        async def send_code_request(self, phone, **kw):
            return T.auth.SentCode(
                type=A.SentCodeTypeApp(length=announced or 5),
                phone_code_hash="H",
                next_type=None,
                timeout=60,
            )

        async def sign_in(self, **kw):
            self.sign_in_calls += 1
            return object()

        async def __call__(self, req):  # pragma: no cover
            raise AssertionError(type(req).__name__)

    client = _Client()
    monkeypatch.setattr("qna_bot.userbot.login.make_login_client", lambda *a, **k: client)

    session = PhoneLoginSession()
    await session.request_code(12345, "a" * 32, "+251912345678")
    session.pending.code_length = announced  # what Telegram announced
    await session.submit_code(entered)

    if allowed:
        assert client.sign_in_calls == 1, "a plausible code must reach Telegram"
    else:
        assert client.sign_in_calls == 0, "a short code is caught before Telegram"
    await session.close()


# ---------------------------------------------------------------------------
# 1. The email route works from the first screen
# ---------------------------------------------------------------------------


class _Bubble:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def edit_text(self, text, **kwargs):
        self.sent.append(("edit", text))
        return self

    async def answer(self, text, **kwargs):
        self.sent.append(("answer", text))
        return self

    async def delete(self) -> None:
        return None


class _Callback:
    def __init__(self) -> None:
        self.message = _Bubble()
        self.answered = 0

    async def answer(self, *a, **k) -> None:
        self.answered += 1


def _state(data: dict | None = None):
    from unittest.mock import AsyncMock, MagicMock

    state = MagicMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock()
    state.get_data = AsyncMock(return_value=data or {})
    return state


def _ctx(*, pending: bool, ok: bool = True):
    from unittest.mock import AsyncMock, MagicMock

    ctx = MagicMock()
    ctx.env.tg_api_id = 12345
    ctx.env.tg_api_hash = "a" * 32
    ctx.db.get_setting = AsyncMock(return_value=None)
    ctx.db.undecryptable = set()
    ctx.userbot.has_pending_login = pending
    ctx.userbot.pending_phone = "+251912345678"
    ctx.userbot.last_code_delivery = _delivery()
    # A MagicMock is truthy, and ``msg_phone`` checks this to show the
    # "login email required" screen before it looks at the result.
    ctx.userbot.email_setup_required = False
    ctx.userbot.start_phone_login = AsyncMock(
        return_value=(
            LoginResult(LoginStatus.CODE_SENT, "ok", delivery=_delivery())
            if ok
            else LoginResult(LoginStatus.ERROR, "⏳ Telegram rate-limited this login code request.")
        )
    )
    return ctx


@pytest.mark.asyncio
async def test_email_button_first_asks_for_the_number_not_the_address() -> None:
    """The first button must not ask for an address it cannot use yet."""
    state = _state()
    callback = _Callback()
    await wizard.cb_email_code(callback, _ctx(pending=False), state)

    assert state.set_state.await_args.args[0] is (
        wizard.WizardStates.waiting_login_email_address_phone
    )
    screen = callback.message.sent[0][1]
    assert "phone number" in screen.lower()
    assert "no login in progress" not in screen.lower()


@pytest.mark.asyncio
async def test_the_number_then_continues_straight_to_the_address_step() -> None:
    """After the number, the owner types ONE address - not the whole flow again."""
    message = _Bubble()
    message.text = "+251 91 234 5678"
    state = _state({"api_id": 12345, "api_hash": "a" * 32, "login_email_requested": True})
    ctx = _ctx(pending=False)

    await wizard.msg_email_login_phone(message, ctx, state)

    ctx.userbot.start_phone_login.assert_awaited_once()
    assert state.set_state.await_args.args[0] is wizard.WizardStates.waiting_email_login_address
    assert "email address" in message.sent[-1][1].lower()


class _BubbleWithKeyboard(_Bubble):
    """Records the keyboard so the offered escape route can be asserted."""

    def __init__(self) -> None:
        super().__init__()
        self.keyboards: list[object] = []

    async def answer(self, text, **kwargs):
        self.keyboards.append(kwargs.get("reply_markup"))
        return await super().answer(text, **kwargs)

    async def edit_text(self, text, **kwargs):
        self.keyboards.append(kwargs.get("reply_markup"))
        return await super().edit_text(text, **kwargs)

    def callbacks(self) -> set[str]:
        keyboard = self.keyboards[-1] if self.keyboards else None
        if keyboard is None:
            return set()
        return {
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        }


@pytest.mark.asyncio
async def test_a_refused_number_says_why_and_offers_the_no_code_route() -> None:
    """Telegram's own reason, plus a way out that needs no delivery at all."""
    message = _BubbleWithKeyboard()
    message.text = "+251912345678"
    state = _state({"api_id": 12345, "api_hash": "a" * 32, "login_email_requested": True})

    await wizard.msg_email_login_phone(message, _ctx(pending=False, ok=False), state)

    assert "rate-limited" in message.sent[-1][1], "Telegram's reason must survive"
    assert "wiz:login_qr" in message.callbacks(), "the route that cannot fail must be offered"


@pytest.mark.asyncio
async def test_email_mid_login_still_goes_straight_to_the_address() -> None:
    state = _state()
    callback = _Callback()
    await wizard.cb_email_code(callback, _ctx(pending=True), state)
    assert state.set_state.await_args.args[0] is wizard.WizardStates.waiting_email_login_address


def test_the_new_state_is_declared() -> None:
    from qna_bot.dashboard.states import WizardStates

    assert hasattr(WizardStates, "waiting_login_email_address_phone")


# ---------------------------------------------------------------------------
# 2. Diagnostics must never request another code
# ---------------------------------------------------------------------------


def test_diagnostics_does_not_ask_telegram_for_another_code() -> None:
    """A probe request invalidates the real code and burns the rate limit."""
    source = inspect.getsource(wizard.cmd_login_diagnose)
    assert "send_code_request(" not in source, (
        "the diagnostics command must read Telegram's answer, not request a new code"
    )
    assert "last_code_delivery" in source


def test_diagnostics_explains_that_accepting_is_not_delivering() -> None:
    source = inspect.getsource(wizard.cmd_login_diagnose)
    assert "not proof it delivered" in source


@pytest.mark.asyncio
async def test_the_email_intent_is_one_shot() -> None:
    """It must not hijack the next attempt the owner makes."""
    message = _Bubble()
    message.text = "+251912345678"
    state = _state({"api_id": 12345, "api_hash": "a" * 32, "login_email_requested": True})

    await wizard.msg_email_login_phone(message, _ctx(pending=False), state)

    # ``update_data`` is called with keywords, so the flag is in kwargs.
    cleared = [
        call.kwargs["login_email_requested"]
        for call in state.update_data.await_args_list
        if "login_email_requested" in call.kwargs
    ]
    assert cleared, "the flag must be cleared once it has been acted on"
    assert cleared[-1] is False


@pytest.mark.asyncio
async def test_a_normal_number_still_goes_to_the_code_keypad() -> None:
    """Without the email intent the phone step is unchanged."""
    message = _Bubble()
    message.text = "+251912345678"
    state = _state({"api_id": 12345, "api_hash": "a" * 32})
    ctx = _ctx(pending=False)

    await wizard.msg_phone(message, ctx, state)

    states = [call.args[0] for call in state.set_state.await_args_list]
    assert wizard.WizardStates.waiting_otp in states
    assert wizard.WizardStates.waiting_email_login_address not in states
