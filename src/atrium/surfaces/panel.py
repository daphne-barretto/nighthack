"""WebSocket hub + PanelSurface for the Zoom App in-meeting panel.

The panel is the ONLY way to post live into a running Zoom meeting.
Zoom's REST API cannot write to in-meeting chat — only a Zoom App panel
running inside the Zoom desktop client can call ``zoomSdk.sendMessageToChat``.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .base import Surface

log = logging.getLogger(__name__)

REPLAY_BUFFER_SIZE = 50

type ActionCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class PanelHub:
    """Manages connected panel WebSockets keyed by *space_id*.

    A single meeting can have multiple participants with the panel open;
    every message is broadcast to all of them.

    A bounded replay buffer (last ``REPLAY_BUFFER_SIZE`` messages per space)
    lets a panel that connects mid-meeting immediately catch up rather than
    showing an empty screen.
    """

    def __init__(self) -> None:
        self._sockets: dict[str, set[Any]] = {}
        self._replay: dict[str, collections.deque[dict[str, Any]]] = {}
        self._pending: dict[str, asyncio.Future[Any]] = {}
        # Wire these up from the orchestrator to stay decoupled here.
        self.on_action: ActionCallback | None = None
        self.on_reply: ActionCallback | None = None

    # ── Registration ─────────────────────────────────────────────────────────

    async def register(self, space_id: str, ws: Any) -> None:
        """Add *ws* to *space_id* and immediately replay buffered messages."""
        self._sockets.setdefault(space_id, set()).add(ws)
        await self._replay_to(space_id, ws)

    def unregister(self, space_id: str, ws: Any) -> None:
        """Remove *ws* from *space_id*; clean up empty sets."""
        sockets = self._sockets.get(space_id)
        if sockets:
            sockets.discard(ws)
            if not sockets:
                del self._sockets[space_id]

    async def _replay_to(self, space_id: str, ws: Any) -> None:
        buf = self._replay.get(space_id)
        if not buf:
            return
        for msg in list(buf):
            try:
                await ws.send_str(json.dumps(msg))
            except Exception:
                log.debug("replay failed to %r – removing", ws)
                self.unregister(space_id, ws)
                return

    # ── Broadcast ────────────────────────────────────────────────────────────

    async def broadcast(self, space_id: str, message: dict[str, Any]) -> None:
        """JSON-send *message* to every socket for *space_id*.

        Failed sockets are unregistered and do not interrupt delivery to the
        remaining healthy sockets.  Never raises.
        """
        buf = self._replay.setdefault(space_id, collections.deque(maxlen=REPLAY_BUFFER_SIZE))
        buf.append(message)

        payload = json.dumps(message)
        failed: list[Any] = []
        for ws in list(self._sockets.get(space_id, set())):
            try:
                await ws.send_str(payload)
            except Exception:
                log.debug("broadcast send failed to %r – will unregister", ws)
                failed.append(ws)
        for ws in failed:
            self.unregister(space_id, ws)

    # ── Pending-action futures ────────────────────────────────────────────────

    def expect(self, request_id: str) -> asyncio.Future[Any]:
        """Return a Future that resolves when the panel sends a decision."""
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = fut
        return fut

    def resolve(self, request_id: str, value: Any) -> bool:
        """Set the result on a pending Future.  Returns True if it was found."""
        fut = self._pending.get(request_id)
        if fut is None or fut.done():
            return False
        fut.set_result(value)
        return True

    async def wait_for(self, request_id: str, timeout: float) -> Any | None:
        """Await a panel decision up to *timeout* seconds; None on timeout.

        Uses :func:`asyncio.shield` so the underlying Future is never
        cancelled if the timeout fires — another caller could still resolve it.
        Cleans up ``_pending`` in the finally block regardless of outcome.
        """
        if request_id not in self._pending:
            self._pending[request_id] = asyncio.get_running_loop().create_future()
        fut = self._pending[request_id]
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except TimeoutError:
            return None
        finally:
            self._pending.pop(request_id, None)

    # ── Inbound message handling ──────────────────────────────────────────────

    async def handle_client_message(self, space_id: str, data: dict[str, Any]) -> None:
        """Dispatch a message received from a panel WebSocket client."""
        msg_type = data.get("type")

        if msg_type == "hello":
            log.info(
                "panel hello space=%s uuid=%s user=%s",
                space_id,
                data.get("meetingUuid"),
                data.get("userName"),
            )

        elif msg_type == "action":
            action = data.get("action")
            request_id = data.get("requestId")
            task_id = data.get("taskId")
            value = data.get("value", action)

            if request_id:
                self.resolve(
                    request_id,
                    {"action": action, "value": value, "taskId": task_id},
                )

            if self.on_action:
                try:
                    await self.on_action(space_id, data)
                except Exception:
                    log.exception("on_action callback raised")

        elif msg_type == "reply":
            if self.on_reply:
                try:
                    await self.on_reply(space_id, data)
                except Exception:
                    log.exception("on_reply callback raised")

        elif msg_type == "chat_sent":
            log.debug("panel chat confirmed space=%s task=%s", space_id, data.get("taskId"))

        else:
            log.debug("unknown panel msg type=%r space=%s", msg_type, space_id)


class PanelSurface(Surface):
    """Surface implementation that delivers typed JSON to the Zoom App panel.

    Every method must never raise — exceptions are logged and swallowed so
    a broken panel cannot crash the orchestrator.
    """

    def __init__(self, hub: PanelHub) -> None:
        self._hub = hub

    # ── Surface interface ─────────────────────────────────────────────────────

    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None:
        try:
            await self._hub.broadcast(space_id, {"type": "log", "text": text})
        except Exception:
            log.exception("PanelSurface.post_text failed")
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
        try:
            await self._hub.broadcast(
                space_id,
                {
                    "type": "proposal",
                    "taskId": task_id,
                    "title": title,
                    "brief": brief,
                    "evidence": evidence,
                    "seconds": seconds,
                },
            )
        except Exception:
            log.exception("PanelSurface.post_proposal failed")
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
        try:
            await self._hub.broadcast(
                space_id,
                {"type": "countdown", "taskId": task_id, "secondsLeft": seconds_left},
            )
        except Exception:
            log.exception("PanelSurface.update_proposal_countdown failed")

    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
    ) -> str | None:
        try:
            await self._hub.broadcast(
                space_id,
                {"type": "question", "taskId": task_id, "question": question, "choices": choices},
            )
        except Exception:
            log.exception("PanelSurface.post_question failed")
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
        try:
            await self._hub.broadcast(
                space_id,
                {
                    "type": "approval",
                    "taskId": task_id,
                    "requestId": request_id,
                    "summary": summary,
                    "detail": detail,
                },
            )
        except Exception:
            log.exception("PanelSurface.post_approval failed")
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
        try:
            await self._hub.broadcast(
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
        except Exception:
            log.exception("PanelSurface.post_artifact failed")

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
        # Concise chat message: the summary (what the agent actually produced) plus the
        # first artifact URL. The title already carries a status icon — don't add more.
        # The frontend calls zoomSdk.sendMessageToChat() with this.
        first_url = artifact_urls[0] if artifact_urls else ""
        chat_message = summary.strip() or title
        if first_url:
            chat_message += f"\n{first_url}"

        try:
            await self._hub.broadcast(
                space_id,
                {
                    "type": "result",
                    "taskId": task_id,
                    "title": title,
                    "summary": summary,
                    "artifactUrls": artifact_urls,
                    "postToChat": post_to_chat,
                    "chatMessage": chat_message,
                },
            )
        except Exception:
            log.exception("PanelSurface.post_result failed")

    async def send_chat_message(self, space_id: str, message: str) -> None:
        """Post *message* verbatim into the live meeting chat via the panel."""
        try:
            await self._hub.broadcast(
                space_id,
                {"type": "chat", "message": message},
            )
        except Exception:
            log.exception("PanelSurface.send_chat_message failed")

    async def post_agent_progress(
        self,
        space_id: str,
        *,
        task_id: str,
        tool_name: str,
        detail: str,
    ) -> None:
        """Live tool-activity feed line shown while the agent is running."""
        try:
            await self._hub.broadcast(
                space_id,
                {"type": "progress", "taskId": task_id, "toolName": tool_name, "detail": detail},
            )
        except Exception:
            log.exception("PanelSurface.post_agent_progress failed")

    async def notify_pipeline(
        self,
        space_id: str,
        *,
        phase: str,
        heard_count: int = 0,
        speaker: str = "",
        text: str = "",
        detail: str = "",
        running: int = 0,
    ) -> None:
        """Live verification strip: listening / detecting / running."""
        try:
            await self._hub.broadcast(
                space_id,
                {
                    "type": "pipeline",
                    "phase": phase,
                    "heardCount": heard_count,
                    "speaker": speaker,
                    "text": text,
                    "detail": detail,
                    "running": running,
                },
            )
        except Exception:
            log.exception("PanelSurface.notify_pipeline failed")

    async def create_thread(self, space_id: str, root_message_id: str) -> str | None:
        # The panel has no native thread concept; taskId serves that role.
        return None

    async def close(self) -> None:
        pass
