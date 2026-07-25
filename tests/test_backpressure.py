"""Tests for behaviour that only shows up when the system is under load or watching a screen.

Both cases were real defects found during a live run:
* action items past the concurrency cap were dropped and never seen again
* screenshare frames were buffered in ingest but never published, so agents ran blind
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from atrium.agent.runner import AgentRunner
from atrium.bus import EventBus
from atrium.models import ActionItem, DeskshareFrame
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from test_end_to_end import FakeClient, RecordingSurface


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        ATRIUM_DB_PATH=str(tmp_path / "atrium.db"),
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ATRIUM_VETO_SECONDS=0,
        ATRIUM_MAX_CONCURRENT_TASKS=1,
        ATRIUM_PUBLIC_URL="http://localhost:8080",
    )


def _item(space: str, title: str) -> ActionItem:
    return ActionItem(
        space_id=space,
        title=title,
        brief=f"do: {title}",
        requester="Dana",
        confidence=0.9,
        evidence_quotes=[title],
    )


async def _orch(settings: Settings):
    bus = EventBus(asyncio.get_running_loop())
    store = Store(settings.db_path)
    await store.connect()
    surface = RecordingSurface()
    runner = AgentRunner(store, settings, client=FakeClient())
    orch = Orchestrator(bus, store, surface, settings=settings, runner=runner)
    return bus, store, surface, orch


async def test_requests_past_the_cap_are_queued_not_dropped(settings: Settings):
    """A busy meeting must never silently lose a request."""
    _bus, store, surface, orch = await _orch(settings)

    await orch._propose(_item("s", "First task"))
    await orch._propose(_item("s", "Second task"))

    # Only one proposal went out; the second is waiting, and the humans were told.
    assert len(surface.proposals) == 1
    assert surface.proposals[0]["title"] == "First task"
    assert orch._queued["s"], "second request was dropped instead of queued"
    assert any("Queued" in t and "Second task" in t for t in surface.texts)

    await orch.stop()
    await store.close()


async def test_queue_drains_when_capacity_frees_up(settings: Settings):
    """Queued work must actually start once the running task finishes."""
    _bus, store, surface, orch = await _orch(settings)

    await orch._propose(_item("s", "First task"))
    await orch._propose(_item("s", "Second task"))
    assert len(surface.proposals) == 1

    # Finish everything that is occupying capacity.
    for task in await store.tasks_for_space("s"):
        task.status = task.status.__class__.COMPLETED
        await store.save_task(task)

    await orch._drain_queue("s")

    assert len(surface.proposals) == 2
    assert surface.proposals[1]["title"] == "Second task"
    assert not orch._queued["s"]

    await orch.stop()
    await store.close()


async def test_a_queued_duplicate_is_not_queued_twice(settings: Settings):
    """The detector re-reads a rolling window, so the same ask arrives repeatedly."""
    _bus, store, surface, orch = await _orch(settings)

    await orch._propose(_item("s", "First task"))
    await orch._propose(_item("s", "Second task"))
    await orch._propose(_item("s", "Second task"))

    assert len(orch._queued["s"]) == 1

    await orch.stop()
    await store.close()


async def test_screenshare_frames_reach_the_agent(settings: Settings):
    """Frames published on the bus must end up as agent attachments."""
    bus, store, surface, orch = await _orch(settings)
    await orch.start()

    bus.publish_nowait(DeskshareFrame(space_id="s", data=b"\xff\xd8\xff-frame-1"))
    for _ in range(50):
        await asyncio.sleep(0.02)
        if orch.frames_for("s"):
            break

    assert orch.frames_for("s") == [b"\xff\xd8\xff-frame-1"]

    await orch.stop()
    await store.close()


async def test_frame_buffer_is_bounded(settings: Settings):
    """Screenshare is continuous; the buffer must not grow without limit."""
    bus, store, surface, orch = await _orch(settings)
    await orch.start()

    total = settings.deskshare_buffer + 3
    for i in range(total):
        bus.publish_nowait(DeskshareFrame(space_id="s", data=f"frame-{i}".encode()))

    for _ in range(50):
        await asyncio.sleep(0.02)
        if len(orch.frames_for("s")) >= settings.deskshare_buffer:
            break

    frames = orch.frames_for("s")
    assert len(frames) == settings.deskshare_buffer
    # Oldest dropped, newest kept.
    assert frames[-1] == f"frame-{total - 1}".encode()

    await orch.stop()
    await store.close()
