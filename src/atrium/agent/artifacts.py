"""Watches a task workspace and publishes anything the agent produces.

This is the belt-and-braces half of artifact delivery. The agent *can* call the
``share_artifact`` tool deliberately, but agents routinely finish a chart and simply say
"done" without publishing it. The harvester means the file shows up in Zoom anyway —
which is the difference between the demo working and not.

Files are only published once they look *settled*: a matplotlib PNG is written
incrementally, so publishing on the first change event would deliver a truncated image.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..models import Artifact

log = logging.getLogger(__name__)

PUBLISHABLE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".csv", ".tsv", ".json",
    ".md", ".txt", ".html", ".pdf", ".ipynb",
}

IGNORED_PARTS = {
    ".git", "__pycache__", ".venv", "venv", "node_modules",
    ".ipynb_checkpoints", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".copilot", ".atrium",
}

ArtifactSink = Callable[[Artifact], Awaitable[None]]


def is_publishable(path: Path, root: Path) -> bool:
    if path.suffix.lower() not in PUBLISHABLE_SUFFIXES:
        return False
    try:
        relative = path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return not (set(relative.parts) & IGNORED_PARTS)


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ArtifactHarvester:
    """Publishes new/changed files in ``root`` to ``sink`` exactly once each."""

    def __init__(
        self,
        task_id: str,
        root: Path,
        sink: ArtifactSink,
        *,
        max_bytes: int = 20 * 1024 * 1024,
        settle_seconds: float = 0.6,
        poll_interval: float = 1.0,
    ) -> None:
        self.task_id = task_id
        self.root = Path(root)
        self._sink = sink
        self._max_bytes = max_bytes
        self._settle_seconds = settle_seconds
        self._poll_interval = poll_interval
        self._seen: dict[str, str] = {}
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name=f"harvest-{self.task_id}")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        # A poll loop rather than watchfiles' change stream: agents write files via bash
        # redirects, python, and editors, and polling a per-task directory is cheap and
        # uniform across all of them.
        try:
            while not self._stop.is_set():
                await self.sweep()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval)
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("artifact harvester for %s crashed", self.task_id)

    async def sweep(self) -> list[Artifact]:
        """Scan once and publish anything new. Safe to call directly in tests."""
        published: list[Artifact] = []
        if not self.root.exists():
            return published

        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or not is_publishable(path, self.root):
                continue
            artifact = await self._maybe_publish(path)
            if artifact is not None:
                published.append(artifact)
        return published

    async def _maybe_publish(self, path: Path) -> Artifact | None:
        try:
            size = path.stat().st_size
        except OSError:
            return None
        if size == 0:
            return None
        if size > self._max_bytes:
            if self._seen.get(str(path)) != "__too_large__":
                self._seen[str(path)] = "__too_large__"
                log.info("skipping oversized artifact %s (%d bytes)", path, size)
            return None

        # Wait for the file to stop growing before hashing, so partially-written
        # images are never delivered.
        await asyncio.sleep(self._settle_seconds)
        try:
            if path.stat().st_size != size:
                return None
            digest = hash_file(path)
        except OSError:
            return None

        if self._seen.get(str(path)) == digest:
            return None
        self._seen[str(path)] = digest

        artifact = Artifact(
            task_id=self.task_id,
            path=str(path),
            filename=path.name,
            content_hash=digest,
            size=size,
            caption=f"{path.relative_to(self.root)}",
        )
        try:
            await self._sink(artifact)
        except Exception:
            log.exception("failed publishing artifact %s", path)
            return None
        return artifact

    def mark_known(self, path: Path) -> None:
        """Record a file as already delivered (used when the agent shares it explicitly)."""
        with contextlib.suppress(OSError):
            self._seen[str(path)] = hash_file(path)
