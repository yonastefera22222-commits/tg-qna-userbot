"""Censored footballer photos: reverse-image search, scoped player answers.

The feature being pinned here is deliberately narrow. A host posts a
professional footballer with the face scribbled out and expects the name. The
bot may use reverse-image leads and visible non-face evidence, but it must
never turn into a general celebrity/private-person identifier, and a weak
match must fall through to the ordinary photo answer instead of posting a
confident wrong name.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import os
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from qna_bot.ai import engine as engine_module
from qna_bot.ai.engine import AIEngine
from qna_bot.ai.providers import PROVIDERS, chat_provider_keys, chat_providers
from qna_bot.ai.reverse_image import (
    SERPAPI_MAX_IMAGE_BYTES,
    ReverseImageHit,
    ReverseImageResult,
    _serpapi_image_bytes,
    is_plausible_player_name,
    reverse_image_search,
)
from qna_bot.dashboard.keyboards import group_config_kb
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import SECRET_SETTING_KEYS, Database, GroupConfig

PNG = base64.b64decode(
    "iVBORw0KGgoAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def _consensus_result() -> ReverseImageResult:
    return ReverseImageResult(
        provider="google_vision",
        model="web-detection",
        hits=(
            ReverseImageHit("Bukayo Saka", "best_guess", evidence="Bukayo Saka"),
            ReverseImageHit("Bukayo Saka", "web_entity", 0.91, "Bukayo Saka"),
            ReverseImageHit(
                "Bukayo Saka",
                "page_title",
                evidence="Bukayo Saka celebrates for Arsenal https://example.com/saka",
            ),
        ),
        labels=("Bukayo Saka",),
        pages=("Bukayo Saka celebrates for Arsenal https://example.com/saka",),
    )


# ---------------------------------------------------------------------------
# The reverse-search clients
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_vision_web_detection_sends_image_bytes_and_parses_leads() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "responses": [
                    {
                        "webDetection": {
                            "bestGuessLabels": [{"label": "Bukayo Saka"}],
                            "webEntities": [
                                {"description": "Bukayo Saka", "score": 0.91},
                                {"description": "Arsenal F.C.", "score": 0.7},
                            ],
                            "pagesWithMatchingImages": [
                                {
                                    "pageTitle": "Bukayo Saka celebrates for Arsenal",
                                    "url": "https://example.com/saka",
                                }
                            ],
                            "fullMatchingImages": [{"url": "https://example.com/saka.jpg"}],
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"google_vision": "AIza" + "x" * 35}, client=client
        )
    finally:
        await client.aclose()

    assert result is not None
    assert result.provider == "google_vision"
    assert "Bukayo Saka" in {hit.name for hit in result.hits}
    assert "vision.googleapis.com" in seen["url"]
    request = seen["body"]["requests"][0]
    assert request["features"] == [{"type": "WEB_DETECTION", "maxResults": 10}]
    assert request["image"]["content"] == base64.b64encode(PNG).decode("ascii")


@pytest.mark.asyncio
async def test_reverse_search_a_provider_outage_is_still_not_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"google_vision": "AIza" + "x" * 35}, client=client
        )
    finally:
        await client.aclose()
    assert result is None


def test_reverse_providers_are_key_only_and_never_chat_providers() -> None:
    from qna_bot.dashboard.handlers.ai_settings import api_key_problem

    for slug in ("serpapi_lens", "google_vision"):
        spec = PROVIDERS[slug]
        assert spec.capabilities == frozenset({"reverse_image"})
        assert slug not in {s.slug for s in chat_providers()}
        assert f"api_key_{slug}" in SECRET_SETTING_KEYS
    assert api_key_problem(PROVIDERS["google_vision"], "AIza" + "x" * 35) is None
    assert api_key_problem(PROVIDERS["serpapi_lens"], "s" * 32) is None


@pytest.mark.asyncio
async def test_reverse_keys_are_stored_but_do_not_count_as_chat_keys(tmp_path) -> None:
    db = Database(tmp_path / "t.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        await db.set_provider_key("serpapi_lens", "s" * 32)
        await db.set_provider_key("google_vision", "AIza" + "x" * 35)
        keys = await db.get_all_provider_keys()
        assert keys["serpapi_lens"] == "s" * 32
        assert keys["google_vision"] == "AIza" + "x" * 35
        assert chat_provider_keys(keys) == {}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reverse_key_probes_use_an_image_search() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "vision.googleapis.com" in str(request.url):
            return httpx.Response(200, json={"responses": [{}]})
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "img-1"})
        return httpx.Response(200, json={"visual_matches": []})

    engine = AIEngine()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[assignment]
    try:
        ok, _ms, detail = await engine.test_connection(
            "google_vision", "web-detection", "AIza" + "x" * 35
        )
        assert ok, detail
        assert any("vision.googleapis.com" in url for url in seen)

        seen.clear()
        ok, _ms, detail = await engine.test_connection("serpapi_lens", "google-lens", "s" * 32)
        assert ok, detail
        assert any("serpapi.com/image" in url for url in seen)
    finally:
        await engine.close()


# ---------------------------------------------------------------------------
# The free routes: direct Lens upload, SerpApi Lens, Yandex CBIR
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_serpapi_lens_uploads_the_file_then_searches_by_image_id() -> None:
    seen: dict = {"urls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["urls"].append(str(request.url))
        if "lens.google.com" in str(request.url):
            # The direct upload runs first; here it is blocked/empty, so the
            # chain must fall through to SerpApi.
            return httpx.Response(200, text="blocked: no lens data")
        if request.url.path == "/image":
            seen["upload_body"] = request.content
            return httpx.Response(200, json={"image_id": "img-123", "message": "ok"})
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "exact_matches": [
                    {
                        "title": "Bukayo Saka celebrates for Arsenal",
                        "link": "https://example.com/saka",
                        "source": "Example",
                    }
                ],
                "visual_matches": [
                    {
                        "title": "Bukayo Saka Arsenal shirt photo",
                        "link": "https://example.com/saka-2",
                        "query": "Bukayo Saka",
                    }
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG,
            "image/png",
            {"serpapi_lens": "s" * 32, "google_vision": "AIza" + "x" * 35},
            client=client,
        )
    finally:
        await client.aclose()

    assert result is not None and result.provider == "serpapi_lens"
    assert "Bukayo Saka" in {hit.name for hit in result.hits}
    # Direct Lens tried first (blocked here), then one free upload + one
    # metered search, and the Vision route is never spent.
    assert seen["params"]["engine"] == "google_lens"
    assert seen["params"]["image_id"] == "img-123"
    assert seen["params"]["type"] == "all"
    assert b'name="image"' in seen["upload_body"]
    assert not any("vision.googleapis.com" in url for url in seen["urls"])
    assert any("lens.google.com" in url for url in seen["urls"])


def test_serpapi_image_is_shrunk_under_the_upload_limit() -> None:
    from PIL import Image

    noise = Image.frombytes("RGB", (900, 900), os.urandom(900 * 900 * 3))
    import io

    buffer = io.BytesIO()
    noise.save(buffer, format="PNG")
    big_png = buffer.getvalue()
    assert len(big_png) > SERPAPI_MAX_IMAGE_BYTES

    prepared = _serpapi_image_bytes(big_png, "image/png")
    assert prepared is not None
    data, mime = prepared
    assert len(data) <= SERPAPI_MAX_IMAGE_BYTES
    assert mime == "image/jpeg"


def _lens_results_html() -> str:
    """A Lens results page carrying the ds:0 payload at the known paths."""

    def nest(pairs):
        root: list = []
        for path, value in pairs:
            cur = root
            for i, idx in enumerate(path):
                while len(cur) <= idx:
                    cur.append(None)
                if i == len(path) - 1:
                    cur[idx] = value
                else:
                    if not isinstance(cur[idx], list):
                        cur[idx] = []
                    cur = cur[idx]
        return root

    visual_match = [None] * 6
    visual_match[3] = "Gabriel Martinelli celebrates for Arsenal"
    visual_match[5] = "https://example.com/martinelli"
    prerender = nest(
        [
            ((0, 1, 8, 12, 0, 0, 0), "Bukayo Saka"),
            ((0, 1, 8, 12, 0, 2, 0, 4), "https://example.com/saka"),
            ((1, 1, 8, 8, 0, 12), [visual_match]),
        ]
    )
    payload = json.dumps([None, prerender])
    return (
        "<html><script>AF_initDataCallback({key: 'ds:0', hash: '42', data: "
        + payload
        + ", sideChannel: {}});</script></html>"
    )


@pytest.mark.asyncio
async def test_google_lens_direct_upload_follows_the_redirect_and_parses() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            assert b'name="encoded_image"' in request.content
            return httpx.Response(302, headers={"location": "/search?ep=1"})
        return httpx.Response(200, text=_lens_results_html())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "google_lens"
    names = {hit.name for hit in result.hits}
    assert "Bukayo Saka" in names
    assert "Gabriel Martinelli" in names
    assert calls == ["POST /upload", "GET /search"]


@pytest.mark.asyncio
async def test_direct_lens_hits_win_without_spending_a_serpapi_search() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.method == "POST":
            return httpx.Response(302, headers={"location": "/search?ep=1"})
        return httpx.Response(200, text=_lens_results_html())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"serpapi_lens": "s" * 32}, client=client
        )
    finally:
        await client.aclose()

    assert result is not None and result.provider == "google_lens"
    assert "Bukayo Saka" in {hit.name for hit in result.hits}
    assert "serpapi.com" not in hosts


@pytest.mark.asyncio
async def test_google_lens_ai_answer_becomes_a_lead_without_any_key() -> None:
    # Lens now leads with an AI answer naming the subject; the kit/product
    # matches below it are all a titles-only parse ever saw. The AI text
    # rides in a sibling ds block, not the classic ds:0 layout.
    page = (
        "<html><script>AF_initDataCallback({key: 'ds:1', hash: '7', data: "
        '["", ["This image shows Bukayo Saka, an English footballer '
        'celebrating for Arsenal."]], sideChannel: {}});</script></html>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(302, headers={"location": "/search?ep=1"})
        return httpx.Response(200, text=page)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "google_lens"
    ai_hits = [hit for hit in result.hits if hit.source == "lens_ai"]
    assert [hit.name for hit in ai_hits] == ["Bukayo Saka"]
    assert "footballer" in ai_hits[0].evidence


@pytest.mark.asyncio
async def test_serpapi_knowledge_graph_title_is_an_entity_lead() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "lens.google.com" in str(request.url):
            return httpx.Response(200, text="no lens data")
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "img-kg"})
        return httpx.Response(
            200,
            json={
                "knowledge_graph": [
                    {
                        "title": "Bukayo Saka",
                        "link": "https://en.wikipedia.org/wiki/Bukayo_Saka",
                    }
                ],
                "visual_matches": [],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"serpapi_lens": "s" * 32}, client=client
        )
    finally:
        await client.aclose()

    assert result is not None and result.provider == "serpapi_lens"
    entity_hits = [hit for hit in result.hits if hit.source == "entity"]
    assert "Bukayo Saka" in {hit.name for hit in entity_hits}


def test_lens_ai_explicit_identification_answers_and_titles_corroborate() -> None:
    ai_only = ReverseImageResult(
        provider="google_lens",
        model="google-lens",
        hits=(
            ReverseImageHit(
                "Bukayo Saka",
                "lens_ai",
                0.8,
                "This image shows Bukayo Saka, an English footballer.",
            ),
        ),
    )
    candidates = AIEngine._score_reverse_candidates(ai_only)
    assert candidates[0].score == 5.6
    # An explicit AI identification with football context answers on its
    # own (no rival candidate exists here, so the margin is the full score).
    assert AIEngine._deterministic_player_name(candidates, ai_only, "", "") == "Bukayo Saka"

    vague_ai = ReverseImageResult(
        provider="google_lens",
        model="google-lens",
        hits=(
            ReverseImageHit("Bukayo Saka", "lens_ai", 0.8, "This image shows Bukayo Saka."),
        ),
    )
    vague_candidates = AIEngine._score_reverse_candidates(vague_ai)
    # No football context in the AI sentence: below the bar, so the
    # specialist vision check has to verify it instead.
    assert AIEngine._deterministic_player_name(vague_candidates, vague_ai, "", "") is None

    with_titles = ReverseImageResult(
        provider="google_lens",
        model="google-lens",
        hits=(
            *ai_only.hits,
            ReverseImageHit("Bukayo Saka", "page_title", evidence="https://example.com/a"),
            ReverseImageHit("Bukayo Saka", "page_title", evidence="https://example.com/b"),
            ReverseImageHit("Gabriel Martinelli", "page_title", evidence="https://example.com/c"),
        ),
    )
    candidates = AIEngine._score_reverse_candidates(with_titles)
    assert candidates[0].name == "Bukayo Saka"
    assert AIEngine._deterministic_player_name(candidates, with_titles, "", "") == "Bukayo Saka"


@pytest.mark.asyncio
async def test_yandex_upload_then_sites_page_is_parsed() -> None:
    state = {
        "initialState": {
            "cbirSites": {
                "sites": [
                    {
                        "title": "Bukayo Saka celebrates for Arsenal",
                        "url": "https://example.com/saka",
                        "domain": "example.com",
                    }
                ]
            },
            "cbirTags": {"tags": [{"text": "Bukayo Saka"}]},
        }
    }
    page = f'<html><div data-state="{html.escape(json.dumps(state), quote=True)}"></div></html>'

    def handler(request: httpx.Request) -> httpx.Response:
        if "lens.google.com" in str(request.url):
            return httpx.Response(200, text="no lens data")
        assert "yandex.com.tr" in str(request.url)
        if request.method == "POST":
            assert b'name="upfile"' in request.content
            return httpx.Response(
                200,
                json={
                    "blocks": [
                        {"params": {"url": "cbir_id=999%2Fxyz&rpt=imageview"}}
                    ]
                },
            )
        assert request.url.params.get("cbir_id") == "999/xyz"
        return httpx.Response(200, text=page)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # Lens first: its upload answers the Yandex upload JSON here, which
        # parses to no Lens leads, so the chain must fall through to Yandex.
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "yandex_images"
    assert "Bukayo Saka" in {hit.name for hit in result.hits}
    assert any("example.com/saka" in p for p in result.pages)


@pytest.mark.asyncio
async def test_serpapi_key_probe_uploads_and_searches() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "probe-1"})
        return httpx.Response(200, json={"visual_matches": []})

    engine = AIEngine()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[assignment]
    try:
        ok, _ms, detail = await engine.test_connection("serpapi_lens", "google-lens", "s" * 32)
        assert ok, detail
        # The blank probe image yields no leads, so the weak first answer
        # earns the exact-matches retry before the probe reports success.
        assert seen == ["/image", "/search.json", "/search.json"]
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_serpapi_weak_first_search_retries_exact_matches_and_merges() -> None:
    search_types: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "lens.google.com" in str(request.url):
            return httpx.Response(200, text="no lens data")
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "img-9"})
        search_type = request.url.params.get("type")
        search_types.append(str(search_type))
        if search_type == "exact_matches":
            return httpx.Response(
                200,
                json={
                    "exact_matches": [
                        {
                            "title": "Bukayo Saka - Wikipedia",
                            "link": "https://en.wikipedia.org/wiki/Bukayo_Saka",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "visual_matches": [
                    {"title": "Random Stadium Photo", "link": "https://example.com/x"}
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"serpapi_lens": "s" * 32}, client=client
        )
    finally:
        await client.aclose()

    assert result is not None and result.provider == "serpapi_lens"
    assert "Bukayo Saka" in {hit.name for hit in result.hits}
    assert search_types == ["all", "exact_matches"]


@pytest.mark.asyncio
async def test_direct_lens_first_then_serpapi_then_yandex_when_all_empty() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "lens.google.com":
            return httpx.Response(200, text="no lens data here")
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "img-5"})
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"visual_matches": [], "exact_matches": []})
        if request.method == "POST":
            return httpx.Response(
                200, json={"blocks": [{"params": {"url": "cbir_id=7&rpt=imageview"}}]}
            )
        return httpx.Response(200, text="<html>no sites</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"serpapi_lens": "s" * 32}, client=client
        )
    finally:
        await client.aclose()

    # Fastest-first with fall-through: direct Lens, then SerpApi (an empty
    # direct result may just be a blocked upload, which SerpApi's proxies
    # get past), then Yandex. With no hits anywhere the first result is
    # returned so its labels/pages still reach the vision check.
    assert result is not None and result.provider == "google_lens"
    assert result.hits == ()
    assert hosts[0] == "lens.google.com"
    assert hosts.index("serpapi.com") > 0
    assert hosts.index("yandex.com.tr") > hosts.index("serpapi.com")


@pytest.mark.asyncio
async def test_tineye_exact_copy_slug_names_are_leads_without_any_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lens.google.com":
            return httpx.Response(200, text="no lens data here")
        assert request.url.host == "tineye.com"
        body = {
            "query_hash": "abc123",
            "total_pages": 1,
            "matches": [
                {
                    "domain": "example-sports.com",
                    "image_url": "https://cdn.example.com/a/bukayo-saka-goal.jpg",
                    "backlinks": [
                        {
                            "url": "https://cdn.example.com/a/bukayo-saka-goal.jpg",
                            "backlink": "https://www.example-sports.com/bukayo-saka-celebrates-goal/",
                            "crawl_date": "2026-01-01T00:00:00Z",
                        }
                    ],
                },
                {
                    "domain": "news.example.com",
                    "image_url": "https://cdn.example.com/img-42.jpg",
                    "backlinks": [
                        {
                            "url": "https://cdn.example.com/img-42.jpg",
                            "backlink": "https://news.example.com/story-42",
                            "crawl_date": "2026-01-02T00:00:00Z",
                        }
                    ],
                },
            ],
        }
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "tineye_web"
    names = {hit.name for hit in result.hits}
    assert "Bukayo Saka" in names
    assert all(hit.source == "page_title" for hit in result.hits)
    assert any("bukayo-saka-celebrates-goal" in page for page in result.pages)


@pytest.mark.asyncio
async def test_baidu_graph_same_and_similar_cards_become_leads() -> None:
    simi_list = [
        {
            "title": ["Bukayo Saka scores for Arsenal"],
            "url": "https://www.example.com/saka-goal-report",
            "image_src": "https://img.example.com/saka.jpg",
        }
    ]
    same_list = [
        {
            "title": ["Bukayo Saka celebrates"],
            "url": "https://www.example.com/bukayo-saka-celebrates",
            "image_src": "https://img.example.com/saka2.jpg",
        }
    ]
    card_data = [
        {
            "cardName": "same",
            "tplData": {"list": same_list},
        },
        {
            "cardName": "simipic",
            "tplData": {"firstUrl": "/search/acjson?word=saka"},
        },
    ]
    page = (
        "<html><script>window.cardData = "
        + json.dumps(card_data)
        + ";</script></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.baidu.com" and request.method == "POST":
            return httpx.Response(
                200, json={"data": {"url": "https://graph.baidu.com/pcpage/index?tpl_from=pc"}}
            )
        if request.url.path == "/pcpage/index":
            return httpx.Response(302, headers={"Location": "/pcpage/final"})
        if request.url.path == "/pcpage/final":
            return httpx.Response(200, text=page)
        if "acjson" in request.url.path:
            return httpx.Response(200, json={"data": {"list": simi_list}})
        if request.url.host == "lens.google.com":
            return httpx.Response(200, text="no lens data here")
        if request.url.host == "tineye.com":
            return httpx.Response(403, text="blocked")
        return httpx.Response(404, text="not found")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "baidu_graph"
    names = {hit.name for hit in result.hits}
    assert "Bukayo Saka" in names
    entity_hits = [hit for hit in result.hits if hit.source == "entity"]
    assert entity_hits and entity_hits[0].name == "Bukayo Saka"
    assert any("saka-goal-report" in page or "Bukayo Saka" in page for page in result.pages)


@pytest.mark.asyncio
async def test_bing_web_upload_then_knowledge_entity_and_pages_leads() -> None:
    upload_page = (
        '<a href="https://www.bing.com/images/search?insightsToken=bcid_ABC123&skey=KEY99">x</a>'
        '<script>{"imageSignature&quot;:&quot;'
        + "2|QUFBQUFBQUE|123"
        + '&quot;}</script>'
    )
    knowledge = {
        "tags": [
            {
                "displayName": "Arsenal",
                "actions": [
                    {
                        "actionType": "Entity",
                        "displayName": "Arsenal F.C.",
                        "data": {"name": "Arsenal F.C.", "description": "English football club"},
                    }
                ],
            },
            {
                "displayName": "Bukayo Saka",
                "actions": [
                    {
                        "actionType": "PagesIncluding",
                        "data": {
                            "value": [
                                {
                                    "name": "Bukayo Saka scores as Arsenal win",
                                    "hostPageUrl": "https://www.example.com/saka-report",
                                }
                            ]
                        },
                    },
                    {
                        "actionType": "VisualSearch",
                        "data": {
                            "value": [
                                {
                                    "name": "Saka celebrates Derby goal",
                                    "hostPageUrl": "https://www.example.com/other",
                                }
                            ]
                        },
                    },
                ],
            },
        ]
    }
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/images/api/custom/knowledge":
            seen["params"] = dict(request.url.params)
            seen["headers"] = request.headers
            return httpx.Response(200, json=knowledge)
        if request.url.host == "www.bing.com" and request.method == "POST":
            seen["upload_params"] = dict(request.url.params)
            seen["upload_content_type"] = request.headers.get("content-type", "")
            seen["upload_body"] = request.content
            # Like the real site: redirect to the results page, which is
            # where the session key, BCID and signature live.
            return httpx.Response(
                302,
                headers={
                    "Location": (
                        "https://www.bing.com/images/search?"
                        "view=detailv2&insightsToken=bcid_ABC123&skey=KEY99"
                    )
                },
            )
        if request.url.host == "www.bing.com" and request.method == "GET":
            return httpx.Response(200, text=upload_page)
        if request.url.host == "lens.google.com":
            return httpx.Response(200, text="no lens data here")
        if request.url.host == "tineye.com":
            return httpx.Response(403, text="blocked")
        if request.url.host == "graph.baidu.com":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, text="not found")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.provider == "bing_web"
    assert seen["upload_params"].get("iss") == "sbiupload"  # type: ignore[union-attr]
    assert seen["upload_content_type"].startswith("multipart/form-data")  # type: ignore[union-attr]
    assert b'name="imageBin"' in seen["upload_body"]  # type: ignore[operator]
    assert b'name="cbir"' in seen["upload_body"]  # type: ignore[operator]
    names = {hit.name for hit in result.hits}
    assert "Arsenal F.C" in names
    entity_hits = [hit for hit in result.hits if hit.source == "entity"]
    assert entity_hits and entity_hits[0].name == "Arsenal F.C"
    assert "Bukayo Saka" in names
    headers = seen["headers"]  # type: ignore[assignment]
    assert headers.get("x-image-knowledge-signature", "").startswith("2|")


@pytest.mark.asyncio
async def test_keyless_routes_run_after_serpapi_and_before_yandex() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "lens.google.com":
            return httpx.Response(200, text="no lens data here")
        if request.url.path == "/image":
            return httpx.Response(200, json={"image_id": "img-9"})
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"visual_matches": [], "exact_matches": []})
        if request.url.host == "tineye.com":
            return httpx.Response(200, json={"matches": [], "total_pages": 0})
        if request.url.host == "graph.baidu.com" and request.method == "POST":
            return httpx.Response(200, json={"data": {}})
        if request.url.host == "www.bing.com":
            return httpx.Response(200, text="no bing data here")
        if request.method == "POST":
            return httpx.Response(
                200, json={"blocks": [{"params": {"url": "cbir_id=9&rpt=imageview"}}]}
            )
        return httpx.Response(200, text="<html>no sites</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await reverse_image_search(
            PNG, "image/png", {"serpapi_lens": "s" * 32}, client=client
        )
    finally:
        await client.aclose()

    assert result is not None and result.provider == "google_lens"
    assert result.hits == ()
    tineye_at = hosts.index("tineye.com")
    baidu_at = hosts.index("graph.baidu.com")
    bing_at = hosts.index("www.bing.com")
    yandex_at = hosts.index("yandex.com.tr")
    assert hosts.index("serpapi.com") < tineye_at < baidu_at < bing_at < yandex_at


@pytest.mark.asyncio
async def test_a_slow_keyless_route_is_cut_off_and_the_next_route_answers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lens.google.com":
            await asyncio.sleep(2.0)
            return httpx.Response(200, text="too late")
        if request.url.host == "tineye.com":
            return httpx.Response(
                200,
                json={
                    "matches": [
                        {
                            "domain": "example-sports.com",
                            "image_url": "https://cdn.example.com/a/bukayo-saka-goal.jpg",
                            "backlinks": [
                                {
                                    "url": "https://cdn.example.com/a/bukayo-saka-goal.jpg",
                                    "backlink": (
                                        "https://www.example-sports.com/"
                                        "bukayo-saka-celebrates-goal/"
                                    ),
                                    "crawl_date": "2026-01-01T00:00:00Z",
                                }
                            ],
                        }
                    ],
                    "total_pages": 1,
                },
            )
        return httpx.Response(404, text="not found")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    started = time.perf_counter()
    try:
        result = await reverse_image_search(PNG, "image/png", {}, client=client, timeout=0.5)
    finally:
        await client.aclose()
    elapsed = time.perf_counter() - started

    # Lens hung past its budget and was cut off rather than eating the
    # whole chain; TinEye then answered inside the same call.
    assert result is not None and result.provider == "tineye_web"
    assert elapsed < 1.5


def test_two_source_consensus_below_the_top_bar_still_answers() -> None:
    result = ReverseImageResult(
        provider="serpapi_lens",
        model="google-lens",
        hits=(
            ReverseImageHit("Bukayo Saka", "page_title", evidence="https://example.com/a"),
            ReverseImageHit("Bukayo Saka", "page_title", evidence="https://example.com/b"),
            ReverseImageHit("Bukayo Saka", "related_search", evidence="Bukayo Saka"),
            ReverseImageHit("Gabriel Martinelli", "page_title", evidence="https://example.com/c"),
        ),
    )
    candidates = AIEngine._score_reverse_candidates(result)
    assert candidates[0].name == "Bukayo Saka"
    assert candidates[0].score == 8.0  # two page titles (6) + one related (2)
    assert AIEngine._deterministic_player_name(candidates, result, "", "") == "Bukayo Saka"


@pytest.mark.asyncio
async def test_an_empty_vision_reply_falls_through_to_the_next_provider(monkeypatch) -> None:
    result = ReverseImageResult(
        provider="google_vision",
        model="web-detection",
        hits=(ReverseImageHit("Bukayo Saka", "web_entity", 0.40, "Bukayo Saka"),),
    )

    async def fake_reverse(*_args, **_kwargs):
        return result

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    async def fake_call(**kwargs):
        return "" if kwargs["provider"] == "groq" else "Bukayo Saka"

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Who is this player?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-20b",
            fallback_provider="gemini",
            fallback_model="gemini-3.5-flash-lite",
            provider_keys={"groq": "k", "gemini": "g", "google_vision": "AIza" + "x" * 35},
            local_math_enabled=False,
            player_identification_enabled=True,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answered and res.answer == "Bukayo Saka"
    finally:
        await engine.close()


def test_bare_player_name_reduces_sentence_answers_to_the_name_only() -> None:
    bare = AIEngine._bare_player_name
    assert bare("Bukayo Saka") == "Bukayo Saka"
    assert bare("Bukayo Saka.") == "Bukayo Saka"
    assert bare("The player seen in the image is Bukayo Saka.") == "Bukayo Saka"
    assert bare("The player in the image is Gabriel Martinelli") == "Gabriel Martinelli"
    assert bare("This is Bukayo Saka, an English footballer.") == "Bukayo Saka"
    assert bare("Bukayo Saka is the player pictured here.") == "Bukayo Saka"
    # No plausible name in the text: left alone, never mangled into one.
    assert bare("I cannot identify a person whose face is hidden.") is None
    assert bare("") is None
    assert bare(None) is None


@pytest.mark.asyncio
async def test_fallthrough_sentence_answer_is_posted_as_the_bare_name(monkeypatch) -> None:
    async def fake_reverse(*_args, **_kwargs):
        return ReverseImageResult(provider="google_lens", model="google-lens", hits=())

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    calls = {"count": 0}

    async def fake_call(**_kwargs):
        calls["count"] += 1
        # First call is the specialist verification (no candidates -> SKIP);
        # the ordinary fallthrough then answers in a full sentence.
        if calls["count"] == 1:
            return "SKIP"
        return "The player seen in the image is Bukayo Saka."

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Who is this player?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-20b",
            fallback_provider="gemini",
            fallback_model="gemini-3.5-flash-lite",
            provider_keys={"groq": "k", "gemini": "g"},
            local_math_enabled=False,
            player_identification_enabled=True,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answered and res.answer == "Bukayo Saka"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_player_photo_with_feature_off_logs_why_it_was_not_searched(caplog) -> None:
    import logging

    async def fake_call(**_kwargs):
        return "Bukayo Saka"

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        with caplog.at_level(logging.WARNING, logger="qna_bot.ai.engine"):
            res = await engine.answer_question(
                text="Who is this player?",
                answer_style="giveaway",
                primary_provider="groq",
                primary_model="openai/gpt-oss-20b",
                fallback_provider="gemini",
                fallback_model="gemini-3.5-flash-lite",
                provider_keys={"groq": "k", "gemini": "g"},
                local_math_enabled=False,
                player_identification_enabled=False,
                image=PNG,
                image_mime="image/png",
            )
        assert res.answered and res.answer == "Bukayo Saka"
        assert "OFF for this group" in caplog.text
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_no_reverse_leads_logs_a_warning_naming_the_likely_block(caplog, monkeypatch) -> None:
    import logging

    async def fake_reverse(*_args, **_kwargs):
        return ReverseImageResult(provider="google_lens", model="google-lens", hits=())

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    calls = {"count": 0}

    async def fake_call(**_kwargs):
        calls["count"] += 1
        return "SKIP" if calls["count"] == 1 else "Bukayo Saka"

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        with caplog.at_level(logging.WARNING, logger="qna_bot.ai.engine"):
            res = await engine.answer_question(
                text="Who is this player?",
                answer_style="giveaway",
                primary_provider="groq",
                primary_model="openai/gpt-oss-20b",
                fallback_provider="gemini",
                fallback_model="gemini-3.5-flash-lite",
                provider_keys={"groq": "k", "gemini": "g"},
                local_math_enabled=False,
                player_identification_enabled=True,
                image=PNG,
                image_mime="image/png",
            )
        assert res.answered and res.answer == "Bukayo Saka"
        assert "no usable leads" in caplog.text
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_blocked_lens_page_logs_what_came_back(caplog) -> None:
    import logging

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lens.google.com":
            if request.method == "POST":
                return httpx.Response(302, headers={"location": "/sorry/index"})
            return httpx.Response(
                200, text="<html>unusual traffic from your computer network /sorry/</html>"
            )
        if request.method == "POST":
            return httpx.Response(
                200, json={"blocks": [{"params": {"url": "cbir_id=7&rpt=imageview"}}]}
            )
        return httpx.Response(200, text="<html>no sites</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with caplog.at_level(logging.WARNING, logger="qna_bot.ai.reverse_image"):
            result = await reverse_image_search(PNG, "image/png", {}, client=client)
    finally:
        await client.aclose()

    assert result is not None and result.hits == ()
    assert "returned no results" in caplog.text
    assert "looks_blocked=True" in caplog.text


# ---------------------------------------------------------------------------
# Name shape: teams and headline verbs are not answers
# ---------------------------------------------------------------------------


def test_plausible_player_names_reject_teams_and_headline_words() -> None:
    assert is_plausible_player_name("Bukayo Saka")
    assert is_plausible_player_name("Virgil van Dijk")
    assert is_plausible_player_name("Trent Alexander-Arnold")
    # Page-title suffixes are stripped before the shape check.
    assert is_plausible_player_name("Bukayo Saka - Wikipedia")
    assert not is_plausible_player_name("Arsenal")
    assert not is_plausible_player_name("Premier League")
    assert not is_plausible_player_name("Saka Celebrates")
    assert not is_plausible_player_name("Arsenal player")


def test_player_path_trigger_scopes_to_player_and_photo_only_posts() -> None:
    assert AIEngine._wants_player_identification("Who is this player?", "Who is this player?")
    assert AIEngine._wants_player_identification("Guess the player", "Guess the player")
    assert AIEngine._wants_player_identification("", "")
    assert AIEngine._wants_player_identification("", "Fly Emirates")
    # A transcribed chart question must not be hijacked.
    assert not AIEngine._wants_player_identification(
        "", "What was the highest gold price this week?"
    )
    assert not AIEngine._wants_player_identification(
        "What mountain is this?", "What mountain is this?"
    )


# ---------------------------------------------------------------------------
# Engine behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_answers_from_consensus_reverse_hits_without_a_chat_call(monkeypatch) -> None:
    calls = {"reverse": 0}

    async def fake_reverse(*_args, **_kwargs):
        calls["reverse"] += 1
        return _consensus_result()

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    engine = AIEngine()

    async def boom(**_kwargs):
        raise AssertionError("a consensus reverse match must not need a chat call")

    engine._call_provider = boom  # type: ignore[method-assign]
    try:
        kwargs = {
            "text": "Who is this player?",
            "answer_style": "giveaway",
            "primary_provider": "groq",
            "primary_model": "openai/gpt-oss-20b",
            "provider_keys": {"google_vision": "AIza" + "x" * 35},
            "local_math_enabled": False,
            "player_identification_enabled": True,
            "image": PNG,
            "image_mime": "image/png",
        }
        res = await engine.answer_question(**kwargs)
        assert res.answered and res.answer == "Bukayo Saka"
        assert res.provider == "google_vision"

        # The same reposted photo is answered from the cache, not bought twice.
        res2 = await engine.answer_question(**kwargs)
        assert res2.answer == "Bukayo Saka"
        assert calls["reverse"] == 1
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_serpapi_consensus_answers_without_a_vision_call(monkeypatch) -> None:
    """The real SerpApi shape: suffixed page titles + a related-search query.

    Titles like "Bukayo Saka - Wikipedia" must collapse onto the same
   candidate, or the consensus fragments and nothing reaches the bar.
    """
    from qna_bot.ai.reverse_image import _parse_serpapi_lens

    parsed = _parse_serpapi_lens(
        {
            "visual_matches": [
                {
                    "position": 1,
                    "title": "Bukayo Saka - Wikipedia",
                    "link": "https://en.wikipedia.org/wiki/Bukayo_Saka",
                    "source": "Wikipedia",
                    "exact_matches": True,
                },
                {
                    "position": 2,
                    "title": "Bukayo Saka | Fandom",
                    "link": "https://example.com/saka",
                },
                {
                    "position": 3,
                    "title": "Bukayo Saka celebrates for Arsenal",
                    "link": "https://example.com/arsenal",
                },
            ],
            "related_content": [
                {"query": "Bukayo Saka", "link": "https://lens.google.com/search?q=Bukayo+Saka"}
            ],
        }
    )

    async def fake_reverse(*_args, **_kwargs):
        return parsed

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    engine = AIEngine()

    async def boom(**_kwargs):
        raise AssertionError("a SerpApi consensus must not need a vision call")

    engine._call_provider = boom  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Who is this player?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-20b",
            provider_keys={"groq": "k", "serpapi_lens": "s" * 32},
            local_math_enabled=False,
            player_identification_enabled=True,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answered and res.answer == "Bukayo Saka"
        assert res.provider == "serpapi_lens"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_engine_verifies_ambiguous_reverse_candidates_against_the_photo(monkeypatch) -> None:
    result = ReverseImageResult(
        provider="google_vision",
        model="web-detection",
        hits=(
            ReverseImageHit("Bukayo Saka", "web_entity", 0.40, "Bukayo Saka"),
            ReverseImageHit("Gabriel Martinelli", "web_entity", 0.39, "Gabriel Martinelli"),
        ),
    )

    async def fake_reverse(*_args, **_kwargs):
        return result

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)
    captured: dict = {}

    async def fake_call(**kwargs):
        captured.update(kwargs)
        return "Gabriel Martinelli"

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Guess the player",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-20b",
            provider_keys={"groq": "k", "google_vision": "AIza" + "x" * 35},
            local_math_enabled=False,
            player_identification_enabled=True,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answered and res.answer == "Gabriel Martinelli"
        # The specialist prompt is footballer-only, and the candidates are leads
        # to verify against the visible kit/number/physique - not an answer key.
        assert "professional association football" in captured["system_prompt"]
        assert "Bukayo Saka" in captured["user_prompt"]
        assert "Gabriel Martinelli" in captured["user_prompt"]
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_engine_rejects_a_model_name_that_is_not_a_reverse_candidate(monkeypatch) -> None:
    result = ReverseImageResult(
        provider="google_vision",
        model="web-detection",
        hits=(ReverseImageHit("Bukayo Saka", "web_entity", 0.40, "Bukayo Saka"),),
    )

    async def fake_reverse(*_args, **_kwargs):
        return result

    monkeypatch.setattr(engine_module, "reverse_image_search", fake_reverse)

    async def fake_call(**kwargs):
        if "professional association football" in kwargs["system_prompt"]:
            return "Gabriel Martinelli"  # not among the reverse leads: reject it
        return "ordinary answer"

    engine = AIEngine()
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Who is this player?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="openai/gpt-oss-20b",
            provider_keys={"groq": "k", "google_vision": "AIza" + "x" * 35},
            local_math_enabled=False,
            player_identification_enabled=True,
            image=PNG,
            image_mime="image/png",
        )
        # Rejected by the player path, then answered by the ordinary path.
        assert res.answer == "ordinary answer"
        assert res.provider == "groq"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_player_identification_is_off_unless_enabled(monkeypatch) -> None:
    async def boom_reverse(*_args, **_kwargs):
        raise AssertionError("reverse search must not run while the feature is off")

    monkeypatch.setattr(engine_module, "reverse_image_search", boom_reverse)

    engine = AIEngine()
    engine._call_provider = AsyncMock(return_value="Bukayo Saka")  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="Who is this player?",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="qwen/qwen3.8-27b",
            provider_keys={"groq": "k"},
            local_math_enabled=False,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answer == "Bukayo Saka"
        engine._call_provider.assert_awaited()  # type: ignore[attr-defined]
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_a_transcribed_chart_question_is_not_hijacked_by_the_player_path(monkeypatch) -> None:
    async def boom_reverse(*_args, **_kwargs):
        raise AssertionError("a chart question must not spend a reverse search")

    monkeypatch.setattr(engine_module, "reverse_image_search", boom_reverse)

    engine = AIEngine()

    async def fake_transcribe(**_kwargs):
        return "What was the highest gold price this week?"

    async def no_period(*_args, **_kwargs):
        return None

    async def fake_call(**_kwargs):
        return "1950"

    engine._transcribe_image = fake_transcribe  # type: ignore[method-assign]
    engine.market_feed.period_answer = no_period  # type: ignore[method-assign]
    engine._call_provider = fake_call  # type: ignore[method-assign]
    try:
        res = await engine.answer_question(
            text="",
            answer_style="giveaway",
            primary_provider="groq",
            primary_model="qwen/qwen3.8-27b",
            provider_keys={"groq": "k"},
            local_math_enabled=True,
            player_identification_enabled=True,
            forex_group=True,
            live_data=True,
            image=PNG,
            image_mime="image/png",
        )
        assert res.answer == "1950"
    finally:
        await engine.close()


# ---------------------------------------------------------------------------
# Storage and the dashboard switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_old_database_gains_the_player_column_and_saves_it(tmp_path) -> None:
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE groups (chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL, username TEXT,
          enabled INTEGER NOT NULL DEFAULT 0, sender_filter TEXT NOT NULL DEFAULT 'admins',
          answer_style TEXT NOT NULL DEFAULT 'giveaway',
          detection_mode TEXT NOT NULL DEFAULT 'giveaway_aggressive',
          local_math_enabled INTEGER NOT NULL DEFAULT 1, cooldown_seconds REAL NOT NULL DEFAULT 1.0,
          human_delay_ms INTEGER NOT NULL DEFAULT 0, reply_to_message INTEGER NOT NULL DEFAULT 1,
          trigger_keywords TEXT NOT NULL DEFAULT '', context_messages INTEGER NOT NULL DEFAULT 0);
        INSERT INTO groups (chat_id, title, enabled) VALUES (-100, 'Legacy', 1);
        """
    )
    con.commit()
    con.close()

    db = Database(path, SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        groups = await db.list_groups()
        assert groups[0].identify_censored_players_enabled is False

        groups[0].identify_censored_players_enabled = True
        await db.save_group(groups[0])
        restored = await db.get_group(-100)
        assert restored is not None and restored.identify_censored_players_enabled is True
    finally:
        await db.close()


def test_group_settings_keyboard_offers_the_player_switch() -> None:
    group = GroupConfig(chat_id=-100, title="Quiz")
    buttons = _buttons(group_config_kb(group, 0, "d"))
    switch = next(b for b in buttons if "Identify Censored Players" in (b.text or ""))
    assert switch.callback_data == "gcfg:-100:playerid:0:d"
    assert switch.text is not None and switch.text.endswith("OFF")
    assert all(len(row) == 1 for row in group_config_kb(group, 0, "d").inline_keyboard)

    group.identify_censored_players_enabled = True
    buttons = _buttons(group_config_kb(group, 0, "d"))
    switch = next(b for b in buttons if "Identify Censored Players" in (b.text or ""))
    assert switch.text is not None and switch.text.endswith("ON")


@pytest.mark.asyncio
async def test_tapping_the_player_switch_saves_it(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    db = Database(tmp_path / "t.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        await db.upsert_group_metadata(-100, "Quiz")
        ctx, state = _ctx_and_state(db, tmp_path)

        callback = _Callback("gcfg:-100:playerid:0:d")
        await cb_group_cfg_update(callback, ctx, state)
        group = await db.get_group(-100)
        assert group is not None and group.identify_censored_players_enabled is True
        assert "Identify Censored Players" in callback.shown_text

        callback2 = _Callback("gcfg:-100:playerid:0:d")
        await cb_group_cfg_update(callback2, ctx, state)
        group = await db.get_group(-100)
        assert group is not None and group.identify_censored_players_enabled is False
    finally:
        await db.close()


class _Callback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.message.answer = AsyncMock()
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()

    async def answer(self, text: str | None = None, show_alert: bool = False, **_kw) -> None:
        self.answer_text = text

    @property
    def shown_text(self) -> str:
        if self.message.edit_text.await_args is not None:
            return self.message.edit_text.await_args.args[0]
        if self.bot.edit_message_text.await_args is not None:
            return self.bot.edit_message_text.await_args.kwargs.get("text", "")
        return ""


def _state():
    state = MagicMock()
    store: dict = {}
    state.get_data = AsyncMock(side_effect=lambda: dict(store))
    state.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    state.set_state = AsyncMock()
    return state


def _ctx_and_state(db: Database, tmp_path):
    from qna_bot.dashboard.context import AppContext

    env = MagicMock()
    env.db_path = tmp_path / "t.db"
    userbot = MagicMock()
    userbot.reload_cache = AsyncMock()
    userbot.refresh_group_admins = AsyncMock(return_value=set())
    ctx = AppContext(env=env, db=db, ai=MagicMock(), userbot=userbot)
    return ctx, _state()
