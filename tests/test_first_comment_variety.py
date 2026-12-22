"""First-comment triggers, and the reply the owner asked for.

Recognition came from a real group: hosts post ``Go``, ``ጀምሩ``, ``ፃፉ``, ``ጻፉ``
as the race signal, and the bot only understood "first comment" - so it lost
races it was switched on for.

The reply is a later instruction from the same owner: **every** first-comment
reply is a full stop. The rotation that varied the line, and the Amharic
alternatives that went with it, were retired with it - one character, one
line, no repertoire for anyone to notice.

The guard rails matter as much as the triggers: "go" is one of the most
common words in English, and a matcher that fires on "here we go" would answer
ordinary conversation.
"""

from __future__ import annotations

import pytest

from qna_bot.userbot import first_comment
from qna_bot.userbot.first_comment import FIRST_COMMENT_ANSWER, is_first_comment

# ---------------------------------------------------------------------------
# "go" and the Amharic imperatives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "go", "GO", "Go!", "go.", "go..", "go 🔥", "GO ⚡⚡", " go ",
        "ጀምሩ", "ጅምሩ", "ጀምር", "ፃፉ", "ጻፉ", "ፃፍ", "ጻፍ",
        "ፃፉ 🔥", "ጻፉ!",
        "first comment", "first comment go", "first comment — ጀምሩ",
        "fc", "FC 🔥",
    ],
)
def test_accepts_every_real_variant(text: str) -> None:
    assert is_first_comment(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # "go" inside ordinary speech must never fire.
        "go team", "here we go", "let's go to the market", "going home",
        "goalkeeper", "go and buy bread now please", "go ahead and send it",
        "algorithm", "category",
        # Amharic words that merely contain the letters.
        "ጥሩ ነው", "ጎ ለምን", "ስለ ጎጆ",
        # Reporting language still beats everything.
        "the first comment was rude", "first comment won", "first comment was mine",
        # A long paragraph that happens to mention the phrase.
        "remember the first comment on yesterday's post was a bit rude honestly",
    ],
)
def test_rejects_ordinary_conversation(text: str) -> None:
    assert is_first_comment(text) is False


def test_go_cannot_be_reached_by_a_suffix() -> None:
    """Anchoring is the whole safety property: "go" must be the entire message."""
    for text in ("go now", "go go", "wego", "go1", "1go"):
        assert is_first_comment(text) is False, text


def test_go_does_not_bypass_the_length_guard() -> None:
    long_line = "go " + "x " * 40
    assert is_first_comment(long_line) is False


# ---------------------------------------------------------------------------
# The reply: a full stop, and nothing left over from the rotation
# ---------------------------------------------------------------------------


def test_the_reply_is_a_single_full_stop() -> None:
    """The owner's instruction: "." every time, in every group, in both scripts."""
    assert FIRST_COMMENT_ANSWER == "."
    assert len(FIRST_COMMENT_ANSWER) == 1
    assert FIRST_COMMENT_ANSWER.isascii()


def test_the_rotation_machinery_is_gone() -> None:
    """With one line there is nothing to rotate.

    Dead machinery is how "I win" comes back: a pool nobody reads is a pool a
    future edit quietly repopulates. The module must expose the answer, not a
    generator of answers.
    """
    assert not hasattr(first_comment, "FIRST_COMMENT_ANSWERS")
    assert not hasattr(first_comment, "next_first_comment_answer")
    assert not hasattr(first_comment, "looks_amharic")
    assert callable(first_comment.is_first_comment)
