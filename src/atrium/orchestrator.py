"""Wires the conversation to the agents.

This is the module that makes the whole thing feel like a teammate rather than a chatbot:

    utterance → detection → proposal (+ veto countdown) → agent → artifact → back into Zoom

Everything upstream is normalized into ``ConversationEvent`` and everything downstream goes
out through ``Surface``, so this file is where the actual *policy* lives: how long humans get
to object, how many agents may run at once, whose question a human's reply answers, and where
results land.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent.runner import AgentRunner, TaskBridge
from .bus import EventBus
from .detect.detector import ActionItemDetector
from .models import (
    ActionItem,
    Artifact,
    ConversationEvent,
    DeskshareFrame,
    EventKind,
    Source,
    Space,
    Task,
    TaskStatus,
    now_ms,
)
from .settings import Settings, get_settings
from .store import Store
from .surfaces.base import Surface

log = logging.getLogger(__name__)


@dataclass
class _Pending:
    """A question or approval waiting on a human."""

    request_id: str
    task_id: str
    space_id: str
    kind: str
    future: asyncio.Future


@dataclass
class _TaskState:
    task: Task
    messages: list[str] = field(default_factory=list)
    veto: asyncio.Event = field(default_factory=asyncio.Event)
    # True once the agent posted directly into the meeting chat; the final result
    # card then skips its own chat echo so the chat isn't spammed twice.
    chat_posted: bool = False


class Orchestrator:
    def __init__(
        self,
        bus: EventBus,
        store: Store,
        surface: Surface,
        *,
        settings: Settings | None = None,
        runner: AgentRunner | None = None,
        detector: ActionItemDetector | None = None,
    ) -> None:
        self._bus = bus
        self._store = store
        self._surface = surface
        self._settings = settings or get_settings()
        self._runner = runner or AgentRunner(store, self._settings)
        self._detector = detector or ActionItemDetector(store, settings=self._settings)
        self._detector._on_detected = self._on_detected_items
        self._tasks: dict[str, _TaskState] = {}
        self._pending: dict[str, _Pending] = {}
        self._workers: set[asyncio.Task] = set()
        self._frames: dict[str, list[bytes]] = {}
        self._queued: dict[str, list[ActionItem]] = {}
        self._heard_counts: dict[str, int] = {}
        # Texts Atrium itself posted into the conversation recently. Zoom feeds the
        # bot's own chat messages back through RTMS; without this they'd be treated
        # as fresh human requests and re-trigger the same work forever.
        self._agent_posts: dict[str, collections.deque[str]] = {}

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        # Subscribe before returning: if we let the consumer task subscribe when
        # it first runs, everything published between start() and that first
        # scheduling slot is lost.
        queue = self._bus.subscribe()
        self._spawn(self._consume_events(queue), name="orchestrator-consume")
        log.info("orchestrator started")

    async def _on_detected_items(self, items: list[ActionItem]) -> None:
        """Quiet-timer path: detection finished after a pause in speech."""
        for item in items:
            await self._notify_pipeline(
                item.space_id,
                phase="proposing",
                detail=item.title,
            )
            self._spawn(self._propose(item), name=f"propose-{item.id}")

    async def stop(self) -> None:
        for worker in list(self._workers):
            worker.cancel()
        for worker in list(self._workers):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        self._workers.clear()
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.cancel()
        self._pending.clear()
        await self._runner.close()
        await self._detector.close()

    # -- ingest -------------------------------------------------------------

    async def _consume_events(self, queue: asyncio.Queue) -> None:
        async for event in self._bus.drain(queue):
            try:
                await self.handle_event(event)
            except Exception:
                log.exception("failed handling bus event")

    async def handle_event(self, event: Any) -> None:
        if isinstance(event, DeskshareFrame):
            frames = self._frames.setdefault(event.space_id, [])
            frames.append(event.data)
            del frames[: -self._settings.deskshare_buffer]
        elif isinstance(event, ConversationEvent):
            await self._handle_conversation_event(event)

    def note_agent_post(self, space_id: str, text: str) -> None:
        """Remember something Atrium posted so its echo is not re-ingested as a request."""
        normalized = " ".join(text.split()).lower()
        if not normalized:
            return
        posts = self._agent_posts.setdefault(space_id, collections.deque(maxlen=30))
        posts.append(normalized)

    def _is_agent_echo(self, event: ConversationEvent) -> bool:
        posts = self._agent_posts.get(event.space_id)
        if not posts:
            return False
        text = " ".join(event.text.split()).lower()
        return any(text == p or (len(p) > 8 and p in text) for p in posts)

    async def _handle_conversation_event(self, event: ConversationEvent) -> None:
        await self._store.upsert_space(Space(id=event.space_id, label=event.space_id))
        await self._store.add_event(event)

        if event.kind is EventKind.SYSTEM:
            return

        # Atrium's own chat posts come back around through Zoom. Never treat them
        # as new human speech — no feed mirror, no detection.
        if self._is_agent_echo(event):
            return

        if event.is_substantive():
            self._heard_counts[event.space_id] = self._heard_counts.get(event.space_id, 0) + 1
            await self._notify_pipeline(
                event.space_id,
                phase="listening",
                speaker=event.speaker,
                text=event.text,
            )
            # Also mirror into the feed so it's obvious in Zoom without hunting
            # the status strip.
            with contextlib.suppress(Exception):
                await self._surface.post_text(
                    event.space_id,
                    f"👂 {event.speaker}: {event.text}",
                )

        # A human replying while an agent is blocked is answering that agent, not
        # starting a new topic. Route it before it ever reaches detection.
        if (pending := self._reply_target(event)) and self._deliver_reply(pending, event):
            return

        await self._notify_pipeline(event.space_id, phase="detecting", detail="Scanning for work…")
        items = await self._detector.offer(event)
        if not items:
            await self._notify_pipeline(event.space_id, phase="listening", detail="Listening")
            return
        for item in items:
            self._spawn(self._propose(item), name=f"propose-{item.id}")

    async def _notify_pipeline(
        self,
        space_id: str,
        *,
        phase: str,
        speaker: str = "",
        text: str = "",
        detail: str = "",
    ) -> None:
        notify = getattr(self._surface, "notify_pipeline", None)
        if notify is None:
            return
        running = sum(
            1
            for s in self._tasks.values()
            if s.task.space_id == space_id and s.task.status is TaskStatus.RUNNING
        )
        with contextlib.suppress(Exception):
            await notify(
                space_id,
                phase=phase,
                heard_count=self._heard_counts.get(space_id, 0),
                speaker=speaker,
                text=text,
                detail=detail,
                running=running,
            )

    def _reply_target(self, event: ConversationEvent) -> _Pending | None:
        """Humans don't quote message ids, they just talk.

        So a reply in a space where exactly one agent is blocked belongs to that agent.
        With two or more waiting we cannot tell, and guessing wrong is worse than letting
        the timeout fire.
        """
        if not event.text.strip():
            return None
        candidates = [
            p
            for p in self._pending.values()
            if not p.future.done() and p.space_id == event.space_id
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _deliver_reply(self, pending: _Pending, event: ConversationEvent) -> bool:
        text = event.text.strip()
        if pending.kind == "approval":
            decision = _reads_as_yes(text)
            if decision is None:
                return False
            return self.resolve(pending.request_id, decision)
        return self.resolve(pending.request_id, text)

    # -- proposal & veto ----------------------------------------------------

    async def _propose(self, item: ActionItem) -> None:
        active = await self._store.active_task_count(item.space_id)
        if active >= self._settings.max_concurrent_tasks:
            # Never drop a request. In a busy meeting several asks land at once,
            # and silently discarding the later ones is the worst possible
            # behaviour — the humans have no idea it was ignored.
            queue = self._queued.setdefault(item.space_id, [])
            if any(q.dedupe_key() == item.dedupe_key() for q in queue):
                return
            queue.append(item)
            log.info(
                "at concurrency cap for %s; queued %r (%d waiting)",
                item.space_id,
                item.title,
                len(queue),
            )
            await self._surface.post_text(
                item.space_id, f"⏳ Queued: {item.title} (agent busy)", None
            )
            return

        await self._start_proposal(item)

    async def _drain_queue(self, space_id: str) -> None:
        """Promote queued items as capacity frees up."""
        queue = self._queued.get(space_id)
        if not queue:
            return
        active = await self._store.active_task_count(space_id)
        while queue and active < self._settings.max_concurrent_tasks:
            await self._start_proposal(queue.pop(0))
            active += 1

    async def _start_proposal(self, item: ActionItem) -> None:
        task = Task(
            space_id=item.space_id,
            action_item_id=item.id,
            title=item.title,
            brief=item.brief,
            status=TaskStatus.PROPOSED,
        )
        state = _TaskState(task=task)
        self._tasks[task.id] = state
        await self._store.save_task(task)

        seconds = self._settings.veto_seconds
        message_id = await self._surface.post_proposal(
            item.space_id,
            task_id=task.id,
            title=item.title,
            brief=item.brief,
            evidence=item.evidence_quotes,
            seconds=seconds,
        )
        await self._notify_pipeline(
            item.space_id,
            phase="proposing",
            detail=item.title,
        )
        if message_id:
            task.thread_id = await self._surface.create_thread(item.space_id, message_id)

        # Zero veto = start immediately. Never enter the countdown wait loop.
        if seconds > 0:
            await self._run_countdown(state, message_id, seconds)

        if state.veto.is_set():
            task.status = TaskStatus.CANCELLED
            await self._store.save_task(task)
            await self._surface.post_text(
                item.space_id, f"🛑 Cancelled: {item.title}", task.thread_id
            )
            await self._drain_queue(item.space_id)
            return

        # Use the possibly-edited brief.
        await self._notify_pipeline(
            state.task.space_id,
            phase="running",
            detail=state.task.title,
        )
        self._runner.spawn(state.task, _Bridge(self, state))

    async def _run_countdown(self, state: _TaskState, message_id: str | None, seconds: int) -> None:
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        while not state.veto.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            # Tick once per second (not every 5s) so short veto windows stay snappy.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(state.veto.wait(), timeout=min(1.0, remaining))
            if state.veto.is_set() or not message_id:
                continue
            with contextlib.suppress(Exception):
                await self._surface.update_proposal_countdown(
                    state.task.space_id,
                    message_id,
                    task_id=state.task.id,
                    title=state.task.title,
                    seconds_left=max(0, int(deadline - time.monotonic())),
                )

    # -- human callbacks (panel buttons / chat cards / HTTP) ----------------

    def cancel_task(self, task_id: str) -> bool:
        state = self._tasks.get(task_id)
        if state is None:
            return False
        state.veto.set()
        if state.task.status is TaskStatus.RUNNING:
            self._spawn(self._runner.stop_task(task_id), name=f"stop-{task_id}")
        return True

    def edit_brief(self, task_id: str, brief: str) -> bool:
        state = self._tasks.get(task_id)
        if state is None or state.task.status is not TaskStatus.PROPOSED:
            return False
        state.task.brief = brief
        return True

    def resolve(self, request_id: str, value: Any) -> bool:
        pending = self._pending.pop(request_id, None)
        if pending is None or pending.future.done():
            return False
        pending.future.set_result(value)
        return True

    async def handle_panel_action(self, space_id: str, data: dict[str, Any]) -> None:
        """Wired to ``PanelHub.on_action``."""
        action = data.get("action")
        task_id = data.get("taskId") or ""
        request_id = data.get("requestId") or ""
        if action in {"cancel", "stop"}:
            self.cancel_task(task_id)
        elif action == "edit":
            self.edit_brief(task_id, str(data.get("value") or ""))
        elif action == "approve":
            self.resolve(request_id, True)
        elif action == "deny":
            self.resolve(request_id, False)
        elif action == "answer":
            self.resolve(request_id, str(data.get("value") or ""))

    async def handle_panel_reply(self, space_id: str, data: dict[str, Any]) -> None:
        """A human typed a follow-up in the panel; treat it as conversation."""
        self._bus.publish_nowait(
            ConversationEvent(
                space_id=space_id,
                source=Source.MEETING_CHAT,
                kind=EventKind.MESSAGE,
                speaker=str(data.get("userName") or "panel"),
                text=str(data.get("text") or ""),
            )
        )

    async def _await_human(
        self, task: Task, request_id: str, kind: str, timeout: float
    ) -> Any | None:
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _Pending(
            request_id=request_id,
            task_id=task.id,
            space_id=task.space_id,
            kind=kind,
            future=future,
        )
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except (TimeoutError, asyncio.CancelledError):
            return None
        finally:
            self._pending.pop(request_id, None)

    def _spawn(self, coro, *, name: str) -> None:
        handle = asyncio.create_task(coro, name=name)
        self._workers.add(handle)
        handle.add_done_callback(self._workers.discard)

    def frames_for(self, space_id: str) -> list[bytes]:
        return list(self._frames.get(space_id, ()))

    async def tasks_for(self, space_id: str) -> list[Task]:
        return await self._store.tasks_for_space(space_id)


class _Bridge(TaskBridge):
    """Connects one running agent to the humans, via the orchestrator's surfaces."""

    def __init__(self, orch: Orchestrator, state: _TaskState) -> None:
        self._orch = orch
        self._state = state

    @property
    def _surface(self) -> Surface:
        return self._orch._surface

    def _thread(self) -> str | None:
        return self._state.task.thread_id

    async def on_started(self, task: Task) -> None:
        await self._surface.post_text(task.space_id, f"▶️ Working on: {task.title}", self._thread())

    async def on_finished(self, task: Task) -> None:
        artifacts = await self._orch._store.artifacts_for_task(task.id)
        urls = [self._orch._settings.artifact_url(task.id, a.filename) for a in artifacts]
        icon = {
            TaskStatus.COMPLETED: "✅",
            TaskStatus.FAILED: "⚠️",
            TaskStatus.STOPPED: "🛑",
        }.get(task.status, "•")
        # The result echo lands in the meeting chat; remember it so Zoom feeding it
        # back does not re-trigger detection.
        self._orch.note_agent_post(task.space_id, task.summary or task.title)
        self._orch.note_agent_post(task.space_id, task.title)
        await self._surface.post_result(
            task.space_id,
            task_id=task.id,
            title=f"{icon} {task.title}",
            summary=task.summary or "",
            artifact_urls=urls,
            thread_id=self._thread(),
            post_to_chat=not self._state.chat_posted,
        )
        await self._orch._notify_pipeline(
            task.space_id,
            phase="listening",
            detail=f"Finished: {task.title}",
        )
        # Capacity just freed up — promote anything that was waiting.
        await self._orch._drain_queue(task.space_id)

    async def on_tool_start(self, task: Task, tool_name: str, detail: str) -> None:
        progress = getattr(self._surface, "post_agent_progress", None)
        if progress is not None:
            with contextlib.suppress(Exception):
                await progress(task.space_id, task_id=task.id, tool_name=tool_name, detail=detail)
                return
        await self._surface.post_text(
            task.space_id, f"· {tool_name} {detail}".rstrip(), self._thread()
        )

    async def on_tool_complete(self, task: Task, success: bool, error: str | None) -> None:
        if not success and error:
            log.debug("tool failed on %s: %s", task.id, error)

    async def post_update(self, task: Task, text: str) -> None:
        await self._surface.post_text(task.space_id, text, self._thread())

    async def post_chat(self, task: Task, text: str) -> None:
        self._orch.note_agent_post(task.space_id, text)
        sender = getattr(self._surface, "send_chat_message", None)
        if sender is not None:
            await sender(task.space_id, text)
        else:
            await self._surface.post_text(task.space_id, text, self._thread())
        self._state.chat_posted = True

    async def ask_team(self, task: Task, question: str, choices: list[str]) -> str | None:
        request_id = f"q-{task.id}-{now_ms()}"
        await self._surface.post_question(
            task.space_id,
            task_id=task.id,
            question=question,
            choices=choices,
            thread_id=self._thread(),
        )
        answer = await self._orch._await_human(
            task, request_id, "question", self._orch._settings.approval_timeout_seconds
        )
        if answer is None:
            return None
        if isinstance(answer, dict):
            return str(answer.get("value") or "")
        return str(answer)

    async def request_approval(self, task: Task, *, summary: str, detail: str) -> bool:
        request_id = f"a-{task.id}-{now_ms()}"
        await self._surface.post_approval(
            task.space_id,
            task_id=task.id,
            request_id=request_id,
            summary=summary,
            detail=detail,
            thread_id=self._thread(),
        )
        decision = await self._orch._await_human(
            task, request_id, "approval", self._orch._settings.approval_timeout_seconds
        )
        if decision is None:
            await self._surface.post_text(
                task.space_id, f"⏱ Nobody approved: {summary} — skipping it.", self._thread()
            )
            return False
        if isinstance(decision, dict):
            return decision.get("action") == "approve"
        return bool(decision)

    async def deliver_artifact(self, task: Task, artifact: Artifact) -> None:
        await self._surface.post_artifact(
            task.space_id,
            task_id=task.id,
            filename=artifact.filename,
            url=self._orch._settings.artifact_url(task.id, artifact.filename),
            caption=artifact.caption,
            is_image=artifact.is_image,
            local_path=str(Path(artifact.path)),
            thread_id=self._thread(),
        )

    def visual_attachments(self, task: Task) -> list[dict]:
        return [
            {
                "type": "blob",
                "mime_type": "image/jpeg",
                "data": base64.b64encode(frame).decode("ascii"),
            }
            for frame in self._orch.frames_for(task.space_id)
        ]

    def record_message(self, task_id: str, content: str) -> None:
        self._state.messages.append(content)

    def last_message(self, task_id: str) -> str | None:
        return self._state.messages[-1] if self._state.messages else None


_YES = {"yes", "y", "ok", "okay", "approve", "approved", "go", "go ahead", "do it", "sure", "yep"}
_NO = {"no", "n", "stop", "deny", "denied", "reject", "dont", "don't", "cancel"}


def _reads_as_yes(text: str) -> bool | None:
    normalized = text.strip().lower().rstrip("!.")
    if normalized in _YES:
        return True
    if normalized in _NO:
        return False
    return None
