# Atrium

**Agents that are already in the room.**

People decide things in meetings and chats, and then somebody has to go and do the work.
Atrium removes that step. It listens to the conversation, notices concrete requests, says
what it is about to do, does it with real tools, and puts the result back into the same
conversation — while people are still talking.

Nobody has to notice the request, phrase it as a prompt, or leave to get it done.

```
Zoom RTMS / Team Chat / replay
   -> ConversationEvent            normalize every source into one shape
   -> detector                     debounced; what did someone actually ask for?
   -> proposal + veto window       "starting this in 30s" — the circuit breaker
   -> AgentRunner                  Copilot SDK, sandboxed per-task workspace
   -> artifact harvester           notice files the agent produced
   -> Surface                      back into Zoom: panel + Team Chat
```

## Status

The pipeline is built and runs end-to-end with real agents. A live replay run completed
real tasks and delivered real files:

```
task_3d679ff46473 | completed | Added the calibration-fix section to lab_runbook.md...
task_605161d6884b | completed | Draft saved as calibration_fix_slack_draft.txt...
```

**What is not done: no Zoom credentials exist yet, so no data has ever flowed from a real
Zoom meeting.** The ingest code is written and unit-tested but has never been connected.
That provisioning is the remaining work — see the runbook below and issue #2.

## Quickstart (no Zoom account needed)

Replay feeds a recorded transcript through the *identical* pipeline, so it exercises
everything except the Zoom transport.

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
python -m copilot download-runtime        # one-time

PYTHONPATH=src python -m atrium \
  --replay samples/meeting_transcript.jsonl --speed 50
```

Open <http://localhost:8080> for the panel. Tests: `pytest -q` (71).

## Choosing how Atrium hears the meeting

This is the decision that determines your setup time. **The Zoom Apps SDK cannot read a
meeting** — verified against `@zoom/appssdk` `dist/sdk.d.ts`: zero occurrences of
`caption` or `transcript`, and `getMeetingChatContext` returns only a `chatChannelUUID`,
not messages. So there are exactly two read paths.

| | **Path A — RTMS (voice)** | **Path B — Team Chat (typed)** |
|---|---|---|
| People | just talk | type the ask in meeting chat |
| Needs | RTMS scopes + **developer credits** + **account-admin enablement** | Server-to-Server OAuth + a chatbot |
| Self-serve | no — admin gated | **yes** |
| Setup | days (external approval) | ~30 minutes |

Both paths publish the same `ConversationEvent`, so **starting with Path B is not
throwaway** — moving to voice later is configuration, not a rewrite.

With *continuous meeting chat* enabled, in-meeting chat **is** a Team Chat channel, so
Path B still delivers results into the live call.

## Path B runbook — fastest route to a real call

**1. Server-to-Server OAuth app** (Zoom Marketplace → Develop → Build App)

Scopes: `imchat:bot`, `chat_message:write`, and ideally `chat_message:read:admin`
(without it the bot only sees messages that @mention it).

Record `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`.

**2. Add the Chatbot feature**, record its JID as `ZOOM_BOT_JID`.

**3. Tunnel** — one public HTTPS origin serves webhooks, panel and artifact images:

```bash
cloudflared tunnel --url http://localhost:8080     # or: ngrok http 8080
```

Set `ATRIUM_PUBLIC_URL` to the HTTPS URL it prints.

**4. Event subscription** → `https://<tunnel>/webhook/zoom`, subscribe to
`chat_message.sent`. Put the app's Secret Token in `ZM_RTMS_WEBHOOK_SECRET`.

Zoom's `endpoint.url_validation` handshake is already implemented, so it should
validate immediately. The endpoint always returns 200 — Zoom disables endpoints that
repeatedly error.

**5. Enable continuous meeting chat** on the meeting you will demo.

**6. Run it**

```bash
cp .env.example .env    # fill in the values above
PYTHONPATH=src python -m atrium
```

Startup validates your models and warns loudly if credentials are missing. Then get on a
call with a collaborator, type a request in the meeting chat, and watch the proposal and
result come back.

## Path A runbook — voice (adds to Path B)

Same app, plus:

- **RTMS scopes**, **developer credits** (Zoom Developer Pack), and **account- or
  group-level RTMS enablement** — the admin toggle is separate from the scopes and is
  the usual blocker.
- Record `ZM_RTMS_CLIENT`, `ZM_RTMS_SECRET`.
- Subscribe to `meeting.rtms_started` / `meeting.rtms_stopped`.

RTMS streams transcript, in-meeting chat and screenshare over a WebSocket **without a bot
joining the call**, per speaker. No Whisper, no recording bot.

## Configuration

See [`.env.example`](.env.example). Nothing is required for replay mode. The knobs that
change behaviour most:

| Variable | Default | Meaning |
|---|---|---|
| `ATRIUM_VETO_SECONDS` | 30 | Countdown before a proposal auto-runs. Lower = more magic, higher = more control. |
| `ATRIUM_QUIET_SECONDS` | 8 | Detect after this much silence... |
| `ATRIUM_MAX_EVENTS` | 25 | ...or this many unanalyzed events, whichever first. |
| `ATRIUM_MIN_CONFIDENCE` | 0.6 | Drop weaker action items without proposing. |
| `ATRIUM_MAX_CONCURRENT_TASKS` | 3 | Extra requests queue rather than being dropped. |
| `ATRIUM_TASK_BUDGET_SECONDS` | 900 | Wall-clock kill switch per task. |

`COPILOT_GITHUB_TOKEN` runs agents as a fixed service account; without it, agents use the
host's `copilot` CLI login.

## Design notes

**Why three surfaces.** No single Zoom surface can do the whole loop:

- **RTMS** reads live transcript, chat and screenshare without joining the call
- **The Zoom App panel** is the *only* way to write into live in-meeting chat — the REST
  API cannot. The call is `zoomSdk.sendMessageToChat({message})`; note that
  `sendChatMessage`, which is widely cited, **does not exist**
- **Team Chat REST** gives results a persistent home after the call ends

**Propose, then act.** Agents announce and start on a timer rather than waiting for
approval. Asking permission recreates the problem — someone has to notice and respond.
The veto window keeps a human able to stop it without requiring anyone to act.

**Agents are participants.** They get four conversation-native tools — `share_artifact`,
`post_update`, `ask_team`, `search_conversation` — so a blocked agent asks the room
instead of failing silently.

## Gotchas

- `sendMessageToChat`, **not** `sendChatMessage`
- Set `TranscriptParams.src_language = ENGLISH` or auto-detect adds ~30s before any text
- RTMS callbacks run on native poll threads — only ever call `bus.publish_threadsafe()`
- macOS can set `UF_HIDDEN` on `site-packages/*.pth`, which CPython then silently skips;
  hence `pythonpath = ["src"]` in `pyproject.toml` and `PYTHONPATH=src` for direct runs

## Collaborators

- [@daphne-barretto](https://github.com/daphne-barretto)
- [@shashankmadala](https://github.com/shashankmadala)
