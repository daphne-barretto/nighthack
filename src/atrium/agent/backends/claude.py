"""Claude Agent SDK backend.

This is the backend that made the latency target reachable. The measurement that
drove its design:

    one-shot `claude -p` subprocess ......... 5.3 - 14.1 s   (process boot dominates)
    warm persistent client, haiku ........... 1.10 - 1.68 s  (median 1.41 s)

The entire difference is process startup, so the rule this module enforces is:
**never spawn a process on the critical path.** Boot pays for the warm clients;
requests only pay for inference.

Two warm things are kept:

``_answers``
    A small ring of clients with no tools and no working directory, used for the
    sub-five-second answer path. Each request gets a fresh ``session_id`` so
    turns stay independent while sharing one already-running process.

``_pool``
    Pre-connected clients, each already bound to its own workspace directory. A
    client's working directory is fixed when it connects, so the pool hands out
    *(client, directory)* pairs and the task adopts the directory rather than the
    other way round. That is what removes cold-start from the deliverable path.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import (
    AgentBackend,
    AgentEvent,
    BackendHealth,
    BackendUnavailable,
    EventKind,
    Guard,
)

log = logging.getLogger(__name__)

# Recycle a warm answer client after this many turns. The process holds every
# session it has served, so it is cheaper to restart occasionally than to let a
# three-hour meeting accumulate state.
_ANSWER_RECYCLE_AFTER = 80

# Tools the deliverable path gets by default. Deliberately small: every extra
# tool is prompt weight and another way for the agent to wander off task.
DEFAULT_TOOLS = ["Bash", "Write", "Read", "Edit", "Glob", "Grep"]


@dataclass
class _Slot:
    """A warm client married to the directory it will always work in."""

    client: Any
    workspace: Path
    busy: bool = False
    # The policy for the task CURRENTLY running on this slot. Mutable on purpose:
    # the client (and its can_use_tool callback) outlives any one task, so the
    # callback reads whatever guard the active task installed. One slot runs one
    # task at a time, so there is no race.
    guard: Guard | None = None


class ClaudeBackend(AgentBackend):
    name = "claude"

    def __init__(
        self,
        *,
        answer_model: str = "haiku",
        agent_model: str = "sonnet",
        pool_size: int = 1,
        answer_clients: int = 1,
        pool_root: Path | None = None,
    ) -> None:
        self._answer_model = answer_model
        self._agent_model = agent_model
        self._pool_size = max(0, pool_size)
        self._answer_clients = max(1, answer_clients)
        self._pool_root = Path(pool_root or Path.cwd() / "workspaces" / "_pool")

        self._answers: list[Any] = []
        self._answer_turns = 0
        self._answer_lock = asyncio.Lock()
        self._answer_rr = 0

        self._pool: list[_Slot] = []
        self._pool_lock = asyncio.Lock()
        self._started = False

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        try:
            from claude_agent_sdk import CLINotFoundError  # noqa: F401
        except ImportError as exc:  # pragma: no cover - import guard
            raise BackendUnavailable(
                "claude-agent-sdk is not installed. `pip install claude-agent-sdk`"
            ) from exc

        try:
            for _ in range(self._answer_clients):
                self._answers.append(await self._new_answer_client())
        except Exception as exc:
            raise BackendUnavailable(f"could not start a Claude client: {exc}") from exc

        # Warm agent slots are best-effort: a task can still run on a cold client,
        # it just pays the connect cost. Failing boot over this would be worse.
        for index in range(self._pool_size):
            try:
                self._pool.append(await self._new_slot(index))
            except Exception:
                log.warning("could not pre-warm agent slot %d", index, exc_info=True)

        self._started = True
        log.info(
            "claude backend ready (%d answer client(s), %d warm agent slot(s))",
            len(self._answers),
            len(self._pool),
        )

    async def close(self) -> None:
        for client in self._answers:
            with contextlib.suppress(Exception):
                await client.disconnect()
        self._answers.clear()
        for slot in self._pool:
            with contextlib.suppress(Exception):
                await slot.client.disconnect()
        self._pool.clear()
        self._started = False

    async def health(self) -> BackendHealth:
        if not self._started:
            return BackendHealth(self.name, False, "not started")
        alive = len(self._answers) + sum(1 for s in self._pool if not s.busy)
        return BackendHealth(
            self.name,
            bool(self._answers),
            f"{len(self._answers)} answer, {len(self._pool)} agent slot(s), {alive} idle",
            model=self._answer_model,
        )

    # -- warm client construction -------------------------------------------

    async def _new_answer_client(self) -> Any:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        options = ClaudeAgentOptions(
            model=self._answer_model,
            allowed_tools=[],
            tools=[],
            # Isolate from the host's Claude Code configuration: a developer's
            # CLAUDE.md or MCP servers must never leak into a meeting answer.
            setting_sources=[],
            strict_mcp_config=True,
            permission_mode="bypassPermissions",
            max_turns=1,
        )
        client = ClaudeSDKClient(options=options)
        await client.connect()
        return client

    async def _new_slot(self, index: int) -> _Slot:
        workspace = self._pool_root / f"slot_{index}"
        return await self._connect_agent_slot(
            workspace, model=None, allowed_tools=None, mcp_servers=None
        )

    async def _connect_agent_slot(
        self,
        workspace: Path,
        *,
        model: str | None,
        allowed_tools: list[str] | None,
        mcp_servers: dict[str, Any] | None,
    ) -> _Slot:
        """Connect one agent client with REAL permission enforcement.

        The enforcement point is ``can_use_tool``: the SDK consults it before
        executing every tool call, and a deny here means the tool does not run.
        This is not optional decoration — an earlier revision only *labelled*
        denied calls in the activity feed while ``bypassPermissions`` let them
        execute anyway, which was proven live by asking the agent to write
        ``/tmp/atrium_escape_proof.txt`` through the guard: the panel said
        "blocked" and the file appeared regardless.

        ``permission_mode`` must therefore NOT be ``bypassPermissions`` (which
        skips the callback entirely).
        """
        from claude_agent_sdk import (
            ClaudeAgentOptions,
            ClaudeSDKClient,
            PermissionResultAllow,
            PermissionResultDeny,
        )

        workspace.mkdir(parents=True, exist_ok=True)
        slot = _Slot(client=None, workspace=workspace)

        async def can_use_tool(tool_name: str, tool_input: dict, _ctx: Any) -> Any:
            guard = slot.guard
            if guard is None:
                # No task installed a policy — nothing should be running. Fail
                # closed rather than assume.
                return PermissionResultDeny(
                    message="no active task policy", interrupt=False
                )
            try:
                decision = guard(tool_name, dict(tool_input or {}))
            except Exception:  # noqa: BLE001 - a broken guard must not mean "allowed"
                log.exception("permission guard raised; denying")
                return PermissionResultDeny(message="guard error", interrupt=False)
            if decision.allow:
                return PermissionResultAllow()
            log.warning("guard denied %s: %s", tool_name, decision.reason)
            return PermissionResultDeny(message=decision.reason, interrupt=False)

        options = ClaudeAgentOptions(
            model=model or self._agent_model,
            cwd=str(workspace),
            # `tools` restricts which tools EXIST. Deliberately NOT
            # `allowed_tools`: that is a permission allowlist, and any tool on
            # it is pre-approved — which SHADOWS can_use_tool, so the guard was
            # never consulted and "blocked" writes executed anyway. Proven live
            # before this change: the /tmp escape file appeared twice.
            tools=list(allowed_tools or DEFAULT_TOOLS),
            mcp_servers=mcp_servers or {},
            setting_sources=[],
            strict_mcp_config=True,
            # Host skills are irrelevant to a meeting task and cost a turn to
            # load and consider.
            skills=[],
            # "default" so every tool call routes through can_use_tool.
            permission_mode="default",
            can_use_tool=can_use_tool,
            include_partial_messages=True,
        )
        slot.client = ClaudeSDKClient(options=options)
        await slot.client.connect()
        return slot

    # -- the fast path ------------------------------------------------------

    async def answer(
        self,
        prompt: str,
        *,
        system: str,
        model: str | None = None,
        timeout: float = 25.0,
    ) -> str:
        if not self._started:
            await self.start()

        async with self._answer_lock:
            client = self._answers[self._answer_rr % len(self._answers)]
            self._answer_rr += 1
            self._answer_turns += 1
            recycle = self._answer_turns >= _ANSWER_RECYCLE_AFTER

            try:
                async with asyncio.timeout(timeout):
                    # A fresh session id per request keeps turns independent while
                    # still reusing the already-running process.
                    await client.query(
                        f"{system}\n\n---\n\n{prompt}" if system else prompt,
                        session_id=f"answer-{uuid.uuid4().hex[:12]}",
                    )
                    return await self._collect_text(client)
            except TimeoutError:
                with contextlib.suppress(Exception):
                    await client.interrupt()
                raise
            finally:
                if recycle:
                    self._answer_turns = 0
                    with contextlib.suppress(Exception):
                        await client.disconnect()
                    idx = self._answers.index(client)
                    with contextlib.suppress(Exception):
                        self._answers[idx] = await self._new_answer_client()

    async def _collect_text(self, client: Any) -> str:
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

        chunks: list[str] = []
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
            elif isinstance(message, ResultMessage):
                break
        return "".join(chunks).strip()

    # -- the deliverable path -----------------------------------------------

    async def _acquire(self) -> tuple[_Slot, bool]:
        """Take a warm slot if one is free, else build a throwaway one."""
        async with self._pool_lock:
            for slot in self._pool:
                if not slot.busy:
                    slot.busy = True
                    _wipe(slot.workspace)
                    return slot, False
        index = len(self._pool) + int(uuid.uuid4().int % 1000)
        slot = await self._new_slot(index)
        slot.busy = True
        return slot, True

    async def _release(self, slot: _Slot, throwaway: bool) -> None:
        if throwaway:
            with contextlib.suppress(Exception):
                await slot.client.disconnect()
            with contextlib.suppress(OSError):
                shutil.rmtree(slot.workspace, ignore_errors=True)
            return
        # A pooled directory is scratch space shared by every task that lands on
        # this slot. Anything left behind would be harvested as the *next*
        # task's output, so callers must copy out what they want to keep.
        _wipe(slot.workspace)
        async with self._pool_lock:
            slot.busy = False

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
        if not self._started:
            await self.start()

        # A warm slot brings its own directory. Custom tool sets, connectors or a
        # model override cannot be applied to an already-connected client, so
        # those requests get a purpose-built one instead.
        needs_custom = bool(mcp_servers) or (
            allowed_tools is not None and list(allowed_tools) != DEFAULT_TOOLS
        )
        if needs_custom or model not in (None, self._agent_model):
            slot = await self._connect_agent_slot(
                workspace, model=model, allowed_tools=allowed_tools, mcp_servers=mcp_servers
            )
            slot.busy = True
            throwaway = True
        else:
            slot, throwaway = await self._acquire()

        # Install the task's policy BEFORE any tool can run. From here until
        # release, can_use_tool consults exactly this guard.
        slot.guard = guard
        try:
            # Tell the caller where work will actually land — with a pooled slot
            # that is the slot's own directory, not the one it asked for.
            yield AgentEvent(EventKind.STARTED, meta={"workspace": str(slot.workspace)})
            async for event in self._drive(slot, prompt, system, guard, budget_seconds):
                yield event
        finally:
            slot.guard = None
            # The caller's workspace is wherever the slot actually worked.
            await self._release(slot, throwaway)

    async def _drive(
        self,
        slot: _Slot,
        prompt: str,
        system: str,
        guard: Guard | None,
        budget_seconds: float,
    ) -> AsyncIterator[AgentEvent]:
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            TextBlock,
            ToolResultBlock,
            ToolUseBlock,
        )

        final: list[str] = []
        try:
            async with asyncio.timeout(budget_seconds):
                await slot.client.query(
                    f"{system}\n\n---\n\n{prompt}" if system else prompt,
                    session_id=f"task-{uuid.uuid4().hex[:12]}",
                )
                async for message in slot.client.receive_response():
                    if isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, TextBlock) and block.text.strip():
                                final.append(block.text)
                                yield AgentEvent(EventKind.MESSAGE, text=block.text)
                            elif isinstance(block, ToolUseBlock):
                                blocked = self._check(guard, block)
                                if blocked is not None:
                                    yield blocked
                                    continue
                                yield AgentEvent(
                                    EventKind.TOOL_START,
                                    tool=block.name,
                                    detail=_describe(block.input),
                                )
                    elif isinstance(message, ResultMessage):
                        yield AgentEvent(
                            EventKind.RESULT,
                            # The LAST message, not every message concatenated:
                            # this text is read into the meeting, and the agent's
                            # running commentary is not the result.
                            text=(final[-1] if final else "").strip(),
                            meta={
                                "cost_usd": getattr(message, "total_cost_usd", None),
                                "duration_ms": getattr(message, "duration_ms", None),
                                "is_error": bool(getattr(message, "is_error", False)),
                            },
                        )
                        return
                    elif isinstance(message, ToolResultBlock):  # pragma: no cover
                        yield AgentEvent(EventKind.TOOL_END, ok=True)
        except TimeoutError:
            with contextlib.suppress(Exception):
                await slot.client.interrupt()
            yield AgentEvent(
                EventKind.ERROR,
                text=f"Stopped after {budget_seconds:.0f}s without finishing.",
                ok=False,
            )
            return
        except Exception as exc:  # noqa: BLE001 - must surface, never crash the loop
            log.exception("claude backend run failed")
            yield AgentEvent(EventKind.ERROR, text=f"Agent failed: {exc}", ok=False)
            return

        # The stream ended without a ResultMessage — still terminate cleanly.
        yield AgentEvent(EventKind.RESULT, text=(final[-1] if final else "").strip())

    @staticmethod
    def _check(guard: Guard | None, block: Any) -> AgentEvent | None:
        """Run the guard, failing closed if it misbehaves."""
        if guard is None:
            return None
        try:
            decision = guard(block.name, dict(block.input or {}))
        except Exception:  # noqa: BLE001 - a broken guard must not mean "allowed"
            log.exception("permission guard raised; denying")
            return AgentEvent(
                EventKind.TOOL_END, tool=block.name, ok=False, detail="guard error"
            )
        if decision.allow:
            return None
        log.warning("guard blocked %s: %s", block.name, decision.reason)
        return AgentEvent(
            EventKind.TOOL_END,
            tool=block.name,
            ok=False,
            detail=f"blocked: {decision.reason}",
        )


def _wipe(directory: Path) -> None:
    """Empty a scratch directory without removing it (the client's cwd lives here)."""
    with contextlib.suppress(OSError):
        for child in directory.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


def _describe(payload: Any) -> str:
    """One short line describing a tool call, for the live activity feed."""
    if not isinstance(payload, dict):
        return ""
    for key in ("command", "file_path", "path", "pattern", "query", "url"):
        value = payload.get(key)
        if value:
            text = " ".join(str(value).split())
            return text if len(text) <= 110 else text[:109] + "…"
    return ""
