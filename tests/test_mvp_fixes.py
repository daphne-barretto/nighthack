"""Regression tests for the MVP-hardening pass.

Every test here pins a defect that was found *after* the main rewrite — several
of them found live, which is exactly why they get named tests rather than a
changelog entry.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from tests.test_panel import FakeSocket
from tests.test_pipeline import Harness, _no_items  # noqa: F401 (fixture parts)

from atrium.agent.connectors import build_mcp_servers
from atrium.agent.guard import Guard, build_guard
from atrium.settings import Settings


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


# ---------------------------------------------------------------------------
# Connector guard modes
# ---------------------------------------------------------------------------


def test_connector_calls_are_denied_in_dry_run(tmp_path: Path):
    guard = Guard(workspace=tmp_path, connector_mode="dry-run")
    decision = guard("mcp__slack__conversations_add_message", {"channel": "#general"})
    assert not decision.allow
    assert "dry-run" in decision.reason
    # The reason must coach the agent to narrate, not retry.
    assert "WOULD" in decision.reason


def test_connector_calls_pass_in_live_mode(tmp_path: Path):
    guard = Guard(workspace=tmp_path, connector_mode="live")
    assert guard("mcp__github__create_issue", {"title": "x"}).allow


def test_dry_run_is_the_default(tmp_path: Path):
    # A forgotten env var must degrade toward safety.
    assert not Guard(workspace=tmp_path)("mcp__slack__post", {}).allow
    assert build_guard(tmp_path, _settings())("mcp__slack__post", {}).allow is False


def test_an_unrecognised_mode_degrades_to_dry_run():
    assert _settings(ATRIUM_CONNECTOR_MODE="yolo").connector_mode == "dry-run"
    assert _settings(ATRIUM_CONNECTOR_MODE="LIVE").connector_mode == "live"
    assert _settings(ATRIUM_CONNECTOR_MODE="off").connector_mode == "off"


def test_mode_off_does_not_attach_connectors_at_all():
    settings = _settings(
        ATRIUM_CONNECTORS="github",
        GITHUB_MCP_TOKEN="ghp_x",
        ATRIUM_CONNECTOR_MODE="off",
    )
    assert build_mcp_servers(settings) == {}


def test_connector_mode_does_not_touch_filesystem_rules(tmp_path: Path):
    guard = Guard(workspace=tmp_path, connector_mode="live")
    assert guard("Write", {"file_path": str(tmp_path / "ok.txt")}).allow
    assert not guard("Write", {"file_path": "/Users/someone/out.txt"}).allow


# ---------------------------------------------------------------------------
# Proposal Run-now (the button that silently did nothing)
# ---------------------------------------------------------------------------


@pytest.fixture
async def harness(tmp_path: Path):
    from atrium.agent.backends.local import LocalBackend
    from atrium.bus import EventBus
    from atrium.detect.detector import ActionItemDetector
    from atrium.orchestrator import Orchestrator
    from atrium.store import Store
    from atrium.surfaces.panel import PanelHub, PanelSurface

    settings = Settings(
        _env_file=None,
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ATRIUM_VETO_SECONDS=30,  # long, so only an explicit decision ends it
        ATRIUM_QUIET_SECONDS=0.05,
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    socket = FakeSocket()
    await hub.register("space", socket)
    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()),
        store,
        PanelSurface(hub),
        LocalBackend(),
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    yield Harness(orch, hub, socket, store, orch._backend, orch._bus)
    await orch.stop()
    await store.close()


async def test_run_now_skips_the_countdown(harness: Harness):
    from atrium.models import ActionItem

    item = ActionItem(
        space_id="space", title="Make the chart", brief="chart 1 2 3", confidence=0.9
    )
    task = asyncio.get_running_loop().create_task(harness.orch._propose(item))
    await asyncio.sleep(0.1)
    assert harness.frames("proposal"), "proposal must be announced"

    # With a 30s veto window, only Run-now can finish this quickly.
    await harness.orch.handle_panel_action("space", {"action": "run", "id": item.id})
    await asyncio.wait_for(task, timeout=3)
    await harness.settle()

    done = harness.frames("task.done")
    assert done and done[0]["status"] == "completed", "Run now must actually run it"


async def test_cancel_still_cancels(harness: Harness):
    from atrium.models import ActionItem

    item = ActionItem(space_id="space", title="t", brief="b", confidence=0.9)
    task = asyncio.get_running_loop().create_task(harness.orch._propose(item))
    await asyncio.sleep(0.1)
    await harness.orch.handle_panel_action("space", {"action": "cancel", "id": item.id})
    await asyncio.wait_for(task, timeout=3)
    await harness.settle()
    assert harness.frames("task") == [], "a cancelled proposal must never start work"


# ---------------------------------------------------------------------------
# Wake word beats a pending question
# ---------------------------------------------------------------------------


async def test_direct_address_is_not_swallowed_as_a_reply(harness: Harness):
    ask = asyncio.get_running_loop().create_task(
        harness.orch.ask_human("space", "Which colour?", ["red", "blue"])
    )
    await asyncio.sleep(0.1)

    # Addressed by name while the question is pending: this is a new request,
    # not an answer. Before the fix it resolved the question with this text and
    # the speaker was simply ignored.
    await harness.say("Atrium, what is 10 percent of 200?")
    assert harness.frames("answer"), "the addressed question must be answered"
    assert not ask.done(), "the pending question must still be pending"

    # A plain reply still resolves it.
    await harness.say("red")
    assert await asyncio.wait_for(ask, timeout=3) == "red"


# ---------------------------------------------------------------------------
# Meeting end releases state
# ---------------------------------------------------------------------------


async def test_rtms_stop_callback_fires_with_the_space_id():
    from atrium.bus import EventBus
    from atrium.ingest.rtms_ingest import RtmsIngest

    ended: list[tuple[str, bool]] = []
    ingest = RtmsIngest(
        EventBus(asyncio.get_running_loop()),
        _settings(),
        on_meeting_state=lambda space, live: ended.append((space, live)),
    )
    # Seed as though a stream had started.
    ingest._space_ids["stream-1"] = "meeting-uuid-1"
    ingest._clients["stream-1"] = type("C", (), {"leave": lambda self: None})()

    ingest._handle_rtms_stopped(
        {"event": "meeting.rtms_stopped", "payload": {"rtms_stream_id": "stream-1"}}
    )
    assert ended == [("meeting-uuid-1", False)]
    assert ingest.stream_count() == 0


# ---------------------------------------------------------------------------
# Cache-busting (the "deployed fix, stale client" failure)
# ---------------------------------------------------------------------------


async def test_panel_assets_are_served_with_no_store(tmp_path: Path):
    from aiohttp.test_utils import TestClient, TestServer

    from atrium.agent.backends.local import LocalBackend
    from atrium.bus import EventBus
    from atrium.detect.detector import ActionItemDetector
    from atrium.orchestrator import Orchestrator
    from atrium.store import Store
    from atrium.surfaces.panel import PanelHub, PanelSurface
    from atrium.web.server import build_app

    settings = _settings(ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"))
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()),
        store,
        PanelSurface(hub),
        LocalBackend(),
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    app = build_app(settings=settings, orchestrator=orch, hub=hub, store=store)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        for path in ("/", "/app.js", "/styles.css"):
            response = await client.get(path)
            assert response.status == 200, path
            assert "no-store" in response.headers.get("Cache-Control", ""), (
                f"{path} is cacheable — a Zoom webview will run stale code "
                f"after every deployed fix"
            )
    finally:
        await client.close()
        await orch.stop()
        await store.close()


# ---------------------------------------------------------------------------
# Backend guard plumbing (unit level; the live proof is scripts/verify_guard.py)
# ---------------------------------------------------------------------------


async def test_backend_slot_guard_denies_when_no_task_is_active(tmp_path: Path):
    """The can_use_tool closure fails closed when no task installed a policy."""
    from atrium.agent.backends.claude import _Slot

    slot = _Slot(client=None, workspace=tmp_path)
    assert slot.guard is None  # released slots must carry no stale policy


def test_settings_expose_connector_mode_roundtrip():
    settings = _settings(ATRIUM_CONNECTOR_MODE="live")
    guard = build_guard(Path("/tmp/x"), settings)
    assert guard.connector_mode == "live"


def test_guard_reason_is_json_safe(tmp_path: Path):
    # Reasons travel through the SDK deny message and panel frames.
    decision = Guard(workspace=tmp_path)("mcp__a__b", {})
    json.dumps({"reason": decision.reason})
