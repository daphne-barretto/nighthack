"""Tests for PanelHub and PanelSurface.

asyncio_mode = "auto" is set in pyproject.toml, so plain ``async def test_*``
functions are collected automatically — no @pytest.mark.asyncio needed.
"""

from __future__ import annotations

import asyncio
import json

from atrium.surfaces.panel import PanelHub, PanelSurface

# ── Fake WebSocket helpers ────────────────────────────────────────────────────


class FakeWS:
    """Records every payload passed to send_str."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_str(self, s: str) -> None:
        self.sent.append(s)


class FailingWS:
    """Always raises on send_str to simulate a dropped connection."""

    async def send_str(self, s: str) -> None:
        raise RuntimeError("connection reset")


# ── Broadcast ─────────────────────────────────────────────────────────────────


async def test_broadcast_reaches_all_sockets_for_space_only():
    hub = PanelHub()
    ws1, ws2 = FakeWS(), FakeWS()
    other = FakeWS()
    await hub.register("space-a", ws1)
    await hub.register("space-a", ws2)
    await hub.register("space-b", other)

    await hub.broadcast("space-a", {"type": "log", "text": "hello"})

    assert len(ws1.sent) == 1
    assert len(ws2.sent) == 1
    assert json.loads(ws1.sent[0]) == {"type": "log", "text": "hello"}
    assert json.loads(ws2.sent[0]) == {"type": "log", "text": "hello"}
    # Other space must not receive the message
    assert len(other.sent) == 0


async def test_failing_socket_unregistered_healthy_socket_delivered():
    hub = PanelHub()
    bad = FailingWS()
    good = FakeWS()
    await hub.register("space-a", bad)
    await hub.register("space-a", good)

    await hub.broadcast("space-a", {"type": "log", "text": "test"})

    # Good socket received the message
    assert len(good.sent) == 1
    # Bad socket was unregistered — it should no longer appear in the hub
    assert bad not in hub._sockets.get("space-a", set())


# ── Replay buffer ─────────────────────────────────────────────────────────────


async def test_replay_buffer_delivered_to_late_joiner():
    hub = PanelHub()
    msg1 = {"type": "log", "text": "first"}
    msg2 = {"type": "proposal", "taskId": "t1", "title": "Do thing", "brief": "...",
            "evidence": [], "seconds": 30}

    # Broadcast before anyone is connected
    await hub.broadcast("space-a", msg1)
    await hub.broadcast("space-a", msg2)

    # Late-joining socket
    late = FakeWS()
    await hub.register("space-a", late)

    assert len(late.sent) == 2
    assert json.loads(late.sent[0]) == msg1
    assert json.loads(late.sent[1]) == msg2


# ── Pending-action futures ────────────────────────────────────────────────────


async def test_expect_resolve_returns_value():
    hub = PanelHub()
    fut = hub.expect("req-1")
    assert not fut.done()

    resolved = hub.resolve("req-1", {"action": "approve"})
    assert resolved is True
    assert fut.done()
    assert fut.result() == {"action": "approve"}


async def test_wait_for_round_trip():
    """wait_for picks up a resolve() issued by a background task."""
    hub = PanelHub()

    async def resolver():
        await asyncio.sleep(0.02)
        hub.resolve("req-2", "yes")

    asyncio.create_task(resolver())
    result = await hub.wait_for("req-2", timeout=2.0)
    assert result == "yes"


async def test_wait_for_returns_none_on_timeout_and_cleans_up():
    hub = PanelHub()
    result = await hub.wait_for("req-gone", timeout=0.02)
    assert result is None
    # The pending entry must be removed after timeout
    assert "req-gone" not in hub._pending


# ── PanelSurface message shapes ───────────────────────────────────────────────


async def test_post_result_has_post_to_chat_and_nonempty_chat_message():
    hub = PanelHub()
    ws = FakeWS()
    await hub.register("space-a", ws)
    surface = PanelSurface(hub)

    await surface.post_result(
        "space-a",
        task_id="task-1",
        title="Analysis Done",
        summary="Found 3 anomalies in the dataset.",
        artifact_urls=["https://example.com/chart.png"],
    )

    assert ws.sent, "Expected at least one message"
    msg = json.loads(ws.sent[-1])
    assert msg["type"] == "result"
    assert msg["postToChat"] is True
    assert isinstance(msg["chatMessage"], str) and len(msg["chatMessage"]) > 0
    # The chat message leads with the summary and never prepends its own icon.
    assert msg["chatMessage"].startswith("Found 3 anomalies")
    assert "✅" not in msg["chatMessage"]


async def test_post_result_can_skip_chat_echo():
    """When the agent already posted to chat, the result card must not repost."""
    hub = PanelHub()
    ws = FakeWS()
    await hub.register("space-a", ws)
    surface = PanelSurface(hub)

    await surface.post_result(
        "space-a",
        task_id="task-1",
        title="✅ Post a message",
        summary='Posted: "one, two, three"',
        artifact_urls=[],
        post_to_chat=False,
    )

    msg = json.loads(ws.sent[-1])
    assert msg["postToChat"] is False


async def test_send_chat_message_broadcasts_verbatim():
    hub = PanelHub()
    ws = FakeWS()
    await hub.register("space-a", ws)
    surface = PanelSurface(hub)

    await surface.send_chat_message("space-a", "one, two, three")

    msg = json.loads(ws.sent[-1])
    assert msg["type"] == "chat"
    assert msg["message"] == "one, two, three"


async def test_post_artifact_is_image_sets_flag_and_url():
    hub = PanelHub()
    ws = FakeWS()
    await hub.register("space-a", ws)
    surface = PanelSurface(hub)

    await surface.post_artifact(
        "space-a",
        task_id="task-2",
        filename="chart.png",
        url="https://example.com/chart.png",
        caption="Monthly trend",
        is_image=True,
    )

    assert ws.sent, "Expected at least one message"
    msg = json.loads(ws.sent[-1])
    assert msg["type"] == "artifact"
    assert msg["isImage"] is True
    assert msg["url"] == "https://example.com/chart.png"
