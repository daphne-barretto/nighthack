# MCP Connector Landscape — August 2026

Research pass for wiring outbound connectors into Atrium (a headless daemon). Every
claim below was checked against a live page or a package registry API on 2026-08-07;
URLs are cited inline. Where I could not verify something from a primary source I say
so explicitly and label it **INFERRED**.

**The one thing to internalise:** Atrium runs unattended. An MCP server that requires an
interactive OAuth consent screen is unusable in the daemon unless a human completes the
flow once on the box and the resulting refresh token is persisted to disk. That single
constraint reorders the whole landscape, and it is why the recommended server for a
family is frequently *not* the vendor's flagship hosted one.

---

## 0. First, the archived-package trap

Several `@modelcontextprotocol/server-*` packages that tutorials still recommend are
formally dead. Verified directly against the npm registry API (`registry.npmjs.org`,
2026-08-07) — each carries a `deprecated` field reading *"Package no longer supported."*:

| Package | Last version | npm `deprecated` flag | Status |
|---|---|---|---|
| `@modelcontextprotocol/server-slack` | `2025.4.25` | yes | Archived |
| `@modelcontextprotocol/server-github` | `2025.4.8` | yes | Archived |
| `@modelcontextprotocol/server-gdrive` | `2025.1.14` | yes | Archived |
| `@modelcontextprotocol/server-google-maps` | `0.6.2` | yes | Archived |

The source moved to <https://github.com/modelcontextprotocol/servers-archived>, whose
README states: *"This repository is archived and no longer maintained. No security
updates or bug fixes will be provided. Use at your own risk."* The archived set is AWS KB
Retrieval, Brave Search, EverArt, Git, GitHub, GitLab, Google Drive, Google Maps,
PostgreSQL, Puppeteer, Redis, Sentry, Slack, SQLite.

The archived repo does **not** name per-server replacements; it just points back at
<https://github.com/modelcontextprotocol/servers>. That upstream README now lists only
seven maintained reference servers — Everything, Fetch, Filesystem, Git, Memory,
Sequential Thinking, Time — and notes Slack is *"now maintained by Zencoder"*. I checked
that claim: `@zencoderai/slack-mcp-server` exists but is stuck at `0.0.1`, last published
2025-07-16. **Do not use it.** The live Slack option is covered in §1.

Net: for all six of your families, the answer is a vendor-official server or a
community server — never a `@modelcontextprotocol/server-*` package.

Sources:
- <https://github.com/modelcontextprotocol/servers>
- <https://github.com/modelcontextprotocol/servers-archived>
- <https://www.npmjs.com/package/@modelcontextprotocol/server-slack>

---

## 1. Slack

There are two real options and they sit on opposite sides of the headless line.

### 1a. Official Slack MCP server — remote, OAuth-only, **not headless-capable**

- **Endpoint:** `https://mcp.slack.com/mcp`
- **Transport:** JSON-RPC 2.0 over Streamable HTTP
- **Auth:** OAuth 2.0, *confidential client only*. Authorization endpoint
  `https://slack.com/oauth/v2_user/authorize`, token endpoint
  `https://slack.com/api/oauth.v2.user.access`. Slack's docs state Slack supports
  confidential OAuth for MCP clients, meaning a pre-registered `client_id` +
  `client_secret` and a per-user browser consent. Static `xoxp`/`xoxb` bearer tokens are
  **not** accepted.
- **Extra friction:** workspace admins must approve the MCP client integration, and only
  directory-published or internal apps are permitted.
- **Tools:** search messages/files, read files, search emoji, search users, search
  channels, send message, read channel, read thread, create conversation/channel, add
  reactions, create canvas, update canvas, read canvas, read user profile, list channel
  members.
- **Scopes** (per tool): `search:read.public`, `search:read.private`, `search:read.mpim`,
  `search:read.im`, `search:read.files`, `files:read`, `emoji:read`, `search:read.users`,
  `chat:write`, `channels:history`, `groups:history`, `mpim:history`, `im:history`,
  `channels:write`, `reactions:write`, `canvases:read`, `canvases:write`, `users:read`,
  `users:read.email`, `channels:read`, `groups:read`, `mpim:read`.
- **Status:** GA since 2026-02-17.

**Verdict: cannot run unattended.** Flag it and move on.

Source: <https://docs.slack.dev/ai/slack-mcp-server/>

### 1b. `slack-mcp-server` (korotovsky) — stdio, static token, **recommended**

- **Package:** npm `slack-mcp-server` — verified `latest = 1.3.0`, last modified
  2026-05-14, bin `slack-mcp-server`. Repo <https://github.com/korotovsky/slack-mcp-server>
  (1,770 stars, last push 2026-07-16, not archived — checked via GitHub API).
- **Transport:** stdio (also SSE and Streamable HTTP if you want to host it).
- **Exact launch** (verbatim from the project's configuration doc):

```json
{
  "mcpServers": {
    "slack": {
      "command": "npx",
      "args": ["-y", "slack-mcp-server@latest", "--transport", "stdio"],
      "env": { "SLACK_MCP_XOXP_TOKEN": "xoxp-..." }
    }
  }
}
```

- **Auth — this is the headless win.** Four mutually-alternative token modes:
  - `SLACK_MCP_XOXP_TOKEN` — user OAuth token (`xoxp-…`). **Recommended.**
  - `SLACK_MCP_XOXB_TOKEN` — bot token (`xoxb-…`).
  - `SLACK_MCP_XOXC_TOKEN` + `SLACK_MCP_XOXD_TOKEN` — browser session token + `d`
    cookie ("stealth mode", no Slack app needed). Works, but it is a scraped session
    credential; I would not put it in a production daemon.

  All are long-lived static strings you paste into `.env`. **No interactive flow at
  runtime.**
- **Getting a token:** create an app at <https://api.slack.com/apps> → *OAuth &
  Permissions* → add User Token Scopes → install to workspace → copy the User OAuth
  Token. Scopes listed by the project: `channels:history`, `channels:read`,
  `groups:history`, `groups:read`, `im:history`, `im:read`, `im:write`, `mpim:history`,
  `mpim:read`, `mpim:write`, `users:read`, `chat:write`, `search:read`,
  `usergroups:read`, `usergroups:write`, `channels:write`.
- **Caveat, verified:** bot tokens cannot call `search.messages`, so
  `conversations_search_messages` is unavailable under `xoxb`. Bots must also be invited
  to channels first. Prefer `xoxp` for an assistant that needs to search.
- **Posting is off by default.** `conversations_add_message` is disabled unless you set
  `SLACK_MCP_ADD_MESSAGE_TOOL`. Accepts `true` for all channels, a comma-separated
  channel-ID allowlist, or a `!`-prefixed denylist. **You must set this or the agent
  silently cannot post.**
- **Tools:** `conversations_history`, `conversations_replies`, `conversations_add_message`,
  `conversations_search_messages`, `conversations_join`, `conversations_leave`,
  `conversations_unreads`, `conversations_mark`, `channels_list`, `channels_me`,
  `reactions_add`, `reactions_remove`, `attachment_get_data`, `users_search`,
  `usergroups_list`, `usergroups_me`, `usergroups_create`, `usergroups_update`,
  `usergroups_users_update`.
- **Other env worth knowing:** `SLACK_MCP_ENABLED_TOOLS` (comma-separated allowlist),
  `SLACK_MCP_LOG_LEVEL`, `SLACK_MCP_CACHE_TTL` (default `24h`),
  `SLACK_MCP_ADD_MESSAGE_UNFURLING`, `SLACK_MCP_API_KEY` (bearer for its own SSE/HTTP
  transports, unrelated to Slack auth).

Sources:
- <https://github.com/korotovsky/slack-mcp-server/blob/master/docs/01-authentication-setup.md>
- <https://github.com/korotovsky/slack-mcp-server/blob/master/docs/03-configuration-and-usage.md>

---

## 2. Notion

Unusually clean: Notion's *hosted* server accepts a static token, so you get the
vendor-maintained option **and** headless operation.

### 2a. Hosted Notion MCP — remote, **accepts a static PAT**, recommended

- **Endpoint:** `https://mcp.notion.com/mcp` (Streamable HTTP). Legacy SSE at
  `https://mcp.notion.com/sse`.
- **Auth:** OAuth is the default interactive path, **but** Notion's own docs state:
  *"Notion MCP accepts a personal access token (PAT) from MCP clients that can send
  custom HTTP headers"*, with header `Authorization: Bearer {PERSONAL_ACCESS_TOKEN}`.
  The PAT must have the **Notion API** capability.
  This is a direct vendor statement, so I am treating it as verified — note that several
  third-party blogs claim the opposite ("hosted Notion is OAuth-only"). Trust the vendor
  doc, but smoke-test it before you depend on it.
- **Tools** (hosted server, hyphenated naming): `notion-search`, `notion-fetch`,
  `notion-create-pages`, `notion-update-page`, `notion-move-pages`,
  `notion-duplicate-page`, `notion-create-database`, `notion-create-folder`,
  `notion-update-data-source`, `notion-create-view`, `notion-update-view`,
  `notion-query-data-sources`, `notion-query-database-view`, `notion-query-meeting-notes`,
  `notion-create-comment`, `notion-get-comments`, `notion-get-teams`, `notion-get-users`,
  `notion-create-file-upload`, `notion-create-attachment`, `notion-download-attachment`,
  `notion-convert-page-to-skill`, `notion-get-async-task`.
- **Status:** actively developed; Notion says this is the version they are prioritising.

Sources:
- <https://developers.notion.com/guides/mcp/get-started-with-mcp>
- <https://developers.notion.com/guides/mcp/mcp-supported-tools>

### 2b. `@notionhq/notion-mcp-server` — stdio, integration token, **the safe fallback**

- **Package:** npm `@notionhq/notion-mcp-server` — verified `latest = 2.5.1`, modified
  2026-08-04 (three days old at time of writing). Repo
  <https://github.com/makenotion/notion-mcp-server>, 4,578 stars, last push 2026-07-25.
- **Launch:** `npx -y @notionhq/notion-mcp-server`
- **Env:** `NOTION_TOKEN` (the integration secret, begins `ntn_`). Legacy alternative
  `OPENAPI_MCP_HEADERS` (JSON with `Authorization` + `Notion-Version`) still works but is
  the old style. HTTP transport additionally uses `AUTH_TOKEN` and
  `ENABLE_TOKEN_PASSTHROUGH`.
- **Token:** <https://www.notion.so/profile/integrations> → create/select an internal
  integration → *Configuration* tab → copy the secret. **Then share the target pages with
  the integration** — a Notion integration sees nothing until pages are explicitly shared
  with it. This is the single most common cause of "the token works but everything is
  empty."
- **Tools** (different, non-hyphenated naming from the hosted server): `search`,
  `create-page`, `update-page`, `retrieve-page`, `archive-page`, `move-page`,
  `retrieve-page-markdown`, `update-page-markdown`, `query-data-source`,
  `retrieve-a-data-source`, `update-a-data-source`, `create-a-data-source`,
  `list-data-source-templates`, `retrieve-a-database`, `append-block-children`,
  `retrieve-block-children`, `update-block`, `delete-block`, `add-page-comment`,
  `retrieve-comment-from-page`.
- **Deprecation warning — real:** the README says *"We are prioritizing, and only
  providing active support for, Notion MCP (remote)"*, plans to sunset this repo, and
  states issues and PRs are not actively monitored. It is still shipping releases, but
  treat it as a bridge, not a foundation.

Source: <https://github.com/makenotion/notion-mcp-server>

---

## 3. GitHub

- **Canonical:** `github/github-mcp-server` — 32,022 stars, last push 2026-08-07 (today).
  Very much alive. There is **no** official npm package; `github-mcp-server` on npm is an
  unrelated third-party Git-CLI wrapper by `jungchihoon` (verified) — do not install it.
- **Recommended for a daemon: the remote server with a static PAT.** No Docker dependency,
  no OAuth dance.

### 3a. Remote (recommended)

- **URL:** `https://api.githubcopilot.com/mcp/`
  (Also `…/mcp/insiders`; GHE Cloud is `https://copilot-api.{subdomain}.ghe.com/mcp`.)
- **Auth:** OAuth *or* a static PAT. GitHub's own docs give this config verbatim:

```json
{
  "servers": {
    "github": {
      "url": "https://api.githubcopilot.com/mcp/",
      "requestInit": { "headers": { "Authorization": "Bearer YOUR_GITHUB_PAT" } }
    }
  }
}
```

  **Fully headless.** Create the PAT at
  <https://github.com/settings/personal-access-tokens>.

### 3b. Local stdio (if you prefer no network dependency on Copilot infra)

```
docker run -i --rm -e GITHUB_PERSONAL_ACCESS_TOKEN ghcr.io/github/github-mcp-server
```

or the native Go binary: `./github-mcp-server stdio` with the same env var.

- **Env:** `GITHUB_PERSONAL_ACCESS_TOKEN` (takes precedence over OAuth), `GITHUB_TOOLSETS`
  (comma-separated), `GITHUB_TOOLS` (individual tools), `GITHUB_READ_ONLY`, `GITHUB_HOST`
  (GHES/ghe.com), `GITHUB_INSIDERS`, `GITHUB_OAUTH_CALLBACK_PORT`.
- **Toolsets:** default-enabled are `context`, `repos`, `issues`, `pull_requests`,
  `users`; others include `actions`, `code_security`, `experiments`. Dynamic toolset
  discovery is available if you want the host to enable toolsets on demand.
- **Tools:** issues → `issue_read`, `issue_write`, `list_issues`; PRs →
  `create_pull_request`, `pull_request_read`, `merge_pull_request`; repos →
  `get_file_contents`, `search_code`, `list_commits`.
- **PAT scopes:** `repo`, `read:org`, `notifications`, `security_events`, `gist`,
  `project` — take only what you need; `repo` alone covers issues + PRs + repo read.

Sources:
- <https://github.com/github/github-mcp-server>
- <https://docs.github.com/en/copilot/how-tos/provide-context/use-mcp-in-your-ide/set-up-the-github-mcp-server>

**Note for this repo:** `src/atrium/settings.py` already reads `COPILOT_GITHUB_TOKEN` /
`GITHUB_TOKEN`. If that token has `repo` scope you can reuse it for the GitHub connector
rather than minting a second one.

---

## 4. Linear

Best-in-class story: vendor-hosted, actively developed, **and explicitly documents static
bearer auth**.

- **URL:** `https://mcp.linear.app/mcp` (read-write).
  Read-only: `https://mcp.linear.app/mcp/readonly`.
  Legacy `https://mcp.linear.app/sse` is deprecated — SSE began phasing out Feb 2026 over
  roughly two months. **Do not build on `/sse`.**
- **Transport:** Streamable HTTP.
- **Auth:** three ways — interactive OAuth 2.1 with dynamic client registration, *or* a
  Linear **API key** passed directly, *or* an OAuth access token passed directly. Both
  direct forms use `Authorization: Bearer <yourtoken>`. Linear's docs frame this as the
  path for app users, service accounts and CI. **Fully headless.**
- **API key:** Linear Settings → Security & access → Personal API keys
  (<https://linear.app/settings/account/security>).
- **Tools:** Linear's own docs describe capability areas rather than enumerating names
  ("finding, creating, and updating objects in Linear like issues, projects, and
  comments"). Third-party catalogues consistently list ~21–31 tools with these names:
  `list_issues`, `get_issue`, `create_issue`, `update_issue`, `list_my_issues`,
  `list_projects`, `get_project`, `create_project`, `update_project`, `list_teams`,
  `get_team`, `list_users`, `get_user`, `list_comments`, `create_comment`,
  `list_issue_statuses`, `get_issue_status`, `list_issue_labels`, `list_cycles`,
  `list_documents`, `get_document`.
  **INFERRED** — these names come from catalogue sites, not Linear's own docs. Enumerate
  `tools/list` at wiring time and pin the real names.
- **Feb 2026 additions:** initiatives, initiative updates, project milestones, project
  updates, project labels.

Sources:
- <https://linear.app/docs/mcp>
- <https://linear.app/changelog/2026-02-05-linear-mcp-for-product-management>

---

## 5. Jira / Atlassian

Two viable headless paths. Pick based on whether you control the Atlassian org's admin
settings.

### 5a. Official Atlassian Rovo MCP — remote, static token **if an admin enables it**

- **URL:** `https://mcp.atlassian.com/v1/mcp` for API-token auth;
  `https://mcp.atlassian.com/v1/mcp/authv2` is the OAuth 2.1 endpoint. Legacy
  `https://mcp.atlassian.com/v1/sse` still supported.
- **Status:** GA since Feb 2026. Repo <https://github.com/atlassian/atlassian-mcp-server>
  (943 stars, last push 2026-07-27).
- **Headless auth — verified, with a catch.** Two static forms:
  - Personal API token, HTTP Basic: `Authorization: Basic <base64(email:api_token)>`
  - Service-account API key: `Authorization: Bearer <api_key>`

  Verbatim config from Atlassian's docs:

```json
{
  "mcpServers": {
    "atlassian-rovo-mcp": {
      "url": "https://mcp.atlassian.com/v1/mcp",
      "headers": { "Authorization": "Basic BASE64_ENCODED_EMAIL_AND_TOKEN" }
    }
  }
}
```

  **The catch:** *"If enabled by your organization admin…"* — API-token auth must be
  switched on in Atlassian Administration → Rovo → Rovo MCP server → Authentication. If
  you don't control the org, this path is closed to you tonight.
- **Token:** <https://id.atlassian.com/manage-profile/security/api-tokens>
- **Limitations under API-token auth (documented):** fewer tools than OAuth (some Compass
  tools unavailable); tokens carry no bound `cloudId`, so **callers must pass `cloudId`
  explicitly** — your system prompt needs to supply it; no domain-allowlist validation,
  only IP allowlisting.
- **Coverage:** Jira (read/write/search), Confluence (read/write/search), JSM (API token
  only), Bitbucket Cloud (API token only), Compass (OAuth only), Atlassian platform
  (`read_teamwork_graph`, `search_atlassian`).

Sources:
- <https://support.atlassian.com/atlassian-rovo-mcp-server/docs/configuring-authentication-via-api-token/>
- <https://support.atlassian.com/atlassian-rovo-mcp-server/docs/getting-started-with-the-atlassian-remote-mcp-server/>

### 5b. `mcp-atlassian` (sooperset) — stdio, plain API token, **no admin needed**

- **Package:** PyPI `mcp-atlassian` — verified `0.23.0`, uploaded 2026-07-18, requires
  Python ≥3.10. Repo <https://github.com/sooperset/mcp-atlassian>, 5,706 stars, last push
  2026-08-02. Healthy.
- **Launch:** `uvx mcp-atlassian` (Docker image also published).
- **Env (Jira Cloud):** `JIRA_URL`, `JIRA_USERNAME` (your email), `JIRA_API_TOKEN`.
  Confluence mirrors it: `CONFLUENCE_URL`, `CONFLUENCE_USERNAME`, `CONFLUENCE_API_TOKEN`.
  Server/Data Center uses `JIRA_PERSONAL_TOKEN` instead. Behaviour knobs: `READ_ONLY_MODE`,
  `ENABLED_TOOLS`.
- **Token:** same URL as above, <https://id.atlassian.com/manage-profile/security/api-tokens>
- **Tools:** ~98 total; the ones you care about are `jira_create_issue`,
  `jira_update_issue`, `jira_transition_issue`, `jira_get_issue`, `jira_search`.
- **Why prefer it:** no org-admin dependency, no `cloudId` plumbing, and it is one of the
  most-starred MCP servers in the ecosystem.

**Recommendation:** use 5b unless you already administer the Atlassian org.

---

## 6. Google Drive / Docs / Calendar / Gmail

_(filled in below)_

---
