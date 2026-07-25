# nighthack

**Multiple people. One shared agent session. One live PowerPoint deck.**

Today, N people building one deck together do this:

1. Each person runs their own agentic CLI on their own section.
2. Everyone copy-pastes the output into one shared deck.
3. Somebody does a final pass to normalize the formatting, because everyone used a
   different model with different context and different implicit style choices.

Steps 2 and 3 exist *only* because every agent session is single-player.

nighthack makes the agent session multiplayer. Several humans prompt **one shared agent**
from a task pane inside PowerPoint. The agent writes into **one real `.pptx` on OneDrive**,
and PowerPoint's own co-authoring carries every change to everyone within a couple of
seconds.

Formatting never diverges, because divergence is made structurally impossible twice over:

- the server generates every slide from **one theme**, through one code path; and
- slides are inserted with `UseDestinationTheme`, so **PowerPoint itself** re-themes each
  one onto the destination master.

There is no normalization pass at the end because there is nothing left to normalize.

## What's interesting here

| | |
|---|---|
| **Shared context** | One attributed chat thread is the agent's context. The agent knows who asked for what, so it can reason about the room rather than about one user. |
| **Contradiction detection** | Every other product does silent last-write-wins. When two people give a slide opposing instructions, this agent **stops and asks the room** who to follow. |
| **Agent presence** | A shared agent looks broken when it's busy with somebody else. The pane shows what it's doing, for whom, and who's waiting. |
| **Serialized turns** | Inference is a total-ordered log, not a mergeable document. Turns queue, and the queue is visible to everyone. |

## Requirements

- Node.js 20+
- A Microsoft 365 account for each participant (needed for co-authoring and for sideloading
  the add-in)
- A way to expose the server over public HTTPS — [ngrok](https://ngrok.com) is fine

## Run it

```bash
cd server
npm install
npm start          # serves the API and the add-in from one origin on :3000
```

The agent runs in a deterministic offline mock by default, so the demo works with no API
key and no network. To use a real model:

```bash
export LLM_API_KEY=sk-...
export LLM_BASE_URL=https://api.openai.com/v1   # any OpenAI-compatible endpoint
export LLM_MODEL=gpt-4o-mini
npm start
```

### Expose it and build the manifest

**PowerPoint on the web will not load a task pane from `localhost`.** This is the single
most common way to lose an hour, so the manifest generator refuses non-HTTPS URLs.

```bash
ngrok http 3000                                  # in another terminal
cd server
npm run manifest -- https://<your-ngrok-host>    # writes addin/manifest.xml
```

The server and the add-in are served from the *same* origin deliberately: one tunnel, no
CORS.

### Sideload into PowerPoint

1. Put a `.pptx` on OneDrive and open it in **PowerPoint for the web**.
2. **Home → Add-ins → More Add-ins → My Add-ins → Upload My Add-in**, and pick
   `addin/manifest.xml`.
3. **Home → Shared agent** to open the pane.
4. Share the deck with the other person and have them open it too. Only one person needs
   the add-in — the server elects a single **writer** session, and everybody else sees the
   slides arrive through normal co-authoring.

Then just talk to the agent: *"add a slide on why the formatting pass exists"*.

## Try the contradiction demo

With two people in the room, aim opposing instructions at the same slide at almost the same
time:

- Daphne: `make slide 2 much shorter`
- Shashank: `expand slide 2 with more detail`

The agent halts instead of quietly letting the last writer win, and asks the room to choose.

## Tests

```bash
cd server
npm start           # in one terminal
npm run e2e         # in another
```

`npm run e2e` covers writer election, concurrent prompts from two humans, slide
attribution, pptx validity, contradiction detection, queue pausing, and resolution.

## Layout

```
shared/contract.js      theme, layouts, ops and events — the one source of truth
server/src/room.js      room state, presence, writer election, SSE broadcast
server/src/agent.js     the shared agent session (live model or offline mock)
server/src/conflict.js  opposing-intent detection
server/src/slides.js    the single slide generator — half the uniformity guarantee
server/src/index.js     Express, SSE, serialized turn queue, patch application
addin/public/           the task pane: chat, presence, conflict UI, PowerPoint writes
```

## Known limits

This is a hackathon build. Everything lives in memory, there is no auth, and the task pane
only runs while it is open. Humans are expected to talk to the agent rather than hand-edit
slides during a session — the agent is the sole writer, which is exactly why no document
CRDT is needed.

## Collaborators

- [@daphne-barretto](https://github.com/daphne-barretto)
- [@shashankmadala](https://github.com/shashankmadala)
