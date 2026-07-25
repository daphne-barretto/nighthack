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
        # Guard against bad ingest clocks (e.g. µs treated as ms): if the event
        # timestamp is in the future, treat "now" as the quiet reference.
        last = self._last_event_ts_ms
        if last > now_ms:
            last = now_ms
        elapsed_ms = now_ms - last
        return elapsed_ms >= int(quiet_seconds * 1000)

    def mark_analyzed(self) -> None:
        """Snapshot current total so the next trigger requires genuinely new input."""
        self._total_analyzed = self._total_substantive

    def has_unanalyzed(self) -> bool:
        return self._total_substantive > self._total_analyzed

    def unanalyzed_count(self) -> int:
        return max(0, self._total_substantive - self._total_analyzed)

    def transcript_for_detection(self, *, context: int = 8) -> str:
        """Render the unanalyzed tail for extraction, with prior lines as labelled context.

        Sending the whole window every pass made the LLM re-extract requests it had
        already handled (dedupe only catches identical titles, and the model rephrases).
        Only the new lines are eligible; a few older lines are included purely so
        pronouns and references resolve.
        """
        events = list(self._buf)
        new_count = min(self.unanalyzed_count(), len(events))
        if new_count <= 0:
            return ""
        split = len(events) - new_count
        lines: list[str] = []
        old = events[max(0, split - context) : split]
        if old:
            lines.append(
                "[Context — these lines were ALREADY handled in a previous pass. "
                "Do NOT extract action items from them:]"
            )
            lines.extend(f"{e.speaker}: {e.text}" for e in old)
            lines.append("[New speech — extract action items ONLY from the lines below:]")
        lines.extend(f"{e.speaker}: {e.text}" for e in events[split:])
        return "\n".join(lines)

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
