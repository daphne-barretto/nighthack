"""External connectors, attached to agent sessions as MCP servers.

An agent that can only write files into a sandbox is a calculator. An agent that
can file the ticket, post the summary and draft the email is a teammate. This
module is the difference, and it is deliberately declarative: adding a connector
is a table entry, not code.

Two things are worth knowing before trusting anything here.

**The obvious packages are dead.** ``@modelcontextprotocol/server-slack``,
``-github`` and ``-gdrive`` are all published-but-deprecated, last touched in
early 2025. Every entry below was checked against the npm registry and the live
endpoint rather than copied from a blog post, and the deprecated ones are not
used.

**OAuth-only connectors cannot start themselves.** A daemon in a meeting has
nobody to click "Allow". Those are marked ``oauth=True``, are skipped at boot
with an explanation, and need a one-time interactive authorization that caches
credentials on the host before they will work unattended.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from typing import Any, Literal

log = logging.getLogger(__name__)

__all__ = ["ConnectorSpec", "CONNECTORS", "build_mcp_servers", "connector_report"]


@dataclass(frozen=True, slots=True)
class ConnectorSpec:
    id: str
    label: str
    transport: Literal["stdio", "http"]

    #: Settings attributes that must be non-empty for this connector to work.
    requires: tuple[str, ...] = ()

    # stdio
    command: str = ""
    args: tuple[str, ...] = ()
    #: MCP-server env var -> Settings attribute holding its value.
    env_from: dict[str, str] = field(default_factory=dict)

    # http
    url: str = ""
    #: Header name -> f-string over ``{token}``, filled from the first requirement.
    auth_header: tuple[str, str] | None = None

    #: True when the server can only authenticate through an interactive browser
    #: flow, which a headless daemon cannot perform.
    oauth: bool = False

    tools_hint: str = ""
    setup_url: str = ""

    def configured(self, settings: Any) -> bool:
        return all(getattr(settings, attr, "") for attr in self.requires)

    def to_mcp_config(self, settings: Any) -> dict[str, Any] | None:
        """Render the MCP server config, or None when not usable."""
        if not self.configured(settings):
            return None

        if self.transport == "http":
            config: dict[str, Any] = {"type": "http", "url": self.url}
            if self.auth_header and self.requires:
                name, template = self.auth_header
                config["headers"] = {
                    name: template.format(token=getattr(settings, self.requires[0], ""))
                }
            return config

        if self.command and not shutil.which(self.command):
            log.warning(
                "connector %s needs `%s` on PATH — skipping", self.id, self.command
            )
            return None
        return {
            "type": "stdio",
            "command": self.command,
            "args": list(self.args),
            "env": {
                var: str(getattr(settings, attr, "")) for var, attr in self.env_from.items()
            },
        }


# ---------------------------------------------------------------------------
# The registry
#
# Verified 2026-08-07 against the npm registry and by probing each endpoint.
# ---------------------------------------------------------------------------

CONNECTORS: dict[str, ConnectorSpec] = {
    # Works headless with a static PAT — the easiest one to get running.
    "github": ConnectorSpec(
        id="github",
        label="GitHub",
        transport="http",
        url="https://api.githubcopilot.com/mcp/",
        requires=("github_mcp_token",),
        auth_header=("Authorization", "Bearer {token}"),
        tools_hint="create_issue, create_pull_request, search_code, get_file_contents",
        setup_url="https://github.com/settings/personal-access-tokens",
    ),
    # The official @modelcontextprotocol/server-slack is deprecated; this is the
    # maintained replacement and it accepts a static token.
    "slack": ConnectorSpec(
        id="slack",
        label="Slack",
        transport="stdio",
        command="npx",
        args=("-y", "slack-mcp-server@latest", "--transport", "stdio"),
        requires=("slack_bot_token",),
        env_from={
            "SLACK_MCP_XOXP_TOKEN": "slack_bot_token",
            "SLACK_MCP_XOXB_TOKEN": "slack_bot_token",
            "SLACK_TEAM_ID": "slack_team_id",
        },
        tools_hint="conversations_add_message, channels_list, conversations_history",
        setup_url="https://api.slack.com/apps",
    ),
    # Notion's own server; a static integration token is enough.
    "notion": ConnectorSpec(
        id="notion",
        label="Notion",
        transport="stdio",
        command="npx",
        args=("-y", "@notionhq/notion-mcp-server"),
        requires=("notion_api_key",),
        env_from={"NOTION_TOKEN": "notion_api_key"},
        tools_hint="create-page, update-page, search",
        setup_url="https://www.notion.so/my-integrations",
    ),
    # Python package; Jira and Confluence, static API token.
    "jira": ConnectorSpec(
        id="jira",
        label="Jira",
        transport="stdio",
        command="uvx",
        args=("mcp-atlassian",),
        requires=("jira_url", "jira_email", "jira_api_token"),
        env_from={
            "JIRA_URL": "jira_url",
            "JIRA_USERNAME": "jira_email",
            "JIRA_API_TOKEN": "jira_api_token",
        },
        tools_hint="jira_create_issue, jira_search, jira_add_comment",
        setup_url="https://id.atlassian.com/manage-profile/security/api-tokens",
    ),
    # Google Workspace: Gmail, Drive, Docs and Calendar in one server. Needs an
    # OAuth client-secrets file and a one-time browser consent that caches a
    # refresh token; after that it runs unattended.
    "google": ConnectorSpec(
        id="google",
        label="Google Workspace",
        transport="stdio",
        command="npx",
        args=("-y", "google-workspace-mcp"),
        requires=("google_oauth_credentials",),
        env_from={"GOOGLE_OAUTH_CREDENTIALS": "google_oauth_credentials"},
        oauth=True,
        tools_hint="send_email, create_document, list_events, upload_file",
        setup_url="https://console.cloud.google.com/apis/credentials",
    ),
    # Hosted, OAuth-only. /sse is gone — the current endpoint is /mcp.
    "linear": ConnectorSpec(
        id="linear",
        label="Linear",
        transport="http",
        url="https://mcp.linear.app/mcp",
        oauth=True,
        tools_hint="create_issue, list_issues, update_issue",
        setup_url="https://linear.app/docs/mcp",
    ),
}


def build_mcp_servers(settings: Any) -> dict[str, dict[str, Any]]:
    """Assemble the MCP server config for the connectors this deployment enabled.

    Unconfigured or unusable connectors are skipped with a reason rather than
    failing the task. A meeting should not stall because Slack has no token.
    """
    mode = str(getattr(settings, "connector_mode", "dry-run"))
    if mode == "off":
        enabled_names = getattr(settings, "connectors", ()) or ()
        if enabled_names:
            log.info(
                "connector mode is 'off' — not attaching %s", ", ".join(enabled_names)
            )
        return {}

    enabled = getattr(settings, "connectors", ()) or ()
    servers: dict[str, dict[str, Any]] = {}

    for name in enabled:
        spec = CONNECTORS.get(name)
        if spec is None:
            log.warning(
                "unknown connector %r — known: %s", name, ", ".join(sorted(CONNECTORS))
            )
            continue
        # An OAuth connector with no static-credential path has nothing to check
        # for, so `configured()` would vacuously pass and the server would be
        # attached only to hang waiting for a browser consent nobody can give.
        if spec.oauth and (not spec.requires or not spec.configured(settings)):
            log.warning(
                "connector %s needs an interactive OAuth sign-in first. Run "
                "`npx -y mcp-remote %s` once to cache credentials, then re-enable it.",
                spec.id,
                spec.url or spec.setup_url,
            )
            continue
        config = spec.to_mcp_config(settings)
        if config is None:
            missing = [a for a in spec.requires if not getattr(settings, a, "")]
            log.warning(
                "connector %s is not configured (missing %s) — see %s",
                spec.id,
                ", ".join(missing) or "prerequisites",
                spec.setup_url,
            )
            continue
        servers[spec.id] = config
        log.info("connector %s attached (%s)", spec.label, spec.tools_hint)

    return servers


def connector_report(settings: Any) -> list[dict[str, Any]]:
    """Per-connector status, for /healthz and the startup banner."""
    enabled = set(getattr(settings, "connectors", ()) or ())
    report: list[dict[str, Any]] = []
    for spec in CONNECTORS.values():
        report.append(
            {
                "id": spec.id,
                "label": spec.label,
                "enabled": spec.id in enabled,
                "configured": spec.configured(settings),
                "needs_oauth": spec.oauth,
                "setup_url": spec.setup_url,
            }
        )
    return report
