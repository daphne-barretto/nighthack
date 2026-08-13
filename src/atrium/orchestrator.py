"""Wires the conversation to the agents.

This is where the policy lives. Everything upstream is normalized into
``ConversationEvent``; everything downstream is a backend call or a panel frame.
In between, this module decides what a sentence *is* and how much machinery it
deserves.

The central change from the original design is that there is no longer one path.
There are four, and they differ by roughly an order of magnitude in cost:

    ignored ......... free       most of a meeting
    echo ............ ~50 ms     "post 'standup at 10' in the chat"
    answer .......... ~1.5 s     "what's 12% of 4800?"
    deliverable ..... ~10-40 s   "plot those three numbers"

Choosing among them happens in :mod:`atrium.detect.triage`, locally, before any
model is involved. That is what makes a spoken question feel answered instead of
dispatched.

The second change is about trust. A request **addressed** to Atrium by name is
unambiguous, so it runs immediately with no veto window. A request merely
**overheard** is a guess, so it either counts down in public first or — below the
autorun bar — waits as a suggestion nobody has to act on. Getting this wrong in
either direction is what makes the product feel either useless or unsafe.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import logging
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent.artifacts import ArtifactHarvester
from .agent.backends.base import AgentBackend, EventKind
from .agent.connectors import CONNECTORS, build_mcp_servers
from .agent.guard import Guard
from .bus import EventBus
from .detect.detector import ActionItemDetector
from .detect.triage import Intent, Mode, Triage, triage
from .models import (
    ActionItem,
    Artifact,
    ConversationEvent,
    DeskshareFrame,
    Source,
    Space,
    Task,
    TaskStatus,
    now_ms,
)
from .models import (
    EventKind as ConvKind,
)
from .respond import Responder
from .settings import Settings, get_settings
from .store import Store
from .surfaces.base import Surface
from .surfaces.panel import PanelSurface

log = logging.getLogger(__name__)

# How long a completed task's chat text is remembered so Zoom echoing it back
# does not read as a fresh human request.
_ECHO_MEMORY = 40


@dataclass
class _Proposal:
    """A countdown a human can resolve early, in either direction.

    A single veto Event could not express "run it now": clearing an Event does
    not wake anything, so the old Run-now button silently did nothing and the
    countdown ran its full course anyway.
    """

    decided: asyncio.Event = field(default_factory=asyncio.Event)
    decision: str = ""  # "" (timer expired) | "cancel" | "run"

    def resolve(self, decision: str) -> None:
        self.decision = decision
        self.decided.set()


@dataclass
class _SpaceState:
    """Everything Atrium knows about one conversation."""

    heard: int = 0
    running: dict[str, asyncio.Task] = field(default_factory=dict)
    pending_questions: dict[str, asyncio.Future] = field(default_factory=dict)
    queued: collections.deque[tuple[str, Mode]] = field(default_factory=collections.deque)
    suggestions: dict[str, ActionItem] = field(default_factory=dict)
    proposals: dict[str, _Proposal] = field(default_factory=dict)
    frames: collections.deque[bytes] = field(default_factory=lambda: collections.deque(maxlen=4))
    # Text Atrium itself put into the conversation. Zoom feeds the bot's own
    # chat back through RTMS; without this the system answers itself forever.
    said: collections.deque[str] = field(
        default_factory=lambda: collections.deque(maxlen=_ECHO_MEMORY)
    )


class Orchestrator:
    def __init__(
        self,
        bus: EventBus,
        store: Store,
        panel: PanelSurface,
        backend: AgentBackend,
        *,
        chat: Surface | None = None,
        settings: Settings | None = None,
        detector: ActionItemDetector | None = None,
        responder: Responder | None = None,
    ) -> None:
        self._bus = bus
        self._store = store
        self._panel = panel
        self._backend = backend
        self._chat = chat
        self._settings = settings or get_settings()
        self._detector = detector or ActionItemDetector(store, settings=self._settings)
        self._detector._on_detected = self._on_ambient_items
        self._responder = responder or Responder(backend, store, self._settings)

        self._spaces: dict[str, _SpaceState] = {}
        self._workers: set[asyncio.Task] = set()
        # Spaces whose meeting has ended. A tombstone, so a late-firing countdown
        # or a task's cleanup cannot resurrect a dead meeting's state.
        self._ended: set[str] = set()
        self._stopping = False


    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        # Subscribe before returning: anything published between start() and the
        # consumer task's first scheduling slot would otherwise be lost, which in
        # practice means the opening moments of a meeting.
        queue = self._bus.subscribe()
        self._spawn(self._consume(queue), name="orchestrator-consume")
        log.info("orchestrator started (backend=%s)", self._backend.name)

    async def stop(self) -> None:
        # Set first, so a task's finally (which calls _drain_queue) cannot spawn
        # fresh work while we are tearing down.
        self._stopping = True
        for worker in list(self._workers):
            worker.cancel()
        for worker in list(self._workers):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        self._workers.clear()
        for state in self._spaces.values():
            for future in state.pending_questions.values():
                if not future.done():
                    future.cancel()
        self._spaces.clear()
        await self._detector.close()

    def _state(self, space_id: str) -> _SpaceState:
        return self._spaces.setdefault(space_id, _SpaceState())

    def _spawn(self, coro, *, name: str) -> asyncio.Task:
        handle = asyncio.create_task(coro, name=name)
        self._workers.add(handle)
        handle.add_done_callback(self._workers.discard)
        return handle

    # ── diagnostics (surfaced by /healthz) ───────────────────────────────────

    async def backend_health(self) -> dict[str, Any]:
        health = await self._backend.health()
        return {"name": health.name, "ok": health.ok, "detail": health.detail}

    def space_report(self) -> dict[str, Any]:
        return {
            space_id: {
                "heard": state.heard,
                "running": len(state.running),
                "queued": len(state.queued),
                "suggestions": len(state.suggestions),
            }
            for space_id, state in self._spaces.items()
        }

    async def on_panel_connected(self, space_id: str) -> None:
        state = self._state(space_id)
        await self._panel.status(
            space_id,
            phase="listening",
            heard=state.heard,
            running=len(state.running),
        )

    # ── ingest ───────────────────────────────────────────────────────────────

    async def _consume(self, queue: asyncio.Queue) -> None:
        async for event in self._bus.drain(queue):
            try:
                await self.handle_event(event)
            except Exception:
                log.exception("failed handling bus event")

    async def handle_event(self, event: Any) -> None:
        if isinstance(event, DeskshareFrame):
            self._state(event.space_id).frames.append(event.data)
        elif isinstance(event, ConversationEvent):
            await self._on_utterance(event)

    async def _on_utterance(self, event: ConversationEvent) -> None:
        if event.kind is ConvKind.SYSTEM:
            return

        state = self._state(event.space_id)
        await self._store.upsert_space(Space(id=event.space_id, label=event.space_id))
        await self._store.add_event(event)

        if self._is_own_echo(state, event.text):
            return

        state.heard += 1
        # Panel updates are decoration. Never let one block ingest — a slow
        # socket used to stall the entire pipeline behind it.
        self._detach(self._panel.heard(event.space_id, speaker=event.speaker, text=event.text))
        self._detach(
            self._panel.status(
                event.space_id,
                phase="listening",
                heard=state.heard,
                running=len(state.running),
            )
        )

        verdict = triage(
            event.text,
            wake_words=self._settings.wake_words,
            ambient=self._settings.ambient,
        )

        # Being addressed by name outranks everything, including a pending
        # question. Otherwise "Atrium, do X" spoken while Atrium happens to be
        # waiting on an answer gets swallowed as the answer — the person asked
        # for something and, from their side, was simply ignored.
        if verdict.intent is Intent.DIRECT:
            log.info("addressed: %r (%s)", verdict.request[:80], verdict.mode)
            self._spawn(
                self._handle_request(event.space_id, verdict, requester=event.speaker),
                name=f"direct-{now_ms()}",
            )
            return

        # A human replying while Atrium is blocked on a question is answering
        # that question, not starting a new topic.
        if self._deliver_reply(state, event.text):
            return

        if verdict.intent is Intent.CANDIDATE and verdict.score >= self._settings.min_ambient_score:
            # Overheard and plausible — hand to the extractor, which debounces on
            # silence. Nothing happens until people stop talking.
            await self._detector.offer(event)

    def _detach(self, coro) -> None:
        """Fire-and-forget a decorative coroutine, swallowing its failure."""

        async def _run() -> None:
            with contextlib.suppress(Exception):
                await coro

        self._spawn(_run(), name="panel-emit")

    # ── echo suppression ─────────────────────────────────────────────────────

    def note_said(self, space_id: str, text: str) -> None:
        normalized = " ".join(str(text).split()).lower()
        if normalized:
            self._state(space_id).said.append(normalized)

    def _is_own_echo(self, state: _SpaceState, text: str) -> bool:
        normalized = " ".join(text.split()).lower()
        if not normalized:
            return False
        return any(
            normalized == said or (len(said) > 12 and said in normalized)
            for said in state.said
        )

    # ── request handling ─────────────────────────────────────────────────────

    async def handle_panel_ask(self, space_id: str, data: dict[str, Any]) -> None:
        """A human typed a request into the panel — always treated as addressed."""
        text = str(data.get("text") or "").strip()
        if not text:
            return
        # Record it as conversation so later questions can reference it.
        await self._store.add_event(
            ConversationEvent(
                space_id=space_id,
                source=Source.MEETING_CHAT,
                kind=ConvKind.MESSAGE,
                speaker=str(data.get("userName") or "panel"),
                text=text,
            )
        )
        verdict = triage(f"atrium {text}", wake_words=self._settings.wake_words)
        if verdict.intent is not Intent.DIRECT:  # pragma: no cover - defensive
            verdict = Triage(Intent.DIRECT, mode=Mode.ANSWER, request=text, score=1.0)
        await self._handle_request(space_id, verdict, requester="panel")

    async def _handle_request(
        self, space_id: str, verdict: Triage, *, requester: str
    ) -> None:
        if verdict.mode is Mode.ECHO:
            await self._do_echo(space_id, verdict.echo_text)
        elif verdict.mode is Mode.ANSWER:
            await self._do_answer(space_id, verdict.request, requester=requester)
        else:
            await self._do_task(space_id, verdict.request, title=_title_of(verdict.request))

    async def _do_echo(self, space_id: str, text: str) -> None:
        """Post a literal string. No model, no task, no artifacts."""
        if not text:
            return
        log.info("echo: %r", text[:80])
        self.note_said(space_id, text)
        await self._panel.send_chat_message(space_id, text)
        if self._chat is not None:
            self._detach(self._chat.post_text(space_id, text))

    async def _do_answer(self, space_id: str, request: str, *, requester: str) -> None:
        state = self._state(space_id)
        answer_id = f"ans_{now_ms()}"
        started = time.perf_counter()
        await self._panel.status(
            space_id, phase="thinking", detail="Thinking…", heard=state.heard
        )

        result = await self._responder.answer(space_id, request)

        if result.escalate:
            log.info("answer escalated to the agent: %s", result.reason)
            await self._do_task(space_id, request, title=_title_of(request))
            return

        elapsed = time.perf_counter() - started
        log.info("answered in %.2fs: %r", elapsed, result.text[:80])
        self.note_said(space_id, result.text)
        await self._panel.answer(
            space_id,
            answer_id=answer_id,
            question=request,
            text=result.text,
            post_to_chat=True,
        )
        if self._chat is not None:
            self._detach(self._chat.post_text(space_id, result.text))
        await self._panel.status(
            space_id, phase="listening", heard=state.heard, running=len(state.running)
        )

    # ── the deliverable path ─────────────────────────────────────────────────

    async def _do_task(self, space_id: str, brief: str, *, title: str) -> str | None:
        # Refuse to start work in a space that has ended. _run_task's finally
        # calls _drain_queue and note_said, and stop()/end_space cancellation
        # unwinds through here; without this guard a cancelled task could spawn a
        # fresh agent run that nothing tracks or cancels.
        if space_id in self._ended:
            return None
        state = self._state(space_id)

        task = Task(
            space_id=space_id,
            action_item_id="",
            title=title,
            brief=brief,
            status=TaskStatus.RUNNING,
        )
        # Reserve the slot SYNCHRONOUSLY, before any await, so two requests
        # arriving together cannot both pass the capacity check and overshoot the
        # concurrency cap (which bounds backend cost and warm-pool slots).
        if len(state.running) >= self._settings.max_concurrent_tasks:
            # Never silently drop a request: in a busy meeting several land at
            # once and discarding the later ones is invisible to the humans.
            state.queued.append((brief, Mode.DELIVERABLE))
            await self._panel.notice(
                space_id, f"Queued — {len(state.queued)} waiting for a free agent.", "info"
            )
            return None
        state.running[task.id] = None  # placeholder holds the slot across the await

        try:
            await self._store.save_task(task)
        except Exception:
            state.running.pop(task.id, None)
            raise
        handle = self._spawn(self._run_task(task), name=f"task-{task.id}")
        state.running[task.id] = handle
        return task.id

    async def _run_task(self, task: Task) -> None:
        state = self._state(task.space_id)
        await self._panel.task_started(
            task.space_id, task_id=task.id, title=task.title, brief=task.brief
        )
        await self._panel.status(
            task.space_id,
            phase="working",
            detail=task.title,
            heard=state.heard,
            running=len(state.running),
        )

        # Two directories, deliberately. The agent works in whatever directory
        # the backend gives it — with a warm pool that is shared scratch space,
        # wiped between tasks. Artifacts are copied out into the task's own
        # permanent directory, because their URLs get posted into meeting chat
        # and must keep resolving after the next task reuses the slot.
        task_dir = self._workspace_for(task)
        task.workspace = str(task_dir)
        await self._store.save_task(task)
        workspace = task_dir
        harvester: ArtifactHarvester | None = None
        guard: Guard | None = None
        summary = ""
        status = TaskStatus.COMPLETED

        def dispatch(name: str, payload: dict) -> Any:
            # The guard is bound to the workspace the backend actually chose,
            # which is only known once the run has started.
            if guard is None:
                from .agent.backends.base import GuardDecision

                return GuardDecision.yes()
            return guard(name, payload)

        connectors = build_mcp_servers(self._settings)
        try:
            async for event in self._backend.run(
                self._build_prompt(task),
                workspace=workspace,
                system=_agent_system(connectors),
                mcp_servers=connectors or None,
                guard=dispatch,
                budget_seconds=float(self._settings.task_budget_seconds),
            ):
                if event.kind is EventKind.STARTED:
                    workspace = Path(event.meta.get("workspace") or workspace)
                    guard = Guard(
                        workspace=workspace,
                        enforce=self._settings.enforce_guard,
                        allow_risky=self._settings.allow_risky,
                        connector_mode=self._settings.connector_mode,
                    )
                    harvester = ArtifactHarvester(
                        task.id,
                        workspace,
                        sink=lambda a: self._deliver_artifact(task, a, task_dir),
                        max_bytes=self._settings.max_artifact_bytes,
                        settle_seconds=self._settings.artifact_settle_seconds,
                    )
                    harvester.start()

                elif event.kind is EventKind.TOOL_START:
                    await self._panel.task_activity(
                        task.space_id, task_id=task.id, tool=event.tool, detail=event.detail
                    )
                elif event.kind is EventKind.TOOL_END and not event.ok:
                    await self._panel.task_activity(
                        task.space_id,
                        task_id=task.id,
                        tool=event.tool,
                        detail=event.detail,
                        ok=False,
                    )
                elif event.kind is EventKind.MESSAGE and event.text.strip():
                    summary = event.text.strip()
                elif event.kind is EventKind.RESULT:
                    summary = event.text.strip() or summary
                elif event.kind is EventKind.ERROR:
                    status = TaskStatus.FAILED
                    summary = event.text or "The agent failed."

        except asyncio.CancelledError:
            status = TaskStatus.STOPPED
            summary = "Stopped."
            raise
        except Exception as exc:
            log.exception("task %s failed", task.id)
            status = TaskStatus.FAILED
            summary = f"Failed: {exc}"
        finally:
            if harvester is not None:
                with contextlib.suppress(Exception):
                    await harvester.sweep()
                await harvester.stop()
            task.status = status
            task.summary = summary
            await self._store.save_task(task)
            state.running.pop(task.id, None)

            artifacts = await self._store.artifacts_for_task(task.id)
            urls = [self._settings.artifact_url(task.id, a.filename) for a in artifacts]
            chat_message = summary or task.title
            if urls:
                chat_message = f"{chat_message}\n{urls[0]}"
            self.note_said(task.space_id, summary)
            self.note_said(task.space_id, task.title)

            with contextlib.suppress(Exception):
                await self._panel.task_done(
                    task.space_id,
                    task_id=task.id,
                    status=status.value,
                    summary=summary,
                    chat_message=chat_message,
                    post_to_chat=status is TaskStatus.COMPLETED,
                )
            if self._chat is not None and status is TaskStatus.COMPLETED:
                self._detach(
                    self._chat.post_result(
                        task.space_id,
                        task_id=task.id,
                        title=task.title,
                        summary=summary,
                        artifact_urls=urls,
                    )
                )
            with contextlib.suppress(Exception):
                await self._panel.status(
                    task.space_id,
                    phase="listening",
                    heard=state.heard,
                    running=len(state.running),
                )
            await self._drain_queue(task.space_id)

    async def _drain_queue(self, space_id: str) -> None:
        # Called from _run_task's finally, which also runs during shutdown and
        # meeting-end cancellation — never promote queued work in those cases.
        if self._stopping or space_id in self._ended:
            return
        state = self._state(space_id)
        while state.queued and len(state.running) < self._settings.max_concurrent_tasks:
            brief, _mode = state.queued.popleft()
            await self._do_task(space_id, brief, title=_title_of(brief))

    def _workspace_for(self, task: Task) -> Path:
        # Space ids are Zoom meeting UUIDs, which contain '/', '+' and '='. One
        # space must map to exactly one directory, or artifact lookup breaks.
        import re

        safe = re.sub(r"[^A-Za-z0-9._-]", "_", task.space_id)[:64]
        workspace = Path(self._settings.workspace_root) / safe / task.id
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def _build_prompt(self, task: Task) -> str:
        # Deliberately no absolute path. The backend decides where the agent
        # actually runs (a warm pooled slot has its own directory), so naming a
        # path here told the agent to write somewhere the guard would refuse.
        return (
            f"{task.brief}\n\n"
            "(This came from a live meeting. You are already in the right working "
            "directory — save files with plain relative names like chart.png.)"
        )

    async def _deliver_artifact(
        self, task: Task, artifact: Artifact, task_dir: Path | None = None
    ) -> None:
        if not await self._store.add_artifact(artifact):
            return
        # Copy out of the (possibly shared, possibly wiped) run directory so the
        # URL posted into meeting chat keeps working.
        if task_dir is not None:
            with contextlib.suppress(OSError):
                task_dir.mkdir(parents=True, exist_ok=True)
                kept = task_dir / artifact.filename
                if Path(artifact.path).resolve() != kept.resolve():
                    shutil.copy2(artifact.path, kept)
                    artifact.path = str(kept)
        await self._panel.post_artifact(
            task.space_id,
            task_id=task.id,
            filename=artifact.filename,
            url=self._settings.artifact_url(task.id, artifact.filename),
            caption=artifact.caption,
            is_image=artifact.is_image,
            local_path=artifact.path,
        )
        if self._chat is not None:
            self._detach(
                self._chat.post_artifact(
                    task.space_id,
                    task_id=task.id,
                    filename=artifact.filename,
                    url=self._settings.artifact_url(task.id, artifact.filename),
                    caption=artifact.caption,
                    is_image=artifact.is_image,
                    local_path=artifact.path,
                )
            )
        await self._store.mark_artifact_delivered(artifact.id)

    # ── ambient path ─────────────────────────────────────────────────────────

    async def _on_ambient_items(self, items: list[ActionItem]) -> None:
        """The extractor found something nobody addressed to Atrium."""
        for item in items:
            state = self._state(item.space_id)
            if item.confidence >= self._settings.autorun_confidence:
                self._spawn(self._propose(item), name=f"propose-{item.id}")
            else:
                # Not confident enough to act unasked. Offer it instead — a
                # suggestion nobody taps costs nothing, a wrong autorun does not.
                state.suggestions[item.id] = item
                await self._panel.suggestion(
                    item.space_id,
                    suggestion_id=item.id,
                    title=item.title,
                    brief=item.brief,
                    signals=[f"{item.confidence:.0%} confident", item.requester],
                )

    async def _propose(self, item: ActionItem) -> None:
        """Announce, count down in public, then run — unless someone cancels,
        or run immediately if someone taps Run now."""
        state = self._state(item.space_id)
        seconds = max(0, self._settings.veto_seconds)
        proposal = _Proposal()
        state.proposals[item.id] = proposal

        await self._panel.post_proposal(
            item.space_id,
            task_id=item.id,
            title=item.title,
            brief=item.brief,
            evidence=item.evidence_quotes,
            seconds=seconds,
        )

        deadline = time.monotonic() + seconds
        while seconds > 0 and not proposal.decided.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    proposal.decided.wait(), timeout=min(1.0, remaining)
                )
            if not proposal.decided.is_set():
                await self._panel.update_proposal_countdown(
                    item.space_id,
                    item.id,
                    task_id=item.id,
                    title=item.title,
                    seconds_left=max(0, int(deadline - time.monotonic())),
                )

        state.proposals.pop(item.id, None)
        if proposal.decision == "cancel":
            log.info("proposal vetoed: %s", item.title)
            return
        if proposal.decision == "run":
            log.info("proposal fast-tracked: %s", item.title)
        await self._do_task(item.space_id, item.brief, title=item.title)

    # ── human input ──────────────────────────────────────────────────────────

    async def handle_panel_action(self, space_id: str, data: dict[str, Any]) -> None:
        action = str(data.get("action") or "")
        target = str(data.get("id") or data.get("taskId") or "")
        state = self._state(space_id)

        if action in ("cancel", "stop"):
            if (proposal := state.proposals.get(target)) is not None:
                proposal.resolve("cancel")
            if (handle := state.running.get(target)) is not None:
                handle.cancel()
            state.suggestions.pop(target, None)

        elif action == "run":
            if (proposal := state.proposals.get(target)) is not None:
                # Wakes the countdown immediately; _propose runs the task.
                proposal.resolve("run")
            if (item := state.suggestions.pop(target, None)) is not None:
                await self._do_task(space_id, item.brief, title=item.title)

        elif action == "dismiss":
            state.suggestions.pop(target, None)

        elif action == "answer":
            request_id = str(data.get("requestId") or target)
            future = state.pending_questions.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(str(data.get("value") or ""))

    def _deliver_reply(self, state: _SpaceState, text: str) -> bool:
        """Route a spoken reply to a waiting question, if exactly one is waiting.

        With two or more outstanding there is no way to tell which was answered,
        and guessing wrong is worse than letting the timeout fire.
        """
        waiting = [f for f in state.pending_questions.values() if not f.done()]
        if len(waiting) != 1 or not text.strip():
            return False
        waiting[0].set_result(text.strip())
        return True

    async def ask_human(self, space_id: str, question: str, choices: list[str]) -> str | None:
        state = self._state(space_id)
        request_id = f"q_{now_ms()}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        state.pending_questions[request_id] = future
        await self._panel.post_question(
            space_id,
            task_id=request_id,
            question=question,
            choices=choices,
            request_id=request_id,
        )
        try:
            return await asyncio.wait_for(
                future, timeout=self._settings.approval_timeout_seconds
            )
        except (TimeoutError, asyncio.CancelledError):
            return None
        finally:
            state.pending_questions.pop(request_id, None)

    # ── screen share ─────────────────────────────────────────────────────────

    def frames_for(self, space_id: str) -> list[dict]:
        return [
            {
                "type": "blob",
                "mime_type": "image/jpeg",
                "data": base64.b64encode(frame).decode("ascii"),
            }
            for frame in self._state(space_id).frames
        ]

    async def tasks_for(self, space_id: str) -> list[Task]:
        return await self._store.tasks_for_space(space_id)

    def end_space(self, space_id: str) -> None:
        """A meeting ended: cancel its work and release all of its state."""
        # Tombstone first: blocks _do_task and _drain_queue from resurrecting the
        # space via a late countdown or a cancelled task's cleanup.
        self._ended.add(space_id)
        # Detector timers/windows/locks for this space (a quiet timer armed by the
        # last utterance would otherwise fire seconds after the meeting ended).
        with contextlib.suppress(Exception):
            self._detector.forget_space(space_id)

        state = self._spaces.pop(space_id, None)
        if state is None:
            return
        # Wake any in-flight proposal countdowns so they exit as cancelled rather
        # than expiring later and starting an agent in a dead space.
        for proposal in state.proposals.values():
            proposal.resolve("cancel")
        for handle in state.running.values():
            if handle is not None:
                handle.cancel()
        for future in state.pending_questions.values():
            if not future.done():
                future.cancel()

        # Keep the tombstone set from growing without bound across a long-lived
        # daemon that serves many meetings.
        if len(self._ended) > 512:
            self._ended = set(list(self._ended)[-256:])


# ── helpers ──────────────────────────────────────────────────────────────────


def _title_of(request: str, limit: int = 72) -> str:
    text = " ".join(request.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _agent_system(connectors: dict[str, Any] | None = None) -> str:
    reach = ""
    if connectors:
        names = ", ".join(CONNECTORS[c].label for c in connectors if c in CONNECTORS)
        reach = (
            f"\n\nYou can also reach: {names}. Use those tools when the request "
            f"names one of them; otherwise stay in your workspace."
        )
    return f"""You are Atrium, an autonomous teammate inside a live Zoom meeting. \
People are waiting while you work, so speed matters more than polish.{reach}

You are already in the correct working directory. Save every file with a plain \
relative filename like chart.png — never an absolute path, never a home directory. \
Writes outside your working directory are blocked, and `cd` elsewhere is blocked. \
If you need to know where you are, run `pwd`.

Rules:
* Do the SIMPLEST thing that satisfies the request, then stop. No extra formats, \
no duplicate outputs, no confirming, no exploring the machine.
* Produce exactly ONE deliverable unless more were explicitly asked for.
* For a chart: one Python script with matplotlib, one clean PNG with readable \
labels and a title. Save it and stop.
* Your final message is read aloud into the meeting. One or two short sentences, \
result first, no preamble, no restating the task."""
