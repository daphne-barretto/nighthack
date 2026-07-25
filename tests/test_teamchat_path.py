"""Path B: a typed request in Zoom meeting chat drives the whole loop.

This is the MVP transport — Team Chat needs only a Server-to-Server OAuth app and a
chatbot, with no RTMS developer credits and no account-admin enablement. These tests
drive the *real* aiohttp app with *real* Zoom webhook payloads and signatures, so
everything except Zoom itself is exercised.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from atrium.bus import EventBus
from atrium.ingest.teamchat_ingest import TeamChatIngest
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.panel import PanelHub
from atrium.web.server import build_app
from test_end_to_end import RecordingSurface

SECRET = "test-webhook-secret"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        ATRIUM_DB_PATH=str(tmp_path / "atrium.db"),
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ZM_RTMS_WEBHOOK_SECRET=SECRET,
        ZOOM_BOT_JID="bot@xmpp.zoom.us",
        ATRIUM_PUBLIC_URL="http://localhost:8080",
    )


def _signed(body: dict) -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    ts = "1700000000"
    digest = hmac.new(
        SECRET.encode(), f"v0:{ts}:{raw.decode()}".encode(), hashlib.sha256
    ).hexdigest()
    return raw, {"x-zm-request-timestamp": ts, "x-zm-signature": f"v0={digest}"}


def _chat_message(text: str, sender: str = "dana@example.com") -> dict:
    return {
        "event": "chat_message.sent",
        "payload": {
            "object": {
                "message": text,
                "sender": sender,
                "sender_display_name": "Dana",
                "channel_id": "channel-abc",
            }
        },
    }


async def _client(settings: Settings):
    bus = EventBus(asyncio.get_running_loop())
    store = Store(settings.db_path)
    await store.connect()
    surface = RecordingSurface()
    hub = PanelHub()
    orch = Orchestrator(bus, store, surface, settings=settings)
    teamchat = TeamChatIngest(bus, settings)
    app = build_app(
        settings=settings, orchestrator=orch, hub=hub, rtms=None, teamchat=teamchat
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, bus, store, orch


async def test_url_validation_handshake(settings: Settings):
    """Zoom will not deliver anything until this handshake succeeds."""
    client, _bus, store, orch = await _client(settings)

    body = {"event": "endpoint.url_validation", "payload": {"plainToken": "abc123"}}
    raw, headers = _signed(body)
    resp = await client.post("/webhook/zoom", data=raw, headers=headers)

    assert resp.status == 200
    data = await resp.json()
    assert data["plainToken"] == "abc123"
    expected = hmac.new(SECRET.encode(), b"abc123", hashlib.sha256).hexdigest()
    assert data["encryptedToken"] == expected

    await client.close()
    await orch.stop()
    await store.close()


async def test_a_typed_request_becomes_a_conversation_event(settings: Settings):
    """The core of Path B: chat webhook in, ConversationEvent on the bus."""
    client, bus, store, orch = await _client(settings)
    queue = bus.subscribe()

    raw, headers = _signed(_chat_message("Could you plot the Q3 results by cohort?"))
    resp = await client.post("/webhook/zoom", data=raw, headers=headers)
    assert resp.status == 200

    event = await asyncio.wait_for(queue.get(), timeout=2)
    assert event.text == "Could you plot the Q3 results by cohort?"
    assert event.speaker == "Dana"
    assert event.space_id == "channel-abc"

    await client.close()
    await orch.stop()
    await store.close()


async def test_the_bot_does_not_react_to_itself(settings: Settings):
    """Without this the agent's own posts would retrigger detection forever."""
    client, bus, store, orch = await _client(settings)
    queue = bus.subscribe()

    raw, headers = _signed(_chat_message("Working on it", sender="bot@xmpp.zoom.us"))
    resp = await client.post("/webhook/zoom", data=raw, headers=headers)
    assert resp.status == 200

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.5)

    await client.close()
    await orch.stop()
    await store.close()


async def test_a_forged_signature_is_rejected(settings: Settings):
    """The webhook endpoint is public, so an unsigned caller must not inject events."""
    client, bus, store, orch = await _client(settings)
    queue = bus.subscribe()

    raw = json.dumps(_chat_message("do something dangerous")).encode()
    resp = await client.post(
        "/webhook/zoom",
        data=raw,
        headers={"x-zm-request-timestamp": "1700000000", "x-zm-signature": "v0=deadbeef"},
    )

    assert resp.status == 401
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.5)

    await client.close()
    await orch.stop()
    await store.close()


async def test_malformed_payloads_do_not_break_the_endpoint(settings: Settings):
    """Zoom disables endpoints that error, so odd payloads must still return 200."""
    client, _bus, store, orch = await _client(settings)

    for body in (
        {"event": "chat_message.sent", "payload": {}},
        {"event": "chat_message.sent", "payload": {"object": {"message": ""}}},
        {"event": "some.unknown.event", "payload": {"object": {}}},
    ):
        raw, headers = _signed(body)
        resp = await client.post("/webhook/zoom", data=raw, headers=headers)
        assert resp.status == 200, body

    await client.close()
    await orch.stop()
    await store.close()
