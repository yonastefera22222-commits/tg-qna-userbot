"""The OTP flow must never lose a code - or a screen - to a bot-side fault.

These pin the failures that look *exactly* like "Telegram is not sending me any
OTP", because in each one the code was requested, sometimes delivered, and then
the bot threw it away:

1. **A dropped connection raised out of the login session.** ``_ensure_connected``
   did ``await client.connect()`` and let the exception escape, and seven callers
   invoked it *outside* their ``try``. A socket that dropped while the owner was
   typing (idle timeout, a Render free-tier hiccup, a phone changing network)
   therefore raised straight out of ``submit_code`` / ``resend_code`` /
   ``submit_password`` / the email paths. A Telegram callback handler that raises
   answers nothing, so the keypad just sat there and the correct code appeared to
   do nothing.

2. **A ``SentCode`` without ``phone_code_hash`` was accepted.** Every later
   ``signIn`` and ``resendCode`` is tied to that hash. Storing an empty/None one
   means the bot can never accept any code, no matter what Telegram delivered.

3. **"📡 Requesting login code from Telegram..." was a terminal state.** If
   ``start_phone_login`` raised, ``msg_phone`` never edited that message again -
   no keypad, no error, no next step.

4. **A raising ``submit_otp_code`` ate the digits.** The keypad still showed them,
   so the owner retyped a code that had never actually been checked.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qna_bot.userbot.login import (
    LoginStatus,
    PendingLogin,
    PhoneLoginSession,
    success_likely,
)


class _Client:
    """A login client whose connection can fail, like a dropped socket."""

    def __init__(self, *, connect_fails: bool = False, connected: bool = True) -> None:
        # ``connect_fails`` means the socket is already gone.
        self._connected = connected and not connect_fails
        self._connect_fails = connect_fails
        self.send_code_request = AsyncMock()

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        # A real client whose socket is gone keeps failing: ``connect`` cannot
        # revive a dead session, so leave ``is_connected()`` false.
        self._connected = not self._connect_fails

    async def disconnect(self) -> None:
        self._connected = False

    async def __call__(self, *_args, **_kwargs):
        raise ConnectionError("Cannot send requests while disconnected")

    async def sign_in(self, **_kwargs):
        raise ConnectionError("Cannot send requests while disconnected")


def _session(client: _Client) -> PhoneLoginSession:
    session = PhoneLoginSession()
    session._pending = PendingLogin(
        client=client,  # type: ignore[arg-type]
        api_id=1,
        api_hash="a" * 32,
        phone="+251912345678",
        phone_code_hash="hash",
    )
    return session


# ---------------------------------------------------------------------------
# 1. A dropped connection must answer, not raise
# ---------------------------------------------------------------------------


def test_submit_code_answers_when_the_connection_dropped() -> None:
    """Before: ``ConnectionError`` escaped and the keypad never responded."""
    session = _session(_Client(connect_fails=True))
    res = asyncio.run(session.submit_code("12345"))
    assert res.status is LoginStatus.ERROR
    # Before the fix this raised ConnectionError out of the handler and the
    # keypad never answered at all. Now there is always an answer, and it never
    # claims the code itself was wrong.
    assert res.message
    assert "invalid" not in res.message.lower()
    assert "wrong" not in res.message.lower()


def test_submit_code_keeps_the_attempt_so_the_same_code_still_works() -> None:
    """The code the owner is holding must survive a reconnect."""
    session = _session(_Client(connect_fails=True))
    asyncio.run(session.submit_code("12345"))
    assert session.has_pending
    assert session.pending is not None
    assert session.pending.phone_code_hash == "hash"


def test_resend_code_answers_when_the_connection_dropped() -> None:
    session = _session(_Client(connect_fails=True))
    res = asyncio.run(session.resend_code())
    assert res.status is LoginStatus.ERROR
    assert res.message


def test_resend_does_not_burn_the_resend_budget_when_it_never_ran() -> None:
    """A request that never reached Telegram is not a resend."""
    session = _session(_Client(connect_fails=True))
    asyncio.run(session.resend_code())
    assert session.pending is not None
    assert session.pending.resend_count == 0


def test_submit_password_answers_when_the_connection_dropped() -> None:
    session = _session(_Client(connect_fails=True))
    res = asyncio.run(session.submit_password("hunter2"))
    assert res.status is LoginStatus.ERROR
    assert res.status is not LoginStatus.TWO_FA_REQUIRED


def test_a_connected_client_is_not_reconnected() -> None:
    """No extra round trip on the happy path."""
    client = _Client(connected=True)
    client.send_code_request = AsyncMock()
    session = _session(client)
    client.sign_in = AsyncMock(return_value=None)
    session._success = AsyncMock(
        return_value=SimpleNamespace(status=LoginStatus.OK, message="ok")
    )
    asyncio.run(session.submit_code("12345"))
    client.sign_in.assert_awaited_once()
    assert client._connected is True


# ---------------------------------------------------------------------------
# 2. A hash-less SentCode is not a sent code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hash_value",
    [None, "", "   ", 12345, b"bytes"],
)
def test_sent_code_without_a_usable_hash_is_rejected(hash_value) -> None:
    sent = SimpleNamespace(phone_code_hash=hash_value)
    assert success_likely(sent) is False


def test_sent_code_with_a_hash_is_accepted() -> None:
    assert success_likely(SimpleNamespace(phone_code_hash="abc123")) is True


def test_request_code_refuses_a_hashless_answer() -> None:
    """It must not start an attempt that can never accept a code."""
    client = _Client()
    client.send_code_request = AsyncMock(
        return_value=SimpleNamespace(phone_code_hash=None, type=None, next_type=None)
    )
    session = PhoneLoginSession()
    original = __import__(
        "qna_bot.userbot.login", fromlist=["make_login_client"]
    ).make_login_client
    import qna_bot.userbot.login as login_module

    login_module.make_login_client = lambda *a, **k: client  # type: ignore[assignment]
    try:
        res = asyncio.run(session.request_code(1, "a" * 32, "+251912345678"))
    finally:
        login_module.make_login_client = original  # type: ignore[assignment]
    assert res.status is LoginStatus.ERROR
    assert not session.has_pending
    assert "API ID" in res.message or "handle" in res.message.lower()


# ---------------------------------------------------------------------------
# 3. The "Requesting..." screen must always move on
# ---------------------------------------------------------------------------


def _phone_env(*, start_raises: Exception | None = None):
    from qna_bot.dashboard.handlers import wizard
    from qna_bot.userbot.login import LoginResult

    if start_raises is not None:
        start = AsyncMock(side_effect=start_raises)
    else:
        start = AsyncMock(
            return_value=LoginResult(LoginStatus.CODE_SENT, "ok")
        )
    status_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
    message = SimpleNamespace(
        text="+251912345678",
        answer=AsyncMock(return_value=status_message),
    )
    ctx = SimpleNamespace(
        userbot=SimpleNamespace(
            start_phone_login=start,
            email_setup_required=False,
            last_code_delivery=None,
            pending_phone="+251912345678",
        ),
        env=SimpleNamespace(tg_api_id=1, tg_api_hash="a" * 32),
        db=SimpleNamespace(get_setting=AsyncMock(return_value=None)),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={}),
        set_state=AsyncMock(),
        update_data=AsyncMock(),
    )
    return wizard, message, ctx, state, status_message


def test_requesting_screen_answers_even_when_the_login_raises() -> None:
    """Before: the screen stayed on "📡 Requesting login code..." forever."""
    wizard, message, ctx, state, status_message = _phone_env(
        start_raises=ConnectionError("socket closed")
    )
    asyncio.run(wizard.msg_phone(message, ctx, state))
    status_message.edit_text.assert_awaited()


def test_requesting_screen_names_it_as_my_fault_not_a_rate_limit() -> None:
    wizard, message, ctx, state, status_message = _phone_env(
        start_raises=ConnectionError("socket closed")
    )
    asyncio.run(wizard.msg_phone(message, ctx, state))
    text = status_message.edit_text.await_args.args[0].lower()
    assert "not a rate limit" in text or "not a wrong number" in text
    assert "try again" in text


# ---------------------------------------------------------------------------
# 4. A raising submit must not eat the digits
# ---------------------------------------------------------------------------


def test_otp_submission_keeps_digits_when_the_check_crashes() -> None:
    """The code was never rejected, so the keypad must say so and keep them."""
    from qna_bot.dashboard.handlers import wizard

    edited: dict = {}

    async def _answer(text, reply_markup=None, **_kwargs):
        edited["text"] = text
        edited["kb"] = reply_markup

    callback = SimpleNamespace(
        answer=AsyncMock(side_effect=_answer),
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
        data="otp:submit",
    )
    ctx = SimpleNamespace(
        userbot=SimpleNamespace(
            submit_otp_code=AsyncMock(side_effect=RuntimeError("boom")),
            pending_phone="+251912345678",
            last_code_delivery=None,
        )
    )
    state = SimpleNamespace(get_data=AsyncMock(return_value={"phone": "+251912345678"}))
    asyncio.run(wizard._process_otp_submission(callback, ctx, state, "12345"))

    assert "not" in edited["text"].lower()
    assert "rejected" in edited["text"].lower()
    # The digits are still on the keypad so a retry needs no re-typing.
    labels = [b.text for row in edited["kb"].inline_keyboard for b in row]
    assert any("12345" in label or "Submit (5 digits)" in label for label in labels)
