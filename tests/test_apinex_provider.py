"""APInex as a provider: one ``sk-apx`` key, live models, OpenAI-shaped calls.

APInex is a gateway, not a model host: the bot saves the owner's ``sk-apx…``
key (encrypted like every other provider key), validates it against
``GET /v1/models``, offers the live catalog in the model picker, and answers
through the existing OpenAI-compatible ``/chat/completions`` branch.
"""

from __future__ import annotations

import base64

import httpx
import pytest

from qna_bot.ai.providers import (
    PROVIDERS,
    chat_provider_keys,
    chat_providers,
    fetch_live_models,
    supports_vision,
    vision_model_for,
)
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import IDENTITY_SETTING_KEYS, SECRET_SETTING_KEYS, Database

KEY = "sk-apx-testkey1234567890"


def test_apinex_is_a_known_chat_provider() -> None:
    spec = PROVIDERS["apinex"]
    assert spec.name == "APInex"
    assert spec.base_url == "https://api.apinex.bond/v1"
    assert spec.key_prefixes == ("sk-apx",)
    assert "chat" in spec.capabilities
    assert spec.default_model in {p.model_id for p in spec.presets}


def test_apinex_key_is_encrypted_and_travels_with_identity_snapshots() -> None:
    """A saved provider key is a secret, and the identity set derives from the
    secret set - so the APInex key must not be stored in the clear or silently
    dropped from a backup."""
    assert "api_key_apinex" in SECRET_SETTING_KEYS
    assert "api_key_apinex" in IDENTITY_SETTING_KEYS


def test_apinex_key_shape_is_checked_before_any_request() -> None:
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    spec = PROVIDERS["apinex"]
    assert api_key_problem(spec, KEY) is None

    groq_key = api_key_problem(spec, "gsk_" + "x" * 40)
    assert groq_key is not None and "sk-apx" in groq_key

    short = api_key_problem(spec, "sk-apx-123")
    assert short is not None and "short" in short.lower()


@pytest.mark.asyncio
async def test_apinex_key_is_stored_loaded_and_counts_as_chat(tmp_path) -> None:
    db = Database(tmp_path / "t.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        await db.set_provider_key("apinex", KEY)
        keys = await db.get_all_provider_keys()
        assert keys["apinex"] == KEY
        assert chat_provider_keys(keys) == {"apinex": KEY}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fetch_live_models_uses_the_authenticated_catalog(tmp_path) -> None:
    """The picker must show APInex's current ids - default/free first - and
    must not offer decision/media/embedding endpoints that cannot chat."""
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "gpt-6.2-sol"},
                    {"id": "free/glm-5.3-flash"},
                    {"id": "drex-v2.0"},
                    {"id": "free/jev-1.13"},
                    {"id": "text-embedding-3-small"},
                    {"id": "free/deepseek-v4.1-flash"},
                    {"id": "claude-sonnet-5.5"},
                    {"id": "free/gemini-3.8-flash"},
                    {"id": "some-image-model"},
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        models = await fetch_live_models("apinex", KEY, client, limit=12)
    finally:
        await client.aclose()

    assert seen["url"] == "https://api.apinex.bond/v1/models"
    assert seen["auth"] == f"Bearer {KEY}"
    assert models == [
        "free/deepseek-v4.1-flash",
        "free/gemini-3.8-flash",
        "free/glm-5.3-flash",
        "claude-sonnet-5.5",
        "gpt-6.2-sol",
    ]


@pytest.mark.asyncio
async def test_apinex_is_called_through_the_openai_compatible_shape() -> None:
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    captured: dict = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "Nairobi"}}]}

        def raise_for_status(self):
            return None

    async def fake_post(url, headers, payload, drop_paths, params=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["payload"] = payload
        return _Resp()

    engine._post_with_speed_fallback = fake_post  # type: ignore[method-assign]
    try:
        out = await engine._call_provider(
            provider="apinex",
            model="free/deepseek-v4.1-flash",
            api_key=KEY,
            system_prompt="sys",
            user_prompt="What is the capital of Kenya?",
            temperature=0.0,
            max_tokens=20,
        )
    finally:
        await engine.close()

    assert out == "Nairobi"
    assert captured["url"] == "https://api.apinex.bond/v1/chat/completions"
    assert captured["headers"]["Authorization"] == f"Bearer {KEY}"
    assert captured["payload"]["model"] == "free/deepseek-v4.1-flash"
    assert captured["payload"]["messages"][1]["content"] == "What is the capital of Kenya?"


@pytest.mark.asyncio
async def test_apinex_vision_models_send_openai_image_parts() -> None:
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
            provider="apinex",
            model="free/gemini-3.8-flash",
            api_key=KEY,
            system_prompt="sys",
            user_prompt="read the card",
            temperature=0.0,
            max_tokens=20,
            image=b"\xff\xd8jpeg",
        )
    finally:
        await engine.close()

    content = captured["payload"]["messages"][1]["content"]
    by_type = {part["type"]: part for part in content}
    assert by_type["text"]["text"] == "read the card"
    assert base64.b64encode(b"\xff\xd8jpeg").decode() in by_type["image_url"]["image_url"]["url"]


@pytest.mark.asyncio
async def test_testing_an_apinex_key_fetches_models_not_a_generation() -> None:
    """Key validation must not spend a generation (or depend on one model's
    free allowance): ``GET /v1/models`` with the key is the probe."""
    from qna_bot.ai.engine import AIEngine

    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"data": [{"id": "free/deepseek-v4.1-flash"}, {"id": "gpt-6.2-sol"}]},
        )

    engine = AIEngine()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        ok, _latency, detail = await engine.test_connection(
            "apinex", PROVIDERS["apinex"].default_model, KEY
        )
    finally:
        await engine.close()

    assert ok, detail
    assert "2 models" in detail
    assert urls == ["https://api.apinex.bond/v1/models"]


def test_apinex_vision_follows_the_upstream_family() -> None:
    assert supports_vision("apinex", "free/gemini-3.8-flash") is True
    assert supports_vision("apinex", "claude-sonnet-5.5") is True
    assert supports_vision("apinex", "free/gpt-6-luna") is True
    assert supports_vision("apinex", "free/deepseek-v4.1-flash") is False
    assert supports_vision("apinex", "gpt-6.1-terra") is False
    assert vision_model_for("apinex", "free/deepseek-v4.1-flash") == "free/gemini-3.8-flash"


def test_apinex_appears_in_the_answer_and_key_pickers() -> None:
    from qna_bot.dashboard.keyboards import provider_picker_kb

    assert "apinex" in {spec.slug for spec in chat_providers()}

    answer_kb = provider_picker_kb(
        "ai_pri", configured_keys={}, answer_providers_only=True
    )
    answer_data = [row[0].callback_data for row in answer_kb.inline_keyboard]
    assert any(str(d).endswith(":apinex") for d in answer_data)
    assert len(answer_data) == len(chat_providers())

    key_kb = provider_picker_kb("ai_key", configured_keys={})
    key_data = [row[0].callback_data for row in key_kb.inline_keyboard]
    assert any(str(d).endswith(":apinex") for d in key_data)
    assert len(key_data) == len(PROVIDERS)
