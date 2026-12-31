"""Channel Q&A Mode: questions from a channel, answers as a private DM.

The mode is separate from group answering. These tests pin the three halves of
that separation:

1. the owner-written source/destination strings normalise to Telegram forms;
2. the manager resolves a *channel* and a *personal account*, installs a route
   only when both are valid, and sends answers with ``client.send_message`` to
   the destination instead of replying in the source chat;
3. mode-off, unresolved, other-chat and enabled-group messages keep their old
   behaviour.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon.errors import UserIsBlockedError
from telethon.tl.types import Channel, ChatPhotoEmpty, User

from qna_bot.ai.engine import AIEngine, AnswerResult
from qna_bot.dashboard.context import AppContext
from qna_bot.dashboard.keyboards import channel_mode_kb, main_dashboard_kb
from qna_bot.dashboard.states import DashboardStates
from qna_bot.storage.crypto import SecretCipher
from qna_bot.storage.database import Database
from qna_bot.userbot.channel_mode import normalize_channel_source, normalize_destination
from qna_bot.userbot.manager import UserbotManager

SOURCE_ID = -1001234567890
OTHER_CHANNEL_ID = -1009876543210
GROUP_CHAT_ID = -1005555555555
SENDER_ID = 4242


def _channel(channel_id: int, title: str, username: str | None = None) -> Channel:
    return Channel(
        id=channel_id,
        title=title,
        username=username,
        megagroup=False,
        broadcast=True,
        photo=ChatPhotoEmpty(),
        date=datetime.now(UTC),
    )


def _user(user_id: int = 777, username: str = "destuser") -> User:
    return User(id=user_id, access_hash=555, first_name="Dest", username=username, bot=False)


# ---------------------------------------------------------------------------
# Username normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@SourceChan", "@SourceChan"),
        ("sourcechan", "@sourcechan"),
        ("t.me/sourcechan", "@sourcechan"),
        ("https://t.me/sourcechan/", "@sourcechan"),
        ("https://telegram.me/sourcechan", "@sourcechan"),
        ("-1001234567890", "-1001234567890"),
        ("https://t.me/+AbC123", None),
        ("https://t.me/joinchat/AbC123", None),
        ("@ab", None),
        ("1sourcechan", None),
        ("12345", None),
        ("", None),
        (None, None),
    ],
)
def test_channel_source_normalisation(raw, expected) -> None:
    assert normalize_channel_source(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@DestUser", "@DestUser"),
        ("destuser", "@destuser"),
        ("https://t.me/destuser", "@destuser"),
        ("-1001234567890", None),
        ("https://t.me/+AbC123", None),
        ("@ab", None),
        ("1destuser", None),
        ("dest user", None),
        ("", None),
        (None, None),
    ],
)
def test_destination_normalisation(raw, expected) -> None:
    assert normalize_destination(raw) == expected


@pytest.mark.asyncio
async def test_channel_mode_settings_round_trip(tmp_path) -> None:
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    try:
        await db.set_setting("channel_mode_enabled", True)
        await db.set_setting("channel_mode_source", "@sourcechan")
        await db.set_setting("channel_mode_destination", "@destuser")

        values = await db.get_settings(
            (
                "channel_mode_enabled",
                "channel_mode_source",
                "channel_mode_destination",
            )
        )

        assert values == {
            "channel_mode_enabled": True,
            "channel_mode_source": "@sourcechan",
            "channel_mode_destination": "@destuser",
        }
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Manager routing
# ---------------------------------------------------------------------------


class _FakeTelegramClient:
    def __init__(
        self,
        entities: dict[str, object] | None = None,
        *,
        send_error: Exception | None = None,
    ) -> None:
        self.entities = entities or {}
        self.send_error = send_error
        self.sent: list[tuple[object, object]] = []
        self.resolved_refs: list[object] = []

    def is_connected(self) -> bool:
        return True

    async def get_entity(self, ref):
        self.resolved_refs.append(ref)
        value = self.entities[ref]
        if isinstance(value, Exception):
            raise value
        return value

    async def send_message(self, peer, text):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((peer, text))


def _event(text: str = "What is the capital of Kenya?", *, chat_id: int = SOURCE_ID, msg_id: int = 101):
    event = MagicMock()
    event.out = False
    event.is_private = False
    event.chat_id = chat_id
    event.id = msg_id
    event.sender_id = SENDER_ID
    event.raw_text = text
    event.message = SimpleNamespace(photo=None, document=None, from_id=None)
    event.get_sender = AsyncMock(return_value=None)
    event.get_reply_message = AsyncMock(return_value=None)
    event.download_media = AsyncMock(return_value=None)
    sent: list[tuple[str, str]] = []
    event.reply = AsyncMock(side_effect=lambda t: sent.append(("reply", t)))
    event.respond = AsyncMock(side_effect=lambda t: sent.append(("respond", t)))
    event.sent = sent
    return event


async def _manager(
    tmp_path,
    *,
    enabled: bool = True,
    entities: dict[str, object] | None = None,
    send_error: Exception | None = None,
    with_group: bool = False,
):
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    engine = AIEngine()
    mgr = UserbotManager(db, engine)

    if entities is None:
        entities = {
            "@sourcechan": _channel(1234567890, "Quiz Channel", "sourcechan"),
            "@destuser": _user(),
        }
    fake_client = _FakeTelegramClient(entities, send_error=send_error)
    mgr._client = fake_client  # type: ignore[assignment]
    mgr._me_id = 999999

    if with_group:
        group = await db.upsert_group_metadata(GROUP_CHAT_ID, "Normal Group")
        group.enabled = True
        group.sender_filter = "all"
        group.cooldown_seconds = 0
        await db.save_group(group)

    await db.set_setting("channel_mode_enabled", enabled)
    await db.set_setting("channel_mode_source", "@sourcechan")
    await db.set_setting("channel_mode_destination", "@destuser")
    await db.set_provider_key("groq", "test-key")
    await mgr.reload_cache()
    mgr._global_enabled = True

    ai_calls: list[dict[str, object]] = []

    async def fake_answer(**kwargs):
        ai_calls.append(kwargs)
        return AnswerResult(
            answered=True, answer="Nairobi", provider="groq", model="m", latency_ms=9
        )

    engine.answer_question = fake_answer  # type: ignore[assignment]
    return db, engine, mgr, fake_client, ai_calls


@pytest.mark.asyncio
async def test_channel_question_is_answered_by_dm_not_in_the_channel(tmp_path) -> None:
    db, engine, mgr, client, ai_calls = await _manager(tmp_path)
    try:
        event = _event()
        await mgr._on_new_message(event)

        assert len(client.sent) == 1
        sent_peer, sent_text = client.sent[0]
        assert sent_text == "Nairobi"
        # The DM goes to the peer resolved at route-install time (an
        # InputPeerUser for user 777), not a username string Telethon would
        # have to resolve again on the send path.
        assert sent_peer == "@destuser" or getattr(sent_peer, "user_id", None) == 777
        assert event.sent == []
        event.reply.assert_not_awaited()
        event.respond.assert_not_awaited()
        assert len(ai_calls) == 1
        # Channel Q&A is where censored-player giveaway photos arrive, so the
        # synthetic channel group carries the identification feature on.
        assert ai_calls[0]["player_identification_enabled"] is True
        assert mgr.counters["answers_sent"] == 1
        assert any(
            d["outcome"] == "answered" and "DM @destuser" in str(d["detail"])
            for d in mgr.recent_decisions
        )
        status = mgr.channel_mode_status()
        assert status["enabled"] is True
        assert status["resolved"] is True
        assert status["source_id"] == SOURCE_ID
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_channel_mode_does_not_fetch_a_replied_image(tmp_path) -> None:
    """A broadcast post has no replied-to photo to inherit. The generic
    path would spend a Telegram round trip on get_reply_message for an
    image-ref phrasing; channel mode must not."""
    db, engine, mgr, client, ai_calls = await _manager(tmp_path)
    try:
        event = _event("What is the answer in the image?")
        event.get_reply_message = AsyncMock(
            side_effect=AssertionError("channel posts must not fetch a reply")
        )
        await mgr._on_new_message(event)
        event.get_reply_message.assert_not_awaited()
        assert len(client.sent) == 1
        assert len(ai_calls) == 1
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_channel_burst_shares_one_routing_read(tmp_path) -> None:
    """Simultaneous channel posts must not each queue on SQLite for the
    routing/keys read before calling the provider: the first post reads,
    the burst reuses that read."""
    db, engine, mgr, client, ai_calls = await _manager(tmp_path)
    try:
        calls = {"keys": 0, "settings": 0}
        orig_keys = db.get_all_provider_keys
        orig_settings = db.get_settings

        async def counting_keys():
            calls["keys"] += 1
            return await orig_keys()

        async def counting_settings(keys):
            calls["settings"] += 1
            return await orig_settings(keys)

        db.get_all_provider_keys = counting_keys  # type: ignore[assignment]
        db.get_settings = counting_settings  # type: ignore[assignment]

        await mgr._on_new_message(_event(msg_id=101))
        # settings is read twice on a miss: once directly, once inside
        # get_all_provider_keys. The burst assertion below is the point.
        assert calls["keys"] == 1 and calls["settings"] >= 1

        calls["keys"] = calls["settings"] = 0
        await mgr._on_new_message(_event(msg_id=102))
        await mgr._on_new_message(_event(msg_id=103))

        assert calls == {"keys": 0, "settings": 0}, "burst posts reuse the shared read"
        assert len(ai_calls) == 3
        assert len(client.sent) == 3
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_mode_off_leaves_channel_messages_ignored(tmp_path) -> None:
    db, engine, mgr, client, ai_calls = await _manager(tmp_path, enabled=False)
    try:
        event = _event()
        await mgr._on_new_message(event)

        assert client.sent == []
        assert event.sent == []
        assert ai_calls == []
        assert mgr.recent_decisions[-1]["outcome"] == "skip:group_not_enabled"
        assert mgr.channel_mode_status()["resolved"] is False
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_messages_from_other_channels_are_unaffected(tmp_path) -> None:
    db, engine, mgr, client, ai_calls = await _manager(tmp_path)
    try:
        event = _event(chat_id=OTHER_CHANNEL_ID)
        await mgr._on_new_message(event)

        assert client.sent == []
        assert event.sent == []
        assert ai_calls == []
        assert mgr.recent_decisions[-1]["outcome"] == "skip:group_not_enabled"
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_enabled_groups_still_answer_in_place_with_mode_on(tmp_path) -> None:
    """No collateral: the DM route must not steal ordinary group answers."""
    db, engine, mgr, client, _ai_calls = await _manager(tmp_path, with_group=True)
    try:
        event = _event(chat_id=GROUP_CHAT_ID)
        await mgr._on_new_message(event)

        assert event.sent == [("reply", "Nairobi")]
        assert client.sent == []
        assert mgr.counters["answers_sent"] == 1
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_first_comment_race_does_not_fire_in_channel_mode(tmp_path) -> None:
    """The synthetic channel configuration has both races off and no picture."""
    db, engine, mgr, client, ai_calls = await _manager(tmp_path)
    try:
        event = _event("first comment")
        await mgr._on_new_message(event)

        assert client.sent == []
        assert event.sent == []
        assert ai_calls == []
        assert not any(
            "first_comment" in str(d.get("detail") or "") for d in mgr.recent_decisions
        )
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_unresolvable_source_makes_the_mode_inert(tmp_path) -> None:
    entities = {
        "@sourcechan": RuntimeError("no such channel"),
        "@destuser": _user(),
    }
    db, engine, mgr, client, ai_calls = await _manager(tmp_path, entities=entities)
    try:
        status = mgr.channel_mode_status()
        assert status["resolved"] is False
        assert "RuntimeError" in str(status["error"])

        event = _event()
        await mgr._on_new_message(event)

        assert client.sent == []
        assert ai_calls == []
        assert mgr.recent_decisions[-1]["outcome"] == "skip:group_not_enabled"
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_destination_must_be_a_personal_account(tmp_path) -> None:
    entities = {
        "@sourcechan": _channel(1234567890, "Quiz Channel", "sourcechan"),
        "@destuser": _channel(2222222222, "Some Channel", "destuser"),
    }
    db, engine, mgr, client, ai_calls = await _manager(tmp_path, entities=entities)
    try:
        status = mgr.channel_mode_status()
        assert status["resolved"] is False
        assert "not a personal account" in str(status["error"])

        event = _event()
        await mgr._on_new_message(event)

        assert client.sent == []
        assert ai_calls == []
        assert mgr.recent_decisions[-1]["outcome"] == "skip:group_not_enabled"
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_channel_resolution_is_paused_during_a_pending_login(tmp_path) -> None:
    """OTP safety: Channel Q&A must not add Telegram calls mid-login.

    ``reload_cache`` is shared by the dashboard and by login attach, so the new
    mode's entity lookups are skipped entirely while a phone login is pending.
    The route resolves on the next reload after login completes.
    """
    db, engine, mgr, client, _ai_calls = await _manager(tmp_path)
    try:
        client.resolved_refs.clear()
        mgr._login = SimpleNamespace(has_pending=True)  # type: ignore[assignment]

        await mgr.reload_cache()

        assert client.resolved_refs == []
        status = mgr.channel_mode_status()
        assert status["resolved"] is False
        assert "login is in progress" in str(status["error"])
    finally:
        await engine.close()
        await db.close()


@pytest.mark.asyncio
async def test_failed_dm_is_recorded_without_crashing(tmp_path) -> None:
    db, engine, mgr, client, _ai_calls = await _manager(
        tmp_path, send_error=UserIsBlockedError(request=None)
    )
    try:
        event = _event()
        await mgr._on_new_message(event)

        assert client.sent == []
        assert event.sent == []
        assert mgr.counters["answers_sent"] == 0
        assert mgr.recent_decisions[-1]["outcome"] == "skip:dm_failed"
        assert "@destuser" in str(mgr.recent_decisions[-1]["detail"])
    finally:
        await engine.close()
        await db.close()


# ---------------------------------------------------------------------------
# Dashboard controls
# ---------------------------------------------------------------------------


class _Callback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = MagicMock()
        self.message.edit_text = AsyncMock()
        self.message.answer = AsyncMock()
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()
        self.answer_text: str | None = None
        self.answer_alert: str | None = None

    async def answer(self, text: str | None = None, show_alert: bool = False, **_kw) -> None:
        if show_alert:
            self.answer_alert = text
        else:
            self.answer_text = text

    @property
    def shown_text(self) -> str:
        if self.message.edit_text.await_args is not None:
            return self.message.edit_text.await_args.args[0]
        if self.bot.edit_message_text.await_args is not None:
            return self.bot.edit_message_text.await_args.kwargs.get("text", "")
        return ""


class _State:
    def __init__(self) -> None:
        self.current = None
        self.cleared = False

    async def set_state(self, state) -> None:
        self.current = state

    async def clear(self) -> None:
        self.current = None
        self.cleared = True

    async def get_data(self):
        return {}

    async def update_data(self, **_kw):
        return {}


class _Message:
    def __init__(self, text: str) -> None:
        self.text = text
        self.answer = AsyncMock()

    @property
    def answered_text(self) -> str:
        if self.answer.await_args is None:
            return ""
        return str(self.answer.await_args.args[0])


def _callbacks(keyboard) -> set[str]:
    return {
        str(button.callback_data)
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    }


async def _dashboard_ctx(tmp_path, status: dict[str, object]):
    db = Database(tmp_path / "b.db", SecretCipher.from_env_or_file(None, tmp_path / ".k"))
    await db.connect()
    env = MagicMock()
    env.db_path = tmp_path / "b.db"
    userbot = MagicMock(spec=UserbotManager)
    userbot.reload_cache = AsyncMock()
    userbot.channel_mode_status = MagicMock(return_value=status)
    ctx = AppContext(env=env, db=db, ai=AIEngine(), userbot=userbot)
    return ctx


def _status(**overrides) -> dict[str, object]:
    status: dict[str, object] = {
        "enabled": False,
        "source": "@sourcechan",
        "destination": "@destuser",
        "source_id": SOURCE_ID,
        "source_title": "Quiz Channel",
        "source_resolved": True,
        "destination_resolved": True,
        "resolved": False,
        "error": None,
    }
    status.update(overrides)
    return status


def test_dashboard_keyboard_has_channel_mode_door() -> None:
    assert "chq:menu" in _callbacks(main_dashboard_kb(True, False))
    callbacks = _callbacks(channel_mode_kb(enabled=False))
    assert {"chq:toggle", "chq:set_source", "chq:set_destination", "dash:home"} <= callbacks


@pytest.mark.asyncio
async def test_channel_mode_screen_shows_both_endpoints(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cb_channel_mode

    ctx = await _dashboard_ctx(
        tmp_path, _status(enabled=True, resolved=True)
    )
    try:
        callback = _Callback("chq:menu")
        await cb_channel_mode(callback, ctx, _State())

        assert "@sourcechan" in callback.shown_text
        assert "@destuser" in callback.shown_text
        assert "Quiz Channel" in callback.shown_text
        ctx.userbot.reload_cache.assert_awaited()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_turning_on_requires_source_and_destination(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cb_channel_mode

    ctx = await _dashboard_ctx(
        tmp_path, _status(source=None, destination=None)
    )
    try:
        callback = _Callback("chq:toggle")
        await cb_channel_mode(callback, ctx, _State())

        assert callback.answer_alert is not None
        assert "both" in callback.answer_alert.lower()
        assert await ctx.db.get_setting("channel_mode_enabled") is not True
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_turning_on_saves_the_setting(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cb_channel_mode

    ctx = await _dashboard_ctx(tmp_path, _status(resolved=True))
    try:
        callback = _Callback("chq:toggle")
        await cb_channel_mode(callback, ctx, _State())

        assert await ctx.db.get_setting("channel_mode_enabled") is True
        ctx.userbot.reload_cache.assert_awaited()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_set_source_prompt_enters_the_source_state(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cb_channel_mode

    ctx = await _dashboard_ctx(tmp_path, _status())
    try:
        state = _State()
        callback = _Callback("chq:set_source")
        await cb_channel_mode(callback, ctx, state)

        assert state.current == DashboardStates.waiting_channel_source
        assert "source channel" in callback.shown_text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_invalid_destination_keeps_the_input_state_open(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import msg_channel_destination

    ctx = await _dashboard_ctx(tmp_path, _status())
    try:
        await ctx.db.set_setting("channel_mode_destination", "@oldhandle")
        state = _State()
        message = _Message("@ab")
        await msg_channel_destination(message, ctx, state)

        assert await ctx.db.get_setting("channel_mode_destination") == "@oldhandle"
        assert state.cleared is False
        assert "username" in message.answered_text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_valid_destination_is_normalised_and_saved(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import msg_channel_destination

    ctx = await _dashboard_ctx(
        tmp_path, _status(destination="@DestUser_1")
    )
    try:
        state = _State()
        message = _Message("https://t.me/DestUser_1")
        await msg_channel_destination(message, ctx, state)

        assert await ctx.db.get_setting("channel_mode_destination") == "@DestUser_1"
        assert state.cleared is True
        assert "@DestUser_1" in message.answered_text
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_invalid_source_link_is_rejected(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import msg_channel_source

    ctx = await _dashboard_ctx(tmp_path, _status())
    try:
        state = _State()
        message = _Message("https://t.me/+AbC123")
        await msg_channel_source(message, ctx, state)

        assert await ctx.db.get_setting("channel_mode_source") is None
        assert state.cleared is False
        assert "not a usable" in message.answered_text.lower()
    finally:
        await ctx.ai.close()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_diag_reports_the_active_channel_route(tmp_path) -> None:
    from qna_bot.dashboard.handlers.dashboard import cmd_diag

    ctx = await _dashboard_ctx(
        tmp_path, _status(enabled=True, resolved=True)
    )
    try:
        ctx.userbot.is_connected = True
        ctx.userbot.account_display = "Quiz User"
        ctx.userbot.counters = {
            "messages_seen": 1,
            "answers_sent": 0,
            "own_messages": 0,
        }
        ctx.userbot.recent_decisions = []

        message = MagicMock()
        message.answer = AsyncMock()
        await cmd_diag(message, ctx)

        text = str(message.answer.await_args.args[0])
        assert "Channel Q&A" in text
        assert "@sourcechan" in text
        assert "@destuser" in text
        assert "NOT resolved" not in text
    finally:
        await ctx.ai.close()
        await ctx.db.close()
