# Atrium

**An agent that is already in the room.**

People decide things in meetings and then somebody has to go and do the work.
Atrium removes that step. It listens, notices when someone asks for something,
and answers or does it — while people are still talking.

```
Zoom RTMS / panel / replay
  → ConversationEvent      every source normalized into one shape
  → triage                 local, no model: is this even a request?
  → echo | answer | agent   three paths, three orders of magnitude
  → back into the meeting   panel card + Zoom chat + artifacts
```

## What it costs to say something to it

Measured end to end against the live backend (`scripts/verify_live.py`):

| You say | Path | Time |
|---|---|---|
| "I think that went well" | ignored | **0** — never reaches a model |
| "Atrium, post 'standup at 10' in the chat" | echo | **0.05s** — no model call |
| "Atrium, what's 12% of 4800?" | answer | **2.0s** |
| "Atrium, plot 82, 61 and 74 as a bar chart" | agent | **8.4s** to a rendered PNG |

The old pipeline sent all four down the same route: wait for silence, run an
extractor model, create a fresh agent session, run a tool loop. That is the right
machinery for the fourth row and roughly thirty seconds of overhead for the
first three.

## Quickstart

Needs Python 3.12+ and an authenticated [`claude`](https://claude.com/claude-code)
CLI (`claude auth`). No API key, no Zoom account.

```bash
uv venv --python 3.12
uv pip install -e ".[dev,zoom]"
./scripts/run.sh --foreground --replay samples/meeting_transcript.jsonl --speed 20
```

Use `scripts/run.sh` rather than calling Python directly. On macOS the editable
install is not trustworthy: the OS re-applies `UF_HIDDEN` to the `.pth` file in
site-packages, CPython silently skips hidden `.pth` files, and `python -m atrium`
then dies with *"No module named atrium"* on a machine where `pip show atrium`
happily reports it installed. The script exports `PYTHONPATH=src` (which does not
depend on the `.pth`), refuses to start when something already holds the port,
and waits for `/healthz` to answer before claiming success — so a dead daemon
cannot hide behind a stale one.

Open <http://localhost:8080>. Type into the composer at the bottom — that is the
same path a spoken request takes, minus Zoom.

Verify the whole thing actually works:

```bash
PYTHONPATH=src python scripts/verify_live.py
```

That boots the real server, connects a real WebSocket panel, and checks 19
behaviours including latency budgets, the sandbox, and artifact delivery.

## How it decides what to do

**Addressed vs overheard** is the distinction that makes it safe to leave on.

*Addressed* — you said the wake word. The request is unambiguous, so it runs
immediately: no debounce, no extractor, no veto window. Transcription mangles
proper nouns constantly, so "Atrius" and "Attrium" also wake it; "Adrian" does
not.

*Overheard* — nobody addressed it. A local pass first decides whether the words
even look like a request; a corpus of ordinary meeting noise (backchannel,
hypotheticals, "can you hear me?", "I already sent that") provably reaches zero
model calls. What survives goes to the extractor on a pause in speech, and then:

- **≥ `ATRIUM_AUTORUN_CONFIDENCE`** → announced with a countdown, then runs
  unless someone cancels
- **below it** → offered as a suggestion in the panel that nobody has to act on

Set `ATRIUM_AMBIENT=false` to switch overhearing off entirely.

## Agent backends

`ATRIUM_AGENT_BACKEND` selects one; the default `auto` probes in order and
reports why each candidate failed rather than going quiet.

| | Needs | Notes |
|---|---|---|
| `claude` | an authenticated `claude` CLI | Default. Warm persistent clients — process startup is paid once at boot, not per request. |
| `copilot` | `COPILOT_GITHUB_TOKEN` on a Copilot-entitled account | Probes auth at startup and refuses to start on a dead credential. |
| `local` | nothing | Deterministic, no network. Used by the test suite; also a usable offline demo. |

## Safety

Agents run unattended on someone's laptop on behalf of whoever is talking, so
the guard ([`agent/guard.py`](src/atrium/agent/guard.py)) actually denies:

- writes outside the task workspace — including through a symlink
- anything touching credentials (`.env`, `.ssh`, `.aws`, `.netrc`, …), which
  stays denied even under `ATRIUM_ALLOW_RISKY`
- `sudo`, `rm -rf`, pipe-to-shell, `git push`, `ssh`, disk operations, cloud CLI
  mutations, `cd` out of the sandbox

Denial is not fatal — the agent is told why and routes around it. Observed live:
an agent tried to write `$HOME/out.txt`, was blocked, ran `pwd`, and rewrote into
its workspace.

## Connectors

`ATRIUM_CONNECTORS=github,slack,notion` attaches MCP servers to agent sessions.
Unconfigured ones are skipped with a reason; a missing Slack token never stalls a
meeting.

| Connector | Auth | Works headless |
|---|---|---|
| GitHub | static PAT | yes |
| Slack | bot token | yes |
| Notion | integration token | yes |
| Jira | API token (`uvx`) | yes |
| Google Workspace | OAuth client secrets | after one interactive sign-in |
| Linear | OAuth only | needs `npx -y mcp-remote https://mcp.linear.app/mcp` first |

The obvious `@modelcontextprotocol/server-{slack,github,gdrive}` packages are all
deprecated and are deliberately not used.

## Running on a real Zoom call

Two things have to be true: Atrium must be able to **hear** the meeting (RTMS),
and it must be able to **write** into it (a Zoom App panel). The panel is not
optional — Zoom's REST API cannot post into a live meeting's chat, and the RTMS
Python SDK exposes no way to *read* in-meeting chat either, so the panel
composer is the only typed input path.

**1. One public HTTPS origin.** It serves the panel, the webhook and artifact
images, so Zoom must reach it.

```bash
cloudflared tunnel --url http://localhost:8080
```

Set `ATRIUM_PUBLIC_URL` to the URL it prints. Prefer a named tunnel with a stable
hostname — otherwise every restart means redoing the Marketplace config.

**2. Marketplace app** (Develop → Build App → General app):

- **Scopes**: `zoomapp:inmeeting`, plus RTMS media scopes —
  `meeting:read:meeting_transcript` at minimum.
- **OAuth**: set a redirect URL of `https://<tunnel>/oauth/redirect` and add the
  tunnel host to the OAuth allow list. Both are required fields; the app is
  served at that route.
- **Surface → Home URL**: `https://<tunnel>/`, In-meeting surface enabled.
- **Domain allow list**: `appssdk.zoom.us` **and** your tunnel host. This is a
  separate content blocker from CSP; getting CSP right is not enough.
- **Add APIs**: every capability the panel declares must be listed here *and* in
  `zoomSdk.config` or it fails at call time with error 40316 —
  `getRunningContext`, `getMeetingUUID`, `getUserContext`, `sendMessageToChat`,
  `startRTMS`, `stopRTMS`, `getRTMSStatus`, `onRTMSStatusChange`. The panel logs
  `unsupportedApis` into its banner if you miss one.
- **Event subscription** → `https://<tunnel>/webhook/zoom`, subscribed to RTMS
  Started/Stopped/Interrupted. Put the app's Secret Token in
  `ZM_RTMS_WEBHOOK_SECRET`.
- **Developer Pack credits** are still required for RTMS in 2026, and account- or
  group-level RTMS enablement is a separate admin toggle from the scopes. That
  toggle is the usual blocker.

**3. Client versions.** `sendMessageToChat` needs Zoom desktop 6.2.5+,
`onRTMSStatusChange` 6.5.10+. All of it is **desktop only** — the web client and
mobile cannot post to chat or control RTMS.

**4. Install it.** Unpublished apps cannot be added from inside a meeting.
Install from the Marketplace web portal, then share the deep link:
`https://marketplace.zoom.us/zoomapp/{CLIENT_ID}/context/meeting/target/launch/deeplink`

**5. Check it.** `curl https://<tunnel>/healthz` reports the live backend, RTMS
stream count and connected panels. In the meeting, confirm the log line
`panel connected for space <uuid>` shows a real meeting UUID and not `dev-space`
— `dev-space` means `getMeetingUUID()` failed and nothing downstream will route.

### Team Chat (optional)

Only needed for results that outlive the call. It must be a **General app with
Chat enabled**, not Server-to-Server — an S2S app cannot hold `imchat:bot` at all
and every send fails with error 7010. It has its own Secret Token, so set
`ZOOM_TEAMCHAT_WEBHOOK_SECRET`; the webhook endpoint accepts either app's
signature.

## Configuration

See [`.env.example`](.env.example). Nothing is required for replay mode. The
knobs that change behaviour most:

| Variable | Default | Meaning |
|---|---|---|
| `ATRIUM_WAKE_WORDS` | `atrium` | Comma-separated. Saying one skips the debounce and the extractor. |
| `ATRIUM_AMBIENT` | `true` | Act on requests nobody addressed. `false` makes false positives impossible. |
| `ATRIUM_AUTORUN_CONFIDENCE` | `0.85` | Overheard items below this are offered, not run. |
| `ATRIUM_VETO_SECONDS` | `8` | Countdown before an overheard item runs. Addressed ones never wait. |
| `ATRIUM_WARM_POOL_SIZE` | `1` | Pre-connected agent sessions. Removes cold start from the deliverable path. |
| `ATRIUM_ENFORCE_GUARD` | `true` | Whether the sandbox policy denies or merely logs. |
| `ATRIUM_MAX_CONCURRENT_TASKS` | `3` | Extra requests queue; they are never dropped. |

## Layout

```
detect/triage.py     local classification — the gate in front of every model call
respond.py           the answer path, and the escalation contract
orchestrator.py      routing policy: addressed vs overheard, four paths
agent/backends/      the SDK seam: claude, copilot, local
agent/guard.py       what an agent may do
agent/connectors.py  MCP connector registry
surfaces/panel.py    WebSocket hub: leader election, replay marking
web/static/          the panel itself
```

## Known limits

- **In-meeting chat cannot be read.** It exists in the RTMS wire protocol but the
  Python SDK exposes no chat callback. Typed requests come through the panel
  composer.
- **Breakout rooms.** `getMeetingUUID()` returns the *breakout* UUID, which RTMS
  does not publish to. The panel sends `parentUuid` but routing does not yet use
  it.
- **Deskshare frames** are captured but not yet passed to the answer path, so
  "what's on my screen?" does not work.
- **Task resume across restarts.** Session ids are persisted but nothing picks a
  task back up after the daemon dies.

## Collaborators

- [@daphne-barretto](https://github.com/daphne-barretto)
- [@shashankmadala](https://github.com/shashankmadala)
