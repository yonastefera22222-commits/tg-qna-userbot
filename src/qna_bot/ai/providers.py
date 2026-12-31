"""Catalog of fast, free AI providers (Groq, Google Gemini, OpenRouter) and live model discovery."""

from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class ModelPreset:
    model_id: str
    label: str
    note: str
    #: True when the model accepts image input (needed to answer photo questions).
    supports_vision: bool = False


@dataclass(frozen=True)
class ProviderSpec:
    slug: str
    name: str
    emoji: str
    signup_url: str
    base_url: str
    default_model: str
    presets: tuple[ModelPreset, ...]
    #: The forms a key from this provider can begin with. Checked locally before
    #: an HTTP call so a truncated or mistyped paste is reported as such, instead
    #: of coming back as a bare 401 that looks identical to an invalid key.
    #:
    #: A *tuple*, not one string, because providers change their key format and
    #: an owner cannot be expected to know that. Google moved newly issued AI
    #: Studio keys from ``AIza...`` (Standard) to ``AQ.Ab...`` (Auth) in May 2026,
    #: and a single-prefix check then refused every valid key the owner could
    #: create - telling them to "copy it again from your provider's dashboard",
    #: which could never produce an ``AIza`` key again. An empty tuple means the
    #: provider issues plain tokens with no recognisable form.
    key_prefixes: tuple[str, ...] = ()

    #: What this provider can do. A dedicated OCR service reads text and cannot
    #: answer a trivia question, so it must not be offered as the model that
    #: answers one.
    capabilities: frozenset[str] = frozenset({"chat"})

    #: Shortest real key this provider issues. Only as long as it has to be:
    #: it exists to catch a truncated paste, which is what AI Studio's shortened
    #: list view invites.
    key_min_length: int = 16

    @property
    def key_prefix(self) -> str:
        """The first accepted form, or "" - kept for the single-form callers."""
        return self.key_prefixes[0] if self.key_prefixes else ""


PROVIDERS: dict[str, ProviderSpec] = {
    "groq": ProviderSpec(
        slug="groq",
        name="Groq",
        emoji="⚡",
        signup_url="https://console.groq.com/keys",
        base_url="https://api.groq.com/openai/v1",
        # Groq retired every Llama model from the free/developer tiers on
        # 2026-08-16 (llama-3.3-70b-versatile and llama-3.1-8b-instant are now
        # Enterprise-only), and shut down Llama 4 Scout and Qwen3 32B on
        # 2026-07-17. The free plan today is gpt-oss + Qwen3.8. The default
        # is the 20B: at Fast/low effort the 120B's accuracy edge barely
        # shows on short giveaway answers, while the 20B generates at
        # roughly double the speed. Owners who want the flagship pick it
        # in the model picker.
        default_model="openai/gpt-oss-20b",
        key_prefixes=("gsk_",),
        presets=(
            ModelPreset(
                "openai/gpt-oss-20b",
                "GPT-OSS 20B",
                "Fastest free model (~1000 tok/s) — ideal for speed giveaways (Recommended)",
            ),
            ModelPreset(
                "openai/gpt-oss-120b",
                "GPT-OSS 120B",
                "Groq's flagship free model — best accuracy, ~500 tok/s",
            ),
            ModelPreset(
                "qwen/qwen3.8-27b",
                "Qwen 3.8 27B",
                "Strong reasoning + reads images (only Groq model with vision)",
                supports_vision=True,
            ),
            ModelPreset(
                "openai/gpt-oss-safeguard-20b",
                "GPT-OSS Safeguard 20B",
                "Free preview; fallback if the others are rate-limited",
            ),
        ),
    ),
    "gemini": ProviderSpec(
        slug="gemini",
        name="Google Gemini",
        emoji="🧠",
        signup_url="https://aistudio.google.com/apikey",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        # Free-tier Flash / Flash-Lite IDs as of late 2026. 2.0 Flash was shut
        # down on 2026-06-01 and 2.5 access is restricted to older projects.
        default_model="gemini-3.5-flash-lite",
        # Two forms, both valid: the legacy Standard key and the Auth key every
        # new AI Studio key comes out as. Used only as a paste check, never as
        # authentication.
        key_prefixes=("AIza", "AQ."),
        # 39 for an AIza Standard key, 53 for an AQ. Auth key.
        key_min_length=39,
        presets=(
            ModelPreset(
                "gemini-3.5-flash-lite",
                "Gemini 3.5 Flash-Lite",
                "Highest free daily quota + ultra-fast + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "gemini-3.8-flash",
                "Gemini 3.8 Flash",
                "Newest Flash model, highest trivia accuracy + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "gemini-3.6-flash",
                "Gemini 3.6 Flash",
                "Stable Flash model on the free tier + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "gemini-3.1-flash-lite",
                "Gemini 3.1 Flash-Lite",
                "Lightweight & very quick responses + reads images",
                supports_vision=True,
            ),
        ),
    ),
    "openrouter": ProviderSpec(
        slug="openrouter",
        name="OpenRouter",
        emoji="🌐",
        signup_url="https://openrouter.ai/keys",
        base_url="https://openrouter.ai/api/v1",
        default_model="openrouter/free",
        key_prefixes=("sk-or-",),
        presets=(
            ModelPreset(
                "openrouter/free",
                "OpenRouter Auto Free",
                "Auto-routes to the best available free model",
            ),
            ModelPreset(
                "google/gemma-4-31b-it:free",
                "Gemma 4 31B (Free)",
                "High-accuracy general & multilingual trivia",
            ),
            ModelPreset(
                "google/gemma-4-26b-a4b-it:free",
                "Gemma 4 26B MoE (Free)",
                "Fast active-4B MoE on free tier",
            ),
            ModelPreset(
                "nvidia/nemotron-3.5-lightning:free",
                "Nemotron 3.5 Lightning (Free)",
                "Low-latency free model",
            ),
            ModelPreset(
                "openai/gpt-oss-20b:free",
                "GPT-OSS 20B (Free)",
                "Compact general Q&A model",
            ),
        ),
    ),
    "apinex": ProviderSpec(
        slug="apinex",
        name="APInex",
        emoji="🧩",
        signup_url="https://apinex.bond/keys",
        base_url="https://api.apinex.bond/v1",
        # A free-category DeepSeek route is the sensible default: fast and
        # cheap to probe. Free-category eligibility still follows APInex's
        # daily allowance / subscription rules for the account's key.
        default_model="free/deepseek-v4.1-flash",
        key_prefixes=("sk-apx",),
        capabilities=frozenset({"chat", "vision"}),
        presets=(
            ModelPreset(
                "free/deepseek-v4.1-flash",
                "DeepSeek V4.1 Flash (Free)",
                "Fast free-category workhorse (allowance rules apply)",
            ),
            ModelPreset(
                "free/glm-5.3-flash",
                "GLM-5.3 Flash (Free)",
                "Fast free-category model for short giveaway answers",
            ),
            ModelPreset(
                "free/gemini-3.8-flash",
                "Gemini 3.8 Flash (Free)",
                "Free-category Gemini + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "free/gpt-6-luna",
                "GPT-6 Luna (Free)",
                "Free-category GPT route + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "deepseek-v4-flash",
                "DeepSeek V4 Flash",
                "Paid wallet fallback ($0.05 / 1M at last check)",
            ),
        ),
    ),
    "mistral": ProviderSpec(
        slug="mistral",
        name="Mistral AI",
        emoji="🌪️",
        signup_url="https://console.mistral.ai/api-keys",
        base_url="https://api.mistral.ai/v1",
        # Small is the free tier's sensible default: ~1 request/second and
        # 2k tokens/minute is not enough room for the large models' preambles.
        default_model="mistral-small-latest",
        # Mistral keys are opaque 32-character tokens with no recognisable
        # form. Inventing a prefix here is exactly the mistake that made the
        # bot refuse a valid Gemini key, so this stays empty on purpose and the
        # HTTP probe is what decides.
        key_prefixes=(),
        capabilities=frozenset({"chat", "vision"}),
        presets=(
            ModelPreset(
                "mistral-small-latest",
                "Mistral Small (Latest)",
                "Fast free-tier workhorse + reads images",
                supports_vision=True,
            ),
            ModelPreset(
                "pixtral-12b-latest",
                "Pixtral 12B",
                "Purpose-built image reader + general Q&A",
                supports_vision=True,
            ),
            ModelPreset(
                "pixtral-large-latest",
                "Pixtral Large",
                "Highest-accuracy image reading",
                supports_vision=True,
            ),
            ModelPreset(
                "mistral-medium-latest",
                "Mistral Medium (Latest)",
                "Stronger reasoning, slower on the free tier",
                supports_vision=True,
            ),
        ),
    ),
    "ocrspace": ProviderSpec(
        slug="ocrspace",
        name="OCR.space",
        emoji="🔎",
        signup_url="https://ocr.space/ocrapi",
        base_url="https://api.ocr.space",
        # No model choice: one endpoint, one engine. The value is documentation,
        # so the dashboard shows something real.
        default_model="engine2",
        key_prefixes=(),
        # Reads pictures of text and nothing else. It has no way to answer a
        # question, so it must never be offered as the provider that does.
        capabilities=frozenset({"ocr"}),
        presets=(
            ModelPreset(
                "engine2",
                "Engine 2",
                "Fast, accurate screenshot reading (free: 25k/month)",
                supports_vision=True,
            ),
        ),
    ),
    "serpapi_lens": ProviderSpec(
        slug="serpapi_lens",
        name="SerpApi Google Lens",
        emoji="🎯",
        signup_url="https://serpapi.com/users/sign_up",
        base_url="https://serpapi.com",
        # No model choice: the Lens engine is the feature. The preset exists so
        # the dashboard has something real to show and probe. The free plan
        # includes 250 searches a month, counted only on successful searches.
        default_model="google-lens",
        key_prefixes=(),
        # SerpApi keys are long opaque tokens.
        key_min_length=16,
        capabilities=frozenset({"reverse_image"}),
        presets=(
            ModelPreset(
                "google-lens",
                "Google Lens",
                "Reverse-image matching for censored footballer photos (free tier)",
                supports_vision=True,
            ),
        ),
    ),
    "google_vision": ProviderSpec(
        slug="google_vision",
        name="Google Cloud Vision",
        emoji="🔍",
        signup_url="https://console.cloud.google.com/apis/credentials",
        base_url="https://vision.googleapis.com/v1",
        # No model choice either: Web Detection is the feature. The preset
        # exists so the dashboard has something real to show and probe.
        default_model="web-detection",
        key_prefixes=("AIza",),
        key_min_length=39,
        # Finds the same photograph elsewhere on the web. It cannot answer a
        # trivia question, so it must never be offered as a chat provider.
        capabilities=frozenset({"reverse_image"}),
        presets=(
            ModelPreset(
                "web-detection",
                "Web Detection",
                "Reverse-image matching for censored footballer photos",
                supports_vision=True,
            ),
        ),
    ),
    "bing_visual": ProviderSpec(
        slug="bing_visual",
        name="Bing Visual Search",
        emoji="🧭",
        signup_url="https://www.microsoft.com/en-us/bing/apis",
        base_url="https://api.bing.microsoft.com/v7.0/images",
        default_model="visualsearch",
        key_prefixes=(),
        # Azure subscription keys are opaque tokens; the HTTP probe decides.
        key_min_length=16,
        capabilities=frozenset({"reverse_image"}),
        presets=(
            ModelPreset(
                "visualsearch",
                "Visual Search",
                "Reverse-image insights and entity matching",
                supports_vision=True,
            ),
        ),
    ),
}


#: Models that providers have retired. Used to explain a ``model_not_found``
#: error as "our default moved on" instead of blaming the owner's API key.
RETIRED_MODELS: dict[str, dict[str, str]] = {
    "groq": {
        "llama-3.3-70b-versatile": "openai/gpt-oss-20b",
        "llama-3.1-8b-instant": "openai/gpt-oss-20b",
        "meta-llama/llama-4-scout-17b-16e-instruct": "openai/gpt-oss-120b",
        "qwen/qwen3-32b": "openai/gpt-oss-120b",
        "qwen/qwen3.6-27b": "qwen/qwen3.8-27b",
        "llama3-70b-8192": "openai/gpt-oss-120b",
        "llama3-8b-8192": "openai/gpt-oss-20b",
        "deepseek-r1-distill-llama-70b": "openai/gpt-oss-120b",
    },
    "gemini": {
        "gemini-2.0-flash": "gemini-3.5-flash-lite",
        "gemini-2.0-flash-lite": "gemini-3.1-flash-lite",
        "gemini-2.5-flash": "gemini-3.5-flash-lite",
        "gemini-2.5-pro": "gemini-3.8-flash",
    },
}


#: The model to use when an image must be read and the configured model
#: cannot see. Groq only serves vision through one model; Gemini Flash models
#: are all multimodal.
VISION_MODEL: dict[str, str] = {
    "groq": "qwen/qwen3.8-27b",
    "gemini": "gemini-3.5-flash-lite",
    "mistral": "pixtral-12b-latest",
    # free/gemini-3.8-flash is subscription-gated on APInex (allowFree=false
    # in the public catalog): a free-allowance key gets a billing error on
    # every photo question. free/gpt-6-luna is allowFree=true and reads
    # images, so it is the safe automatic fallback.
    "apinex": "free/gpt-6-luna",
}


def supports_vision(provider: str, model: str) -> bool:
    """True when this provider+model pair can accept an image input."""
    spec = PROVIDERS.get(provider)
    if spec is None:
        return False
    for preset in spec.presets:
        if preset.model_id == model and preset.supports_vision:
            return True
    # Custom/unknown model IDs: trust the provider-level known vision families.
    if provider == "gemini":
        lowered = model.lower()
        return "flash" in lowered or "gemma" in lowered or "pro" in lowered
    if provider == "groq":
        return "qwen3.8" in model.lower() or "vision" in model.lower()
    if provider == "openrouter":
        # OpenRouter varies by route; let the request try and fall back on error.
        return True
    if provider == "mistral":
        # Every model we list reads images; a custom ID gets the benefit of the
        # doubt rather than silently dropping the picture from the request.
        lowered = model.lower()
        return "pixtral" in lowered or "mistral" in lowered
    if provider == "apinex":
        # APInex is a gateway: vision follows the upstream family, not the
        # gateway. Gemini and Claude routes take images, as do the GPT
        # Luna/Sol/Astra routes; DeepSeek/GLM text routes do not.
        lowered = model.lower()
        if "gemini" in lowered or "claude" in lowered:
            return True
        return "gpt-" in lowered and any(
            tag in lowered for tag in ("luna", "sol", "astra")
        )
    return False


def vision_model_for(provider: str, model: str) -> str | None:
    """Pick a vision-capable model for this provider, preferring the current one."""
    if supports_vision(provider, model):
        return model
    return VISION_MODEL.get(provider)


#: Reasoning-capable models grouped by the effort vocabulary they accept.
#: Groq rejects any value outside a model's documented set with a 400, so the
#: two families cannot share one setting:
#:   * gpt-oss  -> low | medium | high   (defaults to MEDIUM, i.e. slow)
#:   * Qwen 3.8 -> none | low | medium | high
#: Leaving this unset is the single biggest source of "sometimes it lags": the
#: default is medium, so the model thinks before answering every giveaway.
GROQ_GRADED_EFFORT_MODELS = ("openai/gpt-oss",)
GROQ_QWEN_EFFORT_MODELS = ("qwen/qwen3",)

#: OpenRouter routes that think at their default depth unless told otherwise.
#: Their free tier is mostly reasoning models (R1, QwQ, o-series, GPT-5), and
#: OpenRouter accepts a reasoning effort on exactly these families. Sending
#: it also buys the engine's reasoning headroom; non-reasoning routes get no
#: parameter at all, as before.
OPENROUTER_REASONING_MODELS = (
    "deepseek-r1",
    "qwq",
    "gpt-5",
    "/o1",
    "/o3",
    "/o4",
    "o1-",
    "o3-",
    "o4-",
)


def reasoning_effort_for(provider: str, model: str, effort: str) -> str | None:
    """Map a generic speed/smart effort onto what this model actually accepts.

    Returns ``None`` when the model is not a reasoning model, so callers omit
    the parameter entirely instead of sending one that would 400.
    """
    lowered = (model or "").lower()

    if provider == "groq":
        if any(tag in lowered for tag in GROQ_GRADED_EFFORT_MODELS):
            # gpt-oss 400s on "none"; "low" is the fastest value it accepts.
            return {"fast": "low", "balanced": "medium"}.get(effort, "high")
        if any(tag in lowered for tag in GROQ_QWEN_EFFORT_MODELS):
            return "none" if effort == "fast" else ("low" if effort == "balanced" else "high")
        return None

    if provider == "gemini":
        # Gemini 3.x thinks dynamically at its default level. Which level is
        # *legal* varies by model, and an unsupported value is a hard 400:
        #   * gemini-3.8-flash      -> "minimal" is NOT supported (error)
        #   * gemini-3.6-flash      -> "minimal" supported
        #   * *-flash-lite          -> "minimal" is the default
        #   * gemma / pro           -> no useful "faster" setting
        # "low" is accepted everywhere in the Flash family, so it is the safe
        # fallback for any model we do not recognise.
        if "gemma" in lowered or "pro" in lowered or "thinking" in lowered:
            return None
        if "flash" not in lowered:
            return None
        if effort == "smart":
            return None  # leave the model's own default alone
        if "3.8" in lowered:
            return "low"  # "minimal" would be rejected outright
        if "flash-lite" in lowered or "3.6" in lowered:
            return "minimal" if effort == "fast" else "low"
        return "low"

    if provider == "apinex":
        # APInex is a gateway whose chat routes are thinking models almost
        # to a one (DeepSeek V4, GLM 5.3, GPT-6, Gemini 3.8, Claude), and its
        # docs sanction exactly the low|medium|high vocabulary. Leaving this
        # unset ran each model's default-depth thinking on every giveaway:
        # reasoning tokens count against max_tokens, so the 48-token
        # giveaway ceiling was spent entirely inside reasoning_content and
        # the reply came back empty. The engine's speed fallback drops the
        # parameter again if a particular route rejects it by name.
        return {"fast": "low", "balanced": "medium"}.get(effort, "high")

    if provider == "openrouter":
        if any(tag in lowered for tag in OPENROUTER_REASONING_MODELS):
            return {"fast": "low", "balanced": "medium"}.get(effort, "high")
        return None

    return None


#: How a provider request should be shaped for lowest latency.
SPEED_MODES = ("fast", "balanced", "smart")
DEFAULT_SPEED_MODE = "fast"


def retired_model_replacement(provider: str, model: str) -> str | None:
    """Return the live replacement for a retired model ID, if we know it."""
    return RETIRED_MODELS.get(provider, {}).get(model)


def chat_provider_keys(keys: dict[str, str]) -> dict[str, str]:
    """The subset of saved keys that belongs to a provider that can answer.

    The health screen and the setup gate ask "is AI configured?" - a saved
    OCR.space key answers a different question, so counting it would report a
    bot that cannot reply as ready.
    """
    return {slug: key for slug, key in keys.items() if slug in PROVIDERS and "chat" in PROVIDERS[slug].capabilities}


def chat_providers() -> list[ProviderSpec]:
    """The providers that can answer a question, in selection order.

    OCR.space is a *reader*: it returns text and never an answer, so it is
    excluded from every place that appoints a provider to reply.
    """
    return [spec for spec in PROVIDERS.values() if "chat" in spec.capabilities]


def get_provider_spec(slug: str) -> ProviderSpec:
    if slug not in PROVIDERS:
        raise ValueError(f"Unknown provider: {slug}")
    return PROVIDERS[slug]


async def fetch_live_models(
    provider: str, api_key: str, client: httpx.AsyncClient, limit: int = 12
) -> list[str]:
    """Query the provider's live model catalog so users never get stuck on stale model IDs."""
    spec = get_provider_spec(provider)

    if provider == "groq":
        resp = await client.get(
            f"{spec.base_url}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        skip_terms = ("whisper", "tts", "orpheus", "guard", "safeguard", "embed")
        models = [
            m["id"]
            for m in data
            if isinstance(m.get("id"), str)
            and not any(t in m["id"].lower() for t in skip_terms)
        ]
        models.sort()
        return models[:limit]

    if provider == "gemini":
        resp = await client.get(
            f"{spec.base_url}/models",
            params={"key": api_key, "pageSize": 100},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json().get("models", [])
        models = []
        for m in data:
            methods = m.get("supportedGenerationMethods", [])
            name = str(m.get("name", ""))
            if "generateContent" not in methods:
                continue
            model_id = name.removeprefix("models/")
            lower = model_id.lower()
            if ("flash" in lower or "gemma" in lower) and "tts" not in lower and "image" not in lower:
                models.append(model_id)
        models.sort(reverse=True)
        return models[:limit]

    if provider == "openrouter":
        resp = await client.get(
            f"{spec.base_url}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        models = [
            m["id"]
            for m in data
            if isinstance(m.get("id"), str) and m["id"].endswith(":free")
        ]
        models.sort()
        return ["openrouter/free", *models[: max(0, limit - 1)]]

    if provider == "apinex":
        resp = await client.get(
            f"{spec.base_url}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        entries = payload.get("data") or payload.get("models") or []
        # APInex is one gateway for chat, decisions, media and tool
        # endpoints. The picker must only offer ids that can answer through
        # /chat/completions, so non-chat families are filtered by id here.
        skip_terms = (
            "embed",
            "image",
            "video",
            "audio",
            "tts",
            "stt",
            "speech",
            "transcri",
            "translate",
            "drex",
            "jev",
            "decision",
        )
        models: list[str] = []
        for entry in entries:
            model_id = entry if isinstance(entry, str) else entry.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            if any(term in model_id.lower() for term in skip_terms):
                continue
            models.append(model_id)

        # Default first, then free-category routes, then paid routes. The
        # dashboard picker only shows a pageful, and a giveaway bot should
        # spend the daily free allowance before anyone's wallet balance.
        ordered: list[str] = []
        seen: set[str] = set()
        candidates = [
            spec.default_model,
            *sorted(m for m in models if m.startswith("free/")),
            *sorted(m for m in models if not m.startswith("free/")),
        ]
        for model_id in candidates:
            if model_id in models and model_id not in seen:
                ordered.append(model_id)
                seen.add(model_id)
        return ordered[:limit]

    return []
