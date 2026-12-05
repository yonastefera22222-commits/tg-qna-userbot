"""Gemini's new AQ. keys, and two OCR-first providers.

Three reports, one file.

**1. "It says my Gemini key has to start with AI, but mine starts with AQ."**
That check was real and it was wrong. Google moved newly issued AI Studio keys
from the old Standard form (``AIza...``) to an Auth form (``AQ.Ab...``), and
every key created since May 2026 comes out as one. Rejecting it locally meant the
owner could never save a working key, and no amount of retyping could help -
the gate was ours, not Google's.

The fix is not "accept anything": a local pre-check only earns its place if it
catches real paste mistakes. So the prefix becomes a *set* of accepted forms,
and the length check stays strict enough to catch a truncated copy - which is
the mistake the new format actually invites, because AI Studio's list view shows
a shortened key.

**2. OCR.space** - a dedicated OCR service, not a language model. For a picture
of text it is a single-purpose API rather than a general model asked to behave,
and it is free (25,000 requests/month, 500/day per IP).

**3. Mistral** - OpenAI-compatible chat completions with Pixtral for images, so
it slots into the existing provider machinery as a normal provider.
"""

from __future__ import annotations

import base64
import inspect
from urllib.parse import unquote

import pytest

from qna_bot.ai.providers import PROVIDERS

# ---------------------------------------------------------------------------
# Gemini's AQ. keys
# ---------------------------------------------------------------------------


def test_a_new_gemini_auth_key_is_accepted() -> None:
    """The reported bug: a valid key the bot refused to save."""
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    # The documented shape: AQ. then a fixed marker, then 46 URL-safe characters.
    key = "AQ.Ab8R" + "x" * 46
    assert api_key_problem(PROVIDERS["gemini"], key) is None


def test_the_old_gemini_standard_key_still_works() -> None:
    """Existing installs keep their key; the transition is Google's, not ours."""
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    assert api_key_problem(PROVIDERS["gemini"], "AIza" + "B" * 35) is None


def test_a_truncated_aq_key_is_still_caught() -> None:
    """AI Studio's list view shows a shortened key; pasting that is the real mistake.

    A lenient "any prefix" check would let this through and the owner would get a
    401 from Google that looks exactly like a bad key.
    """
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    short = "AQ.Ab8R" + "x" * 10
    problem = api_key_problem(PROVIDERS["gemini"], short)
    assert problem is not None
    assert "short" in problem.lower()


def test_a_key_from_a_different_provider_is_still_refused() -> None:
    """Widening for Google must not turn the check into a no-op."""
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    problem = api_key_problem(PROVIDERS["gemini"], "gsk_" + "x" * 40)
    assert problem is not None
    assert "gsk_" in problem or "start" in problem.lower()


def test_each_provider_declares_the_forms_it_accepts() -> None:
    """A set of prefixes, not one - so a provider can gain a format."""
    for spec in PROVIDERS.values():
        assert isinstance(spec.key_prefixes, tuple)


def test_the_error_message_shows_every_accepted_form() -> None:
    """Being told "it must start with AIza" was what sent the owner round the loop."""
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    # Long enough to pass the length check, so the prefix message is what shows.
    problem = api_key_problem(PROVIDERS["gemini"], "nope" + "x" * 45)
    assert problem is not None
    assert "AQ." in problem and "AIza" in problem


# ---------------------------------------------------------------------------
# The two new providers, as providers
# ---------------------------------------------------------------------------


def test_ocr_space_is_a_known_provider() -> None:
    spec = PROVIDERS["ocrspace"]
    assert "ocr.space" in spec.base_url
    assert spec.key_prefixes == ()          # keys are plain hex, no prefix
    assert spec.default_model


def test_mistral_is_a_known_provider_with_a_vision_model() -> None:
    spec = PROVIDERS["mistral"]
    assert spec.base_url == "https://api.mistral.ai/v1"
    assert spec.key_prefixes == ()
    vision = [p for p in spec.presets if p.supports_vision]
    assert vision, "a provider with no vision model cannot read a photo"
    assert any("pixtral" in p.model_id for p in vision)


def test_ocr_space_does_not_pretend_to_answer_questions() -> None:
    """It reads text. It cannot answer trivia, so it must not be offered as one."""
    spec = PROVIDERS["ocrspace"]
    assert spec.capabilities == frozenset({"ocr"})
    assert "chat" not in spec.capabilities


def test_mistral_can_chat_and_read_images() -> None:
    spec = PROVIDERS["mistral"]
    assert "chat" in spec.capabilities
    assert "vision" in spec.capabilities


def test_every_provider_key_is_stored_and_loaded(tmp_path) -> None:
    """A provider the dashboard can save but the engine never reads is a dead end."""
    import asyncio

    from cryptography.fernet import Fernet

    from qna_bot.storage.crypto import SecretCipher
    from qna_bot.storage.database import Database

    async def run() -> None:
        db = Database(tmp_path / "t.sqlite3", SecretCipher(Fernet.generate_key()))
        await db.connect()
        try:
            await db.set_provider_key("mistral", "m" * 32)
            await db.set_provider_key("ocrspace", "a" * 32)
            keys = await db.get_all_provider_keys()
            assert keys["mistral"] == "m" * 32
            assert keys["ocrspace"] == "a" * 32
        finally:
            await db.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# OCR.space in the transcription chain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ocr_space_reads_a_picture_and_returns_its_text() -> None:
    """The parse endpoint's documented shape, driven through the real client."""
    import httpx

    from qna_bot.ai.ocr_space import ocr_space_read

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(
            200,
            json={
                "ParsedResults": [
                    {"ParsedText": "Weekly Quiz\r\nWhat was the highest gold price this week?\r\n"}
                ],
                "IsErroredOnProcessing": False,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        text = await ocr_space_read(b"\xff\xd8jpeg", api_key="k" * 20, client=client)
    finally:
        await client.aclose()

    assert "highest gold price this week" in text
    assert "api.ocr.space/parse/image" in seen["url"]
    body = unquote(seen["body"].decode())
    assert "base64Image" in body
    # The base64 payload must carry its own content type, or OCR.space rejects it.
    assert "data:image/jpeg;base64," in body


@pytest.mark.asyncio
async def test_ocr_space_reports_a_rate_limit_as_nothing_read() -> None:
    """A 403 from the free tier is not an answer; the chain must fall through."""
    import httpx

    from qna_bot.ai.ocr_space import ocr_space_read

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(403, text="rate limited"))
    )
    try:
        assert await ocr_space_read(b"x", api_key="k" * 20, client=client) == ""
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_ocr_space_treats_a_processing_error_as_nothing_read() -> None:
    import httpx

    from qna_bot.ai.ocr_space import ocr_space_read

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "ParsedResults": [],
                    "IsErroredOnProcessing": True,
                    "ErrorMessage": ["Unable to recognize text"],
                },
            )
        )
    )
    try:
        assert await ocr_space_read(b"x", api_key="k" * 20, client=client) == ""
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_failed_ocr_call_does_not_raise() -> None:
    """A feed must never break an answer: the model path still has to run."""
    import httpx

    from qna_bot.ai.ocr_space import ocr_space_read

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")))
    )
    try:
        assert await ocr_space_read(b"x", api_key="k" * 20, client=client) == ""
    finally:
        await client.aclose()


def test_ocr_space_is_tried_before_a_language_model_for_a_photo() -> None:
    """It is a dedicated reader: one request, no generation, no prompt to obey."""
    from qna_bot.ai.engine import AIEngine

    source = inspect.getsource(AIEngine._transcribe_image)
    assert "ocr_space_read" in source
    ocr_index = source.index("ocr_space_read")
    model_index = source.index("_call_provider")
    assert ocr_index < model_index, "a dedicated OCR call should come first"


def test_ocr_space_output_is_cleaned_like_a_model_transcription() -> None:
    """Both readers feed the same parser, so they must produce the same shape."""
    from qna_bot.ai.engine import AIEngine

    source = inspect.getsource(AIEngine._transcribe_image)
    # One normalisation path, not one per reader: both the OCR pass and the
    # model loop go through the same cleaner before anything is cached.
    assert source.index("_clean_transcription") < source.index("_call_provider")
    assert source.count("_clean_transcription") >= 2
    assert "_NON_QUESTION_TRANSCRIPTIONS" in inspect.getsource(
        AIEngine._clean_transcription
    )


def test_a_recorded_reading_is_normalised_the_same_way_by_both_readers() -> None:
    from qna_bot.ai.engine import AIEngine

    assert AIEngine._clean_transcription("NONE") == ""
    assert AIEngine._clean_transcription("  ") == ""
    assert (
        AIEngine._clean_transcription("Prizes\n\nHow many?\n")
        == "Prizes How many?"
    )


@pytest.mark.asyncio
async def test_mistral_is_called_through_openai_compatible_shape() -> None:
    """Its chat completions are OpenAI-shaped, so it reuses the existing branch."""

    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    captured: dict = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "hello"}}]}

        def raise_for_status(self):
            return None

    async def fake_post(url, headers, payload, drop_paths, params=None):
        captured["url"] = url
        captured["payload"] = payload
        return _Resp()

    engine._post_with_speed_fallback = fake_post  # type: ignore[method-assign]
    try:
        out = await engine._call_provider(
            provider="mistral",
            model="mistral-small-latest",
            api_key="k",
            system_prompt="sys",
            user_prompt="hi",
            temperature=0.0,
            max_tokens=10,
        )
    finally:
        await engine.close()

    assert out == "hello"
    assert captured["url"] == "https://api.mistral.ai/v1/chat/completions"
    assert captured["payload"]["model"] == "mistral-small-latest"


@pytest.mark.asyncio
async def test_mistral_sends_an_image_in_the_openai_part_shape() -> None:
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    captured: dict = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "read it"}}]}

        def raise_for_status(self):
            return None

    async def fake_post(url, headers, payload, drop_paths, params=None):
        captured["payload"] = payload
        return _Resp()

    engine._post_with_speed_fallback = fake_post  # type: ignore[method-assign]
    try:
        await engine._call_provider(
            provider="mistral",
            model="pixtral-12b-latest",
            api_key="k",
            system_prompt="sys",
            user_prompt="read",
            temperature=0.0,
            max_tokens=10,
            image=b"\xff\xd8jpeg",
        )
    finally:
        await engine.close()

    content = captured["payload"]["messages"][1]["content"]
    assert content[0]["type"] == "image_url"
    assert base64.b64encode(b"\xff\xd8jpeg").decode() in content[0]["image_url"]["url"]


# ---------------------------------------------------------------------------
# OCR.space must be selectable as a *reader*, never as the answering provider
# ---------------------------------------------------------------------------


def test_ocr_space_is_not_offered_as_an_answer_provider() -> None:
    """Picking it as primary would break every question: it cannot answer one."""
    from qna_bot.ai.providers import chat_providers

    slugs = [spec.slug for spec in chat_providers()]
    assert "ocrspace" not in slugs
    assert {"groq", "gemini", "openrouter", "mistral"} <= set(slugs)


def test_the_primary_and_fallback_pickers_list_only_answer_providers() -> None:
    from qna_bot.ai.providers import chat_providers
    from qna_bot.dashboard.keyboards import provider_picker_kb

    kb = provider_picker_kb("ai_pri", configured_keys={}, answer_providers_only=True)
    data = [row[0].callback_data for row in kb.inline_keyboard]
    assert not any(str(d).endswith(":ocrspace") for d in data)
    assert len(data) == len(chat_providers())


def test_the_key_manager_lists_every_provider() -> None:
    """It is where the OCR.space key is added, so it must be there."""
    from qna_bot.ai.providers import PROVIDERS
    from qna_bot.dashboard.keyboards import provider_picker_kb

    kb = provider_picker_kb("ai_key", configured_keys={})
    data = [row[0].callback_data for row in kb.inline_keyboard]
    assert any(str(d).endswith(":ocrspace") for d in data)
    assert any(str(d).endswith(":mistral") for d in data)
    assert len(data) == len(PROVIDERS)


@pytest.mark.asyncio
async def test_testing_an_ocr_space_key_does_not_ask_it_a_question() -> None:
    """The probe sends a tiny image; a chat probe would be answered by nothing."""
    import httpx

    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={"ParsedResults": [{"ParsedText": ""}], "IsErroredOnProcessing": False},
        )

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        ok, _latency, detail = await engine.test_connection("ocrspace", "engine2", "k" * 20)
    finally:
        await engine.close()

    assert ok, detail
    assert "api.ocr.space/parse/image" in captured["url"]


@pytest.mark.asyncio
async def test_a_rejected_ocr_space_key_says_so() -> None:
    import httpx

    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    engine._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"IsErroredOnProcessing": True,
                                                "ErrorMessage": ["Invalid API key"]})
        )
    )
    try:
        ok, _latency, detail = await engine.test_connection("ocrspace", "engine2", "bad")
    finally:
        await engine.close()

    assert not ok
    assert "Invalid API key" in detail


@pytest.mark.asyncio
async def test_a_partial_ocr_read_does_not_replace_a_model_transcription(monkeypatch) -> None:
    """OCR.space seeing a logo is not the same as seeing the question."""
    from qna_bot.ai import engine as engine_module
    from qna_bot.ai.engine import AIEngine

    async def partial(*_args, **_kwargs):
        return "EYUEL FX PRESENTS"

    async def full(*_args, **kwargs):
        return "What was the highest gold price this week?"

    monkeypatch.setattr(engine_module, "ocr_space_read", partial)

    engine = AIEngine()
    calls: list[str] = []

    async def fake_call_provider(**kwargs):
        calls.append(kwargs["provider"])
        return await full()

    engine._call_provider = fake_call_provider  # type: ignore[method-assign]
    try:
        text = await engine._transcribe_image(
            attempts=[("groq", "qwen/qwen3.8-27b", "k")],
            image=b"\xff\xd8jpeg",
            ocr_api_key="o" * 20,
        )
    finally:
        await engine.close()

    assert "highest gold price" in text
    assert calls == ["groq"]


@pytest.mark.asyncio
async def test_a_complete_ocr_read_skips_the_model_entirely(monkeypatch) -> None:
    """When OCR.space reads the question, the model round trip must not happen."""
    from qna_bot.ai import engine as engine_module
    from qna_bot.ai.engine import AIEngine

    async def read(*_args, **_kwargs):
        return "What was the highest BTC price this week?"

    monkeypatch.setattr(engine_module, "ocr_space_read", read)

    engine = AIEngine()
    calls: list[str] = []

    async def fake_call_provider(**kwargs):
        calls.append(kwargs["provider"])
        return "should not happen"

    engine._call_provider = fake_call_provider  # type: ignore[method-assign]
    try:
        text = await engine._transcribe_image(
            attempts=[("groq", "qwen/qwen3.8-27b", "k")],
            image=b"\xff\xd8jpeg",
            ocr_api_key="o" * 20,
        )
    finally:
        await engine.close()

    assert "highest BTC price" in text
    assert calls == []
