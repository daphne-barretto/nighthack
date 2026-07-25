from __future__ import annotations

from pathlib import Path

import httpx

from atrium.agent.tools import ToolContext, build_tools
from atrium.models import Task


def _ctx(**kw) -> ToolContext:
    async def _noop(*_a, **_k):
        return None

    defaults = dict(
        task=Task(id="t1", space_id="s1", action_item_id="ai1", title="t", brief="b"),
        store=None,
        workspace=Path("/tmp"),
        publish_artifact=_noop,
        post_update=_noop,
        ask_team=_noop,
    )
    defaults.update(kw)
    return ToolContext(**defaults)


def _names(ctx) -> set[str]:
    return {t.name for t in build_tools(ctx)}


def test_slack_tool_absent_without_a_webhook():
    assert "post_to_slack" not in _names(_ctx())


def test_slack_tool_present_when_configured():
    assert "post_to_slack" in _names(_ctx(slack_webhook_url="https://hooks.slack.test/x"))


async def _invoke(ctx, args):
    tool = next(t for t in build_tools(ctx) if t.name == "post_to_slack")

    class Inv:
        arguments = args

    return await tool.handler(Inv())


async def test_posting_sends_the_text_to_the_webhook(monkeypatch):
    sent: dict = {}

    class FakeResponse:
        status_code = 200
        text = "ok"

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json):
            sent["url"] = url
            sent["json"] = json
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    ctx = _ctx(slack_webhook_url="https://hooks.slack.test/x")
    result = await _invoke(ctx, {"text": "ship it"})

    assert sent["url"] == "https://hooks.slack.test/x"
    assert sent["json"] == {"text": "ship it"}
    assert result.result_type == "success"


async def test_slack_rejection_is_reported_not_swallowed(monkeypatch):
    class FakeResponse:
        status_code = 404
        text = "channel_not_found"

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json): return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    ctx = _ctx(slack_webhook_url="https://hooks.slack.test/x")
    result = await _invoke(ctx, {"text": "ship it"})

    assert result.result_type == "error"
    assert "channel_not_found" in result.error


async def test_empty_text_is_rejected_before_any_network_call():
    ctx = _ctx(slack_webhook_url="https://hooks.slack.test/x")
    result = await _invoke(ctx, {"text": "  "})
    assert result.result_type == "error"
