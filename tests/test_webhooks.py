"""The Zoom webhook endpoint.

Two properties matter operationally and both bit this deployment:

* **Two Marketplace apps, two secrets.** A full setup needs a Zoom App (panel +
  RTMS) and a separate General app for the chatbot, and Zoom issues one Secret
  Token per app. Verifying against a single secret 401s everything from the
  other one — including its ``endpoint.url_validation`` handshake, so that
  subscription can never even be enabled.

* **Always 200.** Zoom disables endpoints that repeatedly return errors, so a
  malformed or unrecognised payload must not produce a 5xx.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from atrium.agent.backends.local import LocalBackend
from atrium.bus import EventBus
from atrium.detect.detector import ActionItemDetector
from atrium.ingest.teamchat_ingest import TeamChatIngest
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.panel import PanelHub, PanelSurface
from atrium.web.server import build_app

RTMS_SECRET = "rtms-secret"  # noqa: S105 - test fixture
CHAT_SECRET = "chatbot-secret"  # noqa: S105 - test fixture


def sign(body: bytes, timestamp: str, secret: str) -> str:
    message = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


async def _no_items(_t: str) -> str:
    return '{"action_items": []}'


@pytest.fixture
async def client(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        ZM_RTMS_WEBHOOK_SECRET=RTMS_SECRET,
        ZOOM_TEAMCHAT_WEBHOOK_SECRET=CHAT_SECRET,
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    bus = EventBus(asyncio.get_running_loop())
    hub = PanelHub()
    orch = Orchestrator(
        bus,
        store,
        PanelSurface(hub),
        LocalBackend(),
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    app = build_app(
        settings=settings,
        orchestrator=orch,
        hub=hub,
        rtms=None,
        teamchat=TeamChatIngest(bus, settings),
        store=store,
    )
    server = TestServer(app)
    test_client = TestClient(server)
    await test_client.start_server()
    test_client.bus = bus  # type: ignore[attr-defined]
    yield test_client
    await test_client.close()
    await orch.stop()
    await store.close()


async def post(client: TestClient, payload: dict, secret: str | None) -> web.Response:
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if secret is not None:
        headers["x-zm-request-timestamp"] = "1700000000"
        headers["x-zm-signature"] = sign(body, "1700000000", secret)
    return await client.post("/webhook/zoom", data=body, headers=headers)


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


async def test_either_apps_secret_is_accepted(client: TestClient):
    payload = {"event": "chat_message.sent", "payload": {"object": {"message": "hi"}}}
    for secret in (RTMS_SECRET, CHAT_SECRET):
        response = await post(client, payload, secret)
        assert response.status == 200, f"secret {secret} was rejected"


async def test_a_forged_signature_is_rejected(client: TestClient):
    response = await post(client, {"event": "chat_message.sent"}, "wrong-secret")
    assert response.status == 401


async def test_an_unsigned_request_is_rejected_when_a_secret_is_configured(
    client: TestClient,
):
    body = json.dumps({"event": "chat_message.sent"}).encode()
    response = await client.post("/webhook/zoom", data=body)
    assert response.status == 401


async def test_url_validation_answers_the_handshake(client: TestClient):
    payload = {"event": "endpoint.url_validation", "payload": {"plainToken": "abc123"}}
    response = await post(client, payload, RTMS_SECRET)
    assert response.status == 200
    data = await response.json()
    assert data["plainToken"] == "abc123"
    expected = hmac.new(RTMS_SECRET.encode(), b"abc123", hashlib.sha256).hexdigest()
    assert data["encryptedToken"] == expected


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


async def test_a_typed_team_chat_message_becomes_a_conversation_event(client: TestClient):
    queue = client.bus.subscribe()  # type: ignore[attr-defined]
    payload = {
        "event": "chat_message.sent",
        "payload": {
            "object": {
                "message": "Atrium, plot 1 2 3",
                "channel_id": "chan-1",
                "contact_email": "dana@example.test",
                "contact_id": "u-dana",
            }
        },
    }
    assert (await post(client, payload, CHAT_SECRET)).status == 200
    event = queue.get_nowait()
    assert event.text == "Atrium, plot 1 2 3"
    assert event.space_id == "chan-1"
    # The documented payload identifies the sender by contact_*, not sender_*.
    assert event.speaker == "dana@example.test"
    assert event.speaker_id == "u-dana"


async def test_in_meeting_chat_is_routed_and_unwrapped(client: TestClient):
    # meeting.chat_message_sent does not start with "chat_message" and nests one
    # level deeper, so it used to be dropped by both routing and parsing.
    queue = client.bus.subscribe()  # type: ignore[attr-defined]
    payload = {
        "event": "meeting.chat_message_sent",
        "payload": {
            "object": {
                "meeting_uuid": "mtg-1",
                "chat_message": {"message_content": "hello there", "sender_name": "Priya"},
            }
        },
    }
    assert (await post(client, payload, RTMS_SECRET)).status == 200
    event = queue.get_nowait()
    assert event.text == "hello there"
    assert event.speaker == "Priya"
    assert event.space_id == "mtg-1"


async def test_the_bot_does_not_react_to_itself(client: TestClient, tmp_path: Path):
    settings = Settings(_env_file=None, ZOOM_BOT_JID="bot@xmpp", ZM_RTMS_WEBHOOK_SECRET=RTMS_SECRET)
    bus = EventBus(asyncio.get_running_loop())
    ingest = TeamChatIngest(bus, settings)
    result = ingest.handle_webhook(
        {"payload": {"object": {"message": "hi", "contact_id": "bot@xmpp", "channel_id": "c"}}}
    )
    assert result is None


async def test_malformed_payloads_never_500(client: TestClient):
    # Zoom disables endpoints that error repeatedly, so this must stay boring.
    body = b"{not json at all"
    response = await client.post("/webhook/zoom", data=body)
    assert response.status == 400

    for payload in ({}, {"event": "chat_message.sent"}, {"event": "totally.unknown"}):
        assert (await post(client, payload, RTMS_SECRET)).status == 200


# ---------------------------------------------------------------------------
# Other routes
# ---------------------------------------------------------------------------


async def test_healthz_reports_what_actually_works(client: TestClient):
    data = await (await client.get("/healthz")).json()
    assert data["ok"] is True
    assert data["backend"]["name"] == "local"
    assert data["backend"]["ok"] is True
    assert "rtms" in data


async def test_the_oauth_redirect_terminates_the_install(client: TestClient):
    # A required Marketplace field; without a handler the install dead-ends.
    response = await client.get("/oauth/redirect?code=abc")
    assert response.status == 200


async def test_artifacts_are_reachable_by_their_own_task_id(client: TestClient, tmp_path: Path):
    from atrium.models import Task

    store: Store = client.app["store"]
    workspace = tmp_path / "ws" / "space" / "task_real"
    workspace.mkdir(parents=True)
    (workspace / "chart.png").write_bytes(b"PNGDATA")
    await store.save_task(
        Task(
            id="task_real",
            space_id="space",
            action_item_id="",
            title="t",
            brief="b",
            workspace=str(workspace),
        )
    )

    response = await client.get("/artifacts/task_real/chart.png")
    assert response.status == 200
    assert await response.read() == b"PNGDATA"


@pytest.mark.parametrize("task_id", ["*", "task_*", "[a-z]*", "?ask_real", "task_fake"])
async def test_artifacts_cannot_be_fetched_without_the_right_task_id(
    client: TestClient, tmp_path: Path, task_id: str
):
    """The task id is the only access control on a public endpoint.

    The previous implementation globbed for it, and since rglob interprets '*',
    '?' and '[...]', `/artifacts/*/chart.png` matched any task — so the secret
    was not a secret at all. The origin is public: Zoom must reach it and
    artifact URLs get posted into meeting chat.
    """
    from atrium.models import Task

    store: Store = client.app["store"]
    workspace = tmp_path / "ws" / "space" / "task_real"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "secret.png").write_bytes(b"CONFIDENTIAL")
    await store.save_task(
        Task(
            id="task_real",
            space_id="space",
            action_item_id="",
            title="t",
            brief="b",
            workspace=str(workspace),
        )
    )

    response = await client.get(f"/artifacts/{task_id}/secret.png")
    assert response.status == 404


async def test_artifacts_cannot_escape_the_workspace_root(client: TestClient):
    for path in ("/artifacts/task_real/..%2F..%2Fetc%2Fpasswd", "/artifacts/../../etc/passwd"):
        response = await client.get(path)
        assert response.status in (400, 404)


async def test_security_headers_are_present_on_the_panel(client: TestClient):
    response = await client.get("/")
    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "Content-Security-Policy",
        "Referrer-Policy",
    ):
        assert header in response.headers, header
    # The Zoom PWA frames the app; these would break it and Zoom does not ask
    # for them.
    assert "X-Frame-Options" not in response.headers
    assert "frame-ancestors" not in response.headers["Content-Security-Policy"]
