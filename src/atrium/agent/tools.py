"""Custom tools that let an agent act as a participant in the conversation.

The Copilot SDK already gives agents a shell, an editor and the web. What it does not
know is that it is sitting in a Zoom meeting. These tools close that gap: the agent can
publish a chart, narrate what it is doing, and read back the discussion that produced its
own task.

They are declared with ``skip_permission=True`` — they are Atrium's own code with no
side effects beyond posting into the conversation the humans are already in, so
interrupting a meeting to approve "may I speak?" would be absurd.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from copilot.tools import Tool, ToolInvocation, ToolResult

from ..models import Artifact, Task
from ..store import Store

log = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolContext:
    """Everything the agent-facing tools need in order to reach the humans."""

    task: Task
    store: Store
    workspace: Path
    publish_artifact: Callable[[Artifact], Awaitable[None]]
    post_update: Callable[[str], Awaitable[None]]
    ask_team: Callable[[str, list[str]], Awaitable[str | None]]
    slack_webhook_url: str = ""


def _ok(text: str) -> ToolResult:
    return ToolResult(text_result_for_llm=text, result_type="success")


def _fail(text: str) -> ToolResult:
    return ToolResult(text_result_for_llm=text, result_type="error", error=text)


def build_tools(ctx: ToolContext) -> list[Tool]:
    tools = [
        _share_artifact_tool(ctx),
        _post_update_tool(ctx),
        _ask_team_tool(ctx),
        _search_conversation_tool(ctx),
    ]
    # Only offered when a webhook is configured. An agent told it can post to Slack and
    # then failing mid-task would burn the task budget and confuse the humans watching;
    # unconfigured, it simply writes the draft as a file like any other deliverable.
    if ctx.slack_webhook_url:
        tools.append(_post_to_slack_tool(ctx))
    return tools


def _share_artifact_tool(ctx: ToolContext) -> Tool:
    async def handler(invocation: ToolInvocation) -> ToolResult:
        raw_path = str(invocation.arguments.get("path", "")).strip()
        caption = str(invocation.arguments.get("caption", "")).strip()
        if not raw_path:
            return _fail("path is required")

        path = Path(raw_path)
        if not path.is_absolute():
            path = ctx.workspace / path
        try:
            resolved = path.resolve()
            resolved.relative_to(ctx.workspace.resolve())
        except (ValueError, OSError):
            return _fail(f"{raw_path} is outside the task workspace and cannot be shared")
        if not resolved.is_file():
            return _fail(f"{raw_path} does not exist")

        from .artifacts import hash_file  # local import avoids a cycle

        try:
            artifact = Artifact(
                task_id=ctx.task.id,
                path=str(resolved),
                filename=resolved.name,
                content_hash=hash_file(resolved),
                caption=caption or resolved.name,
                size=resolved.stat().st_size,
            )
            await ctx.publish_artifact(artifact)
        except Exception as exc:
            log.exception("share_artifact failed")
            return _fail(f"could not share {resolved.name}: {exc}")
        return _ok(f"Shared {resolved.name} with the team in Zoom.")

    return Tool(
        name="share_artifact",
        description=(
            "Share a file you created (chart, CSV, report, notebook) with the humans in the "
            "Zoom conversation that asked for this work. Use this as soon as a deliverable "
            "is ready rather than waiting until the very end."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file, relative to your working directory.",
                },
                "caption": {
                    "type": "string",
                    "description": "One short line telling the team what this file shows.",
                },
            },
            "required": ["path"],
        },
        handler=handler,
        skip_permission=True,
    )


def _post_update_tool(ctx: ToolContext) -> Tool:
    async def handler(invocation: ToolInvocation) -> ToolResult:
        text = str(invocation.arguments.get("text", "")).strip()
        if not text:
            return _fail("text is required")
        try:
            await ctx.post_update(text)
        except Exception as exc:
            log.exception("post_update failed")
            return _fail(f"could not post update: {exc}")
        return _ok("Posted to the team.")

    return Tool(
        name="post_update",
        description=(
            "Post a short status update into the Zoom conversation. Use it when your "
            "approach changes, when something will take a while, or when you discover "
            "something the team should know immediately."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The update, one or two sentences."}
            },
            "required": ["text"],
        },
        handler=handler,
        skip_permission=True,
    )


def _ask_team_tool(ctx: ToolContext) -> Tool:
    async def handler(invocation: ToolInvocation) -> ToolResult:
        question = str(invocation.arguments.get("question", "")).strip()
        if not question:
            return _fail("question is required")
        choices = invocation.arguments.get("choices") or []
        if not isinstance(choices, list):
            choices = []
        try:
            answer = await ctx.ask_team(question, [str(c) for c in choices])
        except Exception as exc:
            log.exception("ask_team failed")
            return _fail(f"could not ask the team: {exc}")
        if answer is None:
            return _ok(
                "Nobody answered in time. Make the most reasonable assumption, state it "
                "clearly in your final summary, and continue."
            )
        return _ok(f"The team replied: {answer}")

    return Tool(
        name="ask_team",
        description=(
            "Ask the humans in the Zoom conversation a question and wait for a reply. "
            "Use this only for decisions you genuinely cannot make yourself; prefer making "
            "a sensible assumption and noting it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question to ask."},
                "choices": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional multiple-choice options.",
                },
            },
            "required": ["question"],
        },
        handler=handler,
        skip_permission=True,
    )


def _search_conversation_tool(ctx: ToolContext) -> Tool:
    async def handler(invocation: ToolInvocation) -> ToolResult:
        query = str(invocation.arguments.get("query", "")).strip()
        try:
            if query:
                events = await ctx.store.search_events(ctx.task.space_id, query, limit=30)
            else:
                events = await ctx.store.recent_events(ctx.task.space_id, limit=40)
        except Exception as exc:
            log.exception("search_conversation failed")
            return _fail(f"could not search the conversation: {exc}")

        if not events:
            return _ok("No matching parts of the conversation were found.")
        transcript = "\n".join(f"{e.speaker}: {e.text}" for e in events)
        return _ok(transcript)

    return Tool(
        name="search_conversation",
        description=(
            "Search what the humans actually said in the meeting or chat that led to this "
            "task. Use it when the brief is ambiguous — the original wording usually "
            "resolves it. Omit the query to get the most recent discussion."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words to look for. Omit for the latest discussion.",
                }
            },
        },
        handler=handler,
        skip_permission=True,
    )


def _post_to_slack_tool(ctx: ToolContext) -> Tool:
    """Turn a drafted message into a posted one.

    Unlike the other tools here this one has an effect outside the meeting, and an
    irreversible one — you cannot unsend a Slack post. The humans already approved the
    task during its veto window, so this does not re-prompt, but the agent is told to
    show the draft in Zoom first so nobody is surprised by what went out.
    """

    async def handler(invocation: ToolInvocation) -> ToolResult:
        text = str(invocation.arguments.get("text", "")).strip()
        if not text:
            return _fail("text is required")

        payload: dict[str, str] = {"text": text}
        try:
            async with httpx.AsyncClient(timeout=15.0) as http:
                response = await http.post(ctx.slack_webhook_url, json=payload)
        except Exception as exc:
            log.exception("post_to_slack failed")
            return _fail(f"could not reach Slack: {exc}")

        if response.status_code != 200:
            # Slack returns a plain-text reason ("invalid_token", "channel_not_found").
            detail = response.text.strip()[:200] or f"HTTP {response.status_code}"
            log.warning("slack webhook rejected the post: %s", detail)
            return _fail(f"Slack rejected the message: {detail}")

        try:
            await ctx.post_update("Posted that to Slack.")
        except Exception:
            log.exception("could not confirm slack post in Zoom")
        return _ok("Posted to Slack.")

    return Tool(
        name="post_to_slack",
        description=(
            "Post a message to the team's Slack channel. Use this only when the request "
            "was explicitly to notify or announce something in Slack. Share the draft "
            "with share_artifact or post_update first so the team sees what you are "
            "about to send — a Slack post cannot be taken back."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The message to post. Slack mrkdwn is supported.",
                }
            },
            "required": ["text"],
        },
        handler=handler,
        skip_permission=True,
    )
