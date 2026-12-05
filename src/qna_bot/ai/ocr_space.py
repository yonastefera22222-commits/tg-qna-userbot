"""OCR.space: a dedicated text reader for screenshots.

Why this exists next to the language models: reading the words off a picture is
not a task that needs a general model. Asking a chat model to transcribe means
paying for a generation, waiting for one, and hoping it obeys the "transcribe
only" instruction. OCR.space does one thing - image in, text out - in a single
request, which is the cheapest and usually the fastest way to turn the owner's
screenshots into the question we actually want to answer.

What it cannot do: understand anything. It returns text, never an answer, so it
can only ever feed the transcription step. :mod:`qna_bot.ai.engine` maps its
output into the same path the model transcriptions use.

Free tier, as documented: 25,000 requests/month and 500/day per IP. Going over
comes back as HTTP 403, not a JSON error - so a rate limit and a bad key look
the same on the wire unless we look at the status code.
"""

from __future__ import annotations

import base64
import logging

import httpx

logger = logging.getLogger(__name__)

OCR_SPACE_URL = "https://api.ocr.space/parse/image"

#: Engine 2 is the documented replacement for Engine 1, which is retired and
#: silently redirected. Asking for it explicitly skips that redirect.
OCR_SPACE_ENGINE = 2

#: Free tier caps a file at 1 MB; screenshots are well under, but a photo of a
#: screen can be large enough to fail the whole call for a reason we can avoid.
OCR_SPACE_MAX_BYTES = 1_048_576


def _data_uri(image: bytes, mime: str) -> str:
    """OCR.space only accepts base64 that carries its own content type."""
    encoded = base64.b64encode(image).decode("ascii")
    return f"data:{mime};base64,{encoded}"


async def ocr_space_read(
    image: bytes,
    *,
    api_key: str,
    mime: str = "image/jpeg",
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,
) -> str:
    """Return the text in ``image``, or "" when nothing could be read.

    Never raises: a reader that is unavailable must not be able to break an
    answer, and the callers treat "" as "not read, try the next reader".
    """
    if not image or not api_key:
        return ""
    if len(image) > OCR_SPACE_MAX_BYTES:
        # Documented limit. Sending it anyway spends a request to earn a 400.
        logger.warning(
            "Image is %d bytes, over OCR.space's %d-byte limit; skipping the OCR pass",
            len(image),
            OCR_SPACE_MAX_BYTES,
        )
        return ""

    payload = {
        "base64Image": _data_uri(image, mime),
        "OCREngine": str(OCR_SPACE_ENGINE),
        # The same two languages the bot answers in.
        "language": "eng",
        "isOverlayRequired": "false",
        "scale": "true",
        "detectOrientation": "true",
    }
    headers = {"apikey": api_key}

    own_client = client is None
    http = client or httpx.AsyncClient()
    try:
        response = await http.post(OCR_SPACE_URL, data=payload, headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - best effort by design
        logger.warning("OCR.space request failed: %s", exc)
        return ""
    finally:
        if own_client:
            await http.aclose()

    if response.status_code == 403:
        # Documented throttling response, not an auth failure.
        logger.warning("OCR.space rate limit hit (HTTP 403); falling through")
        return ""
    if response.status_code != 200:
        logger.warning("OCR.space returned HTTP %s", response.status_code)
        return ""

    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - a non-JSON body is not a transcription
        logger.warning("OCR.space returned a non-JSON body")
        return ""

    if body.get("IsErroredOnProcessing"):
        logger.warning("OCR.space could not read the image: %s", body.get("ErrorMessage"))
        return ""

    results = body.get("ParsedResults") or []
    if not results:
        return ""

    text = str(results[0].get("ParsedText") or "")
    # Keep the reported line breaks: a question split across lines needs its
    # spaces preserved, the same contract the model transcriptions honour.
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()
