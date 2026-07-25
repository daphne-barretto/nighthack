"""End-to-end acceptance test.

Drives the real pipeline — replay ingest → detector → orchestrator proposal + veto →
``AgentRunner`` → artifact harvester → surface delivery — with only two things faked:
the LLM extraction call and the Copilot session itself. Everything in between is the
production code path, so this is the test that proves the product works.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from copilot.session_events import (
    AssistantMessageData,
    SessionEvent,
    SessionIdleData,
    ToolExecutionStartData,
)

from atrium.agent.runner import AgentRunner
from atrium.bus import EventBus
from atrium.detect.detector import ActionItemDetector
from atrium.ingest.replay import TranscriptReplay
from atrium.orchestrator import Orchestrator
from atrium.settings import Settings
from atrium.store import Store
from atrium.surfaces.base import Surface

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "meeting_transcript.jsonl"

EXTRACTION = json.dumps(
    {
        "action_items": [
            {
                "title": "Chart Q3 results by cohort",
                "brief": (
                    "Plot the Q3 experiment results from the CSV, one line per cohort, "
                    "and save it as a PNG."
                ),
                "requester": "Marcus",
                "confidence": 0.92,
                "evidence_quotes": ["Can you walk us through the Q3 results specifically?"],
            }
        ]
    }
)


class RecordingSurface(Surface):
    """Captures every delivery so assertions can be made about what humans would see."""

    def __init__(self) -> None:
        self.proposals: list[dict] = []
        self.countdowns: list[int] = []
        self.texts: list[str] = []
        self.artifacts: list[dict] = []
        self.results: list[dict] = []
        self.questions: list[dict] = []
        self.approvals: list[dict] = []

    async def post_text(self, space_id, text, thread_id=None):
        self.texts.append(text)
        return "msg-1"

    async def post_proposal(self, space_id, *, task_id, title, brief, evidence, seconds):
        self.proposals.append(
            {"task_id": task_id, "title": title, "brief": brief,
             "evidence": evidence, "seconds": seconds}
        )
        return "prop-1"

    async def update_proposal_countdown(self, space_id, message_id, *, task_id, title,
                                        seconds_left):
        self.countdowns.append(seconds_left)

    async def post_question(self, space_id, *, task_id, question, choices, thread_id=None):
        self.questions.append({"question": question, "choices": choices})
        return "q-1"

    async def post_approval(self, space_id, *, task_id, request_id, summary, detail,
                            thread_id=None):
        self.approvals.append({"summary": summary, "request_id": request_id})
        return "a-1"

    async def post_artifact(self, space_id, *, task_id, filename, url, caption, is_image,
                            local_path=None, thread_id=None):
        self.artifacts.append(
            {"filename": filename, "url": url, "caption": caption, "is_image": is_image}
        )

    async def post_result(self, space_id, *, task_id, title, summary, artifact_urls,
                          thread_id=None, post_to_chat=True):
        self.results.append({"title": title, "summary": summary, "urls": artifact_urls})

    async def create_thread(self, space_id, root_message_id):
        return root_message_id

    async def close(self) -> None:
        return None


def _event(data) -> SessionEvent:
    return SessionEvent(
        data=data, id=uuid.uuid4(), timestamp=datetime.now(UTC), type="unused"
    )


class FakeSession:
    """Stands in for a Copilot session: writes a chart, narrates, then goes idle."""

    def __init__(self, working_directory: str, on_event, tools) -> None:
        self.session_id = "sess-fake-1"
        self._workspace = Path(working_directory)
        self._on_event = on_event
        self._tools = {t.name: t for t in (tools or [])}
        self.prompts: list[str] = []
        self.attachments: list = []

    async def send(self, prompt, *, attachments=None, **_kwargs):
        self.prompts.append(prompt)
        self.attachments.append(attachments)
        asyncio.create_task(self._work())
        return "turn-1"

    async def _work(self) -> None:
        self._on_event(
            _event(
                ToolExecutionStartData(
                    tool_call_id="tc-1",
                    tool_name="bash",
                    arguments={"command": "python plot.py"},
                )
            )
        )
        # A real agent writes the chart into its workspace; the harvester finds it.
        await asyncio.sleep(0.05)
        (self._workspace / "q3_by_cohort.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 512)
        await asyncio.sleep(0.05)
        self._on_event(
            _event(
                AssistantMessageData(
                    content="Q3 cohort B variance is 2.3x cohort A. Chart attached.",
                    message_id="m-1",
                )
            )
        )
        self._on_event(_event(SessionIdleData(aborted=False)))

    async def abort(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


class FakeClient:
    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []

    async def create_session(self, **kwargs):
        session = FakeSession(
            kwargs["working_directory"], kwargs["on_event"], kwargs.get("tools")
        )
        self.sessions.append(session)
        return session

    async def stop(self) -> None:
        return None


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        ATRIUM_DB_PATH=str(tmp_path / "atrium.db"),
        ATRIUM_WORKSPACE_ROOT=str(tmp_path / "workspaces"),
        ATRIUM_VETO_SECONDS=1,
        ATRIUM_QUIET_SECONDS=0.01,
        ATRIUM_MAX_EVENTS=5,
        ATRIUM_TASK_BUDGET_SECONDS=20,
        ATRIUM_PUBLIC_URL="http://localhost:8080",
    )


async def test_meeting_to_chart_end_to_end(settings: Settings, tmp_path: Path):
    """A researcher asks for a chart out loud; it comes back into the conversation."""
    bus = EventBus(asyncio.get_running_loop())
    store = Store(settings.db_path)
    await store.connect()
    surface = RecordingSurface()

    async def fake_extract(_transcript: str) -> str:
        return EXTRACTION

    detector = ActionItemDetector(store, settings=settings, extract_fn=fake_extract)
    client = FakeClient()
    runner = AgentRunner(store, settings, client=client)
    orch = Orchestrator(
        bus, store, surface, settings=settings, runner=runner, detector=detector
    )
    await orch.start()

    replay = TranscriptReplay(bus, SAMPLE, "space-1", speed=500.0)
    await replay.run()

    # Detection debounces on quiet time; give the pipeline room to run to completion.
    for _ in range(200):
        await asyncio.sleep(0.05)
        if surface.results:
            break

    await orch.stop()
    await store.close()

    assert surface.proposals, "no proposal was ever posted"
    assert surface.proposals[0]["title"] == "Chart Q3 results by cohort"
    assert surface.proposals[0]["evidence"], "proposal carried no evidence quote"

    assert surface.artifacts, "the chart never reached the humans"
    assert surface.artifacts[0]["filename"] == "q3_by_cohort.png"
    assert surface.artifacts[0]["is_image"] is True
    assert surface.artifacts[0]["url"].startswith("http://localhost:8080/artifacts/")

    assert surface.results, "no result summary was delivered"
    assert "variance" in surface.results[0]["summary"]
    assert surface.results[0]["title"].startswith("✅")

    assert any("bash" in t for t in surface.texts), "no live activity feed reached the panel"

    # The agent was given a sandboxed workspace and our Zoom-aware tools.
    session = client.sessions[0]
    assert set(session._tools) >= {
        "share_artifact", "post_update", "ask_team", "search_conversation"
    }
    assert Path(session._workspace).is_dir()


def test_agent_echo_guard_matches_own_posts():
    """Chat messages Atrium posted must not be re-ingested as new human requests."""
    from atrium.models import ConversationEvent, EventKind, Source

    orch = Orchestrator.__new__(Orchestrator)
    orch._agent_posts = {}

    orch.note_agent_post("space-1", "one, two, three")
    orch.note_agent_post("space-1", 'Posted: "one, two, three"')

    def event(text: str, space: str = "space-1") -> ConversationEvent:
        return ConversationEvent(
            space_id=space, source=Source.MEETING_CHAT, kind=EventKind.MESSAGE,
            speaker="Atrium", text=text,
        )

    assert orch._is_agent_echo(event("one, two, three"))
    assert orch._is_agent_echo(event("ONE,  two, three"))  # normalized match
    assert not orch._is_agent_echo(event("can you plot a chart of one two three"))
    assert not orch._is_agent_echo(event("one, two, three", space="other-space"))


async def test_veto_cancels_before_the_agent_starts(settings: Settings):
    """A human hitting Cancel during the countdown means no agent ever runs."""
    bus = EventBus(asyncio.get_running_loop())
    store = Store(settings.db_path)
    await store.connect()
    surface = RecordingSurface()

    async def fake_extract(_transcript: str) -> str:
        return EXTRACTION

    detector = ActionItemDetector(store, settings=settings, extract_fn=fake_extract)
    client = FakeClient()
    runner = AgentRunner(store, settings, client=client)
    orch = Orchestrator(
        bus, store, surface, settings=settings, runner=runner, detector=detector
    )

    replay = TranscriptReplay(bus, SAMPLE, "space-2", speed=500.0)
    await orch.start()
    await replay.run()

    for _ in range(100):
        await asyncio.sleep(0.02)
        if surface.proposals:
            break
    assert surface.proposals, "expected a proposal to veto"

    task_id = surface.proposals[0]["task_id"]
    assert orch.cancel_task(task_id) is True

    for _ in range(100):
        await asyncio.sleep(0.02)
        if any("Cancelled" in t for t in surface.texts):
            break

    await orch.stop()
    await store.close()

    assert any("Cancelled" in t for t in surface.texts)
    assert not client.sessions, "an agent started despite the veto"
    assert not surface.artifacts
