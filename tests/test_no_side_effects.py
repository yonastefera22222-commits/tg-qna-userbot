"""What this change must not break.

The provider list is not a menu: it is read by the health checks, the setup
gate, the benchmark and the per-message answering path. Adding two entries to
it - one of which cannot answer a question - can make those places lie or
unlock when they should not. These tests pin the parts that were already
correct so a future edit has to notice them.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.providers import PROVIDERS
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import SECRET_SETTING_KEYS, Database

# ---------------------------------------------------------------------------
# Saved keys: encryption and identity
# ---------------------------------------------------------------------------


def test_the_new_keys_are_encrypted_like_the_old_ones() -> None:
    """A provider key is a secret; adding one must not store it in the clear."""
    assert {"api_key_mistral", "api_key_ocrspace"} <= SECRET_SETTING_KEYS
    # The identity import/export path derives from this same set, so the new
    # keys travel with a snapshot instead of being silently dropped.
    from qna_bot.storage.database import IDENTITY_SETTING_KEYS

    assert {"api_key_groq", "api_key_gemini", "api_key_openrouter"} <= IDENTITY_SETTING_KEYS


def test_a_reader_key_alone_is_not_a_configured_ai_provider(tmp_path) -> None:
    """The health screen said AI was off when no *answering* key existed.

    Saving an OCR.space key must not flip that to green: the bot still cannot
    answer a single question.
    """
    from qna_bot.ai.providers import chat_provider_keys

    async def run() -> None:
        db = Database(tmp_path / "h.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
        await db.connect()
        try:
            await db.set_provider_key("ocrspace", "o" * 20)
            keys = await db.get_all_provider_keys()
            assert "ocrspace" in keys          # stored and readable
            assert chat_provider_keys(keys) == {}   # but not an answering provider
        finally:
            await db.close()

    asyncio.run(run())


def test_a_chat_key_still_counts_as_configured(tmp_path) -> None:
    from qna_bot.ai.providers import chat_provider_keys

    async def run() -> None:
        db = Database(tmp_path / "h.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
        await db.connect()
        try:
            await db.set_provider_key("groq", "g" * 20)
            await db.set_provider_key("ocrspace", "o" * 20)
            assert set(chat_provider_keys(await db.get_all_provider_keys())) == {"groq"}
        finally:
            await db.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Setup gate and health screen
# ---------------------------------------------------------------------------


def _ctx(db: Database):
    from qna_bot.dashboard.context import AppContext

    env = MagicMock()
    env.db_path = None
    userbot = MagicMock()
    userbot.is_connected = True
    return AppContext(env=env, db=db, ai=MagicMock(), userbot=userbot)


@pytest.mark.asyncio
async def test_an_ocr_key_alone_does_not_complete_setup(tmp_path) -> None:
    """Otherwise setup declares itself done with nothing able to answer."""
    db = Database(tmp_path / "s.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        ctx = _ctx(db)
        await db.set_setting("setup_completed", True)
        await db.set_setting("tg_session", "session")
        await db.set_provider_key("ocrspace", "o" * 20)
        assert await ctx.is_setup_complete() is False

        await db.set_provider_key("groq", "g" * 20)
        assert await ctx.is_setup_complete() is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_the_diagnostics_screen_still_says_no_key_with_only_an_ocr_key(tmp_path) -> None:
    """/diag is the "why am I not replying" screen. It must not go green."""
    from qna_bot.dashboard.handlers.dashboard import cmd_diag

    db = Database(tmp_path / "d.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        ctx = _ctx(db)
        ctx.userbot.counters = MagicMock()
        ctx.userbot.counters.as_dict = MagicMock(return_value={})
        ctx.userbot.recent_skips = []
        await db.set_provider_key("ocrspace", "o" * 20)
        message = MagicMock()
        message.answer = AsyncMock()
        await cmd_diag(message, ctx)
        text = message.answer.await_args.args[0]
        assert "no API key saved" in text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_diagnostics_goes_green_with_an_answering_key(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cmd_diag

    db = Database(tmp_path / "d.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        ctx = _ctx(db)
        ctx.userbot.counters = MagicMock()
        ctx.userbot.counters.as_dict = MagicMock(return_value={})
        ctx.userbot.recent_skips = []
        await db.set_provider_key("groq", "g" * 20)
        message = MagicMock()
        message.answer = AsyncMock()
        await cmd_diag(message, ctx)
        text = message.answer.await_args.args[0]
        assert "no API key saved" not in text
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# The three providers that were already there
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "slug",
    ["groq", "gemini", "openrouter"],
)
def test_the_existing_providers_are_untouched(slug: str) -> None:
    """Pinned so a new provider cannot quietly reshape the old ones."""
    spec = PROVIDERS[slug]
    assert spec.capabilities == frozenset({"chat"})
    assert spec.key_prefixes, "an existing key check must not be removed"
    assert "chat" in spec.capabilities


def test_the_existing_endpoints_did_not_move() -> None:
    assert PROVIDERS["groq"].base_url == "https://api.groq.com/openai/v1"
    assert PROVIDERS["gemini"].base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert PROVIDERS["openrouter"].base_url == "https://openrouter.ai/api/v1"
    assert PROVIDERS["gemini"].default_model == "gemini-3.5-flash-lite"


def test_the_transcription_order_still_names_only_the_measured_providers() -> None:
    """OCR.space found its own slot; the latency order is not reshuffled."""
    from qna_bot.ai.engine import AIEngine

    assert AIEngine.TRANSCRIPTION_PROVIDER_ORDER == ("groq", "gemini", "openrouter")


# ---------------------------------------------------------------------------
# No new network traffic unless the owner asks for it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_photo_without_an_ocr_key_makes_no_ocr_request() -> None:
    """The default config has no OCR.space key: answering must not change."""
    from qna_bot.ai import engine as engine_module
    from qna_bot.ai.engine import AIEngine

    called: list[str] = []

    async def spy(*_args, **_kwargs):
        called.append("ocr")
        return "text"

    engine = AIEngine()
    original = engine_module.ocr_space_read
    engine_module.ocr_space_read = spy  # type: ignore[assignment]
    try:
        async def fake_call_provider(**_kwargs):
            return "What is 2 + 2?"

        engine._call_provider = fake_call_provider  # type: ignore[method-assign]
        text = await engine._transcribe_image(
            attempts=[("groq", "qwen/qwen3.8-27b", "k")],
            image=b"\xff\xd8jpeg",
            # no ocr_api_key: exactly what an install without one passes
        )
    finally:
        engine_module.ocr_space_read = original  # type: ignore[assignment]
        await engine.close()

    assert called == []
    assert text == "What is 2 + 2?"


@pytest.mark.asyncio
async def test_text_only_questions_never_touch_the_ocr_path() -> None:
    from qna_bot.ai.engine import AIEngine

    engine = AIEngine()
    captured: dict = {}

    async def fake_call_provider(**kwargs):
        captured.update(kwargs)
        return "4"

    engine._call_provider = fake_call_provider  # type: ignore[method-assign]
    try:
        result = await engine.answer_question(
            text="Who wrote the novel Things Fall Apart?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-120b",
            provider_keys={"groq": "k", "ocrspace": "o" * 20},
        )
    finally:
        await engine.close()

    assert result.answered
    assert captured.get("image") is None
    assert captured["provider"] == "groq"


# ---------------------------------------------------------------------------
# The benchmark must not label a reader as a model
# ---------------------------------------------------------------------------


def test_the_benchmark_line_for_ocr_space_is_honest() -> None:
    """It is benchmarked with an image test, so its label must say so."""
    from qna_bot.ai.engine import AIEngine

    source = open(AIEngine.__module__ and __import__("inspect").getsourcefile(AIEngine)).read()
    assert "OCR.space read the test image" in source


@pytest.mark.asyncio
async def test_reading_every_provider_key_is_one_query_not_one_per_provider(tmp_path) -> None:
    """This runs on every answered message; providers must not add round trips."""
    db = Database(tmp_path / "q.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        await db.set_provider_key("groq", "g" * 20)
        await db.set_provider_key("ocrspace", "o" * 20)

        calls: list[str] = []
        original = db.conn.execute

        def counting(sql, *args, **kwargs):
            calls.append(sql)
            return original(sql, *args, **kwargs)

        db.conn.execute = counting  # type: ignore[method-assign]
        keys = await db.get_all_provider_keys()
        db.conn.execute = original  # type: ignore[method-assign]

        assert set(keys) == {"groq", "ocrspace"}
        assert len(calls) == 1, f"expected one SELECT, got {len(calls)}: {calls}"
    finally:
        await db.close()
