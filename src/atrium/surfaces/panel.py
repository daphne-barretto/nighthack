"""The Zoom App panel: WebSocket hub plus the Surface that writes to it.

The panel matters more than it looks. Zoom's REST API cannot write into a live
meeting's chat — only a Zoom App running inside the desktop client can, via
``zoomSdk.sendMessageToChat``. So every result that lands in the meeting while
the meeting is still happening goes through here.

That creates two problems this module exists to solve, both of which were live
bugs:

**Fan-out.** Broadcast reaches every participant who has the panel open. If each
one posts to chat, a single result appears once per open panel. So the hub
elects exactly one **leader** per space and tells the others to render only.

**Catch-up.** A panel that reconnects gets replayed the recent buffer so it does
not show an empty screen mid-meeting. Replaying a ``result`` verbatim used to
re-post it to the meeting, meaning one dropped WebSocket spammed the whole
backlog into the call. Replayed frames are now tagged ``replay: true`` and the
client renders them without posting.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .base import Surface

log = logging.getLogger(__name__)

REPLAY_BUFFER_SIZE = 60

# Frames that only describe *current* state are pointless to replay — the next
# real update supersedes them, and a stale "working" line is worse than nothing.
_NOT_REPLAYED = frozenset({"role", "status", "countdown", "task.activity", "heard"})

type ActionCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class PanelHub:
    """Tracks panel sockets per space, elects a leader, and broadcasts."""

    def __init__(self) -> None:
        # Ordered so leadership is deterministic: the longest-connected socket
        # leads, and promotion on disconnect is unambiguous.
        self._sockets: dict[str, list[Any]] = {}
        self._replay: dict[str, collections.deque[dict[str, Any]]] = {}
        # chat-frame ids the panel confirmed it actually posted to Zoom chat.
        # Survives reconnects so a message completed while the leader's socket
        # was down is re-offered (not falsely marked "already posted") to the
        # panel that comes back — nothing is silently dropped.
        self._acked: dict[str, set[str]] = {}
        self.on_action: ActionCallback | None = None
        self.on_ask: ActionCallback | None = None

    # ── Registration ─────────────────────────────────────────────────────────

    async def register(self, space_id: str, ws: Any) -> None:
        sockets = self._sockets.setdefault(space_id, [])
        if ws not in sockets:
            sockets.append(ws)
        await self._replay_to(space_id, ws)
        await self._publish_roles(space_id)

    async def unregister(self, space_id: str, ws: Any) -> None:
        sockets = self._sockets.get(space_id)
        if not sockets:
            return
        with contextlib.suppress(ValueError):
            sockets.remove(ws)
        if not sockets:
            del self._sockets[space_id]
            return
        # Someone else has to take over posting to chat.
        await self._publish_roles(space_id)

    def leader(self, space_id: str) -> Any | None:
        sockets = self._sockets.get(space_id)
        return sockets[0] if sockets else None

    def panel_count(self, space_id: str) -> int:
        return len(self._sockets.get(space_id, ()))

    def has_panel(self, space_id: str) -> bool:
        return bool(self._sockets.get(space_id))

    async def _publish_roles(self, space_id: str) -> None:
        sockets = list(self._sockets.get(space_id, ()))
        for index, ws in enumerate(sockets):
            await self._send(space_id, ws, {"type": "role", "leader": index == 0})

    # Frame types that ask a panel to post something into the meeting chat.
    _CHAT_FRAMES = frozenset({"chat", "answer", "task.done"})

    async def _replay_to(self, space_id: str, ws: Any) -> None:
        acked = self._acked.get(space_id, set())
        for message in list(self._replay.get(space_id, ())):
            frame = {**message, "replay": True}
            # For a chat-posting frame, tell the panel whether it was ever
            # actually posted. Un-acked means it was produced while no leader was
            # connected: the reconnecting leader should post it now, not render a
            # false "already posted" receipt.
            if message.get("type") in self._CHAT_FRAMES and message.get("postToChat", True):
                frame["postedAlready"] = message.get("id", "") in acked
            await self._send(space_id, ws, frame)

    # ── Broadcast ────────────────────────────────────────────────────────────

    async def broadcast(self, space_id: str, message: dict[str, Any]) -> None:
        """Send to every socket for *space_id*. Never raises."""
        if message.get("type") not in _NOT_REPLAYED:
            buf = self._replay.setdefault(
                space_id, collections.deque(maxlen=REPLAY_BUFFER_SIZE)
            )
            buf.append(message)

        dead: list[Any] = []
        for ws in list(self._sockets.get(space_id, ())):
            if not await self._send(space_id, ws, message, quiet=True):
                dead.append(ws)
        for ws in dead:
            await self.unregister(space_id, ws)

    async def _send(
        self, space_id: str, ws: Any, message: dict[str, Any], *, quiet: bool = False
    ) -> bool:
        try:
            await ws.send_str(json.dumps(message))
            return True
        except Exception:
            if not quiet:
                log.debug("panel send failed for %s", space_id)
            return False

    def forget(self, space_id: str) -> None:
        """Drop buffered history — called when a meeting ends."""
        self._replay.pop(space_id, None)
        self._acked.pop(space_id, None)

    # ── Inbound ──────────────────────────────────────────────────────────────

    async def handle_client_message(self, space_id: str, data: dict[str, Any]) -> None:
        kind = data.get("type")

        if kind == "hello":
            log.info(
                "panel hello space=%s user=%s zoom=%s parent=%s",
                space_id,
                data.get("userName"),
                data.get("zoom"),
                data.get("parentUuid"),
            )
        elif kind == "ask" and self.on_ask:
            try:
                await self.on_ask(space_id, data)
            except Exception:
                log.exception("panel ask handler raised")
        elif kind == "action" and self.on_action:
            try:
                await self.on_action(space_id, data)
            except Exception:
                log.exception("panel action handler raised")
        elif kind == "chat.ack":
            if data.get("ok"):
                # Record the successful post so a reconnecting panel does not
                # re-post it (and so its receipt reads truthfully).
                self._acked.setdefault(space_id, set()).add(str(data.get("id") or ""))
            else:
                log.warning(
                    "panel could not post to meeting chat (%s): %s",
                    space_id,
                    data.get("error"),
                )
        else:
            log.debug("unhandled panel message type=%r", kind)


class PanelSurface(Surface):
    """Delivers typed JSON frames to the panel. Never raises."""

    def __init__(self, hub: PanelHub) -> None:
        self._hub = hub
        self._chat_seq = 0

    async def _emit(self, space_id: str, message: dict[str, Any]) -> None:
        try:
            await self._hub.broadcast(space_id, message)
        except Exception:
            log.exception("panel emit failed (%s)", message.get("type"))

    # ── Live state ───────────────────────────────────────────────────────────

    async def status(
        self,
        space_id: str,
        *,
        phase: str,
        detail: str = "",
        heard: int = 0,
        running: int = 0,
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "status",
                "phase": phase,
                "detail": detail,
                "heard": heard,
                "running": running,
            },
        )

    async def heard(self, space_id: str, *, speaker: str, text: str) -> None:
        await self._emit(space_id, {"type": "heard", "speaker": speaker, "text": text})

    async def notice(self, space_id: str, text: str, level: str = "warn") -> None:
        await self._emit(space_id, {"type": "notice", "text": text, "level": level})

    # ── Answers & tasks ──────────────────────────────────────────────────────

    async def answer(
        self,
        space_id: str,
        *,
        answer_id: str,
        question: str,
        text: str,
        post_to_chat: bool = True,
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "answer",
                "id": answer_id,
                "question": question,
                "text": text,
                "postToChat": post_to_chat,
            },
        )

    async def task_started(
        self, space_id: str, *, task_id: str, title: str, brief: str, mode: str = ""
    ) -> None:
        await self._emit(
            space_id,
            {"type": "task", "id": task_id, "title": title, "brief": brief, "mode": mode},
        )

    async def task_activity(
        self, space_id: str, *, task_id: str, tool: str, detail: str, ok: bool = True
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "task.activity",
                "id": task_id,
                "tool": tool,
                "detail": detail,
                "ok": ok,
            },
        )

    async def task_done(
        self,
        space_id: str,
        *,
        task_id: str,
        status: str,
        summary: str,
        chat_message: str = "",
        post_to_chat: bool = True,
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "task.done",
                "id": task_id,
                "status": status,
                "summary": summary,
                "chatMessage": chat_message,
                "postToChat": post_to_chat and bool(chat_message),
            },
        )

    async def suggestion(
        self, space_id: str, *, suggestion_id: str, title: str, brief: str, signals: list[str]
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "suggestion",
                "id": suggestion_id,
                "title": title,
                "brief": brief,
                "signals": signals,
            },
        )

    # ── Surface interface ────────────────────────────────────────────────────

    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None:
        await self._emit(space_id, {"type": "notice", "text": text, "level": "info"})
        return None

    async def post_proposal(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        brief: str,
        evidence: list[str],
        seconds: int,
    ) -> str | None:
        await self._emit(
            space_id,
            {
                "type": "proposal",
                "id": task_id,
                "title": title,
                "brief": brief,
                "evidence": evidence,
                "seconds": seconds,
            },
        )
        return task_id

    async def update_proposal_countdown(
        self,
        space_id: str,
        message_id: str,
        *,
        task_id: str,
        title: str,
        seconds_left: int,
    ) -> None:
        await self._emit(
            space_id, {"type": "countdown", "id": task_id, "secondsLeft": seconds_left}
        )

    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
        request_id: str = "",
    ) -> str | None:
        await self._emit(
            space_id,
            {
                "type": "question",
                "id": task_id,
                "requestId": request_id or task_id,
                "question": question,
                "choices": choices,
            },
        )
        return task_id

    async def post_approval(
        self,
        space_id: str,
        *,
        task_id: str,
        request_id: str,
        summary: str,
        detail: str,
        thread_id: str | None = None,
    ) -> str | None:
        await self._emit(
            space_id,
            {
                "type": "question",
                "id": task_id,
                "requestId": request_id,
                "question": f"{summary}\n{detail}".strip(),
                "choices": ["Approve", "Deny"],
            },
        )
        return request_id

    async def post_artifact(
        self,
        space_id: str,
        *,
        task_id: str,
        filename: str,
        url: str,
        caption: str,
        is_image: bool,
        local_path: str | None = None,
        thread_id: str | None = None,
    ) -> None:
        await self._emit(
            space_id,
            {
                "type": "artifact",
                "taskId": task_id,
                "filename": filename,
                "url": url,
                "caption": caption,
                "isImage": is_image,
            },
        )

    async def post_result(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        summary: str,
        artifact_urls: list[str],
        thread_id: str | None = None,
        post_to_chat: bool = True,
    ) -> None:
        chat = summary.strip() or title
        if artifact_urls:
            chat = f"{chat}\n{artifact_urls[0]}"
        await self.task_done(
            space_id,
            task_id=task_id,
            status="completed",
            summary=summary or title,
            chat_message=chat,
            post_to_chat=post_to_chat,
        )

    async def send_chat_message(self, space_id: str, message: str) -> None:
        """Ask the leader panel to post *message* verbatim into meeting chat.

        The frame id must be unique per request, not derived from the message
        text: two identical echoes ("post 'on my way'") would otherwise collide
        on one id and the panel's dedupe would drop the second. (Text hashes are
        also per-process-random under PYTHONHASHSEED, which broke ack matching.)
        """
        self._chat_seq += 1
        await self._emit(
            space_id,
            {"type": "chat", "id": f"chat-{self._chat_seq}", "message": message},
        )

    async def create_thread(self, space_id: str, root_message_id: str) -> str | None:
        return None

    async def close(self) -> None:
        return None


async def _noop() -> None:  # pragma: no cover - kept for symmetry in tests
    await asyncio.sleep(0)
