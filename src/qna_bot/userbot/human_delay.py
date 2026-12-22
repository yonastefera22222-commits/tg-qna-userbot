"""The optional "human delay" between a message arriving and the bot posting.

Why this is its own module: the delay has to be one rule that every answer path
obeys, and there are now several of them - instant local math (sub-millisecond),
Forex formulas, OHLC period answers, plain model answers, and image questions
that spend seconds downloading and reading a photo. Applying ``sleep(delay)``
after the work finished, which is what the bot used to do, made the delay mean
"add N ms to whatever this path already cost". A 1500 ms setting therefore
posted 1.5 s after an instant arithmetic answer and 5 s after an image question.
That is not a human delay, it is noise - and to the owner it looks like the
setting is being ignored on some paths.

The rule here is instead a *floor measured from arrival*: a message that arrived
at T is posted no earlier than ``T + delay``, and as soon as possible after that.
A fast path waits out the remainder, a slow path waits for nothing at all. Every
request type is held to the same clock, so the number in the dashboard means one
thing.

The two races stand outside that rule. "First comment" and the screenshot
request are recognised and posted without calling :func:`wait_for_send` at
all: a delay is a *floor* for ordinary replies, and a floor in a race is a
decision to arrive second. The owner asked for both races to be as fast as the
bot can make them, so neither one waits - not even the 250 ms cap that used to
bound the comment race.
"""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

def effective_delay_ms(human_delay_ms: int) -> int:
    """The delay an ordinary answer may actually use.

    Negative values are treated as zero rather than raising: the setting comes
    from an owner-editable dashboard, and a bad number must not stop answers.

    There is no per-path variant any more. The 250 ms cap that used to bound
    this for the first-comment race went away with that race's delay: both
    races post immediately and never call this at all.
    """
    return max(0, int(human_delay_ms or 0))


async def wait_for_send(
    received_at: float | None,
    human_delay_ms: int,
) -> float:
    """Hold a reply until ``received_at + delay``, then return the time waited.

    ``received_at`` is ``time.monotonic()`` taken the moment the event entered
    the handler, so it excludes nothing and includes no clock skew - unlike the
    message's own timestamp, which comes from Telegram's servers and can be
    seconds off the local clock.

    Returns the seconds actually slept, which is zero whenever the work already
    took longer than the delay. That is the normal case for an image question and
    the reason the old unconditional sleep made those replies so slow.
    """
    delay_ms = effective_delay_ms(human_delay_ms)
    if delay_ms <= 0 or received_at is None:
        return 0.0
    remaining = (received_at + delay_ms / 1000.0) - time.monotonic()
    if remaining <= 0:
        return 0.0
    await asyncio.sleep(remaining)
    return remaining
