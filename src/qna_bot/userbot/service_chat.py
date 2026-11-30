"""The verified "Telegram" service chat — the only place an in-app login code exists.

When ``auth.sendCode`` answers ``auth.sentCodeTypeApp``, the code is not sent by
SMS or by call. Telegram puts it in the **verified service notifications chat**:

* named **“Telegram”** with a blue check next to it,
* phone number **+42777** (Profile → it is shown there),
* user id **777000** — core.telegram.org's ``updateServiceNotification`` says the
  message "must also be stored locally as part of the message history with the
  user id 777000 (Telegram Notifications)".

Two things follow, and both matter for this bot:

1. **The login client cannot fetch it.** Reading that chat requires being signed
   in; before ``signIn`` the connection has no user id and no ``access_hash`` for
   777000, so ``messages.getHistory``/``getMessages`` answer
   ``AUTH_KEY_UNREGISTERED`` and no update for it is delivered. Waiting for the
   code to arrive over the API is waiting for something that cannot happen — the
   code has to be read by a human (or relayed by a *different*, already-signed-in
   session) and typed back in.

2. **The identification has to be exact.** "The Telegram chat" is not enough: a
   chat *called* Telegram without the blue check and without +42777 is an
   impostor, and typing a code someone else sent is how accounts get stolen. The
   wording this module produces therefore always carries the check.
"""

from __future__ import annotations

import re

#: Telegram's service-notifications account. Confirmed by Telegram's own FAQ
#: ("verified service notifications chat ... phone number 42777") and by
#: core.telegram.org's ``updateServiceNotification`` ("user id 777000").
SERVICE_CHAT_USER_ID = 777000
SERVICE_CHAT_PHONE = "+42777"
SERVICE_CHAT_NAME = "Telegram"


def describe_service_chat() -> str:
    """How to find the one chat that can hold an in-app login code."""
    return (
        f"Open Telegram on the phone that has this number and look for the chat "
        f"named <b>{SERVICE_CHAT_NAME}</b> with a <b>blue check ✓</b> and the number "
        f"<code>{SERVICE_CHAT_PHONE}</code> on its profile. That is Telegram's "
        f"<b>verified service notifications</b> chat — not a bot, not a group, and "
        f"not a chat that merely has “Telegram” in its name."
    )


def impostor_warning() -> str:
    """The security half. A login code must only ever come from that chat."""
    return (
        "🔒 <b>Only that verified chat.</b> Telegram never asks for your code or your "
        "2FA password, and anyone else asking for one is stealing the account. If the "
        "chat has no blue check, or the profile does not show "
        f"<code>{SERVICE_CHAT_PHONE}</code>, <b>do not use the code from it</b>."
    )


_CODE_WORDS = re.compile(r"(?i)\b(code|kod|رمز)\b")


def extract_login_code(text: str, *, length: int | None = None) -> str | None:
    """Pull the login code out of a pasted service-chat message.

    Owners usually copy the whole message rather than the five digits, e.g.::

        Login code: 54321. Do not give this code to anyone, even if they say
        they are from Telegram!

    Transcribing that by hand is where wrong digits come from, so the bot accepts
    the paste and extracts the code. Only standalone 4-6 digit runs are considered,
    so a phone number (``+42777``), a year, or a long id is never mistaken for a
    code. When the message contains more than one candidate, the one next to the
    word "code" wins, and otherwise nothing is returned - guessing would spend one
    of the few attempts Telegram allows before it invalidates the code.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    candidates: list[tuple[int, str]] = []
    for match in re.finditer(r"(?<!\d)(\d{4,6})(?!\d)", raw):
        start = match.start()
        # A digit run glued to a '+' or another digit is a phone number, not a code.
        prefix = raw[:start].rstrip()
        if prefix.endswith("+"):
            continue
        candidates.append((start, match.group(1)))

    if not candidates:
        return None

    if length:
        preferred = [c for _, c in candidates if len(c) == length]
        if len(preferred) == 1:
            return preferred[0]

    if len(candidates) == 1:
        return candidates[0][1]

    # Several numbers: take the one closest to the word "code", but only if it is
    # unambiguous. Ambiguity is reported as "no code" on purpose.
    nearest: list[tuple[int, str]] = []
    for word in _CODE_WORDS.finditer(raw):
        after = [c for c in candidates if c[0] > word.start()]
        if after:
            nearest.append(min(after, key=lambda c: c[0] - word.start()))
    unique = {code for _, code in nearest}
    return unique.pop() if len(unique) == 1 else None
