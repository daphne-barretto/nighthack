"""A tiny async pub/sub bus.

This exists for one specific reason: the Zoom RTMS SDK invokes its callbacks on its own
poll threads (the native extension has thread affinity), while everything downstream —
detection, the Copilot SDK, aiohttp — lives on the asyncio loop. Callbacks must therefore
do nothing but hand the event across the thread boundary and return immediately, or they
stall the SDK's poll cycle.

:meth:`EventBus.publish_threadsafe` is the bridge.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

Handler = Callable[[Any], Awaitable[None]]


class EventBus:
    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop
        self._queues: list[asyncio.Queue] = []
        self._handlers: dict[str, list[Handler]] = {}

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # -- publishing ---------------------------------------------------------

    def publish_nowait(self, event: Any) -> None:
        """Publish from the asyncio loop thread."""
        for queue in list(self._queues):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:  # pragma: no cover - unbounded queues in practice
                log.warning("event bus queue full, dropping %r", event)

    def publish_threadsafe(self, event: Any) -> None:
        """Publish from a non-asyncio thread (e.g. an RTMS SDK poll thread)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            log.debug("no loop bound, dropping event %r", event)
            return
        loop.call_soon_threadsafe(self.publish_nowait, event)

    # -- consuming ----------------------------------------------------------

    @contextlib.contextmanager
    def subscription(self):
        queue: asyncio.Queue = asyncio.Queue()
        self._queues.append(queue)
        try:
            yield queue
        finally:
            with contextlib.suppress(ValueError):
                self._queues.remove(queue)

    async def stream(self) -> AsyncIterator[Any]:
        with self.subscription() as queue:
            while True:
                yield await queue.get()

    # -- named topics (used for task-scoped signalling) ---------------------

    def on(self, topic: str, handler: Handler) -> Callable[[], None]:
        self._handlers.setdefault(topic, []).append(handler)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._handlers[topic].remove(handler)

        return unsubscribe

    async def emit(self, topic: str, payload: Any) -> None:
        for handler in list(self._handlers.get(topic, [])):
            try:
                await handler(payload)
            except Exception:
                log.exception("handler for topic %s failed", topic)
