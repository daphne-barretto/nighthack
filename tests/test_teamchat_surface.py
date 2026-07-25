from __future__ import annotations

import json

import httpx

from atrium.settings import Settings
from atrium.surfaces.teamchat import TeamChatSurface


class _MockTransport(httpx.AsyncBaseTransport):
    """Minimal fake transport that returns pre-configured responses by URL substring."""

    def __init__(self, routes: dict[tuple[str, str], tuple[int, dict]]) -> None:
        # routes: {(METHOD, url_substring): (status_code, json_body)}
        self.routes = routes
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for (method, url_sub), (status, body) in self.routes.items():
            if request.method == method and url_sub in url:
                return httpx.Response(
                    status_code=status,
                    headers={"content-type": "application/json"},
                    content=json.dumps(body).encode(),
                    request=request,
                )
        return httpx.Response(
            status_code=404,
            headers={"content-type": "application/json"},
            content=b'{"error":"not found"}',
            request=request,
        )


_TOKEN_RESP = {"access_token": "test_token_abc", "expires_in": 3600, "token_type": "Bearer"}
_MSG_RESP = {"message_id": "msg_xyz"}


def _make_settings(**overrides: str) -> Settings:
    base = {
        "zoom_account_id": "acct123",
        "zoom_client_id": "client456",
        "zoom_client_secret": "secret789",
        "zoom_bot_jid": "bot@xmpp.zoom.us",
        "zoom_default_channel_jid": "channel@conference.xmpp.zoom.us",
    }
    base.update(overrides)
    return Settings.model_construct(**base, max_artifact_bytes=20 * 1024 * 1024)


def _make_transport() -> _MockTransport:
    return _MockTransport({
        ("POST", "zoom.us/oauth/token"): (200, _TOKEN_RESP),
        ("POST", "api.zoom.us/v2/im/chat/messages"): (200, _MSG_RESP),
    })


async def test_token_fetch_and_caching() -> None:
    transport = _make_transport()
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    token1 = await surface._get_token()
    assert token1 == "test_token_abc"

    token_hits_before = sum(1 for r in transport.requests if "oauth/token" in str(r.url))
    token2 = await surface._get_token()
    token_hits_after = sum(1 for r in transport.requests if "oauth/token" in str(r.url))

    assert token2 == token1
    assert token_hits_after == token_hits_before  # no new network request

    await surface.close()


async def test_disabled_mode_returns_none_without_http() -> None:
    # Settings with no credentials → team_chat_enabled is False
    disabled = Settings.model_construct(
        zoom_account_id="",
        zoom_client_id="",
        zoom_client_secret="",
        zoom_bot_jid="",
        zoom_default_channel_jid="",
        max_artifact_bytes=20 * 1024 * 1024,
    )
    surface = TeamChatSurface(settings=disabled)

    result = await surface.post_text("somespace", "hello")
    assert result is None
    assert surface._client is None  # lazily created client should not have been touched

    await surface.close()


async def test_post_text_payload_and_reply_main_message_id() -> None:
    transport = _make_transport()
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    result = await surface.post_text(
        "channel@conference.xmpp.zoom.us", "Hello!", thread_id="parent_msg"
    )

    assert result == "msg_xyz"
    chat_req = next(r for r in transport.requests if "im/chat/messages" in str(r.url))
    body = json.loads(chat_req.content)
    assert body["reply_main_message_id"] == "parent_msg"
    assert body["to_jid"] == "channel@conference.xmpp.zoom.us"

    await surface.close()


async def test_post_text_no_thread_omits_reply_field() -> None:
    transport = _make_transport()
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    await surface.post_text("channel@xmpp.zoom.us", "no thread here")

    chat_req = next(r for r in transport.requests if "im/chat/messages" in str(r.url))
    body = json.loads(chat_req.content)
    assert "reply_main_message_id" not in body

    await surface.close()


async def test_proposal_card_contains_action_button_values() -> None:
    transport = _make_transport()
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    await surface.post_proposal(
        "channel@xmpp.zoom.us",
        task_id="task_001",
        title="Write tests",
        brief="Write unit tests for the auth module.",
        evidence=["we should write tests", "tests are missing"],
        seconds=30,
    )

    chat_req = next(r for r in transport.requests if "im/chat/messages" in str(r.url))
    content_str = json.dumps(json.loads(chat_req.content)["content"])
    assert "cancel:task_001" in content_str
    assert "edit:task_001" in content_str

    await surface.close()


async def test_post_artifact_image_produces_attachments_element() -> None:
    transport = _make_transport()
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    img_url = "http://localhost:8080/artifacts/task_002/output.png"
    await surface.post_artifact(
        "channel@xmpp.zoom.us",
        task_id="task_002",
        filename="output.png",
        url=img_url,
        caption="Generated chart",
        is_image=True,
    )

    chat_req = next(r for r in transport.requests if "im/chat/messages" in str(r.url))
    body = json.loads(chat_req.content)
    body_items = body["content"]["body"]
    attach = next(item for item in body_items if item.get("type") == "attachments")
    assert attach["img_url"] == img_url

    await surface.close()


async def test_http_500_does_not_raise() -> None:
    transport = _MockTransport({
        ("POST", "zoom.us/oauth/token"): (200, _TOKEN_RESP),
        ("POST", "api.zoom.us/v2/im/chat/messages"): (500, {"code": 500, "message": "oops"}),
    })
    surface = TeamChatSurface(
        settings=_make_settings(),
        client=httpx.AsyncClient(transport=transport),
    )

    result = await surface.post_text("channel@xmpp.zoom.us", "test message")
    assert result is None  # 500 swallowed, not propagated

    await surface.close()
