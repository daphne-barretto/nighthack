from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable

from copilot import CopilotClient, PermissionHandler
from copilot.session_events import AssistantMessageData

from ..models import ActionItem, ConversationEvent, now_ms
from ..settings import Settings, get_settings
from .window import ConversationWindow

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """
You identify work that an autonomous agent should start RIGHT NOW, based on what people
just said in a meeting or chat.

Context you must internalise: an agent with a real computer (shell, filesystem, network,
Python, plotting libraries) is standing by. When someone in this conversation asks for a
deliverable, that agent does it immediately and posts the result back into the conversation.
It does this *instead of* the human having to go do it later. So work a participant
volunteered to do later ("sure, I'll have it by Wednesday") is EXACTLY the work to capture —
the entire point is that nobody has to wait until Wednesday.

Return STRICT JSON, no prose, no markdown fences:
{"action_items": [{"title": "...", "brief": "...", "requester": "...", "confidence": 0.0-1.0,
"evidence_quotes": ["..."]}]}

Fields:
- title: short imperative phrase, e.g. "Plot Q3 weekly results by cohort"
- brief: a self-contained instruction for an agent that has NOT seen the conversation.
  Restate every detail needed to do the job: what to produce, the data or numbers mentioned,
  what "it"/"that" refers to, file names, URLs, formatting requests. If concrete figures were
  spoken aloud, include them — they may be the only data the agent has.
- requester: who asked for it ("unknown" if unclear)
- confidence: 0.0-1.0. Use >0.8 when someone clearly asked for a specific deliverable.
- evidence_quotes: 1-3 verbatim quotes supporting the item

DO capture:
- A direct request for a deliverable ("could you plot...", "can you write up...")
- Work someone agreed to do later — the agent does it now instead
- Requests where the data was described in conversation rather than by file path; the agent
  can work from the numbers stated, or ask a follow-up question in the conversation

Do NOT capture:
- Pure discussion, opinions, or brainstorming with no request
- Hypotheticals ("we could maybe...", "it would be nice if...")
- Scheduling, status checks, social chatter
- Physical-world tasks a software agent cannot perform (e.g. manually touching lab hardware)
- Work already finished
- Duplicates: if the same deliverable is discussed several times, emit it ONCE

Prefer emitting a well-specified item over staying silent, but never invent a request that
nobody made.

---
EXAMPLE 1 - request assigned to a human, with figures stated aloud:
Transcript:
Priya: In Q3 - weeks seven through twelve - cohort A is at 82 percent, B is at 61, and C is
around 74.
Dana: We should visualize this before the review. Priya, could you plot the Q3 weekly results
for all three cohorts from the CSV? Just a line chart would be great.
Priya: Yeah, I can do that. I'll have it ready by Wednesday morning.

Response:
{"action_items": [{"title": "Plot Q3 weekly results by cohort",
"brief": "Produce a line chart of Q3 weekly results (weeks 7-12) for three cohorts, one line
per cohort, from the experiment CSV. Q3 figures mentioned: cohort A ~82 percent, cohort B ~61
percent, cohort C ~74 percent. Label the axes and cohorts clearly and save it as a PNG. It is
for a review meeting on Thursday.", "requester": "Dana", "confidence": 0.9,
"evidence_quotes": ["Priya, could you plot the Q3 weekly results for all three cohorts from
the CSV? Just a line chart would be great."]}]}

---
EXAMPLE 2 - hypothetical discussion, no request:
Transcript:
Carol: I wonder if we should switch to TypeScript at some point.
Dave: Maybe. It might help with the type-safety issues we keep running into.
Carol: Yeah, something to think about.

Response:
{"action_items": []}

---
EXAMPLE 3 - physical task mixed with a documentation request:
Transcript:
Marcus: The fix is a config flag, but every one of the fourteen lab units needs to be touched
manually. I can do that this week.
Dana: Let's document the calibration fix in the lab runbook. Marcus, can you add a section
once you've done the updates?

Response:
{"action_items": [{"title": "Document calibration fix in lab runbook",
"brief": "Add a section to the lab runbook documenting the sensor calibration fix. The root
cause was a firmware update on the lab units; the fix is a configuration flag that must be
applied to each of the fourteen units manually. Include the symptom, root cause, the config
flag fix, and how to verify it, so the issue is not missed in future.",
"requester": "Dana", "confidence": 0.85,
"evidence_quotes": ["Let's document the calibration fix in the lab runbook.",
"Marcus, can you add a section once you've done the updates?"]}]}
""".strip()

# ---------------------------------------------------------------------------
# Pure JSON parsing helper
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_balanced(text: str, start: int, open_ch: str, close_ch: str) -> str | None:
    """Return the substring from `start` through the matching closing bracket, or None."""
    depth = 0
    for i, ch in enumerate(text[start:], start):
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def parse_action_items(raw: str, space_id: str) -> list[ActionItem]:
    """
    Parse raw LLM output into ActionItems. Never raises; returns [] on any error.
    Handles: clean JSON, markdown-fenced JSON, JSON with leading prose, bare list.
    """
    if not raw or not raw.strip():
        return []

    text = raw.strip()

    # Strip markdown fences first (takes priority over brace-matching)
    fence_match = _FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    # Locate outermost JSON structure
    obj_start = text.find("{")
    arr_start = text.find("[")

    data: object = None

    # Try object first if it appears before any bare array
    if obj_start != -1 and (arr_start == -1 or obj_start < arr_start):
        chunk = _extract_balanced(text, obj_start, "{", "}")
        if chunk:
            try:
                data = json.loads(chunk)
            except json.JSONDecodeError:
                pass

    # Fall back to bare top-level list
    if data is None and arr_start != -1:
        chunk = _extract_balanced(text, arr_start, "[", "]")
        if chunk:
            try:
                data = json.loads(chunk)
            except json.JSONDecodeError:
                pass

    if data is None:
        log.warning("parse_action_items: could not parse JSON from %r", raw[:300])
        return []

    # Normalize shape
    if isinstance(data, list):
        items_raw = data
    elif isinstance(data, dict):
        items_raw = data.get("action_items", [])
        if not isinstance(items_raw, list):
            log.warning("parse_action_items: 'action_items' is not a list")
            return []
    else:
        return []

    result: list[ActionItem] = []
    for entry in items_raw:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title", "")).strip()
        brief = str(entry.get("brief", "")).strip()
        if not title or not brief:
            continue
        try:
            confidence = float(entry.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        requester = str(entry.get("requester", "unknown")).strip() or "unknown"
        evidence = entry.get("evidence_quotes", [])
        evidence = [str(q) for q in evidence if q] if isinstance(evidence, list) else []
        result.append(
            ActionItem(
                space_id=space_id,
                title=title,
                brief=brief,
                requester=requester,
                confidence=confidence,
                evidence_quotes=evidence,
            )
        )

    return result


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------

_TWO_HOURS_MS = 2 * 60 * 60 * 1000

# Upper bound on Copilot client start + session creation. The first call may
# have to launch the CLI runtime, so this is generous — but never unbounded.
_SETUP_TIMEOUT_S = 90.0


def _with_known_items(transcript: str, titles: list[str]) -> str:
    """Append already-captured titles so the model stops re-proposing the same work.

    The deterministic dedupe downstream only catches identical wording, so the model
    has to be told explicitly; a reworded repeat would otherwise sail straight through.
    """
    if not titles:
        return transcript
    listed = "\n".join(f"- {t}" for t in titles)
    return (
        f"{transcript}\n\n"
        "---\n"
        "ALREADY CAPTURED — these were extracted from earlier in this same conversation "
        "and are already being handled. Do NOT emit them again, even reworded or split "
        "differently. Emit only genuinely new requests:\n"
        f"{listed}"
    )


class ActionItemDetector:
    def __init__(
        self,
        store: object,
        bus: object | None = None,
        settings: Settings | None = None,
        extract_fn: Callable[[str], Awaitable[str]] | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._settings = settings or get_settings()
        self._extract_fn: Callable[[str], Awaitable[str]] = (
            extract_fn if extract_fn is not None else self._real_extract
        )
        self._windows: dict[str, ConversationWindow] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # Lazily created only when the real Copilot path is used.
        self._client: CopilotClient | None = None

    async def offer(self, event: ConversationEvent) -> list[ActionItem]:
        """Feed one event; returns any new ActionItems detected (may be empty)."""
        space_id = event.space_id

        window = self._windows.setdefault(
            space_id,
            ConversationWindow(space_id, max_size=self._settings.window_size),
        )
        window.add(event)

        if not window.should_detect(
            quiet_seconds=self._settings.quiet_seconds,
            max_events=self._settings.max_events_before_detect,
        ):
            return []

        lock = self._locks.setdefault(space_id, asyncio.Lock())

        # Skip if another extraction is already running for this space.
        if lock.locked():
            return []

        async with lock:
            # Mark before extraction so events arriving during the async call
            # accumulate for the next cycle rather than being lost.
            transcript = window.transcript()
            window.mark_analyzed()

            # The window is cumulative while the trigger is incremental: each pass re-sends
            # conversation that earlier passes already mined. Left alone the model happily
            # re-emits the same request in fresh wording, which slips past the exact-match
            # dedupe below and spawns a second agent for work already underway.
            since_ms = now_ms() - _TWO_HOURS_MS
            try:
                known_titles = await self._store.recent_action_item_titles(
                    space_id, since_ms=since_ms
                )
            except Exception:
                log.exception("could not fetch known titles for space %s", space_id)
                known_titles = []

            try:
                raw = await self._extract_fn(_with_known_items(transcript, known_titles))
            except Exception:
                log.exception("extraction failed for space %s", space_id)
                return []

            items = parse_action_items(raw, space_id)

            # 1. Confidence filter
            items = [i for i in items if i.confidence >= self._settings.min_confidence]

            # 2. Dedupe against recent items already in store (2-hour window)
            try:
                recent_keys = await self._store.recent_dedupe_keys(space_id, since_ms=since_ms)
            except Exception:
                log.exception("could not fetch dedupe keys for space %s", space_id)
                recent_keys = set()
            items = [i for i in items if i.dedupe_key() not in recent_keys]

            # 3. Dedupe within this batch
            seen: set[str] = set()
            deduped: list[ActionItem] = []
            for item in items:
                key = item.dedupe_key()
                if key not in seen:
                    seen.add(key)
                    deduped.append(item)
            items = deduped

            # Persist and publish
            for item in items:
                try:
                    await self._store.add_action_item(item)
                except Exception:
                    log.exception("could not persist action item %s", item.id)
                if self._bus is not None:
                    self._bus.publish_nowait(item)

            return items

    async def close(self) -> None:
        """Tear down the Copilot client if one was created."""
        if self._client is not None:
            try:
                await self._client.stop()
            except Exception:
                log.exception("error stopping CopilotClient")
            self._client = None

    # ------------------------------------------------------------------
    # Real (Copilot-backed) extraction — only used when extract_fn is None
    # ------------------------------------------------------------------

    async def _real_extract(self, transcript: str) -> str:
        # Bound the setup phase: a wedged runtime download or an unavailable
        # model would otherwise stall the whole detection loop silently.
        async with asyncio.timeout(_SETUP_TIMEOUT_S):
            if self._client is None:
                client = CopilotClient(**self._settings.copilot_auth_kwargs())
                await client.start()
                self._client = client

            session = await self._client.create_session(
                model=self._settings.detector_model,
                on_permission_request=PermissionHandler.approve_all,
                system_message={"mode": "replace", "content": _SYSTEM_PROMPT},
                # Detection is a pure text-in/JSON-out classification. Giving it
                # tools or repo context made it slow (~37s) and wrong — it went
                # exploring instead of answering.
                available_tools=[],
                skip_custom_instructions=True,
                skip_embedding_retrieval=True,
                enable_config_discovery=False,
            )
        try:
            event = await session.send_and_wait(transcript, timeout=60.0)
            if event is None:
                return ""
            if isinstance(event.data, AssistantMessageData):
                return event.data.content or ""
            return ""
        finally:
            try:
                await session.disconnect()
            except Exception:
                log.exception("error disconnecting Copilot session")
