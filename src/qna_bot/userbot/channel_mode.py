"""Channel Q&A mode: questions read from a channel, answers sent to an account.

The responder normally works *inside* a group: the question arrives in the chat
and the answer is posted back into it. This mode inverts both halves:

* **Source** is a **channel** - a broadcast channel the account has joined -
  not a group. Channel posts are questions.
* **Destination** is a **personal account**, addressed by its username: every
  answer leaves as a private message to ``@that_account`` and nothing is
  posted in the channel.

Both halves are owner-written strings, so this module owns the one rule they
both have to pass: what counts as a usable username, and how a pasted link or
``@mention`` is reduced to it. The manager does the Telegram side (resolving
the source to a chat id, proving the destination is a real account); these
functions are pure so the dashboard can reject bad input before anything is
stored.
"""

from __future__ import annotations

import re

#: A Telegram username: 5-32 characters, a letter first, then letters, digits
#: or underscores. Telegram's own rule - accepting anything looser just moves
#: the failure to send time, when an answer is already being lost.
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")

#: A link that points at a username (``t.me/name``, ``https://t.me/name``).
#: Invite links (``t.me/+hash``, ``t.me/joinchat/...``) deliberately do not
#: match: they name a chat, not an account, and ``get_entity`` cannot resolve
#: them into one.
_USERNAME_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/"
    r"([A-Za-z][A-Za-z0-9_]{4,31})/?$",
    re.IGNORECASE,
)

#: The marked id of a channel (``-100...``), which is what ``event.chat_id``
#: carries for channel posts. Accepted as a source so a *private* channel -
#: which has no username at all - can still be named.
_CHANNEL_ID_RE = re.compile(r"^-100\d{5,}$")


def normalize_channel_source(raw: str | None) -> str | None:
    """Reduce what the owner typed to something the manager can resolve.

    Accepts ``@name``, ``name``, ``t.me/name``, a full link, or a marked
    channel id (``-100...``). Returns ``None`` for anything that is not one of
    those - including invite links, which need a different Telegram call and
    would otherwise fail later with a message about an invite hash.
    """
    text = (raw or "").strip()
    if not text:
        return None
    link = _USERNAME_LINK_RE.match(text)
    if link:
        return "@" + link.group(1)
    if text.startswith("@"):
        name = text[1:]
        return "@" + name if _USERNAME_RE.match(name) else None
    if _CHANNEL_ID_RE.match(text):
        return text
    if _USERNAME_RE.match(text):
        return "@" + text
    return None


def normalize_destination(raw: str | None) -> str | None:
    """Reduce what the owner typed to ``@username`` for the answer account.

    Same inputs as the source minus the numeric id: a personal account is
    addressed by username, never by a chat id. ``None`` means "not a usable
    username" and the caller keeps the input state open so it can be retried.
    """
    text = (raw or "").strip()
    if not text:
        return None
    link = _USERNAME_LINK_RE.match(text)
    if link:
        return "@" + link.group(1)
    if text.startswith("@"):
        name = text[1:]
        return "@" + name if _USERNAME_RE.match(name) else None
    if _USERNAME_RE.match(text):
        return "@" + text
    return None
