"""Only Paired-Channel Posts: answer the channel, ignore the group around it.

A channel with a linked discussion group has every admin post mirrored into
that group. The mirrored message arrives with the *channel* as its sender,
which is what draws the little channel icon above it. The owner of such a
group wants the bot to answer those posts and nothing else - not the members
chatting underneath them.

The switch has to do two opposite things at once, which is why it is not just
another value in "Who triggers":

* the channel's post is answered even under **Admins Only**, because a channel
  can never appear in the group's admin list (that is precisely why the admin
  filter used to drop every one of them);
* every other sender is refused even under **Everyone**.
"""

from __future__ import annotations

import pathlib
import tempfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from qna_bot.ai.engine import AIEngine
from qna_bot.dashboard.keyboards import group_config_kb
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.manager import UserbotManager

CHAT_ID = -1001234567890
CHANNEL_ID = -1009999999999  # the paired channel
MEMBER_ID = 4242
ADMIN_ID = 999

QUESTION = "1 በChampions League ታሪክ ብዙ ጊዜ ሻምፒዮን የሆነው ክለብ ከReal Madrid በኋላ የትኛው ነው?"


def _event(*, sender_id, from_id=None, fwd_user_id: int | None = None):
    event = MagicMock()
    event.sender_id = sender_id
    event.message.from_id = from_id
    event.message.fwd_from = None
    if fwd_user_id is not None:
        fwd = MagicMock()
        fwd.from_id = MagicMock()
        fwd.from_id.user_id = fwd_user_id
        event.message.fwd_from = fwd
    return event


# ---------------------------------------------------------------------------
# Recognising the mirrored post
# ---------------------------------------------------------------------------


def test_a_channel_posting_into_the_group_is_recognised() -> None:
    event = _event(sender_id=CHANNEL_ID)
    assert UserbotManager._is_paired_channel_post(event, CHAT_ID) is True


def test_the_group_posting_as_itself_is_not_the_paired_channel() -> None:
    """An anonymous admin sends as the group - same negative id, different post."""
    event = _event(sender_id=CHAT_ID)
    assert UserbotManager._is_paired_channel_post(event, CHAT_ID) is False


@pytest.mark.parametrize("sender_id", [MEMBER_ID, ADMIN_ID, None])
def test_a_person_is_never_a_channel_post(sender_id) -> None:
    event = _event(sender_id=sender_id)
    assert UserbotManager._is_paired_channel_post(event, CHAT_ID) is False


# ---------------------------------------------------------------------------
# End to end: what the switch lets through
# ---------------------------------------------------------------------------


async def _run(
    *,
    sender_id: int,
    text: str = QUESTION,
    sender_filter: str = "admins",
    channel_posts_only: bool = False,
    first_comment_enabled: bool = False,
    message_id: int = 1,
    fwd_user_id: int | None = None,
):
    """Deliver one message through the real handler and report what happened."""
    tmp = pathlib.Path(tempfile.mkdtemp())
    db = Database(tmp / "b.db", SecretCipher.from_env_or_file(None, tmp / ".k"))
    await db.connect()
    try:
        engine = AIEngine()
        mgr = UserbotManager(db, engine)
        group = await db.upsert_group_metadata(CHAT_ID, "Cc")
        group.enabled = True
        group.sender_filter = sender_filter
        group.channel_posts_only = channel_posts_only
        group.first_comment_enabled = first_comment_enabled
        group.cooldown_seconds = 0
        await db.save_group(group)
        await db.set_provider_key("groq", "k")
        await mgr.reload_cache()
        mgr._global_enabled = True
        mgr._admin_cache[CHAT_ID] = (10e9, {ADMIN_ID}, True)

        async def fake_answer(**kwargs):
            from qna_bot.ai.engine import AnswerResult

            return AnswerResult(
                answered=True, answer="Real Madrid", provider="groq", model="m", latency_ms=9
            )

        engine.answer_question = fake_answer  # type: ignore[assignment]

        event = _event(sender_id=sender_id, fwd_user_id=fwd_user_id)
        event.out = False
        event.is_private = False
        event.chat_id = CHAT_ID
        event.id = message_id
        event.raw_text = text
        event.download_media = AsyncMock(return_value=None)
        event.get_reply_message = AsyncMock(return_value=None)
        sent: list[str] = []
        event.reply = AsyncMock(side_effect=lambda t: sent.append(t))
        event.respond = AsyncMock(side_effect=lambda t: sent.append(t))

        await mgr._on_new_message(event)
        decisions = [(d["outcome"], str(d["detail"])) for d in mgr.recent_decisions]
        await engine.close()
        return sent, decisions
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_the_channels_post_is_answered_even_under_admins_only() -> None:
    """The whole point: a channel can never be an admin, so Admins Only must
    not be what stops the mirrored post."""
    sent, decisions = await _run(
        sender_id=CHANNEL_ID, sender_filter="admins", channel_posts_only=True
    )
    assert sent == ["Real Madrid"], decisions
    assert decisions[0][0] == "answered", decisions


@pytest.mark.asyncio
async def test_an_admins_message_is_refused_when_the_switch_is_on() -> None:
    """Even the group's own admins stop being answered - only the channel is."""
    sent, decisions = await _run(
        sender_id=ADMIN_ID, sender_filter="admins", channel_posts_only=True
    )
    assert sent == []
    outcome, detail = decisions[0]
    assert outcome == "skip:not_channel_post"
    assert "paired channel" in detail


@pytest.mark.asyncio
async def test_everyone_mode_still_refuses_non_channel_senders_when_on() -> None:
    """The switch is stricter than Who triggers, not looser."""
    sent, decisions = await _run(
        sender_id=MEMBER_ID, sender_filter="all", channel_posts_only=True
    )
    assert sent == []
    assert decisions[0][0] == "skip:not_channel_post"


@pytest.mark.asyncio
async def test_the_switch_off_changes_nothing() -> None:
    """Default OFF: the sender filter is exactly what it was before."""
    sent, _ = await _run(sender_id=MEMBER_ID, sender_filter="all", channel_posts_only=False)
    assert sent == ["Real Madrid"]

    sent, decisions = await _run(
        sender_id=CHANNEL_ID, sender_filter="admins", channel_posts_only=False
    )
    assert sent == []
    assert decisions[0][0] == "skip:not_admin"


@pytest.mark.asyncio
async def test_the_gate_runs_before_the_instant_races() -> None:
    """A member typing "first comment" must not win a race in a channel-only
    group: the switch sits ahead of every answering path, not just the AI."""
    sent, decisions = await _run(
        sender_id=MEMBER_ID,
        text="first comment",
        sender_filter="all",
        channel_posts_only=True,
        first_comment_enabled=True,
    )
    assert sent == []
    assert decisions[0][0] == "skip:not_channel_post"


# ---------------------------------------------------------------------------
# The setting itself: storage, migration, snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_switch_defaults_off_and_round_trips(tmp_path) -> None:
    db = Database(tmp_path / "s.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        group = await db.upsert_group_metadata(CHAT_ID, "Cc")
        assert group.channel_posts_only is False

        group.channel_posts_only = True
        await db.save_group(group)
        again = await db.get_group(CHAT_ID)
        assert again is not None and again.channel_posts_only is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_database_from_before_this_switch_gains_the_column(tmp_path) -> None:
    """An existing deployment upgrades in place: no crash, default OFF."""
    import aiosqlite

    legacy = tmp_path / "legacy.db"
    conn = await aiosqlite.connect(legacy)
    await conn.execute(
        """
        CREATE TABLE groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            username TEXT,
            enabled INTEGER NOT NULL DEFAULT 0,
            sender_filter TEXT NOT NULL DEFAULT 'admins',
            answer_style TEXT NOT NULL DEFAULT 'giveaway',
            detection_mode TEXT NOT NULL DEFAULT 'giveaway_aggressive',
            local_math_enabled INTEGER NOT NULL DEFAULT 1,
            cooldown_seconds REAL NOT NULL DEFAULT 1.0,
            human_delay_ms INTEGER NOT NULL DEFAULT 0,
            reply_to_message INTEGER NOT NULL DEFAULT 1,
            trigger_keywords TEXT NOT NULL DEFAULT '',
            context_messages INTEGER NOT NULL DEFAULT 0,
            vision_enabled INTEGER NOT NULL DEFAULT 1,
            forex_enabled INTEGER NOT NULL DEFAULT 0,
            forex_live_data INTEGER NOT NULL DEFAULT 1,
            first_comment_enabled INTEGER NOT NULL DEFAULT 0,
            screenshot_enabled INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await conn.execute("INSERT INTO groups (chat_id, title, enabled) VALUES (?, ?, 1)", (CHAT_ID, "Cc"))
    await conn.commit()
    await conn.close()

    db = Database(legacy, SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        group = await db.get_group(CHAT_ID)
        assert group is not None
        assert group.channel_posts_only is False  # the new column, old default
        # ...and it is writable afterwards, or the toggle would crash on save.
        group.channel_posts_only = True
        await db.save_group(group)
        again = await db.get_group(CHAT_ID)
        assert again is not None and again.channel_posts_only is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_the_switch_travels_in_a_state_snapshot(tmp_path) -> None:
    src = Database(tmp_path / "a.db", SecretCipher.from_env_or_file(None, tmp_path / "ka"))
    dst = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / "kb"))
    await src.connect()
    await dst.connect()
    try:
        group = await src.upsert_group_metadata(CHAT_ID, "Cc")
        group.enabled = True
        group.channel_posts_only = True
        await src.save_group(group)

        encoded = await src.export_state_b64()
        await dst.import_state_b64(encoded)

        restored = await dst.get_group(CHAT_ID)
        assert restored is not None and restored.channel_posts_only is True
    finally:
        await src.close()
        await dst.close()


# ---------------------------------------------------------------------------
# The dashboard: the button and what it saves
# ---------------------------------------------------------------------------


def test_the_settings_screen_offers_the_switch_next_to_the_trigger_controls() -> None:
    from qna_bot.storage.database import GroupConfig

    group = GroupConfig(chat_id=CHAT_ID, title="Cc")
    buttons = [b for row in group_config_kb(group, 0, "d").inline_keyboard for b in row]
    switch = next(b for b in buttons if "Only Paired-Channel Posts" in (b.text or ""))
    assert switch.callback_data == f"gcfg:{CHAT_ID}:chpost:0:d"
    assert switch.text is not None and switch.text.endswith("OFF")

    group.channel_posts_only = True
    buttons = [b for row in group_config_kb(group, 0, "d").inline_keyboard for b in row]
    switch = next(b for b in buttons if "Only Paired-Channel Posts" in (b.text or ""))
    assert switch.text is not None and switch.text.endswith("ON")

    # One button per row: the row layout was rebuilt by hand when this landed.
    assert all(len(row) == 1 for row in group_config_kb(group, 0, "d").inline_keyboard)


@pytest.mark.asyncio
async def test_tapping_the_switch_saves_it(tmp_path) -> None:
    from qna_bot.dashboard.handlers.groups import cb_group_cfg_update

    db = Database(tmp_path / "t.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        await db.upsert_group_metadata(CHAT_ID, "Cc")

        ctx, state = _ctx_and_state(db, tmp_path)
        callback = _Callback(f"gcfg:{CHAT_ID}:chpost:0:d")
        await cb_group_cfg_update(callback, ctx, state)

        group = await db.get_group(CHAT_ID)
        assert group is not None and group.channel_posts_only is True
        assert "Only Paired-Channel Posts" in callback.shown_text

        # Tapping again turns it back off.
        callback2 = _Callback(f"gcfg:{CHAT_ID}:chpost:0:d")
        await cb_group_cfg_update(callback2, ctx, state)
        group = await db.get_group(CHAT_ID)
        assert group is not None and group.channel_posts_only is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Helpers for the dashboard callback tests
# ---------------------------------------------------------------------------


class _Callback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.message.answer = AsyncMock()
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
    userbot = MagicMock(spec=UserbotManager)
    userbot.reload_cache = AsyncMock()
    userbot.refresh_group_admins = AsyncMock(return_value=set())
    # The toggle handler never asks the engine anything; a mock keeps this
    # test about the switch instead of about the AI client's lifecycle.
    ctx = AppContext(env=env, db=db, ai=MagicMock(), userbot=userbot)
    return ctx, _state()


@pytest.mark.asyncio
async def test_diag_names_the_switch_instead_of_an_admin_count(tmp_path) -> None:
    """/diag must describe the gate that is actually in the path.

    For a channel-only group the admin list is irrelevant - the sender filter
    is overridden - so reporting "N admins" would be a claim about a gate that
    is not being consulted.
    """
    from qna_bot.dashboard.context import AppContext
    from qna_bot.dashboard.handlers.dashboard import cmd_diag

    db = Database(tmp_path / "d.db", SecretCipher.from_env_or_file(None, tmp_path / "k"))
    await db.connect()
    try:
        group = await db.upsert_group_metadata(CHAT_ID, "Cc")
        group.enabled = True
        group.sender_filter = "admins"
        group.channel_posts_only = True
        await db.save_group(group)

        userbot = MagicMock()
        userbot.is_connected = True
        userbot.counters = MagicMock()
        userbot.counters.as_dict = MagicMock(return_value={})
        userbot.recent_skips = []
        userbot.recent_decisions = []
        userbot._admin_cache = {}  # must not be needed while the switch is on
        ctx = AppContext(env=MagicMock(), db=db, ai=MagicMock(), userbot=userbot)

        message = MagicMock()
        message.answer = AsyncMock()
        await cmd_diag(message, ctx)

        text = message.answer.await_args.args[0]
        line = next(ln for ln in text.splitlines() if "Cc" in ln)
        assert "only paired-channel posts" in line
        # The admin cache was deliberately left empty: if the diag still asked
        # for it, this line would say "admins not fetched yet" instead.
        assert "admin" not in line.lower()
    finally:
        await db.close()
