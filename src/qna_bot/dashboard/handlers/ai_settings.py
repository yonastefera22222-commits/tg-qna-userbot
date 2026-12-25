"""AI Providers & Models settings router (Primary, Fallback, Keys, Live Models, Benchmark)."""

from __future__ import annotations

import asyncio
import html

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ...ai.providers import PROVIDERS, fetch_live_models
from ..context import AppContext, safe_delete_message, safe_edit_text
from ..filters import NotACommand
from ..keyboards import (
    SPEED_CYCLE,
    ai_menu_kb,
    cancel_to_dashboard_kb,
    model_picker_kb,
    provider_picker_kb,
)
from ..states import DashboardStates

router = Router(name="ai_settings")


async def _render_ai_menu(target: CallbackQuery | Message, ctx: AppContext) -> None:
    keys = await ctx.db.get_all_provider_keys()
    primary_p = str(await ctx.db.get_setting("primary_provider", "groq"))
    p_spec = PROVIDERS.get(primary_p, PROVIDERS["groq"])
    primary_m = str(await ctx.db.get_setting("primary_model", p_spec.default_model))

    fb_p = await ctx.db.get_setting("fallback_provider")
    fb_m = await ctx.db.get_setting("fallback_model")
    speed_mode = str(await ctx.db.get_setting("ai_speed_mode", "fast"))
    fb_line = (
        f"{PROVIDERS[str(fb_p)].emoji} {PROVIDERS[str(fb_p)].name} · <code>{html.escape(str(fb_m))}</code>"
        if (fb_p and fb_m and str(fb_p) in PROVIDERS)
        else "<i>Not configured</i>"
    )

    configured_lines = []
    for slug, spec in PROVIDERS.items():
        badge = "✅ Key saved" if slug in keys else "⬜ No key"
        configured_lines.append(f"• {spec.emoji} <b>{spec.name}:</b> {badge}")

    text = (
        "🤖 <b>AI Providers &amp; Models</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ <b>Primary:</b> {p_spec.emoji} {p_spec.name} · <code>{html.escape(primary_m)}</code>\n"
        f"🛡 <b>Fallback:</b> {fb_line}\n\n"
        "<b>Configured Providers:</b>\n"
        + "\n".join(configured_lines)
        + f"\n\n🚀 <b>Response speed:</b> <code>{speed_mode}</code>"
        "\n<i>Fastest turns off the model's hidden reasoning step — the usual "
        "cause of a laggy answer. Smart lets it think before replying.</i>"
        "\n\n💡 <i>Tip: Use Groq as Primary for lowest latency and Gemini as Fallback if you hit rate limits!</i>"
    )
    exness_ready = all(
        (await ctx.db.get_settings(
            ("exness_api_key", "exness_private_key", "exness_account_id", "exness_gateway_url")
        )).values()
    )
    kb = ai_menu_kb(
        has_fallback=bool(fb_p and fb_m), speed_mode=speed_mode, exness_ready=exness_ready
    )
    if isinstance(target, CallbackQuery):
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data == "ai:menu")
async def cb_ai_menu(callback: CallbackQuery, ctx: AppContext, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await _render_ai_menu(callback, ctx)


@router.callback_query(F.data == "ai:pick_primary")
async def cb_pick_primary(callback: CallbackQuery, ctx: AppContext) -> None:
    await callback.answer()
    keys = await ctx.db.get_all_provider_keys()
    await safe_edit_text(
        callback,
        "🔄 <b>Select Primary AI Provider</b>\n\n"
        "Choose a provider (if no key is saved yet, I'll ask for it):",
        reply_markup=provider_picker_kb(
            "ai_pri", configured_keys=keys, back_cb="ai:menu", answer_providers_only=True
        ),
    )


@router.callback_query(F.data.startswith("ai_pri:"))
async def cb_set_primary_provider(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    await callback.answer()
    provider = (callback.data or "").split(":")[1]
    spec = PROVIDERS[provider]
    key = await ctx.db.get_provider_key(provider)

    if not key:
        await state.update_data(key_target_provider=provider, key_target_role="primary")
        await state.set_state(DashboardStates.waiting_ai_key_update)
        await safe_edit_text(
            callback,
            f"🔑 <b>Enter {spec.emoji} {spec.name} API Key</b>\n\n"
            f"Get a free key at <a href='{spec.signup_url}'>{spec.signup_url}</a>\n"
            "📥 Send your API key now (it will be deleted immediately):",
        )
        return

    await ctx.db.set_setting("primary_provider", provider)
    await ctx.db.set_setting("primary_model", spec.default_model)
    await _show_model_picker(callback, ctx, state, provider=provider, role="primary")


@router.callback_query(F.data == "ai:pick_primary_model")
async def cb_pick_primary_model(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    await callback.answer()
    provider = str(await ctx.db.get_setting("primary_provider", "groq"))
    await _show_model_picker(callback, ctx, state, provider=provider, role="primary")


@router.callback_query(F.data == "ai:pick_fallback")
async def cb_pick_fallback(callback: CallbackQuery, ctx: AppContext) -> None:
    await callback.answer()
    keys = await ctx.db.get_all_provider_keys()
    await safe_edit_text(
        callback,
        "🛡 <b>Select Fallback AI Provider</b>\n\n"
        "If your primary provider hits a rate limit (HTTP 429) or times out, "
        "the userbot automatically retries with your fallback provider:",
        reply_markup=provider_picker_kb(
            "ai_fb",
            configured_keys=keys,
            include_none=True,
            back_cb="ai:menu",
            answer_providers_only=True,
        ),
    )


@router.callback_query(F.data.startswith("ai_fb:"))
async def cb_set_fallback_provider(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    provider = (callback.data or "").split(":")[1]
    if provider == "none":
        await ctx.db.delete_setting("fallback_provider")
        await ctx.db.delete_setting("fallback_model")
        await callback.answer("Fallback disabled")
        await _render_ai_menu(callback, ctx)
        return

    await callback.answer()
    spec = PROVIDERS[provider]
    key = await ctx.db.get_provider_key(provider)
    if not key:
        await state.update_data(key_target_provider=provider, key_target_role="fallback")
        await state.set_state(DashboardStates.waiting_ai_key_update)
        await safe_edit_text(
            callback,
            f"🔑 <b>Enter {spec.emoji} {spec.name} API Key (for Fallback)</b>\n\n"
            f"Get a free key at <a href='{spec.signup_url}'>{spec.signup_url}</a>\n"
            "📥 Send your API key now:",
        )
        return

    await ctx.db.set_setting("fallback_provider", provider)
    await ctx.db.set_setting("fallback_model", spec.default_model)
    await _show_model_picker(callback, ctx, state, provider=provider, role="fallback")


@router.callback_query(F.data == "ai:manage_keys")
async def cb_manage_keys(callback: CallbackQuery, ctx: AppContext) -> None:
    await callback.answer()
    keys = await ctx.db.get_all_provider_keys()
    await safe_edit_text(
        callback,
        "🔑 <b>Add or Update an API Key</b>\n\nPick a provider:",
        reply_markup=provider_picker_kb("ai_key", configured_keys=keys, back_cb="ai:menu"),
    )


@router.callback_query(F.data.startswith("ai_key:"))
async def cb_prompt_key_update(
    callback: CallbackQuery, state: FSMContext
) -> None:
    await callback.answer()
    provider = (callback.data or "").split(":")[1]
    spec = PROVIDERS[provider]
    await state.update_data(key_target_provider=provider, key_target_role="key_only")
    await state.set_state(DashboardStates.waiting_ai_key_update)
    await safe_edit_text(
        callback,
        f"🔑 <b>Update {spec.emoji} {spec.name} API Key</b>\n\n"
        f"Get a free key at <a href='{spec.signup_url}'>{spec.signup_url}</a>\n"
        "📥 Send the new API key now (your message will be deleted immediately):",
    )


def sanitise_api_key(raw: str) -> str:
    """Strip the noise that gets pasted along with a key.

    Owners paste keys out of a browser, a password manager or a chat message, so
    a trailing newline, surrounding quotes, a stray ``Bearer `` prefix or an
    invisible bidi mark all arrive with the key. Sent verbatim, any one of them
    makes the header malformed and the provider answers 401 "Missing
    Authentication header" - which reads as a bad key when the key was fine.
    """
    key = (raw or "").strip()
    # Quoted pastes: "sk-or-v1-..." or 'sk-...'
    for quote in ('"', "'", "`"):
        if len(key) > 1 and key.startswith(quote) and key.endswith(quote):
            key = key[1:-1].strip()
    # Already-prefixed pastes create "Bearer Bearer ..."
    if key[:7].lower() == "bearer ":
        key = key[7:].strip()
    # Invisible marks: bidi controls, zero-width spaces, BOM.
    key = key.translate({i: None for i in list(range(0x200B, 0x2010)) + [0xFEFF, 0x200E, 0x200F]})
    # A pasted key can carry a label such as "OpenRouter key: sk-or-v1-..."
    if ":" in key and " " not in key.split(":", 1)[1].strip():
        key = key.split(":", 1)[1].strip()
    return key.strip()


def describe_key_failure(spec, key: str, detail: str) -> str:
    """Turn a provider's 401 into the one sentence that moves the owner forward.

    "Missing Authentication header" from OpenRouter means the request carried no
    usable key *at all* - an empty or mangled paste - not that the key was
    rejected. Reporting it raw sent the owner round the same loop three times.
    """
    lowered = (detail or "").lower()
    if "missing authentication" in lowered or "no auth" in lowered:
        return (
            "ℹ️ The request reached "
            f"{spec.name} without a usable key, so nothing was actually checked. "
            "That usually means the key was pasted incompletely or with extra "
            "text around it."
        )
    if "401" in lowered or "unauthor" in lowered or "invalid api key" in lowered:
        return (
            f"ℹ️ {spec.name} rejected this key. Make sure it was copied in full "
            f"and not revoked, then send a fresh one."
        )
    if (
        "402" in lowered
        or "insufficient" in lowered
        or "payment required" in lowered
        or "allowance" in lowered
    ):
        return (
            f"ℹ️ The key itself is fine; {spec.name} accepts it but blocks the "
            "actual request — usually an empty wallet or an exhausted free "
            "allowance. Top up or wait for the daily reset, then try again."
        )
    if "429" in lowered or "rate limit" in lowered or "quota" in lowered:
        return (
            f"ℹ️ The key itself is fine; {spec.name} is rate-limiting it right "
            "now. Wait a moment and send it again, or use another provider."
        )
    return "Send another key, or tap below to leave this step:"


def api_key_problem(spec, key: str) -> str | None:
    """Explain why a key cannot be a real key, or None when it looks plausible.

    Checked locally so the owner gets a straight answer instead of one provider's
    HTTP 401, which is indistinguishable from a bad key and sends them round the
    same loop again.
    """
    if not key:
        return "That message did not contain a key. Send the key itself, or /cancel."
    if any(ch.isspace() for ch in key):
        return (
            "The key contains spaces, so it was probably pasted with a label or "
            "across lines. Send just the key."
        )
    min_length = getattr(spec, "key_min_length", 16)
    if len(key) < min_length:
        hint = ""
        if spec.slug == "gemini" and len(key) < 39:
            hint = (
                " AI Studio's list shortens the key it shows - use the copy "
                "button, not the visible text."
            )
        return (
            f"That is too short to be a {spec.name} key ({len(key)} characters, "
            f"expected at least {min_length}).{hint}"
        )
    prefixes = getattr(spec, "key_prefixes", ())
    if prefixes and not any(key.startswith(prefix) for prefix in prefixes):
        forms = " or ".join(f"<code>{prefix}</code>" for prefix in prefixes)
        return (
            f"{spec.name} keys start with {forms}; this one starts differently. "
            "Copy it again from your provider's dashboard."
        )
    return None


@router.message(NotACommand(), DashboardStates.waiting_ai_key_update)
async def msg_update_ai_key(message: Message, ctx: AppContext, state: FSMContext) -> None:
    api_key = sanitise_api_key(message.text or "")
    await safe_delete_message(message)
    data = await state.get_data()
    provider = str(data.get("key_target_provider", "groq"))
    role = str(data.get("key_target_role", "key_only"))
    spec = PROVIDERS[provider]

    problem = api_key_problem(spec, api_key)
    if problem is not None:
        await message.answer(
            f"⚠️ <b>{spec.name}: not saved</b>\n\n{problem}\n\n"
            "Send the key again, or tap below to leave this step:",
            reply_markup=cancel_to_dashboard_kb(),
        )
        return

    wait_msg = await message.answer(f"⚡ Testing {spec.name} API key...")
    ok, latency_ms, detail = await ctx.ai.test_connection(provider, spec.default_model, api_key)
    if not ok:
        await wait_msg.edit_text(
            f"❌ <b>{spec.name} test failed</b> ({latency_ms}ms):\n"
            f"<code>{html.escape(detail)}</code>\n\n"
            f"{describe_key_failure(spec, api_key, detail)}",
            reply_markup=cancel_to_dashboard_kb(),
        )
        return

    await ctx.db.set_provider_key(provider, api_key)
    if role == "primary":
        await ctx.db.set_setting("primary_provider", provider)
        await ctx.db.set_setting("primary_model", spec.default_model)
    elif role == "fallback":
        await ctx.db.set_setting("fallback_provider", provider)
        await ctx.db.set_setting("fallback_model", spec.default_model)

    await state.clear()
    await wait_msg.edit_text(
        f"✅ <b>{spec.name} API key saved!</b> ({latency_ms}ms · test answer: <code>{html.escape(detail)}</code>)"
    )
    await _render_ai_menu(message, ctx)


# ----------------------------------------------------------------------
# Model Selection (Presets, Live API Fetch, Custom Model ID)
# ----------------------------------------------------------------------


async def _show_model_picker(
    target: CallbackQuery,
    ctx: AppContext,
    state: FSMContext,
    *,
    provider: str,
    role: str,
    extra_models: list[str] | None = None,
) -> None:
    spec = PROVIDERS[provider]
    setting_key = "primary_model" if role == "primary" else "fallback_model"
    current = str(await ctx.db.get_setting(setting_key, spec.default_model))
    kb, model_ids = model_picker_kb(
        provider=provider,
        prefix="ai_m",
        active_model=current,
        extra_models=extra_models,
        back_cb="ai:menu",
        # OCR.space has no model catalogue to fetch. Offering the button would
        # guarantee an alert saying "No models found".
        include_live_fetch="chat" in spec.capabilities,
    )
    await state.update_data(
        ai_model_choices=model_ids,
        ai_model_provider=provider,
        ai_model_role=role,
    )
    role_title = "Primary" if role == "primary" else "Fallback"
    await safe_edit_text(
        target,
        f"🧠 <b>Select {role_title} Model ({spec.emoji} {spec.name})</b>\n\n"
        f"Current: <code>{html.escape(current)}</code>",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("ai_m:"))
async def cb_ai_model_action(
    callback: CallbackQuery, ctx: AppContext, state: FSMContext
) -> None:
    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    data = await state.get_data()
    provider = str(data.get("ai_model_provider", "groq"))
    role = str(data.get("ai_model_role", "primary"))

    if action == "idx":
        idx = int(parts[2])
        choices: list[str] = data.get("ai_model_choices") or []
        if idx < 0 or idx >= len(choices):
            await callback.answer("Please pick again", show_alert=True)
            return
        model_id = choices[idx]
        if role == "primary":
            await ctx.db.set_setting("primary_provider", provider)
            await ctx.db.set_setting("primary_model", model_id)
        else:
            await ctx.db.set_setting("fallback_provider", provider)
            await ctx.db.set_setting("fallback_model", model_id)
        await callback.answer(f"Set to {model_id}")
        await _render_ai_menu(callback, ctx)
        return

    if action == "live":
        await callback.answer("Fetching live models...")
        key = await ctx.db.get_provider_key(provider)
        if not key:
            await callback.answer("No API key saved for this provider.", show_alert=True)
            return
        try:
            models = await fetch_live_models(provider, key, ctx.ai.client)
        except Exception as exc:
            await callback.answer(f"Error: {exc}", show_alert=True)
            return
        if not models:
            await callback.answer("No models found", show_alert=True)
            return
        await _show_model_picker(
            callback, ctx, state, provider=provider, role=role, extra_models=models
        )
        return

    if action == "custom":
        await callback.answer()
        await state.set_state(DashboardStates.waiting_custom_model_update)
        await safe_edit_text(
            callback,
            f"✏️ Send the exact model ID for <b>{PROVIDERS[provider].name}</b> (or /cancel):",
        )


@router.message(NotACommand(), DashboardStates.waiting_custom_model_update)
async def msg_custom_model_update(
    message: Message, ctx: AppContext, state: FSMContext
) -> None:
    model_id = (message.text or "").strip()
    if not model_id:
        await message.answer("❌ Model ID cannot be empty.")
        return
    data = await state.get_data()
    provider = str(data.get("ai_model_provider", "groq"))
    role = str(data.get("ai_model_role", "primary"))
    if role == "primary":
        await ctx.db.set_setting("primary_provider", provider)
        await ctx.db.set_setting("primary_model", model_id)
    else:
        await ctx.db.set_setting("fallback_provider", provider)
        await ctx.db.set_setting("fallback_model", model_id)
    await state.clear()
    await message.answer(f"✅ Model updated to <code>{html.escape(model_id)}</code>")
    await _render_ai_menu(message, ctx)


# ----------------------------------------------------------------------
# Live Latency Benchmark across All Configured Providers
# ----------------------------------------------------------------------


@router.callback_query(F.data == "ai:speed")
async def cb_ai_speed(callback: CallbackQuery, ctx: AppContext) -> None:
    current = str(await ctx.db.get_setting("ai_speed_mode", "fast"))
    try:
        idx = SPEED_CYCLE.index(current)
    except ValueError:
        idx = -1
    new_mode = SPEED_CYCLE[(idx + 1) % len(SPEED_CYCLE)]
    await ctx.db.set_setting("ai_speed_mode", new_mode)
    await callback.answer(f"Response speed: {new_mode}")
    await _render_ai_menu(callback, ctx)


@router.callback_query(F.data == "ai:benchmark")
async def cb_ai_benchmark(callback: CallbackQuery, ctx: AppContext) -> None:
    await callback.answer("Running speed benchmark...")
    keys = await ctx.db.get_all_provider_keys()
    if not keys:
        await safe_edit_text(callback, "❌ No AI provider keys configured yet.")
        return

    await safe_edit_text(callback, "⚡ <b>Benchmarking configured AI providers...</b>")
    primary_p = str(await ctx.db.get_setting("primary_provider", "groq"))
    primary_m = str(
        await ctx.db.get_setting("primary_model", PROVIDERS[primary_p].default_model)
    )

    speed_mode = str(await ctx.db.get_setting("ai_speed_mode", "fast"))
    lines = [
        "⚡ <b>Provider Speed Benchmark</b>\n"
        f"<i>Prompt: 'What is the capital of France?' · mode: {speed_mode}</i>\n"
    ]
    async def _bench_one(slug: str, api_key: str):
        spec = PROVIDERS[slug]
        model = primary_m if slug == primary_p else spec.default_model
        ok, ms, detail = await ctx.ai.test_connection(slug, model, api_key)
        return spec, model, ok, ms, detail

    # The providers are independent; benchmark them together instead of
    # paying each round trip in turn. gather preserves the report order.
    bench_results = await asyncio.gather(
        *(_bench_one(slug, key) for slug, key in keys.items())
    )
    for spec, model, ok, ms, detail in bench_results:
        # A reader is benchmarked on reading, not on a trivia answer it cannot
        # give - so it is measured with an image and labelled with its latency,
        # never as "Answer:".
        is_reader = "chat" not in spec.capabilities
        if ok and is_reader:
            lines.append(
                f"✅ {spec.emoji} <b>{spec.name}</b> · "
                f"⏱ <b>{ms}ms</b> per image read "
                "<i>(reader only - cannot answer questions)</i>"
            )
        elif ok:
            lines.append(
                f"✅ {spec.emoji} <b>{spec.name}</b> (<code>{html.escape(model)}</code>)\n"
                f"    ⏱ <b>{ms}ms</b> · Answer: <code>{html.escape(detail)}</code>"
            )
        else:
            lines.append(
                f"❌ {spec.emoji} <b>{spec.name}</b> ({ms}ms): <code>{html.escape(detail[:90])}</code>"
            )

    fb_p = await ctx.db.get_setting("fallback_provider")
    fb_m = await ctx.db.get_setting("fallback_model")
    await safe_edit_text(
        callback,
        "\n".join(lines),
        reply_markup=ai_menu_kb(has_fallback=bool(fb_p and fb_m), speed_mode=speed_mode),
    )
