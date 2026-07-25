"""Core domain models shared by every surface, ingest adapter and agent.

The central idea: everything a human says — whether spoken in a Zoom meeting, typed
into in-meeting chat, or posted in Team Chat — collapses into a single
:class:`ConversationEvent`. Detection and the agent runner never learn which surface
an utterance came from, so adding a surface is an adapter, not a fork.
"""

from __future__ import annotations

import time
import uuid
from enum import StrEnum

from pydantic import BaseModel, Field


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def now_ms() -> int:
    return int(time.time() * 1000)


class Source(StrEnum):
    """Where a conversation event originated."""

    MEETING_TRANSCRIPT = "meeting_transcript"
    MEETING_CHAT = "meeting_chat"
    TEAM_CHAT = "team_chat"
    REPLAY = "replay"


class EventKind(StrEnum):
    UTTERANCE = "utterance"
    MESSAGE = "message"
    SYSTEM = "system"


class ConversationEvent(BaseModel):
    """A single normalized thing a human said, from any surface."""

    id: str = Field(default_factory=lambda: _new_id("evt"))
    space_id: str
    source: Source
    kind: EventKind = EventKind.UTTERANCE
    speaker: str = "unknown"
    speaker_id: str | None = None
    text: str = ""
    ts: int = Field(default_factory=now_ms)

    def is_substantive(self) -> bool:
        """Filter out backchannel noise that would otherwise trigger detection."""
        stripped = self.text.strip()
        if len(stripped) < 3:
            return False
        return stripped.lower() not in _BACKCHANNEL


_BACKCHANNEL = {
    "yeah",
    "yep",
    "yes",
    "no",
    "nope",
    "ok",
    "okay",
    "mhm",
    "mm",
    "uh",
    "um",
    "right",
    "sure",
    "cool",
    "nice",
    "thanks",
    "thank you",
    "exactly",
    "got it",
}


class ActionItem(BaseModel):
    """Something the agent believes a human asked for."""

    id: str = Field(default_factory=lambda: _new_id("ai"))
    space_id: str
    title: str
    brief: str
    requester: str = "unknown"
    confidence: float = 0.0
    evidence_quotes: list[str] = Field(default_factory=list)
    created_at: int = Field(default_factory=now_ms)

    def dedupe_key(self) -> str:
        """Normalized title used to suppress near-duplicate proposals."""
        return " ".join(sorted(_significant_words(self.title)))


_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "for", "in", "on", "with", "from",
    "our", "we", "us", "it", "that", "this", "please", "can", "could", "should",
    "would", "make", "do", "get", "let", "lets", "need", "want",
}


def _significant_words(text: str) -> set[str]:
    words = {w.strip(".,!?;:'\"()").lower() for w in text.split()}
    return {w for w in words if w and w not in _STOPWORDS and len(w) > 2}


class TaskStatus(StrEnum):
    PROPOSED = "proposed"
    CANCELLED = "cancelled"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"


TERMINAL_STATUSES = {
    TaskStatus.CANCELLED,
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.STOPPED,
}


class Task(BaseModel):
    """An action item that has been (or is about to be) handed to an agent."""

    id: str = Field(default_factory=lambda: _new_id("task"))
    space_id: str
    action_item_id: str
    title: str
    brief: str
    status: TaskStatus = TaskStatus.PROPOSED
    session_id: str | None = None
    thread_id: str | None = None
    meeting_uuid: str | None = None
    workspace: str | None = None
    summary: str | None = None
    created_at: int = Field(default_factory=now_ms)
    updated_at: int = Field(default_factory=now_ms)

    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


class Artifact(BaseModel):
    """A file the agent produced that should be delivered back to the humans."""

    id: str = Field(default_factory=lambda: _new_id("art"))
    task_id: str
    path: str
    filename: str
    content_hash: str
    caption: str = ""
    size: int = 0
    delivered: bool = False
    created_at: int = Field(default_factory=now_ms)

    @property
    def is_image(self) -> bool:
        return self.filename.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"))


class Space(BaseModel):
    """A durable conversational place: a Team Chat channel and/or a live meeting."""

    id: str
    label: str = ""
    channel_jid: str | None = None
    meeting_uuid: str | None = None
    meeting_live: bool = False
    created_at: int = Field(default_factory=now_ms)


class DeskshareFrame(BaseModel):
    """A screen-share still, published on the same bus as conversation events.

    Lives here rather than in the orchestrator so ingest can publish one without
    importing the orchestrator (which would be a cycle).
    """

    model_config = {"arbitrary_types_allowed": True}

    space_id: str
    data: bytes
    ts: int = Field(default_factory=now_ms)
