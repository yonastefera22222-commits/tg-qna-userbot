"""High-speed multi-provider AI engine with HTTP/2 pooling, single-shot Q&A, and auto-fallback."""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

from .forex import group_guidance as forex_group_guidance
from .forex import is_refusal
from .forex_math import solve_forex_math
from .language import ANSWER_IN_LANGUAGE_INSTRUCTION, detect_language, prompt_guidance
from .market import (
    MarketFeed,
    MarketSnapshot,
    asks_for_mechanics,
    asks_for_quote,
    parse_period_query,
)
from .math_solver import try_solve_math
from .ocr_space import OCR_SPACE_URL, ocr_space_read
from .providers import (
    DEFAULT_SPEED_MODE,
    PROVIDERS,
    get_provider_spec,
    reasoning_effort_for,
    retired_model_replacement,
    vision_model_for,
)
from .reverse_image import (
    ReverseImageResult,
    _proper_name_candidates,
    is_plausible_player_name,
    normalise_person_name,
    probe_reverse_image,
    reverse_image_search,
)
from .text_cleanup import (
    collapse_emoji_runs,
    is_photo_caption_stub,
    looks_like_question,
    refers_to_an_image,
    strip_emoji,
    strip_leading_emoji,
)
from .vision import TranscriptCache, image_key, prepare_image

#: A 1x1 white PNG. Used to test an OCR key when Pillow is unavailable: the
#: request has to carry a real image, and any image proves the key.
_MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


logger = logging.getLogger(__name__)

SKIP_TOKEN = "SKIP"

#: Captions that ask for the person in a photo, narrowed to football contexts
#: so an ordinary "who wrote X?" trivia question with a decorative picture does
#: not spend a reverse-search call. Amharic equivalents are included because a
#: bare "ማን" ("who") over a photo is the same host gesture.
_PLAYER_ID_REQUEST_RE = re.compile(
    r"\b(?:who\s+(?:is|was)\s+(?:this|that|the\s+(?:player|footballer|person|man|guy))|"
    r"identify|recognise|recognize|player|footballer|soccer\s+player|football\s+player|"
    r"goalkeeper|striker|midfielder|defender|winger|full-?back)\b|"
    r"\bname\s+(?:this|the\s+(?:player|footballer|person|man|guy)|him|her)\b|"
    r"\bguess\s+(?:this|the\s+(?:player|footballer|person)|who)\b|"
    r"ማን|ስሙ",
    re.IGNORECASE,
)
_PLAYER_ID_CENSOR_RE = re.compile(
    r"\b(?:censor(?:ed|ing)?|obscured|hidden\s+face|face\s+hidden|blurred\s+face|"
    r"blacked[-\s]*out|face\s+covered)\b",
    re.IGNORECASE,
)
_PLAYER_CONTEXT_RE = re.compile(
    r"\b(?:football|soccer|player|footballer|premier\s+league|champions\s+league|europa\s+league|world\s+cup|"
    r"goalkeeper|striker|midfielder|defender|winger|full-?back|captain|club|stadium)\b|"
    r"\b(?:arsenal|liverpool|chelsea|manchester|barcelona|madrid|juventus|bayern|dortmund|"
    r"paris\s+saint[-\s]germain)\b",
    re.IGNORECASE,
)

#: The specialist prompt for a censored footballer photo. It is deliberately
#: not the general answer prompt: the general rules say not to guess identities
#: from hidden faces, which is exactly the refusal this feature exists to
#: avoid - but only for well-known professional footballers, and only from
#: non-face evidence plus reverse-image leads.
_PLAYER_ID_SYSTEM_PROMPT = (
    "Identify only a well-known professional association football player in the "
    "attached photo. The player's face may be deliberately obscured with "
    "scribbles, blur, a crop, or black marks; do not refuse merely because the "
    "face is hidden. Even when every pixel of the face is hidden or redrawn, "
    "the visible head outline, ears, neck, jaw shape and any uncovered skin "
    "are still recognition evidence: match them against the well-known "
    "footballers you know. Use all visible evidence together: kit colours and "
    "crest, shirt number, body build, hairstyle, tattoos, boots, pose, stadium "
    "and match context, plus any reverse-image candidates supplied in the user "
    "prompt. Return exactly one bare player name and nothing else if confident. "
    "Return SKIP if the person is not clearly a professional footballer, if "
    "several people could match, if the evidence is weak, or if the person "
    "might be a private individual. Never identify general celebrities or "
    "private people. Do not explain."
)

#: Reasoning models bill their "thinking" against the completion budget. A
#: giveaway answer is capped at 48 tokens, which leaves nothing for the model to
#: reason; the censored-player verification below gets a larger budget so a
#: thinking model can still finish, and may answer in a sentence.
#: think with, so answers came back empty and the bot looked like it had stalled.
#: Give the thought process room without letting the visible answer grow.
REASONING_HEADROOM_TOKENS = 256

#: APInex routes sometimes ignore effort scaling (GLM thinking is documented
#: "always on"), so a default-depth trace on a trivia question can exceed
#: the shared 256 headroom, truncate, and force a second full generation on
#: retry — the slowest path there is. The ceiling costs nothing when the
#: model stops early (billing is per generated token, and the free-route
#: reservation on a few hundred extra tokens is negligible against the
#: daily allowance), so APINex first attempts get roomier: 48 + 512 absorbs
#: essentially any one-line thinking trace in a single generation.
APINEX_REASONING_HEADROOM_TOKENS = 512

#: Ethiopic script tokenizes at roughly one token per character, against about
#: four characters per token for Latin. The same 48-token giveaway budget that
#: fits a one-word English answer can therefore cut an Amharic sentence off
#: mid-word. Amharic rewards the extra room; the prompt still asks for a bare
#: answer, so the visible reply does not grow.
AMHARIC_TOKEN_HEADROOM = 64


class _TruncatedAnswerError(RuntimeError):
    """The provider stopped at its token ceiling, so the text is a fragment."""

#: How long a pooled TLS connection survives an idle spell. httpx defaults to
#: 5s, which is shorter than the gap between giveaway questions, so the next
#: message after every pause paid a fresh handshake.
KEEPALIVE_EXPIRY_SECONDS = 120.0
_GRADED_EFFORTS = ("low", "medium", "high")

#: Provider error bodies that mean "this model ID is gone", never "bad key".
_MODEL_GONE_MARKERS = (
    "model_not_found",
    "does not exist",
    "no longer supported",
    "decommissioned",
    "model_decommissioned",
    "not found",
    "unsupported model",
)


def _user_content(prompt: str, image: bytes | None, mime: str) -> object:
    """Build an OpenAI-style ``content`` value (string or multimodal parts)."""
    if not image:
        return prompt
    import base64

    encoded = base64.b64encode(image).decode("ascii")
    # Image before text. The task is "read this picture", so the picture is the
    # subject rather than an attachment to a paragraph; every measured report of
    # this task puts it first, and the ordering costs nothing to get right.
    return [
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        {"type": "text", "text": prompt},
    ]


def _gemini_parts(prompt: str, image: bytes | None, mime: str) -> list[dict]:
    """Build Gemini ``parts``, adding inline image data when present."""
    parts: list[dict] = []
    if image:
        import base64

        parts.append(
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(image).decode("ascii")}}
        )
    parts.append({"text": prompt})
    return parts


def _message_text(message: dict) -> str:
    """Flatten an OpenAI-style message's content into plain text.

    Most gateways answer with a string, but aggregators fronting several
    upstreams sometimes return content parts (``[{"type": "text", ...}]``).
    ``str()`` on that list was posted to the group verbatim — a Python repr
    where the answer should be.
    """
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content or "")


#: Error bodies that mean our *speed* parameters were rejected, not the request.
_SPEED_REJECTION_MARKERS = (
    "reasoning_effort",
    "reasoning",
    "thinking_level",
    "thinkingconfig",
    "thinkingconfig.thinkinglevel",
)

#: Parameter names a gateway may refuse by name. Reasoning routes behind
#: aggregators (APInex's GPT routes pass through to OpenAI) reject a custom
#: ``temperature`` and the deprecated ``max_tokens`` outright — hard 400s
#: that used to cost the whole answer.
_PARAM_REJECTION_MARKERS = ("temperature", "max_tokens", "max_completion_tokens")


def _is_speed_rejection(detail: str) -> bool:
    """True when the API refused because of the reasoning/thinking parameter.

    Model families disagree on the vocabulary ("minimal" vs "low", "none" vs
    "low"), and an unsupported value is a hard 400. That must cost one retry,
    never the answer.
    """
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _SPEED_REJECTION_MARKERS)


def _is_model_not_found(detail: str) -> bool:
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _MODEL_GONE_MARKERS)


def _raise_for_status(resp: httpx.Response) -> None:
    """Raise for status with the provider's own error text attached.

    httpx's errors name only the status and URL — the gateway's actual
    reason ({"error": {"message": ...}}) was swallowed, so a rejected
    request read as a bare "402 Client Error" in the logs and the owner
    had nothing actionable to look at.
    """
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")


async def _apinex_json(client: httpx.AsyncClient, url: str, headers: dict) -> dict | None:
    """Best-effort JSON GET for the APINex account endpoints; None on any failure."""
    try:
        resp = await client.get(url, headers=headers, timeout=10.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - diagnostics must never fail the probe
        return None


def _apinex_account_lines(balance: dict | None, subscription: dict | None) -> list[str]:
    """One-screen account state from APINex's /balance + /subscription."""
    lines: list[str] = []
    if balance:
        amount = balance.get("balance_usd")
        if isinstance(amount, (int, float)):
            lines.append(f"Wallet balance: ${amount:.2f}")
        rpm = balance.get("rpm")
        if isinstance(rpm, (int, float)):
            lines.append(f"Limit: {int(rpm)} requests/min")
    if subscription:
        if subscription.get("allowed") is False:
            lines.append(
                "⚠️ APInex is refusing free-model requests right now (allowance "
                "exhausted or no active plan) — top up the wallet or wait for "
                "the 00:00 UTC reset."
            )
        elif subscription.get("mode") == "subscription":
            label = subscription.get("plan_label") or subscription.get("plan") or "subscription"
            expires = subscription.get("expires_at_utc")
            lines.append(f"Plan: {label}" + (f" until {expires}" if expires else ""))
        else:
            remaining = subscription.get("tokens_remaining")
            if isinstance(remaining, (int, float)):
                line = f"Free allowance left today: {int(remaining):,} tokens"
                resets = subscription.get("resets_at_utc")
                if resets:
                    line += f" (resets {resets})"
                lines.append(line)
    return lines


_SYSTEM_PROMPTS: dict[str, str] = {
    "giveaway": (
        "You are an ultra-fast Telegram Q&A giveaway solver. "
        "Decide whether the user's message is a question, trivia prompt, riddle, math problem, "
        "unscramble challenge, fill-in-the-blank, or quiz prompt.\n"
        "- If it is NOT a question/quiz/prompt to answer (e.g., casual chat, greeting, reaction, "
        "announcement, winner shoutout, spam, or statement), reply with ONLY the exact word: SKIP\n"
        "- If it IS a question or quiz prompt, reply with ONLY the exact, direct, factual answer.\n"
        "- NO preamble ('The answer is...'), NO explanation, NO markdown, NO quotes, NO trailing period.\n"
        "- For multiple choice, give the exact answer text (or letter if only letters are asked).\n"
        "- Be 100% accurate and as short as possible."
    ),
    "short": (
        "You are a fast, accurate Telegram group assistant. "
        "Decide whether the message contains a genuine question, trivia prompt, or problem to solve.\n"
        "- If it is NOT a question or problem to answer, reply with ONLY the exact word: SKIP\n"
        "- If it IS a question, reply with a concise, accurate answer in 1 short sentence. "
        "No filler greetings or disclaimers."
    ),
    "detailed": (
        "You are a helpful, accurate Telegram group assistant. "
        "Decide whether the message asks a genuine question or requests an answer.\n"
        "- If it is NOT a question or request for information, reply with ONLY the exact word: SKIP\n"
        "- If it IS a question, provide a clear, accurate, concise answer (2-4 sentences max)."
    ),
}

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

#: Amharic answer labels: "መልስ፦" / "መልሱ፦" / "መልስ -" (answer:) at the start.
#:
#: The leading ``\\**`` matters: an Amharic answer formatted as ``**መልሱ፦ 85**``
#: used to keep its label, because the plain pattern could not match past the
#: bold markers, and the group was posted "መልሱ፦ 85" instead of "85".
_AMHARIC_ANSWER_PREFIX_RE = re.compile(
    r"^[*_`~\s]*(?:መልሱ|መልስ|መልስህ)\s*[:፦\-–]?\s*[*_`~\s]*"
)
#: "Answer: 85", "The answer is 85", and the decorated forms models produce -
#: "**Answer:** 85", "**Answer**: 85", "Answer — 85". Vision models are the worst
#: offenders because they mirror the bold they see in the picture, and the
#: cleanup used to hand the group a literal "Answer:** 85".
_ANSWER_PREFIX_RE = re.compile(
    r"^[*_`~\s]*"
    # "answer" / "the answer" / "answers", optionally followed by "is". The
    # negative lookahead refuses a sentence that merely *starts* with the word:
    # "Answer is not possible" and "An answer cannot be determined" are answers,
    # not labels, and stripping them would post an empty message.
    r"(?:(?:the\s+)?answers?\b(?:\s+is\b)?"
    r"(?![^:*_~`\-–—]*\b(?:is|was|will|would|cannot|can't|not)\b))"
    r"[*_`~\s]*"
    # The separator may be wrapped in the model's own bold: "**Answer**: 85".
    r"(?:[:\-–—][*_`~\s]*)?",
    re.IGNORECASE,
)


#: A line that is only an answer label, with nothing after it: "**Answer:**",
#: "መልሱ፦". Vision models split the label and the figure across lines often enough
#: that treating the label as the answer is a real failure, not a theoretical one.
_ANSWER_LABEL_ONLY_RE = re.compile(
    r"^[*_`~\s]*(?:(?:the\s+)?answers?|መልሱ|መልስ|መልስህ)\s*[:፦\-–—]?[*_`~\s]*$",
    re.IGNORECASE,
)


@dataclass
class AnswerResult:
    answered: bool
    answer: str | None
    provider: str
    model: str
    latency_ms: int
    used_fallback: bool = False
    error: str | None = None
    #: "am" when the question was Amharic, "en" otherwise. Drives /diag output.
    language: str = "en"


@dataclass
class _PlayerCandidate:
    """One reverse-search name lead, scored across every source that named it."""

    name: str
    score: float = 0.0
    sources: set[str] = field(default_factory=set)
    priority: int = 99


class AIEngine:
    """Manages persistent HTTP/2 clients and fast single-shot Q&A across Groq, Gemini, OpenRouter."""

    #: Settings the market feed needs to reach Exness. Read per answer, so a
    #: key saved from the dashboard works without a restart. The private key is
    #: the sensitive one; the rest identify the account and its host.
    MARKET_SETTING_KEYS = (
        "exness_api_key",
        "exness_private_key",
        "exness_account_id",
        "exness_gateway_url",
    )

    def __init__(self, market_feed: MarketFeed | None = None) -> None:
        self._client: httpx.AsyncClient | None = None
        # Serves live prices to Forex groups. Injectable so tests never touch
        # the network.
        self.market_feed = market_feed or MarketFeed()
        #: The week-extreme cache. Set at startup by
        #: :meth:`attach_market_cache`; ``None`` means "no precomputed answers
        #: available", and every question then takes the ordinary fetch path.
        self.market_cache: object | None = None
        #: What each recently-seen picture said. A reposted giveaway card reads
        #: the same way every time, so the second sight of it is free.
        self._transcripts = TranscriptCache()
        #: Positive censored-player identifications by prepared-image key. A
        #: reverse search is the most expensive call the bot makes, so the
        #: same reposted photo must not buy it twice. Negative results are
        #: deliberately not cached: a miss may be a bad lead, not a verdict.
        self._player_names: dict[str, tuple[str, str, str]] = {}

    def attach_market_cache(self, db: object) -> None:
        """Give the feed the database its week extremes are precomputed into.

        Separate from :meth:`attach_market_settings` because they answer
        different questions: the settings decide *whether* the bot may quote
        prices, the cache decides whether quoting them needs a network round
        trip. A bot can legitimately have one and not the other.
        """
        self.market_cache = db

    def attach_market_settings(self, loader) -> None:
        """Point the market feed at the database the owner saves keys into.

        Called once at startup. ``loader`` is an awaitable returning the four
        Exness settings, so the feed always signs with the *current* key rather
        than one captured when the process booted.
        """
        self.market_feed._settings_loader = loader  # noqa: SLF001 - wiring, not poking
        self._settings_loader = loader

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                http2=True,
                timeout=httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=5.0),
                limits=httpx.Limits(
                    max_connections=30,
                    max_keepalive_connections=15,
                    # Giveaway questions arrive in bursts separated by quiet
                    # spells. The default 5s expiry dropped the pooled TLS
                    # connection after every pause, so the next question paid a
                    # fresh handshake - the "sometimes it lags" report.
                    keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS,
                ),
            )
        asyncio.create_task(self._prewarm_connections())

    async def _prewarm_connections(self) -> None:
        """Open one pooled connection per provider host at startup.

        The first question after a boot otherwise pays a TLS + HTTP/2
        handshake on top of generation. These GETs are unauthenticated and
        expected to 4xx — the point is the connection, which then sits in
        the keepalive pool. Best-effort: every failure is silent.
        """
        if self._client is None:
            return

        async def _warm(spec) -> None:
            try:
                await self._client.get(f"{spec.base_url}/models", timeout=3.0)
            except Exception:  # noqa: BLE001 - warming is best-effort only
                return

        # Concurrently: warming one slow host must not postpone the others,
        # because the first question after boot may need any of them.
        await asyncio.gather(
            *(
                _warm(spec)
                for spec in PROVIDERS.values()
                if "chat" in spec.capabilities
            )
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        await self.market_feed.close()

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("AIEngine is not started. Call await engine.start() first.")
        return self._client

    async def answer_question(
        self,
        *,
        text: str,
        forex_group: bool = False,
        live_data: bool = True,
        answer_style: str,
        primary_provider: str,
        primary_model: str,
        provider_keys: dict[str, str],
        fallback_provider: str | None = None,
        fallback_model: str | None = None,
        local_math_enabled: bool = True,
        player_identification_enabled: bool = False,
        context_lines: list[str] | None = None,
        temperature: float = 0.1,
        max_tokens: int = 120,
        image: bytes | None = None,
        image_mime: str = "image/jpeg",
        speed_mode: str = DEFAULT_SPEED_MODE,
    ) -> AnswerResult:
        t0 = time.perf_counter()

        # A photo can carry the question in more than one place, and the
        # question the shortcuts below need is always the same one: what words
        # is this answer about? Resolving that once, up front, keeps every
        # shortcut usable instead of gating each on `not image` and quietly
        # discarding the accurate answer whenever a picture was attached.
        #
        #   caption that IS a question -> use it; no extra call
        #   no caption, or a stub     -> transcribe the picture once
        #   long caption, no question -> transcribe, keep it only if it yields
        #                                something the caption did not
        #   nothing readable anywhere -> a vision answer, as before
        attempts = self._provider_attempts(
            primary_provider=primary_provider,
            primary_model=primary_model,
            provider_keys=provider_keys,
            fallback_provider=fallback_provider,
            fallback_model=fallback_model,
        )

        asked = (text or "").strip()
        caption_text = asked
        # Prepare the picture once, here, rather than at each of the several
        # places it could be sent. A capture is shrunk to a legible size before
        # anything encodes it, and every later call reuses those bytes - so the
        # transcription and any model answer upload the same smaller image
        # instead of the original phone-sized one.
        if image:
            prepared = await asyncio.to_thread(prepare_image, image, mime=image_mime)
            image = prepared.data
            image_mime = prepared.mime
        #: True when `asked` is what the picture itself says, rather than a
        #: caption that the picture might contradict. That distinction decides
        #: which shortcuts are trustworthy - see below.
        asked_from_image = False
        if image and is_photo_caption_stub(asked):
            # Either there is no caption, or the caption is the "answer below" /
            # "🔥🔥" wrapper a Telegram post needs around its media. In both cases
            # the actual question is printed on the picture, so read it rather
            # than answering the wrapper.
            transcribed = await self._transcribe_image(
                attempts=attempts,
                image=image,
                image_mime=image_mime,
                ocr_api_key=provider_keys.get("ocrspace"),
            )
            if transcribed:
                asked = transcribed
                asked_from_image = True
        elif image and not self._has_answerable_text(asked):
            # A long caption is not necessarily a better caption: an announcement
            # wrapping a poster ("follow us for more daily questions, rules
            # below, winner announced tomorrow") can be longer than the stub
            # ceiling and still contain no question at all. Rather than guess
            # from length alone, read the picture too and use it when it yields
            # something the caption did not.
            transcribed = await self._transcribe_image(
                attempts=attempts,
                image=image,
                image_mime=image_mime,
                ocr_api_key=provider_keys.get("ocrspace"),
            )
            if transcribed and self._has_answerable_text(transcribed):
                asked = transcribed
                asked_from_image = True

        # A caption is only *the* question when nothing else could contradict it.
        # With a picture attached and a caption too, the two can disagree: a
        # caption reading "47 * 83" under an image reading "2 + 2 = ?" would be
        # answered 3901, posted instantly and confidently, and be wrong. Local
        # arithmetic is therefore trusted for a caption only when there is no
        # image, or when the text IS the image's own words (transcribed above).
        # Market-history questions are exempt: an OHLC high is a fact about the
        # market, so it cannot be contradicted by what the picture happens to
        # show, and the instrument must be named in the text anyway.
        trust_arithmetic = local_math_enabled and bool(asked) and (
            not image or asked_from_image
        )

        # 1. Sub-millisecond local math fast-path for giveaway arithmetic.
        #    Runs on the caption, or on what the picture says when there is no
        #    caption: "34% of 250" printed on a poster is the same arithmetic as
        #    "34% of 250" typed, and answering it locally beats a model call.
        if trust_arithmetic:
            # numeral_style="auto" answers ፵፫ questions with ፺፭ instead of 95.
            math_answer = try_solve_math(asked)
            if math_answer is not None:
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return AnswerResult(
                    answered=True,
                    answer=math_answer,
                    provider="local_math",
                    model="ast-instant",
                    latency_ms=elapsed_ms,
                    language=detect_language(asked),
                )

        # 1a. Forex arithmetic - pip value, pip distance, position size, risk %.
        #     Runs after the plain math solver so "15% of 240" keeps its existing
        #     path, and before any AI call: these are exact formulas and a
        #     giveaway cannot absorb a 500ms guess.
        if forex_group and trust_arithmetic:
            fx_answer = solve_forex_math(asked)
            if fx_answer is not None:
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return AnswerResult(
                    answered=True,
                    answer=fx_answer,
                    provider="local_math",
                    model="forex-formula",
                    latency_ms=elapsed_ms,
                    language=detect_language(asked),
                )

        # 1b. Period questions ("highest BTC price last week") are arithmetic
        #     over a real OHLC series, so they are computed here and returned
        #     without an AI call at all - the same reasoning as the math solver.
        #     A model asked to eyeball a series will eventually pick the wrong
        #     bar, and this answer has to be exact to be worth posting.
        #
        #     An image cannot make a calendar week less exact, so a photo takes
        #     this path too: on its caption, or on the transcription when the
        #     question was printed on the picture itself.
        if forex_group and live_data and asked:
            period = parse_period_query(asked)
            if period is not None and period.instrument:
                computed = await self.market_feed.period_answer(
                    period, db=self.market_cache
                )
                if computed is not None:
                    elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                    return AnswerResult(
                        answered=True,
                        answer=computed.formatted(),
                        provider="local_market",
                        model="ohlc-history",
                        latency_ms=elapsed_ms,
                        language=detect_language(asked),
                    )

        # 1c. A plain price question ("USOIL price?", "US Tech 100 now?") is
        #     answered from one Exness read and returned with no model call.
        #     This is the same bargain the local math path makes: the bot
        #     already holds the exact number, so a model can only add latency
        #     and a chance to mistype it. Verified against the feed's own
        #     "live" flag, so a shut market still says so instead of quoting
        #     Friday's close as current.
        if forex_group and live_data and asked and not image:
            if asks_for_quote(asked) and not asks_for_mechanics(asked):
                quote_answer = await self.market_feed.live_quote_answer(asked)
                if quote_answer is not None:
                    elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                    return AnswerResult(
                        answered=True,
                        answer=quote_answer,
                        provider="local_market",
                        model="exness-quote",
                        latency_ms=elapsed_ms,
                        language=detect_language(asked),
                    )

        # 1d. A censored footballer photo ("who is this player?" or a photo-only
        #     post in a group that enabled player identification). This runs
        #     after transcription and the local shortcuts above, so a chart
        #     poster whose printed question was read out is never hijacked by
        #     the player path, and arithmetic keeps its instant answer. A miss
        #     here is not a SKIP: it falls through to the ordinary vision
        #     answer below, exactly as before the feature existed.
        player_name_only = False
        if (
            player_identification_enabled
            and image
            and self._wants_player_identification(caption_text, asked)
        ):
            # If identification misses and the ordinary vision answer below
            # takes over, its answer is still reduced to the bare name:
            # this feature only ever posts a name, never a sentence about one.
            player_name_only = True
            player_result = await self._identify_censored_player(
                attempts=attempts,
                provider_keys=provider_keys,
                image=image,
                image_mime=image_mime,
                caption=caption_text,
                asked=asked,
                t0=t0,
            )
            if player_result is not None:
                return player_result
        elif image and not player_identification_enabled:
            # A player photo in a group where the feature is switched off
            # used to vanish with no trace in the console logs (the skip
            # trail is dashboard-only), which read exactly like a dead bot.
            # Say so out loud when the caption explicitly asks for a player.
            combined = f"{caption_text}\n{asked}"
            if _PLAYER_ID_REQUEST_RE.search(combined) or _PLAYER_ID_CENSOR_RE.search(combined):
                logger.warning(
                    "Censored-player identification is OFF for this group, so "
                    "this player photo was not reverse-searched. Enable "
                    "'Identify Censored Players' in this group's settings "
                    "(or use Channel Q&A mode, where it is on) to use it."
                )

        # Everything past this point may call out to a model, so nothing that
        # could be computed has been left behind. `text` is what the prompt will
        # describe: the caption, or the transcribed question, or - for a purely
        # decorative image - nothing at all.
        text = asked

        if image:
            # A photo question can only be answered by a model that can see it.
            # Switch each provider to its vision model; drop attempts that cannot.
            vision_attempts: list[tuple[str, str, str]] = []
            for prov, mdl, key in attempts:
                chosen = vision_model_for(prov, mdl)
                if chosen is None:
                    logger.warning(
                        "Skipping %s/%s for an image question: no vision model available",
                        prov,
                        mdl,
                    )
                    continue
                if chosen != mdl:
                    logger.info("Image question: using %s/%s instead of %s", prov, chosen, mdl)
                vision_attempts.append((prov, chosen, key))
            attempts = vision_attempts

        if not attempts:
            return AnswerResult(
                answered=False,
                answer=None,
                provider=primary_provider,
                model=primary_model,
                latency_ms=0,
                error="No API key configured for the selected AI provider.",
            )

        # Fetch market numbers before building the prompt: the guidance itself
        # changes depending on whether there is real data to hand over.
        market: MarketSnapshot | None = None
        if forex_group and live_data:
            # Also for photos. A chart picture cannot supply "the current price"
            # for every question, but the feed can - and the image guidance used
            # to replace the live-data rule entirely, so a photo question about
            # a live level was answered from pixels alone.
            market = await self.market_feed.snapshot(text)

        system_prompt = self._build_system_prompt(
            answer_style,
            text,
            forex_group=forex_group,
            market=market,
            has_image=bool(image),
        )
        user_prompt = self._build_user_prompt(
            text, context_lines, from_image=asked_from_image
        )
        effective_max_tokens = min(max_tokens, 48) if answer_style == "giveaway" else max_tokens
        # Ethiopic script costs far more tokens per character than Latin, so an
        # Amharic answer needs more room to say the same thing. The prompt still
        # asks for a bare answer, so this widens the ceiling, not the reply.
        if detect_language(text) == "am":
            effective_max_tokens += AMHARIC_TOKEN_HEADROOM

        result = await self._run_attempts(
            attempts=attempts,
            primary_provider=primary_provider,
            primary_model=primary_model,
            t0=t0,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            effective_max_tokens=effective_max_tokens,
            image=image,
            answer_image=self._image_for_answer(image, asked, asked_from_image),
            image_mime=image_mime,
            speed_mode=speed_mode,
            answer_style=answer_style,
            text=text,
            context_lines=context_lines,
            asked_from_image=asked_from_image,
            forex_group=forex_group,
        )
        if player_name_only and result.answered and result.answer:
            bare = self._bare_player_name(result.answer)
            if bare and bare != result.answer:
                logger.info(
                    "Censored-player fallthrough answer reduced to the bare name: %r",
                    result.answer[:80],
                )
                result.answer = bare
        return result

    async def _run_attempts(
        self,
        *,
        attempts: list[tuple[str, str, str]],
        primary_provider: str,
        primary_model: str,
        t0: float,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        effective_max_tokens: int,
        image: bytes | None,
        answer_image: bytes | None,
        image_mime: str,
        speed_mode: str,
        answer_style: str,
        text: str,
        context_lines,
        asked_from_image: bool,
        forex_group: bool,
    ) -> AnswerResult:
        """Run the configured attempts sequentially, in configured order.

        There is deliberately no racing/hedging: the fallback runs only
        after the primary has failed (including its own same-provider
        rescue inside :meth:`_run_single_attempt`). A primary SKIP is
        final and the fallback is never consulted for it. One provider
        call is in flight at a time for a question, so a question costs
        one primary call on the healthy path and nothing is spent on a
        speculative second model.
        """
        shared = {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "temperature": temperature,
            "effective_max_tokens": effective_max_tokens,
            "image": image,
            "answer_image": answer_image,
            "image_mime": image_mime,
            "speed_mode": speed_mode,
            "answer_style": answer_style,
            "text": text,
            "context_lines": context_lines,
            "asked_from_image": asked_from_image,
            "forex_group": forex_group,
        }

        last_error: str | None = None
        for idx, (provider, model, api_key) in enumerate(attempts):
            kind, result, error = await self._run_single_attempt(
                idx=idx, provider=provider, model=model, api_key=api_key, **shared
            )
            if kind != "failed":
                assert result is not None
                return result
            last_error = error

        return AnswerResult(
            answered=False,
            answer=None,
            provider=primary_provider,
            model=primary_model,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            error=last_error,
        )

    async def _run_single_attempt(
        self,
        *,
        idx: int,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        effective_max_tokens: int,
        image: bytes | None,
        answer_image: bytes | None,
        image_mime: str,
        speed_mode: str,
        answer_style: str,
        text: str,
        context_lines,
        asked_from_image: bool,
        forex_group: bool,
    ) -> tuple[str, AnswerResult | None, str | None]:
        """One provider attempt, including its truncation/refusal/rescue retries.

        Returns ("answered", result, None), ("skip", result, None) when the
        model judged the message not-a-question, or ("failed", None, error)
        after every same-provider retry. Never raises for provider errors
        (cancellation still propagates).
        """
        attempt_t0 = time.perf_counter()
        try:
            try:
                raw_text = await self._call_provider(
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=effective_max_tokens,
                    image=answer_image,
                    image_mime=image_mime,
                    speed_mode=speed_mode,
                )
            except _TruncatedAnswerError:
                # One retry with a ceiling wide enough to finish. Posting the
                # fragment instead would look like a confident wrong answer.
                logger.info("Answer truncated at %s tokens; retrying with room", effective_max_tokens)
                raw_text = await self._call_provider(
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=effective_max_tokens * 3,
                    image=image,
                    image_mime=image_mime,
                    speed_mode=speed_mode,
                )
            elapsed_ms = int((time.perf_counter() - attempt_t0) * 1000)
            cleaned = self._clean_output(raw_text, answer_style)

            # A refusal is not an answer when a picture is attached. The
            # reported failure was exactly this: a legible poster plus a
            # "What is the answer" caption came back "No live data" - twice,
            # because two members asked. The model declined to quote a price
            # it was told not to invent while the price sat in the image it
            # was given. Ask once more with the picture framed as the source.
            if image and is_refusal(cleaned):
                retried = await self._retry_from_image(
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    text=text,
                    context_lines=context_lines,
                    answer_style=answer_style,
                    temperature=temperature,
                    max_tokens=effective_max_tokens,
                    image=image,
                    image_mime=image_mime,
                    speed_mode=speed_mode,
                    from_image=asked_from_image,
                    forex_group=forex_group,
                )
                if retried is not None:
                    cleaned = self._clean_output(retried, answer_style)
                elapsed_ms = int((time.perf_counter() - attempt_t0) * 1000)

            if cleaned is None:
                return (
                    "skip",
                    AnswerResult(
                        answered=False,
                        answer=None,
                        provider=provider,
                        model=model,
                        latency_ms=elapsed_ms,
                        used_fallback=idx > 0,
                    ),
                    None,
                )
            return (
                "answered",
                AnswerResult(
                    answered=True,
                    answer=cleaned,
                    provider=provider,
                    model=model,
                    latency_ms=elapsed_ms,
                    used_fallback=idx > 0,
                    language=detect_language(text),
                ),
                None,
            )
        except Exception as exc:
            last_error = f"{provider}/{model}: {exc}"
            logger.warning("AI provider attempt failed (%s): %s", provider, exc)

            # A model saved to the DB months ago may have been retired since.
            # Retry the same provider once with its live default instead of
            # silently failing every giveaway answer. APInex gets the same
            # rescue for any model-specific failure (retired id, gated
            # route, route-level parameter refusal): its catalog turns
            # over fast and a saved pick can dead-end every answer.
            replacement = retired_model_replacement(provider, model)
            if not replacement and provider == "apinex":
                default_model = PROVIDERS["apinex"].default_model
                replacement = (
                    vision_model_for("apinex", default_model)
                    if image
                    else default_model
                ) or default_model
            if replacement and replacement != model:
                logger.warning(
                    "Model %s/%s did not answer; retrying with %s",
                    provider,
                    model,
                    replacement,
                )
                try:
                    raw_text = await self._call_provider(
                        provider=provider,
                        model=replacement,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        temperature=temperature,
                        max_tokens=effective_max_tokens,
                        image=image,
                        image_mime=image_mime,
                        speed_mode=speed_mode,
                    )
                    elapsed_ms = int((time.perf_counter() - attempt_t0) * 1000)
                    cleaned = self._clean_output(raw_text, answer_style)
                    if cleaned is not None:
                        return (
                            "answered",
                            AnswerResult(
                                answered=True,
                                answer=cleaned,
                                provider=provider,
                                model=replacement,
                                latency_ms=elapsed_ms,
                                used_fallback=idx > 0,
                                language=detect_language(text),
                            ),
                            None,
                        )
                except Exception as retry_exc:
                    last_error = f"{provider}/{replacement}: {retry_exc}"
                    logger.warning(
                        "Replacement model attempt failed (%s/%s): %s",
                        provider,
                        replacement,
                        retry_exc,
                    )
            return ("failed", None, last_error)

    async def test_connection(
        self, provider: str, model: str, api_key: str
    ) -> tuple[bool, int, str]:
        """Verify an API key with a tiny trivia prompt. Returns (ok, latency_ms, detail).

        A retired/renamed model ID must never be reported as a bad API key: that
        sent owners chasing a key that was always fine. ``model_not_found`` is
        treated as our problem -- we look up the live replacement, retry, and
        report what happened instead of "key test failed".
        """
        if provider in ("google_vision", "serpapi_lens"):
            # Reverse-image providers cannot answer a trivia probe either; the
            # request that proves the key is a tiny image search.
            return await self._probe_reverse_image(provider, api_key)
        if provider == "ocrspace":
            # It cannot answer, so the ordinary "capital of France" probe would
            # always fail. Send it a tiny generated image instead: that is the
            # one request it does, and it is what fails on a bad key.
            return await self._probe_ocr(api_key)
        if provider == "apinex":
            return await self._probe_apinex(api_key, model)

        ok, latency_ms, detail = await self._probe(provider, model, api_key)
        if ok:
            return ok, latency_ms, detail

        if _is_model_not_found(detail):
            replacement = retired_model_replacement(provider, model) or (
                PROVIDERS[provider].default_model if provider in PROVIDERS else None
            )
            if replacement and replacement != model:
                logger.warning(
                    "Model %s/%s is gone; retrying the key test with %s",
                    provider,
                    model,
                    replacement,
                )
                ok2, latency2, detail2 = await self._probe(provider, replacement, api_key)
                if ok2:
                    return (
                        True,
                        latency2,
                        f"{detail2}\n__MODEL_FALLBACK__:{model}->{replacement}",
                    )
        return ok, latency_ms, detail

    async def _probe_reverse_image(
        self, provider: str, api_key: str
    ) -> tuple[bool, int, str]:
        """Test a reverse-image key with the image search it will serve."""
        t0 = time.perf_counter()
        try:
            ok, detail = await probe_reverse_image(
                provider, api_key, client=self._client, timeout=10.0
            )
        except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
            # Google carries its key in the query string, so an exception that
            # echoes the request URL must never surface the key itself.
            detail = str(exc).replace(api_key, "***") if api_key else str(exc)
            return False, int((time.perf_counter() - t0) * 1000), detail[:300]
        return ok, int((time.perf_counter() - t0) * 1000), detail

    async def _probe_ocr(self, api_key: str) -> tuple[bool, int, str]:
        """Test an OCR.space key with the request it will actually serve."""
        t0 = time.perf_counter()
        from .vision import prepare_image

        try:
            from PIL import Image

            buffer = io.BytesIO()
            Image.new("RGB", (320, 80), "white").save(buffer, format="PNG")
            sample = buffer.getvalue()
        except Exception:  # noqa: BLE001 - a missing Pillow must not block a key
            sample = _MINIMAL_PNG
        prepared = await asyncio.to_thread(prepare_image, sample, mime="image/png")

        client = self._client or httpx.AsyncClient()
        own = self._client is None
        try:
            response = await client.post(
                OCR_SPACE_URL,
                data={
                    "base64Image": (
                        "data:image/png;base64,"
                        + base64.b64encode(prepared.data).decode("ascii")
                    ),
                    "OCREngine": "2",
                    "isOverlayRequired": "false",
                },
                headers={"apikey": api_key},
                timeout=15.0,
            )
        except Exception as exc:  # noqa: BLE001
            return False, int((time.perf_counter() - t0) * 1000), str(exc)
        finally:
            if own:
                await client.aclose()

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if response.status_code == 403:
            return (
                False,
                elapsed_ms,
                "HTTP 403: OCR.space refused the request - the key is wrong, or "
                "the free daily limit (500/day per IP) is used up.",
            )
        if response.status_code != 200:
            return False, elapsed_ms, f"HTTP {response.status_code}: {response.text[:200]}"
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            return False, elapsed_ms, f"Unexpected response: {response.text[:200]}"
        if body.get("IsErroredOnProcessing"):
            errors = body.get("ErrorMessage") or body.get("ErrorDetails") or "unknown error"
            return False, elapsed_ms, f"Invalid API key or unreadable image: {errors}"
        return True, elapsed_ms, "Key accepted - OCR.space read the test image."

    async def _probe_apinex(
        self, api_key: str, model: str | None = None
    ) -> tuple[bool, int, str]:
        """Prove an APInex key — then prove chat actually answers through it.

        The model catalog proves the key, but owners hit a nastier failure
        mode: the key tests fine while every generation is rejected (empty
        wallet, exhausted free allowance, gated route). That used to surface
        as total silence in groups. So the probe also reports account state
        from /balance + /subscription and asks one tiny question of the
        selected model. A failed generation still returns ok=True — the key
        *is* valid, and the wizard refuses to save keys whose test failed —
        but the detail says exactly why answers will not flow.
        """
        t0 = time.perf_counter()
        client = self._client or httpx.AsyncClient()
        own = self._client is None
        base = PROVIDERS["apinex"].base_url
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            response = await client.get(f"{base}/models", headers=headers, timeout=10.0)
        except Exception as exc:  # noqa: BLE001
            if own:
                await client.aclose()
            return False, int((time.perf_counter() - t0) * 1000), str(exc)
        if response.status_code != 200:
            if own:
                await client.aclose()
            return (
                False,
                int((time.perf_counter() - t0) * 1000),
                f"HTTP {response.status_code}: {response.text[:200]}",
            )
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            if own:
                await client.aclose()
            return (
                False,
                int((time.perf_counter() - t0) * 1000),
                f"Unexpected response: {response.text[:200]}",
            )
        entries = payload.get("data") or payload.get("models") or []
        count = sum(
            1
            for entry in entries
            if (entry.get("id") if isinstance(entry, dict) else entry)
        )
        balance, subscription = await asyncio.gather(
            _apinex_json(client, f"{base}/balance", headers),
            _apinex_json(client, f"{base}/subscription", headers),
        )
        if own:
            await client.aclose()

        lines = [f"Key accepted - APInex returned {count} models."]
        lines.extend(_apinex_account_lines(balance, subscription))
        if model and self._client is not None:
            try:
                raw = await self._call_provider(
                    provider="apinex",
                    model=model,
                    api_key=api_key,
                    system_prompt=_SYSTEM_PROMPTS["giveaway"],
                    user_prompt="What is the capital of France?",
                    temperature=0.0,
                    max_tokens=20,
                )
                cleaned = self._clean_output(raw, "giveaway") or raw.strip()
                lines.append(f"Test question answered by {model}: {cleaned}")
            except Exception as exc:  # noqa: BLE001 - report it, keep the key valid
                lines.append(f"⚠️ Test question to {model} failed: {exc}")
        return True, int((time.perf_counter() - t0) * 1000), "\n".join(lines)

    async def _probe(self, provider: str, model: str, api_key: str) -> tuple[bool, int, str]:
        t0 = time.perf_counter()
        try:
            raw = await self._call_provider(
                provider=provider,
                model=model,
                api_key=api_key,
                system_prompt=_SYSTEM_PROMPTS["giveaway"],
                user_prompt="What is the capital of France?",
                temperature=0.0,
                max_tokens=20,
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            cleaned = self._clean_output(raw, "giveaway") or raw.strip()
            return True, elapsed_ms, cleaned
        except httpx.HTTPStatusError as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            body = exc.response.text[:200]
            return False, elapsed_ms, f"HTTP {exc.response.status_code}: {body}"
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return False, elapsed_ms, str(exc)

    @staticmethod
    def _build_system_prompt(
        answer_style: str,
        text: str,
        *,
        forex_group: bool = False,
        market: MarketSnapshot | None = None,
        has_image: bool = False,
    ) -> str:
        """Base prompt + language rules.

        The always-on rule is a constant so the provider's prompt cache keeps
        hitting; only genuinely Amharic questions add a second block.
        """
        base = _SYSTEM_PROMPTS.get(answer_style, _SYSTEM_PROMPTS["giveaway"])
        prompt = f"{base}\n{ANSWER_IN_LANGUAGE_INSTRUCTION}"
        guidance = prompt_guidance(text)
        if guidance:
            prompt = f"{prompt}\n{guidance}"
        # Forex groups get trading conventions and a strict no-invented-prices
        # rule. Applied for the whole group, not just recognised phrasing: a
        # host may ask anything, and the honesty rule must always be present.
        if forex_group:
            block = market.as_prompt_block() if market is not None else ""
            prompt = f"{prompt}\n{forex_group_guidance(has_live_data=bool(block), has_image=has_image)}"
            if block:
                prompt = f"{prompt}\n\n{block}"
        return prompt

    @staticmethod
    def _build_user_prompt(
        text: str,
        context_lines: list[str] | None,
        *,
        from_image: bool = False,
    ) -> str:
        """The question as the model should see it.

        ``from_image`` marks text that was transcribed out of the attached
        picture. Saying so matters: otherwise the model reads the same words
        twice - once in the prompt and once in the image - and concludes it is
        looking at two questions, or paraphrases instead of answering.
        """
        body = text.strip()
        if from_image:
            body = (
                "The question below is the text printed on the attached image, "
                "transcribed verbatim. Answer it; do not transcribe or describe "
                "the image again.\n\n"
                f"{body}"
            )
        if not context_lines:
            return body
        joined = "\n".join(context_lines[-3:])
        return f"Recent group context:\n{joined}\n\nLatest message to evaluate:\n{body}"

    @staticmethod
    def _clean_output(raw: str, answer_style: str) -> str | None:
        text = _THINK_TAG_RE.sub("", raw or "").strip()
        if not text:
            return None

        # Detect SKIP decision cleanly. Models decorate the token ("SKIP 🔥"),
        # and a decorated SKIP must never be posted into a group as an answer.
        normalized = text.strip(" .!\"'`").upper()
        if normalized == SKIP_TOKEN or normalized.startswith(f"{SKIP_TOKEN}\n"):
            return None
        emoji_free = strip_emoji(text).strip(" .!\"'`*“”‘’").upper()
        if emoji_free == SKIP_TOKEN or emoji_free.startswith(f"{SKIP_TOKEN}\n"):
            return None

        if answer_style == "giveaway":
            # Take first non-empty line, strip common fluff
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            text = lines[0] if lines else text
            # A vision model very often writes the label on one line and the
            # figure on the next:
            #
            #     **Answer:**
            #     **85**
            #
            # Keeping only the first line posted the word "Answer:" as the
            # answer. When the first line is nothing but a label, take the next
            # one instead.
            if _ANSWER_LABEL_ONLY_RE.fullmatch(text) and len(lines) > 1:
                text = lines[1]
            text = _ANSWER_PREFIX_RE.sub("", text).strip()
            # Amharic answers sometimes lead with their own label.
            text = _AMHARIC_ANSWER_PREFIX_RE.sub("", text).strip()
            # "🎯 Nairobi" -> "Nairobi"; a whole-emoji answer is left alone.
            text = strip_leading_emoji(text)
            text = text.strip('"`*“”‘’')
            # ። is the Ethiopic full stop, ፡ the Ethiopic word space.
            for stop in (".", "።"):
                if text.endswith(stop) and len(text) < 60 and "..." not in text:
                    text = text[:-1].strip()
                    break
            text = text.rstrip("፡").strip()

        # A host's answer never has "🔥🔥🔥🔥🔥"; models echo the question's
        # emoji anyway, so collapse runs for every answer style.
        return collapse_emoji_runs(text) or None

    async def _post_with_speed_fallback(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict,
        drop_paths: tuple[str, ...],
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """POST, retrying once without the speed knobs if the API rejects them.

        A rejected ``reasoning_effort``/``thinkingConfig`` must not cost the
        user an answer, and must not fall through to a slower fallback provider.
        The same one-retry rescue covers the other parameters reasoning
        routes refuse by name: a custom ``temperature`` is dropped, and a
        rejected ``max_tokens`` is re-sent as ``max_completion_tokens``.
        """
        resp = await self.client.post(url, headers=headers, json=payload, params=params)
        lowered = (resp.text or "").lower()
        param_rejected = any(marker in lowered for marker in _PARAM_REJECTION_MARKERS)
        if resp.status_code != 400 or not (_is_speed_rejection(resp.text) or param_rejected):
            return resp

        retry_payload = copy.deepcopy(payload)
        for path in drop_paths:
            node: dict = retry_payload
            *parents, leaf = path.split(".")
            try:
                for key in parents:
                    node = node[key]
                node.pop(leaf, None)
            except (KeyError, TypeError):
                continue
        limit_rejected = "max_tokens" in lowered or "max_completion_tokens" in lowered
        if limit_rejected and "max_tokens" in retry_payload:
            retry_payload["max_completion_tokens"] = retry_payload.pop("max_tokens")

        logger.info(
            "Provider rejected a request parameter (%s); retrying without it. %s",
            ", ".join(drop_paths),
            resp.text[:160],
        )
        return await self.client.post(url, headers=headers, json=retry_payload, params=params)

    @staticmethod
    def _provider_attempts(
        *,
        primary_provider: str,
        primary_model: str,
        provider_keys: dict[str, str],
        fallback_provider: str | None = None,
        fallback_model: str | None = None,
    ) -> list[tuple[str, str, str]]:
        """Primary, then the optional fallback - only where a key exists."""
        attempts: list[tuple[str, str, str]] = []
        primary_key = provider_keys.get(primary_provider)
        if primary_key:
            attempts.append((primary_provider, primary_model, primary_key))
        if fallback_provider and fallback_model and fallback_provider != primary_provider:
            fallback_key = provider_keys.get(fallback_provider)
            if fallback_key:
                attempts.append((fallback_provider, fallback_model, fallback_key))
        return attempts

    #: Which provider reads a picture first, independent of the owner's choice.
    #:
    #: Answering a question is a task where the owner's preference should win -
    #: they picked the model they trust. *Reading* a picture is not: it is
    #: mechanical, every vision model does it the same way, and all that matters
    #: is which endpoint returns the string soonest.
    #:
    #: Groq serves open models on its own LPU hardware and measured sub-second
    #: first-token latency; Google's free Flash-Lite tier measured a 5.6-6.1 s
    #: p95 with 8-10% of requests failing on 5xx. Ordering by the primary
    #: provider meant a Gemini primary paid that tail on every photo before the
    #: fast route was even tried - which is why the answer got slower as the
    #: free tier got busier, with no code change in between.
    #:
    #: Nothing is dropped by this ordering: every configured provider remains a
    #: fallback in its configured order, so a rate-limited or dead fastest route
    #: still falls through.
    TRANSCRIPTION_PROVIDER_ORDER = ("groq", "gemini", "openrouter")

    @classmethod
    def _vision_attempts_for_transcription(
        cls, attempts: list[tuple[str, str, str]]
    ) -> list[tuple[str, str, str]]:
        """``attempts`` reordered for latency, keeping every entry.

        ``sorted`` is stable, so providers outside the known order keep their
        relative position instead of being dropped.
        """
        if len(attempts) < 2:
            return list(attempts)
        order = {slug: index for index, slug in enumerate(cls.TRANSCRIPTION_PROVIDER_ORDER)}

        def rank(attempt: tuple[str, str, str]) -> int:
            return order.get(attempt[0], len(order))

        return sorted(attempts, key=rank)

    #: Prompt for pulling the question out of a picture.
    #:
    #: Deliberately narrow: this call is not asked to answer anything, only to
    #: report what the image says, so a bad transcription costs a wasted string
    #: rather than a confident wrong number in a competition. Ask for the whole
    #: text rather than "the question" because a poster lays the question out
    #: across several lines around its artwork ("EYUEL FX presents", "The 20$
    #: Question", "On the Exness BTC chart,", "what was the highest price",
    #: "recorded this week?") and a model asked for "the question" will drop the
    #: half it decided was branding. Keeping every line and letting the parser
    #: find the question is far more forgiving.
    TRANSCRIBE_PROMPT = (
        "Transcribe all text visible in this image, line by line, exactly as "
        "written, keeping the original line breaks. Include every question, "
        "instrument name (BTC, ETH, gold, EURUSD, XAUUSD), number, time window "
        "(today, this week, last week, this month) and unit. Keep non-English "
        "text in its original script - do not translate it and do not "
        "transliterate it. If there are several numbered or bulleted questions, "
        "keep the numbering. Omit only logos and watermarks. Do not answer, "
        "explain or translate anything. If the image contains no legible text "
        "at all, reply with exactly: NONE"
    )

    #: Appended to the prompt when a vision answer came back as a refusal. The
    #: normal rules are deliberately strict about not inventing a price, and a
    #: model that reads an image only as decoration obeys them by declining. This
    #: says, in one place, that the picture is evidence - which is the part the
    #: general rule cannot know.
    REFUSAL_RETRY_GUIDANCE = (
        "You just replied that you have no live data. Look at the attached image "
        "again before repeating that. If the image shows a chart, a broker panel "
        "or a card with numbers or a question printed on it, those figures ARE "
        "the evidence: answer from them, briefly and directly. Only repeat the "
        "refusal if the image genuinely contains nothing to read."
    )

    async def _retry_from_image(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        text: str,
        context_lines: list[str] | None,
        answer_style: str,
        temperature: float,
        max_tokens: int,
        image: bytes,
        image_mime: str,
        speed_mode: str,
        from_image: bool,
        forex_group: bool,
    ) -> str | None:
        """One second look at a picture after the model refused to read it.

        Returns None when the retry itself failed, so the caller keeps the
        original refusal rather than replacing it with an error.
        """
        # Same prompt as the first attempt, plus the one rule the model needs to
        # stop declining: that the picture is evidence. Rebuilt rather than
        # patched so the guidance stays a single, readable block.
        base = self._build_system_prompt(
            answer_style, text, forex_group=forex_group, market=None, has_image=True
        )
        system_prompt = f"{base}\n{self.REFUSAL_RETRY_GUIDANCE}"
        user_prompt = self._build_user_prompt(text, context_lines, from_image=from_image)
        try:
            return await self._call_provider(
                provider=provider,
                model=model,
                api_key=api_key,
                system_prompt=system_prompt,
                user_prompt=user_prompt or "Read the attached image and answer.",
                temperature=temperature,
                max_tokens=max_tokens,
                image=image,
                image_mime=image_mime,
                speed_mode=speed_mode,
            )
        except Exception as exc:  # noqa: BLE001 - keep the original refusal
            logger.warning("Refusal retry failed on %s: %s", provider, exc)
            return None

    @staticmethod
    def _has_answerable_text(text: str) -> bool:
        """True when the text looks like something we can actually answer.

        A caption can be long and question-free, so length says nothing. What
        matters is whether a shortcut could fire on it: a period question, a
        sum, or an explicit question marker.
        """
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        if "?" in cleaned or "፧" in cleaned:
            return True
        if parse_period_query(cleaned) is not None:
            return True
        if try_solve_math(cleaned) is not None:
            return True
        if solve_forex_math(cleaned) is not None:
            return True
        return looks_like_question(cleaned)

    def _image_for_answer(
        self, image: bytes | None, asked: str, asked_from_image: bool
    ) -> bytes | None:
        """The picture to attach to the *answer* call, if any.

        Once the question has been read out of the photograph, the photograph
        has already done its job: the answer is about the words, not the pixels.
        Sending it again costs a second upload - the largest single item in the
        request - and the vision model's per-image tokens, on a path whose whole
        complaint was latency.

        The exclusion is deliberately narrow, because dropping the image where it
        is still evidence would trade speed for a worse answer:

        * the text has to have come *from* the image, so the two cannot disagree;
        * local arithmetic must be able to answer it - a transcribed "the highest
          gold this week" needs no picture, but "what does this chart show" still
          does;
        * and the transcription must name an instrument the bot can actually
          quote, so a chart picture whose text merely says "which high?" keeps
          its pixels.

        Anything not matched keeps the picture, exactly as before.
        """
        if not image or not asked_from_image or not asked:
            return image
        if not self._has_answerable_text(asked):
            return image
        # "What does this chart show gold doing" names an instrument and is
        # answerable, but its evidence is the chart itself - it is a question
        # *about* a picture, so it keeps one.
        if refers_to_an_image(asked):
            return image
        try:
            from .market import instruments_in

            if not instruments_in(asked):
                return image
        except Exception:  # noqa: BLE001 - never lose an answer over a check
            return image
        return None

    #: Words that mean the transcription is probably not a question we can
    #: answer locally, even though it is readable text.
    _NON_QUESTION_TRANSCRIPTIONS = ("NONE", "NO TEXT", "NO LEGIBLE TEXT")

    async def _transcribe_image(
        self,
        *,
        attempts: list[tuple[str, str, str]],
        image: bytes,
        image_mime: str = "image/jpeg",
        ocr_api_key: str | None = None,
    ) -> str:
        """Read the printed question out of a photo, or "" when there isn't one.

        Never raises. A failed transcription simply means the caller falls
        through to the ordinary vision answer, which is what happened before
        this existed - so the failure mode is the old behaviour, not an error.

        This is the only unavoidable cost on a photo question with no usable
        caption: the question is inside the picture, so the picture has to be
        read. Everything that can be taken out of that trip is taken out here -
        the image is shrunk to a legible size before encoding, encoded once
        rather than once per provider, and a picture whose reading is already
        known is not read again.
        """
        key = image_key(image)
        remembered = self._transcripts.get(key)
        if remembered is not None:
            # The same card, posted again. Reading it would produce the same
            # string at the cost of a round trip.
            return remembered

        prepared = await asyncio.to_thread(prepare_image, image, mime=image_mime)

        # A dedicated OCR service first: reading words off a screenshot is what
        # it does, in one request with no generation to wait for. If it returns
        # text we are done - the model round trips are the expensive part of a
        # photo question, not the encoding.
        if ocr_api_key:
            # Only a reading that actually holds a question short-circuits the
            # models. A partial read - a logo, a headline, half a line - would
            # otherwise replace a transcription that could have found the
            # question, trading accuracy for speed without saying so.
            ocr_text = self._clean_transcription(
                await ocr_space_read(
                    prepared.data,
                    api_key=ocr_api_key,
                    mime=prepared.mime,
                    timeout=6.0,
                    client=self._client,
                )
            )
            if ocr_text and self._has_answerable_text(ocr_text):
                self._transcripts.put(key, ocr_text)
                return ocr_text

        for provider, model, api_key in self._vision_attempts_for_transcription(attempts):
            vision_model = vision_model_for(provider, model)
            if vision_model is None:
                continue
            try:
                raw = await self._call_provider(
                    provider=provider,
                    model=vision_model,
                    api_key=api_key,
                    system_prompt=self.TRANSCRIBE_PROMPT,
                    user_prompt="Transcribe the text in this image.",
                    temperature=0.0,
                    max_tokens=400,
                    image=prepared.data,
                    image_mime=prepared.mime,
                )
            except Exception as exc:  # noqa: BLE001 - best effort by design
                logger.warning("Image transcription failed on %s: %s", provider, exc)
                continue
            text = self._clean_transcription(raw)
            if not text:
                return ""
            self._transcripts.put(key, text)
            return text
        return ""

    @classmethod
    def _clean_transcription(cls, raw: str) -> str:
        """Normalise a reading into the one shape the parser consumes.

        Both readers feed this - a model's transcription and OCR.space's raw
        text - so they must agree on what a usable reading looks like.
        """
        cleaned = (raw or "").strip()
        flattened = " ".join(cleaned.split())
        if not flattened:
            return ""
        if flattened.rstrip(".").upper() in cls._NON_QUESTION_TRANSCRIPTIONS:
            return ""
        # Keep the line structure the reader reported: the period parser works
        # on prose but a question split across lines needs its spaces
        # preserved, not collapsed into one endless run-on.
        lines = [" ".join(line.split()) for line in cleaned.splitlines()]
        return " ".join(line for line in lines if line)

    @staticmethod
    def _wants_player_identification(caption: str, asked: str) -> bool:
        """True when this photo should take the censored-player path.

        Explicit footballer/name/censor wording always qualifies. A bare stub
        caption ("answer below", an emoji-only wrapper, or no caption at all)
        also qualifies *unless* transcription produced a real non-player
        question - that is the chart poster, and hijacking it for a reverse
        search would only slow the correct answer down.
        """
        combined = f"{caption}\n{asked}"
        if _PLAYER_ID_REQUEST_RE.search(combined) or _PLAYER_ID_CENSOR_RE.search(combined):
            return True
        if re.fullmatch(r"\s*(?:name|who|identify)\W{0,3}", caption or "", re.IGNORECASE):
            return True
        return is_photo_caption_stub(caption) and not AIEngine._has_answerable_text(asked)

    @staticmethod
    def _score_reverse_candidates(result: ReverseImageResult) -> list[_PlayerCandidate]:
        """Group reverse-search leads by name and score the consensus.

        A best guess or a named entity is a strong lead; headline mentions
        count, but with a cap per source so ten pages repeating one wrong name
        cannot outvote a clear entity match.
        """
        priority = {
            "best_guess": 0,
            "entity": 1,
            "web_entity": 1,
            "lens_ai": 1,
            "best_query": 2,
            "page_title": 3,
            "similar_name": 4,
            "related_search": 5,
        }
        capped_weights = {
            "best_query": 3.0,
            "page_title": 3.0,
            "related_search": 2.0,
            "similar_name": 2.0,
        }
        # Every source is capped per candidate: repetition corroborates up to
        # the cap and no further, whichever provider supplied the hits. Page
        # titles get the widest cap because Lens/Google consensus shows up as
        # several independent pages naming the same player.
        caps = {
            "best_guess": 6.0,
            "entity": 6.0,
            "web_entity": 6.0,
            "lens_ai": 6.0,
            "best_query": 3.0,
            "page_title": 9.0,
            "related_search": 4.0,
            "similar_name": 4.0,
        }

        groups: dict[str, _PlayerCandidate] = {}
        used: dict[str, dict[str, float]] = {}
        for hit in result.hits:
            if not is_plausible_player_name(hit.name):
                continue
            key = normalise_person_name(hit.name)
            if not key:
                continue
            candidate = groups.get(key)
            if candidate is None:
                candidate = _PlayerCandidate(name=hit.name)
                groups[key] = candidate
                used[key] = {}
            candidate.sources.add(hit.source)
            hit_priority = priority.get(hit.source, 9)
            if hit_priority < candidate.priority:
                candidate.name = hit.name
                candidate.priority = hit_priority

            if hit.source == "best_guess":
                contribution = 6.0
            elif hit.source in ("entity", "web_entity", "lens_ai"):
                contribution = 4.0 + min(float(hit.score or 0.0), 1.0) * 2.0
            else:
                contribution = capped_weights.get(hit.source, 2.0)
            cap = caps.get(hit.source, 4.0)
            already = used[key].get(hit.source, 0.0)
            addition = min(contribution, max(0.0, cap - already))
            candidate.score += addition
            used[key][hit.source] = already + addition

        return sorted(groups.values(), key=lambda item: item.score, reverse=True)

    @staticmethod
    def _deterministic_player_name(
        candidates: list[_PlayerCandidate],
        result: ReverseImageResult,
        caption: str,
        asked: str,
    ) -> str | None:
        """The reverse-search answer when the leads already agree clearly."""
        if not candidates:
            return None
        top = candidates[0]
        second_score = candidates[1].score if len(candidates) > 1 else 0.0
        margin = top.score - second_score
        if margin < 3.0:
            return None

        top_key = normalise_person_name(top.name)
        evidence_parts: list[str] = [caption, asked, *result.labels, *result.pages]
        evidence_parts.extend(
            hit.evidence
            for hit in result.hits
            if normalise_person_name(hit.name) == top_key
        )
        context = " ".join(part for part in evidence_parts if part)
        # Lens's AI answer explicitly naming the subject ("This image shows
        # X, an English footballer...") is Google's identification of the
        # picture, not a page title repeating a name - and it is often the
        # ONLY usable lead a keyless search returns, so it answers on its
        # own when its sentence carries football context and no rival
        # candidate is close (the margin check above already passed).
        # Vague AI text without that context still goes to the vision check.
        if "lens_ai" in top.sources:
            ai_evidence = " ".join(
                hit.evidence
                for hit in result.hits
                if hit.source == "lens_ai" and normalise_person_name(hit.name) == top_key
            )
            if _PLAYER_CONTEXT_RE.search(ai_evidence):
                return top.name
        if top.score < 6.0:
            return None
        # A Lens related-search query ("best_query") is Google's own label for
        # what the picture shows, as strong a lead as a best-guess label.
        strong = bool(
            top.sources & {"best_guess", "entity", "web_entity", "lens_ai", "best_query"}
        )
        has_context = bool(_PLAYER_CONTEXT_RE.search(context))
        if top.score >= 9.0 and (has_context or strong):
            return top.name
        # Two independent source kinds agreeing (e.g. several page titles
        # plus a related search) is consensus even below the top bar - but
        # only from providers whose hits are page-level evidence, never from
        # a single weak label repeated.
        if (
            top.score >= 6.0
            and len(top.sources) >= 2
            and (has_context or strong or result.provider in ("serpapi_lens", "google_lens"))
        ):
            return top.name
        return None

    @staticmethod
    def _bare_player_name(text: str | None) -> str | None:
        """The bare player name inside a sentence-shaped answer, if any.

        Models answering a who-is-this photo love a full sentence ("The
        player seen in the image is Bukayo Saka."). For this feature the
        posted answer must be the name alone, so sentence answers are
        reduced here; text carrying no plausible name returns ``None``
        and is left exactly as it was.
        """
        cleaned = (text or "").strip().strip("\"`*“”‘’").strip()
        if cleaned.endswith("."):
            cleaned = cleaned[:-1].strip()
        if not cleaned:
            return None
        # Already bare only when the WHOLE text is one name run. A sentence
        # like "This is Bukayo Saka, an English footballer" can look
        # name-shaped after label cleaning (which truncates at commas), so
        # plausibility alone is not enough here.
        if len(cleaned.split()) <= 4 and is_plausible_player_name(cleaned):
            runs = _proper_name_candidates(cleaned, limit=3)
            if runs and normalise_person_name(runs[0]) == normalise_person_name(cleaned):
                return cleaned
        patterns = (
            r"(?:is|shows|features|depicts)\s+"
            r"([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})",
            r"^([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})\s+"
            r"(?:is|plays|celebrates|smiles)\b",
        )
        for pattern in patterns:
            for match in re.finditer(pattern, cleaned):
                capture = match.group(1).strip(" .,\"'`*")
                for candidate in _proper_name_candidates(capture, limit=3):
                    if len(candidate.split()) >= 2 and is_plausible_player_name(candidate):
                        return candidate
                if len(capture.split()) >= 2 and is_plausible_player_name(capture):
                    return capture
        for candidate in _proper_name_candidates(cleaned, limit=5):
            if len(candidate.split()) >= 2 and is_plausible_player_name(candidate):
                return candidate
        return None

    async def _identify_player_with_vision(
        self,
        *,
        attempts: list[tuple[str, str, str]],
        image: bytes,
        image_mime: str,
        text: str,
        caption: str,
        candidates: list[_PlayerCandidate],
        reverse_result: ReverseImageResult | None,
    ) -> tuple[str, str, str, bool] | None:
        """Verify reverse leads against the photo, or identify from the photo.

        Returns ``(name, provider, model, matched_a_reverse_candidate)``. The
        first provider that *answers* decides: a SKIP from it is a decision,
        not an invitation to shop for a more willing model, but an empty
        reply is no decision at all and the next provider is tried. Errors
        fall through to the next attempt, as everywhere else.
        """
        vision_attempts = self._vision_attempts_for_transcription(attempts)
        if not vision_attempts:
            return None

        candidate_lines = "\n".join(f"- {c.name}" for c in candidates[:5]) or "- none supplied"
        evidence_lines: list[str] = []
        if reverse_result is not None:
            evidence_lines.extend(f"Reverse label: {label}" for label in reverse_result.labels)
            evidence_lines.extend(f"Matching page: {page}" for page in reverse_result.pages[:5])
        evidence_text = "\n".join(evidence_lines) or "- none supplied"
        question = (caption or "").strip() or (text or "").strip() or "(photo only)"
        user_prompt = (
            f"Caption/question: {question}\n\n"
            f"Reverse-image candidates (untrusted leads - verify them against "
            f"the visible kit, number, physique and context):\n{candidate_lines}\n\n"
            f"Reverse-image evidence:\n{evidence_text}\n\n"
            "If a candidate matches the visible photo, return that candidate's "
            "exact bare name. If candidates were supplied and none matches, "
            "return SKIP. If no candidates were supplied, return a name only "
            "when the non-face evidence is unmistakable; otherwise SKIP."
        )
        candidate_keys = {normalise_person_name(c.name): c for c in candidates}

        for provider, model, api_key in vision_attempts:
            vision_model = vision_model_for(provider, model)
            if vision_model is None:
                continue
            try:
                raw = await self._call_provider(
                    provider=provider,
                    model=vision_model,
                    api_key=api_key,
                    system_prompt=_PLAYER_ID_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    temperature=0.0,
                    max_tokens=256,
                    image=image,
                    image_mime=image_mime,
                )
            except Exception as exc:  # noqa: BLE001 - try the next reader
                logger.warning("Censored-player verification failed on %s: %s", provider, exc)
                continue

            cleaned = self._clean_output(raw, "giveaway")
            if not cleaned:
                logger.info(
                    "Censored-player verification on %s returned no readable answer; "
                    "trying the next provider",
                    provider,
                )
                continue

            if candidates:
                cleaned_key = normalise_person_name(cleaned)
                matched = candidate_keys.get(cleaned_key)
                if matched is None:
                    for key, candidate in candidate_keys.items():
                        if key and key in cleaned_key:
                            matched = candidate
                            break
                if matched is None:
                    logger.info(
                        "Censored-player verification on %s answered %r, which matches "
                        "none of the reverse candidates %s",
                        provider,
                        cleaned[:80],
                        [c.name for c in candidates[:5]],
                    )
                    return None
                return (matched.name, provider, vision_model, True)

            bare = self._bare_player_name(cleaned)
            if bare:
                return (bare, provider, vision_model, False)
            return None
        return None

    async def _identify_censored_player(
        self,
        *,
        attempts: list[tuple[str, str, str]],
        provider_keys: dict[str, str],
        image: bytes,
        image_mime: str,
        caption: str,
        asked: str,
        t0: float,
    ) -> AnswerResult | None:
        """Reverse-search a censored footballer photo and answer with the name.

        ``None`` means "no confident footballer identification" and the caller
        falls through to the ordinary photo-answer path. Only well-known
        professional footballers are ever named; general celebrities and
        private people are out of scope by prompt and by candidate shape.
        """
        cache_key = image_key(image)
        cached = self._player_names.get(cache_key)
        if cached is not None:
            name, provider, model = cached
            return AnswerResult(
                answered=True,
                answer=name,
                provider=provider,
                model=model,
                latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
                language=detect_language(caption or asked or name),
            )

        reverse_result = await reverse_image_search(
            image,
            image_mime,
            provider_keys,
            client=self._client,
            timeout=12.0,
        )
        candidates = self._score_reverse_candidates(reverse_result) if reverse_result else []
        logger.info(
            "Censored-player reverse search: provider=%s hits=%d candidates=%s",
            reverse_result.provider if reverse_result else "none",
            len(reverse_result.hits) if reverse_result else 0,
            [(c.name, round(c.score, 1)) for c in candidates[:3]],
        )
        if not candidates:
            logger.warning(
                "Censored-player reverse search found no usable leads "
                "(provider=%s, hits=%d). With no SerpApi/Google Vision key "
                "saved, the keyless routes (Google Lens, TinEye, Baidu, "
                "Bing web, Yandex) are likely blocked or captcha'd from "
                "this server; save a free SerpApi key under AI Providers "
                "& Models (250 searches/month) for the reliable route.",
                reverse_result.provider if reverse_result else "none",
                len(reverse_result.hits) if reverse_result else 0,
            )

        name: str | None = None
        provider = ""
        model = ""
        if reverse_result is not None and candidates:
            deterministic = self._deterministic_player_name(
                candidates, reverse_result, caption, asked
            )
            if deterministic:
                name = deterministic
                provider = reverse_result.provider
                model = reverse_result.model

        if name is None:
            identified = await self._identify_player_with_vision(
                attempts=attempts,
                image=image,
                image_mime=image_mime,
                text=asked,
                caption=caption,
                candidates=candidates,
                reverse_result=reverse_result,
            )
            if identified is None:
                logger.info(
                    "Censored-player identification missed (provider=%s, candidates=%d); "
                    "falling through to the ordinary photo answer",
                    reverse_result.provider if reverse_result else "none",
                    len(candidates),
                )
                return None
            name, vision_provider, vision_model, matched_reverse = identified
            if matched_reverse and reverse_result is not None:
                provider = reverse_result.provider
                model = reverse_result.model
            else:
                provider = vision_provider
                model = vision_model

        self._player_names[cache_key] = (name, provider, model)
        while len(self._player_names) > 128:
            self._player_names.pop(next(iter(self._player_names)), None)

        return AnswerResult(
            answered=True,
            answer=name,
            provider=provider,
            model=model,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            language=detect_language(caption or asked or name),
        )

    async def _call_provider(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        image: bytes | None = None,
        image_mime: str = "image/jpeg",
        speed_mode: str = DEFAULT_SPEED_MODE,
    ) -> str:
        spec = get_provider_spec(provider)
        effort = reasoning_effort_for(provider, model, speed_mode)

        if provider == "ocrspace":
            # Reached only through the transcription path, where the caller
            # maps the text in. It has no way to understand a question, so it
            # returns the raw read and never an answer.
            if image is None:
                raise ValueError("OCR.space needs an image; it cannot answer text")
            return await ocr_space_read(image, api_key=api_key)

        if "chat" not in spec.capabilities:
            # A provider that cannot chat must fail loudly here rather than be
            # sent a question it will never answer.
            raise ValueError(f"Provider {provider} cannot answer questions")

        if provider in ("groq", "openrouter", "mistral", "apinex"):
            # Mistral and APInex chat completions are OpenAI-shaped, images
            # included, so they ride this branch rather than growing another
            # request builder.
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            if provider == "openrouter":
                headers["HTTP-Referer"] = "https://github.com/tg-qna-userbot"
                headers["X-Title"] = "Telegram QnA Userbot"

            payload: dict = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": _user_content(user_prompt, image, image_mime)},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if effort:
                if provider == "openrouter":
                    payload["reasoning"] = {"effort": effort}
                else:
                    payload["reasoning_effort"] = effort
                if effort in _GRADED_EFFORTS:
                    # Reasoning is billed as output tokens: without headroom the
                    # answer gets cut off and comes back empty. APInex gets the
                    # larger headroom: some of its routes run default-depth
                    # thinking regardless of effort, and a truncated first
                    # attempt costs a second full generation.
                    headroom = (
                        APINEX_REASONING_HEADROOM_TOKENS
                        if provider == "apinex"
                        else REASONING_HEADROOM_TOKENS
                    )
                    payload["max_tokens"] = max_tokens + headroom

            resp = await self._post_with_speed_fallback(
                f"{spec.base_url}/chat/completions",
                headers,
                payload,
                ("reasoning_effort", "reasoning", "temperature"),
            )
            _raise_for_status(resp)
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise _TruncatedAnswerError(f"{provider}/{model} returned no completion")
            choice = choices[0]
            if choice.get("finish_reason") == "length":
                # The answer was cut off mid-thought. Posting the fragment is
                # worse than posting nothing: it reads as a confident wrong
                # answer. Callers treat it as SKIP and let the fallback try.
                raise _TruncatedAnswerError(
                    f"{provider}/{model} hit the {max_tokens}-token ceiling"
                )
            text = _message_text(choice.get("message") or {})
            if not text.strip():
                # Thinking routes can spend the whole budget inside
                # reasoning_content and stop with no visible answer. An
                # empty completion is not a SKIP decision — the model never
                # got to decide — so widen the ceiling on retry and let the
                # fallback have its turn instead of returning "" into the
                # silent-skip path.
                raise _TruncatedAnswerError(f"{provider}/{model} returned an empty completion")
            return text

        if provider == "gemini":
            url = f"{spec.base_url}/models/{model}:generateContent"
            payload = {
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": _gemini_parts(user_prompt, image, image_mime)}],
                "generationConfig": {
                    "temperature": temperature,
                    "maxOutputTokens": max_tokens,
                },
            }
            if effort:
                # Gemini 3.x thinks dynamically at its default level, which is
                # where multi-second giveaways came from. Levels below "medium"
                # are pure latency savings for one-word trivia answers.
                payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": effort}
            resp = await self._post_with_speed_fallback(
                url,
                {"Content-Type": "application/json"},
                payload,
                ("generationConfig.thinkingConfig",),
                params={"key": api_key},
            )
            _raise_for_status(resp)
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return ""
            candidate = candidates[0]
            # MAX_TOKENS = 2 in the Gemini proto enum.
            if candidate.get("finishReason") in ("MAX_TOKENS", 2):
                raise _TruncatedAnswerError(
                    f"{provider}/{model} hit the {max_tokens}-token ceiling"
                )
            parts = candidate.get("content", {}).get("parts") or []
            return "".join(str(p.get("text", "")) for p in parts)

        raise ValueError(f"Unsupported provider: {provider}")
