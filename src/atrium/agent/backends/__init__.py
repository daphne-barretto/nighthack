"""Backend selection.

``ATRIUM_AGENT_BACKEND`` picks one by name. The default, ``auto``, probes each
candidate in preference order and takes the first that actually starts.

That probing is deliberate. Atrium previously hard-wired one SDK, and when its
credential expired the whole product went quiet — the detector caught the
exception, logged nothing useful, and every meeting simply had no agent in it.
Boot now either produces a working backend or says loudly which ones it tried
and why each failed.
"""

from __future__ import annotations

import logging

from ...settings import Settings
from .base import (
    AgentBackend,
    AgentEvent,
    BackendHealth,
    BackendUnavailable,
    EventKind,
    Guard,
    GuardDecision,
)
from .local import LocalBackend

log = logging.getLogger(__name__)

__all__ = [
    "AgentBackend",
    "AgentEvent",
    "BackendHealth",
    "BackendUnavailable",
    "EventKind",
    "Guard",
    "GuardDecision",
    "LocalBackend",
    "build_backend",
    "AVAILABLE",
]

# Preference order for ``auto``. Claude leads because it authenticates off the
# host's existing CLI login and needs no separate credential.
AVAILABLE = ("claude", "copilot", "local")


def _construct(name: str, settings: Settings) -> AgentBackend:
    if name == "claude":
        from .claude import ClaudeBackend

        return ClaudeBackend(
            answer_model=settings.claude_answer_model,
            agent_model=settings.claude_agent_model,
            pool_size=settings.warm_pool_size,
            pool_root=settings.workspace_root / "_pool",
        )
    if name == "copilot":
        from .copilot import CopilotBackend

        return CopilotBackend(settings=settings)
    if name == "local":
        return LocalBackend()
    raise ValueError(f"unknown agent backend {name!r} (known: {', '.join(AVAILABLE)})")


async def build_backend(settings: Settings) -> AgentBackend:
    """Start and return the configured backend.

    An explicitly-named backend that fails to start raises, because silently
    falling back to something else would hide exactly the failure the operator
    asked about. ``auto`` is the mode that is allowed to shop around.
    """
    choice = (settings.agent_backend or "auto").strip().lower()

    if choice != "auto":
        backend = _construct(choice, settings)
        await backend.start()
        log.info("agent backend: %s", backend.name)
        return backend

    failures: list[str] = []
    for name in AVAILABLE:
        try:
            backend = _construct(name, settings)
            await backend.start()
        except BackendUnavailable as exc:
            failures.append(f"{name}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - keep probing the next candidate
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        if failures:
            log.warning("agent backends unavailable — %s", "; ".join(failures))
        log.info("agent backend: %s (auto-selected)", backend.name)
        return backend

    raise BackendUnavailable(
        "no agent backend could start. Tried:\n  " + "\n  ".join(failures)
    )
