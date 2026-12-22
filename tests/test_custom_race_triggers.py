"""Per-group custom trigger words for the two races.

The owner's rule, in their words: a set word is recognised "from anywhere even
inside other words ... as long as there is a collection of letters that match
the trigger word letter order and combination". That is a bare substring test,
checked *before* the built-in phrases, and these tests are written against that
sentence rather than against the implementation - if either half changes (the
substring rule, or the priority), something here fails.

Plus the collateral half: the built-in recognisers, the question keywords, the
group gates and the dashboards must all still behave exactly as before for a
group that sets no words at all.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine
from qna_bot.dashboard.context import AppContext
from qna_bot.dashboard.keyboards import group_config_kb
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database, GroupConfig
from qna_bot.userbot.custom_triggers import custom_trigger_hit
from qna_bot.userbot.first_comment import is_first_comment
from qna_bot.userbot.manager import UserbotManager
from qna_bot.userbot.screenshot_race import is_screenshot_request

CHAT_ID = -1001234567890
SENDER_ID = 4242
PNG = b"\x89PNG\r\n\x1a\n" + b"picture" * 40


# ---------------------------------------------------------------------------
# Parsing: one input box, one rule
# ---------------------------------------------------------------------------


def test_words_are_split_trimmed_and_lowercased() -> None:
    group = GroupConfig(
        chat_id=-1, title="x", first_comment_triggers="  Go , GOOO ,,  pic "
    )
    assert group.first_comment_trigger_list() == ["go", "gooo", "pic"]


def test_no_words_means_no_words() -> None:
    """An empty entry must never become a word that matches everything."""
    group = GroupConfig(chat_id=-1, title="x", first_comment_triggers="  ,  ,")
    assert group.first_comment_trigger_list() == []
    assert GroupConfig(chat_id=-1, title="x").screenshot_trigger_list() == []


def test_the_question_keywords_parse_the_same_way() -> None:
    """The shared parser must not have changed the existing keyword feature."""
    group = GroupConfig(chat_id=-1, title="x", trigger_keywords=" Q: , Giveaway ")
    assert group.trigger_keyword_list() == ["q:", "giveaway"]


def test_defaults_are_empty() -> None:
    group = GroupConfig(chat_id=-1, title="x")
    assert group.first_comment_triggers == ""
    assert group.screenshot_triggers == ""


# ---------------------------------------------------------------------------
# The matching rule itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "word", "expected"),
    [
        # A run of letters in order, anywhere: inside a word, across words,
        # at the end, at the start.
        ("letsgo", "go", True),
        ("going home", "go", True),
        ("ego", "go", True),
        ("GO!", "go", True),
        ("please GO now", "go", True),
        ("picture this", "pic", True),
        # Not present at all, or present only in the wrong order.
        ("good luck", "gox", False),
        ("og", "go", False),
        ("", "go", False),
        ("anything", "", False),
    ],
)
def test_the_substring_rule(text: str, word: str, expected: bool) -> None:
    assert custom_trigger_hit(text, [word]) is expected


def test_a_word_list_matches_any_of_its_words() -> None:
    assert custom_trigger_hit("first one", ["second", "one"]) is True
    assert custom_trigger_hit("nothing here", ["second", "one"]) is False


def test_case_is_ignored_on_both_sides() -> None:
    assert custom_trigger_hit("LETSGO", ["GO"]) is True


# ---------------------------------------------------------------------------
# First-comment matcher: custom words first, built-ins after
# ---------------------------------------------------------------------------


def test_a_custom_word_fires_from_inside_another_word() -> None:
    """The owner's example: `go` must be found even inside other words."""
    assert is_first_comment("letsgo now", custom=["go"]) is True
    # The built-in recogniser alone would reject that message.
    assert is_first_comment("letsgo now") is False


def test_a_custom_word_beats_the_length_and_prose_guards() -> None:
    """Priority means the built-in guards do not judge the owner's words."""
    long_sentence = "whoever types go first today wins the prize friends"
    assert is_first_comment(long_sentence) is False
    assert is_first_comment(long_sentence, custom=["go"]) is True


def test_the_built_in_phrases_still_fire_alongside_custom_words() -> None:
    """Custom words add a lane; they do not close the built-in one."""
    assert is_first_comment("first comment", custom=["zzz"]) is True
    assert is_first_comment("1st cmt wins", custom=["zzz"]) is True


def test_a_message_with_neither_word_nor_phrase_does_not_fire() -> None:
    assert is_first_comment("What is the capital of Kenya?", custom=["go"]) is False
    assert is_first_comment("", custom=["go"]) is False


def test_no_custom_words_behaves_exactly_as_before() -> None:
    """The default path: every built-in acceptance and rejection, unchanged."""
    assert is_first_comment("FC") is True
    assert is_first_comment("ፊርስት ኮመንት") is True
    assert is_first_comment("FC Barcelona won") is False
    assert is_first_comment("the first comment on yesterday's post was rude") is False


# ---------------------------------------------------------------------------
# Screenshot matcher: same lane, plus the private-data guard
# ---------------------------------------------------------------------------


def test_a_custom_word_fires_a_screenshot_request_from_inside_a_word() -> None:
    assert is_screenshot_request("look at my pic", custom=["pic"]) is True
    assert is_screenshot_request("look at my pic") is False


def test_a_custom_word_beats_the_length_and_opinion_guards() -> None:
    long_sentence = "bring me a picture of the scoreboard please now"
    assert is_screenshot_request(long_sentence) is False
    assert is_screenshot_request(long_sentence, custom=["pic"]) is True
    # "nice pic" is praise about a picture that exists - an opinion the
    # built-in guard rejects, and the owner's word overrides.
    assert is_screenshot_request("nice pic") is False
    assert is_screenshot_request("nice pic", custom=["pic"]) is True


def test_the_private_data_guard_outranks_a_custom_word() -> None:
    """The one documented exception: no word answers a bank-details request."""
    assert is_screenshot_request("send pic of your balance", custom=["pic"]) is False
    assert is_screenshot_request("ss of my password", custom=["ss"]) is False


def test_the_built_in_request_still_fires_alongside_custom_words() -> None:
    assert is_screenshot_request("ss", custom=["zzz"]) is True
    assert is_screenshot_request("drop the screenshot", custom=["zzz"]) is True


# ---------------------------------------------------------------------------
# End to end: the races, in the manager
# ---------------------------------------------------------------------------


def _event(text: str, *, chat_id: int = CHAT_ID):
    event = MagicMock()
    event.out = False
    event.is_private = False
    event.chat_id = chat_id
    event.id = 101
    event.sender_id = SENDER_ID
    event.raw_text = text
    event.message.from_id = None
    event.message.photo = None
    event.message.document = None
    event.get_sender = AsyncMock()
    sent: list[str] = []
    event.reply = AsyncMock(side_effect=lambda t: sent.append(t))
    event.respond = AsyncMock(side_effect=lambda t: sent.append(t))
    event.client = MagicMock()
    event.client.send_file = AsyncMock()
    return event, sent


async def _manager(tmp_path, *, first_comment_words="", screenshot_words=""):
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    ai = AIEngine()
    mgr = UserbotManager(db, ai)
    group = await db.upsert_group_metadata(CHAT_ID, "Giveaway Arena")
    group.enabled = True
    group.sender_filter = "all"
    group.first_comment_enabled = True
    group.screenshot_enabled = True
    group.first_comment_triggers = first_comment_words
    group.screenshot_triggers = screenshot_words
    await db.save_group(group)
    if screenshot_words:
        await db.save_screenshot(CHAT_ID, PNG, mime="image/png")
    await mgr.reload_cache()
    mgr._global_enabled = True
    return db, ai, mgr


@pytest.mark.asyncio
async def test_a_custom_word_wins_the_first_comment_race(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path, first_comment_words="go")
    try:
        ai.answer_question = AsyncMock(side_effect=AssertionError("no AI"))  # type: ignore[assignment]
        event, sent = _event("letsgo")
        await mgr._on_new_message(event)
        assert sent == ["."], "a word inside another word must still win the race"
        assert mgr.counters["answers_sent"] == 1
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_a_custom_word_wins_the_screenshot_race(tmp_path) -> None:
    db, ai, mgr = await _manager(tmp_path, screenshot_words="pic")
    try:
        ai.answer_question = AsyncMock(side_effect=AssertionError("no AI"))  # type: ignore[assignment]
        event, _ = _event("whats the pic")
        await mgr._on_new_message(event)
        assert event.client.send_file.call_count == 1
        args, kwargs = event.client.send_file.call_args
        assert args[0] == CHAT_ID
        assert args[1].read() == PNG
        assert kwargs["force_document"] is False
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_custom_words_do_not_swallow_ordinary_questions(tmp_path) -> None:
    """A group with words set still answers normal questions normally."""
    db, ai, mgr = await _manager(tmp_path, first_comment_words="go", screenshot_words="pic")
    try:
        async def fake_answer(**kwargs):
            from qna_bot.ai.engine import AnswerResult

            return AnswerResult(
                answered=True, answer="Nairobi", provider="groq",
                model="openai/gpt-oss-120b", latency_ms=42,
            )

        ai.answer_question = fake_answer  # type: ignore[assignment]
        event, sent = _event("What is the capital of Kenya?")
        await mgr._on_new_message(event)
        assert sent == ["Nairobi"]
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_race_toggle_still_gates_its_own_words(tmp_path) -> None:
    """Custom words refine *what* fires; the ON/OFF switch still decides *whether*."""
    db, ai, mgr = await _manager(tmp_path, first_comment_words="go")
    try:
        group = await db.get_group(CHAT_ID)
        group.first_comment_enabled = False
        group.screenshot_enabled = False
        await db.save_group(group)
        await mgr.reload_cache()
        ai.answer_question = AsyncMock(return_value=None)  # type: ignore[assignment]

        event, sent = _event("letsgo")
        await mgr._on_new_message(event)
        assert sent == []

        event2, _ = _event("the pic")
        await mgr._on_new_message(event2)
        assert event2.client.send_file.call_count == 0
    finally:
        await ai.close()
        await db.close()


@pytest.mark.asyncio
async def test_the_group_gates_still_outrank_a_custom_word(tmp_path) -> None:
    """Who-triggers is a gate on the *sender*, not on the words."""
    db, ai, mgr = await _manager(tmp_path, first_comment_words="go")
    try:
        # The gate this test is about is the admins-only sender filter; the
        # fixture defaults to Everyone, which never consults it.
        group = await db.get_group(CHAT_ID)
        group.sender_filter = "admins"
        await db.save_group(group)
        await mgr.reload_cache()
        mgr._is_admin = AsyncMock(return_value=False)  # type: ignore[method-assign]
        ai.answer_question = AsyncMock(return_value=None)  # type: ignore[assignment]

        event, sent = _event("letsgo")
        await mgr._on_new_message(event)
        assert sent == [], "Admins Only must still refuse a non-admin's custom word"
        assert mgr.recent_decisions[-1]["outcome"] == "skip:not_admin"
    finally:
        await ai.close()
        await db.close()


# ---------------------------------------------------------------------------
# Persistence: restart, upgrade, snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_words_round_trip_through_save_and_load(tmp_path) -> None:
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        group = await db.upsert_group_metadata(CHAT_ID, "GA")
        group.first_comment_triggers = "go, gooo"
        group.screenshot_triggers = "pic"
        await db.save_group(group)
        again = await db.get_group(CHAT_ID)
        assert again is not None
        assert again.first_comment_triggers == "go, gooo"
        assert again.screenshot_triggers == "pic"
        assert again.first_comment_trigger_list() == ["go", "gooo"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_legacy_database_gains_the_columns(tmp_path) -> None:
    """An old file must upgrade, default to no words, and stay writable."""
    import sqlite3

    path = tmp_path / "legacy.db"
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
          trigger_keywords TEXT NOT NULL DEFAULT '', context_messages INTEGER NOT NULL DEFAULT 0,
          vision_enabled INTEGER NOT NULL DEFAULT 1, forex_enabled INTEGER NOT NULL DEFAULT 0,
          forex_live_data INTEGER NOT NULL DEFAULT 1, first_comment_enabled INTEGER NOT NULL DEFAULT 0,
          screenshot_enabled INTEGER NOT NULL DEFAULT 0);
        INSERT INTO groups (chat_id, title, enabled) VALUES (-100, 'Legacy', 1);
        """
    )
    con.commit()
    con.close()

    db = Database(path, SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        group = await db.get_group(-100)
        assert group is not None
        assert group.first_comment_triggers == ""
        assert group.screenshot_triggers == ""
        group.first_comment_triggers = "go"
        await db.save_group(group)
        again = await db.get_group(-100)
        assert again is not None and again.first_comment_triggers == "go"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_words_travel_in_a_state_snapshot(tmp_path) -> None:
    src = Database(tmp_path / "a.db", SecretCipher.from_env_or_file(None, tmp_path / "ka"))
    dst = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / "kb"))
    await src.connect()
    await dst.connect()
    try:
        group = await src.upsert_group_metadata(CHAT_ID, "GA")
        group.enabled = True
        group.first_comment_triggers = "go"
        group.screenshot_triggers = "pic"
        await src.save_group(group)

        await dst.import_state_b64(await src.export_state_b64())
        restored = await dst.get_group(CHAT_ID)
        assert restored is not None
        assert restored.first_comment_triggers == "go"
        assert restored.screenshot_triggers == "pic"
    finally:
        await src.close()
        await dst.close()


# ---------------------------------------------------------------------------
# Dashboard: the door, the prompt, the save
# ---------------------------------------------------------------------------


def _buttons(keyboard) -> list:
    return [b for row in keyboard.inline_keyboard for b in row]


def _state():
    state = MagicMock()
    store: dict = {}
    state.get_data = AsyncMock(side_effect=lambda: dict(store))
    state.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    state.set_state = AsyncMock()
    state.store = store
    return state


class _Callback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.answer_text: str | None = None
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


async def _ctx(tmp_path):
    db = Database(tmp_path / "bot.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    await db.upsert_group_metadata(CHAT_ID, "Gold Signals")
    env = MagicMock()
    env.db_path = tmp_path / "bot.db"
    userbot = MagicMock(spec=UserbotManager)
    userbot.reload_cache = AsyncMock()
    return AppContext(env=env, db=db, ai=AIEngine(), userbot=userbot)


def test_the_settings_screen_has_a_door_for_each_race() -> None:
    group = GroupConfig(chat_id=CHAT_ID, title="G", first_comment_triggers="go")
    callbacks = {b.callback_data for b in _buttons(group_config_kb(group, 0, "d"))}
    assert f"gcfg:{CHAT_ID}:fcwords:0:d" in callbacks
    assert f"gcfg:{CHAT_ID}:sswords:0:d" in callbacks


def test_the_button_shows_the_words_and_falls_back_to_built_in() -> None:
    group = GroupConfig(chat_id=CHAT_ID, title="G")
    texts = [b.text for b in _buttons(group_config_kb(group, 0, "d"))]
    assert any(t.startswith("🏁 FC trigger words: built-in") for t in texts)
    assert any(t.startswith("🖼 SS trigger words: built-in") for t in texts)

    group.first_comment_triggers = "go, gooo"
    texts = [b.text for b in _buttons(group_config_kb(group, 0, "d"))]
    assert any("🏁 FC trigger words: go, gooo" in t for t in texts)


@pytest.mark.asyncio
async def test_tapping_the_door_asks_for_the_words(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update
    from qna_bot.dashboard.states import GroupStates

    ctx = await _ctx(tmp_path)
    try:
        state = _state()
        callback = _Callback(f"gcfg:{CHAT_ID}:fcwords:0:d")
        await cb_group_cfg_update(callback, ctx, state)

        assert state.set_state.await_args.args[0] == GroupStates.waiting_first_comment_triggers
        assert state.store["fcw_chat_id"] == CHAT_ID
        # The prompt must state the rule the owner asked for, not hint at it.
        text = callback.shown_text.lower()
        assert "anywhere" in text
        assert "before" in text
        assert "clear" in text
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_the_words_are_saved_and_cleared_from_the_prompt(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_first_comment_triggers

    ctx = await _ctx(tmp_path)
    try:
        state = _state()
        state.store["fcw_chat_id"] = CHAT_ID

        message = MagicMock()
        message.text = "  Go, gooo , pic "
        message.answer = AsyncMock()
        await msg_first_comment_triggers(message, ctx, state)

        group = await ctx.db.get_group(CHAT_ID)
        assert group is not None
        # Stored as typed (trimmed at the ends), parsed to the exact words.
        assert group.first_comment_triggers == "Go, gooo , pic"
        assert group.first_comment_trigger_list() == ["go", "gooo", "pic"]
        assert state.set_state.await_args.args[0] is None
        assert message.answer.await_count == 1
        ctx.userbot.reload_cache.assert_awaited()

        # "clear" puts the built-ins back in charge, same as the keywords box.
        message.text = "clear"
        await msg_first_comment_triggers(message, ctx, state)
        group = await ctx.db.get_group(CHAT_ID)
        assert group is not None and group.first_comment_triggers == ""
        assert group.first_comment_trigger_list() == []
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_the_screenshot_words_box_saves_to_its_own_field(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import msg_screenshot_triggers

    ctx = await _ctx(tmp_path)
    try:
        state = _state()
        state.store["ssw_chat_id"] = CHAT_ID

        message = MagicMock()
        message.text = "pic"
        message.answer = AsyncMock()
        await msg_screenshot_triggers(message, ctx, state)

        group = await ctx.db.get_group(CHAT_ID)
        assert group is not None
        assert group.screenshot_triggers == "pic"
        assert group.first_comment_triggers == "", "the two lists are independent"
    finally:
        await ctx.ai.close()
        await ctx.db.close()


def test_the_settings_text_points_at_both_word_boxes() -> None:
    from qna_bot.dashboard.handlers.groups import _group_settings_text

    text = _group_settings_text(GroupConfig(chat_id=CHAT_ID, title="G"))
    assert "FC trigger" in text
    assert "SS trigger" in text
    assert "matched anywhere" in text.lower()
