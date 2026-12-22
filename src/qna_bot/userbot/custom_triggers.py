"""Owner-written trigger words for the two races.

Each race has a built-in recogniser - the phrases hosts actually type - and the
owner can add their own words per group from the dashboard. These words are not
a filter *around* the built-ins, they are a priority lane in front of them:

* **Checked first.** A hit returns immediately, before any built-in guard, so
  a word the owner set wins over the length caps, the filler lists and the
  prose guards that exist to keep the *built-in* vocabulary from firing on
  ordinary chat. The owner chose the word; the guards are the recogniser's
  business, not the word's.
* **Matched strictly, as a run of letters in order.** ``go`` matches
  ``going``, ``good``, ``ego``, ``letsgo`` - anywhere inside any word, with no
  word boundary, no decoration handling and no whole-message rule. That is the
  rule the owner asked for: if the letters appear in that order, the race
  fires.

Both matchers still judge the message on its own words afterwards (a photo is
not a text race, and the screenshot's private-data guard is checked before
this module is ever consulted).
"""

from __future__ import annotations

from collections.abc import Sequence


def custom_trigger_hit(text: str, words: Sequence[str]) -> bool:
    """True when any configured word appears in ``text``.

    Case-insensitive on both sides (the dashboard parser lowercases the words,
    this lowercases again so a hand-built list behaves the same) and a plain
    substring test - no boundaries, no regex, no length rule. An empty word
    list or empty text is always False.
    """
    if not words or not text:
        return False
    lower = text.lower()
    return any(word.lower() in lower for word in words if word)
