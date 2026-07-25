"""Runs one Copilot agent session per task and wires it into the Zoom conversation.

The interesting part of this module is not "call the model" — the SDK does that. It is
the four bridges that turn a headless agent into a participant:

* ``on_permission_request``  → risky calls become an approval card in Zoom
* ``on_user_input_request``  → the agent's questions become messages humans just reply to
* session events             → tool calls become a live activity feed
* the artifact harvester     → files it writes appear in the chat by themselves

Session events arrive on SDK threads, so they are funnelled through an asyncio queue
rather than touching the surfaces directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from copilot import CopilotClient
from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject
from copilot.session_events import (
    AssistantMessageData,
    SessionErrorData,
    SessionIdleData,
    ToolExecutionCompleteData,
    ToolExecutionStartData,
    UserInputRequestedData,
)

from ..models import Artifact, Task, TaskStatus
from ..settings import Settings, get_settings
from ..store import Store
from .artifacts import ArtifactHarvester
from .permissions import classify, describe
from .tools import ToolContext, build_tools

log = logging.getLogger(__name__)

SYSTEM_APPENDIX = """
<atrium_context>
You are an autonomous teammate embedded in a live Zoom conversation. A group of people
were talking, you noticed something they wanted done, and you are now doing it on their
behalf. They did not open a terminal and they are not watching you work.

Because of that:
* Deliver something concrete. A chart, a file, a number, a working script — not a plan.
* Share deliverables the moment they exist using the `share_artifact` tool. Do not wait
  until the end. People are still in the meeting and want to see it now.
* Use `post_update` sparingly, for genuinely useful news (a changed approach, a surprise
  in the data, something taking a while).
* If the brief is ambiguous, call `search_conversation` first — the humans' own words
  usually resolve it. Only use `ask_team` when a decision is genuinely yours to not make.
* Prefer a sensible default over a question. State any assumption you made in your final
  message.
* Work inside your working directory. Everything you create there reaches the team.
* Your final message is read aloud into the conversation: lead with the result, keep it
  to a few sentences, and skip the preamble.
</atrium_context>
"""


class AgentRunner:
    """Owns the shared Copilot client and executes tasks against it."""

    def __init__(
        self,
        store: Store,
        settings: Settings | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        self._store = store
        self._settings = settings or get_settings()
        self._client = client
        self._client_lock = asyncio.Lock()
        self._running: dict[str, asyncio.Task] = {}
        self._sessions: dict[str, Any] = {}

    # -- lifecycle ----------------------------------------------------------

    async def client(self) -> Any:
        async with self._client_lock:
            if self._client is None:
                client = CopilotClient(**self._settings.copilot_auth_kwargs())
                await client.start()
                self._client = client
            return self._client

    async def close(self) -> None:
        for task in list(self._running.values()):
            task.cancel()
        for task in list(self._running.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._running.clear()
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.stop()
            self._client = None

    def is_running(self, task_id: str) -> bool:
        handle = self._running.get(task_id)
        return handle is not None and not handle.done()

    async def stop_task(self, task_id: str) -> bool:
        session = self._sessions.get(task_id)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.abort()
        handle = self._running.get(task_id)
        if handle is not None and not handle.done():
            handle.cancel()
            return True
        return False

    # -- execution ----------------------------------------------------------

    def spawn(self, task: Task, bridge: TaskBridge) -> asyncio.Task:
        handle = asyncio.create_task(self.run_task(task, bridge), name=f"agent-{task.id}")
        self._running[task.id] = handle
        handle.add_done_callback(lambda _h: self._running.pop(task.id, None))
        return handle

    async def run_task(self, task: Task, bridge: TaskBridge) -> Task:
        workspace = self._prepare_workspace(task)
        task.workspace = str(workspace)
        task.status = TaskStatus.RUNNING
        await self._store.save_task(task)

        harvester = ArtifactHarvester(
            task.id,
            workspace,
            sink=lambda artifact: self._on_artifact(task, artifact, bridge),
            max_bytes=self._settings.max_artifact_bytes,
        )

        events: asyncio.Queue[Any] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        idle = asyncio.Event()

        def on_event(event: Any) -> None:
            # May be invoked from an SDK thread — never touch surfaces from here.
            loop.call_soon_threadsafe(events.put_nowait, event)

        ctx = ToolContext(
            task=task,
            store=self._store,
            workspace=workspace,
            publish_artifact=lambda artifact: self._on_artifact(task, artifact, bridge, harvester),
            post_update=lambda text: bridge.post_update(task, text),
            ask_team=lambda question, choices: bridge.ask_team(task, question, choices),
            slack_webhook_url=self._settings.slack_webhook_url,
        )

        session = None
        pump = asyncio.create_task(self._pump(task, bridge, events, idle), name=f"pump-{task.id}")
        try:
            client = await self.client()
            session = await client.create_session(
                model=self._settings.model,
                working_directory=str(workspace),
                streaming=True,
                tools=build_tools(ctx),
                system_message={"mode": "append", "content": SYSTEM_APPENDIX},
                memory={"enabled": True},
                infinite_sessions={"enabled": True},
                on_permission_request=self._permission_handler(task, bridge, workspace),
                on_user_input_request=self._user_input_handler(task, bridge),
                on_event=on_event,
            )
            self._sessions[task.id] = session
            task.session_id = getattr(session, "session_id", None) or task.session_id
            await self._store.save_task(task)

            harvester.start()
            await bridge.on_started(task)

            attachments = bridge.visual_attachments(task)
            await session.send(self._build_prompt(task), attachments=attachments or None)

            try:
                await asyncio.wait_for(idle.wait(), timeout=self._settings.task_budget_seconds)
            except TimeoutError:
                task.status = TaskStatus.FAILED
                task.summary = (
                    f"Stopped after {self._settings.task_budget_seconds}s without finishing."
                )
                await bridge.post_update(task, f"⏱ {task.summary}")

            await harvester.sweep()

            if task.status is TaskStatus.RUNNING:
                task.status = TaskStatus.COMPLETED
                task.summary = bridge.last_message(task.id) or "Done."

        except asyncio.CancelledError:
            task.status = TaskStatus.STOPPED
            task.summary = "Stopped by a human."
            raise
        except Exception as exc:
            log.exception("task %s failed", task.id)
            task.status = TaskStatus.FAILED
            task.summary = f"Failed: {exc}"
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            await harvester.stop()
            self._sessions.pop(task.id, None)
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.disconnect()
            await self._store.save_task(task)
            with contextlib.suppress(Exception):
                await bridge.on_finished(task)

        return task

    # -- internals ----------------------------------------------------------

    def _prepare_workspace(self, task: Task) -> Path:
        workspace = Path(self._settings.workspace_root) / task.space_id / task.id
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def _build_prompt(self, task: Task) -> str:
        return (
            f"{task.brief}\n\n"
            f"(This came out of a live conversation. Title: {task.title!r}. "
            f"Use search_conversation if you need the exact wording, and share_artifact "
            f"as soon as you have something to show.)"
        )

    async def _pump(
        self,
        task: Task,
        bridge: TaskBridge,
        events: asyncio.Queue[Any],
        idle: asyncio.Event,
    ) -> None:
        """Translate session events into conversation activity."""
        while True:
            event = await events.get()
            data = getattr(event, "data", None)
            try:
                match data:
                    case ToolExecutionStartData():
                        await bridge.on_tool_start(task, data.tool_name, _describe_tool(data))
                    case ToolExecutionCompleteData():
                        await bridge.on_tool_complete(task, bool(data.success), data.error)
                    case AssistantMessageData():
                        if data.content:
                            bridge.record_message(task.id, data.content)
                    case UserInputRequestedData():
                        # Handled by on_user_input_request; surfaced here for the feed only.
                        await bridge.on_tool_start(task, "ask", data.question)
                    case SessionErrorData():
                        log.warning("session error on %s: %r", task.id, data)
                    case SessionIdleData():
                        idle.set()
                    case _:
                        pass
            except Exception:
                log.exception("failed handling session event for %s", task.id)

    def _permission_handler(
        self, task: Task, bridge: TaskBridge, workspace: Path
    ) -> Callable[..., Awaitable[Any]]:
        async def handler(request: Any, _invocation: Any = None) -> Any:
            assessment = classify(request, workspace)
            if not assessment.needs_human:
                return PermissionDecisionApproveOnce()

            approved = await bridge.request_approval(
                task, summary=assessment.summary, detail=assessment.detail or describe(request)
            )
            if approved:
                return PermissionDecisionApproveOnce()
            return PermissionDecisionReject(
                feedback=(
                    "A human declined this. Do not retry it; find another approach that "
                    "stays inside your working directory, or explain why you cannot."
                )
            )

        return handler

    def _user_input_handler(self, task: Task, bridge: TaskBridge) -> Callable[..., Awaitable[Any]]:
        async def handler(request: Any, *_args: Any) -> Any:
            question = str(getattr(request, "question", "") or "The agent has a question.")
            choices = [str(c) for c in (getattr(request, "choices", None) or [])]
            answer = await bridge.ask_team(task, question, choices)
            return answer if answer is not None else ""

        return handler

    async def _on_artifact(
        self,
        task: Task,
        artifact: Artifact,
        bridge: TaskBridge,
        harvester: ArtifactHarvester | None = None,
    ) -> None:
        is_new = await self._store.add_artifact(artifact)
        if not is_new:
            return
        if harvester is not None:
            harvester.mark_known(Path(artifact.path))
        await bridge.deliver_artifact(task, artifact)
        await self._store.mark_artifact_delivered(artifact.id)


def _describe_tool(data: ToolExecutionStartData) -> str:
    args = data.arguments if isinstance(data.arguments, dict) else {}
    for key in ("command", "path", "file_path", "query", "url"):
        if value := args.get(key):
            text = " ".join(str(value).split())
            return text if len(text) <= 120 else text[:119] + "…"
    description = data.tool_description
    return " ".join(str(description).split()) if description else ""


class TaskBridge:
    """What the runner needs from the outside world.

    Implemented by the orchestrator; stubbed in tests. Keeping it as a plain class with
    no-op defaults means a partial implementation is still safe to run.
    """

    async def on_started(self, task: Task) -> None: ...

    async def on_finished(self, task: Task) -> None: ...

    async def on_tool_start(self, task: Task, tool_name: str, detail: str) -> None: ...

    async def on_tool_complete(self, task: Task, success: bool, error: str | None) -> None: ...

    async def post_update(self, task: Task, text: str) -> None: ...

    async def ask_team(self, task: Task, question: str, choices: list[str]) -> str | None:
        return None

    async def request_approval(self, task: Task, *, summary: str, detail: str) -> bool:
        return False

    async def deliver_artifact(self, task: Task, artifact: Artifact) -> None: ...

    def visual_attachments(self, task: Task) -> list[dict]:
        return []

    def record_message(self, task_id: str, content: str) -> None: ...

    def last_message(self, task_id: str) -> str | None:
        return None
