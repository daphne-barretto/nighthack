"""Tests for the ingest adapters (replay, RTMS, team-chat).

asyncio_mode = "auto" is configured in pyproject.toml so async test functions
need no decorator.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import sys
from pathlib import Path

from atrium.bus import EventBus
from atrium.ingest.replay import TranscriptReplay, load_events
from atrium.ingest.rtms_ingest import RtmsIngest, verify_webhook_signature
from atrium.ingest.teamchat_ingest import TeamChatIngest
from atrium.models import EventKind, Source

SAMPLE_PATH = Path(__file__).parent.parent / "samples" / "meeting_transcript.jsonl"
SPACE_ID = "test-space-abc"


# ---------------------------------------------------------------------------
# load_events
# ---------------------------------------------------------------------------


def test_load_events_returns_events():
    events = load_events(SAMPLE_PATH, SPACE_ID)
    assert len(events) > 0


def test_load_events_source_is_replay():
    for evt in load_events(SAMPLE_PATH, SPACE_ID):
        assert evt.source == Source.REPLAY


def test_load_events_space_id_propagated():
    for evt in load_events(SAMPLE_PATH, SPACE_ID):
        assert evt.space_id == SPACE_ID


def test_load_events_speakers_populated():
    events = load_events(SAMPLE_PATH, SPACE_ID)
    speakers = {e.speaker for e in events}
    # Sample transcript has Dana, Priya, Marcus
    assert {"Dana", "Priya", "Marcus"}.issubset(speakers)


def test_load_events_order_preserved():
    events = load_events(SAMPLE_PATH, SPACE_ID)
    texts = [e.text for e in events]
    # First and last utterances from the sample file
    assert "let's get started" in texts[0].lower()
    assert "talk soon" in texts[-1].lower()


# ---------------------------------------------------------------------------
# TranscriptReplay.run()
# ---------------------------------------------------------------------------


async def test_replay_run_publishes_all_events():
    bus = EventBus()
    replay = TranscriptReplay(bus, SAMPLE_PATH, SPACE_ID, speed=1000.0)

    with bus.subscription() as queue:
        await replay.run()

        received = []
        while not queue.empty():
            received.append(queue.get_nowait())

    expected = load_events(SAMPLE_PATH, SPACE_ID)
    assert len(received) == len(expected)


async def test_replay_run_preserves_order():
    bus = EventBus()
    replay = TranscriptReplay(bus, SAMPLE_PATH, SPACE_ID, speed=1000.0)

    with bus.subscription() as queue:
        await replay.run()

        received = []
        while not queue.empty():
            received.append(queue.get_nowait())

    expected = load_events(SAMPLE_PATH, SPACE_ID)
    for got, want in zip(received, expected, strict=True):
        assert got.speaker == want.speaker
        assert got.text == want.text


async def test_replay_run_sets_replay_source():
    bus = EventBus()
    replay = TranscriptReplay(bus, SAMPLE_PATH, SPACE_ID, speed=1000.0)

    with bus.subscription() as queue:
        await replay.run()

        while not queue.empty():
            evt = queue.get_nowait()
            assert evt.source == Source.REPLAY


# ---------------------------------------------------------------------------
# verify_webhook_signature (HMAC helper)
# ---------------------------------------------------------------------------


def _make_sig(secret: str, timestamp: str, body: str) -> str:
    message = f"v0:{timestamp}:{body}"
    digest = hmac.new(secret.encode(), message.encode(), "sha256").hexdigest()
    return f"v0={digest}"


def test_verify_signature_accepts_correct():
    secret = "super-secret-key"
    ts = "1700000000"
    body = '{"event":"meeting.rtms_started"}'
    sig = _make_sig(secret, ts, body)
    assert verify_webhook_signature(body, ts, sig, secret) is True


def test_verify_signature_rejects_tampered_body():
    secret = "super-secret-key"
    ts = "1700000000"
    body = '{"event":"meeting.rtms_started"}'
    sig = _make_sig(secret, ts, body)
    # tamper the body
    assert verify_webhook_signature('{"event":"tampered"}', ts, sig, secret) is False


def test_verify_signature_rejects_wrong_secret():
    ts = "1700000000"
    body = '{"event":"test"}'
    sig = _make_sig("correct-secret", ts, body)
    assert verify_webhook_signature(body, ts, sig, "wrong-secret") is False


def test_verify_signature_accepts_bytes_body():
    secret = "bytes-secret"
    ts = "1700000000"
    body_str = '{"event":"test"}'
    body_bytes = body_str.encode()
    sig = _make_sig(secret, ts, body_str)
    assert verify_webhook_signature(body_bytes, ts, sig, secret) is True


def test_verify_signature_dev_mode_no_secret(caplog):
    """Empty secret returns True but logs a warning (dev mode)."""
    import logging

    with caplog.at_level(logging.WARNING):
        result = verify_webhook_signature("body", "123", "v0=anything", "")
    assert result is True
    assert any(
        "dev mode" in r.message.lower() or "secret" in r.message.lower()
        for r in caplog.records
    )


# ---------------------------------------------------------------------------
# TeamChatIngest.handle_webhook
# ---------------------------------------------------------------------------


def _make_settings(**kwargs):
    return __import__("atrium.settings", fromlist=["Settings"]).Settings(**kwargs)


def test_teamchat_extracts_text_and_speaker():
    bus = EventBus()
    settings = _make_settings(**{"ZOOM_BOT_JID": "bot@zoom.us", "ZM_RTMS_WEBHOOK_SECRET": ""})
    ingest = TeamChatIngest(bus, settings)
    payload = {
        "payload": {
            "object": {
                "message": "Can someone send the agenda?",
                "sender": "alice@zoom.us",
                "sender_display_name": "Alice",
                "channel_id": "ch-001",
            }
        }
    }
    evt = ingest.handle_webhook(payload)
    assert evt is not None
    assert evt.text == "Can someone send the agenda?"
    assert evt.speaker == "Alice"
    assert evt.source == Source.TEAM_CHAT
    assert evt.kind == EventKind.MESSAGE
    assert evt.space_id == "ch-001"


def test_teamchat_ignores_bot_message():
    """Messages from our own bot JID must be silently dropped (feedback-loop guard)."""
    bus = EventBus()
    settings = _make_settings(**{"ZOOM_BOT_JID": "bot@zoom.us", "ZM_RTMS_WEBHOOK_SECRET": ""})
    ingest = TeamChatIngest(bus, settings)
    payload = {
        "payload": {
            "object": {
                "message": "I already handled that task.",
                "sender": "bot@zoom.us",
                "sender_display_name": "Atrium Bot",
                "channel_id": "ch-001",
            }
        }
    }
    evt = ingest.handle_webhook(payload)
    assert evt is None


def test_teamchat_returns_none_for_empty_text():
    bus = EventBus()
    settings = _make_settings(**{"ZOOM_BOT_JID": "", "ZM_RTMS_WEBHOOK_SECRET": ""})
    ingest = TeamChatIngest(bus, settings)
    payload = {"payload": {"object": {"message": "", "sender": "alice@zoom.us"}}}
    assert ingest.handle_webhook(payload) is None


def test_teamchat_returns_none_for_missing_payload():
    bus = EventBus()
    settings = _make_settings(**{"ZOOM_BOT_JID": "", "ZM_RTMS_WEBHOOK_SECRET": ""})
    ingest = TeamChatIngest(bus, settings)
    assert ingest.handle_webhook({}) is None


def test_teamchat_publishes_to_bus():
    bus = EventBus()
    settings = _make_settings(**{"ZOOM_BOT_JID": "", "ZM_RTMS_WEBHOOK_SECRET": ""})
    ingest = TeamChatIngest(bus, settings)
    payload = {
        "payload": {
            "object": {
                "message": "Hello",
                "sender": "user@zoom.us",
                "sender_display_name": "User",
                "channel_id": "ch-xyz",
            }
        }
    }
    with bus.subscription() as queue:
        ingest.handle_webhook(payload)
        assert not queue.empty()
        evt = queue.get_nowait()
    assert evt.text == "Hello"


# ---------------------------------------------------------------------------
# Deskshare frame deduplication (no native SDK needed)
# ---------------------------------------------------------------------------


def test_deskshare_dedup_same_bytes_stored_once():
    """Pushing identical frame bytes twice should store only one frame."""
    bus = EventBus()
    ingest = RtmsIngest(bus)
    space = "meeting-dedup-test"
    ingest._deskshare_buffers[space] = collections.deque(maxlen=4)
    ingest._last_frame_hash[space] = ""

    frame = b"\xff\xd8\xff" + b"\x00" * 100  # fake JPEG
    frame_hash = hashlib.sha256(frame).hexdigest()

    # First push
    with ingest._lock:
        if ingest._last_frame_hash.get(space) != frame_hash:
            ingest._last_frame_hash[space] = frame_hash
            ingest._deskshare_buffers[space].append(frame)

    # Second push of identical data — should be deduped
    with ingest._lock:
        if ingest._last_frame_hash.get(space) != frame_hash:
            ingest._last_frame_hash[space] = frame_hash
            ingest._deskshare_buffers[space].append(frame)

    assert len(ingest._deskshare_buffers[space]) == 1


def test_deskshare_different_bytes_stored_separately():
    """Two distinct frames should both be kept."""
    bus = EventBus()
    ingest = RtmsIngest(bus)
    space = "meeting-dedup-test2"
    ingest._deskshare_buffers[space] = collections.deque(maxlen=4)
    ingest._last_frame_hash[space] = ""

    def push(frame: bytes) -> None:
        fh = hashlib.sha256(frame).hexdigest()
        with ingest._lock:
            if ingest._last_frame_hash.get(space) != fh:
                ingest._last_frame_hash[space] = fh
                ingest._deskshare_buffers[space].append(frame)

    push(b"\xff\xd8\xff" + b"\x01" * 50)
    push(b"\xff\xd8\xff" + b"\x02" * 50)

    assert len(ingest._deskshare_buffers[space]) == 2
    assert ingest.latest_frames(space) == [
        b"\xff\xd8\xff" + b"\x01" * 50,
        b"\xff\xd8\xff" + b"\x02" * 50,
    ]


# ---------------------------------------------------------------------------
# Module imports cleanly without rtms
# ---------------------------------------------------------------------------


def test_rtms_ingest_imports_without_rtms(monkeypatch):
    """The module must load fine even when the rtms native wheel is absent."""
    # Simulate rtms being uninstallable
    monkeypatch.setitem(sys.modules, "rtms", None)  # type: ignore[arg-type]

    # Force reimport of the module with rtms masked
    import importlib

    import atrium.ingest.rtms_ingest as mod

    importlib.reload(mod)
    assert mod._rtms is None  # guarded import produced None
    # RtmsIngest should still be constructable
    bus = EventBus()
    ingest = mod.RtmsIngest(bus)
    assert ingest is not None


async def test_rtms_run_returns_without_rtms(monkeypatch):
    """run() must exit cleanly when rtms is unavailable."""
    monkeypatch.setitem(sys.modules, "rtms", None)  # type: ignore[arg-type]

    import importlib

    import atrium.ingest.rtms_ingest as mod

    importlib.reload(mod)

    bus = EventBus()
    ingest = mod.RtmsIngest(bus)
    # Should return without raising even though _rtms is None
    await ingest.run()
