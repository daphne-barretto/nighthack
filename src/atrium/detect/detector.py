from __future__ import annotations

import asyncio
import contextlib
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
  Include every detail the requester actually stated: what to produce, the data or numbers
  mentioned, what "it"/"that" refers to, file names, URLs, formatting requests. If concrete
  figures were spoken aloud, include them — they may be the only data the agent has.
  CRITICAL — keep the brief MINIMAL. Do NOT add anything the requester did not ask for:
  no extra file formats, no duplicate outputs, no confirmation steps ("return the message
  ID", "attach a screenshot"), no fallback plans ("first try X, if unavailable do Y"), no
  resolutions/dimensions, no deadlines that were not stated. One deliverable per item.
  A trivial request ("post X in chat", "what is Y?") gets a one-sentence brief.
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

The transcript may begin with a section labelled as already-handled context. Those lines
exist only so you can resolve pronouns and references — NEVER emit an action item whose
request appears only in the context section. Extract solely from the new lines.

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
per cohort. Figures mentioned: cohort A ~82 percent, cohort B ~61 percent, cohort C ~74
percent. Label the axes and cohorts and save as a PNG.", "requester": "Dana",
"confidence": 0.9,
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

---
EXAMPLE 4 - trivial request, minimal brief:
Transcript:
Sam: Can you post "standup moved to 10am" in the chat?

Response:
{"action_items": [{"title": "Post 'standup moved to 10am' in the chat",
"brief": "Post exactly this message into the meeting chat: standup moved to 10am",
"requester": "Sam", "confidence": 0.95,
"evidence_quotes": ["Can you post \\"standup moved to 10am\\" in the chat?"]}]}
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


class ActionItemDetector:
    def __init__(
        self,
        store: object,
        bus: object | None = None,
        settings: Settings | None = None,
        extract_fn: Callable[[str], Awaitable[str]] | None = None,
        on_detected: Callable[[list[ActionItem]], Awaitable[None]] | None = None,
        client: CopilotClient | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._settings = settings or get_settings()
        self._extract_fn: Callable[[str], Awaitable[str]] = (
            extract_fn if extract_fn is not None else self._real_extract
        )
        self._on_detected = on_detected
        self._windows: dict[str, ConversationWindow] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._quiet_tasks: dict[str, asyncio.Task] = {}
# Lazily created only when the real Copilot path is used.
        # Injected pre-warmed client, or lazily created on first real extraction.
        self._client: CopilotClient | None = client
        self._owns_client = client is None
        self._session: object | None = None
        self._session_lock = asyncio.Lock()

    async def offer(self, event: ConversationEvent) -> list[ActionItem]:
        """Feed one event; returns any new ActionItems detected (may be empty).

        Quiet-time detection is armed as a timer: speech alone never waits long
        enough inside this call (adding the event resets the quiet clock), so a
        deferred flush runs after ``quiet_seconds`` of silence.
        """
        space_id = event.space_id

        window = self._windows.setdefault(
            space_id,
            ConversationWindow(space_id, max_size=self._settings.window_size),
        )
        window.add(event)
        self._arm_quiet_timer(space_id)

        # Immediate path: long monologue hit the event cap.
        if window.should_detect(
            quiet_seconds=self._settings.quiet_seconds,
            max_events=self._settings.max_events_before_detect,
        ):
            return await self._extract_locked(space_id)
        return []

    def _arm_quiet_timer(self, space_id: str) -> None:
        prev = self._quiet_tasks.pop(space_id, None)
        if prev is not None:
            prev.cancel()

        delay = max(0.1, float(self._settings.quiet_seconds))

        async def _fire() -> None:
            try:
                await asyncio.sleep(delay)
                items = await self.flush(space_id)
                if items and self._on_detected is not None:
                    await self._on_detected(items)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("quiet-timer detection failed for space %s", space_id)

        self._quiet_tasks[space_id] = asyncio.create_task(
            _fire(), name=f"detect-quiet-{space_id}"
        )

    async def flush(self, space_id: str) -> list[ActionItem]:
        """Run extraction if the window is currently quiet / ready."""
        window = self._windows.get(space_id)
        if window is None:
            return []
        if not window.should_detect(
            quiet_seconds=self._settings.quiet_seconds,
            max_events=self._settings.max_events_before_detect,
        ):
            return []
        return await self._extract_locked(space_id)

    async def _extract_locked(self, space_id: str) -> list[ActionItem]:
        window = self._windows.get(space_id)
        if window is None:
            return []

        lock = self._locks.setdefault(space_id, asyncio.Lock())
        if lock.locked():
            return []

        async with lock:
            if not window.has_unanalyzed():
                return []

            transcript = window.transcript_for_detection()
            window.mark_analyzed()
            if not transcript:
                return []
            log.info("detecting action items for %s (%d chars)", space_id, len(transcript))

            try:
                raw = await self._extract_fn(transcript)
            except Exception:
                log.exception("extraction failed for space %s", space_id)
                return []

            items = parse_action_items(raw, space_id)
            items = [i for i in items if i.confidence >= self._settings.min_confidence]

            since_ms = now_ms() - _TWO_HOURS_MS
            try:
                recent_keys = await self._store.recent_dedupe_keys(space_id, since_ms=since_ms)
            except Exception:
                log.exception("could not fetch dedupe keys for space %s", space_id)
                recent_keys = set()
            items = [i for i in items if i.dedupe_key() not in recent_keys]

            seen: set[str] = set()
            deduped: list[ActionItem] = []
            for item in items:
                key = item.dedupe_key()
                if key not in seen:
                    seen.add(key)
                    deduped.append(item)
            items = deduped

            for item in items:
                try:
                    await self._store.add_action_item(item)
                except Exception:
                    log.exception("could not persist action item %s", item.id)
                if self._bus is not None:
                    self._bus.publish_nowait(item)
                log.info(
                    "detected action item %r (confidence=%.2f)",
                    item.title,
                    item.confidence,
                )

            return items

    async def close(self) -> None:
        """Tear down timers and the Copilot client if one was created."""
        for task in list(self._quiet_tasks.values()):
            task.cancel()
        self._quiet_tasks.clear()
        if self._session is not None:
            try:
                await self._session.disconnect()
            except Exception:
                log.exception("error disconnecting detector session")
            self._session = None
        if self._client is not None and self._owns_client:
            try:
                await self._client.stop()
            except Exception:
                log.exception("error stopping CopilotClient")
        self._client = None

    # ------------------------------------------------------------------
    # Real (Copilot-backed) extraction — only used when extract_fn is None
    # ------------------------------------------------------------------

    async def _ensure_session(self):
        if self._client is None:
            client = CopilotClient(**self._settings.copilot_auth_kwargs())
            await client.start()
            self._client = client
        if self._session is not None:
            return self._session
        self._session = await self._client.create_session(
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
        return self._session

    async def _real_extract(self, transcript: str) -> str:
        # Bound the setup phase: a wedged runtime download or an unavailable
        # model would otherwise stall the whole detection loop silently.
        # Reuse one long-lived session — creating a fresh session per utterance
        # was the dominant cost (~8-14s) in live meetings.
        async with self._session_lock:
            async with asyncio.timeout(_SETUP_TIMEOUT_S):
                session = await self._ensure_session()
            try:
                event = await session.send_and_wait(transcript, timeout=30.0)
            except Exception:
                log.exception("detector session failed; recreating")
                with contextlib.suppress(Exception):
                    if self._session is not None:
                        await self._session.disconnect()
                self._session = None
                async with asyncio.timeout(_SETUP_TIMEOUT_S):
                    session = await self._ensure_session()
                event = await session.send_and_wait(transcript, timeout=30.0)
            if event is None:
                return ""
            if isinstance(event.data, AssistantMessageData):
                return event.data.content or ""
            return ""
