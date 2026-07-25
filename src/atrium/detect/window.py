from __future__ import annotations

import collections
import time
from collections.abc import Callable

from ..models import ConversationEvent


class ConversationWindow:
    """Pure, side-effect-free rolling buffer used as the detection trigger."""

    def __init__(
        self,
        space_id: str,
        max_size: int = 60,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self.space_id = space_id
        self._buf: collections.deque[ConversationEvent] = collections.deque(maxlen=max_size)
        # Timestamp of the most recent event (any kind) — governs quiet-time.
        self._last_event_ts_ms: int | None = None
        # Ever-increasing count of substantive events added and analyzed.
        self._total_substantive: int = 0
        self._total_analyzed: int = 0
        self._time_fn = time_fn or time.time

    def add(self, event: ConversationEvent) -> None:
        # Update quiet-time clock for ALL events (even backchannel "yeah"s count
        # as evidence that someone is still speaking).
        self._last_event_ts_ms = event.ts
        if event.is_substantive():
            self._buf.append(event)
            self._total_substantive += 1

    def should_detect(
        self,
        *,
        quiet_seconds: float,
        max_events: int,
        now: int | None = None,
    ) -> bool:
        """Return True when the window is ready for an LLM extraction pass."""
        new_count = self._total_substantive - self._total_analyzed
        if new_count <= 0:
            return False

        # Long monologue: don't wait forever for a natural pause.
        if new_count >= max_events:
            return True

        # Natural pause: humans stopped talking — a good moment to act.
        if self._last_event_ts_ms is None:
            return False
        now_ms = now if now is not None else int(self._time_fn() * 1000)
        elapsed_ms = now_ms - self._last_event_ts_ms
        return elapsed_ms >= int(quiet_seconds * 1000)

    def mark_analyzed(self) -> None:
        """Snapshot current total so the next trigger requires genuinely new input."""
        self._total_analyzed = self._total_substantive

    def transcript(self, limit: int | None = None) -> str:
        """Render buffered events as 'Speaker: text' lines, most recent last."""
        events = list(self._buf)
        if limit is not None:
            events = events[-limit:]
        return "\n".join(f"{e.speaker}: {e.text}" for e in events)

    def recent_speakers(self) -> list[str]:
        """Unique speakers in buffer order (first appearance wins)."""
        seen: set[str] = set()
        result: list[str] = []
        for e in self._buf:
            if e.speaker not in seen:
                seen.add(e.speaker)
                result.append(e.speaker)
        return result
