"""Team Chat ingest adapter: handles Zoom Team Chat ``chat_message.sent`` webhooks."""

from __future__ import annotations

import logging

from atrium.bus import EventBus
from atrium.ingest.rtms_ingest import verify_webhook_signature
from atrium.models import ConversationEvent, EventKind, Source
from atrium.settings import Settings, get_settings

log = logging.getLogger(__name__)


class TeamChatIngest:
    """Parse incoming Zoom Team Chat webhooks and publish ConversationEvents."""

    def __init__(self, bus: EventBus, settings: Settings | None = None) -> None:
        self._bus = bus
        self._settings = settings or get_settings()

    def verify_signature(self, body: bytes | str, timestamp: str, signature: str) -> bool:
        return verify_webhook_signature(
            body, timestamp, signature, self._settings.zm_rtms_webhook_secret
        )

    def handle_webhook(self, payload: dict) -> ConversationEvent | None:
        """Parse a ``chat_message.sent`` webhook and publish to the bus.

        Returns the published event, or ``None`` if the message should be
        ignored (bot-authored, missing text, or unrecognisable payload shape).
        """
        # Zoom payload shapes vary across API versions — use defensive .get chains.
        obj = (payload.get("payload") or {}).get("object") or {}

        text = obj.get("message") or obj.get("content") or ""
        if not text:
            return None

        # The documented `chat_message.sent` payload identifies the sender by
        # `contact_email` / `contact_id` — there is no `sender`, `sender_jid` or
        # `sender_display_name` field. Reading those produced "unknown" for every
        # speaker and made the bot-echo guard below permanently unreachable, so
        # the bot could react to its own posts.
        sender_jid: str = (
            obj.get("contact_id")
            or obj.get("sender")
            or obj.get("sender_jid")
            or obj.get("user_jid")
            or ""
        )
        sender_name: str = (
            obj.get("contact_email")
            or obj.get("sender_display_name")
            or sender_jid
            or "unknown"
        )
        channel_id: str = obj.get("channel_id") or obj.get("to_jid") or ""

        # Ignore messages authored by our own bot to prevent feedback loops
        # where the agent reacts to its own Team Chat posts.
        bot_jid = self._settings.zoom_bot_jid
        if bot_jid and sender_jid == bot_jid:
            log.debug("ignoring message from bot %s", bot_jid)
            return None

        evt = ConversationEvent(
            source=Source.TEAM_CHAT,
            kind=EventKind.MESSAGE,
            speaker=sender_name,
            speaker_id=sender_jid or None,
            text=text,
            space_id=channel_id,
        )
        self._bus.publish_nowait(evt)
        return evt

    def handle_meeting_chat(self, payload: dict) -> ConversationEvent | None:
        """Parse ``meeting.chat_message_sent`` — in-meeting chat, not Team Chat.

        A different event with a differently-shaped payload: the message nests
        one level deeper, under ``payload.object.chat_message``. It also only
        fires when the account has in-meeting chat DLP enabled *and* the app is
        allow-listed, so treat it as a bonus input rather than a dependency.
        """
        obj = (payload.get("payload") or {}).get("object") or {}
        message = obj.get("chat_message") or {}

        text = message.get("message_content") or ""
        if not text:
            return None

        sender_name = message.get("sender_name") or "unknown"
        space_id = str(obj.get("meeting_uuid") or obj.get("uuid") or "")
        if not space_id:
            log.debug("meeting.chat_message_sent without a meeting uuid — ignoring")
            return None

        evt = ConversationEvent(
            source=Source.MEETING_CHAT,
            kind=EventKind.MESSAGE,
            speaker=sender_name,
            speaker_id=str(message.get("sender_id") or "") or None,
            text=text,
            space_id=space_id,
        )
        self._bus.publish_nowait(evt)
        return evt
