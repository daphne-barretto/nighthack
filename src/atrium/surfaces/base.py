from __future__ import annotations

import logging
from abc import ABC, abstractmethod

from typing import Any

log = logging.getLogger(__name__)


class Surface(ABC):
    """Platform-agnostic interface the orchestrator uses to talk back to humans."""

    @abstractmethod
    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None: ...

    @abstractmethod
    async def post_proposal(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        brief: str,
        evidence: list[str],
        seconds: int,
    ) -> str | None: ...

    @abstractmethod
    async def update_proposal_countdown(
        self,
        space_id: str,
        message_id: str,
        *,
        task_id: str,
        title: str,
        seconds_left: int,
    ) -> None: ...

    @abstractmethod
    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
    ) -> str | None: ...

    @abstractmethod
    async def post_approval(
        self,
        space_id: str,
        *,
        task_id: str,
        request_id: str,
        summary: str,
        detail: str,
        thread_id: str | None = None,
    ) -> str | None: ...

    @abstractmethod
    async def post_artifact(
        self,
        space_id: str,
        *,
        task_id: str,
        filename: str,
        url: str,
        caption: str,
        is_image: bool,
        local_path: str | None = None,
        thread_id: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def post_result(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        summary: str,
        artifact_urls: list[str],
        thread_id: str | None = None,
        post_to_chat: bool = True,
    ) -> None: ...

    @abstractmethod
    async def create_thread(self, space_id: str, root_message_id: str) -> str | None: ...

    @abstractmethod
    async def close(self) -> None: ...


class NullSurface(Surface):
    """No-op surface for dev/replay mode when Zoom credentials are absent."""

    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None:
        log.debug("NullSurface.post_text space=%s text=%.80r", space_id, text)
        return None

    async def post_proposal(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        brief: str,
        evidence: list[str],
        seconds: int,
    ) -> str | None:
        log.debug("NullSurface.post_proposal space=%s task=%s title=%r", space_id, task_id, title)
        return None

    async def update_proposal_countdown(
        self,
        space_id: str,
        message_id: str,
        *,
        task_id: str,
        title: str,
        seconds_left: int,
    ) -> None:
        log.debug(
            "NullSurface.update_proposal_countdown space=%s msg=%s seconds=%d",
            space_id,
            message_id,
            seconds_left,
        )

    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
    ) -> str | None:
        log.debug("NullSurface.post_question space=%s task=%s", space_id, task_id)
        return None

    async def post_approval(
        self,
        space_id: str,
        *,
        task_id: str,
        request_id: str,
        summary: str,
        detail: str,
        thread_id: str | None = None,
    ) -> str | None:
        log.debug(
            "NullSurface.post_approval space=%s task=%s req=%s", space_id, task_id, request_id
        )
        return None

    async def post_artifact(
        self,
        space_id: str,
        *,
        task_id: str,
        filename: str,
        url: str,
        caption: str,
        is_image: bool,
        local_path: str | None = None,
        thread_id: str | None = None,
    ) -> None:
        log.debug("NullSurface.post_artifact space=%s task=%s file=%s", space_id, task_id, filename)

    async def post_result(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        summary: str,
        artifact_urls: list[str],
        thread_id: str | None = None,
        post_to_chat: bool = True,
    ) -> None:
        log.debug("NullSurface.post_result space=%s task=%s title=%r", space_id, task_id, title)

    async def create_thread(self, space_id: str, root_message_id: str) -> str | None:
        log.debug("NullSurface.create_thread space=%s root=%s", space_id, root_message_id)
        return None

    async def close(self) -> None:
        log.debug("NullSurface.close")


class CompositeSurface(Surface):
    """Fans every call out to multiple child surfaces.

    Per-child exceptions are swallowed so one broken surface cannot prevent
    delivery to the others. For methods that return a value, the first
    non-None child result is returned.
    """

    def __init__(self, surfaces: list[Surface]) -> None:
        self._surfaces = surfaces

    async def post_text(
        self, space_id: str, text: str, thread_id: str | None = None
    ) -> str | None:
        first: str | None = None
        for s in self._surfaces:
            try:
                r = await s.post_text(space_id, text, thread_id)
                if first is None:
                    first = r
            except Exception:
                log.exception("CompositeSurface.post_text error in %r", type(s).__name__)
        return first

    async def post_proposal(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        brief: str,
        evidence: list[str],
        seconds: int,
    ) -> str | None:
        first: str | None = None
        for s in self._surfaces:
            try:
                r = await s.post_proposal(
                    space_id,
                    task_id=task_id,
                    title=title,
                    brief=brief,
                    evidence=evidence,
                    seconds=seconds,
                )
                if first is None:
                    first = r
            except Exception:
                log.exception("CompositeSurface.post_proposal error in %r", type(s).__name__)
        return first

    async def update_proposal_countdown(
        self,
        space_id: str,
        message_id: str,
        *,
        task_id: str,
        title: str,
        seconds_left: int,
    ) -> None:
        for s in self._surfaces:
            try:
                await s.update_proposal_countdown(
                    space_id,
                    message_id,
                    task_id=task_id,
                    title=title,
                    seconds_left=seconds_left,
                )
            except Exception:
                log.exception(
                    "CompositeSurface.update_proposal_countdown error in %r", type(s).__name__
                )

    async def post_question(
        self,
        space_id: str,
        *,
        task_id: str,
        question: str,
        choices: list[str],
        thread_id: str | None = None,
    ) -> str | None:
        first: str | None = None
        for s in self._surfaces:
            try:
                r = await s.post_question(
                    space_id,
                    task_id=task_id,
                    question=question,
                    choices=choices,
                    thread_id=thread_id,
                )
                if first is None:
                    first = r
            except Exception:
                log.exception("CompositeSurface.post_question error in %r", type(s).__name__)
        return first

    async def post_approval(
        self,
        space_id: str,
        *,
        task_id: str,
        request_id: str,
        summary: str,
        detail: str,
        thread_id: str | None = None,
    ) -> str | None:
        first: str | None = None
        for s in self._surfaces:
            try:
                r = await s.post_approval(
                    space_id,
                    task_id=task_id,
                    request_id=request_id,
                    summary=summary,
                    detail=detail,
                    thread_id=thread_id,
                )
                if first is None:
                    first = r
            except Exception:
                log.exception("CompositeSurface.post_approval error in %r", type(s).__name__)
        return first

    async def post_artifact(
        self,
        space_id: str,
        *,
        task_id: str,
        filename: str,
        url: str,
        caption: str,
        is_image: bool,
        local_path: str | None = None,
        thread_id: str | None = None,
    ) -> None:
        for s in self._surfaces:
            try:
                await s.post_artifact(
                    space_id,
                    task_id=task_id,
                    filename=filename,
                    url=url,
                    caption=caption,
                    is_image=is_image,
                    local_path=local_path,
                    thread_id=thread_id,
                )
            except Exception:
                log.exception("CompositeSurface.post_artifact error in %r", type(s).__name__)

    async def post_result(
        self,
        space_id: str,
        *,
        task_id: str,
        title: str,
        summary: str,
        artifact_urls: list[str],
        thread_id: str | None = None,
        post_to_chat: bool = True,
    ) -> None:
        for s in self._surfaces:
            try:
                await s.post_result(
                    space_id,
                    task_id=task_id,
                    title=title,
                    summary=summary,
                    artifact_urls=artifact_urls,
                    thread_id=thread_id,
                    post_to_chat=post_to_chat,
                )
            except Exception:
                log.exception("CompositeSurface.post_result error in %r", type(s).__name__)

    async def send_chat_message(self, space_id: str, message: str) -> None:
        for s in self._surfaces:
            sender = getattr(s, "send_chat_message", None)
            if sender is None:
                continue
            try:
                await sender(space_id, message)
            except Exception:
                log.exception("CompositeSurface.send_chat_message error in %r", type(s).__name__)

    async def notify_pipeline(self, space_id: str, **kwargs: Any) -> None:
        for s in self._surfaces:
            notify = getattr(s, "notify_pipeline", None)
            if notify is None:
                continue
            try:
                await notify(space_id, **kwargs)
            except Exception:
                log.exception("CompositeSurface.notify_pipeline error in %r", type(s).__name__)

    async def post_agent_progress(self, space_id: str, **kwargs: Any) -> None:
        for s in self._surfaces:
            progress = getattr(s, "post_agent_progress", None)
            if progress is None:
                continue
            try:
                await progress(space_id, **kwargs)
            except Exception:
                log.exception("CompositeSurface.post_agent_progress error in %r", type(s).__name__)

    async def create_thread(self, space_id: str, root_message_id: str) -> str | None:
        first: str | None = None
        for s in self._surfaces:
            try:
                r = await s.create_thread(space_id, root_message_id)
                if first is None:
                    first = r
            except Exception:
                log.exception("CompositeSurface.create_thread error in %r", type(s).__name__)
        return first

    async def close(self) -> None:
        for s in self._surfaces:
            try:
                await s.close()
            except Exception:
                log.exception("CompositeSurface.close error in %r", type(s).__name__)
