"""The panel hub, and the two fan-out bugs that made it spam live meetings.

Both were only visible with more than one socket, or after a reconnect, which is
exactly the state a real meeting is in and a local demo never is.
"""

from __future__ import annotations

import json

import pytest

from atrium.surfaces.panel import PanelHub, PanelSurface


class FakeSocket:
    """Records what was sent; can be told to fail like a dropped connection."""

    def __init__(self, *, broken: bool = False) -> None:
        self.sent: list[dict] = []
        self.broken = broken

    async def send_str(self, payload: str) -> None:
        if self.broken:
            raise ConnectionResetError("socket is gone")
        self.sent.append(json.loads(payload))

    def types(self) -> list[str]:
        return [m.get("type") for m in self.sent]

    def of_type(self, kind: str) -> list[dict]:
        return [m for m in self.sent if m.get("type") == kind]


# ---------------------------------------------------------------------------
# Leader election
# ---------------------------------------------------------------------------


async def test_exactly_one_panel_is_told_it_leads():
    # Every panel receives every broadcast. If they all post to Zoom chat, a
    # result appears once per open panel — so exactly one must be the leader.
    hub = PanelHub()
    first, second, third = FakeSocket(), FakeSocket(), FakeSocket()
    for ws in (first, second, third):
        await hub.register("space", ws)

    def latest_role(ws: FakeSocket) -> bool:
        return ws.of_type("role")[-1]["leader"]

    assert latest_role(first) is True
    assert latest_role(second) is False
    assert latest_role(third) is False


async def test_leadership_is_handed_over_when_the_leader_leaves():
    hub = PanelHub()
    first, second = FakeSocket(), FakeSocket()
    await hub.register("space", first)
    await hub.register("space", second)

    await hub.unregister("space", first)

    assert second.of_type("role")[-1]["leader"] is True
    assert hub.leader("space") is second


async def test_the_last_panel_leaving_clears_the_space():
    hub = PanelHub()
    ws = FakeSocket()
    await hub.register("space", ws)
    await hub.unregister("space", ws)
    assert hub.panel_count("space") == 0
    assert hub.leader("space") is None


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


async def test_a_late_joiner_is_caught_up():
    hub = PanelHub()
    early = FakeSocket()
    await hub.register("space", early)
    await hub.broadcast("space", {"type": "answer", "id": "a1", "text": "576"})

    late = FakeSocket()
    await hub.register("space", late)

    answers = late.of_type("answer")
    assert len(answers) == 1
    assert answers[0]["text"] == "576"


async def test_replayed_frames_are_marked_so_they_are_never_re_posted():
    # The bug: a reconnect replayed `result` frames verbatim, the client posted
    # each one to meeting chat, and a single dropped socket spammed the call
    # with its entire backlog.
    hub = PanelHub()
    await hub.broadcast(
        "space", {"type": "answer", "id": "a1", "text": "576", "postToChat": True}
    )

    reconnected = FakeSocket()
    await hub.register("space", reconnected)

    replayed = reconnected.of_type("answer")[0]
    assert replayed["replay"] is True
    assert replayed["postToChat"] is True  # still true; the client must gate on `replay`


async def test_live_frames_are_not_marked_as_replay():
    hub = PanelHub()
    ws = FakeSocket()
    await hub.register("space", ws)
    await hub.broadcast("space", {"type": "answer", "id": "a1", "text": "576"})
    assert "replay" not in ws.of_type("answer")[0]


async def test_transient_state_is_not_replayed():
    # A stale "working…" or countdown restored on reconnect is worse than
    # nothing: it describes a moment that has already passed.
    hub = PanelHub()
    await hub.broadcast("space", {"type": "status", "phase": "working"})
    await hub.broadcast("space", {"type": "countdown", "id": "t1", "secondsLeft": 3})
    await hub.broadcast("space", {"type": "heard", "speaker": "Dana", "text": "hi"})
    await hub.broadcast("space", {"type": "answer", "id": "a1", "text": "576"})

    late = FakeSocket()
    await hub.register("space", late)

    kinds = set(late.types()) - {"role"}
    assert kinds == {"answer"}


async def test_forget_drops_history_when_a_meeting_ends():
    hub = PanelHub()
    await hub.broadcast("space", {"type": "answer", "id": "a1", "text": "576"})
    hub.forget("space")

    late = FakeSocket()
    await hub.register("space", late)
    assert late.of_type("answer") == []


# ---------------------------------------------------------------------------
# Delivery robustness
# ---------------------------------------------------------------------------


async def test_broadcast_is_scoped_to_one_space():
    hub = PanelHub()
    here, elsewhere = FakeSocket(), FakeSocket()
    await hub.register("space-a", here)
    await hub.register("space-b", elsewhere)

    await hub.broadcast("space-a", {"type": "answer", "id": "a1", "text": "576"})

    assert here.of_type("answer")
    assert not elsewhere.of_type("answer")


async def test_a_dead_socket_does_not_block_the_healthy_ones():
    hub = PanelHub()
    healthy = FakeSocket()
    dead = FakeSocket(broken=True)
    await hub.register("space", healthy)
    await hub.register("space", dead)

    await hub.broadcast("space", {"type": "answer", "id": "a1", "text": "576"})

    assert healthy.of_type("answer")
    # ...and the corpse is reaped rather than retried forever.
    assert hub.panel_count("space") == 1


async def test_broadcast_never_raises_even_with_no_panels():
    hub = PanelHub()
    await hub.broadcast("nobody-here", {"type": "answer", "id": "a", "text": "x"})


# ---------------------------------------------------------------------------
# PanelSurface framing
# ---------------------------------------------------------------------------


@pytest.fixture
async def wired():
    hub = PanelHub()
    ws = FakeSocket()
    await hub.register("space", ws)
    return hub, ws, PanelSurface(hub)


async def test_answer_frame_carries_the_text_to_post(wired):
    _hub, ws, surface = wired
    await surface.answer(
        "space", answer_id="a1", question="12% of 4800?", text="576", post_to_chat=True
    )
    frame = ws.of_type("answer")[0]
    assert frame["text"] == "576"
    assert frame["postToChat"] is True


async def test_task_done_only_asks_for_a_chat_post_when_there_is_something_to_say(wired):
    _hub, ws, surface = wired
    await surface.task_done(
        "space", task_id="t1", status="completed", summary="Done.", chat_message=""
    )
    assert ws.of_type("task.done")[0]["postToChat"] is False


async def test_a_result_carries_its_first_artifact_url_into_chat(wired):
    _hub, ws, surface = wired
    await surface.post_result(
        "space",
        task_id="t1",
        title="Plot cohorts",
        summary="Chart is ready.",
        artifact_urls=["https://example.test/artifacts/t1/chart.png"],
    )
    frame = ws.of_type("task.done")[0]
    assert "Chart is ready." in frame["chatMessage"]
    assert "chart.png" in frame["chatMessage"]


async def test_surface_methods_never_raise_on_a_broken_socket():
    hub = PanelHub()
    await hub.register("space", FakeSocket(broken=True))
    surface = PanelSurface(hub)
    # Every one of these is called from the orchestrator's hot path.
    await surface.status("space", phase="listening")
    await surface.heard("space", speaker="Dana", text="hi")
    await surface.answer("space", answer_id="a", question="q", text="t")
    await surface.task_activity("space", task_id="t", tool="Bash", detail="ls")
    await surface.send_chat_message("space", "hello")
