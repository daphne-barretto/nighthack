"""The HTTP surface: Zoom webhooks, the panel WebSocket, and artifact serving.

One aiohttp app behind one tunnel serves all three, because Zoom needs a single public
HTTPS origin for the Marketplace app anyway.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from aiohttp import WSMsgType, web

from ..ingest.rtms_ingest import RtmsIngest
from ..ingest.teamchat_ingest import TeamChatIngest
from ..orchestrator import Orchestrator
from ..settings import Settings
from ..surfaces.panel import PanelHub

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def build_app(
    *,
    settings: Settings,
    orchestrator: Orchestrator,
    hub: PanelHub,
    rtms: RtmsIngest | None = None,
    teamchat: TeamChatIngest | None = None,
) -> web.Application:
    app = web.Application()
    app["settings"] = settings
    app["orchestrator"] = orchestrator
    app["hub"] = hub
    app["rtms"] = rtms
    app["teamchat"] = teamchat

    app.router.add_get("/healthz", _healthz)
    app.router.add_post("/webhook/zoom", _zoom_webhook)
    app.router.add_get("/ws/panel", _panel_ws)
    app.router.add_get("/artifacts/{task_id}/{filename}", _artifact)
    app.router.add_get("/", _index)
    if STATIC_DIR.is_dir():
        app.router.add_static("/static/", STATIC_DIR, name="static")
    return app


async def _healthz(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def _index(request: web.Request) -> web.StreamResponse:
    index = STATIC_DIR / "index.html"
    if not index.is_file():
        return web.Response(text="panel not built", status=404)
    return web.FileResponse(index)


async def _zoom_webhook(request: web.Request) -> web.Response:
    body = await request.read()
    payload = _safe_json(body)
    if payload is None:
        return web.json_response({"error": "invalid json"}, status=400)

    event = str(payload.get("event", ""))

    # Zoom's endpoint validation handshake, required before it will deliver anything.
    if event == "endpoint.url_validation":
        return _url_validation(payload, request.app["settings"])

    rtms: RtmsIngest | None = request.app["rtms"]
    teamchat: TeamChatIngest | None = request.app["teamchat"]

    verifier = rtms or teamchat
    if verifier is not None:
        timestamp = request.headers.get("x-zm-request-timestamp", "")
        signature = request.headers.get("x-zm-signature", "")
        if not verifier.verify_signature(body, timestamp, signature):
            log.warning("rejected zoom webhook with bad signature: %s", event)
            return web.json_response({"error": "bad signature"}, status=401)

    try:
        if "rtms" in event and rtms is not None:
            rtms.handle_webhook(payload)
        elif event.startswith("chat_message") and teamchat is not None:
            teamchat.handle_webhook(payload)
        elif event.startswith("bot_notification") or event.startswith("interactive_message"):
            await _handle_card_action(request.app["orchestrator"], payload)
        else:
            log.debug("ignoring zoom event %s", event)
    except Exception:
        log.exception("error handling zoom event %s", event)

    # Always 200 — Zoom disables endpoints that return errors repeatedly.
    return web.json_response({"ok": True})


def _url_validation(payload: dict, settings: Settings) -> web.Response:
    import hashlib
    import hmac

    token = str(payload.get("payload", {}).get("plainToken", ""))
    secret = settings.zm_rtms_webhook_secret.encode()
    encrypted = hmac.new(secret, token.encode(), hashlib.sha256).hexdigest()
    return web.json_response({"plainToken": token, "encryptedToken": encrypted})


async def _handle_card_action(orchestrator: Orchestrator, payload: dict) -> None:
    """Team Chat card buttons encode their intent as `action:id`."""
    obj = payload.get("payload", {})
    raw = str(obj.get("actionItem", {}).get("value") or obj.get("value") or "")
    if ":" not in raw:
        return
    action, _, target = raw.partition(":")
    space_id = str(obj.get("toJid") or obj.get("channelName") or "")
    await orchestrator.handle_panel_action(
        space_id, {"action": action, "taskId": target, "requestId": target}
    )


async def _panel_ws(request: web.Request) -> web.WebSocketResponse:
    space_id = request.query.get("space", "dev-space")
    hub: PanelHub = request.app["hub"]

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    await hub.register(space_id, ws)
    log.info("panel connected for space %s", space_id)

    try:
        async for msg in ws:
            if msg.type is not WSMsgType.TEXT:
                continue
            data = _safe_json(msg.data)
            if isinstance(data, dict):
                await hub.handle_client_message(space_id, data)
    finally:
        hub.unregister(space_id, ws)
        log.info("panel disconnected for space %s", space_id)
    return ws


async def _artifact(request: web.Request) -> web.StreamResponse:
    settings: Settings = request.app["settings"]
    task_id = request.match_info["task_id"]
    filename = request.match_info["filename"]

    root = Path(settings.workspace_root).resolve()
    # Both values come off a public URL, so resolve and re-check containment rather
    # than trusting them. Workspaces live at <root>/<space_id>/<task_id>/.
    safe_task = Path(task_id).name
    safe_name = Path(filename).name
    for task_dir in root.glob(f"*/{safe_task}"):
        for path in task_dir.rglob(safe_name):
            try:
                path.resolve().relative_to(root)
            except ValueError:
                continue
            if path.is_file():
                return web.FileResponse(path)
    raise web.HTTPNotFound()


def _safe_json(raw: bytes | str) -> dict | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None
