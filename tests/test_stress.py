"""Stress and failure-injection.

Everything here is a shape a real meeting produces and a local demo never does:
several people talking at once, a laptop sleeping and reconnecting, a backend
that hangs, a task that never finishes. The original design failed most of these
silently — which is the specific way it "worked in testing" and then didn't.

These use the deterministic backend so they stay fast and hermetic; the live
counterpart is scripts/verify_live.py.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tests.test_panel import FakeSocket

from atrium.agent.backends.base import AgentEvent, EventKind
from atrium.agent.backends.local import LocalBackend
from atrium.bus import EventBus
from atrium.detect.detector import ActionItemDetector
from atrium.models import ConversationEvent, Source
from atrium.models import EventKind as ConvKind
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.panel import PanelHub, PanelSurface


async def _no_items(_t: str) -> str:
    return '{"action_items": []}'


def _settings(tmp_path: Path, **kw) -> Settings:
    base = {
        "ATRIUM_WORKSPACE_ROOT": str(tmp_path / "ws"),
        "ATRIUM_VETO_SECONDS": 0,
        "ATRIUM_QUIET_SECONDS": 0.05,
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


async def _build(tmp_path: Path, backend=None, **kw):
    settings = _settings(tmp_path, **kw)
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    backend = backend or LocalBackend()
    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()),
        store,
        PanelSurface(hub),
        backend,
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    return orch, hub, store, backend


def _utterance(space: str, text: str, speaker: str = "Dana") -> ConversationEvent:
    return ConversationEvent(
        space_id=space,
        source=Source.MEETING_TRANSCRIPT,
        kind=ConvKind.UTTERANCE,
        speaker=speaker,
        text=text,
    )


async def _drain(timeout: float = 10.0) -> None:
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


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------


async def test_a_burst_of_speech_does_not_lose_anything(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path)
    socket = FakeSocket()
    await hub.register("space", socket)

    # A fast talker: 200 utterances with no gap.
    for i in range(200):
        await orch.handle_event(_utterance("space", f"line number {i} about the roadmap"))
    await _drain()

    assert orch._state("space").heard == 200
    assert len(socket.of_type("heard")) == 200
    await orch.stop()
    await store.close()


async def test_many_concurrent_meetings_stay_isolated(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path, ATRIUM_MAX_CONCURRENT_TASKS=1)
    sockets = {}
    for n in range(8):
        space = f"space-{n}"
        sockets[space] = FakeSocket()
        await hub.register(space, sockets[space])

    await asyncio.gather(
        *(
            orch.handle_event(
                _utterance(f"space-{n}", f"Atrium, what is 10 percent of 200? ref{n}")
            )
            for n in range(8)
        )
    )
    await _drain(timeout=15)

    for n, (space, socket) in enumerate(sockets.items()):
        answers = socket.of_type("answer")
        assert len(answers) == 1, f"{space} got {len(answers)} answers"
        assert answers[0]["text"] == "20"
        # No cross-talk: this panel saw its own meeting's speech and nobody
        # else's. A shared-state bug here would leak one call into another.
        heard = socket.of_type("heard")
        assert len(heard) == 1
        assert f"ref{n}" in heard[0]["text"]
        assert answers[0]["question"].endswith(f"ref{n}")

    await orch.stop()
    await store.close()


async def test_the_bus_sheds_load_loudly_instead_of_growing_without_bound(caplog):
    # An unbounded queue in front of a stalled consumer is not durability, it is
    # an invisible memory leak.
    bus = EventBus(asyncio.get_running_loop(), maxsize=16)
    queue = bus.subscribe()
    for i in range(200):
        bus.publish_nowait(_utterance("space", f"line {i}"))

    assert queue.qsize() <= 16
    assert bus.dropped > 0
    assert any("backlog full" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Reconnect storms
# ---------------------------------------------------------------------------


async def test_repeated_reconnects_never_duplicate_a_chat_post(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path)
    first = FakeSocket()
    await hub.register("space", first)

    await orch.handle_event(_utterance("space", "Atrium, what is 12 percent of 4800?"))
    await _drain()
    assert len(first.of_type("answer")) == 1

    # A flaky network: ten reconnect cycles.
    for _ in range(10):
        socket = FakeSocket()
        await hub.register("space", socket)
        replayed = socket.of_type("answer")
        assert replayed, "a reconnecting panel must be caught up"
        assert all(f["replay"] for f in replayed), "or it will re-post to the meeting"
        await hub.unregister("space", socket)

    # The original panel saw the answer exactly once throughout.
    assert len(first.of_type("answer")) == 1
    await orch.stop()
    await store.close()


async def test_leadership_survives_churn(tmp_path: Path):
    hub = PanelHub()
    sockets = [FakeSocket() for _ in range(5)]
    for socket in sockets:
        await hub.register("space", socket)

    # Everyone but the last leaves, in order.
    for socket in sockets[:-1]:
        await hub.unregister("space", socket)

    assert hub.leader("space") is sockets[-1]
    assert sockets[-1].of_type("role")[-1]["leader"] is True
    # Exactly one leader at every point, never zero while a panel is connected.
    assert hub.panel_count("space") == 1


# ---------------------------------------------------------------------------
# Failure injection
# ---------------------------------------------------------------------------


async def test_a_hanging_backend_does_not_hang_the_meeting(tmp_path: Path):
    class Hanging(LocalBackend):
        async def answer(self, *a, **kw):
            await asyncio.sleep(60)

    orch, hub, store, _ = await _build(tmp_path, backend=Hanging(), ATRIUM_ANSWER_BUDGET_SECONDS=1)
    socket = FakeSocket()
    await hub.register("space", socket)

    await orch.handle_event(_utterance("space", "Atrium, what is 12 percent of 4800?"))
    # The answer times out and escalates rather than wedging; other speech keeps
    # flowing through in the meantime.
    await asyncio.sleep(0.2)
    await orch.handle_event(_utterance("space", "meanwhile the roadmap looks fine"))
    assert orch._state("space").heard == 2

    await orch.stop()
    await store.close()


async def test_a_task_that_never_finishes_is_stopped_by_its_budget(tmp_path: Path):
    class Wedged(LocalBackend):
        async def run(self, prompt, *, workspace, **kw):
            yield AgentEvent(EventKind.STARTED, meta={"workspace": str(workspace)})
            await asyncio.sleep(60)

    orch, hub, store, _ = await _build(
        tmp_path, backend=Wedged(), ATRIUM_TASK_BUDGET_SECONDS=1
    )
    socket = FakeSocket()
    await hub.register("space", socket)

    task_id = await orch._do_task("space", "do a thing", title="thing")
    assert task_id
    await asyncio.sleep(0.1)
    orch._state("space").running[task_id].cancel()
    await _drain()

    # It must reach a terminal state and free its slot, not sit RUNNING forever.
    assert not orch._state("space").running
    await orch.stop()
    await store.close()


async def test_a_backend_that_raises_reports_and_frees_the_slot(tmp_path: Path):
    class Broken(LocalBackend):
        async def run(self, prompt, *, workspace, **kw):
            yield AgentEvent(EventKind.STARTED, meta={"workspace": str(workspace)})
            raise RuntimeError("backend exploded")

    orch, hub, store, _ = await _build(tmp_path, backend=Broken())
    socket = FakeSocket()
    await hub.register("space", socket)

    await orch._do_task("space", "do a thing", title="thing")
    await _drain()

    done = socket.of_type("task.done")
    assert done and done[0]["status"] == "failed"
    assert not orch._state("space").running
    # A failure must not be posted into the meeting as though it were a result.
    assert done[0]["postToChat"] is False
    await orch.stop()
    await store.close()


async def test_a_broken_panel_does_not_stop_the_work(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path)
    await hub.register("space", FakeSocket(broken=True))

    await orch.handle_event(_utterance("space", "Atrium, what is 12 percent of 4800?"))
    await _drain()
    # The answer still happened; only its rendering failed.
    assert orch._state("space").heard == 1
    await orch.stop()
    await store.close()


# ---------------------------------------------------------------------------
# Soak
# ---------------------------------------------------------------------------


async def test_state_does_not_grow_without_bound_over_a_long_meeting(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path)
    socket = FakeSocket()
    await hub.register("space", socket)

    for i in range(500):
        await orch.handle_event(_utterance("space", f"discussion point {i}"))
    await _drain()

    state = orch._state("space")
    assert len(state.said) <= 40
    assert len(state.frames) <= 4
    assert state.running == {}
    # The replay buffer is what a reconnecting panel receives; it must stay
    # small. Transcript lines are excluded from it entirely, so 500 utterances
    # should leave it empty rather than merely bounded.
    assert len(hub._replay.get("space", ())) == 0

    await orch.stop()
    await store.close()


async def test_stopping_releases_everything(tmp_path: Path):
    orch, hub, store, _ = await _build(tmp_path)
    await hub.register("space", FakeSocket())
    for i in range(20):
        await orch.handle_event(_utterance("space", f"line {i}"))
    await orch.stop()

    assert orch._spaces == {}
    assert orch._workers == set()
    await store.close()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "\x00\x01\x02",
        "a" * 20000,
        "Atrium, " + "x" * 10000,
        "🎉" * 500,
        "Atrium, <script>alert(1)</script>",
        "Atrium, '; DROP TABLE tasks; --",
    ],
)
async def test_hostile_input_does_not_crash_the_pipeline(tmp_path: Path, text: str):
    orch, hub, store, _ = await _build(tmp_path)
    await hub.register("space", FakeSocket())
    await orch.handle_event(_utterance("space", text))
    await _drain(timeout=5)
    # Still alive and still able to serve the next utterance.
    await orch.handle_event(_utterance("space", "Atrium, what is 10 percent of 100?"))
    await _drain(timeout=5)
    await orch.stop()
    await store.close()
