"""Connector wiring.

The behaviour that matters is what happens when a connector is *not* usable.
A meeting must never stall because Slack has no token, and an OAuth-only server
must be refused honestly rather than attempted and silently hung.
"""

from __future__ import annotations

from atrium.agent.connectors import CONNECTORS, build_mcp_servers, connector_report
from atrium.settings import Settings


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def test_no_connectors_enabled_yields_nothing():
    assert build_mcp_servers(_settings()) == {}


def test_github_uses_a_static_token_over_http():
    servers = build_mcp_servers(
        _settings(ATRIUM_CONNECTORS="github", GITHUB_MCP_TOKEN="ghp_abc")
    )
    assert servers["github"]["type"] == "http"
    assert servers["github"]["url"].startswith("https://")
    assert servers["github"]["headers"]["Authorization"] == "Bearer ghp_abc"


def test_an_enabled_but_unconfigured_connector_is_skipped_with_a_reason(caplog):
    servers = build_mcp_servers(_settings(ATRIUM_CONNECTORS="github"))
    assert servers == {}
    assert any("not configured" in r.message for r in caplog.records)


def test_an_unknown_connector_name_does_not_crash(caplog):
    assert build_mcp_servers(_settings(ATRIUM_CONNECTORS="dropbox")) == {}
    assert any("unknown connector" in r.message for r in caplog.records)


def test_oauth_only_connectors_are_refused_rather_than_hung(caplog):
    # A daemon in a meeting has nobody to click "Allow", so attempting the flow
    # would block the task until its budget expired.
    assert build_mcp_servers(_settings(ATRIUM_CONNECTORS="linear")) == {}
    assert any("interactive OAuth" in r.message for r in caplog.records)


def test_one_broken_connector_does_not_take_out_the_others():
    servers = build_mcp_servers(
        _settings(ATRIUM_CONNECTORS="github,linear,notion", GITHUB_MCP_TOKEN="ghp_abc")
    )
    assert set(servers) == {"github"}


def test_stdio_connectors_carry_their_credentials_in_env(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    servers = build_mcp_servers(
        _settings(ATRIUM_CONNECTORS="notion", NOTION_API_KEY="secret_xyz")
    )
    assert servers["notion"]["command"] == "npx"
    assert servers["notion"]["env"]["NOTION_TOKEN"] == "secret_xyz"


def test_a_missing_runtime_binary_is_reported_not_assumed(monkeypatch, caplog):
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    servers = build_mcp_servers(
        _settings(ATRIUM_CONNECTORS="notion", NOTION_API_KEY="secret_xyz")
    )
    assert servers == {}
    assert any("on PATH" in r.message for r in caplog.records)


def test_the_report_shows_every_connector_and_what_it_needs():
    report = connector_report(_settings(ATRIUM_CONNECTORS="github"))
    by_id = {r["id"]: r for r in report}
    assert set(by_id) == set(CONNECTORS)
    assert by_id["github"]["enabled"] is True
    assert by_id["github"]["configured"] is False
    assert by_id["slack"]["enabled"] is False
    assert by_id["linear"]["needs_oauth"] is True
    assert all(r["setup_url"].startswith("https://") for r in report)


def test_no_deprecated_modelcontextprotocol_servers_are_referenced():
    # server-slack, server-github and server-gdrive are all published-but-
    # deprecated and last shipped in early 2025.
    for spec in CONNECTORS.values():
        joined = " ".join(spec.args)
        assert "@modelcontextprotocol/server-slack" not in joined
        assert "@modelcontextprotocol/server-github" not in joined
        assert "@modelcontextprotocol/server-gdrive" not in joined
