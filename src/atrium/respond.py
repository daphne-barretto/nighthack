"""The sub-five-second path.

Most of what people ask for out loud in a meeting is not a deliverable. It is a
number, a name, a date, a recap of something said ten minutes ago. Routing those
through an agent — workspace, tool loop, artifact harvest — cost thirty seconds
and produced a file nobody wanted.

This module answers them directly: one model turn, no tools, no filesystem, with
the relevant slice of the conversation supplied as context. Measured end to end
at roughly 1.1-1.9s warm.

The important subtlety is knowing when *not* to. A question that genuinely needs
a tool ("what's in the CSV Priya shared?") must not be guessed at. The model is
instructed to emit a single escalation token instead of inventing an answer, and
:class:`Responder` turns that into a handoff to the agent path. Escalating costs
one cheap round trip; a confidently wrong answer in front of the whole meeting
costs much more.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .agent.backends.base import AgentBackend
from .settings import Settings
from .store import Store

log = logging.getLogger(__name__)

__all__ = ["Answer", "Responder", "ESCALATE_TOKEN"]

ESCALATE_TOKEN = "NEEDS_TOOLS"

_ESCALATE_RE = re.compile(rf"^\s*{ESCALATE_TOKEN}\s*:?\s*(?P<why>.*)$", re.IGNORECASE)

_SYSTEM = """You are Atrium, an agent sitting in a live Zoom meeting. Someone just \
asked you something out loud and the whole room is waiting.

Answer the question itself, in one or two short sentences. This goes straight into \
the meeting chat, so:
- Lead with the answer. No preamble, no "Sure!", no restating the question.
- A number question gets a number. A name question gets names.
- Never mention being an AI, never describe your process, never apologise.
- Plain text only. No markdown headers, no bullet lists unless you are literally \
listing several items.

You have the recent conversation as context. Use it to resolve "that", "it", "the \
numbers we just discussed". If someone stated figures out loud, those figures are \
your data.

If — and only if — answering genuinely requires reading a file, running code, \
searching the web, or touching an external system, reply with exactly:

{token}: <five words on what is needed>

Do not use that escape hatch for anything you can answer from the conversation or \
from general knowledge. Arithmetic, recall, definitions and summarising what was \
said are all things you answer directly."""


@dataclass(slots=True)
class Answer:
    """What came back from the fast path."""

    text: str = ""
    escalate: bool = False
    reason: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.text) and not self.escalate


class Responder:
    def __init__(
        self,
        backend: AgentBackend,
        store: Store,
        settings: Settings,
    ) -> None:
        self._backend = backend
        self._store = store
        self._settings = settings

    async def answer(self, space_id: str, request: str, *, context_lines: int = 30) -> Answer:
        """Answer *request* using recent conversation in *space_id* as context."""
        if not request.strip():
            return Answer(escalate=True, reason="empty request")

        context = await self._context(space_id, limit=context_lines)
        prompt = (
            f"Recent conversation:\n{context}\n\n---\n\nThe request: {request}"
            if context
            else f"The request: {request}"
        )

        try:
            raw = await self._backend.answer(
                prompt,
                system=_SYSTEM.format(token=ESCALATE_TOKEN),
                model=None,
                timeout=float(self._settings.answer_budget_seconds),
            )
        except TimeoutError:
            log.warning("answer path timed out for %s", space_id)
            return Answer(escalate=True, reason="answer timed out")
        except Exception:
            log.exception("answer path failed for %s", space_id)
            return Answer(escalate=True, reason="answer path failed")

        return parse_answer(raw)

    async def _context(self, space_id: str, *, limit: int) -> str:
        try:
            events = await self._store.recent_events(space_id, limit=limit)
        except Exception:
            log.exception("could not load conversation context for %s", space_id)
            return ""
        return "\n".join(f"{e.speaker}: {e.text}" for e in events if e.text.strip())


def parse_answer(raw: str) -> Answer:
    """Turn raw model output into an :class:`Answer`.

    Kept separate from the I/O so the escalation contract can be tested without
    a backend.
    """
    text = (raw or "").strip()
    if not text:
        return Answer(escalate=True, reason="empty response")

    # The token is only meaningful at the very start. A model that merely
    # *mentions* needing tools mid-sentence has still produced an answer.
    first_line = text.splitlines()[0]
    if match := _ESCALATE_RE.match(first_line):
        why = match.group("why").strip() or "needs tools"
        return Answer(escalate=True, reason=why)

    return Answer(text=_tidy(text))


_FENCE = re.compile(r"^```[a-zA-Z]*\n(.*)\n```$", re.DOTALL)


def _tidy(text: str) -> str:
    """Strip artefacts that look wrong pasted into a chat window."""
    if match := _FENCE.match(text.strip()):
        text = match.group(1)
    # Leading markdown headers read as shouting in a chat message.
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    return text.strip()
