"""End-to-end routing: an utterance goes in, the right amount of work comes out.

The single most important property here is that the four paths stay separated by
cost. A question must not spin up a workspace; a passing remark must not spin up
anything at all. Each of those was a real regression in the original design and
each one is pinned below.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from tests.test_panel import FakeSocket

from atrium.agent.backends.local import LocalBackend
from atrium.bus import EventBus
from atrium.detect.detector import ActionItemDetector
from atrium.models import ConversationEvent, EventKind, Source
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.panel import PanelHub, PanelSurface


class Harness:
    """One orchestrator, one panel socket, no network."""

    def __init__(self, orch, hub, socket, store, backend, bus):
        self.orch = orch
        self.hub = hub
        self.socket = socket
        self.store = store
        self.backend = backend
        self.bus = bus

    async def say(self, text: str, speaker: str = "Dana") -> None:
        await self.orch.handle_event(
            ConversationEvent(
                space_id="space",
                source=Source.MEETING_TRANSCRIPT,
                kind=EventKind.UTTERANCE,
                speaker=speaker,
                text=text,
            )
        )
        await self.settle()

    async def settle(self, timeout: float = 5.0) -> None:
        """Let spawned work finish — the orchestrator detaches panel writes."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
            pending = [
                t
                for t in asyncio.all_tasks()
                if t is not asyncio.current_task()
                and not t.done()
                and t.get_name().startswith(("task-", "direct-", "panel-emit", "propose-"))
            ]
            if not pending:
                return

    def frames(self, kind: str) -> list[dict]:
        return self.socket.of_type(kind)


@pytest.fixture
async def h(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ATRIUM_VETO_SECONDS=0,
        ATRIUM_MAX_CONCURRENT_TASKS=2,
        ATRIUM_QUIET_SECONDS=0.05,
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    socket = FakeSocket()
    await hub.register("space", socket)
    backend = LocalBackend()
    bus = EventBus(asyncio.get_running_loop())
    orch = Orchestrator(
        bus,
        store,
        PanelSurface(hub),
        backend,
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=_no_items),
    )
    yield Harness(orch, hub, socket, store, backend, bus)
    await orch.stop()
    await store.close()


async def _no_items(_transcript: str) -> str:
    return '{"action_items": []}'


# ---------------------------------------------------------------------------
# The cheap paths
# ---------------------------------------------------------------------------


async def test_ambient_chatter_costs_nothing(h: Harness):
    for line in ["yeah", "I think that went well", "One sec, let me share."]:
        await h.say(line)
    # No model call of any kind, and nothing rendered but the transcript line.
    assert h.backend.calls == []
    assert h.frames("answer") == []
    assert h.frames("task") == []


async def test_addressed_question_takes_the_answer_path_not_the_agent(h: Harness):
    await h.say("Atrium, what is 12 percent of 4800?")

    answers = h.frames("answer")
    assert len(answers) == 1
    assert answers[0]["text"] == "576"
    assert answers[0]["postToChat"] is True
    # Crucially: no task, no workspace, no artifacts.
    assert h.frames("task") == []
    assert [kind for kind, _ in h.backend.calls] == ["answer"]


async def test_addressed_echo_needs_no_model_at_all(h: Harness):
    await h.say('Atrium, post "standup moved to 10am" in the chat')

    chats = h.frames("chat")
    assert len(chats) == 1
    assert chats[0]["message"] == "standup moved to 10am"
    assert h.backend.calls == []


async def test_addressed_deliverable_runs_an_agent_and_ships_a_file(h: Harness):
    await h.say("Atrium, plot 82, 61 and 74 as a bar chart")

    assert h.frames("task"), "expected a task card"
    done = h.frames("task.done")
    assert done and done[0]["status"] == "completed"

    artifacts = h.frames("artifact")
    assert artifacts, "the produced file must reach the panel"
    assert artifacts[0]["filename"].startswith("chart")
    assert [kind for kind, _ in h.backend.calls] == ["run"]


async def test_the_answer_path_escalates_when_it_cannot_answer(h: Harness):
    h.backend._fixed = "NEEDS_TOOLS: must read the spreadsheet"
    await h.say("Atrium, what is in the Q3 spreadsheet?")

    # Escalation means a real task, not a shrug.
    assert h.frames("task"), "escalation should start the agent"
    assert h.frames("answer") == []


# ---------------------------------------------------------------------------
# Addressing
# ---------------------------------------------------------------------------


async def test_a_request_nobody_addressed_does_not_autorun(h: Harness):
    # Same sentence, no wake word: it may become a suggestion later, but it must
    # never start work on its own.
    await h.say("Could you plot 82, 61 and 74 as a bar chart?")
    assert h.frames("task") == []
    assert h.frames("answer") == []


async def test_a_name_that_merely_sounds_like_the_wake_word_is_ignored(h: Harness):
    await h.say("Adrian, can you plot those numbers?")
    assert h.frames("task") == []


async def test_transcription_noise_in_the_wake_word_still_wakes(h: Harness):
    await h.say("Atrius, what is 12 percent of 4800?")
    assert h.frames("answer")


async def test_the_panel_composer_is_always_treated_as_addressed(h: Harness):
    await h.orch.handle_panel_ask("space", {"text": "what is 12 percent of 4800?"})
    await h.settle()
    assert h.frames("answer")[0]["text"] == "576"


# ---------------------------------------------------------------------------
# Feedback loops and capacity
# ---------------------------------------------------------------------------


async def test_atrium_does_not_answer_its_own_echo(h: Harness):
    # Zoom feeds the bot's own chat message back through RTMS. Without
    # suppression that reads as a fresh request and the system talks to itself.
    await h.say("Atrium, what is 12 percent of 4800?")
    assert len(h.frames("answer")) == 1

    await h.say("576", speaker="Atrium")
    assert len(h.frames("answer")) == 1


async def test_requests_past_the_cap_are_queued_not_dropped(h: Harness):
    slow = asyncio.Event()

    async def blocking_run(*args, **kwargs):
        from atrium.agent.backends.base import AgentEvent
        from atrium.agent.backends.base import EventKind as EK

        yield AgentEvent(EK.STARTED, meta={"workspace": str(kwargs["workspace"])})
        await slow.wait()
        yield AgentEvent(EK.RESULT, text="done")

    h.backend.run = blocking_run  # type: ignore[method-assign]

    for i in range(4):
        await h.orch._do_task("space", f"brief {i}", title=f"task {i}")
    await asyncio.sleep(0.05)

    state = h.orch._state("space")
    assert len(state.running) == 2, "concurrency cap must hold"
    assert len(state.queued) == 2, "the rest must queue, never be dropped"
    notices = [f for f in h.frames("notice") if "Queued" in f.get("text", "")]
    assert notices, "the humans must be told their request is waiting"

    slow.set()
    await h.settle()


async def test_screenshare_frames_are_bounded(h: Harness):
    from atrium.models import DeskshareFrame

    for i in range(20):
        await h.orch.handle_event(DeskshareFrame(space_id="space", data=bytes([i])))
    assert len(h.orch._state("space").frames) <= 4


async def test_ending_a_meeting_releases_its_state(h: Harness):
    await h.say("Atrium, what is 12 percent of 4800?")
    assert "space" in h.orch._spaces
    h.orch.end_space("space")
    assert "space" not in h.orch._spaces


# ---------------------------------------------------------------------------
# Ambient extraction
# ---------------------------------------------------------------------------


async def test_a_low_confidence_item_is_offered_not_executed(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "ws"),
        ATRIUM_AUTORUN_CONFIDENCE=0.9,
        ATRIUM_MIN_CONFIDENCE=0.5,
    )
    store = Store(tmp_path / "t.db")
    await store.connect()
    hub = PanelHub()
    socket = FakeSocket()
    await hub.register("space", socket)

    async def extract(_t: str) -> str:
        return json.dumps(
            {
                "action_items": [
                    {
                        "title": "Draft the runbook section",
                        "brief": "Write it up.",
                        "confidence": 0.7,
                        "requester": "Dana",
                    }
                ]
            }
        )

    orch = Orchestrator(
        EventBus(asyncio.get_running_loop()),
        store,
        PanelSurface(hub),
        LocalBackend(),
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, extract_fn=extract),
    )
    from atrium.models import ActionItem

    await orch._on_ambient_items(
        [ActionItem(space_id="space", title="Draft it", brief="Write it up.", confidence=0.7)]
    )
    await asyncio.sleep(0.05)

    assert socket.of_type("suggestion"), "below the autorun bar it must only be offered"
    assert not socket.of_type("task"), "and must never start on its own"
    await orch.stop()
    await store.close()
