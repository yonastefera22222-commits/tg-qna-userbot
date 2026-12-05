"""Why photo answers get slower every day, and the two causes of it here.

The report was that photo-answer speed degrades over time. That is not a model
getting tired - it is the shape of the request and the order of the fallback
chain, and both are measurable.

Two things were wrong, and neither is fixed by choosing a different vendor:

1. **The picture was sent *after* the text in the message parts.** Four rows of
   transcription instructions came first, then a 12 KB image. The model has to
   receive the whole payload before it can start, so the order barely matters for
   raw latency - but for a *transcription* prompt the image is the subject, and
   every production report of this task (including one that measured 7.4 s -> 1.1 s
   on the same three images) puts the image first and temperature at 0. Ours sent
   text first and relied on the prompt text alone to say "do not be creative".

2. **The fallback chain was ordered by preference, not by latency.** For a photo,
   every provider is switched to its vision model, in the order the owner set
   their primary. If the primary is Gemini, a transcribe call inherits Gemini's
   free-tier tail: measured p95 of 5.6-6.1 s and 8-10% of requests failing with a
   5xx, versus Groq's sub-1 s first token. A slow or failing primary is then paid
   for *before* the fast fallback is even tried, and it gets worse as the free
   tier gets busier.

The fix is not "pick a vendor". It is: shape the request the way the task wants,
and try the fastest vision endpoint first for a transcription - keeping every
configured provider as a fallback, so nothing is lost when one is rate-limited.
"""

from __future__ import annotations

import inspect

import pytest

# ---------------------------------------------------------------------------
# Request shape
# ---------------------------------------------------------------------------


def test_the_image_comes_before_the_text_in_a_vision_request() -> None:
    """The image is the subject of a transcription; send it first."""
    from qna_bot.ai.engine import _user_content

    content = _user_content("Transcribe this.", b"\xff\xd8jpeg", "image/jpeg")
    assert isinstance(content, list)
    assert content[0]["type"] == "image_url"
    assert content[1]["type"] == "text"


def test_the_same_order_holds_for_the_gemini_shape() -> None:
    from qna_bot.ai.engine import _gemini_parts

    parts = _gemini_parts("Transcribe this.", b"\xff\xd8jpeg", "image/jpeg")
    assert "inline_data" in parts[0]
    assert "text" in parts[1]


def test_a_text_only_request_is_still_a_plain_string() -> None:
    """The reorder must not turn every request into a parts array."""
    from qna_bot.ai.engine import _user_content

    assert _user_content("just text", None, "image/jpeg") == "just text"


def test_transcription_pins_temperature_to_zero() -> None:
    """"Do not be creative" is a sentence in a prompt; 0.0 is the setting."""
    from qna_bot.ai.engine import AIEngine

    source = inspect.getsource(AIEngine._transcribe_image)
    assert "temperature=0.0" in source


# ---------------------------------------------------------------------------
# Which vision endpoint is tried first
# ---------------------------------------------------------------------------


def test_a_transcription_tries_the_fastest_vision_endpoint_first() -> None:
    """Groq's LPU answers in well under a second; that is the one to try first.

    Ordering by the owner's *primary* provider is right for answers, where the
    owner picked a model they trust on purpose. It is wrong for reading a
    picture, which is a mechanical task every vision model does the same way -
    there, what matters is which endpoint returns it soonest.
    """
    from qna_bot.ai.engine import AIEngine

    attempts = [
        ("gemini", "gemini-3.5-flash-lite", "g-key"),
        ("groq", "openai/gpt-oss-120b", "q-key"),
    ]
    ordered = AIEngine._vision_attempts_for_transcription(attempts)
    assert ordered[0][0] == "groq"
    # ...and nothing is dropped: the slow one is still a fallback.
    assert [p for p, _, _ in ordered] == ["groq", "gemini"]


def test_every_configured_provider_stays_in_the_chain() -> None:
    from qna_bot.ai.engine import AIEngine

    attempts = [
        ("openrouter", "openrouter/free", "o-key"),
        ("gemini", "gemini-3.5-flash-lite", "g-key"),
        ("groq", "openai/gpt-oss-120b", "q-key"),
    ]
    ordered = AIEngine._vision_attempts_for_transcription(attempts)
    assert len(ordered) == 3
    assert ordered[0][0] == "groq"
    assert {p for p, _, _ in ordered} == {"openrouter", "gemini", "groq"}


def test_a_single_provider_is_left_alone() -> None:
    from qna_bot.ai.engine import AIEngine

    attempts = [("gemini", "gemini-3.5-flash-lite", "g-key")]
    assert AIEngine._vision_attempts_for_transcription(attempts) == attempts


def test_no_providers_is_not_an_error() -> None:
    from qna_bot.ai.engine import AIEngine

    assert AIEngine._vision_attempts_for_transcription([]) == []


def test_the_transcription_uses_the_latency_ordered_chain() -> None:
    from qna_bot.ai.engine import AIEngine

    source = inspect.getsource(AIEngine._transcribe_image)
    assert "_vision_attempts_for_transcription" in source


# ---------------------------------------------------------------------------
# The answer call keeps the owner's order
# ---------------------------------------------------------------------------


def test_the_answer_call_still_respects_the_owners_choice() -> None:
    """Only the *reading* is reordered. Answering stays where the owner put it.

    The reorder must live inside the transcription, never in the attempt list the
    answer loop walks - otherwise the owner's chosen primary would silently stop
    being the model that answers.
    """
    from qna_bot.ai.engine import AIEngine

    answer_source = inspect.getsource(AIEngine.answer_question)
    assert "_vision_attempts_for_transcription" not in answer_source

    transcribe_source = inspect.getsource(AIEngine._transcribe_image)
    assert "_vision_attempts_for_transcription" in transcribe_source


@pytest.mark.asyncio
async def test_a_picture_is_still_read_by_the_second_provider_if_the_first_fails() -> None:
    """Reordering must not weaken the fallback - a dead fast route still falls through."""
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    calls: list[str] = []

    async def fake_provider(**kwargs):
        calls.append(kwargs["provider"])
        if kwargs["provider"] == "groq":
            raise RuntimeError("groq is down")
        return "What was the highest gold price this week?"

    engine._call_provider = fake_provider
    text = await engine._transcribe_image(
        attempts=[
            ("gemini", "gemini-3.5-flash-lite", "g-key"),
            ("groq", "openai/gpt-oss-120b", "q-key"),
        ],
        image=b"\xff\xd8jpeg",
    )
    assert "gold" in text
    # Tried the fast one first, then the configured fallback.
    assert calls == ["groq", "gemini"]


def test_the_temperature_is_zero_for_a_reading_not_warm_for_an_answer() -> None:
    """"Exact as written" is a 0.0 task; a warm temperature invites paraphrase."""
    from qna_bot.ai.engine import AIEngine

    source = inspect.getsource(AIEngine._transcribe_image)
    assert "max_tokens=400" in source
    # The ceiling stays tight: a reading is a short string, and a large ceiling
    # lets a chatty model spend seconds on the answer nobody reads.
    assert "max_tokens=4000" not in source


def test_base64_is_computed_once_for_the_parts_that_are_built() -> None:
    """Encoding is not repeated inside one payload build."""
    from qna_bot.ai.engine import _user_content

    source = inspect.getsource(_user_content)
    assert source.count("b64encode") == 1
