"""Regression tests for the adversarial-review findings.

Each test pins one CONFIRMED finding from the multi-agent review (16 real of 20
raised). Named per defect so a re-review that re-raises one lands on a red test.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer
from tests.test_panel import FakeSocket

from atrium.agent.backends.local import LocalBackend
from atrium.bus import EventBus
from atrium.detect.detector import ActionItemDetector
from atrium.ingest.rtms_ingest import RtmsIngest
from atrium.models import ActionItem, ConversationEvent, Source
from atrium.models import EventKind as ConvKind
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.panel import PanelHub, PanelSurface
from atrium.web.server import build_app

RTMS_SECRET = "rtms-secret-xyz"  # noqa: S105
CHAT_SECRET = "chat-secret-abc"  # noqa: S105


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


async def _no_items(_t: str) -> str:
    return '{"action_items": []}'


async def _build(tmp_path: Path, **kw):
    settings = _settings(
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ATRIUM_VETO_SECONDS=30,
        ATRIUM_QUIET_SECONDS=0.05,
        **kw,
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    socket = FakeSocket()
    await hub.register("space", socket)
    detector = ActionItemDetector(store, settings=settings, extract_fn=_no_items)
    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()),
        store,
        PanelSurface(hub),
        LocalBackend(),
        settings=settings,
        detector=detector,
    )
    return orch, hub, socket, store, detector


async def _drain(timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
        busy = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task()
            and not t.done()
            and t.get_name().startswith(("task-", "direct-", "panel-emit", "propose-"))
        ]
        if not busy:
            return


def _utt(space, text, speaker="Dana"):
    return ConversationEvent(
        space_id=space, source=Source.MEETING_TRANSCRIPT,
        kind=ConvKind.UTTERANCE, speaker=speaker, text=text,
    )


# --- F1/F18: url_validation must use the sending app's secret ----------------


@pytest.fixture
async def webclient(tmp_path: Path):
    settings = _settings(
        ZM_RTMS_WEBHOOK_SECRET=RTMS_SECRET,
        ZOOM_TEAMCHAT_WEBHOOK_SECRET=CHAT_SECRET,
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()), store, PanelSurface(hub),
        LocalBackend(), settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    app = build_app(settings=settings, orchestrator=orch, hub=hub, store=store)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield client
    await client.close()
    await orch.stop()
    await store.close()


async def test_url_validation_answers_with_the_sending_apps_secret(webclient):
    token = "plain-token-123"
    body = json.dumps(
        {"event": "endpoint.url_validation", "payload": {"plainToken": token}}
    ).encode()
    ts = "1700000000"
    # Signed by the CHAT app, not the RTMS app.
    sig = "v0=" + hmac.new(
        CHAT_SECRET.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    resp = await webclient.post(
        "/webhook/zoom", data=body,
        headers={"x-zm-request-timestamp": ts, "x-zm-signature": sig},
    )
    data = await resp.json()
    expected = hmac.new(CHAT_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()
    assert data["encryptedToken"] == expected, (
        "handshake answered with the wrong app's secret — the second app can "
        "never be validated"
    )


# --- F2/F13: a chat message with no leader is not falsely 'already posted' ----


async def test_unacked_chat_frame_is_reoffered_not_marked_posted(tmp_path: Path):
    hub = PanelHub()
    # Broadcast a chat frame while NO panel is connected (no leader).
    await hub.broadcast(
        "space", {"type": "chat", "id": "chat-1", "message": "on my way", "postToChat": True}
    )
    late = FakeSocket()
    await hub.register("space", late)
    frame = late.of_type("chat")[0]
    assert frame["replay"] is True
    assert frame["postedAlready"] is False, (
        "an un-posted message must not be replayed as already-posted"
    )


async def test_acked_chat_frame_is_marked_posted_on_replay(tmp_path: Path):
    hub = PanelHub()
    first = FakeSocket()
    await hub.register("space", first)
    await hub.broadcast(
        "space", {"type": "chat", "id": "chat-7", "message": "hi", "postToChat": True}
    )
    await hub.handle_client_message("space", {"type": "chat.ack", "id": "chat-7", "ok": True})
    late = FakeSocket()
    await hub.register("space", late)
    frame = late.of_type("chat")[0]
    assert frame["postedAlready"] is True


# --- F3/F14: identical echoes get distinct frame ids -------------------------


async def test_identical_echoes_get_distinct_ids(tmp_path: Path):
    hub = PanelHub()
    socket = FakeSocket()
    await hub.register("space", socket)
    surface = PanelSurface(hub)
    await surface.send_chat_message("space", "same text")
    await surface.send_chat_message("space", "same text")
    ids = [f["id"] for f in socket.of_type("chat")]
    assert len(ids) == 2 and ids[0] != ids[1], (
        "two identical echoes collided on one id — the second would be dropped"
    )


# --- F4: re-arming the quiet timer must not lose an in-flight extraction ------


async def test_extraction_cancelled_midway_does_not_lose_the_window(tmp_path: Path):
    """If extraction is cancelled after the transcript is read, the window must
    remain unanalyzed so the items are re-extracted, not silently dropped."""
    settings = _settings()
    store = Store(tmp_path / "t.db")
    await store.connect()

    async def cancelled_extract(_t: str) -> str:
        raise asyncio.CancelledError

    det = ActionItemDetector(store, settings=settings, extract_fn=cancelled_extract)
    await det.offer(_utt("s", "could you please plot the Q3 numbers as a chart?"))
    window = det._windows["s"]
    assert window.has_unanalyzed()

    with pytest.raises(asyncio.CancelledError):
        await det._extract_locked("s")

    # mark_analyzed must run AFTER a successful extract, never before the await —
    # so a cancellation leaves the window recoverable.
    assert window.has_unanalyzed(), "window marked analyzed despite a cancelled extraction"
    await det.close()
    await store.close()


async def test_a_successful_extraction_does_mark_analyzed(tmp_path: Path):
    settings = _settings()
    store = Store(tmp_path / "t.db")
    await store.connect()
    det = ActionItemDetector(store, settings=settings, extract_fn=_no_items)
    await det.offer(_utt("s", "could you plot the Q3 numbers?"))
    await det._extract_locked("s")
    assert not det._windows["s"].has_unanalyzed(), "a completed extraction must mark analyzed"
    await det.close()
    await store.close()


# --- F5: cap-triggered items reach the proposal path -------------------------


async def test_cap_detected_items_are_delivered(tmp_path: Path):
    settings = _settings(ATRIUM_QUIET_SECONDS=10, ATRIUM_MAX_EVENTS=3)
    store = Store(tmp_path / "t.db")
    await store.connect()
    delivered: list = []

    async def extract(_t: str) -> str:
        return json.dumps(
            {"action_items": [{"title": "Do it", "brief": "b", "confidence": 0.9}]}
        )

    det = ActionItemDetector(store, settings=settings, extract_fn=extract)
    det._on_detected = lambda items: (delivered.extend(items), asyncio.sleep(0))[1]

    # Hit the cap; with quiet_seconds=10 only the cap path can fire this fast.
    for i in range(3):
        await det.offer(_utt("s", f"please generate report number {i}"))
    await asyncio.sleep(0.3)

    assert delivered, "cap-detected items were never delivered to _on_detected"
    await det.close()
    await store.close()


# --- F7: ending a meeting cancels its countdown and detector state -----------


async def test_end_space_cancels_a_running_countdown(tmp_path: Path):
    orch, hub, socket, store, detector = await _build(tmp_path)
    item = ActionItem(space_id="space", title="t", brief="b", confidence=0.9)
    task = asyncio.get_running_loop().create_task(orch._propose(item))
    await asyncio.sleep(0.1)
    assert socket.of_type("proposal")

    orch.end_space("space")
    await asyncio.wait_for(task, timeout=3)
    await _drain()

    # No task ever started for the ended meeting, and the space stays dead.
    assert not socket.of_type("task")
    assert "space" in orch._ended
    assert "space" not in orch._spaces
    await orch.stop()
    await store.close()


async def test_ended_space_refuses_new_work(tmp_path: Path):
    orch, hub, socket, store, detector = await _build(tmp_path)
    orch.end_space("space")
    task_id = await orch._do_task("space", "b", title="t")
    assert task_id is None, "a task started in a space whose meeting has ended"
    await orch.stop()
    await store.close()


async def test_detector_forget_space_releases_state(tmp_path: Path):
    settings = _settings()
    store = Store(tmp_path / "t.db")
    await store.connect()
    det = ActionItemDetector(store, settings=settings, extract_fn=_no_items)
    await det.offer(_utt("s", "please write up the notes"))
    assert "s" in det._windows
    det.forget_space("s")
    assert "s" not in det._windows
    assert "s" not in det._quiet_tasks
    await det.close()
    await store.close()


# --- F9: concurrency cap holds under a burst ---------------------------------


async def test_concurrency_cap_holds_under_a_burst(tmp_path: Path):
    orch, hub, socket, store, detector = await _build(tmp_path, ATRIUM_MAX_CONCURRENT_TASKS=2)
    release = asyncio.Event()

    async def blocking_run(*a, **kw):
        from atrium.agent.backends.base import AgentEvent
        from atrium.agent.backends.base import EventKind as EK

        yield AgentEvent(EK.STARTED, meta={"workspace": str(kw["workspace"])})
        await release.wait()
        yield AgentEvent(EK.RESULT, text="done")

    orch._backend.run = blocking_run  # type: ignore[method-assign]

    # Five requests fired concurrently — the classic check-then-await race.
    await asyncio.gather(*(orch._do_task("space", f"b{i}", title=f"t{i}") for i in range(5)))
    await asyncio.sleep(0.1)

    running = [h for h in orch._state("space").running.values()]
    assert len(running) == 2, f"cap exceeded: {len(running)} running"
    assert len(orch._state("space").queued) == 3
    release.set()
    await _drain()
    await orch.stop()
    await store.close()


# --- F19: team_chat_enabled requires a channel jid ---------------------------


def test_team_chat_requires_a_channel_jid():
    base = dict(
        ZOOM_CLIENT_ID="c", ZOOM_CLIENT_SECRET="s",
        ZOOM_ACCOUNT_ID="a", ZOOM_BOT_JID="bot@jid",
    )
    assert _settings(**base).team_chat_enabled is False
    assert _settings(**base, ZOOM_DEFAULT_CHANNEL_JID="chan@jid").team_chat_enabled is True


# --- F20: rtms stop releases per-space media buffers -------------------------


async def test_rtms_stop_releases_deskshare_buffers():
    import collections

    ingest = RtmsIngest(EventBus(asyncio.get_running_loop()), _settings())
    ingest._space_ids["stream-1"] = "meeting-1"
    ingest._clients["stream-1"] = type("C", (), {"leave": lambda self: None})()
    ingest._deskshare_buffers["meeting-1"] = collections.deque([b"jpeg"], maxlen=4)
    ingest._last_frame_hash["meeting-1"] = "abc"
    ingest._current_speakers["meeting-1"] = "Dana"

    ingest._handle_rtms_stopped(
        {"event": "meeting.rtms_stopped", "payload": {"rtms_stream_id": "stream-1"}}
    )
    assert "meeting-1" not in ingest._deskshare_buffers
    assert "meeting-1" not in ingest._last_frame_hash
    assert "meeting-1" not in ingest._current_speakers
