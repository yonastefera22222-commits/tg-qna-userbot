"""Reverse-image search for censored footballer photos.

A giveaway host sometimes posts a professional footballer with the face
scribbled out, blurred, cropped, or blacked over and asks for the name. A
vision model looking only at the pixels often refuses ("I cannot identify a
person whose face is hidden") or guesses a generic celebrity. The identifying
evidence is not the face: it is the original photograph elsewhere on the web.

This module is the small, boring part of that feature: send the prepared photo
to a reverse-image provider and return structured leads. It deliberately knows
nothing about Telegram, groups, or prompts. The engine decides whether a lead
is strong enough to answer, and refuses weak or non-footballer matches.

Two providers are supported, both key-based and both optional:

* Google Cloud Vision Web Detection - best-guess labels, web entities, and
  pages containing matching images.
* Bing Visual Search - entity actions plus PagesIncluding/VisualSearch and
  related-search insights.

With neither key saved, the feature still works as far as it honestly can: the
engine's specialist vision prompt can identify a footballer from kit, number,
physique, tattoos, boots, and pose, but only when that evidence is
unmistakable. Nothing here scrapes a search-engine HTML page, uploads the photo
to a temporary public host, or pretends a guess is a web match.
"""

from __future__ import annotations

import base64
import html
import io
import json
import logging
import re
import unicodedata
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

GOOGLE_VISION_URL = "https://vision.googleapis.com/v1/images:annotate"
BING_VISUAL_SEARCH_URL = "https://api.bing.microsoft.com/v7.0/images/visualsearch"
GOOGLE_VISION_MODEL = "web-detection"
BING_VISUAL_MODEL = "visualsearch"

#: A 1x1 transparent PNG, used only when Pillow is unavailable for a key probe.
_MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@dataclass(frozen=True)
class ReverseImageHit:
    """One name-shaped lead from a reverse-image provider."""

    name: str
    #: best_guess | web_entity | entity | best_query | page_title |
    #: similar_name | related_search
    source: str
    score: float | None = None
    evidence: str = ""


@dataclass(frozen=True)
class ReverseImageResult:
    """Structured reverse-search evidence for one photo."""

    provider: str
    model: str
    hits: tuple[ReverseImageHit, ...] = ()
    labels: tuple[str, ...] = ()
    pages: tuple[str, ...] = ()


_PARTICLES = frozenset(
    {"da", "das", "de", "del", "den", "der", "di", "do", "dos", "du", "la", "le", "van", "von"}
)

#: Words that appear inside headlines around a player's name. They are not part
#: of the name, and keeping them turns "Saka celebrates for Arsenal" into the
#: false candidate "Saka Celebrates".
_STOP_WORDS = frozenset(
    {
        "ace", "after", "ahead", "amid", "american", "argentinian", "as", "aspiring",
        "asos", "aston", "august", "away", "back", "bar", "before", "best", "big",
        "boost", "boosts", "brazilian", "breaks", "brace", "claims", "celebrates",
        "celebrating", "champions", "clash", "club", "crisis", "cup", "day", "december",
        "defender", "doubts", "down", "dutch", "english", "ethiopian", "europa", "famous",
        "fans", "february", "fifa", "fires", "first", "football", "footballer", "former",
        "france", "french", "friday", "game", "german", "ghanaian", "goal", "goals",
        "hero", "hits", "home", "icon", "image", "in", "international", "italian",
        "january", "joins", "july", "june", "kenyan", "lands", "latest", "league",
        "leaves", "legend", "live", "looks", "march", "match", "may", "midfielder",
        "monday", "nets", "new", "news", "nigerian", "november", "october", "of", "on",
        "opens", "out", "photo", "pictured", "picture", "player", "poses", "portuguese",
        "premier", "professional", "reacts", "report", "reports", "returns", "reveals",
        "ruled", "saturday", "says", "scored", "scores", "scoring", "season", "september",
        "shines", "signing", "signs", "soccer", "spanish", "sport", "sports", "stadium",
        "star", "striker", "sunday", "team", "thursday", "today", "told", "tells",
        "tomorrow", "top", "tuesday", "uefa", "united", "victory", "wallpaper", "wednesday",
        "week", "winger", "wins", "world", "yesterday",
        # Team and competition fragments that are never a person's name.
        "ahly", "ajax", "al", "arsenal", "barcelona", "bayern", "benfica", "borussia",
        "celtic", "chelsea", "city", "dortmund", "fc", "germain", "hilal", "inter",
        "juventus", "liverpool", "madrid", "manchester", "milan", "paris", "porto", "psg",
        "rangers", "real", "saint", "simba", "sporting", "yanga", "zamalek",
    }
)

_TEAM_PHRASES = frozenset(
    {
        "associated press", "bayern munich", "bbc sport", "borussia dortmund",
        "champions league", "fa cup", "fc barcelona", "getty images",
        "league cup", "manchester city", "manchester united", "paris saint germain",
        "premier league", "real madrid", "sky sports", "world cup",
    }
)

_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*")
_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")


def _ascii_fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value or "")
    return decomposed.encode("ascii", "ignore").decode("ascii")


def _norm_word(value: str) -> str:
    """One token, folded for comparison: ``F.C.`` -> ``fc``."""
    return re.sub(r"[^a-z0-9]", "", _ascii_fold(value).lower())


def normalise_person_name(value: object) -> str:
    """A comparison key for a name: folded, punctuation-free, single-spaced."""
    folded = _ascii_fold(str(value or "")).lower()
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return " ".join(folded.split())


def _clean_text(value: object) -> str:
    text = html.unescape(str(value or ""))
    text = _TAG_RE.sub(" ", text)
    return " ".join(text.split()).strip()


def _clean_name(value: object) -> str:
    """A label reduced to the name-shaped part of it."""
    text = _clean_text(value)
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    text = re.sub(
        r"^(?:the\s+)?(?:professional\s+footballer|footballer|soccer\s+player|"
        r"football\s+player|player)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    if "," in text:
        left = text.split(",", 1)[0].strip()
        if 1 <= len(left.split()) <= 4:
            text = left
    return text.strip(" \t\r\n\"'`*_~•·-:;,.!?()[]{}<>")


def is_plausible_player_name(value: object, *, allow_single: bool = True) -> bool:
    """True when ``value`` could be a footballer's name rather than a label.

    This is a shape check, not a fame check: two-to-four-part names made of
    letters, with no digits, URLs, team names, or headline verbs. It is what
    stops a reverse-search label such as "Arsenal player" or a headline such
    as "Saka Celebrates" from becoming an answer.
    """
    cleaned = _clean_name(value)
    words = cleaned.split()
    if not words or len(words) > 4:
        return False
    if len(words) == 1 and not allow_single:
        return False
    if any(ch.isdigit() for ch in cleaned) or "http" in cleaned.lower():
        return False
    if normalise_person_name(cleaned) in _TEAM_PHRASES:
        return False
    for word in words:
        norm = _norm_word(word)
        if norm and norm not in _PARTICLES and (norm in _STOP_WORDS or norm in _TEAM_PHRASES):
            return False
    if len(words) == 1:
        word = words[0]
        if len(word) < 3 or not word[:1].isupper():
            return False
    return any(ch.isalpha() for ch in cleaned)


def _flush_name_run(run: list[tuple[str, str]], out: list[str]) -> None:
    """Turn one run of capitalised tokens into name-shaped candidates."""
    while run and run[0][1] in _PARTICLES:
        run = run[1:]
    while run and run[-1][1] in _PARTICLES:
        run = run[:-1]

    segments: list[list[str]] = []
    current: list[str] = []
    for raw, norm in run:
        if norm in _STOP_WORDS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(raw)
    if current:
        segments.append(current)

    for segment in segments:
        while segment and _norm_word(segment[0]) in _PARTICLES:
            segment = segment[1:]
        while segment and _norm_word(segment[-1]) in _PARTICLES:
            segment = segment[:-1]
        if len(segment) < 2:
            continue
        if len(segment) <= 4:
            name = " ".join(segment)
            if is_plausible_player_name(name):
                out.append(name)
            continue
        for size in (2, 3, 4):
            for start in range(0, len(segment) - size + 1):
                name = " ".join(segment[start : start + size])
                if is_plausible_player_name(name):
                    out.append(name)


def _proper_name_candidates(text: object, *, limit: int = 12) -> list[str]:
    """Name-shaped sequences inside a headline, label, or query string."""
    cleaned = _clean_text(text)
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned)

    out: list[str] = []
    run: list[tuple[str, str]] = []
    last_end: int | None = None

    def flush() -> None:
        nonlocal run
        _flush_name_run(run, out)
        run = []

    for match in _WORD_RE.finditer(cleaned):
        raw = match.group().strip(".'’")
        if not raw:
            continue
        norm = _norm_word(raw)
        if not norm:
            continue
        is_name_token = raw[:1].isupper() or norm in _PARTICLES
        gap_ok = last_end is not None and bool(
            re.fullmatch(r"[\s\-]+", cleaned[last_end : match.start()] or "")
        )
        if is_name_token and (not run or gap_ok):
            run.append((raw, norm))
        else:
            flush()
            if is_name_token:
                run.append((raw, norm))
        last_end = match.end()
    flush()

    result: list[str] = []
    seen: set[str] = set()
    for name in out:
        key = normalise_person_name(name)
        if key and key not in seen and is_plausible_player_name(name):
            seen.add(key)
            result.append(name)
        if len(result) >= limit:
            break
    return result


def _response_error(resp: httpx.Response) -> str:
    """The provider's own error text, without ever echoing the request URL."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - the raw text is the fallback detail
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:300]
        if body.get("message"):
            return str(body["message"])[:300]
    return (resp.text or "")[:300]


def _parse_google_vision(body: dict) -> ReverseImageResult:
    responses = body.get("responses") if isinstance(body, dict) else None
    first = responses[0] if isinstance(responses, list) and responses else {}
    detection = first.get("webDetection") if isinstance(first, dict) else None
    if not isinstance(detection, dict):
        detection = {}

    hits: list[ReverseImageHit] = []
    labels: list[str] = []
    pages: list[str] = []

    for item in detection.get("bestGuessLabels") or []:
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get("label"))
        if label:
            labels.append(label)
            hits.append(ReverseImageHit(_clean_name(label), "best_guess", evidence=label))

    for item in detection.get("webEntities") or []:
        if not isinstance(item, dict):
            continue
        description = _clean_text(item.get("description"))
        if not description:
            continue
        try:
            score = float(item.get("score")) if item.get("score") is not None else None
        except (TypeError, ValueError):
            score = None
        clean = _clean_name(description)
        hits.append(ReverseImageHit(clean, "web_entity", score, description))
        clean_key = normalise_person_name(clean)
        for candidate in _proper_name_candidates(description):
            if normalise_person_name(candidate) != clean_key:
                hits.append(ReverseImageHit(candidate, "web_entity", score, description))

    for page in detection.get("pagesWithMatchingImages") or []:
        if not isinstance(page, dict):
            continue
        title = _clean_text(page.get("pageTitle"))
        url = _clean_text(page.get("url"))
        evidence = " ".join(part for part in (title, url) if part)
        if evidence:
            pages.append(evidence)
        for candidate in _proper_name_candidates(title):
            hits.append(ReverseImageHit(candidate, "page_title", evidence=evidence))

    for field in ("fullMatchingImages", "partialMatchingImages", "visuallySimilarImages"):
        for item in detection.get(field) or []:
            if isinstance(item, dict):
                url = _clean_text(item.get("url"))
                if url:
                    pages.append(url)

    return ReverseImageResult(
        provider="google_vision",
        model=GOOGLE_VISION_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(labels[:10]),
        pages=tuple(dict.fromkeys(pages))[:20],
    )


def _parse_bing_visual(body: dict) -> ReverseImageResult:
    hits: list[ReverseImageHit] = []
    labels: list[str] = []
    pages: list[str] = []

    tags = body.get("tags") if isinstance(body, dict) else None
    for tag in tags or []:
        if not isinstance(tag, dict):
            continue
        for action in tag.get("actions") or []:
            if not isinstance(action, dict):
                continue
            action_type = str(action.get("actionType") or "")
            data = action.get("data") if isinstance(action.get("data"), dict) else {}

            if action_type == "Entity":
                name = _clean_name(
                    data.get("name") or action.get("displayName") or tag.get("displayName")
                )
                evidence = _clean_text(data.get("description") or name)
                if name:
                    hits.append(ReverseImageHit(name, "entity", evidence=evidence))
                continue

            if action_type == "BestRepresentativeQuery":
                query = _clean_text(action.get("displayName"))
                if query:
                    labels.append(query)
                    for candidate in _proper_name_candidates(query):
                        hits.append(ReverseImageHit(candidate, "best_query", evidence=query))
                continue

            values = data.get("value") if isinstance(data.get("value"), list) else []
            if action_type in ("PagesIncluding", "VisualSearch"):
                source = "page_title" if action_type == "PagesIncluding" else "similar_name"
                for item in values[:10]:
                    if not isinstance(item, dict):
                        continue
                    title = _clean_text(item.get("name"))
                    url = _clean_text(item.get("hostPageUrl") or item.get("contentUrl"))
                    evidence = " ".join(part for part in (title, url) if part)
                    if evidence:
                        pages.append(evidence)
                    for candidate in _proper_name_candidates(title):
                        hits.append(ReverseImageHit(candidate, source, evidence=evidence))
            elif action_type in ("RelatedSearches", "DocumentLevelSuggestions"):
                for item in values[:10]:
                    if not isinstance(item, dict):
                        continue
                    query = _clean_text(item.get("displayText") or item.get("text"))
                    if query:
                        labels.append(query)
                        for candidate in _proper_name_candidates(query):
                            hits.append(
                                ReverseImageHit(candidate, "related_search", evidence=query)
                            )

    return ReverseImageResult(
        provider="bing_visual",
        model=BING_VISUAL_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(dict.fromkeys(labels))[:10],
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _google_vision_search(
    image: bytes,
    api_key: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    payload = {
        "requests": [
            {
                "image": {"content": base64.b64encode(image).decode("ascii")},
                "features": [{"type": "WEB_DETECTION", "maxResults": 10}],
                "imageContext": {"languageHints": ["en"]},
            }
        ]
    }
    try:
        resp = await client.post(
            GOOGLE_VISION_URL, params={"key": api_key}, json=payload, timeout=timeout
        )
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        logger.warning("Google Cloud Vision reverse search failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning(
            "Google Cloud Vision reverse search HTTP %s: %s",
            resp.status_code,
            _response_error(resp)[:200],
        )
        return None
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - a non-JSON body carries no usable lead
        logger.warning("Google Cloud Vision reverse search returned a non-JSON body")
        return None
    if isinstance(body, dict) and body.get("error"):
        logger.warning("Google Cloud Vision reverse search error: %s", _response_error(resp)[:200])
        return None
    return _parse_google_vision(body if isinstance(body, dict) else {})


async def _bing_visual_search(
    image: bytes,
    mime: str,
    api_key: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    filename = "player.png" if (mime or "").lower().endswith("png") else "player.jpg"
    files = {"image": (filename, image, mime or "image/jpeg")}
    data = {
        "knowledgeRequest": json.dumps(
            {"imageInfo": {}, "knowledgeRequest": {"enableEntityData": True}}
        )
    }
    headers = {"Ocp-Apim-Subscription-Key": api_key}
    try:
        resp = await client.post(
            BING_VISUAL_SEARCH_URL, files=files, data=data, headers=headers, timeout=timeout
        )
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        logger.warning("Bing Visual Search failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning(
            "Bing Visual Search HTTP %s: %s", resp.status_code, _response_error(resp)[:200]
        )
        return None
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - a non-JSON body carries no usable lead
        logger.warning("Bing Visual Search returned a non-JSON body")
        return None
    return _parse_bing_visual(body if isinstance(body, dict) else {})


async def reverse_image_search(
    image: bytes,
    mime: str,
    provider_keys: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 12.0,
) -> ReverseImageResult | None:
    """Search the web for this photo, or ``None`` when no provider can.

    Never raises. A provider returning no usable lead falls through to the
    next configured provider and finally to ``None``; the caller then uses the
    ordinary vision path exactly as before.
    """
    if not image:
        return None

    own_client = client is None
    http = client or httpx.AsyncClient()
    primary_result: ReverseImageResult | None = None
    try:
        google_key = provider_keys.get("google_vision")
        if google_key:
            result = await _google_vision_search(
                image, google_key, client=http, timeout=timeout
            )
            if result is not None and result.hits:
                return result
            primary_result = result

        bing_key = provider_keys.get("bing_visual")
        if bing_key:
            result = await _bing_visual_search(
                image, mime, bing_key, client=http, timeout=timeout
            )
            if result is not None and result.hits:
                return result
            primary_result = primary_result or result

        return primary_result
    finally:
        if own_client:
            await http.aclose()


def _probe_image() -> bytes:
    """A small valid PNG for proving a reverse-search key."""
    try:
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (320, 80), "white").save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 - a missing Pillow must not block a key probe
        return _MINIMAL_PNG


async def probe_reverse_image(
    provider: str,
    api_key: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """Prove a reverse-search key with the request it will actually serve."""
    if provider not in ("google_vision", "bing_visual"):
        return False, f"Unknown reverse-image provider: {provider}"
    if not api_key:
        return False, "No API key supplied."

    own_client = client is None
    http = client or httpx.AsyncClient()
    image = _probe_image()
    try:
        if provider == "google_vision":
            result = await _google_vision_search(image, api_key, client=http, timeout=timeout)
            detail_ok = "Key accepted - Google Cloud Vision Web Detection responded."
            detail_bad = (
                "Google Cloud Vision rejected the key, or the Vision API is not "
                "enabled for this key's project."
            )
        else:
            result = await _bing_visual_search(
                image, "image/png", api_key, client=http, timeout=timeout
            )
            detail_ok = "Key accepted - Bing Visual Search responded."
            detail_bad = "Bing Visual Search rejected the subscription key."
    finally:
        if own_client:
            await http.aclose()

    if result is not None:
        return True, detail_ok
    return False, detail_bad
