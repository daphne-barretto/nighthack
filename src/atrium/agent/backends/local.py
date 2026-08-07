"""A deterministic, network-free backend.

Its job is to make the rest of Atrium testable. The orchestrator has a lot of
interesting behaviour — routing, queueing, veto windows, artifact delivery,
guard enforcement — and none of it should need a credential or a model round
trip to exercise. This backend answers instantly, writes a real file when asked
for one, and emits the same event shape as the real backends.

It is also a usable fallback: with no credentials at all, Atrium still boots,
still listens, and still says something honest into the meeting rather than
going silent.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .base import (
    AgentBackend,
    AgentEvent,
    BackendHealth,
    EventKind,
    Guard,
)

_NUMBERS = re.compile(r"-?\d+(?:\.\d+)?")


class LocalBackend(AgentBackend):
    """Answers from arithmetic and canned text; writes real files for charts."""

    name = "local"

    def __init__(self, *, answer: str | None = None) -> None:
        # Tests that only care about plumbing can pin the response.
        self._fixed = answer
        self.calls: list[tuple[str, str]] = []

    async def start(self) -> None:  # noqa: D102
        return None

    async def close(self) -> None:  # noqa: D102
        return None

    async def health(self) -> BackendHealth:
        return BackendHealth(self.name, True, "deterministic, no network")

    async def answer(
        self,
        prompt: str,
        *,
        system: str,
        model: str | None = None,
        timeout: float = 25.0,
    ) -> str:
        self.calls.append(("answer", prompt))
        if self._fixed is not None:
            return self._fixed

        # Enough arithmetic to make the fast path demonstrably end-to-end
        # without a model: "what is 12 percent of 4800" is the canonical case.
        lowered = prompt.lower()
        numbers = [float(n) for n in _NUMBERS.findall(lowered)]
        if "percent" in lowered or "%" in lowered:
            if len(numbers) >= 2:
                return _trim(numbers[0] / 100.0 * numbers[1])
        if len(numbers) >= 2:
            if any(w in lowered for w in (" plus ", " sum ", " total ", " add ")):
                return _trim(sum(numbers))
            if any(w in lowered for w in (" times ", " multiplied ", " product ")):
                result = 1.0
                for n in numbers:
                    result *= n
                return _trim(result)
        return "I can't answer that without a model backend configured."

    async def run(  # type: ignore[override]
        self,
        prompt: str,
        *,
        workspace: Path,
        system: str,
        model: str | None = None,
        allowed_tools: list[str] | None = None,
        mcp_servers: dict[str, Any] | None = None,
        guard: Guard | None = None,
        budget_seconds: float = 240.0,
    ) -> AsyncIterator[AgentEvent]:
        self.calls.append(("run", prompt))
        workspace.mkdir(parents=True, exist_ok=True)
        yield AgentEvent(EventKind.STARTED, meta={"workspace": str(workspace)})

        # Produce a genuine artifact so harvesting, delivery and dedupe are all
        # exercised by tests rather than mocked around.
        name = "chart.txt" if _wants_chart(prompt) else "notes.txt"
        target = workspace / name

        if guard is not None:
            decision = guard("Write", {"file_path": str(target)})
            if not decision.allow:
                yield AgentEvent(
                    EventKind.ERROR, text=f"blocked: {decision.reason}", ok=False
                )
                return

        yield AgentEvent(EventKind.TOOL_START, tool="Write", detail=name)
        numbers = _NUMBERS.findall(prompt)
        body = ", ".join(numbers) if numbers else prompt.strip()
        target.write_text(f"{body}\n", encoding="utf-8")
        yield AgentEvent(EventKind.TOOL_END, tool="Write", ok=True)

        summary = f"Wrote {name}."
        yield AgentEvent(EventKind.MESSAGE, text=summary)
        yield AgentEvent(EventKind.RESULT, text=summary, meta={"cost_usd": 0.0})


def _wants_chart(prompt: str) -> bool:
    return bool(re.search(r"\b(chart|plot|graph|figure)\b", prompt, re.IGNORECASE))


def _trim(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"
