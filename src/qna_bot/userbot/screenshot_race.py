"""The "screenshot first" race.

Some channels make a join condition of it: the first person to post a
screenshot in the group wins, or gets the entry. The move is a picture, posted
before anyone else's, and - exactly like the "first comment" race in
:mod:`.first_comment` - an AI round-trip cannot be in the path. So the picture
is stored once, in the owner's dashboard, and re-posted here in microseconds.

**Recognition is deliberately loose, but only about the words.**
Every way a host phrases it is accepted: "screenshot", "screen shot", "screnshot",
"sc shot", "shot", "ss", "s.s.", "📸", "screenshot first", "send screenshot",
"drop the screenshot", and the Amharic forms. What is *not* accepted is a
sentence that merely contains one of them - "ss" is also a common abbreviation
for "so", the SS in a name, and a scoreboard fragment, so the trigger has to be
essentially the whole message. That is the same length guard the first-comment
matcher uses, and for the same reason: a screener that fires on ordinary chat
posts a picture into a group that never wanted one.

A bare "ss" - the abbreviation the owner asked for by name - fires, because in
a giveaway group it *is* the instruction. Any sentence that carries opinion or
commentary ("nice shot", "great shot", "screenshot was mine") does not: those
carry content words the filler list does not contain, so the length guard
rejects them. The guard is about the words, not just the count.

On top of that sits the owner's own vocabulary: the per-group words set in the
dashboard are checked *first* and matched strictly - a run of letters in order,
anywhere in the message, word boundary or not - so ``pic`` fires on
``picture`` too. One guard outranks them: a message asking for private data
(balance, password, KYC) is never answered with the stored picture, whatever
the words are. See :mod:`.custom_triggers`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from .custom_triggers import custom_trigger_hit

#: A trigger is a few words at most. The first-comment matcher uses the same
#: shape of guard: past this length the message is prose that mentions the
#: word, not an instruction.
MAX_TRIGGER_WORDS = 5
MAX_TRIGGER_CHARS = 40

#: "screenshot" and the misspellings a phone keyboard actually produces.
_SCREENSHOT = (
    r"(?:screen[\s\-_]*shots?|screen[\s\-_]*shoot|scren[\s\-_]*shots?|"
    r"scree[\s\-_]*nshot|screenshout|screanshot|screenshots?)"
)

#: The abbreviations. "ss" is the one the user asked for by name; "sc shot",
#: "s/s" and "scr shot" are how the same thing gets typed when the word is
#: long and the race is short.
_ABBREVIATIONS = (
    r"(?:s\s*[\s\-_/.]\s*s\.?|ss|screenshot|scr[\s\-_]*shot|sc[\s\-_]*shot|"
    r"scc?[\s\-_]*shot)"
)

#: Anything with "shot" in it that means a picture of a screen.
_SHOT = r"(?:shot|snap|screen[\s\-_]*grab|capture)"

#: The whole trigger vocabulary, in one alternation.
_CORE = rf"(?:{_SCREENSHOT}|{_ABBREVIATIONS}|{_SHOT})"

#: "first screenshot", "screenshot first", "1st ss" - the race framing.
_FIRST = r"(?:first|1\s?st|fst|firts|fastest|earliest)"

#: Verbs a host uses to ask for one: "send", "drop", "post", "share", "upload".
_VERB = (
    r"(?:send|sent|drop|post|share|upload|show|put|type|give|attach|"
    r"forward|need|want|bring|comment|now)"
)

#: Polite/pointing words that can surround an instruction without changing it.
_FILLER = frozenset({
    "the", "a", "an", "this", "is", "it", "to", "of", "for", "with", "on",
    "in", "at", "and", "or", "your", "yours", "my", "me", "you", "we", "us",
    "please", "pls", "plz", "now", "here", "below", "guys", "fam", "team",
    "everyone", "all", "whoever", "who", "wins", "win", "winner", "gets",
    "get", "got", "fast", "fastest", "quick", "quickly", "first", "1st",
    "go", "goes", "start", "starts", "let", "lets", "let's", "do", "does",
    "can", "will", "would", "must", "need", "needs", "comment", "comments",
    "cmt", "drop", "drops", "send", "sends", "post", "posts", "share",
    "shares", "upload", "show", "put", "type", "give", "attach", "forward",
    "bring", "one", "pic", "pics", "picture", "pictures", "photo", "photos",
    "race", "prize", "winners", "entry", "join", "group", "channel",
    "be", "are", "am", "was", "were", "getting", "waiting", "ready",
    "🔥", "⚡", "🎯", "🎁", "🏁", "📸", "🙏", "👇", "⚡️",
})

#: Ethiopic. "ስክሪንሾት" (screenshot) and the everyday words for one.
_AMHARIC_RE = re.compile(
    r"ስክሪን[\s\-]*ሾት|ስክሪን[\s\-]*ሹት|ስክሪንሾት|ስክሪንሹት|ስክሪን[\s\-]*ምስል|"
    r"ስክሪንሻት|ስክሪንሻት|ስክሪን[\s\-]*ሻት|ስለዚህ|ፎቶ[\s\-]*ስክሪን"
)

#: A message that is only the camera emoji. Telegram giveaway hosts post one as
#: the whole instruction. Kept as a whole-message match: a 📸 decorating a long
#: announcement is not a request, and posting a picture at it would be wrong.
_CAMERA_ONLY_RE = re.compile(r"^[\s\W]*📸+[\s\W]*$")

#: The same words in Latin transliteration of Amharic: "sikrinshot", "skrinshot".
#:
#: Deliberately NOT an alternative for plain "screenshot": these return early,
#: before the guards, so a variant that also matches ordinary English would
#: short-circuit every one of them. That bug made "screenshot was mine" and
#: "great screenshot" fire. English spellings go through the guarded path below.
_TRANSLIT_RE = re.compile(
    r"\b(?:sik?rin[\s\-_]+sh[ou]t|sik?rinsh[ou]t|skrin[\s\-_]+shot|skrinshot)\b",
    re.IGNORECASE,
)

#: "first screenshot", "screenshot first", "1st ss first", "first ss".
_FIRST_PHRASE_RE = re.compile(
    rf"(?:\b{_FIRST}\b[\s\W]*(?:the\s+)?{_CORE}\b|\b{_CORE}\b[\s\W]*{_FIRST}\b)",
    re.IGNORECASE,
)

#: A bare trigger: "screenshot", "ss", "send ss", "screenshot pls".
_CORE_RE = re.compile(rf"\b{_CORE}\b", re.IGNORECASE)

#: "send screenshot", "drop the ss" - a verb in front of the trigger.
_VERB_PHRASE_RE = re.compile(
    rf"\b{_VERB}\b[\s\W]*(?:the\s+|a\s+|your\s+|ur\s+)?{_CORE}\b",
    re.IGNORECASE,
)

#: Reporting language. "screenshot was mine", "ss won" is a bystander describing
#: a race that is over, exactly as in the first-comment matcher.
_PAST_RE = re.compile(
    r"\b(?:won|was|were|had|did|mine|yours|theirs|ours|lost|sent already)\b",
    re.IGNORECASE,
)

#: Words that mean the message is about a picture in some *other* sense. A
#: "screenshot of your balance" is a scam-bait instruction from a stranger, and
#: posting the owner's stored picture at it is wrong. These are rejected before
#: the length guard, because they are the case the guard cannot see.
_UNSAFE_RE = re.compile(
    r"\b(?:balance|wallet|password|passcode|otp|pin|card|private\s+key|"
    r"seed\s+phrase|id\s+card|passport|kyc|selfie|deposit|withdraw|"
    r"payment|receipt|proof|bank|account\s+number|login|screen\s+recording)\b",
    re.IGNORECASE,
)

#: A judgement about a picture. "nice shot" and "great screenshot" are people
#: talking about one that already exists - exactly the message a screener must
#: never answer with a stored image. Checked before the length guard because it
#: is short enough to pass it.
_OPINION_RE = re.compile(
    r"\b(?:nice|good|great|awesome|amazing|beautiful|cool|perfect|excellent|"
    r"lovely|dope|sick|clean|fire|better|best|worse|worst|bad|useless|boring|"
    r"helpful|useful|clear|blurry|fake|real|same|another|other|old|new|"
    r"yesterday|tomorrow|last|previous|already|still)\b",
    re.IGNORECASE,
)

_PUNCT_RE = re.compile(r"[^\w\s'’አ-ፚ🔥⚡🎯🎁🏁📸🙏👇-]+", re.UNICODE)


def _squash(text: str) -> str:
    """Words only, lowercased: decoration and punctuation removed."""
    return _PUNCT_RE.sub(" ", text).strip().lower()


def _within_length(text: str) -> bool:
    words = text.split()
    return len(words) <= MAX_TRIGGER_WORDS and len(text) <= MAX_TRIGGER_CHARS


def _only_filler_around_trigger(text: str) -> bool:
    """True when every word is filler or the trigger itself.

    "send screenshot" and "screenshot first pls" are instructions; "the
    screenshot from yesterday's class was useful" is prose. The difference is
    that the prose carries its own content words.
    """
    words = text.split()
    if not words:
        return False
    for word in words:
        bare = word.strip(".,!?")
        if not bare:
            continue
        if bare in _FILLER:
            continue
        if _CORE_RE.fullmatch(bare) or _FIRST_PHRASE_RE.fullmatch(bare):
            continue
        if _VERB_PHRASE_RE.fullmatch(bare):
            continue
        return False
    return True


def is_screenshot_request(text: str, *, custom: Sequence[str] = ()) -> bool:
    """True when the message asks for a screenshot and nothing else.

    Accepts every spelling of the request, in English, transliteration and
    Amharic, with or without decoration; rejects sentences that merely contain
    the words, and rejects any message that is really asking for a screenshot of
    something private.

    ``custom`` is the group's own trigger words, and they take priority: any
    word found anywhere in the message fires the race, before the length cap,
    the opinion guard and the past-tense guard below. Those exist to keep the
    *built-in* vocabulary off ordinary chat - a word the owner typed on purpose
    is not subject to them. The private-data guard above is the one exception:
    no word the owner sets should make the bot answer "send pic of your
    balance" with a stored picture.
    """
    if not text:
        return False
    raw = text.strip()
    # Ahead of the owner's words on purpose: it is a safety rail, not a
    # recogniser. See the docstring.
    if _UNSAFE_RE.search(raw):
        return False

    # Owner's words next, and decisive: a bare substring match, no guards.
    if custom_trigger_hit(text, custom):
        return True

    # Amharic is checked on the raw text: the Ethiopic block is not punctuation
    # and must not be squashed away before the match.
    if _AMHARIC_RE.search(raw):
        return True
    if _TRANSLIT_RE.search(raw):
        return True
    if _CAMERA_ONLY_RE.match(raw):
        return True

    squashed = _squash(raw)
    if not squashed:
        return False

    # Past tense means the race is over and someone is describing it.
    if _PAST_RE.search(squashed):
        return False
    # So does an opinion: "nice shot" is a comment on a picture, not a request
    # for one.
    if _OPINION_RE.search(squashed):
        return False

    if not (
        _FIRST_PHRASE_RE.search(squashed)
        or _VERB_PHRASE_RE.search(squashed)
        or _CORE_RE.search(squashed)
    ):
        return False

    return _within_length(squashed) or _only_filler_around_trigger(squashed)
