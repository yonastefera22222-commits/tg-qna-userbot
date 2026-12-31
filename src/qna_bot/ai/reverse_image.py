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

Providers are tried fastest-free-first, because every keyed route either
wants a billing account or meters a small free quota:

* Google Lens direct upload (keyless, best effort) - the same Lens upload the
  web page performs, parsed from the results page it redirects to. No
  middleman hop and no quota, so when it answers it is the fastest route;
  from a hosted bot its datacenter address is the one most often captcha'd,
  which is why the attempt is time-boxed.
* SerpApi Google Lens (optional key; the free plan includes 250 searches a
  month) - the file is uploaded to SerpApi and Lens results come back as
  structured JSON. Slower, but their proxies get past the blocks that stop
  the direct upload, so this is the reliable Lens route.
* Google Cloud Vision Web Detection (optional key) - the official API; the
  first 1,000 units a month are free, then $3.50 per 1,000.
* TinEye web search (keyless) - POST the file to TinEye's result API;
  exact-copy matches come back with the pages that carry the photo.
* Baidu graph search (keyless) - upload to Baidu's graph service and read
  the result cards (exact copies and similar images) from the results
  page it returns.
* Bing website visual search (keyless) - the base64 upload bing.com's own
  visual-search page performs, followed by its knowledge request, which
  returns the same tag/action JSON the retired keyed API did (including
  an Entity action when Bing recognises a person).
* Yandex Images CBIR upload (keyless, best effort) - upload, then read the
  hosting-site cards from the results page.

Bing's keyed Visual Search API was retired by Microsoft in August 2025;
the Bing route above uses the bing.com website flow instead, so it needs
no key and no account.

With no route answering, the engine's specialist vision prompt can still
identify a footballer from kit, number, physique, tattoos, boots, and pose,
but only when that evidence is unmistakable. Nothing here uploads the photo
to a temporary public host, and a failed or captcha'd free route is a miss,
never a fabricated match.
"""

from __future__ import annotations

import asyncio
import base64
import html
import io
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

GOOGLE_VISION_URL = "https://vision.googleapis.com/v1/images:annotate"
SERPAPI_IMAGE_URL = "https://serpapi.com/image"
SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"
GOOGLE_LENS_UPLOAD_URL = "https://lens.google.com/upload"
YANDEX_IMAGES_SEARCH_URL = "https://yandex.com.tr/images/search"
TINEYE_RESULT_JSON_URL = "https://tineye.com/api/v1/result_json/"
BAIDU_GRAPH_UPLOAD_URL = "https://graph.baidu.com/upload"
BING_WEB_UPLOAD_URL = "https://www.bing.com/images/search?view=detailv2&iss=sbiupload"
BING_WEB_KNOWLEDGE_URL = "https://www.bing.com/images/api/custom/knowledge"
GOOGLE_VISION_MODEL = "web-detection"
SERPAPI_MODEL = "google-lens"
GOOGLE_LENS_MODEL = "google-lens"
YANDEX_MODEL = "cbir"
TINEYE_MODEL = "result-json"
BAIDU_MODEL = "graph"
BING_WEB_MODEL = "web-visual-search"

#: SerpApi's Image API accepts at most 500 KB. Stay safely under it.
SERPAPI_MAX_IMAGE_BYTES = 490_000

#: Browser-shaped headers for the two keyless web uploads. Without a plausible
#: User-Agent both endpoints answer a captcha page instead of results.
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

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
    # Page titles append the site after a separator ("Bukayo Saka - Wikipedia",
    # "Bukayo Saka | Fandom"). Keeping the suffix makes every such title a
    # different candidate, so the same player's consensus never adds up.
    parts = re.split(r"\s+[-–—|]\s+", text)
    if len(parts) > 1 and 1 <= len(parts[0].split()) <= 4:
        text = parts[0].strip()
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


def _safe_get(value: Any, path: list[int]) -> Any:
    """Walk nested lists by index, returning ``None`` instead of raising."""
    current = value
    for index in path:
        if not isinstance(current, list) or not isinstance(index, int):
            return None
        if index < 0 or index >= len(current):
            return None
        current = current[index]
    return current


def _af_callback_payloads(page: str) -> dict[str, Any]:
    """Every ``AF_initDataCallback`` data array on a Lens results page.

    Lens ships its results as JavaScript calls,
    ``AF_initDataCallback({key: 'ds:0', hash: '…', data: […], …})``.
    Rewriting the three JS keys as JSON strings makes each payload
    parseable; a block that does not match that shape (a consent page, a
    captcha, a redesign) is simply absent here and a miss upstream. The
    classic visual-match layout lives in ``ds:0``, but the AI answer Lens
    now shows for a recognised subject rides in a sibling block, so all
    of them are parsed and handed to the caller.
    """
    payloads: dict[str, Any] = {}
    for script in re.findall(r"<script[^>]*>(.*?)</script>", page or "", re.DOTALL | re.IGNORECASE):
        marker = script.find("AF_initDataCallback(")
        if marker < 0:
            continue
        key_match = re.search(r"key\s*:\s*'(ds:\d+)'", script)
        if key_match is None or key_match.group(1) in payloads:
            continue
        raw = script[marker + len("AF_initDataCallback(") :].strip()
        if raw.endswith(";"):
            raw = raw[:-1].strip()
        if raw.endswith(")"):
            raw = raw[:-1]
        raw = re.sub(
            r"key\s*:\s*'(ds:\d+)'\s*,\s*hash\s*:\s*'(\d+)'\s*,\s*data\s*:",
            r'"key": "\1", "hash": "\2", "data":',
            raw,
            count=1,
        )
        raw = raw.replace("sideChannel:", '"sideChannel":', 1)
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001 - a reshaped page is a miss, not an error
            continue
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if isinstance(data, list):
            payloads[key_match.group(1)] = data
    return payloads


def _lens_prerender(page: str) -> Any:
    """The classic ``ds:0`` prerender array (main match + visual matches)."""
    data = _af_callback_payloads(page).get("ds:0")
    if isinstance(data, list) and len(data) > 1:
        return data[1]
    if isinstance(data, list) and data:
        return data[0]
    return None


def _walk_payload_strings(node: Any, out: list[str], budget: list[int]) -> None:
    """Collect bounded string leaves from a nested payload structure."""
    if budget[0] <= 0:
        return
    budget[0] -= 1
    if isinstance(node, str):
        if 0 < len(node) <= 2000:
            out.append(node)
    elif isinstance(node, list):
        for item in node:
            _walk_payload_strings(item, out, budget)
            if budget[0] <= 0:
                return
    elif isinstance(node, dict):
        for value in node.values():
            _walk_payload_strings(value, out, budget)
            if budget[0] <= 0:
                return


#: Sentence shapes in which Lens's AI answer names the subject. The capture
#: is validated as a plausible player name before it becomes a lead, and the
#: sentence itself is kept as evidence (and football-context text) upstream.
_AI_IDENTITY_RES = (
    re.compile(
        r"(?:this|the) (?:image|photo|picture) (?:shows|features|depicts|is of)\s+"
        r"([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:person|player|man|footballer|soccer player)"
        r"(?: in (?:the )?(?:image|photo|picture))? (?:is|appears to be)\s+"
        r"([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})",
        re.IGNORECASE,
    ),
    re.compile(
        r"pictured (?:is|here is)\s+([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})",
        re.IGNORECASE,
    ),
    re.compile(
        r"([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3}) is an?\s+"
        r"(?:(?:english|spanish|french|german|italian|portuguese|dutch|brazilian|"
        r"argentinian|nigerian|ghanaian|senegalese|cameroonian|moroccan|"
        r"american|mexican|japanese|korean|australian|professional)\s+){0,3}"
        r"(?:footballer|soccer player)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:footballer|soccer player) (?:named|called)\s+"
        r"([A-Z][\w.'’\-]+(?:\s+[A-Z][\w.'’\-]+){0,3})",
        re.IGNORECASE,
    ),
)

_FOOTBALLER_SUBTITLE_RE = re.compile(r"\b(?:footballer|soccer player)\b", re.IGNORECASE)


def _identity_names_from_text(text: str) -> list[tuple[str, str]]:
    """``(name, evidence sentence)`` pairs an AI answer explicitly states."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    flat = re.sub(r"\s+", " ", text or "")
    for pattern in _AI_IDENTITY_RES:
        for match in pattern.finditer(flat):
            capture = match.group(1)
            candidates = [_clean_name(capture), *_proper_name_candidates(capture, limit=3)]
            for candidate in candidates:
                if (
                    candidate
                    and len(candidate.split()) >= 2
                    and is_plausible_player_name(candidate)
                ):
                    key = normalise_person_name(candidate)
                    if not key or key in seen:
                        break
                    seen.add(key)
                    start = flat.rfind(". ", 0, match.start()) + 2
                    end = flat.find(". ", match.end())
                    evidence = flat[start : end if end > 0 else len(flat)].strip()[:220]
                    found.append((candidate, evidence))
                    break
            if len(found) >= 5:
                return found
    return found


def _entity_names_from_payload(node: Any, out: set[str], budget: list[int]) -> None:
    """Names sitting beside a "footballer" subtitle in a payload list.

    Lens's entity header is a name plus a one-line description ("English
    footballer"); when the fixed index paths move, that pairing is still
    recognisable wherever it sits in the nested arrays.
    """
    if budget[0] <= 0:
        return
    budget[0] -= 1
    if isinstance(node, list):
        strings = [item for item in node if isinstance(item, str) and len(item) <= 120]
        if strings and any(_FOOTBALLER_SUBTITLE_RE.search(item) for item in strings):
            for item in strings:
                if _FOOTBALLER_SUBTITLE_RE.search(item):
                    continue
                clean = _clean_name(item)
                if clean and len(clean.split()) >= 2 and is_plausible_player_name(clean):
                    out.add(clean)
        for item in node:
            _entity_names_from_payload(item, out, budget)
            if budget[0] <= 0:
                return
    elif isinstance(node, dict):
        for value in node.values():
            _entity_names_from_payload(value, out, budget)
            if budget[0] <= 0:
                return


def _page_visible_text(page: str) -> str:
    """The rendered text of a results page, scripts and styles removed."""
    text = re.sub(
        r"<script.*?</script>|<style.*?</style>",
        " ",
        page or "",
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text))


def _parse_google_lens_html(page: str) -> ReverseImageResult:
    """Main match and visual matches from a Lens results page."""
    hits: list[ReverseImageHit] = []
    labels: list[str] = []
    pages: list[str] = []
    prerender = _lens_prerender(page)

    def add_title(title: Any, source: str, url: Any = "") -> None:
        cleaned = _clean_text(title)
        link = _clean_text(url)
        evidence = " ".join(part for part in (cleaned, link) if part)
        if evidence:
            pages.append(evidence)
        clean = _clean_name(cleaned)
        if clean and is_plausible_player_name(clean):
            hits.append(ReverseImageHit(clean, source, evidence=evidence))
        for candidate in _proper_name_candidates(cleaned):
            hits.append(ReverseImageHit(candidate, source, evidence=evidence))

    if prerender is not None:
        main_title = _safe_get(prerender, [0, 1, 8, 12, 0, 0, 0])
        if isinstance(main_title, str) and main_title.strip():
            labels.append(_clean_text(main_title))
            add_title(main_title, "best_guess", _safe_get(prerender, [0, 1, 8, 12, 0, 2, 0, 4]))
            visual = _safe_get(prerender, [1, 1, 8, 8, 0, 12])
        else:
            visual = _safe_get(prerender, [0, 1, 8, 8, 0, 12])
        if isinstance(visual, list):
            for match in visual[:15]:
                add_title(_safe_get(match, [3]), "page_title", _safe_get(match, [5]))

    # The AI answer Lens now leads with for a recognised subject ("This
    # image shows Bukayo Saka, an English footballer...") is the strongest
    # lead on the page - stronger than the kit/product matches below it,
    # which is all a titles-only parse ever saw. It rides in the payload
    # blocks and in the rendered text; collect both, plus any entity
    # header (name beside a footballer subtitle) whose fixed path moved.
    payloads = _af_callback_payloads(page)
    texts: list[str] = []
    budget = [40000]
    for data in payloads.values():
        _walk_payload_strings(data, texts, budget)
    ai_names: dict[str, tuple[str, str]] = {}
    for text in texts:
        if len(text) < 40:
            continue
        for name, evidence in _identity_names_from_text(text):
            ai_names.setdefault(normalise_person_name(name), (name, evidence))
    for name, evidence in _identity_names_from_text(_page_visible_text(page)):
        ai_names.setdefault(normalise_person_name(name), (name, evidence))
    for name, evidence in list(ai_names.values())[:5]:
        hits.append(ReverseImageHit(name, "lens_ai", 0.8, evidence))
        if evidence:
            labels.append(evidence)

    entity_names: set[str] = set()
    entity_budget = [40000]
    for data in payloads.values():
        _entity_names_from_payload(data, entity_names, entity_budget)
    for name in sorted(entity_names)[:5]:
        if normalise_person_name(name) in ai_names:
            continue
        hits.append(ReverseImageHit(name, "entity", evidence=name))
        labels.append(name)

    return ReverseImageResult(
        provider="google_lens",
        model=GOOGLE_LENS_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(dict.fromkeys(labels))[:10],
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _google_lens_search(
    image: bytes,
    mime: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """Keyless Lens upload: POST the file, then read the redirect target."""
    filename = "player.png" if (mime or "").lower().endswith("png") else "player.jpg"
    # The consent cookie stops EU consent redirects replacing the results
    # payload with an interstitial the parser can only read as "no match".
    headers = {
        **_BROWSER_HEADERS,
        "Referer": "https://lens.google.com/",
        "Cookie": "CONSENT=YES+",
    }
    try:
        # ep/st/vpw/vph are the parameters the real Lens web upload sends
        # (upload-by-bytes entry point, start time, viewport); a bare form
        # POST is increasingly answered with an interstitial instead of
        # results, which used to parse as a silent "no match".
        resp = await client.post(
            GOOGLE_LENS_UPLOAD_URL,
            params={
                "hl": "en",
                "gl": "us",
                "ep": "fntpubb",
                "st": str(int(time.time() * 1000)),
                "vpw": "1920",
                "vph": "1080",
            },
            files={"encoded_image": (filename, image, mime or "image/jpeg")},
            data={"image_content": ""},
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if not location:
                return None
            resp = await client.get(
                urljoin(str(resp.url), location),
                headers=headers,
                timeout=timeout,
                follow_redirects=True,
            )
    except Exception as exc:  # noqa: BLE001 - a blocked upload is a miss, not an error
        logger.warning("Google Lens direct upload failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("Google Lens direct upload HTTP %s", resp.status_code)
        return None
    result = _parse_google_lens_html(resp.text)
    if not result.hits and not result.labels:
        # An empty parse is ambiguous - a genuine no-match, a captcha/sorry
        # page, a consent interstitial, or a JS-required shell all look the
        # same to the parser. Name the shape in the log so a blocked keyless
        # route is diagnosable instead of silent. Query strings are dropped:
        # they can carry per-request tokens.
        final = urlparse(str(resp.url))
        lowered = (resp.text or "")[:50000].lower()
        blocked = any(
            marker in lowered
            for marker in (
                "/sorry/",
                "unusual traffic",
                "captcha",
                "consent.google",
                "enablejs",
                "enable javascript",
            )
        )
        logger.warning(
            "Google Lens direct upload returned no results (status=%s, "
            "final=https://%s%s, page=%d chars, looks_blocked=%s); from a "
            "hosted server this almost always means Google blocked the "
            "keyless upload - the reliable free route then needs a SerpApi key",
            resp.status_code,
            final.netloc,
            final.path,
            len(resp.text or ""),
            blocked,
        )
    return result


def _yandex_cbir_id(body: Any) -> str:
    """The CBIR id from a Yandex upload answer, however it is nested."""
    if isinstance(body, dict):
        for key in ("cbir_id", "cbirId"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value
        url = ""
        blocks = body.get("blocks")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    params = block.get("params")
                    if isinstance(params, dict) and isinstance(params.get("url"), str):
                        url = params["url"]
                        break
        if url:
            found = parse_qs(url.split("?", 1)[-1]).get("cbir_id")
            if found and found[0]:
                return found[0]
        for value in body.values():
            found = _yandex_cbir_id(value)
            if found:
                return found
    elif isinstance(body, list):
        for value in body:
            found = _yandex_cbir_id(value)
            if found:
                return found
    return ""


def _parse_yandex_html(page: str) -> ReverseImageResult:
    """Hosting-site cards and tags from a Yandex CBIR results page.

    The page carries its state as HTML-escaped JSON in ``data-state``
    attributes; ``initialState.cbirSites.sites`` holds the pages hosting this
    image (title + URL) and ``cbirTags`` the labels Yandex detected.
    """
    hits: list[ReverseImageHit] = []
    labels: list[str] = []
    pages: list[str] = []

    for attr in re.findall(r'data-state="([^"]+)"', page or ""):
        try:
            state = json.loads(html.unescape(attr)).get("initialState")
        except Exception:  # noqa: BLE001 - one bad blob must not sink the rest
            continue
        if not isinstance(state, dict):
            continue

        sites_box = state.get("cbirSites")
        sites = sites_box.get("sites") if isinstance(sites_box, dict) else None
        if isinstance(sites, list):
            for site in sites[:15]:
                if not isinstance(site, dict):
                    continue
                title = _clean_text(site.get("title") or site.get("domain"))
                url = _clean_text(site.get("url"))
                evidence = " ".join(part for part in (title, url) if part)
                if evidence:
                    pages.append(evidence)
                for candidate in _proper_name_candidates(title):
                    hits.append(ReverseImageHit(candidate, "page_title", evidence=evidence))

        tags_box = state.get("cbirTags")
        tags = tags_box.get("tags") if isinstance(tags_box, dict) else None
        if isinstance(tags, list):
            for tag in tags[:15]:
                text = ""
                if isinstance(tag, str):
                    text = _clean_text(tag)
                elif isinstance(tag, dict):
                    text = _clean_text(tag.get("text") or tag.get("name") or tag.get("title"))
                if not text:
                    continue
                labels.append(text)
                for candidate in _proper_name_candidates(text):
                    hits.append(ReverseImageHit(candidate, "related_search", evidence=text))
        if hits:
            break

    return ReverseImageResult(
        provider="yandex_images",
        model=YANDEX_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(dict.fromkeys(labels))[:10],
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _yandex_search(
    image: bytes,
    mime: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """Keyless Yandex search-by-image: upload for a CBIR id, then read sites."""
    filename = "player.png" if (mime or "").lower().endswith("png") else "player.jpg"
    headers = {**_BROWSER_HEADERS, "Referer": "https://yandex.com.tr/images/"}
    params = {
        "rpt": "imageview",
        "format": "json",
        "request": '{"blocks":[{"block":"b-page_type_search-by-image__link"}]}',
    }
    try:
        resp = await client.post(
            YANDEX_IMAGES_SEARCH_URL,
            params=params,
            files={"upfile": (filename, image, mime or "image/jpeg")},
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning("Yandex image upload HTTP %s", resp.status_code)
            return None
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 - a captcha page is not JSON, and not a match
            return None

        results_url = ""
        blocks = body.get("blocks") if isinstance(body, dict) else None
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    block_params = block.get("params")
                    if isinstance(block_params, dict) and isinstance(
                        block_params.get("url"), str
                    ):
                        found = block_params["url"]
                        results_url = (
                            found
                            if found.startswith("http")
                            else f"{YANDEX_IMAGES_SEARCH_URL}?{found.lstrip('?')}"
                        )
                        break
        if not results_url:
            cbir_id = _yandex_cbir_id(body)
            if not cbir_id:
                return None
            results_url = f"{YANDEX_IMAGES_SEARCH_URL}?cbir_id={quote(cbir_id)}&rpt=imageview"

        resp = await client.get(
            results_url, headers=headers, timeout=timeout, follow_redirects=True
        )
    except Exception as exc:  # noqa: BLE001 - a blocked upload is a miss, not an error
        logger.warning("Yandex reverse search failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("Yandex reverse search HTTP %s", resp.status_code)
        return None
    return _parse_yandex_html(resp.text)


def _serpapi_image_bytes(image: bytes, mime: str) -> tuple[bytes, str] | None:
    """The photo within SerpApi's 500 KB upload limit, shrunk if needed."""
    if image and len(image) <= SERPAPI_MAX_IMAGE_BYTES:
        return image, mime or "image/jpeg"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image)) as opened:
            picture = opened.convert("RGB")
    except Exception:  # noqa: BLE001 - an unreadable photo cannot be uploaded
        return None
    for edge, quality in ((1024, 80), (1024, 65), (800, 65), (640, 60)):
        candidate = picture.copy()
        candidate.thumbnail((edge, edge))
        buffer = io.BytesIO()
        candidate.save(buffer, format="JPEG", quality=quality, optimize=True)
        data = buffer.getvalue()
        if len(data) <= SERPAPI_MAX_IMAGE_BYTES:
            return data, "image/jpeg"
    return None


def _parse_serpapi_lens(body: dict) -> ReverseImageResult:
    hits: list[ReverseImageHit] = []
    labels: list[str] = []
    pages: list[str] = []

    def add_item(item: Any, source: str) -> None:
        if not isinstance(item, dict):
            return
        title = _clean_text(item.get("title") or item.get("name"))
        link = _clean_text(item.get("link") or item.get("url"))
        snippet = _clean_text(item.get("snippet"))
        evidence = " ".join(part for part in (title, link, snippet) if part)
        if evidence:
            pages.append(evidence)
        # One hit per name per item: the cleaned title and the extracted
        # proper-name candidate are usually the same name, and counting both
        # let a single page saturate a source cap on its own.
        seen_in_item: set[tuple[str, str]] = set()

        def add_hit(name: str, hit_source: str) -> None:
            key = (normalise_person_name(name), hit_source)
            if key[0] and key not in seen_in_item:
                seen_in_item.add(key)
                hits.append(ReverseImageHit(name, hit_source, evidence=evidence))

        clean = _clean_name(title)
        if clean and is_plausible_player_name(clean):
            add_hit(clean, source)
        for candidate in _proper_name_candidates(title):
            add_hit(candidate, source)
        query = _clean_text(item.get("query"))
        if query:
            labels.append(query)
            clean_query = _clean_name(query)
            if clean_query and is_plausible_player_name(clean_query):
                hits.append(ReverseImageHit(clean_query, "best_query", evidence=query))
        # Lens flags results that are the same image, not merely similar.
        # That is the strongest lead a visual match can carry, so it also
        # counts as an entity hit for the cleaned name.
        if item.get("exact_matches") is True and clean and is_plausible_player_name(clean):
            hits.append(ReverseImageHit(clean, "entity", evidence=evidence))

    for key, source in (
        ("exact_matches", "page_title"),
        # Visual matches are web pages Lens matched, not just lookalike
        # thumbnails: their titles carry the same weight as page titles.
        ("visual_matches", "page_title"),
        ("related_content", "related_search"),
        ("organic_results", "page_title"),
    ):
        items = body.get(key) if isinstance(body, dict) else None
        if isinstance(items, list):
            for item in items[:15]:
                add_item(item, source)

    # The knowledge graph is Google's own "who that is" header for the
    # picture - the entity Lens recognised, before any page-title
    # consensus. It was going unread entirely.
    knowledge_graph = body.get("knowledge_graph") if isinstance(body, dict) else None
    kg_items = (
        knowledge_graph
        if isinstance(knowledge_graph, list)
        else [knowledge_graph]
        if isinstance(knowledge_graph, dict)
        else []
    )
    for item in kg_items[:5]:
        if not isinstance(item, dict):
            continue
        title = _clean_text(item.get("title") or item.get("name") or item.get("query"))
        link = _clean_text(item.get("link") or item.get("url"))
        if title:
            labels.append(title)
        clean = _clean_name(title)
        if clean and is_plausible_player_name(clean):
            evidence = " ".join(part for part in (title, link) if part)
            hits.append(ReverseImageHit(clean, "entity", evidence=evidence))

    # An AI answer, when SerpApi returns one, names the subject outright;
    # the field name has shifted before, so look under the known keys and
    # keep only sentences that explicitly identify someone.
    if isinstance(body, dict):
        ai_texts: list[str] = []
        ai_budget = [4000]
        for key in ("ai_overview", "ai_mode", "ai_answer"):
            _walk_payload_strings(body.get(key), ai_texts, ai_budget)
        seen_ai: set[str] = set()
        for text in ai_texts:
            if len(text) < 40:
                continue
            for name, evidence in _identity_names_from_text(text):
                key = normalise_person_name(name)
                if not key or key in seen_ai:
                    continue
                seen_ai.add(key)
                hits.append(ReverseImageHit(name, "lens_ai", 0.8, evidence))
                if evidence:
                    labels.append(evidence)

    return ReverseImageResult(
        provider="serpapi_lens",
        model=SERPAPI_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(dict.fromkeys(labels))[:10],
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _serpapi_lens_search(
    image: bytes,
    mime: str,
    api_key: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """SerpApi Google Lens: free Image API upload, then Lens searches.

    The upload itself is not metered; each search costs one credit on the
    free plan (250/month). A weak ``type=all`` answer (no exact-match flag
    and no related-search query) earns one ``type=exact_matches`` search -
    the pages carrying this very image - and the two are merged. Strong
    answers stay at one credit.
    """
    prepared = _serpapi_image_bytes(image, mime)
    if prepared is None:
        return None
    data_bytes, data_mime = prepared
    filename = "player.png" if data_mime.lower().endswith("png") else "player.jpg"
    try:
        upload = await client.post(
            SERPAPI_IMAGE_URL,
            files={"image": (filename, data_bytes, data_mime)},
            data={"api_key": api_key},
            timeout=max(timeout, 15.0),
        )
        if upload.status_code != 200:
            logger.warning(
                "SerpApi image upload HTTP %s: %s",
                upload.status_code,
                _response_error(upload)[:200],
            )
            return None
        try:
            image_id = upload.json().get("image_id")
        except Exception:  # noqa: BLE001 - a non-JSON upload answer carries no id
            return None
        if not isinstance(image_id, str) or not image_id:
            return None

        async def run_search(search_type: str) -> ReverseImageResult | None:
            resp = await client.get(
                SERPAPI_SEARCH_URL,
                params={
                    "engine": "google_lens",
                    "api_key": api_key,
                    "image_id": image_id,
                    "type": search_type,
                    "hl": "en",
                },
                # A Lens scrape routinely takes longer than a chat call.
                timeout=max(timeout, 30.0),
            )
            if resp.status_code != 200:
                logger.warning(
                    "SerpApi Google Lens (%s) HTTP %s: %s",
                    search_type,
                    resp.status_code,
                    _response_error(resp)[:200],
                )
                return None
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001 - a non-JSON body carries no usable lead
                return None
            if isinstance(body, dict) and body.get("error"):
                logger.warning(
                    "SerpApi Google Lens (%s) error: %s",
                    search_type,
                    _response_error(resp)[:200],
                )
                return None
            return _parse_serpapi_lens(body if isinstance(body, dict) else {})

        result = await run_search("all")
        if result is None:
            return None
        weak = not any(hit.source in ("entity", "best_query") for hit in result.hits)
        if weak:
            try:
                exact = await run_search("exact_matches")
            except Exception:  # noqa: BLE001 - the first answer still stands
                exact = None
            if exact is not None:
                seen = {(normalise_person_name(h.name), h.source) for h in result.hits}
                merged_hits = tuple(result.hits) + tuple(
                    h
                    for h in exact.hits
                    if (normalise_person_name(h.name), h.source) not in seen
                )
                result = ReverseImageResult(
                    provider=result.provider,
                    model=result.model,
                    hits=merged_hits[:60],
                    labels=tuple(dict.fromkeys((*result.labels, *exact.labels)))[:10],
                    pages=tuple(dict.fromkeys((*result.pages, *exact.pages)))[:20],
                )
        return result
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        # The key rides in the query string, so sanitise before logging.
        detail = str(exc).replace(api_key, "***")[:200] if api_key else ""
        logger.warning("SerpApi Google Lens failed (%s): %s", type(exc).__name__, detail)
        return None


def _slug_name_candidates(url: str, *, limit: int = 6) -> list[str]:
    """Name-shaped candidates hidden in a result URL's slug.

    Exact-copy engines (TinEye, Baidu) return page URLs rather than page
    titles, and the slug usually carries the subject (".../bukayo-saka-
    celebrates-goal.html"). Slug tokens are lowercase, so sliding 2-3
    token windows are title-cased and shape-checked one by one.
    """
    tokens = [token for token in re.findall(r"[A-Za-z]+", urlparse(url or "").path) if len(token) >= 2]
    out: list[str] = []
    seen: set[str] = set()
    for size in (2, 3):
        for start in range(len(tokens) - size + 1):
            candidate = " ".join(token.title() for token in tokens[start : start + size])
            if not is_plausible_player_name(candidate):
                continue
            key = normalise_person_name(candidate)
            if key and key not in seen:
                seen.add(key)
                out.append(candidate)
                if len(out) >= limit:
                    return out
    return out


def _parse_tineye_result_json(body: dict) -> ReverseImageResult:
    """Exact-copy matches from TinEye's web result JSON."""
    hits: list[ReverseImageHit] = []
    pages: list[str] = []
    matches = body.get("matches") if isinstance(body, dict) else None
    if not isinstance(matches, list):
        matches = []
    for match in matches[:15]:
        if not isinstance(match, dict):
            continue
        backlinks = match.get("backlinks")
        first = (
            backlinks[0]
            if isinstance(backlinks, list) and backlinks and isinstance(backlinks[0], dict)
            else {}
        )
        page_url = _clean_text(first.get("backlink") or match.get("url") or "")
        image_url = _clean_text(first.get("url") or match.get("image_url") or "")
        domain = _clean_text(match.get("domain"))
        evidence = " ".join(part for part in (domain, page_url) if part)
        if evidence:
            pages.append(evidence)
        seen: set[tuple[str, str]] = set()
        for candidate in _slug_name_candidates(page_url) + _slug_name_candidates(image_url):
            key = (normalise_person_name(candidate), "page_title")
            if key[0] and key not in seen:
                seen.add(key)
                hits.append(ReverseImageHit(candidate, "page_title", evidence=evidence))
    return ReverseImageResult(
        provider="tineye_web",
        model=TINEYE_MODEL,
        hits=tuple(hits[:60]),
        labels=(),
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _tineye_search(
    image: bytes,
    mime: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """Keyless TinEye web search: POST the file to its result-JSON endpoint."""
    filename = "player.png" if (mime or "").lower().endswith("png") else "player.jpg"
    try:
        resp = await client.post(
            TINEYE_RESULT_JSON_URL,
            data={"sort": "score", "order": "desc", "page": "1"},
            files={"image": (filename, image, mime or "image/jpeg")},
            headers=_BROWSER_HEADERS,
            timeout=timeout,
            follow_redirects=True,
        )
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        logger.warning("TinEye web search failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("TinEye web search HTTP %s", resp.status_code)
        return None
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - a non-JSON body carries no usable lead
        logger.warning("TinEye web search returned a non-JSON body")
        return None
    result = _parse_tineye_result_json(body if isinstance(body, dict) else {})
    if not result.hits:
        logger.warning(
            "TinEye web search returned no usable matches (page=%d chars)",
            len(resp.text or ""),
        )
    return result


def _baidu_card_data(page: str) -> list[dict]:
    """The ``window.cardData`` card list embedded in a Baidu graph page."""
    for script in re.findall(r"<script[^>]*>(.*?)</script>", page or "", re.DOTALL | re.IGNORECASE):
        if "window.cardData" not in script:
            continue
        start = script.find("[")
        end = script.rfind("]") + 1
        if start < 0 or end <= start:
            continue
        try:
            data = json.loads(script[start:end])
        except Exception:  # noqa: BLE001 - a reshaped page is a miss, not an error
            continue
        if isinstance(data, list):
            return [card for card in data if isinstance(card, dict)]
    return []


def _baidu_item_hits(
    item: dict, hits: list[ReverseImageHit], pages: list[str], *, exact: bool = False
) -> None:
    title_raw = item.get("title")
    if isinstance(title_raw, list):
        title_raw = next((part for part in title_raw if isinstance(part, str)), "")
    title = _clean_text(title_raw)
    url = _clean_text(item.get("url") or item.get("fromUrl") or "")
    evidence = " ".join(part for part in (title, url) if part)
    if evidence:
        pages.append(evidence)
    seen: set[tuple[str, str]] = set()

    def add(name: str, source: str) -> None:
        key = (normalise_person_name(name), source)
        if key[0] and key not in seen:
            seen.add(key)
            hits.append(ReverseImageHit(name, source, evidence=evidence))

    clean = _clean_name(title)
    if clean and is_plausible_player_name(clean):
        add(clean, "page_title")
        if exact:
            add(clean, "entity")
    for candidate in _proper_name_candidates(title):
        add(candidate, "page_title")
        if exact:
            # An exact-copy page is strong evidence its title names the
            # subject, so the candidate there counts as an entity lead.
            add(candidate, "entity")
    for candidate in _slug_name_candidates(url):
        add(candidate, "page_title")


async def _baidu_graph_search(
    image: bytes,
    mime: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """Keyless Baidu graph search: upload, then read the cardData page."""
    filename = "player.png" if (mime or "").lower().endswith("png") else "player.jpg"
    try:
        upload = await client.post(
            BAIDU_GRAPH_UPLOAD_URL,
            headers={**_BROWSER_HEADERS, "Acs-Token": ""},
            data={"from": "pc"},
            files={"image": (filename, image, mime or "image/jpeg")},
            timeout=timeout,
            follow_redirects=True,
        )
        if upload.status_code != 200:
            logger.warning("Baidu graph upload HTTP %s", upload.status_code)
            return None
        try:
            body = upload.json()
        except Exception:  # noqa: BLE001 - a non-JSON upload answer carries no lead
            logger.warning("Baidu graph upload returned a non-JSON body")
            return None
        data = body.get("data") if isinstance(body, dict) else None
        data_url = data.get("url") if isinstance(data, dict) else None
        if not isinstance(data_url, str) or not data_url:
            logger.warning("Baidu graph upload carried no results URL")
            return None
        page = await client.get(
            data_url, headers=_BROWSER_HEADERS, timeout=timeout, follow_redirects=True
        )
        if page.status_code != 200:
            logger.warning("Baidu graph results page HTTP %s", page.status_code)
            return None
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        logger.warning("Baidu graph search failed (%s)", type(exc).__name__)
        return None

    hits: list[ReverseImageHit] = []
    pages: list[str] = []
    same_items: list[dict] = []
    for card in _baidu_card_data(page.text):
        card_name = card.get("cardName")
        tpl = card.get("tplData") if isinstance(card.get("tplData"), dict) else {}
        if card_name == "noresult":
            return ReverseImageResult(
                provider="baidu_graph", model=BAIDU_MODEL, hits=(), labels=(), pages=()
            )
        if card_name == "same":
            items = tpl.get("list")
            if isinstance(items, list):
                same_items.extend(item for item in items if isinstance(item, dict))
        elif card_name == "simipic":
            first_url = tpl.get("firstUrl")
            if isinstance(first_url, str) and first_url:
                try:
                    resp = await client.get(
                        httpx.URL("https://graph.baidu.com").join(first_url),
                        headers=_BROWSER_HEADERS,
                        timeout=timeout,
                        follow_redirects=True,
                    )
                    if resp.status_code == 200:
                        payload = resp.json()
                        inner = payload.get("data") if isinstance(payload, dict) else None
                        items = inner.get("list") if isinstance(inner, dict) else None
                        if isinstance(items, list):
                            for item in items[:15]:
                                if isinstance(item, dict):
                                    _baidu_item_hits(item, hits, pages)
                except Exception as exc:  # noqa: BLE001 - similar results are a bonus
                    logger.warning("Baidu graph similar-results fetch failed (%s)", type(exc).__name__)
    for item in same_items[:15]:
        _baidu_item_hits(item, hits, pages, exact=True)

    result = ReverseImageResult(
        provider="baidu_graph",
        model=BAIDU_MODEL,
        hits=tuple(hits[:60]),
        labels=(),
        pages=tuple(dict.fromkeys(pages))[:20],
    )
    if not result.hits:
        logger.warning("Baidu graph search returned no usable matches")
    return result


#: The XOR key Bing's web visual-search signature is encoded with. The
#: knowledge endpoint refuses an unsigned request from an uploaded image;
#: decoding the page's own signature the way the web client does is what
#: lets the follow-up call through. (Same scheme PicImageSearch uses.)
_BING_SIGNATURE_KEY = (
    "AAAAC3NzaC1lZDI1NTE5AAAAIGd3gMN2v1KRLBGmotz7jbQYF8PaB+Jpe6iVf2YIeN5b"
)


def _bing_decrypt_signature(raw: str) -> str:
    """Decode a Bing image signature (``version|encrypted|timestamp``)."""
    parts = (raw or "").split("|")
    if len(parts) != 3:
        return raw
    version, encrypted, timestamp = parts
    try:
        decoded = base64.b64decode(encrypted)
        chars = [
            chr((byte ^ ord(_BING_SIGNATURE_KEY[index % len(_BING_SIGNATURE_KEY)])) - 3)
            for index, byte in enumerate(decoded)
        ]
    except Exception:  # noqa: BLE001 - an undecodable signature is sent as-is
        return raw
    return f"{version}|{''.join(chars)}|{timestamp}"


def _parse_bing_web_knowledge(body: dict) -> ReverseImageResult:
    """Tags/actions from Bing's web knowledge endpoint (the old API shape)."""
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
        provider="bing_web",
        model=BING_WEB_MODEL,
        hits=tuple(hits[:60]),
        labels=tuple(dict.fromkeys(labels))[:10],
        pages=tuple(dict.fromkeys(pages))[:20],
    )


async def _bing_web_search(
    image: bytes,
    mime: str,
    *,
    client: httpx.AsyncClient,
    timeout: float,
) -> ReverseImageResult | None:
    """Keyless Bing web visual search: base64 upload, then knowledge call.

    This is the flow bing.com's own visual-search page performs (the
    keyed Azure API was retired in August 2025; the website still works):
    upload the image for a BCID + session key + signature, then POST the
    knowledge request that returns tags/actions JSON.
    """
    headers = {**_BROWSER_HEADERS, "Referer": "https://www.bing.com/images"}
    try:
        # The website form is multipart (the reference implementations
        # send files=, not a urlencoded body), and the answer is a
        # redirect to the results page carrying the session key, BCID
        # and signature - redirects must be followed or the 302 itself
        # is all we get back.
        upload = await client.post(
            BING_WEB_UPLOAD_URL,
            files={
                "cbir": (None, "sbi"),
                "imageBin": (None, base64.b64encode(image).decode("ascii")),
            },
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
        if upload.status_code != 200:
            logger.warning("Bing web visual-search upload HTTP %s", upload.status_code)
            return None
        text = upload.text or ""
        skey_match = re.search(r"skey=([^&\s\"']+)", text)
        bcid_match = re.search(r"(bcid_[A-Za-z0-9.\-]+)", text)
        if skey_match is None or bcid_match is None:
            logger.warning(
                "Bing web visual-search upload page carried no session/BCID "
                "(status=%s, page=%d chars)",
                upload.status_code,
                len(text),
            )
            return None
        bcid = bcid_match.group(1)
        knowledge_headers = {
            **headers,
            "Referer": f"https://www.bing.com/images/search?insightsToken={bcid}",
        }
        signature_match = re.search(r"imageSignature&quot;:&quot;(.+?)&quot;", text) or re.search(
            r'"imageSignature":"(.+?)"', text
        )
        if signature_match is not None:
            knowledge_headers["X-Image-Knowledge-Signature"] = _bing_decrypt_signature(
                signature_match.group(1)
            )
        # The upload session's cookies make the knowledge endpoint
        # answer with the HTML results page instead of its JSON; the
        # maintained implementations drop them before this call.
        client.cookies.clear()
        resp = await client.post(
            BING_WEB_KNOWLEDGE_URL,
            params={
                "rshighlight": "true",
                "textDecorations": "true",
                "internalFeatures": "similarproducts,share",
                "nbl": "1",
                "skey": skey_match.group(1),
                "safeSearch": "off",
                "mkt": "en-us",
                "setLang": "en-us",
                "iss": "SBIUPLOADGET",
                "IID": "idpins",
                "SFX": "1",
                "insightsToken": bcid,
            },
            headers=knowledge_headers,
            files={
                "knowledgeRequest": (
                    None,
                    json.dumps({"imageInfo": {"imageInsightsToken": bcid, "source": "Gallery"}}),
                    "application/json",
                )
            },
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning("Bing web knowledge request HTTP %s", resp.status_code)
            return None
        body = resp.json()
    except Exception as exc:  # noqa: BLE001 - a failed lead must not break an answer
        logger.warning("Bing web visual search failed (%s)", type(exc).__name__)
        return None
    result = _parse_bing_web_knowledge(body if isinstance(body, dict) else {})
    if not result.hits:
        logger.warning("Bing web visual search returned no usable leads")
    return result


async def reverse_image_search(
    image: bytes,
    mime: str,
    provider_keys: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 12.0,
) -> ReverseImageResult | None:
    """Search the web for this photo, fastest free route first.

    Never raises. Order: the keyless Google Lens direct upload (the same
    Lens results SerpApi scrapes, but without the middleman hop or its
    250/month quota), SerpApi Google Lens when its key is saved (their
    proxies get past blocks that stop the direct upload, at the cost of
    speed), Google Cloud Vision Web Detection when its key is saved (the
    official API; first 1,000/month free), then the keyless routes that
    need no account at all — TinEye (exact copies with backlink pages),
    Baidu graph, Bing's website visual search (the keyed Azure API was
    retired in August 2025; the website upload flow still runs), and
    finally Yandex. A route returning no usable lead falls through to
    the next; the first result with hits wins, and if none has hits the
    first result itself is returned so labels/pages still reach the
    vision check. The caller falls back to the ordinary vision path
    exactly as before when this returns ``None``.
    """
    if not image:
        return None

    own_client = client is None
    http = client or httpx.AsyncClient()
    first_result: ReverseImageResult | None = None

    async def attempt(
        awaitable, *, budget: float | None = None
    ) -> ReverseImageResult | None:
        nonlocal first_result
        try:
            if budget is None:
                result = await awaitable
            else:
                # A multi-request route gets ONE total budget, not a fresh
                # timeout per request: without this, Baidu (upload + page +
                # similar) or Bing (upload + knowledge) could each burn
                # several timeouts before the chain ever reached Yandex.
                result = await asyncio.wait_for(awaitable, timeout=budget)
        except TimeoutError:
            logger.warning(
                "Reverse-image route exceeded its %.1fs budget; trying the next route",
                budget,
            )
            return None
        if result is not None:
            logger.info(
                "Reverse-image route %s returned %d hit(s)",
                result.provider,
                len(result.hits),
            )
        if result is not None and result.hits:
            return result
        if first_result is None:
            first_result = result
        return None

    try:
        # Direct Lens first: it is the same search SerpApi sells, minus the
        # upload-to-them-then-wait hop and the monthly quota, so a photo it
        # can answer is answered in the time of two requests. It runs from a
        # hosted bot, though, so its address is the one most likely to be
        # captcha'd; keep the attempt time-boxed and let a block fall
        # through quickly to SerpApi instead of stalling the answer. An
        # empty direct result does not prove Lens itself has nothing - a
        # blocked upload parses to the same emptiness - so SerpApi still
        # runs after it.
        free_timeout = min(timeout, 8.0)
        hit = await attempt(
            _google_lens_search(image, mime, client=http, timeout=free_timeout),
            budget=free_timeout,
        )
        if hit is not None:
            return hit

        serpapi_key = provider_keys.get("serpapi_lens")
        if serpapi_key:
            hit = await attempt(
                _serpapi_lens_search(image, mime, serpapi_key, client=http, timeout=timeout)
            )
            if hit is not None:
                return hit

        google_key = provider_keys.get("google_vision")
        if google_key:
            hit = await attempt(
                _google_vision_search(image, google_key, client=http, timeout=timeout)
            )
            if hit is not None:
                return hit

        # Keyless routes that need no account and no saved key, on
        # different networks and indexes than Lens: TinEye finds exact
        # copies of the photo (its backlink pages name the subject in the
        # slug), Baidu graph returns its own cardData result page, and
        # Bing's website visual search returns the same tag/action JSON
        # the retired API did — including Entity actions, which is how
        # Bing names a recognised person. They run after the keyed routes
        # because those are faster when present, and before Yandex
        # because Yandex's captcha wall is the worst of the lot.
        hit = await attempt(
            _tineye_search(image, mime, client=http, timeout=free_timeout),
            budget=free_timeout,
        )
        if hit is not None:
            return hit

        hit = await attempt(
            _baidu_graph_search(image, mime, client=http, timeout=free_timeout),
            budget=free_timeout,
        )
        if hit is not None:
            return hit

        hit = await attempt(
            _bing_web_search(image, mime, client=http, timeout=free_timeout),
            budget=free_timeout,
        )
        if hit is not None:
            return hit

        hit = await attempt(
            _yandex_search(image, mime, client=http, timeout=free_timeout),
            budget=free_timeout,
        )
        if hit is not None:
            return hit

        return first_result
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
    if provider not in ("google_vision", "serpapi_lens"):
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
        elif provider == "serpapi_lens":
            result = await _serpapi_lens_search(
                image, "image/png", api_key, client=http, timeout=timeout
            )
            detail_ok = "Key accepted - SerpApi Google Lens responded."
            detail_bad = "SerpApi rejected the key, or the free searches are used up."
    finally:
        if own_client:
            await http.aclose()

    if result is not None:
        return True, detail_ok
    return False, detail_bad
