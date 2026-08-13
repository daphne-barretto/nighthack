"""RTMS ingest adapter: bridges Zoom's native RTMS SDK to the EventBus.

Thread-affinity contract
------------------------
The `rtms` SDK invokes every client callback on its own internal poll threads.
Those callbacks MUST do nothing but hand data across the thread boundary via
``EventBus.publish_threadsafe`` and return immediately.  Never perform I/O,
never block, never call asyncio from a callback.  Violating this stalls the
SDK's poll cycle and corrupts the RTMS stream.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import hmac
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from atrium.bus import EventBus
from atrium.models import ConversationEvent, DeskshareFrame, EventKind, Source, now_ms
from atrium.settings import Settings, get_settings

log = logging.getLogger(__name__)

# Lazy import: the rtms wheel only exists on darwin-arm64 / linux-x64.
# The module must import cleanly on any platform so tests can run everywhere.
try:
    import rtms as _rtms  # type: ignore[import-untyped]
except ImportError:
    _rtms = None  # type: ignore[assignment]


def _normalize_rtms_ts(timestamp: Any) -> int:
    """Normalize RTMS callback timestamps to Unix epoch milliseconds.

    The Zoom RTMS SDK has been observed delivering microsecond values. Treating
    those as milliseconds breaks quiet-time detection (elapsed stays negative),
    so the pipeline hears speech but never extracts action items.
    """
    if timestamp is None or timestamp == "":
        return now_ms()
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return now_ms()
    # > ~year 57000 if interpreted as ms → almost certainly microseconds.
    if ts > 10_000_000_000_000:
        ts //= 1000
    # Still absurdly far in the future relative to wall clock → fall back.
    wall = now_ms()
    if ts > wall + 60_000:
        return wall
    return ts


# ---------------------------------------------------------------------------
# Shared HMAC helper — imported by teamchat_ingest too
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    body: bytes | str,
    timestamp: str,
    signature: str,
    secret: str,
) -> bool:
    """Verify a Zoom webhook HMAC-SHA256 signature.

    Zoom signs requests as::

        message  = f"v0:{timestamp}:{body}"
        expected = "v0=" + HMAC-SHA256(secret, message).hexdigest()

    If *secret* is empty we log a warning and return ``True`` (dev/local mode).
    """
    if not secret:
        log.warning(
            "No webhook secret configured; skipping signature verification (dev mode)"
        )
        return True

    body_str = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body
    message = f"v0:{timestamp}:{body_str}"
    expected = "v0=" + hmac.new(
        secret.encode(), message.encode(), "sha256"
    ).hexdigest()
    try:
        return hmac.compare_digest(expected, signature)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# RtmsIngest
# ---------------------------------------------------------------------------


class RtmsIngest:
    """Manages RTMS client lifecycles and publishes ConversationEvents to the bus."""

    def __init__(
        self,
        bus: EventBus,
        settings: Settings | None = None,
        on_meeting_state: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._bus = bus
        self._settings = settings or get_settings()
        self._on_meeting_state = on_meeting_state

        # stream_id → rtms.Client (one client per active RTMS stream)
        self._clients: dict[str, Any] = {}
        # stream_id → space_id (derived from meeting_uuid or stream_id)
        self._space_ids: dict[str, str] = {}
        # space_id → current active-speaker name
        self._current_speakers: dict[str, str] = {}
        # space_id → bounded deque of raw JPEG frames
        self._deskshare_buffers: dict[str, collections.deque[bytes]] = {}
        # space_id → sha256 hex of the most recently appended frame (dedup)
        self._last_frame_hash: dict[str, str] = {}

        # Shared across clients so heavy callbacks don't block the SDK poll loop
        self._executor = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="rtms-worker"
        )
        # Protects the dict mutations above (brief critical sections only)
        self._lock = threading.Lock()

    # -- public helpers -------------------------------------------------------

    def verify_signature(self, body: bytes | str, timestamp: str, signature: str) -> bool:
        return verify_webhook_signature(
            body, timestamp, signature, self._settings.zm_rtms_webhook_secret
        )

    def space_id_for_stream(self, stream_id: str) -> str | None:
        return self._space_ids.get(stream_id)

    def current_speaker(self, space_id: str) -> str | None:
        return self._current_speakers.get(space_id)

    def latest_frames(self, space_id: str) -> list[bytes]:
        """Return the most recent deskshare JPEG frames for *space_id*."""
        return list(self._deskshare_buffers.get(space_id, []))

    # -- webhook dispatch -----------------------------------------------------

    def handle_webhook(self, payload: dict) -> None:
        """Dispatch an incoming Zoom webhook payload.

        Called from the aiohttp request handler (another agent owns the web
        server).  Must be safe to call from async context.
        """
        event_name = payload.get("event", "")
        if "rtms_started" in event_name:
            self._handle_rtms_started(payload)
        elif "rtms_stopped" in event_name or "rtms_interrupted" in event_name:
            # `meeting.rtms_interrupted` is a real event that matched neither
            # branch before, so the client stayed in the registry forever and
            # its SDK handle and poll slot leaked.
            self._handle_rtms_stopped(payload)
        elif "concurrency" in event_name:
            log.warning("RTMS concurrency limit signalled: %s", event_name)

    def _handle_rtms_started(self, payload: dict) -> None:
        if _rtms is None:
            log.info("rtms module unavailable; ignoring meeting.rtms_started")
            return

        inner = payload.get("payload", {})
        stream_id = inner.get("rtms_stream_id", "")
        # A webinar payload carries webinar_uuid instead. Falling through to the
        # stream id produced a space the panel could never subscribe to, so the
        # transcript flowed into a room with nobody in it.
        meeting_uuid = inner.get("meeting_uuid") or inner.get("webinar_uuid") or ""
        space_id = meeting_uuid or stream_id

        if not stream_id:
            log.warning("meeting.rtms_started: missing rtms_stream_id in payload")
            return

        with self._lock:
            if stream_id in self._clients:
                log.debug("duplicate rtms_started for stream %s — ignoring", stream_id)
                return
            # Zoom fires two rtms_started events with the SAME meeting_uuid but
            # DIFFERENT stream ids when a dev and a production app share one
            # webhook endpoint. Deduping on stream id alone accepted both and
            # published every utterance twice.
            if space_id in set(self._space_ids.values()):
                log.warning(
                    "already streaming meeting %s — ignoring second stream %s "
                    "(two Marketplace apps pointing at this endpoint?)",
                    space_id,
                    stream_id,
                )
                return
            self._space_ids[stream_id] = space_id
            if space_id not in self._deskshare_buffers:
                self._deskshare_buffers[space_id] = collections.deque(
                    maxlen=self._settings.deskshare_buffer
                )

        # Build and configure the RTMS client ----------------------------------
        try:
            client = _rtms.Client(executor=self._executor)
        except TypeError:
            client = _rtms.Client()

        tp = _rtms.TranscriptParams()
        english = getattr(_rtms.TranscriptLanguage, "ENGLISH", None)
        if english is not None:
            tp.src_language = english
        # `enable_lid` (language identification) defaults to True and is an
        # INDEPENDENT knob from src_language — setting the language alone does
        # not skip auto-detection, which costs roughly 30s before the first word
        # of transcript arrives. That delay is most of "why is it so slow".
        if hasattr(tp, "enable_lid"):
            tp.enable_lid = False
        client.set_transcript_params(tp)

        dp = _rtms.DeskshareParams()
        jpg = getattr(_rtms.VideoCodec, "JPG", None)
        if jpg is not None:
            dp.codec = jpg
        dp.fps = 1
        client.set_deskshare_params(dp)

        # ------------------------------------------------------------------
        # CALLBACKS — each runs on the RTMS poll thread.  Hand off via
        # publish_threadsafe and return immediately.  No exceptions allowed
        # to propagate back into the SDK.
        # ------------------------------------------------------------------

        @client.on_transcript_data
        def _on_transcript(data: Any, size: int, timestamp: Any, metadata: Any) -> None:
            try:
                text = (
                    data.decode("utf-8", "replace")
                    if isinstance(data, (bytes, bytearray))
                    else str(data)
                )
                user_name = (
                    getattr(metadata, "userName", None)
                    or getattr(metadata, "user_name", None)
                    or "unknown"
                )
                user_id = getattr(metadata, "userId", None) or getattr(
                    metadata, "user_id", None
                )
                evt = ConversationEvent(
                    source=Source.MEETING_TRANSCRIPT,
                    kind=EventKind.UTTERANCE,
                    speaker=user_name,
                    speaker_id=str(user_id) if user_id is not None else None,
                    text=text,
                    space_id=space_id,
                    ts=_normalize_rtms_ts(timestamp),
                )
                self._bus.publish_threadsafe(evt)
                log.info("transcript [%s] %s: %s", space_id, user_name, text[:120])
            except Exception:
                log.exception("error in on_transcript_data callback")

        @client.on_deskshare_data
        def _on_deskshare(data: Any, size: int, timestamp: Any, metadata: Any) -> None:
            try:
                frame = bytes(data[:size]) if size else bytes(data)
                if not frame:
                    return
                frame_hash = hashlib.sha256(frame).hexdigest()
                # Brief lock for dict mutation only — no I/O inside.
                with self._lock:
                    if self._last_frame_hash.get(space_id) == frame_hash:
                        return  # identical to previous frame — skip
                    self._last_frame_hash[space_id] = frame_hash
                    self._deskshare_buffers[space_id].append(frame)
                # This runs on a native RTMS poll thread, so the only safe way
                # onto the asyncio loop is publish_threadsafe.
                self._bus.publish_threadsafe(DeskshareFrame(space_id=space_id, data=frame))
            except Exception:
                log.exception("error in on_deskshare_data callback")

        @client.on_active_speaker_event
        def _on_active_speaker(timestamp: Any, user_id: Any, user_name: str) -> None:
            try:
                with self._lock:
                    self._current_speakers[space_id] = user_name
            except Exception:
                log.exception("error in on_active_speaker_event callback")

        @client.on_user_update
        def _on_user_update(op: int, participant: Any) -> None:
            try:
                user_join = getattr(_rtms, "USER_JOIN", 0)
                user_leave = getattr(_rtms, "USER_LEAVE", 1)
                # The SDK's Participant exposes `.name` / `.id`, not userName.
                name = getattr(participant, "name", None) or getattr(
                    participant, "userName", ""
                )
                if op == user_join:
                    log.debug("user joined %s: %s", space_id, name)
                elif op == user_leave:
                    log.debug("user left %s: %s", space_id, name)
            except Exception:
                log.exception("error in on_user_update callback")

        # NOTE: there is deliberately no in-meeting chat handler here.
        # Chat exists in the RTMS wire protocol (MEDIA_DATA_CHAT), but the Python
        # SDK exposes no chat callback — no on_chat_data, no ChatParams — and
        # `on_event_ex` only receives event-update JSON for events some *other*
        # typed callback already subscribed to. A handler was previously wired to
        # on_event_ex looking for a "content" field that never arrives; it ran on
        # every active-speaker change and did nothing. Typed requests reach
        # Atrium through the panel composer instead.

        with self._lock:
            self._clients[stream_id] = client

        # The Zoom webhook payload does not include app credentials. The RTMS SDK
        # falls back to ZM_RTMS_* env vars, but pydantic-settings loads .env into
        # Settings only — so pass client/secret explicitly here.
        join_payload = dict(inner)
        join_payload["client"] = self._settings.zm_rtms_client
        join_payload["secret"] = self._settings.zm_rtms_secret
        client.join(join_payload)

        if self._on_meeting_state:
            self._on_meeting_state(space_id, True)

        log.info("RTMS client joined meeting %s (stream %s)", space_id, stream_id)

    def _handle_rtms_stopped(self, payload: dict) -> None:
        inner = payload.get("payload", {})
        stream_id = inner.get("rtms_stream_id", "")

        with self._lock:
            client = self._clients.pop(stream_id, None)
            space_id = self._space_ids.pop(stream_id, stream_id)
            # Release this meeting's per-space media state. Without this the raw
            # JPEG deskshare frames (and speaker/hash maps) accrued one meeting's
            # worth of memory per call for the daemon's lifetime.
            self._deskshare_buffers.pop(space_id, None)
            self._last_frame_hash.pop(space_id, None)
            self._current_speakers.pop(space_id, None)

        if client is not None:
            try:
                client.leave()
            except Exception:
                log.exception("error calling leave() for stream %s", stream_id)

        if self._on_meeting_state:
            self._on_meeting_state(space_id, False)

        log.info("RTMS client left meeting %s (stream %s)", space_id, stream_id)

    # -- lifecycle ------------------------------------------------------------

    def stream_count(self) -> int:
        with self._lock:
            return len(self._clients)

    async def run(self) -> None:
        """Bind the bus loop and drive the RTMS poll loop off the serving thread."""
        self._bus.bind_loop(asyncio.get_running_loop())

        if _rtms is None:
            log.info("rtms module not available; RTMS ingest disabled")
            return

        if not self._settings.rtms_enabled:
            log.info("RTMS not enabled (zm_rtms_client/secret not configured)")
            return

        # `rtms.run_async()` polls inline on whatever loop awaits it, and the
        # blocking join handshake runs there too — which meant the aiohttp
        # server, the webhook endpoint and every panel WebSocket froze for the
        # duration of a join. Run the SDK's own event loop on a dedicated thread
        # instead and keep the serving loop free.
        loop = asyncio.get_running_loop()
        if hasattr(_rtms, "EventLoop"):
            self._event_loop = _rtms.EventLoop()
            log.info("starting RTMS event loop on a dedicated thread")
            await loop.run_in_executor(self._executor, self._event_loop.start)
            return

        log.info("starting RTMS async event loop (SDK has no EventLoop; using run_async)")
        await _rtms.run_async()

    async def close(self) -> None:
        """Leave every stream and release the worker threads."""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._space_ids.clear()
            self._deskshare_buffers.clear()
            self._last_frame_hash.clear()
            self._current_speakers.clear()
        for client in clients:
            with contextlib.suppress(Exception):
                client.leave()
        event_loop = getattr(self, "_event_loop", None)
        if event_loop is not None:
            with contextlib.suppress(Exception):
                event_loop.stop()
            self._event_loop = None
        self._executor.shutdown(wait=False, cancel_futures=True)
