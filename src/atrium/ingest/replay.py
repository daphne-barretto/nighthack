"""Replay adapter: replays a JSONL transcript file as ConversationEvents.

This is the primary demo/dev path — it makes the entire Atrium pipeline
testable with zero Zoom provisioning.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from atrium.bus import EventBus
from atrium.models import ConversationEvent, EventKind, Source

log = logging.getLogger(__name__)

# A single sleep is clamped to this value so a malformed file can't hang the demo.
_MAX_SLEEP_S: float = 10.0


def load_events(path: Path, space_id: str) -> list[ConversationEvent]:
    """Parse *path* (JSONL) and return a list of ConversationEvents.

    Pure function — no I/O side effects beyond reading the file.
    Each line must be a JSON object with keys: speaker, text, offset_ms, kind.
    """
    events: list[ConversationEvent] = []
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            data = json.loads(raw)
            kind_str = data.get("kind", "utterance").lower()
            kind = EventKind.MESSAGE if kind_str == "message" else EventKind.UTTERANCE
            events.append(
                ConversationEvent(
                    source=Source.REPLAY,
                    kind=kind,
                    speaker=data.get("speaker", "unknown"),
                    text=data.get("text", ""),
                    space_id=space_id,
                )
            )
    return events


class TranscriptReplay:
    """Replay a JSONL transcript file onto the EventBus at configurable speed.

    ``speed=1.0``  runs at wall-clock pace.
    ``speed=10.0`` runs a 3-minute meeting in 18 seconds.
    """

    def __init__(
        self,
        bus: EventBus,
        path: Path,
        space_id: str,
        speed: float = 1.0,
    ) -> None:
        self._bus = bus
        self._path = path
        self._space_id = space_id
        self._speed = max(speed, 1e-6)  # guard against division by zero

    async def run(self) -> None:
        """Replay events, honoring inter-event gaps scaled by *speed*."""
        lines: list[dict] = []
        with self._path.open(encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    lines.append(json.loads(raw))
                except json.JSONDecodeError:
                    log.warning("skipping malformed JSONL line: %r", raw)

        prev_offset_ms = 0
        for data in lines:
            offset_ms = int(data.get("offset_ms", 0))
            gap_ms = max(offset_ms - prev_offset_ms, 0)
            prev_offset_ms = offset_ms

            sleep_s = min(gap_ms / 1000.0 / self._speed, _MAX_SLEEP_S)
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)

            kind_str = data.get("kind", "utterance").lower()
            kind = EventKind.MESSAGE if kind_str == "message" else EventKind.UTTERANCE
            evt = ConversationEvent(
                source=Source.REPLAY,
                kind=kind,
                speaker=data.get("speaker", "unknown"),
                text=data.get("text", ""),
                space_id=self._space_id,
            )
            self._bus.publish_nowait(evt)
