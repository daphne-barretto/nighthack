"""The seam between Atrium and whichever agent SDK is actually executing work.

Atrium started life welded to one SDK, and when that SDK's credential expired the
entire product went silent — detection, agents, everything — with no fallback and
no diagnostic. This module exists so that never happens again: the orchestrator
talks to :class:`AgentBackend`, and swapping the engine underneath is a config
change rather than a rewrite.

Two verbs, because Atrium has two genuinely different jobs:

``answer``
    One turn, no tools, no workspace. This is the sub-five-second path that makes
    a spoken question feel answered rather than dispatched. It returns a string.

``run``
    The agentic path: a sandboxed working directory, real tools, many turns. It
    yields :class:`AgentEvent` so the panel can show progress while it happens,
    because a silent twenty seconds reads as broken no matter how good the result.

Backends normalize their native event streams into ``AgentEvent``, so the
orchestrator never learns which SDK produced a tool call.
"""

from __future__ import annotations

import abc
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

__all__ = [
    "AgentBackend",
    "AgentEvent",
    "EventKind",
    "GuardDecision",
    "Guard",
    "BackendHealth",
    "BackendUnavailable",
]


class BackendUnavailable(RuntimeError):
    """The backend cannot run — usually a missing or expired credential.

    Raised eagerly at startup rather than swallowed at call time, because a
    backend that fails silently is exactly how a dead token went unnoticed.
    """


class EventKind(StrEnum):
    STARTED = "started"
    """First event of a run. ``meta['workspace']`` is the directory actually used.

    A warm pooled client is already bound to a working directory, so the backend
    tells the caller where the work will land rather than the caller dictating it.
    """

    DELTA = "delta"
    """A chunk of assistant text as it is generated."""

    MESSAGE = "message"
    """A complete assistant message."""

    TOOL_START = "tool_start"
    TOOL_END = "tool_end"

    RESULT = "result"
    """Terminal. Carries the final text and cost/usage metadata."""

    ERROR = "error"
    """Terminal. Something went wrong; ``text`` explains it."""


@dataclass(slots=True)
class AgentEvent:
    kind: EventKind
    text: str = ""
    tool: str = ""
    detail: str = ""
    ok: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.kind in (EventKind.RESULT, EventKind.ERROR)


@dataclass(slots=True)
class GuardDecision:
    """The answer to "may the agent do this?"."""

    allow: bool
    reason: str = ""

    @classmethod
    def yes(cls) -> GuardDecision:
        return cls(True)

    @classmethod
    def no(cls, reason: str) -> GuardDecision:
        return cls(False, reason)


# Called with (tool_name, tool_input). Must be cheap and must never raise —
# a guard that throws has to fail closed, and backends enforce that.
Guard = Callable[[str, dict[str, Any]], GuardDecision]


@dataclass(slots=True)
class BackendHealth:
    name: str
    ok: bool
    detail: str = ""
    model: str = ""

    def __str__(self) -> str:
        mark = "ok" if self.ok else "FAILED"
        suffix = f" — {self.detail}" if self.detail else ""
        return f"{self.name}: {mark}{suffix}"


class AgentBackend(abc.ABC):
    """What the orchestrator needs from an agent SDK."""

    #: Stable identifier used by ``ATRIUM_AGENT_BACKEND``.
    name: str = "base"

    # -- lifecycle ----------------------------------------------------------

    @abc.abstractmethod
    async def start(self) -> None:
        """Pay every fixed cost now, at daemon boot, not on the first request.

        Implementations should establish whatever warm processes or connections
        they need here. Raise :class:`BackendUnavailable` if the backend cannot
        work — callers surface that loudly rather than discovering it mid-meeting.
        """

    @abc.abstractmethod
    async def close(self) -> None: ...

    @abc.abstractmethod
    async def health(self) -> BackendHealth:
        """Cheap liveness probe, safe to call from an HTTP handler."""

    # -- the two jobs -------------------------------------------------------

    @abc.abstractmethod
    async def answer(
        self,
        prompt: str,
        *,
        system: str,
        model: str | None = None,
        timeout: float = 25.0,
    ) -> str:
        """One turn, no tools. Returns the assistant's text.

        Must not touch the filesystem and must not take a working directory:
        this path exists precisely because spinning up a workspace is what made
        answering a question feel like filing a ticket.
        """

    @abc.abstractmethod
    def run(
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
        """Run an agentic task in *workspace*, yielding progress as it happens.

        The iterator always ends with exactly one terminal event (``RESULT`` or
        ``ERROR``), so callers can drive it with a plain ``async for`` and trust
        that the loop terminates.
        """
