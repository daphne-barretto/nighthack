"""GitHub Copilot SDK backend.

Kept as a first-class option because it was Atrium's original engine and remains
the right choice on an account with a Copilot subscription. It is no longer the
default only because it cannot authenticate on this machine.

The one behaviour this module cares most about is **failing loudly**. The
previous integration created its client lazily inside the detector, so an
expired token surfaced as a swallowed exception and a pipeline that simply went
quiet — the hardest possible failure to diagnose during a live meeting. Here,
:meth:`start` probes authentication up front and raises
:class:`BackendUnavailable` with the real error, which is what lets ``auto``
move on to a backend that works.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ...settings import Settings, get_settings
from .base import (
    AgentBackend,
    AgentEvent,
    BackendHealth,
    BackendUnavailable,
    EventKind,
    Guard,
)

log = logging.getLogger(__name__)

_START_TIMEOUT_S = 120.0
_PROBE_TIMEOUT_S = 45.0


class CopilotBackend(AgentBackend):
    name = "copilot"

    def __init__(self, *, settings: Settings | None = None, client: Any = None) -> None:
        self._settings = settings or get_settings()
        self._client = client
        self._owns_client = client is None
        self._models: set[str] = set()

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        if self._client is None:
            try:
                from copilot import CopilotClient
            except ImportError as exc:  # pragma: no cover - import guard
                raise BackendUnavailable("github-copilot-sdk is not installed") from exc
            client = CopilotClient(**self._settings.copilot_auth_kwargs())
            try:
                async with asyncio.timeout(_START_TIMEOUT_S):
                    await client.start()
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await client.stop()
                raise BackendUnavailable(f"could not start the Copilot runtime: {exc}") from exc
            self._client = client

        # Probe auth now. `models.list` is the cheapest call that actually
        # exercises the credential, and an expired token fails here rather than
        # silently in the middle of a meeting.
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT_S):
                models = await self._client.list_models()
        except Exception as exc:
            await self.close()
            raise BackendUnavailable(f"Copilot authentication failed: {exc}") from exc

        self._models = {getattr(m, "id", str(m)) for m in models}
        for label, wanted in (
            ("ATRIUM_MODEL", self._settings.model),
            ("ATRIUM_DETECTOR_MODEL", self._settings.detector_model),
        ):
            if wanted not in self._models:
                raise BackendUnavailable(
                    f"{label}={wanted!r} is not available to this account. "
                    f"Available: {', '.join(sorted(self._models)) or '(none)'}"
                )
        log.info("copilot backend ready (%d models)", len(self._models))

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            with contextlib.suppress(Exception):
                await self._client.stop()
        self._client = None

    async def health(self) -> BackendHealth:
        if self._client is None:
            return BackendHealth(self.name, False, "not started")
        return BackendHealth(
            self.name, True, f"{len(self._models)} models", model=self._settings.model
        )

    # -- the fast path ------------------------------------------------------

    async def answer(
        self,
        prompt: str,
        *,
        system: str,
        model: str | None = None,
        timeout: float = 25.0,
    ) -> str:
        from copilot import PermissionHandler
        from copilot.session_events import AssistantMessageData

        if self._client is None:
            await self.start()

        session = await self._client.create_session(
            model=model or self._settings.fast_answer_model,
            on_permission_request=PermissionHandler.approve_all,
            system_message={"mode": "replace", "content": system},
            # No tools at all: this path exists to answer, not to explore.
            available_tools=[],
            skip_custom_instructions=True,
            skip_embedding_retrieval=True,
            enable_config_discovery=False,
            memory={"enabled": False},
        )
        try:
            event = await session.send_and_wait(prompt, timeout=timeout)
        finally:
            with contextlib.suppress(Exception):
                await session.disconnect()
        if event is None:
            return ""
        data = getattr(event, "data", None)
        if isinstance(data, AssistantMessageData):
            return (data.content or "").strip()
        return ""

    # -- the deliverable path -----------------------------------------------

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
        from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject
        from copilot.session_events import (
            AssistantMessageData,
            SessionIdleData,
            ToolExecutionCompleteData,
            ToolExecutionStartData,
        )

        if self._client is None:
            await self.start()

        workspace.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()

        def on_event(event: Any) -> None:
            # Invoked on an SDK thread — hand across the boundary and return.
            loop.call_soon_threadsafe(queue.put_nowait, event)

        async def on_permission(request: Any, _invocation: Any = None) -> Any:
            if guard is None:
                return PermissionDecisionApproveOnce()
            name = getattr(request, "tool_name", "") or type(request).__name__
            payload = {
                "command": getattr(request, "full_command_text", "") or "",
                "file_path": getattr(request, "file_name", "") or "",
                "path": getattr(request, "path", "") or "",
                "url": getattr(request, "url", "") or "",
            }
            try:
                decision = guard(name, payload)
            except Exception:  # noqa: BLE001 - a broken guard means deny
                log.exception("permission guard raised; denying")
                return PermissionDecisionReject(feedback="guard error")
            if decision.allow:
                return PermissionDecisionApproveOnce()
            return PermissionDecisionReject(feedback=decision.reason)

        session = await self._client.create_session(
            model=model or self._settings.model,
            working_directory=str(workspace),
            streaming=True,
            system_message={"mode": "append", "content": system},
            mcp_servers=mcp_servers or {},
            memory={"enabled": False},
            infinite_sessions={"enabled": False},
            skip_custom_instructions=True,
            skip_embedding_retrieval=True,
            enable_config_discovery=False,
            on_permission_request=on_permission,
            on_event=on_event,
        )

        yield AgentEvent(EventKind.STARTED, meta={"workspace": str(workspace)})
        final: list[str] = []
        try:
            await session.send(prompt)
            async with asyncio.timeout(budget_seconds):
                while True:
                    event = await queue.get()
                    data = getattr(event, "data", None)
                    if isinstance(data, ToolExecutionStartData):
                        yield AgentEvent(
                            EventKind.TOOL_START,
                            tool=data.tool_name,
                            detail=_describe(data),
                        )
                    elif isinstance(data, ToolExecutionCompleteData):
                        yield AgentEvent(
                            EventKind.TOOL_END, ok=bool(data.success), detail=data.error or ""
                        )
                    elif isinstance(data, AssistantMessageData):
                        if data.content:
                            final.append(data.content)
                            yield AgentEvent(EventKind.MESSAGE, text=data.content)
                    elif isinstance(data, SessionIdleData):
                        break
            yield AgentEvent(EventKind.RESULT, text="".join(final).strip())
        except TimeoutError:
            with contextlib.suppress(Exception):
                await session.abort()
            yield AgentEvent(
                EventKind.ERROR,
                text=f"Stopped after {budget_seconds:.0f}s without finishing.",
                ok=False,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("copilot backend run failed")
            yield AgentEvent(EventKind.ERROR, text=f"Agent failed: {exc}", ok=False)
        finally:
            with contextlib.suppress(Exception):
                await session.disconnect()


def _describe(data: Any) -> str:
    args = data.arguments if isinstance(getattr(data, "arguments", None), dict) else {}
    for key in ("command", "path", "file_path", "query", "url"):
        if value := args.get(key):
            text = " ".join(str(value).split())
            return text if len(text) <= 110 else text[:109] + "…"
    description = getattr(data, "tool_description", "") or ""
    return " ".join(str(description).split())
