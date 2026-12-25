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
async def test_testing_an_apinex_key_reports_account_state_and_answers() -> None:
    """A green key test that cannot chat is how "says OK, answers nothing"
    happened. The probe now reports wallet/allowance and asks one tiny
    question of the selected model."""
    from qna_bot.ai.engine import AIEngine

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/balance"):
            return httpx.Response(200, json={"balance_usd": 0.0, "rpm": 15, "rpm_plan": "free"})
        if request.url.path.endswith("/subscription"):
            return httpx.Response(
                200,
                json={
                    "mode": "free",
                    "plan_label": "FREE",
                    "tokens_remaining": 1_240_000,
                    "resets_at_utc": "2026-12-26T00:00:00.000Z",
                    "allowed": True,
                },
            )
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Paris"}, "finish_reason": "stop"}]},
            )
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
    assert "Wallet balance: $0.00" in detail
    assert "Free allowance left today: 1,240,000 tokens" in detail
    assert "Test question answered by free/deepseek-v4.1-flash: Paris" in detail
    # balance/subscription now race each other; models first, generation last.
    assert calls[0] == "GET /v1/models"
    assert calls[-1] == "POST /v1/chat/completions"
    assert sorted(calls[1:-1]) == ["GET /v1/balance", "GET /v1/subscription"]


@pytest.mark.asyncio
async def test_apinex_key_test_warns_when_chat_is_rejected_despite_valid_key() -> None:
    """402 + exhausted allowance: the key is valid (ok stays True so the
    wizard saves it) but the detail must say chat is blocked and why —
    previously this failure mode was total silence in groups."""
    from qna_bot.ai.engine import AIEngine

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/balance"):
            return httpx.Response(200, json={"balance_usd": 0.0, "rpm": 15})
        if request.url.path.endswith("/subscription"):
            return httpx.Response(
                200, json={"mode": "free", "allowed": False, "tokens_remaining": 0}
            )
        if request.method == "POST":
            return httpx.Response(
                402,
                json={
                    "error": {
                        "message": "Insufficient spendable balance or API-key allowance "
                        "for the request's temporary reservation",
                        "type": "billing_error",
                    }
                },
            )
        return httpx.Response(200, json={"data": [{"id": "free/deepseek-v4.1-flash"}]})

    engine = AIEngine()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        ok, _latency, detail = await engine.test_connection(
            "apinex", PROVIDERS["apinex"].default_model, KEY
        )
    finally:
        await engine.close()

    assert ok, detail
    assert "refusing free-model requests" in detail
    assert "Test question to free/deepseek-v4.1-flash failed: HTTP 402" in detail
    assert "Insufficient spendable balance" in detail


def test_apinex_vision_follows_the_upstream_family() -> None:
    assert supports_vision("apinex", "free/gemini-3.8-flash") is True
    assert supports_vision("apinex", "claude-sonnet-5.5") is True
    assert supports_vision("apinex", "free/gpt-6-luna") is True
    assert supports_vision("apinex", "free/deepseek-v4.1-flash") is False
    assert supports_vision("apinex", "gpt-6.1-terra") is False
    # The automatic vision fallback must be a route a free-allowance key may
    # use: free/gemini-3.8-flash is allowFree=false in APInex's public
    # catalog (subscription-gated), free/gpt-6-luna is allowFree=true.
    assert vision_model_for("apinex", "free/deepseek-v4.1-flash") == "free/gpt-6-luna"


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


def test_apinex_routes_get_graded_reasoning_effort() -> None:
    """APInex chat routes are thinking models and its docs sanction the
    low|medium|high vocabulary. Without an effort, default-depth thinking
    spends the giveaway token ceiling on reasoning_content before any
    answer text exists - the bot stayed silent on every APINex model."""
    from qna_bot.ai.providers import reasoning_effort_for

    assert reasoning_effort_for("apinex", "free/deepseek-v4.1-flash", "fast") == "low"
    assert reasoning_effort_for("apinex", "free/deepseek-v4.1-flash", "balanced") == "medium"
    assert reasoning_effort_for("apinex", "free/deepseek-v4.1-flash", "smart") == "high"
    assert reasoning_effort_for("apinex", "free/gpt-6-luna", "fast") == "low"


@pytest.mark.asyncio
async def test_apinex_payload_carries_effort_and_reasoning_headroom() -> None:
    """Reasoning tokens count against max_tokens at the gateway, so the
    graded effort must widen the request ceiling (48 -> 560; larger than Groq's 256
    because some APInex routes ignore effort scaling — see the constant)."""
    from qna_bot.ai.engine import APINEX_REASONING_HEADROOM_TOKENS, AIEngine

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
        captured["payload"] = payload
        return _Resp()

    engine._post_with_speed_fallback = fake_post  # type: ignore[method-assign]
    try:
        await engine._call_provider(
            provider="apinex",
            model="free/deepseek-v4.1-flash",
            api_key=KEY,
            system_prompt="sys",
            user_prompt="What is the capital of Kenya?",
            temperature=0.0,
            max_tokens=48,
        )
    finally:
        await engine.close()

    assert captured["payload"]["reasoning_effort"] == "low"
    assert captured["payload"]["max_tokens"] == 48 + APINEX_REASONING_HEADROOM_TOKENS


@pytest.mark.asyncio
async def test_apinex_list_shaped_content_is_flattened() -> None:
    """Gateways fronting several upstreams sometimes answer with content
    parts. str() on that list used to be posted to the group verbatim."""
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Nai"},
                                {"type": "text", "text": "robi"},
                            ]
                        },
                        "finish_reason": "stop",
                    }
                ]
            }

        def raise_for_status(self):
            return None

    async def fake_post(url, headers, payload, drop_paths, params=None):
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


@pytest.mark.asyncio
async def test_apinex_empty_completion_is_a_retry_not_a_silent_skip() -> None:
    """A thinking route that stops with only reasoning_content has not
    decided the question is not a question - it never produced an answer.
    The old "" return fell into the SKIP path and the bot said nothing,
    fallback provider or not."""
    from qna_bot.ai.engine import AIEngine, _TruncatedAnswerError

    engine = AIEngine()

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": "", "reasoning_content": "still thinking"},
                        "finish_reason": "stop",
                    }
                ]
            }

        def raise_for_status(self):
            return None

    async def fake_post(url, headers, payload, drop_paths, params=None):
        return _Resp()

    engine._post_with_speed_fallback = fake_post  # type: ignore[method-assign]
    try:
        with pytest.raises(_TruncatedAnswerError):
            await engine._call_provider(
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


async def _answer_via_apinex(handler, primary_model="free/deepseek-v4.1-flash"):
    """Run one giveaway question through a mocked APInex transport."""
    import json

    from qna_bot.ai.engine import AIEngine

    bodies: list[dict] = []

    def recording(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return handler(request)

    engine = AIEngine()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    try:
        result = await engine.answer_question(
            text="What is the capital of Kenya?",
            answer_style="giveaway",
            primary_provider="apinex",
            primary_model=primary_model,
            provider_keys={"apinex": KEY},
            temperature=0.1,
            max_tokens=120,
            speed_mode="fast",
        )
    finally:
        await engine.close()
    return result, bodies


@pytest.mark.asyncio
async def test_apinex_thinking_model_survives_the_giveaway_ceiling() -> None:
    """The reported failure: a thinking model spends the whole output
    budget on reasoning and the bot never answers. With the effort and
    headroom the first request already leaves room to finish."""

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        limit = body.get("max_tokens") or body.get("max_completion_tokens") or 0
        if limit < 400:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "", "reasoning_content": "thinking..."},
                            "finish_reason": "length",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "Nairobi", "reasoning_content": "short"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    result, bodies = await _answer_via_apinex(handler)

    assert result.answered
    assert result.answer == "Nairobi"
    # One generation, not a truncate-and-retry pair: the retry is the slow path.
    assert len(bodies) == 1
    assert bodies[0]["reasoning_effort"] == "low"
    assert bodies[0]["max_tokens"] >= 400


@pytest.mark.asyncio
async def test_apinex_temperature_rejection_retries_without_temperature() -> None:
    """APInex passes temperature only 'when supported by the model': its
    GPT reasoning routes 400 on a custom value. One retry without it must
    still produce the answer."""

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        if "temperature" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Unsupported value: 'temperature' does not support 0.1 with this model",
                        "type": "invalid_request_error",
                    }
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Nairobi"}, "finish_reason": "stop"}]}
        )

    result, bodies = await _answer_via_apinex(handler)

    assert result.answered
    assert result.answer == "Nairobi"
    assert "temperature" not in bodies[-1]


@pytest.mark.asyncio
async def test_apinex_max_tokens_rejection_retries_as_max_completion_tokens() -> None:
    """Reasoning routes reject the deprecated max_tokens name. The retry
    must re-send the same limit as max_completion_tokens."""

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        if "max_tokens" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
                        "type": "invalid_request_error",
                    }
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Nairobi"}, "finish_reason": "stop"}]}
        )

    result, bodies = await _answer_via_apinex(handler)

    assert result.answered
    assert result.answer == "Nairobi"
    assert "max_tokens" not in bodies[-1]
    assert bodies[-1]["max_completion_tokens"] >= 300


@pytest.mark.asyncio
async def test_apinex_model_specific_failure_rescues_with_default_model() -> None:
    """A gated/retired saved pick must not dead-end every answer when the
    provider's own default route works: retry once on the default model
    (vision fallback route when a picture is attached)."""

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        if body.get("model") == "free/gemini-3.8-flash":
            return httpx.Response(
                403,
                json={
                    "error": {
                        "message": "Model requires an active subscription",
                        "type": "permission_error",
                    }
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Nairobi"}, "finish_reason": "stop"}]}
        )

    result, bodies = await _answer_via_apinex(handler, primary_model="free/gemini-3.8-flash")

    assert result.answered
    assert result.answer == "Nairobi"
    assert result.model == "free/deepseek-v4.1-flash"
    assert [b["model"] for b in bodies] == [
        "free/gemini-3.8-flash",
        "free/deepseek-v4.1-flash",
    ]


@pytest.mark.asyncio
async def test_apinex_http_error_body_reaches_the_result() -> None:
    """httpx's bare "402 Client Error" told the owner nothing. The gateway's
    own message must reach the logs and the result error."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            json={
                "error": {
                    "message": "Insufficient spendable balance or API-key allowance "
                    "for the request's temporary reservation",
                    "type": "billing_error",
                }
            },
        )

    result, _bodies = await _answer_via_apinex(handler)

    assert not result.answered
    assert "402" in (result.error or "")
    assert "Insufficient spendable balance" in (result.error or "")
