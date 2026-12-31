"""Telethon Userbot lifecycle, in-bot interactive login, group sync, and Q&A responder."""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, events, utils
from telethon.errors import (
    ChatWriteForbiddenError,
    FloodWaitError,
    UserBannedInChannelError,
    UserIsBlockedError,
    UsernameNotOccupiedError,
    UserPrivacyRestrictedError,
)
from telethon.sessions import StringSession
from telethon.tl.types import (
    Channel,
    ChannelParticipantsAdmins,
    Document,
    MessageMediaPhoto,
    PeerChannel,
    Photo,
    User,
)

from ..ai.engine import AIEngine, AnswerResult
from ..ai.providers import DEFAULT_SPEED_MODE, PROVIDERS
from ..ai.text_cleanup import prepare_incoming, wants_inherited_image
from ..ai.vision import MAX_IMAGE_EDGE
from ..storage.database import Database, GroupConfig
from .channel_mode import normalize_channel_source, normalize_destination
from .filters import describe_reason, should_evaluate_message
from .first_comment import (
    FIRST_COMMENT_ANSWER,  # noqa: F401 - re-exported for older callers
    is_first_comment,
)
from .human_delay import wait_for_send
from .login import (
    CodeDelivery,
    LoginResult,
    LoginStatus,
    PhoneLoginSession,
    QrLoginSession,
    make_login_client,
    render_qr_png,
    translate_send_error,
)
from .screenshot_race import is_screenshot_request
from .service_chat import SERVICE_CHAT_USER_ID, extract_login_code

#: Telethon's own rule for leaving a photo alone before uploading it: an RGB
#: image inside these bounds is sent exactly as stored, anything else is
#: re-encoded first (``telethon.client.uploads._resize_photo_if_needed``).
#: Only that no-op case may be uploaded directly by this bot, so a reused
#: handle always delivers the very bytes Telethon would have delivered.
_UPLOAD_MAX_EDGE = 2560
_UPLOAD_MAX_BYTES = 10_000_000


def _uploads_unchanged(image: bytes) -> bool:
    """True when uploading ``image`` as-is equals what Telethon would upload."""
    if not image or len(image) > _UPLOAD_MAX_BYTES:
        return False
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - Pillow ships with qrcode[pil]
        return False
    try:
        with Image.open(io.BytesIO(image)) as probe:
            return (
                probe.mode == "RGB"
                and probe.width <= _UPLOAD_MAX_EDGE
                and probe.height <= _UPLOAD_MAX_EDGE
            )
    except Exception:  # noqa: BLE001 - an unreadable picture uses the direct path
        return False


__all__ = ["CodeDelivery", "LoginResult", "LoginStatus", "UserbotManager"]

logger = logging.getLogger(__name__)

NotifyCallback = Callable[[str], Awaitable[None]]


class UserbotManager:
    """Manages the connected Telegram user account (Telethon) and real-time Q&A pipeline."""

    ADMIN_CACHE_TTL = 600.0  # 10 minutes
    ADMIN_REFRESH_INTERVAL = 240.0  # refresh in the background every 4 minutes
    #: How long a channel-mode burst may reuse one AI routing/keys read.
    #: Channel posts arrive in simultaneous bursts; without this, every post
    #: queues on the single SQLite connection for its own two reads before
    #: it can call the provider, and the tail of the burst loses seconds.
    #: The cost is bounded staleness (at most this long) for channel answers
    #: only — ordinary groups always read fresh settings.
    CHANNEL_AI_CACHE_TTL_SECONDS = 15.0

    def __init__(
        self,
        db: Database,
        ai_engine: AIEngine,
        *,
        env_api_id: int | None = None,
        env_api_hash: str | None = None,
        env_session: str | None = None,
    ) -> None:
        self._db = db
        self._ai = ai_engine
        #: Credentials from the host's environment. On an ephemeral disk these are
        #: the only copy of the login that outlives a restart, so they are used
        #: whenever the database has nothing (see ``start_from_storage``).
        self._env_api_id = env_api_id
        self._env_api_hash = env_api_hash
        self._env_session = env_session
        self._client: TelegramClient | None = None
        self._login = PhoneLoginSession()
        self._login.set_persistence(self._persist_pending_login, self._clear_pending_login)
        self._login.set_session_store(
            self._load_pending_session, self._save_pending_session
        )
        self._qr = QrLoginSession()
        self._me_id: int | None = None
        self._me_name: str | None = None
        self._me_username: str | None = None

        # Fast in-memory runtime caches for sub-millisecond giveaway handling
        self._enabled_groups: dict[int, GroupConfig] = {}
        self._global_enabled: bool = True
        # Channel Q&A mode is deliberately separate from the group table: its
        # source is a channel (which group sync never imports) and its answers
        # leave by DM, so it gets one resolved route plus one synthetic group
        # configuration rather than a row in the Groups screen.
        self._channel_mode_enabled: bool = False
        self._channel_source: str | None = None
        self._channel_destination: str | None = None
        self._channel_source_id: int | None = None
        self._channel_source_title: str | None = None
        self._channel_destination_resolved: bool = False
        self._channel_routes: dict[int, str] = {}
        #: source chat id -> resolved InputPeer for the DM destination.
        #: Sending to a username string can make Telethon resolve it again;
        #: the peer resolved once here cannot.
        self._channel_peers: dict[int, object] = {}
        #: (expires_at, provider_keys, settings) shared by a channel burst.
        self._ai_routing_cache: tuple[float, dict[str, str], dict[str, object]] | None = None
        self._channel_group: GroupConfig | None = None
        self._channel_mode_error: str | None = None
        # chat_id -> (fetched_at, admin_ids, verified). ``verified`` is False when
        # Telegram refused/failed to answer; an unverified empty set must never
        # be treated as "nobody is an admin".
        self._admin_cache: dict[int, tuple[float, set[int], bool]] = {}
        self._admin_refreshing: set[int] = set()
        self._admin_refresher: asyncio.Task | None = None
        # Recent skip reasons, exposed to /diag so silent drops are visible.
        self._last_decisions: deque[dict[str, object]] = deque(maxlen=40)
        # Live counters for /diag and /health.
        self._seen_count = 0
        self._answered_count = 0
        #: Messages the account sent itself. They are deliberately not answered,
        #: but counting them is what lets /diag say "you are testing from the
        #: same account you are running", which otherwise looks exactly like the
        #: bot being dead.
        self._own_message_count = 0
        self._last_reply_ts: dict[int, float] = {}
        self._recent_msg_ids: deque[tuple[int, int]] = deque(maxlen=500)
        # Messages currently being processed by spawned dispatch tasks (see
        # _dispatch_message). Telethon awaits handlers inline, so without
        # spawning, one slow answer queues every later update behind it.
        self._inflight_tasks: set[asyncio.Task] = set()
        self._inflight_msg_ids: set[tuple[int, int]] = set()
        self._recent_context: dict[int, deque[str]] = {}
        # Uploaded screenshots: chat_id -> (content hash, handle). The upload
        # is the slow part of the screenshot race, so the second ask in a group
        # reuses the file Telegram already has instead of sending it again.
        self._screenshot_uploads: dict[int, tuple[bytes, object]] = {}
        self._notify_owner: NotifyCallback | None = None

    def set_notify_callback(self, callback: NotifyCallback) -> None:
        self._notify_owner = callback
        # The login session reports delivery problems on its own schedule (it is
        # the only place that knows which channel Telegram really used), so hand
        # it the same channel to the owner.
        self._login.set_notify(callback)

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected()

    @property
    def account_display(self) -> str:
        if not self.is_connected:
            return "Disconnected"
        name = self._me_name or "Telegram Account"
        if self._me_username:
            return f"{name} (@{self._me_username})"
        return name

    @property
    def has_pending_login(self) -> bool:
        return self._login.has_pending

    async def reload_cache(self) -> None:
        """Refresh active groups and global enabled toggle from SQLite into memory."""
        self._ai_routing_cache = None
        self._global_enabled = bool(await self._db.get_setting("global_enabled", True))
        groups = await self._db.list_groups(only_enabled=True)
        self._enabled_groups = {g.chat_id: g for g in groups}
        await self._reload_channel_mode()
        logger.info(
            "Userbot cache reloaded: global_enabled=%s, active_groups=%d",
            self._global_enabled,
            len(self._enabled_groups),
        )

    def channel_mode_status(self) -> dict[str, object]:
        """Current Channel Q&A configuration and resolution state for the UI."""
        return {
            "enabled": self._channel_mode_enabled,
            "source": self._channel_source,
            "destination": self._channel_destination,
            "source_id": self._channel_source_id,
            "source_title": self._channel_source_title,
            "source_resolved": self._channel_source_id is not None,
            "destination_resolved": self._channel_destination_resolved,
            "resolved": bool(self._channel_routes),
            "error": self._channel_mode_error,
        }

    def _fresh_channel_routing(self) -> tuple[dict[str, str], dict[str, object]] | None:
        """The cached routing/keys for a channel burst, or None if stale/absent."""
        cache = self._ai_routing_cache
        if cache is None:
            return None
        expires_at, keys, settings = cache
        if time.monotonic() >= expires_at:
            self._ai_routing_cache = None
            return None
        return dict(keys), dict(settings)

    def _store_channel_routing(
        self, provider_keys: dict[str, str], settings: dict[str, object]
    ) -> None:
        self._ai_routing_cache = (
            time.monotonic() + self.CHANNEL_AI_CACHE_TTL_SECONDS,
            dict(provider_keys),
            dict(settings),
        )

    async def _reload_channel_mode(self) -> None:
        """Resolve the Channel Q&A source/destination from stored settings.

        Resolution is deliberately fail-closed: if either side cannot be
        positively identified as the right kind of Telegram entity, no route is
        installed and the mode behaves exactly as if it were off. That stops a
        typo from turning channel questions into DMs to the wrong account (or
        posting them somewhere unexpected) while the owner is looking elsewhere.
        """
        self._channel_routes = {}
        self._channel_peers = {}
        self._channel_group = None
        self._channel_source_id = None
        self._channel_source_title = None
        self._channel_destination_resolved = False
        self._channel_mode_error = None

        values = await self._db.get_settings(
            (
                "channel_mode_enabled",
                "channel_mode_source",
                "channel_mode_destination",
            )
        )
        self._channel_mode_enabled = values.get("channel_mode_enabled") is True
        self._channel_source = normalize_channel_source(
            str(values.get("channel_mode_source") or "")
        )
        self._channel_destination = normalize_destination(
            str(values.get("channel_mode_destination") or "")
        )

        if self._channel_source is None and self._channel_destination is None:
            return
        if self._channel_source is None or self._channel_destination is None:
            self._channel_mode_error = (
                "Set both a source channel and a destination account."
            )
            return
        if self._login.has_pending:
            # Channel resolution is a nicety; a phone login is not. Pause every
            # entity lookup while an OTP is in flight so this mode cannot add
            # Telegram calls (or flood-wait sleeps) to the login path. The next
            # reload after login completes resolves the route normally.
            self._channel_mode_error = (
                "Channel Q&A resolution is paused while a Telegram login is "
                "in progress."
            )
            return
        if self._client is None or not self.is_connected:
            self._channel_mode_error = (
                "The Telegram userbot account is not connected, so the channel "
                "and destination cannot be resolved yet."
            )
            return

        try:
            source_entity = await self._client.get_entity(self._channel_source)
            if not isinstance(source_entity, Channel):
                self._channel_mode_error = (
                    f"{self._channel_source} resolved to a "
                    f"{type(source_entity).__name__}, not a channel."
                )
                return
            self._channel_source_id = int(utils.get_peer_id(source_entity))
            self._channel_source_title = (
                str(getattr(source_entity, "title", "") or "").strip()
                or self._channel_source
            )

            destination_entity = await self._client.get_entity(
                self._channel_destination
            )
            if not isinstance(destination_entity, User):
                self._channel_mode_error = (
                    f"{self._channel_destination} resolved to a "
                    f"{type(destination_entity).__name__}, not a personal account."
                )
                return
            if destination_entity.bot:
                self._channel_mode_error = (
                    f"{self._channel_destination} is a bot account, not a "
                    "personal account."
                )
                return
            if self._me_id is not None and int(destination_entity.id) == self._me_id:
                self._channel_mode_error = (
                    "The destination is the userbot account itself; choose a "
                    "different personal account to receive answers."
                )
                return

            destination_username = str(
                getattr(destination_entity, "username", "") or ""
            ).strip()
            destination = (
                f"@{destination_username}"
                if destination_username
                else self._channel_destination
            )
            self._channel_destination = destination
            self._channel_destination_resolved = True
            try:
                destination_peer: object = utils.get_input_peer(destination_entity)
            except Exception:  # noqa: BLE001 - fall back to the entity itself
                destination_peer = destination_entity

            if self._channel_mode_enabled:
                self._channel_routes = {self._channel_source_id: destination}
                self._channel_peers = {self._channel_source_id: destination_peer}
                self._channel_group = GroupConfig(
                    chat_id=self._channel_source_id,
                    title=self._channel_source_title,
                    username=(
                        self._channel_source[1:]
                        if self._channel_source.startswith("@")
                        else None
                    ),
                    enabled=True,
                    sender_filter="all",
                    answer_style="giveaway",
                    detection_mode="giveaway_aggressive",
                    local_math_enabled=True,
                    cooldown_seconds=0.0,
                    human_delay_ms=0,
                    reply_to_message=True,
                    context_messages=0,
                    vision_enabled=True,
                    identify_censored_players_enabled=True,
                    forex_enabled=False,
                    forex_live_data=True,
                )
                logger.info(
                    "Channel Q&A mode routed %s (%s) -> DM %s",
                    self._channel_source,
                    self._channel_source_id,
                    destination,
                )
        except Exception as exc:  # noqa: BLE001 - a bad route must never break reload
            self._channel_routes = {}
            self._channel_peers = {}
            self._channel_group = None
            self._channel_destination_resolved = False
            self._channel_mode_error = (
                f"Could not resolve the Channel Q&A source/destination "
                f"({type(exc).__name__}: {exc})"
            )[:240]
            logger.warning("Channel Q&A resolution failed: %s", self._channel_mode_error)

    async def start_from_storage(self) -> bool:
        """Auto-connect userbot on startup if credentials & StringSession exist in DB."""
        await self.reload_cache()
        # A phone-login attempt cannot survive a process restart (its auth key is
        # gone), so clear it instead of letting the wizard show a dead attempt.
        # A login attempt interrupted by a restart can be *continued*: the temporary
        # client's session was kept, so the code the owner already has is still
        # valid. Only discard the attempt when it cannot be rebuilt.
        if not await self.resume_pending_login():
            if await self.drop_stale_pending_login():
                logger.info("Discarded a login attempt that could not be resumed.")
        # Credentials and the session: the database first, then the environment.
        #
        # The environment fallback is not a nicety. On a host with an ephemeral
        # disk (Render Free wipes it on every restart, and sleeps after 15 minutes
        # idle) the database is gone after a deploy, so a login stored only there
        # disappears and the bot comes back asking for a phone number again. The
        # documented escape is to paste the session string into the host's
        # Environment tab - but that value was parsed from the environment and then
        # never read here, so pasting it did nothing at all.
        api_id = await self._db.get_setting("tg_api_id") or self._env_api_id
        api_hash = await self._db.get_setting("tg_api_hash") or self._env_api_hash
        session_str = await self._db.get_setting("tg_session") or self._env_session

        if not (api_id and api_hash and session_str):
            logger.info("No saved Telethon session yet; waiting for in-bot setup wizard.")
            return False

        if not isinstance(api_id, int):
            try:
                api_id = int(str(api_id))
            except (TypeError, ValueError):
                logger.error("Stored tg_api_id is not numeric; cannot restore session.")
                return False

        try:
            client = make_login_client(api_id, str(api_hash), session=StringSession(str(session_str)))
            await client.connect()
            if not await client.is_user_authorized():
                logger.warning(
                    "Saved Telethon session is no longer authorized (it may have been revoked "
                    "or logged out elsewhere). Re-run /start to log in again."
                )
                await client.disconnect()
                return False
            await self._attach_client(client)
            if self._env_session and not await self._db.get_setting("tg_session"):
                # Adopted from the environment: copy it in so the rest of the app
                # (and every later restart that still has a disk) sees it too.
                await self._db.set_setting("tg_session", self._env_session)
                logger.info("Adopted the Telegram session from TG_STRING_SESSION.")
            return True
        except Exception as exc:
            logger.exception("Failed to start userbot from stored session: %s", exc)
            return False

    async def _cancel_inflight(self) -> None:
        """Cancel spawned message tasks so nothing posts after disconnect."""
        if not self._inflight_tasks:
            return
        tasks = list(self._inflight_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight_tasks.clear()
        self._inflight_msg_ids.clear()

    async def stop(self) -> None:
        await self._cancel_inflight()
        await self._stop_admin_refresher()
        await self._login.close()
        await self._qr.close()
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._me_id = None

    async def logout(self) -> None:
        """Log out and clear the stored session from SQLite."""
        await self._cancel_inflight()
        await self._stop_admin_refresher()
        await self.cancel_pending_login()
        if self._client is not None:
            try:
                await self._client.log_out()
            except Exception:
                try:
                    await self._client.disconnect()
                except Exception:
                    pass
            self._client = None

        self._me_id = None
        self._me_name = None
        self._me_username = None
        self._admin_cache.clear()
        await self._db.delete_setting("tg_session")
        await self._db.delete_setting("tg_account_name")
        await self._db.delete_setting("tg_account_username")
        await self._db.delete_setting("tg_account_id")

    # ------------------------------------------------------------------
    # Interactive In-Bot Telegram Login Flow
    # ------------------------------------------------------------------

    @property
    def last_code_delivery(self) -> CodeDelivery | None:
        """Where Telegram actually delivered the latest login code (for the wizard UI)."""
        pending = self._login.pending
        return pending.delivery if pending is not None else None

    @property
    def pending_phone(self) -> str | None:
        """The normalised E.164 number of the in-progress login, if any."""
        pending = self._login.pending
        return pending.phone if pending is not None else None

    async def _persist_pending_login(self, snapshot: dict[str, object] | None) -> None:
        await self._db.set_setting("tg_pending_login", snapshot)

    async def _clear_pending_login(self) -> None:
        await self._db.delete_setting("tg_pending_login")

    async def _save_pending_session(self, session: str | None) -> None:
        """Keep (or drop) the temporary login client's session string."""
        if session:
            await self._db.set_setting("tg_pending_login_session", session)
        else:
            await self._db.delete_setting("tg_pending_login_session")

    async def _load_pending_session(self) -> str | None:
        value = await self._db.get_setting("tg_pending_login_session")
        return str(value) if value else None

    async def resume_pending_login(self) -> bool:
        """Continue a login attempt that a restart interrupted, if one exists.

        Called at startup. Returns True when an attempt was picked up and the code
        the owner is holding can still be accepted.
        """
        try:
            pending = await self._db.get_setting("tg_pending_login")
        except Exception:  # pragma: no cover - storage is best effort
            return False
        if not pending:
            return False
        # Seed the snapshot the session needs, including the credentials from the
        # database (they are never written into the snapshot itself).
        if isinstance(pending, dict):
            api_id = await self._db.get_setting("tg_api_id")
            api_hash = await self._db.get_setting("tg_api_hash")
            pending = {
                **pending,
                "api_id": api_id or self._env_api_id,
                "api_hash": api_hash or self._env_api_hash,
            }
            self._login.seed_snapshot(pending)
        resumed = await self._login.restore()
        if resumed:
            logger.info("Resumed the login attempt that a restart interrupted.")
        return resumed

    async def drop_stale_pending_login(self) -> bool:
        """Clear a login attempt left over from a previous process run.

        Telegram's ``phone_code_hash`` is tied to the temporary client's auth
        key, so after a restart the saved attempt can never be completed. The
        old code left the owner staring at "Requesting login code..." with no
        way forward; now the bot asks for the number again on /start.
        """
        if not await self._db.get_setting("tg_pending_login"):
            return False
        await self._clear_pending_login()
        return True

    @property
    def pending_code_length(self) -> int | None:
        pending = self._login.pending
        return pending.code_length if pending is not None else None

    async def cancel_pending_login(self) -> None:
        await self._login.close()
        await self._qr.close()

    async def start_phone_login(self, api_id: int, api_hash: str, phone: str) -> LoginResult:
        """Step 1 of login: validate the number, request the OTP and report the delivery channel."""
        return await self._login.request_code(int(api_id), str(api_hash), phone)

    async def resend_phone_code(self) -> LoginResult:
        """Request another code without throwing away a still-valid login attempt."""
        return await self._login.resend_code()

    async def submit_otp_code(self, code: str) -> LoginResult:
        """Step 2 of login: verify OTP digits entered via inline keypad or spaced text."""
        result = await self._login.submit_code(code)
        if result.status is LoginStatus.OK:
            return await self._finalize_pending_login()
        return result

    async def submit_2fa_password(self, password: str) -> LoginResult:
        """Step 3 of login (optional): verify Telegram cloud password."""
        result = await self._login.submit_password(password)
        if result.status is LoginStatus.OK:
            return await self._finalize_pending_login()
        return result

    @property
    def email_setup_required(self) -> bool:
        """Telegram is blocking code delivery until a login email is set up."""
        pending = self._login.pending
        return bool(pending and pending.email_setup_required)

    async def submit_login_email(self, email: str) -> LoginResult:
        """Send Telegram the login email it demands before it will deliver a code."""
        return await self._login.send_login_email_code(email)

    async def submit_login_email_code(self, code: str) -> LoginResult:
        """Verify the emailed setup code; afterwards the real login code is delivered."""
        return await self._login.submit_login_email_code(code)

    async def use_login_email(self, email: str) -> LoginResult:
        """Route the login code to an inbox — the channel that actually delivers."""
        return await self._login.use_login_email(email)

    async def submit_email_login_code(self, code: str) -> LoginResult:
        """Verify a code that Telegram emailed as the login code; finishes the login."""
        result = await self._login.submit_email_login_code(code)
        if result.status is LoginStatus.OK:
            return await self._finalize_pending_login()
        return result

    @property
    def pending_email_length(self) -> int | None:
        pending = self._login.pending
        return pending.email_setup_length if pending is not None else None

    # -- QR login -------------------------------------------------------
    async def start_qr_login(self, api_id: int, api_hash: str) -> tuple[LoginResult, str | None]:
        result, url = await self._qr.start(int(api_id), str(api_hash))
        if result.status is LoginStatus.OK:
            return await self._finalize_qr_login(), url
        return result, url

    def qr_login_status(self) -> tuple[LoginStatus, str]:
        state = self._qr.poll()
        if state is None:
            return LoginStatus.ERROR, "No QR login in progress."
        return state.status, state.message

    def qr_snapshot(self) -> dict[str, object] | None:
        """Current QR state for the UI (url, generation counter, seconds left).

        ``generation`` increases every time Telegram's short-lived token is
        renewed, which tells the wizard its on-screen image is stale.
        """
        state = self._qr.poll()
        if state is None:
            return None
        return {
            "url": state.url,
            "generation": state.generation,
            "refreshes": state.refreshes,
            "seconds_left": state.seconds_left,
            "status": state.status,
            "message": state.message,
        }

    def qr_code(self) -> bytes | None:
        """Render the *current* token as a PNG, so the image can be swapped in place."""
        state = self._qr.poll()
        if state is None:
            return None
        return render_qr_png(state.url)

    async def submit_qr_2fa(self, password: str) -> LoginResult:
        result = await self._qr.submit_password(password)
        if result.status is LoginStatus.OK:
            return await self._finalize_qr_login()
        return result

    async def _finalize_qr_login(self) -> LoginResult:
        pending = self._qr.take_authorized_client()
        if pending is None:
            return LoginResult(LoginStatus.ERROR, "QR login session was lost. Start again.")
        session_str = pending.client.session.save()
        await self._db.set_setting("tg_api_id", pending.api_id)
        await self._db.set_setting("tg_api_hash", pending.api_hash)
        await self._db.set_setting("tg_session", session_str)
        await self._attach_client(pending.client)
        logger.info("Telegram account connected via QR login: %s", self.account_display)
        return LoginResult(LoginStatus.OK, f"Successfully connected as {self.account_display}!")

    async def adopt_browser_login(self, manager: object) -> LoginResult:
        """Take over a session approved on the browser login page.

        The page drives its own Telethon connection (Telegram binds the login
        token to the connection that asked for it), so once it is approved the
        authorized client is transferred here and persisted exactly like a QR or
        phone login.
        """
        take = getattr(manager, "take_authorized_client", None)
        pending = take() if callable(take) else None
        if pending is None:
            return LoginResult(
                LoginStatus.ERROR,
                "The login was not approved yet. Approve it in Telegram, then tap "
                "🔄 I Approved — Continue.",
            )

        session_str = pending.client.session.save()
        await self._db.set_setting("tg_api_id", pending.api_id)
        await self._db.set_setting("tg_api_hash", pending.api_hash)
        await self._db.set_setting("tg_session", session_str)
        await self._attach_client(pending.client)
        logger.info("Telegram account connected via browser login: %s", self.account_display)
        return LoginResult(LoginStatus.OK, f"Successfully connected as {self.account_display}!")

    async def finish_qr_login_if_scanned(self) -> LoginResult | None:
        """Called by the wizard's refresh button once the phone approved the QR."""
        status, message = self.qr_login_status()
        if status is LoginStatus.OK:
            return await self._finalize_qr_login()
        if status is LoginStatus.ERROR:
            return LoginResult(LoginStatus.ERROR, message)
        return None

    async def cancel_qr_login(self) -> None:
        await self._qr.close()

    async def login_with_string_session(
        self, api_id: int, api_hash: str, session_str: str
    ) -> LoginResult:
        """Alternative login: paste an existing Telethon StringSession."""
        await self.cancel_pending_login()
        session = StringSession(session_str.strip())
        client = make_login_client(int(api_id), api_hash, session=session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                return LoginResult(
                    LoginStatus.ERROR,
                    "That StringSession is not authorized or has expired. "
                    "Generate a fresh one, or use the phone + code login instead.",
                )

            await self._db.set_setting("tg_api_id", int(api_id))
            await self._db.set_setting("tg_api_hash", api_hash.strip())
            await self._db.set_setting("tg_session", session_str.strip())
            await self._attach_client(client)
            return LoginResult(LoginStatus.OK, f"Connected as {self.account_display}!")
        except Exception as exc:
            try:
                await client.disconnect()
            except Exception:
                pass
            return LoginResult(
                LoginStatus.ERROR, translate_send_error(exc, "your account").message
            )

    async def _finalize_pending_login(self) -> LoginResult:
        p = self._login.take_authorized_client()
        if p is None:
            return LoginResult(LoginStatus.ERROR, "Login session was lost. Please start again.")

        session_str = p.client.session.save()
        await self._db.set_setting("tg_api_id", p.api_id)
        await self._db.set_setting("tg_api_hash", p.api_hash)
        await self._db.set_setting("tg_session", session_str)

        await self._attach_client(p.client)
        logger.info("Telegram account connected via phone login: %s", self.account_display)
        return LoginResult(LoginStatus.OK, f"Successfully connected as {self.account_display}!")

    async def current_session_string(self) -> str | None:
        """The live login as a StringSession, or None when not connected.

        This is what the owner pastes into the host's Environment tab as
        ``TG_STRING_SESSION``. On a host with an ephemeral disk that variable is
        the only copy of the login that survives a restart, so being able to get
        the string *from the working bot* - rather than by running a script in a
        terminal - is what makes the whole thing usable from a phone.
        """
        client = self._client
        if client is not None and self.is_connected:
            try:
                return client.session.save()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Could not export the live session: %s", exc)
        # Fall back to the stored copy so this still works from a cold process
        # that has not (re)connected yet.
        return await self._db.get_setting("tg_session")

    async def session_file_bytes(self) -> tuple[str, bytes] | None:
        """The session string plus a filename, for sending as a file.

        A StringSession is ~350 characters, which fits a Telegram message, but a
        plain text message is easy to mis-copy on a phone (line wrapping inserts
        spaces). Sending it as a file gives the owner something to copy verbatim.
        """
        value = await self.current_session_string()
        if not value:
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return f"telegram-session-{stamp}.txt", (value + "\n").encode("utf-8")

    async def _attach_client(self, client: TelegramClient) -> None:
        # Disconnect any previously active client cleanly
        if self._client is not None and self._client is not client:
            try:
                await self._client.disconnect()
            except Exception:
                pass

        self._client = client
        me = await client.get_me()
        self._me_id = me.id
        full_name = " ".join(part for part in (me.first_name, me.last_name) if part).strip()
        self._me_name = full_name or "Telegram User"
        self._me_username = me.username

        await self._db.set_setting("tg_account_id", self._me_id)
        await self._db.set_setting("tg_account_name", self._me_name)
        await self._db.set_setting("tg_account_username", self._me_username)

        # Register the single unified NewMessage handler
        client.add_event_handler(self._dispatch_message, events.NewMessage(incoming=True))
        await self.reload_cache()
        logger.info("Userbot attached and listening as %s (id=%s)", self.account_display, self._me_id)

        # Pre-warm admin caches in the background for enabled groups, then keep
        # them warm off the hot path.
        asyncio.create_task(self._prewarm_admin_caches())
        self._start_admin_refresher()

    # ------------------------------------------------------------------
    # Group Sync & Admin Caching
    # ------------------------------------------------------------------

    async def sync_groups(self, limit: int = 200) -> list[GroupConfig]:
        """Fetch joined Telegram groups & supergroups and upsert metadata into SQLite."""
        if not self.is_connected or self._client is None:
            raise RuntimeError("Userbot is not connected.")

        seen_ids: set[int] = set()
        async for dialog in self._client.iter_dialogs(limit=limit):
            if not dialog.is_group:
                continue
            chat_id = int(dialog.id)
            if chat_id in seen_ids:
                continue
            seen_ids.add(chat_id)
            title = (dialog.name or f"Group {chat_id}").strip()
            username = getattr(dialog.entity, "username", None)
            await self._db.upsert_group_metadata(chat_id, title, username)

        await self.reload_cache()
        return await self._db.list_groups()

    async def refresh_group_admins(self, chat_id: int) -> set[int]:
        """Fetch and cache admin user IDs for a group to keep giveaway checks O(1).

        ``iter_participants(filter=ChannelParticipantsAdmins)`` only works for
        channels/supergroups, and needs the account to be allowed to list
        members. It raises for basic groups and for groups where member listing
        is restricted. Previously that failure was logged at DEBUG (invisible in
        Render's INFO logs) and returned an empty set, which — combined with the
        default ``admins`` sender filter — silently dropped *every* message.
        Now failures are recorded as *unverified* so the caller can fail open.
        """
        if not self.is_connected or self._client is None:
            self._cache_admins(chat_id, set(), verified=False)
            return set()

        admin_ids: set[int] = set()
        verified = False
        try:
            async for user in self._client.iter_participants(
                chat_id, filter=ChannelParticipantsAdmins
            ):
                if getattr(user, "id", None):
                    admin_ids.add(int(user.id))
            verified = True
        except Exception as exc:
            logger.warning(
                "Could not list admins for chat %s (%s: %s). Admin-only filtering will "
                "fail open for this group until it can be fetched.",
                chat_id,
                type(exc).__name__,
                exc,
            )
            # Retry without the filter for basic groups (Chat), where the
            # ChannelParticipantsAdmins filter is not valid.
            try:
                participants = await self._client.get_participants(chat_id, limit=200)
                admin_ids = {
                    int(p.id)
                    for p in participants
                    if getattr(p, "id", None) and getattr(p, "participant", None) is not None
                }
                verified = bool(admin_ids)
            except Exception as exc2:
                logger.debug("Fallback participant fetch failed for %s: %s", chat_id, exc2)

        self._cache_admins(chat_id, admin_ids, verified=verified)
        return admin_ids

    async def _refresh_admins_quietly(self, chat_id: int) -> None:
        """Refresh an admin list in the background, one scan per group at a time."""
        if chat_id in self._admin_refreshing:
            return
        self._admin_refreshing.add(chat_id)
        try:
            await self.refresh_group_admins(chat_id)
        except Exception as exc:  # never let a background task raise
            logger.debug("Background admin refresh failed for %s: %s", chat_id, exc)
        finally:
            self._admin_refreshing.discard(chat_id)

    def _cache_admins(self, chat_id: int, admin_ids: set[int], *, verified: bool) -> None:
        self._admin_cache[chat_id] = (time.monotonic(), admin_ids, verified)

    async def _admin_refresher_loop(self) -> None:
        """Refresh admin lists in the background, one group at a time.

        Previously the *message handler* refreshed the list inline whenever the
        10-minute TTL expired. That is a full Telegram participant scan - the
        single slowest thing in the pre-AI path - and because every enabled
        group expired together, the first question after each window was
        answered seconds late. Refreshing off the hot path removes that stall.
        """
        while True:
            try:
                await asyncio.sleep(self.ADMIN_REFRESH_INTERVAL)
                for chat_id, group in list(self._enabled_groups.items()):
                    if group.sender_filter != "admins":
                        continue
                    entry = self._admin_cache.get(chat_id)
                    if entry is not None and (time.monotonic() - entry[0]) < self.ADMIN_CACHE_TTL / 2:
                        continue
                    await self.refresh_group_admins(chat_id)
                    # Space the scans out so a big group list never hammers the API.
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the responder alive no matter what
                logger.debug("Admin cache refresher error: %s", exc)

    def _start_admin_refresher(self) -> None:
        if self._admin_refresher is not None and not self._admin_refresher.done():
            return
        self._admin_refresher = asyncio.create_task(self._admin_refresher_loop())

    async def _stop_admin_refresher(self) -> None:
        task, self._admin_refresher = self._admin_refresher, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _prewarm_admin_caches(self) -> None:
        for chat_id, group in list(self._enabled_groups.items()):
            if group.sender_filter == "admins":
                admins = await self.refresh_group_admins(chat_id)
                entry = self._admin_cache.get(chat_id)
                verified = bool(entry and entry[2])
                logger.info(
                    "Admin cache for '%s': %d admins (%s)",
                    group.title,
                    len(admins),
                    "verified" if verified else "UNVERIFIED - admin filter will fail open",
                )
                await asyncio.sleep(0.2)

    @staticmethod
    def _is_channel_sender(sender_id: int | None) -> bool:
        """True when Telethon resolved the sender to a *channel*, not a person.

        A message posted on behalf of a channel - a forward from "TM Tips", or an
        anonymous channel admin - carries ``from_id = PeerChannel(...)``, and
        Telethon then reports the channel's id as ``sender_id`` (negative, past
        ``-100…``). That id can never appear in a group's admin list, so an
        ``Admins Only`` group silently dropped every channel-forwarded question
        while answering the same text posted by a person.
        """
        return sender_id is not None and int(sender_id) < 0

    @staticmethod
    def _is_paired_channel_post(event: events.NewMessage.Event, chat_id: int) -> bool:
        """True when the message *is* the paired channel's own post in this group.

        When a channel with a linked discussion group gets a post, Telegram
        auto-posts it into the group with the channel as the **sender** - which
        is what renders the little channel icon above the message. That sender
        id is a channel id (negative, past ``-100…``), and it is never the
        group's own id: an anonymous admin posting inside the group sends as the
        group itself, and a member is a person (positive id).

        So "a channel sender that is not this group" *is* "the paired channel
        posted here". The alternative - resolving the group's linked channel
        through ``getFullChat`` and comparing ids - would add a Telegram call
        per group and a value whose exact format cannot be verified offline,
        for a distinction Telegram already makes in the sender field.

        A member *forwarding* a channel post is not this case: the forwarder is
        the sender, so their own id is what arrives.
        """
        sender_id = getattr(event, "sender_id", None)
        if sender_id is None:
            return False
        sender_id = int(sender_id)
        return sender_id < 0 and sender_id != int(chat_id)

    async def _poster_id(self, event: events.NewMessage.Event) -> int | None:
        """The person behind the message, when a channel merely carried it.

        A forward has both: the channel as ``sender_id`` and the account that
        forwarded it in ``fwd_from.from_id``. The forwarder is the one who can be
        an admin, so that is who the sender filter should judge.
        """
        message = getattr(event, "message", None)
        fwd_from = getattr(message, "fwd_from", None)
        from_id = getattr(fwd_from, "from_id", None)
        if from_id is not None:
            peer_id = getattr(from_id, "user_id", None)
            if peer_id:
                return int(peer_id)
        return None

    async def _is_admin(self, chat_id: int, event: events.NewMessage.Event) -> bool:
        sender_id = event.sender_id
        # Anonymous group admins post as the group itself (from_id is None or PeerChannel == chat)
        if sender_id is None or sender_id == chat_id:
            return True
        if isinstance(event.message.from_id, PeerChannel):
            # Channel/anonymous admin posting inside the supergroup
            if int(f"-100{event.message.from_id.channel_id}") == chat_id:
                return True

        # A channel post is judged by whoever posted it, not by the channel.
        if self._is_channel_sender(sender_id):
            poster = await self._poster_id(event)
            if poster is not None:
                sender_id = poster

        cached = self._admin_cache.get(chat_id)
        now = time.monotonic()
        if cached is None:
            # First sighting of this group: there is nothing to decide with, so
            # a one-off fetch is unavoidable.
            await self.refresh_group_admins(chat_id)
            entry = self._admin_cache.get(chat_id)
            admins = entry[1] if entry else set()
            verified = bool(entry and entry[2])
        else:
            admins = cached[1]
            verified = cached[2]
            if (now - cached[0]) > self.ADMIN_CACHE_TTL:
                # Stale list: answer with what we already have and refresh in
                # the background. Blocking here is what made a giveaway answer
                # arrive seconds late once every 10 minutes.
                asyncio.create_task(self._refresh_admins_quietly(chat_id))

        if int(sender_id) in admins:
            return True

        if not verified:
            # We could not determine who the admins are (basic group, restricted
            # member list, temporary API error). Refusing the message here is what
            # made the userbot look completely dead, so fail open and answer.
            logger.info(
                "Admin list unavailable for chat %s; allowing message from %s through "
                "(fail-open).",
                chat_id,
                sender_id,
            )
            return True

        return False

    # ------------------------------------------------------------------
    # Real-Time Group Q&A Handler
    # ------------------------------------------------------------------

    #: Hard cap so a huge photo can never stall the responder or the AI bill.
    MAX_IMAGE_BYTES = 4 * 1024 * 1024

    #: Image formats that are decoration by nature: Telegram draws stickers as
    #: ``application/x-tgsticker`` (animated) or ``image/webp`` (static), and
    #: neither carries a legible question.
    _NON_QUESTION_IMAGE_MIMES = frozenset({"application/x-tgsticker", "image/gif"})

    @staticmethod
    def _message_has_image(event: events.NewMessage.Event) -> bool:
        """True when the message carries a real photo or image document."""
        return UserbotManager._payload_has_image(getattr(event, "message", None))

    @staticmethod
    def _payload_has_image(message: object) -> bool:
        """True when a message object carries a real photo or image document.

        The types are checked explicitly rather than using truthiness: Telegram
        sets ``photo=None``/``document=None`` for plain text, and a loose check
        would misclassify text messages as images.

        Takes the message rather than the event so a *replied-to* message can be
        checked the same way: the poster is usually the message being replied to,
        not the reply.
        """
        if message is None:
            return False
        if isinstance(getattr(message, "photo", None), MessageMediaPhoto | Photo):
            return True
        document = getattr(message, "document", None)
        if isinstance(document, Document):
            mime = str(getattr(document, "mime_type", "") or "").lower()
            # Stickers and animated emoji are image/* documents too, but they are
            # reaction-sized artwork: there is never a question inside one, and
            # now that a short caption beside an image is treated as a real photo
            # question, a "🔥🔥" caption on a sticker would otherwise be sent to a
            # vision model on every reaction. Only the still vector formats are
            # excluded - a WebP *photo* exported from a design tool is a
            # perfectly normal way to post a giveaway card.
            if mime in UserbotManager._NON_QUESTION_IMAGE_MIMES:
                return False
            return mime.startswith("image/")
        return False

    #: How far back a replied-to message is fetched. One level only: the poster a
    #: member answers directly. Chasing a chain of replies would happily walk up
    #: through unrelated conversation and answer an old card nobody is asking about.
    async def _replied_image_source(self, event: events.NewMessage.Event, group: GroupConfig):
        """The message being replied to, when it is a photo worth reading.

        Returns None when the reply has no target, the target is not an image, or
        the group has photo answers switched off - so a group that never wanted
        photos answered never fetches one either.
        """
        if not getattr(group, "vision_enabled", True):
            return None
        reply_to = getattr(getattr(event, "message", None), "reply_to_msg_id", None)
        if not reply_to:
            return None
        try:
            target = await event.get_reply_message()
        except Exception as exc:  # noqa: BLE001 - a missing target is not fatal
            logger.debug("Could not load the replied-to message: %s", exc)
            return None
        if target is None or not self._payload_has_image(target):
            return None
        return target

    async def _download_image(self, event: events.NewMessage.Event) -> tuple[bytes | None, str]:
        """Download the photo for vision models, rejecting anything too large."""
        return await self._download_message_image(getattr(event, "message", None), event)

    @staticmethod
    def _download_thumb(message: object) -> object | None:
        """The smallest Telegram photo size that still reads at vision size.

        Photos arrive at device resolution, but the vision prep shrinks to
        MAX_IMAGE_EDGE anyway — downloading the original only moves extra
        bytes over the wire before discarding them. Telethon accepts a
        PhotoSize object directly as ``thumb``. Returns None (Telethon's
        largest, the old behaviour) when no size meets the cap: small
        photos are already cheap to fetch.
        """
        photo = getattr(message, "photo", None)
        photo = getattr(photo, "photo", photo)  # unwrap MessageMediaPhoto
        sizes = getattr(photo, "sizes", None) or []
        best: object | None = None
        best_edge = 0
        for size in sizes:
            try:
                edge = max(
                    int(getattr(size, "w", 0) or 0),
                    int(getattr(size, "h", 0) or 0),
                )
            except (TypeError, ValueError):
                continue
            if edge >= MAX_IMAGE_EDGE and (best is None or edge < best_edge):
                best, best_edge = size, edge
        return best

    async def _download_message_image(
        self, message: object, source: object
    ) -> tuple[bytes | None, str]:
        """Download an image from ``message``, using ``source`` to fetch bytes.

        Split from :meth:`_download_image` so a *replied-to* message can supply
        the picture: the file belongs to that message, but the client call that
        fetches it is the same.
        """
        mime = "image/jpeg"
        document = getattr(message, "document", None)
        if isinstance(document, Document) and str(
            getattr(document, "mime_type", "") or ""
        ).startswith("image/"):
            mime = str(document.mime_type)
        thumb = self._download_thumb(message)
        try:
            size = getattr(getattr(message, "file", None), "size", None)
            # The size cap is judged on what we will actually download: a
            # full-size original over the cap may still shrink to a legible
            # thumbnail under it. The post-download check below still applies.
            if thumb is None and size and size > self.MAX_IMAGE_BYTES:
                logger.info("Skipping photo: %d bytes exceeds the size cap", size)
                return None, mime
            if thumb is None:
                data = await source.download_media(file=bytes)
            else:
                try:
                    data = await source.download_media(file=bytes, thumb=thumb)
                except TypeError:
                    # A wrapper without thumb support: fall back to the
                    # largest size rather than losing the photo.
                    data = await source.download_media(file=bytes)
            if not data:
                logger.warning(
                    "Photo download returned no bytes for a message that "
                    "carries an image; the photo question cannot be answered"
                )
                return None, mime
            payload = bytes(data)
            if len(payload) > self.MAX_IMAGE_BYTES:
                logger.info("Skipping photo: %d bytes exceeds the size cap", len(payload))
                return None, mime
            return payload, mime
        except Exception as exc:
            logger.warning("Could not download photo for vision: %s", exc)
            return None, mime

    def _record(self, chat_id: int | None, sender_id: int | None, text: str, outcome: str,
                detail: str = "") -> None:
        """Keep a short in-memory trail of why a message was or was not answered."""
        self._last_decisions.append(
            {
                "chat_id": chat_id,
                "sender_id": sender_id,
                "text": (text or "")[:80],
                "outcome": outcome,
                "detail": detail,
                "at": time.strftime("%H:%M:%S"),
            }
        )
        # The trail above is dashboard-only, so a message dropped here left
        # nothing in the console logs at all - indistinguishable from a dead
        # bot when the owner goes looking. Mirror it at debug level.
        logger.debug("Message decision %s: %s", outcome, detail)

    @property
    def recent_decisions(self) -> list[dict[str, object]]:
        return list(self._last_decisions)

    @property
    def counters(self) -> dict[str, int]:
        return {
            "messages_seen": self._seen_count,
            "answers_sent": self._answered_count,
            "own_messages": self._own_message_count,
            "active_groups": len(self._enabled_groups),
        }

    async def _answer_first_comment(
        self,
        event: events.NewMessage.Event,
        group: GroupConfig,
        chat_id: int,
        text: str,
        dedup_key: tuple[int, int],
        received_at: float | None = None,
    ) -> None:
        """Post "." - the full stop - the instant the signal is recognised.

        No model, no prompt, no API key, and no delay. The human delay is the
        one setting that cannot apply to a race: even the old capped 250 ms is
        250 ms the other side does not spend, and the whole feature exists to
        be first.

        Kept separate from the AI path so the hot path is a dict lookup, a
        regex and one Telethon send - the same shape as the local math solver.
        """
        started_at = received_at if received_at is not None else time.monotonic()
        if group.reply_to_message:
            send = event.reply
        else:
            send = event.respond
        answer = FIRST_COMMENT_ANSWER
        self._recent_msg_ids.append(dedup_key)
        self._last_reply_ts[int(chat_id)] = time.monotonic()
        try:
            await send(answer)
        except FloodWaitError as exc:
            logger.warning("FloodWaitError (%ss) on first-comment reply in %s", exc.seconds, group.title)
            return
        except (ChatWriteForbiddenError, UserBannedInChannelError):
            logger.warning("Cannot write in group %s; disabling it.", group.title)
            group.enabled = False
            await self._db.save_group(group)
            await self.reload_cache()
            return
        except Exception as exc:  # noqa: BLE001 - never take the userbot down
            logger.exception("Failed sending first-comment reply in %s: %s", group.title, exc)
            return

        self._answered_count += 1
        total_ms = int((time.monotonic() - started_at) * 1000)
        self._record(
            chat_id,
            event.sender_id,
            text,
            "answered",
            f"first_comment (local, no AI) in {total_ms}ms",
        )
        await self._db.log_answer(
            chat_id=int(chat_id),
            chat_title=group.title,
            question_text=text,
            answer_text=answer,
            provider="local",
            model="first-comment",
            latency_ms=total_ms,
        )

    async def _answer_screenshot_request(
        self,
        event: events.NewMessage.Event,
        group: GroupConfig,
        chat_id: int,
        text: str,
        dedup_key: tuple[int, int],
        received_at: float | None = None,
    ) -> None:
        """Post this group's stored screenshot. No model, no download, no API.

        Same shape as the first-comment race: a dict hit and one send. The
        picture is already in SQLite, so what is left on the wire is the upload
        - which is why the upload itself is reused (see :meth:`_send_screenshot`).

        No delay here either, for the same reason first comment has none: the
        owner asked for maximum speed on both races, and a picture that waited
        out a five-second human delay would arrive after the conversation had
        already moved on.
        """
        started_at = received_at if received_at is not None else time.monotonic()
        stored = await self._db.get_screenshot(int(chat_id))
        if stored is None:
            # Enabled but never given a picture: say so to the owner, stay silent
            # in the group. Posting nothing at all is the honest behaviour; an
            # invented image or an apology from the bot's own account in a
            # giveaway group is not.
            logger.info(
                "Screenshot requested in %s but none stored; skipping.", group.title
            )
            self._record(
                chat_id,
                event.sender_id,
                text,
                "skip:screenshot_missing",
                "no screenshot saved for this group (Dashboard → group → Screenshot)",
            )
            return

        image, mime = stored
        self._recent_msg_ids.append(dedup_key)
        self._last_reply_ts[int(chat_id)] = time.monotonic()

        # A *bot* file id cannot be reused by a user account: the bot's token
        # owns that reference, so sending it from the owner's session would
        # fail. The bytes are uploaded from this account instead, which is also
        # what makes the post look like a person attaching their own picture.
        upload = io.BytesIO(image)
        # Named, because Telethon derives both the mime type and the
        # DocumentAttributeFilename from it.
        upload.name = "screenshot.png" if mime == "image/png" else "screenshot.jpg"
        try:
            await self._send_screenshot(event, int(chat_id), image, upload, group)
        except FloodWaitError as exc:
            logger.warning(
                "FloodWaitError (%ss) on screenshot post in %s", exc.seconds, group.title
            )
            return
        except (ChatWriteForbiddenError, UserBannedInChannelError):
            logger.warning("Cannot write in group %s; disabling it.", group.title)
            group.enabled = False
            await self._db.save_group(group)
            await self.reload_cache()
            return
        except Exception as exc:  # noqa: BLE001 - never take the userbot down
            logger.exception("Failed sending screenshot in %s: %s", group.title, exc)
            return

        self._answered_count += 1
        total_ms = int((time.monotonic() - started_at) * 1000)
        self._record(
            chat_id,
            event.sender_id,
            text,
            "answered",
            f"screenshot (local, no AI) in {total_ms}ms",
        )
        await self._db.log_answer(
            chat_id=int(chat_id),
            chat_title=group.title,
            question_text=text,
            answer_text=f"[screenshot {len(image)} bytes]",
            provider="local",
            model="screenshot",
            latency_ms=total_ms,
        )

    async def _send_screenshot(
        self,
        event: events.NewMessage.Event,
        chat_id: int,
        image: bytes,
        upload: io.BytesIO,
        group: GroupConfig,
    ) -> None:
        """Post the stored picture, uploading it at most once per change.

        The upload is the slow part of this path - tens to hundreds of
        milliseconds of the wire time a race is measured in - and the picture
        does not change between asks. So the first post keeps the handle
        Telegram returned and every later post in the same group reuses it:
        Telethon skips the upload entirely when it is handed an ``InputFile``
        it already has.

        Three guards keep the reuse honest:

        * the handle is keyed to a hash of the bytes, so replacing the picture
          in the dashboard can never post the old one;
        * bytes are only uploaded directly when Telethon itself would have
          uploaded them unchanged (its own no-op rule for the pre-upload
          resize), so a reused handle delivers exactly what the direct path
          would have - outside that rule nothing is cached;
        * a handle Telegram no longer accepts is dropped and the bytes are
          sent the normal way once, so a stale cache can cost one extra
          upload, never a missing screenshot.
        """
        fingerprint = hashlib.blake2b(image, digest_size=16).digest()
        reply_to = int(event.id) if group.reply_to_message else None

        cached = self._screenshot_uploads.get(chat_id)
        if cached is not None and cached[0] == fingerprint:
            try:
                await event.client.send_file(
                    chat_id,
                    cached[1],
                    # force_document=False + a real image => a photo bubble,
                    # not a file attachment: what a host means by "screenshot".
                    force_document=False,
                    reply_to=reply_to,
                )
                return
            except (FloodWaitError, ChatWriteForbiddenError, UserBannedInChannelError):
                raise  # not staleness: the caller owns these
            except Exception:  # noqa: BLE001 - a stale handle is recoverable
                logger.debug(
                    "Cached screenshot upload for %s was rejected; re-uploading",
                    chat_id,
                    exc_info=True,
                )
                self._screenshot_uploads.pop(chat_id, None)

        if _uploads_unchanged(image):
            handle = await event.client.upload_file(upload)
            await event.client.send_file(
                chat_id, handle, force_document=False, reply_to=reply_to
            )
            # Cached only after it has actually worked: a handle that failed
            # once must not be offered to the next ask.
            self._screenshot_uploads[chat_id] = (fingerprint, handle)
        else:
            self._screenshot_uploads.pop(chat_id, None)
            await event.client.send_file(
                chat_id, upload, force_document=False, reply_to=reply_to
            )

    async def _relay_service_chat_code(self, event: events.NewMessage.Event) -> None:
        """Forward a login code from Telegram's verified service chat to the owner.

        Preconditions, all deliberate:

        * the sender is **777000** — Telegram's service-notifications account;
        * the message is **incoming** (a code the owner sent somewhere is not one);
        * a login is **in progress**, so nothing is relayed at any other time;
        * the notification callback exists (the bot is talking to an owner).

        The code is never logged: only its length is. If no digits can be read
        unambiguously the owner is told the chat has a message, without a guess.
        """
        if not self._login.has_pending:
            return
        if getattr(event.message, "out", False):
            return
        if (event.sender_id or event.chat_id) != SERVICE_CHAT_USER_ID:
            return
        notify = self._notify_owner
        if notify is None:
            return

        delivery = self._login.pending.delivery if self._login.pending else None
        code = extract_login_code(event.raw_text or "", length=delivery.length if delivery else None)
        logger.info(
            "Service-chat message during login (code found: %s)",
            f"{len(code)} digits" if code else "no",
        )
        if code:
            from html import escape as _escape

            await notify(
                "🔐 <b>The login code just arrived in Telegram's service chat</b>\n\n"
                f"<code>{_escape(code)}</code>\n\n"
                "Tap the code above to copy it, then paste it into the setup chat with "
                "📋 <b>Paste the code</b> — that finishes the login.\n\n"
                "🔒 Never share this code. Telegram never asks for it."
            )
        else:
            await notify(
                "📨 <b>A message just arrived from Telegram's service chat.</b>\n\n"
                "It may be the login code, but I could not read the digits with "
                "confidence, so I will not guess. Open the chat named <b>Telegram</b> "
                "(blue check ✓, +42777), copy the message, and paste it into the setup "
                "chat with 📋 <b>Paste the code</b>."
            )

    async def _dispatch_message(self, event: events.NewMessage.Event) -> None:
        """Telethon entry point: hand off to a task and return immediately.

        Telethon awaits its handlers inline, so a handler that downloads a
        photo and then waits seconds on a model makes every later update —
        in every chat — wait behind it. That queueing is invisible to the
        AI latency logs (they time only the model call) and is exactly how
        a "first comment" race could lose to a bot whose model was no
        faster: its trigger sat in Telethon's update queue behind someone
        else's slow answer. Spawning per message removes the queue; each
        message now costs only its own path. The worker body is unchanged,
        including its arrival timestamp for the human-delay floor and the
        end-to-end latency reporting.

        In-flight dedup lives here because the worker's own seen-message
        check runs later (and only marks answered messages): a redelivered
        update arriving while its first copy is still processing must not
        spawn a second answer.
        """
        received_at = time.monotonic()
        dedup_key: tuple[int, int] | None = None
        chat_id = getattr(event, "chat_id", None)
        msg_id = getattr(event, "id", None)
        if chat_id is not None and msg_id is not None:
            dedup_key = (int(chat_id), int(msg_id))
            if dedup_key in self._inflight_msg_ids:
                return
            self._inflight_msg_ids.add(dedup_key)
        task = asyncio.create_task(self._on_new_message(event, received_at=received_at))
        self._inflight_tasks.add(task)

        def _done(done: asyncio.Task, key: tuple[int, int] | None = dedup_key) -> None:
            self._inflight_tasks.discard(done)
            if key is not None:
                self._inflight_msg_ids.discard(key)
            if not done.cancelled():
                exc = done.exception()
                if exc is not None:
                    logger.error(
                        "Message handler failed: %s",
                        exc,
                        exc_info=(type(exc), exc, exc.__traceback__),
                    )

        task.add_done_callback(_done)

    async def _on_new_message(
        self, event: events.NewMessage.Event, received_at: float | None = None
    ) -> None:
        # Taken before any work at all: the human delay is measured from the
        # moment the message reached us, so a slow path cannot spend the delay
        # twice. This is why a fast path and a 4-second image path now post on
        # the same clock instead of 1.5 s and 5.5 s respectively. Dispatch
        # timestamps arrival before spawning this worker; direct callers
        # (tests) fall back to entry time here.
        if received_at is None:
            received_at = time.monotonic()

        # Telegram's verified service chat, relayed into the setup chat.
        #
        # This is the one route that works when the owner cannot switch apps on the
        # phone that is holding the code: the code is read by THIS account's own
        # session and handed to the bot chat, where one tap copies it. It only
        # exists while a login is in progress, and the code is never logged.
        await self._relay_service_chat_code(event)
        if not self._global_enabled:
            self._record(event.chat_id, event.sender_id, event.raw_text, "skip:global_paused")
            return
        if event.out or event.is_private:
            # An outgoing message is the account's own - a userbot cannot answer
            # itself, and doing so would loop. Counted so /diag can tell this
            # apart from "nothing is arriving": testing from the account you are
            # running looks identical to a dead bot otherwise.
            if event.out:
                self._own_message_count += 1
            return

        chat_id = event.chat_id
        if chat_id is None:
            return

        self._seen_count += 1

        group = self._enabled_groups.get(int(chat_id))
        # Channel Q&A mode takes the source channel out of the group table:
        # channels are not synced as groups, and when the owner points the
        # mode at a chat that is also a configured group, the separate mode's
        # contract ("answer privately, never post here") still wins.
        channel_destination = self._channel_routes.get(int(chat_id))
        if channel_destination is not None and self._channel_group is not None:
            group = self._channel_group
        if group is None or not group.enabled:
            self._record(
                chat_id,
                event.sender_id,
                event.raw_text,
                "skip:group_not_enabled",
                f"chat not in the enabled list ({len(self._enabled_groups)} enabled)",
            )
            return

        text = (event.raw_text or "").strip()

        # Giveaway questions are decorated with emoji and invisible bidi marks.
        # Normalise before the filter, so "🎯 47 * 83 ✅" is arithmetic rather
        # than "unparseable text", and send the model the words, not the noise.
        clean_text = prepare_incoming(text)

        # A photo is content too: giveaway questions are often a screenshot or a
        # picture of the question. Only text-less messages with no image are useless.
        has_image = self._message_has_image(event)
        # Keep rolling message context if enabled for this group
        if group.context_messages > 0:
            buf = self._recent_context.setdefault(int(chat_id), deque(maxlen=5))
        else:
            buf = None

        # Deduplicate message IDs
        dedup_key = (int(chat_id), int(event.id))
        if dedup_key in self._recent_msg_ids:
            return

        # Ignore own messages defensively
        if self._me_id is not None and event.sender_id == self._me_id:
            return

        # "Only Paired-Channel Posts": when this group's switch is on, the one
        # thing it answers is the paired channel's mirrored post - and nothing
        # else, whatever "Who triggers" is set to. The switch is placed before
        # the sender filter because it replaces it: the channel's post must get
        # through even under Admins Only (a channel can never be in the admin
        # list, which is exactly why that filter used to drop every one of
        # them), while every other sender is refused even under Everyone.
        if group.channel_posts_only:
            if not self._is_paired_channel_post(event, int(chat_id)):
                if buf is not None:
                    buf.append(text[:200])
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:not_channel_post",
                    "Only Paired-Channel Posts is ON for this group; this message "
                    "did not come from the paired channel",
                )
                return
        # Sender filter check (admins / humans / all)
        elif group.sender_filter == "admins":
            if not await self._is_admin(int(chat_id), event):
                if buf is not None:
                    buf.append(text[:200])
                # A channel sender is a special case worth naming in the log: the
                # id is the *channel's*, so "not an admin" is true but unhelpful,
                # and the owner would go looking for an admin who never posted.
                detail = "sender is not an admin and admins WERE verified"
                if self._is_channel_sender(event.sender_id):
                    detail = (
                        "posted on behalf of a channel, which cannot be an admin; "
                        "set Who Triggers to Everyone to answer channel posts"
                    )
                self._record(chat_id, event.sender_id, text, "skip:not_admin", detail)
                return
        elif group.sender_filter == "humans":
            # Prefer the sender Telethon already cached on the message: a
            # min/partial User still carries the bot flag, and get_sender()
            # would force an entity fetch (a Telegram round trip) just to
            # re-read it. Only fetch when nothing usable is cached.
            sender = getattr(event, "sender", None)
            if not isinstance(sender, User):
                sender = await event.get_sender()
            if isinstance(sender, User) and sender.bot:
                self._record(chat_id, event.sender_id, text, "skip:is_bot")
                return

        # "First comment" race: recognised and answered in-process, exactly like
        # the local math solver. This has to run before the pre-filter (a bare
        # "first comment" has no question word and would be dropped) and before
        # any AI call (a 400ms model round-trip loses the race outright), and it
        # deliberately ignores the per-group cooldown: this is a one-shot burst,
        # and a cooldown would silently skip the message that wins it. The
        # group's own trigger words ride along: matched first, anywhere in the
        # message, ahead of every built-in guard (see custom_triggers).
        if (
            group.first_comment_enabled
            and not has_image
            and is_first_comment(clean_text, custom=group.first_comment_trigger_list())
        ):
            await self._answer_first_comment(
                event, group, chat_id, text, dedup_key, received_at=received_at
            )
            return

        # "Screenshot first" race. Deliberately after the first-comment check:
        # a host who says "first comment" and one who says "first screenshot"
        # are asking for different things, and "first ss" must not be consumed
        # by the comment matcher (it is not - "ss" is not a comment word).
        # Runs before the pre-filter, which would drop "ss" for having no
        # question word, and before any AI call. Same custom-word lane as the
        # comment race: the owner's words first, strictly as substrings.
        if (
            group.screenshot_enabled
            and not has_image
            and is_screenshot_request(clean_text, custom=group.screenshot_trigger_list())
        ):
            await self._answer_screenshot_request(
                event, group, chat_id, text, dedup_key, received_at=received_at
            )
            return

        # A picture can be one that was posted earlier, and resolving that
        # costs a Telegram round trip - so it runs *after* the races. "First
        # comment" and "ss" are exactly the caption-shaped texts that ask for
        # the picture being replied to, which is why the lookup used to sit in
        # front of every race and put a full network round trip ahead of a
        # contest measured in milliseconds. The races judge the message on its
        # own words; everything below still sees the inherited image, so a
        # "what is the answer" reply under a card is judged as a photo
        # question exactly as before.
        replied = None
        if channel_destination is None and not has_image and wants_inherited_image(clean_text):
            replied = await self._replied_image_source(event, group)
            if replied is not None:
                has_image = True
        if not text.strip() and not has_image:
            self._record(chat_id, event.sender_id, "", "skip:no_text")
            return

        # Local pre-filter (runs in <0.1ms before any AI call)
        decision = should_evaluate_message(clean_text, group, has_image=has_image)
        if not decision.should_process:
            if buf is not None:
                buf.append(clean_text[:200])
            self._record(
                chat_id,
                event.sender_id,
                text,
                "skip:prefilter",
                f"{decision.reason} -> {describe_reason(decision.reason)} "
                f"(detection={group.detection_mode})",
            )
            return

        # Per-group cooldown check
        now = time.monotonic()
        last_ts = self._last_reply_ts.get(int(chat_id), 0.0)
        if group.cooldown_seconds > 0 and (now - last_ts) < group.cooldown_seconds:
            self._record(chat_id, event.sender_id, text, "skip:cooldown")
            return

        # Optional short context. The current message goes in FIRST: reading the
        # buffer and then appending meant every answer was built from the
        # *previous* message as its "latest", so a numbered set of giveaway
        # questions (1, 2, 3, 4 posted minutes apart) was answered with no
        # awareness that it was part of a series.
        if buf is not None:
            buf.append(clean_text[:200])
        # The current message is now the last entry, so the context sent to the
        # model is the window *before* it. Slicing from the end without dropping
        # it sent the question twice: once as context, once as the question.
        context_lines = None
        if buf is not None and group.context_messages > 0:
            prior = list(buf)[:-1]
            if prior:
                context_lines = prior[-group.context_messages :]

        # Load active AI settings in two queries rather than eight. On every
        # answered message this used to be ~8 serialised SQLite round-trips
        # before the request could even be built.
        # Start the photo download now so it races the settings reads
        # below: every cheap gate has already passed, and the bytes are
        # needed whatever the settings say. (Previously the download
        # started only after both reads, serialising the two trips.)
        download_task: asyncio.Task[tuple[bytes | None, str]] | None = None
        if has_image:
            if self._message_has_image(event):
                download_task = asyncio.create_task(self._download_image(event))
            else:
                assert replied is not None  # implied by `has_image` above
                download_task = asyncio.create_task(
                    self._download_message_image(replied, event)
                )

        # Independent reads: run them together instead of serialising two
        # SQLite round-trips ahead of every model call. Channel-mode bursts
        # reuse one shared read (see CHANNEL_AI_CACHE_TTL_SECONDS) so
        # simultaneous posts do not queue on the single SQLite connection
        # ahead of their provider calls; ordinary groups always read fresh.
        cached_routing = (
            self._fresh_channel_routing() if channel_destination is not None else None
        )
        if cached_routing is not None:
            provider_keys, settings = cached_routing
        else:
            provider_keys, settings = await asyncio.gather(
                self._db.get_all_provider_keys(),
                self._db.get_settings(
                    (
                        "primary_provider",
                        "primary_model",
                        "fallback_provider",
                        "fallback_model",
                        "ai_temperature",
                        "ai_max_tokens",
                        "ai_speed_mode",
                    )
                ),
            )
            if channel_destination is not None:
                self._store_channel_routing(provider_keys, settings)
        primary_provider = str(settings.get("primary_provider", "groq"))
        default_model = PROVIDERS.get(primary_provider, PROVIDERS["groq"]).default_model
        primary_model = str(settings.get("primary_model", default_model))
        fallback_provider = settings.get("fallback_provider")
        fallback_model = settings.get("fallback_model")
        temperature = float(settings.get("ai_temperature", 0.1))
        max_tokens = int(settings.get("ai_max_tokens", 120))
        speed_mode = str(settings.get("ai_speed_mode", DEFAULT_SPEED_MODE))

        # Collect the photo the download task fetched alongside the reads.
        image_bytes: bytes | None = None
        mime = "image/jpeg"
        if download_task is not None:
            image_bytes, mime = await download_task
            if image_bytes is None:
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:image_unavailable",
                    "could not download or the photo exceeded the size cap",
                )
                return

        ai_started_at = time.monotonic()
        result: AnswerResult = await self._ai.answer_question(
            text=clean_text,
            forex_group=group.forex_enabled,
            live_data=group.forex_live_data,
            answer_style=group.answer_style,
            primary_provider=primary_provider,
            primary_model=primary_model,
            provider_keys=provider_keys,
            fallback_provider=str(fallback_provider) if fallback_provider else None,
            fallback_model=str(fallback_model) if fallback_model else None,
            local_math_enabled=group.local_math_enabled,
            player_identification_enabled=bool(
                getattr(group, "identify_censored_players_enabled", False)
            ),
            context_lines=context_lines,
            temperature=temperature,
            max_tokens=max_tokens,
            image=image_bytes,
            image_mime=mime,
            speed_mode=speed_mode,
        )
        ai_returned_at = time.monotonic()

        if result.error:
            logger.warning("AI error in group '%s': %s", group.title, result.error)
            self._record(chat_id, event.sender_id, text, "skip:ai_error", str(result.error))
            return

        if not result.answered or not result.answer:
            self._record(
                chat_id,
                event.sender_id,
                text,
                "skip:ai_declined",
                "the model judged this not to be a question (SKIP)",
            )
            return

        # Optional human-like delay. Measured from arrival, not added to the
        # work: the local math path, the Forex formulas and the OHLC answers all
        # reach this same line, and so do slow model and image answers. An
        # unconditional sleep here posted them at 1.5 s and 5.5 s respectively;
        # waiting out the remainder posts them all at the delay.
        await wait_for_send(received_at, group.human_delay_ms)

        # Mark dedup & cooldown immediately before sending to prevent race conditions
        self._recent_msg_ids.append(dedup_key)
        self._last_reply_ts[int(chat_id)] = time.monotonic()
        send_started_at = time.monotonic()

        try:
            if channel_destination is not None:
                if self._client is None:
                    raise RuntimeError("userbot client is not connected")
                peer = self._channel_peers.get(int(chat_id), channel_destination)
                await self._client.send_message(peer, result.answer)
            elif group.reply_to_message:
                await event.reply(result.answer)
            else:
                await event.respond(result.answer)
        except FloodWaitError as exc:
            logger.warning("FloodWaitError (%ss) replying in %s", exc.seconds, group.title)
            if channel_destination is not None:
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:dm_failed",
                    f"FloodWait {exc.seconds}s sending DM to {channel_destination}",
                )
            if self._notify_owner:
                safe_title = html.escape(group.title)
                await self._notify_owner(
                    f"⚠️ <b>Telegram FloodWait ({exc.seconds}s)</b> in <b>{safe_title}</b>. "
                    "Consider increasing cooldown slightly."
                )
            return
        except (
            UserIsBlockedError,
            UserPrivacyRestrictedError,
            UsernameNotOccupiedError,
        ) as exc:
            if channel_destination is not None:
                logger.warning(
                    "Could not DM Channel Q&A answer to %s: %s",
                    channel_destination,
                    exc,
                )
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:dm_failed",
                    f"could not DM {channel_destination}: {type(exc).__name__}",
                )
            else:
                logger.exception("Failed sending reply in %s: %s", group.title, exc)
            return
        except (ChatWriteForbiddenError, UserBannedInChannelError):
            if channel_destination is not None:
                logger.warning(
                    "Telegram refused the Channel Q&A DM to %s.", channel_destination
                )
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:dm_failed",
                    f"Telegram refused DM to {channel_destination}",
                )
                return
            logger.warning("Cannot write in group %s; disabling it.", group.title)
            group.enabled = False
            await self._db.save_group(group)
            await self.reload_cache()
            if self._notify_owner:
                safe_title = html.escape(group.title)
                await self._notify_owner(
                    f"🚫 Cannot send messages in <b>{safe_title}</b>. "
                    "I automatically disabled monitoring for this group."
                )
            return
        except Exception as exc:
            if channel_destination is not None:
                logger.exception(
                    "Failed sending Channel Q&A DM to %s: %s", channel_destination, exc
                )
                self._record(
                    chat_id,
                    event.sender_id,
                    text,
                    "skip:dm_failed",
                    f"could not DM {channel_destination}: {type(exc).__name__}",
                )
            else:
                logger.exception("Failed sending reply in %s: %s", group.title, exc)
            return

        self._answered_count += 1
        # Report the end-to-end time (arrival -> posted), not just the model
        # call: the engine's number never saw queueing, downloads or sender
        # checks, which is why the dashboard's average speed used to
        # disagree with what the group actually experienced.
        posted_at = time.monotonic()
        total_ms = int((posted_at - received_at) * 1000)
        # Segment breakdown so the gap between the provider-only latency and
        # the end-to-end total is diagnosable from the log line itself:
        # pre = gates/settings reads before the AI call, ai = the whole
        # engine call (local shortcuts/snapshot/prompt + provider attempts),
        # wait = the intentional human-delay floor remainder, send = the
        # Telegram post. They sum to the total (up to int rounding).
        pre_ai_ms = max(0, int((ai_started_at - received_at) * 1000))
        ai_call_ms = max(0, int((ai_returned_at - ai_started_at) * 1000))
        wait_ms = max(0, int((send_started_at - ai_returned_at) * 1000))
        send_ms = max(0, int((posted_at - send_started_at) * 1000))
        answer_detail = (
            f"{result.provider}/{result.model} in {result.latency_ms}ms"
            f" ({total_ms}ms end-to-end; pre {pre_ai_ms}ms, ai {ai_call_ms}ms, "
            f"wait {wait_ms}ms, send {send_ms}ms)"
        )
        if channel_destination is not None:
            answer_detail += f" -> DM {channel_destination}"
        self._record(
            chat_id,
            event.sender_id,
            text,
            "answered",
            answer_detail,
        )

        # Record log in SQLite
        await self._db.log_answer(
            chat_id=int(chat_id),
            chat_title=group.title,
            question_text=text,
            answer_text=result.answer,
            provider=result.provider,
            model=result.model,
            latency_ms=total_ms,
        )

        # Optional live owner notification in dashboard chat
        if bool(await self._db.get_setting("notify_on_answer", False)) and self._notify_owner:
            fb_tag = " (fallback)" if result.used_fallback else ""
            q_preview = html.escape(text[:120] + ("..." if len(text) > 120 else ""))
            safe_title = html.escape(group.title)
            safe_ans = html.escape(result.answer)
            await self._notify_owner(
                f"⚡ <b>Answered in {safe_title}</b>\n"
                f"❓ <i>{q_preview}</i>\n"
                f"💬 <code>{safe_ans}</code>\n"
                f"🤖 {html.escape(result.provider)}{fb_tag} · {result.latency_ms}ms AI · {total_ms}ms total"
            )
