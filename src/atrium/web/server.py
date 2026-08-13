"""The HTTP surface: Zoom webhooks, the panel WebSocket, and artifact serving.

One aiohttp app behind one tunnel serves all of it, because a Zoom Marketplace
app needs a single public HTTPS origin anyway.

Note that this origin is genuinely public — Zoom must reach it, and artifact URLs
get posted into meeting chat, so the hostname is not a secret. Everything served
here is written on that assumption.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from pathlib import Path

from aiohttp import WSMsgType, web

from ..ingest.rtms_ingest import RtmsIngest
from ..ingest.teamchat_ingest import TeamChatIngest
from ..orchestrator import Orchestrator
from ..settings import Settings
from ..store import Store
from ..surfaces.panel import PanelHub

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Zoom validates that HTML responses carry these four headers. It checks for
# *presence*, not values, and specifies no required CSP directives — so the
# policy below is chosen for what the panel actually needs.
#
# Deliberately absent: X-Frame-Options / frame-ancestors. The Zoom PWA frames
# the app and its docs say to remove exactly those; adding them breaks the web
# client for no gain.
_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' https://appssdk.zoom.us; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https: wss: ws:; "
        "font-src 'self' data:; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}


@web.middleware
async def _security_headers(request: web.Request, handler):
    response = await handler(request)
    for key, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


def build_app(
    *,
    settings: Settings,
    orchestrator: Orchestrator,
    hub: PanelHub,
    rtms: RtmsIngest | None = None,
    teamchat: TeamChatIngest | None = None,
    store: Store | None = None,
) -> web.Application:
    app = web.Application(middlewares=[_security_headers])
    app["settings"] = settings
    app["orchestrator"] = orchestrator
    app["hub"] = hub
    app["rtms"] = rtms
    app["teamchat"] = teamchat
    app["store"] = store

    app.router.add_get("/healthz", _healthz)
    app.router.add_post("/webhook/zoom", _zoom_webhook)
    # Zoom requires an OAuth redirect URL as a mandatory Marketplace field, and
    # the install flow dead-ends without something answering it.
    app.router.add_get("/oauth/redirect", _oauth_redirect)
    app.router.add_get("/ws/panel", _panel_ws)
    app.router.add_get("/artifacts/{task_id}/{filename}", _artifact)
    app.router.add_get("/", _index)
    if STATIC_DIR.is_dir():
        app.router.add_static("/static/", STATIC_DIR, name="static")
        # The panel HTML uses root-relative asset paths.
        app.router.add_get("/styles.css", _static_file("styles.css", "text/css"))
        app.router.add_get("/app.js", _static_file("app.js", "application/javascript"))
    return app


# The panel's assets must never be cached. Zoom's embedded webview held a stale
# app.js across a deployed fix once, which meant a repaired panel kept failing
# with last week's bug — the exact "the fix is out but the client runs old code"
# failure that is indistinguishable from the fix not working.
_NO_CACHE = "no-store, must-revalidate"


def _static_file(name: str, content_type: str):
    async def _serve(_request: web.Request) -> web.StreamResponse:
        path = STATIC_DIR / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            path, headers={"Content-Type": content_type, "Cache-Control": _NO_CACHE}
        )

    return _serve


async def _healthz(request: web.Request) -> web.Response:
    """Answers "is any of this actually working?" — the question that matters live."""
    orch: Orchestrator = request.app["orchestrator"]
    hub: PanelHub = request.app["hub"]
    settings: Settings = request.app["settings"]
    return web.json_response(
        {
            "ok": True,
            "public_url": settings.public_url,
            "backend": await orch.backend_health(),
            "rtms": {
                "configured": settings.rtms_enabled,
                # Read from the ingest itself — a counter nothing updates is a
                # health endpoint that lies.
                "streams": (
                    request.app["rtms"].stream_count()
                    if request.app.get("rtms") is not None
                    else 0
                ),
            },
            "team_chat_configured": settings.team_chat_enabled,
            "panels": {
                space: hub.panel_count(space) for space in list(hub._sockets)  # noqa: SLF001
            },
            "spaces": orch.space_report(),
        }
    )


async def _index(request: web.Request) -> web.StreamResponse:
    index = STATIC_DIR / "index.html"
    if not index.is_file():
        return web.Response(text="panel not built", status=404)
    return web.FileResponse(
        index,
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": _NO_CACHE,
        },
    )


async def _oauth_redirect(request: web.Request) -> web.Response:
    """Terminate Zoom's install redirect.

    Atrium reads meetings over RTMS and writes through the panel, so it never
    needs a user access token. This endpoint exists purely because Zoom requires
    a redirect URL to complete installation.
    """
    if error := request.query.get("error"):
        log.warning("zoom oauth redirect reported an error: %s", error)
        return web.Response(
            text=f"Zoom reported: {error}. You can close this tab.",
            content_type="text/plain",
            status=400,
        )
    log.info("zoom app installed (oauth redirect received)")
    return web.Response(
        text="Atrium is installed. Open it from the Apps panel in a meeting.",
        content_type="text/plain",
    )


# ── Webhooks ─────────────────────────────────────────────────────────────────


async def _zoom_webhook(request: web.Request) -> web.Response:
    body = await request.read()
    payload = _safe_json(body)
    if payload is None:
        return web.json_response({"error": "invalid json"}, status=400)

    event = str(payload.get("event", ""))
    settings: Settings = request.app["settings"]
    timestamp = request.headers.get("x-zm-request-timestamp", "")
    signature = request.headers.get("x-zm-signature", "")

    if event == "endpoint.url_validation":
        # Answer with the secret of the app that actually sent this. Zoom sends
        # the same handshake for every app it fronts, so a fixed choice fails
        # validation for the second app in a two-app (RTMS + chatbot) setup.
        return _url_validation(payload, settings, body, timestamp, signature)

    if not _verify(settings, body, timestamp, signature):
        log.warning("rejected zoom webhook with bad signature: %s", event)
        return web.json_response({"error": "bad signature"}, status=401)

    rtms: RtmsIngest | None = request.app["rtms"]
    teamchat: TeamChatIngest | None = request.app["teamchat"]
    orchestrator: Orchestrator = request.app["orchestrator"]

    try:
        if "rtms" in event and rtms is not None:
            rtms.handle_webhook(payload)
        elif event.startswith(("chat_message", "team_chat")) and teamchat is not None:
            teamchat.handle_webhook(payload)
        elif event == "meeting.chat_message_sent" and teamchat is not None:
            teamchat.handle_meeting_chat(payload)
        elif event.startswith(("bot_notification", "interactive_message")):
            await _handle_card_action(orchestrator, payload)
        else:
            log.debug("ignoring zoom event %s", event)
    except Exception:
        log.exception("error handling zoom event %s", event)

    # Always 200 — Zoom disables endpoints that repeatedly return errors.
    return web.json_response({"ok": True})


def _verify(settings: Settings, body: bytes, timestamp: str, signature: str) -> bool:
    """Accept a signature from any configured Zoom app.

    A full deployment needs two Marketplace apps (the Zoom App carrying RTMS, and
    a chatbot for Team Chat) and Zoom issues a separate Secret Token per app. A
    single-secret check silently 401s everything from the second one — including
    its url_validation handshake, so the subscription can never even be enabled.
    """
    secrets = [s for s in (settings.zm_rtms_webhook_secret, settings.teamchat_webhook_secret) if s]
    if not secrets:
        log.warning("no webhook secret configured — accepting unsigned webhook (dev mode)")
        return True
    message = b"v0:" + timestamp.encode() + b":" + body
    for secret in secrets:
        expected = "v0=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature):
            return True
    return False


def _url_validation(
    payload: dict, settings: Settings, body: bytes, timestamp: str, signature: str
) -> web.Response:
    """Answer Zoom's handshake with the secret of the app that sent it.

    Zoom signs the handshake with the app's own Secret Token, so the app can be
    identified by which secret reproduces ``x-zm-signature``. Answering with the
    wrong app's secret makes Zoom reject the endpoint — which is exactly how the
    chatbot app in a two-app deployment could never be validated when this always
    used the RTMS secret.
    """
    token = str(payload.get("payload", {}).get("plainToken", ""))
    secrets = [
        s
        for s in (settings.zm_rtms_webhook_secret, settings.teamchat_webhook_secret)
        if s
    ]

    chosen = secrets[0] if secrets else ""
    if signature and len(secrets) > 1:
        message = b"v0:" + timestamp.encode() + b":" + body
        for secret in secrets:
            expected = "v0=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, signature):
                chosen = secret
                break

    encrypted = hmac.new(chosen.encode(), token.encode(), hashlib.sha256).hexdigest()
    return web.json_response({"plainToken": token, "encryptedToken": encrypted})


async def _handle_card_action(orchestrator: Orchestrator, payload: dict) -> None:
    """Team Chat card buttons encode intent as ``action:id``.

    Chatbot events put their fields directly under ``payload`` in camelCase —
    there is no ``payload.object`` wrapper, unlike every other Zoom event family.
    """
    obj = payload.get("payload", {})
    raw = str(obj.get("actionItem", {}).get("value") or obj.get("value") or "")
    if ":" not in raw:
        return
    action, _, target = raw.partition(":")
    space_id = str(obj.get("toJid") or obj.get("channelName") or "")
    await orchestrator.handle_panel_action(
        space_id, {"action": action, "id": target, "requestId": target}
    )


# ── Panel WebSocket ──────────────────────────────────────────────────────────


async def _panel_ws(request: web.Request) -> web.WebSocketResponse:
    space_id = request.query.get("space", "dev-space")
    hub: PanelHub = request.app["hub"]
    orchestrator: Orchestrator = request.app["orchestrator"]

    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    await hub.register(space_id, ws)
    log.info("panel connected for space %s (%d total)", space_id, hub.panel_count(space_id))

    try:
        await orchestrator.on_panel_connected(space_id)
        async for msg in ws:
            if msg.type is not WSMsgType.TEXT:
                continue
            data = _safe_json(msg.data)
            if isinstance(data, dict):
                await hub.handle_client_message(space_id, data)
    finally:
        await hub.unregister(space_id, ws)
        log.info("panel disconnected for space %s", space_id)
    return ws


# ── Artifacts ────────────────────────────────────────────────────────────────


async def _artifact(request: web.Request) -> web.StreamResponse:
    """Serve a file a task produced.

    Resolved through the task record rather than by searching the filesystem.
    The previous implementation globbed for the task id, and since ``rglob``
    interprets ``*``, ``?`` and ``[...]``, a request for ``/artifacts/*/x.png``
    matched any task — turning the unguessable task id, the only access control
    on a public endpoint, into no access control at all.
    """
    settings: Settings = request.app["settings"]
    store: Store | None = request.app.get("store")

    task_id = Path(request.match_info["task_id"]).name
    filename = Path(request.match_info["filename"]).name
    if not task_id or not filename or task_id.startswith("."):
        raise web.HTTPNotFound()

    root = Path(settings.workspace_root).resolve()
    workspace: Path | None = None

    if store is not None:
        task = await store.get_task(task_id)
        if task is not None and task.workspace:
            workspace = Path(task.workspace)

    # Fall back to the conventional layout for records predating the workspace
    # column, but only via an exact directory name — never a pattern match.
    if workspace is None:
        for candidate in root.iterdir() if root.is_dir() else []:
            probe = candidate / task_id
            if probe.is_dir():
                workspace = probe
                break

    if workspace is None:
        raise web.HTTPNotFound()

    path = workspace / filename
    try:
        resolved = path.resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        raise web.HTTPNotFound() from None
    if not resolved.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(resolved)


def _safe_json(raw: bytes | str) -> dict | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None
