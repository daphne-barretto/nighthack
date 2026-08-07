from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx

from atrium.settings import Settings, get_settings
from atrium.surfaces.base import Surface

log = logging.getLogger(__name__)

_TOKEN_URL = "https://zoom.us/oauth/token"
_CHAT_URL = "https://api.zoom.us/v2/im/chat/messages"


class TeamChatSurface(Surface):
    """Zoom Team Chat surface backed by the Zoom chatbot / server-to-server OAuth API."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        # Prevents concurrent callers from stampeding the token endpoint.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_jid(self, space_id: str) -> str:
        """Return the Zoom JID to send to.

        If space_id already looks like a JID (contains '@'), use it directly.
        Otherwise fall back to the configured default channel.
        """
        if "@" in space_id:
            return space_id
        return self._settings.zoom_default_channel_jid

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10.0)
        return self._client

    async def _get_token(self) -> str | None:
        async with self._lock:
            if self._token and time.time() < self._token_expires_at - 60:
                return self._token
            s = self._settings
            try:
                # The Chatbot API uses `client_credentials`, NOT the
                # Server-to-Server `account_credentials` grant. A Server-to-Server
                # app cannot enable the Team Chat chatbot feature at all, so it
                # can never hold `imchat:bot` and every send fails with 7010.
                # This must be a *General* app with Chat enabled.
                resp = await self._get_client().post(
                    _TOKEN_URL,
                    params={"grant_type": "client_credentials"},
                    auth=(s.zoom_client_id, s.zoom_client_secret),
                )
                resp.raise_for_status()
                data = resp.json()
                self._token = data["access_token"]
                self._token_expires_at = time.time() + data["expires_in"]
                return self._token
            except Exception:
                log.exception("TeamChatSurface: failed to fetch Zoom OAuth token")
                return None

    async def _send(
        self,
        to_jid: str,
        content: dict[str, Any],
        thread_id: str | None = None,
    ) -> str | None:
        token = await self._get_token()
        if token is None:
            return None
        s = self._settings
        body: dict[str, Any] = {
            "robot_jid": s.zoom_bot_jid,
            "to_jid": to_jid,
            "account_id": s.zoom_account_id,
            "content": content,
        }
        # `user_jid` is required on POST; without it Zoom returns a 500.
        if s.zoom_default_channel_jid:
            body.setdefault("user_jid", s.zoom_default_channel_jid)
        # The chatbot threading field is `reply_to`. `reply_main_message_id`
        # belongs to the separate user-level Send Chat Message API, so every
        # threaded reply was silently posting unthreaded.
        if thread_id is not None:
            body["reply_to"] = thread_id
        try:
            resp = await self._get_client().post(
                _CHAT_URL,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            return resp.json().get("message_id")
        except Exception:
            log.exception("TeamChatSurface: _send failed to jid=%s", to_jid)
            return None

    async def _edit(
        self,
        message_id: str,
        to_jid: str,
        content: dict[str, Any],
    ) -> None:
        """Edit an existing chatbot message in-place (best-effort; never raises)."""
        token = await self._get_token()
        if token is None:
            return
        s = self._settings
        # PUT does not accept `to_jid` — it is addressed by message id alone.
        body: dict[str, Any] = {
            "robot_jid": s.zoom_bot_jid,
            "account_id": s.zoom_account_id,
            "content": content,
        }
        try:
            resp = await self._get_client().put(
                f"{_CHAT_URL}/{message_id}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
        except Exception:
            log.debug(
                "TeamChatSurface: _edit failed for message_id=%s (non-fatal)", message_id
            )

    # ------------------------------------------------------------------
    # Surface interface
    # ------------------------------------------------------------------

    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None:
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_text: team_chat disabled, skipping")
            return None
        to_jid = self._resolve_jid(space_id)
        content: dict[str, Any] = {"body": [{"type": "message", "text": text}]}
        try:
            return await self._send(to_jid, content, thread_id)
        except Exception:
            log.exception("TeamChatSurface.post_text failed")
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
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_proposal: team_chat disabled, skipping")
            return None
        to_jid = self._resolve_jid(space_id)
        body_items: list[dict[str, Any]] = [{"type": "message", "text": brief}]
        if evidence:
            body_items.append({
                "type": "fields",
                "items": [{"key": f"Quote {i + 1}", "value": q} for i, q in enumerate(evidence)],
            })
        body_items.append({
            "type": "message",
            "text": f"Auto-starts in {seconds}s — cancel or edit below.",
        })
        body_items.append({
            "type": "actions",
            "items": [
                {"text": "Cancel", "value": f"cancel:{task_id}", "style": "Danger"},
                {"text": "Edit brief", "value": f"edit:{task_id}"},
            ],
        })
        content: dict[str, Any] = {
            "head": {"text": f"🔔 Proposed: {title}"},
            "body": body_items,
        }
        try:
            return await self._send(to_jid, content)
        except Exception:
            log.exception("TeamChatSurface.post_proposal failed")
            return None

    async def update_proposal_countdown(
        self,
        space_id: str,
        message_id: str,
        *,
        task_id: str,
        title: str,
        seconds_left: int,
    ) -> None:
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.update_proposal_countdown: team_chat disabled, skipping")
            return
        to_jid = self._resolve_jid(space_id)
        content: dict[str, Any] = {
            "head": {"text": f"🔔 Proposed: {title}"},
            "body": [
                {
                    "type": "message",
                    "text": f"Auto-starts in {seconds_left}s — cancel or edit below.",
                },
                {
                    "type": "actions",
                    "items": [
                        {"text": "Cancel", "value": f"cancel:{task_id}", "style": "Danger"},
                        {"text": "Edit brief", "value": f"edit:{task_id}"},
                    ],
                },
            ],
        }
        # Failure to update the countdown is non-fatal — do NOT post a new message.
        try:
            await self._edit(message_id, to_jid, content)
        except Exception:
            log.debug(
                "TeamChatSurface.update_proposal_countdown: edit failed silently for %s",
                message_id,
            )

    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
    ) -> str | None:
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_question: team_chat disabled, skipping")
            return None
        to_jid = self._resolve_jid(space_id)
        actions = [
            {"text": c, "value": f"choice:{task_id}:{i}:{c}"} for i, c in enumerate(choices)
        ]
        content: dict[str, Any] = {
            "head": {"text": "❓ Agent question"},
            "body": [
                {"type": "message", "text": question},
                {"type": "actions", "items": actions},
            ],
        }
        try:
            return await self._send(to_jid, content, thread_id)
        except Exception:
            log.exception("TeamChatSurface.post_question failed")
            return None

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
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_approval: team_chat disabled, skipping")
            return None
        to_jid = self._resolve_jid(space_id)
        content: dict[str, Any] = {
            "head": {"text": "⚠️ Approval required"},
            "body": [
                {"type": "message", "text": summary},
                {"type": "message", "text": detail},
                {
                    "type": "actions",
                    "items": [
                        {"text": "Approve", "value": f"approve:{request_id}"},
                        {"text": "Deny", "value": f"deny:{request_id}", "style": "Danger"},
                    ],
                },
            ],
        }
        try:
            return await self._send(to_jid, content, thread_id)
        except Exception:
            log.exception("TeamChatSurface.post_approval failed")
            return None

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
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_artifact: team_chat disabled, skipping")
            return
        to_jid = self._resolve_jid(space_id)

        if local_path is not None:
            try:
                size = os.path.getsize(local_path)
                if size > self._settings.max_artifact_bytes:
                    fallback = (
                        f"Artifact too large to attach: {filename}"
                        f" ({size:,} bytes, limit {self._settings.max_artifact_bytes:,})"
                        f" — available at {local_path}"
                    )
                    content: dict[str, Any] = {
                        "body": [{"type": "message", "text": fallback}]
                    }
                    try:
                        await self._send(to_jid, content, thread_id)
                    except Exception:
                        log.exception("TeamChatSurface.post_artifact fallback text failed")
                    return
            except OSError:
                pass  # File may not exist on this host; proceed to normal delivery

        if is_image:
            content = {
                "body": [
                    {
                        "type": "attachments",
                        "resource_url": url,
                        "img_url": url,
                        "information": {
                            "title": {"text": filename},
                            "description": {"text": caption},
                        },
                    }
                ]
            }
        else:
            text = f"{caption}\n{url}" if caption else url
            content = {"body": [{"type": "message", "text": text}]}

        try:
            await self._send(to_jid, content, thread_id)
        except Exception:
            log.exception("TeamChatSurface.post_artifact failed")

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
        if not self._settings.team_chat_enabled:
            log.debug("TeamChatSurface.post_result: team_chat disabled, skipping")
            return
        to_jid = self._resolve_jid(space_id)
        body_items: list[dict[str, Any]] = [{"type": "message", "text": summary}]
        for u in artifact_urls:
            body_items.append({"type": "message", "text": u})
        content: dict[str, Any] = {
            "head": {"text": f"✅ Done: {title}"},
            "body": body_items,
        }
        try:
            await self._send(to_jid, content, thread_id)
        except Exception:
            log.exception("TeamChatSurface.post_result failed")

    async def create_thread(self, space_id: str, root_message_id: str) -> str | None:
        # Zoom chatbot threads are addressed by the parent message id — no separate API call needed.
        return root_message_id

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                log.debug("TeamChatSurface.close: error closing httpx client")
            self._client = None
