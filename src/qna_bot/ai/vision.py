"""Preparing a photo for a vision model, and remembering what it said.

A photo question is not slow because of the arithmetic - the arithmetic is
already free. It is slow because the question is *inside the picture*, so the
picture has to be read before anything can be computed, and reading it is a
network round trip to a vision model.

Three things here remove what can honestly be removed from that trip without
ever guessing at the answer:

* :func:`prepare_image` - a phone screenshot is 1080x2400 and several megabytes
  of base64 on the wire. A vision model needs enough pixels to read a line of
  text, not the full device resolution, so the picture is shrunk to a legible
  size before it is encoded. This is local, deterministic work measured in
  milliseconds, and it removes hundreds of kilobytes from the upload.

* :class:`TranscriptCache` - a giveaway card gets reposted, and the same card
  reads the same way every time. Readings are remembered by a hash of the image
  bytes, so the second sight of a picture costs nothing at all.

* :func:`image_key` - the identity used for that cache: the bytes themselves,
  never the caption. Two different pictures with identical captions are two
  different questions.

What is deliberately *not* here: any attempt to infer an answer from an image
without reading it, or to answer "this week" from a picture whose text was never
read. A fast wrong number is worse than a slow right one.
"""

from __future__ import annotations

import hashlib
import io
import logging
from collections import OrderedDict
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Longest side kept after shrinking. A chart or a card's text is comfortably
#: legible at this size, and every model that reads images resizes to something
#: in this range internally anyway - sending more is upload time for no gain.
MAX_IMAGE_EDGE = 1024

#: Quality for the re-encode. 80 is the usual sweet spot: the text stays crisp
#: and the file typically drops to a fraction of the original.
JPEG_QUALITY = 80

#: Do not bother re-encoding a picture that is already small: the savings would
#: not pay for the decode, and every re-encode costs a little quality.
MIN_BYTES_TO_BOTHER = 60 * 1024


@dataclass(frozen=True)
class PreparedImage:
    """The bytes to send, plus enough context to log what happened."""

    data: bytes
    mime: str
    width: int
    height: int
    #: False when the original was sent as-is (already small, already tiny, or
    #: not decodable at all).
    changed: bool


def prepare_image(data: bytes, *, mime: str = "image/jpeg") -> PreparedImage:
    """Shrink a photo to something a vision model can read quickly.

    Never raises and never returns something the caller cannot send: if Pillow
    is missing, the bytes do not decode, or the re-encode is somehow *larger*
    than the original, the original is returned untouched. The cost of giving
    up on the optimisation is a slower request, which is the behaviour before
    this module existed.
    """
    if not data:
        return PreparedImage(b"", mime, 0, 0, changed=False)

    try:
        from PIL import Image
    except Exception:  # pragma: no cover - Pillow is a declared dependency
        return PreparedImage(data, mime, 0, 0, changed=False)

    try:
        probe = Image.open(io.BytesIO(data))
        width, height = probe.size
    except Exception:
        # Not a decodable image. Send it as it came; the provider will reject it
        # and the caller falls through, which is the old behaviour.
        return PreparedImage(data, mime, 0, 0, changed=False)

    longest = max(width, height)
    if longest <= MAX_IMAGE_EDGE and len(data) <= MIN_BYTES_TO_BOTHER:
        return PreparedImage(data, mime, width, height, changed=False)

    try:
        image = probe.convert("RGB")
        if longest > MAX_IMAGE_EDGE:
            scale = MAX_IMAGE_EDGE / longest
            image = image.resize(
                (max(1, int(width * scale)), max(1, int(height * scale))),
                Image.LANCZOS,
            )
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=JPEG_QUALITY, optimize=True)
        shrunk = buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 - an optimisation must not break a send
        logger.debug("Could not shrink image (%s); sending the original", exc)
        return PreparedImage(data, mime, width, height, changed=False)

    if len(shrunk) >= len(data):
        # Already optimally encoded - re-sending a bigger file would be worse.
        return PreparedImage(data, mime, width, height, changed=False)

    return PreparedImage(shrunk, "image/jpeg", image.width, image.height, changed=True)


def image_key(data: bytes) -> str:
    """Identity of a picture for the reading cache: its own bytes.

    The caption is deliberately not part of the key. The question being asked is
    printed on the picture, and the caption is usually a wrapper; keying on it
    would let two different cards sharing "answer below 👇" collide.
    """
    return hashlib.blake2b(data, digest_size=16).hexdigest()


class TranscriptCache:
    """Bounded, in-memory memory of what each picture said.

    A giveaway bot sees the same cards repeatedly - reposted by the poster, or
    forwarded into several groups. Reading an identical picture again costs a
    full vision round trip to produce a string that is already known.

    Bounded and LRU because this lives in a long-running process: an unbounded
    cache keyed by image hashes is a memory leak with a slow fuse.
    """

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, str] = OrderedDict()

    def get(self, key: str) -> str | None:
        value = self._entries.get(key)
        if value is not None:
            self._entries.move_to_end(key)
        return value

    def put(self, key: str, value: str) -> None:
        if not value:
            return
        self._entries[key] = value
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)
