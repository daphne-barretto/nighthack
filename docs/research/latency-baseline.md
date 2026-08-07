# Atrium latency baseline

**Date:** 2026-08-07
**Host:** darwin 25.2.0, `/Users/shashankmadala/Desktop/nighthack`
**Runtime:** `.venv/bin/python` (3.12), `github_copilot_sdk` 1.0.8
**Benchmark:** [`scripts/bench_latency.py`](../../scripts/bench_latency.py)

---

## TL;DR — the run is BLOCKED on authentication

**No inference latency was measured, and none is reported. The numbers that would
answer "why does it take so long" do not exist yet, and this document does not
invent them.**

Both credential paths the code supports were tried. Both were rejected by GitHub:

| Path | `get_auth_status()` | `models.list` | Root cause |
|---|---|---|---|
| `.env` `COPILOT_GITHUB_TOKEN` (default) | `authenticated=False` | `Not authenticated. Please authenticate first.` | PAT expired or revoked |
| Machine `gh` CLI login (`--use-cli-login`) | `authenticated=True`, `authType='gh-cli'`, `login='shashankmadala'` | `403 "unauthorized: not authorized to use this Copilot feature"` | Account has no Copilot entitlement |

Phases 2, 3 and 4 (detector inference, agent tool loop, fast-path model bake-off)
could not run. Phase 1 partially ran — client startup needs no credential, so
that number is real.

### Exact errors

Path A, the configured service-account token (`COPILOT_GITHUB_TOKEN`, a
`github_pat_…` fine-grained PAT, 93 chars):

```
JSON-RPC Error -32603: Request models.list failed with message:
  Not authenticated. Please authenticate first.

JSON-RPC Error -32603: Request session.create failed with message:
  Authentication failed: Failed to validate SDK token (401):
  GitHub returned: Bad credentials
```

Confirmed independently of the SDK — the token is dead at GitHub itself:

```
GET https://api.github.com/user   (Authorization: Bearer $COPILOT_GITHUB_TOKEN)
-> HTTP 401
   {"message": "Bad credentials", "status": "401"}
```

Path B, this machine's `gh` login:

```
JSON-RPC Error -32603: Request models.list failed with message:
  403 "unauthorized: not authorized to use this Copilot feature"
```

Also confirmed independently — the account authenticates but is not entitled:

```
gh auth status  -> ✓ Logged in to github.com account shashankmadala (keyring)
                   Token scopes: 'gist', 'read:org', 'repo', 'workflow'
gh api /copilot_internal/v2/token -> HTTP 403
```

The two failures are different and both matter. Path A is a dead credential —
fixable by minting a new token. Path B says the fallback account cannot rescue
the run even if the token is removed, because it has no Copilot seat.

### To unblock

Mint a fresh `COPILOT_GITHUB_TOKEN` for an account **with an active Copilot
subscription**, put it in `.env`, and re-run:

```bash
cd /Users/shashankmadala/Desktop/nighthack
PYTHONPATH=src .venv/bin/python scripts/bench_latency.py
```

The script needs no changes. It will fill in every table below, print the full
model list, print the detector's raw JSON so quality can be judged alongside
speed, and write `scripts/bench_latency_results.json`.

---

## Raw timing table — what was actually measured

Only the credential-free part of the critical path. `time.perf_counter()`,
wall clock, real backend where one was reachable.

| Phase | Measurement | Result |
|---|---|---|
| 1 | `CopilotClient(...)` + `await client.start()` — cold, fresh process | **0.45 – 0.56 s** (n=4: 0.56, 0.50, 0.45, 0.48) |
| 1 | `client.start()` — repeated in one process | **0.37 – 1.67 s** (n=6; median 0.46 s, mean 0.64 s) |
| 1 | `client.start()` — first launch of the session, CLI runtime not yet warm | **2.04 – 7.94 s** (observed 4×: 2.04, 2.49, 4.62, 7.94) |
| 1 | `await client.get_auth_status()` | **0.16 – 0.64 s** |
| 1 | `await client.list_models()` | **FAILED — auth** |
| 2 | detector `create_session(...)` | **NOT MEASURED — auth** |
| 2 | detector `send_and_wait()` ×3 warm + 1 fresh session | **NOT MEASURED — auth** |
| 3 | agent `create_session(...)` | **NOT MEASURED — auth** |
| 3 | agent send → `SessionIdleData`, chart task | **NOT MEASURED — auth** |
| 3 | agent send → `SessionIdleData`, trivial no-tool task | **NOT MEASURED — auth** |
| 4 | fast-path create + single-turn Q&A, per model | **NOT MEASURED — auth** |

Steady-state client startup is **~0.5 s**. The multi-second figures are the
first launch in a session, when the CLI runtime is being resolved or version-
checked; once warm on disk it settles at half a second and stays there.

## Available models

**Unknown.** `client.list_models()` is the call that failed, so the model roster
— and therefore which fast models exist — could not be retrieved.

What is known comes from configuration, not from the backend:

| Setting | Value |
|---|---|
| `ATRIUM_MODEL` (agent) | `gemini-3.6-flash` |
| `ATRIUM_DETECTOR_MODEL` | `gemini-3.6-flash` |

Both roles already point at a flash-class model, so the "swap in a smaller
model" lever may be **partly spent already**. Phase 4 exists to test whether
anything faster is on the menu; it has not been able to answer.

## Fastest models

**Unknown — not measured.** Phase 4 selects every model whose id contains
`mini`, `haiku`, `small`, `flash`, `lite`, `nano`, `turbo`, or `instant`, plus
the two configured models, and times `create_session` + one short Q&A for each,
then prints a sorted table. It will populate on the next authenticated run.

---

## Verdict: where does the time go?

Honest split between what is measured, what the code records from earlier
measurements, and what is structural.

### Measured: client startup is not the problem

~0.5 s steady state, and it is paid **once per daemon**, not per task — both
`AgentRunner.client()` and `ActionItemDetector._ensure_session` cache the
`CopilotClient` on the instance. Even the worst cold start observed (7.94 s)
is a one-time daemon-boot cost that no user-visible task waits on.

Rewriting client startup would buy nothing. **Rule it out.**

### Recorded in the code from earlier runs — NOT measured here

These are numbers the codebase itself asserts in comments. Treat them as prior
observations to re-verify, not as data from this run:

- `src/atrium/detect/detector.py:426` — giving the detector tools or repo
  context "made it slow (~37s) and wrong — it went exploring instead of
  answering." Hence `available_tools=[]`.
- `src/atrium/detect/detector.py:439` — creating a fresh session per utterance
  "was the dominant cost (~8-14s) in live meetings." Hence the reused session.
- `src/atrium/agent/runner.py:183` — memory, infinite sessions and repo
  discovery "add seconds of startup for no benefit on short meeting tasks."

If ~8–14 s per session create is still accurate, **session creation, not
inference, is the headline cost** — and the agent path pays it on every single
task, since `run_task` creates and disconnects a session per task with no
pooling or pre-warming.

### Structural: the serial critical path

Traced through `orchestrator.py`, `detector.py`, `runner.py`. Every step is
strictly sequential from the moment someone stops talking to the moment a
result lands in chat:

| # | Step | Cost |
|---|---|---|
| 1 | Quiet timer — `_arm_quiet_timer`, reset on every utterance | **1.0 s fixed** (`ATRIUM_QUIET_SECONDS=1`) |
| 2 | Detector `send_and_wait` — 1 model round trip, ~5.5 KB system prompt | unmeasured |
| 3 | JSON parse + sqlite dedupe query | negligible |
| 4 | Veto countdown | **0 s** (`ATRIUM_VETO_SECONDS=0`, early-returns) |
| 5 | Agent `create_session` — tools, system append, working dir | unmeasured |
| 6 | Agent tool loop until `SessionIdleData` | unmeasured, **likely dominant** |
| 7 | Artifact sweep + chat post | small |

Three structural observations that need no timing data to be true:

1. **The agent loop is multi-round-trip by construction.** For the chart task
   the agent must think, write a script, run it, call `share_artifact`, then
   emit a final message — each a separate model round trip. Steps 1–5 are one
   round trip each; step 6 is several. If any phase dominates, it is this one,
   and no amount of model-swapping fixes a loop that is inherently N turns deep.

2. **Every request pays the full agent path, including trivial ones.** "Post
   `standup moved to 10am` in chat" and "build a chart" take the same route:
   detector round trip → agent session create → agent tool loop. Phase 3's
   no-tool task exists precisely to price this floor, and Phase 4 prices the
   alternative — a single `available_tools=[]` turn. **The gap between those
   two numbers is the entire fast-path business case,** and it is currently
   unknown.

3. **Fixed overhead before any model is called: 1.0 s.** Small next to a
   multi-second agent loop, but it is pure latency added to every interaction,
   and it is a config change rather than a rewrite.

### What the next run must settle

1. Detector cold `create_session` vs warm `send_and_wait` — is session creation
   still the ~8–14 s the comments claim, or has that been fixed?
2. Agent trivial-task floor (Phase 3 no-tool) vs single-turn Q&A (Phase 4). A
   large gap justifies a fast path that skips the agent entirely for
   answer-shaped requests.
3. Whether any model in the roster beats `gemini-3.6-flash` on
   create + single-turn latency.

Until then the only defensible claims are: **client startup is not the
bottleneck (~0.5 s, once per daemon), 1.0 s of fixed quiet-timer delay precedes
every interaction, and the agent tool loop is multi-round-trip by design.**
Everything else is unmeasured.

---

## Appendix — benchmark output

Path A, the configured `.env` token:

```
==============================================================================
ATRIUM LATENCY BASELINE
==============================================================================
  agent model     (ATRIUM_MODEL)          = gemini-3.6-flash
  detector model  (ATRIUM_DETECTOR_MODEL) = gemini-3.6-flash
  auth kwargs keys                        = ['github_token', 'use_logged_in_user']
  started at                              = 2026-08-07 04:15:33

==============================================================================
PHASE 1 — client startup
==============================================================================
  CopilotClient(...) + await client.start()                4.62s
  await client.get_auth_status()                           0.28s
      authenticated=False authType=None login=None
  !! client.list_models() FAILED: JsonRpcError: JSON-RPC Error -32603: Request
     models.list failed with message: Not authenticated. Please authenticate first.

  !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
  BLOCKED — the Copilot backend rejected this credential.
  No inference latency can be measured. Numbers will NOT be invented.
  !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

  Phases 2-4 require a working Copilot credential. SKIPPED.
  Measuring the auth-free part of startup instead (process spawn only).
  CopilotClient + start()  [client_start_warm_1]           1.06s
  CopilotClient + start()  [client_start_warm_2]           1.64s

==============================================================================
SUMMARY
==============================================================================
  client_start                                     4.62s
  list_models                                  FAILED
  client_start_warm_1                              1.06s
  client_start_warm_2                              1.64s

  BLOCKED: JsonRpcError: JSON-RPC Error -32603: Request models.list failed with
           message: Not authenticated. Please authenticate first.

  benchmark wall clock                                    11.87s
```

Path B, `--use-cli-login`:

```
  auth kwargs keys                        = []
  CopilotClient(...) + await client.start()                2.49s
  await client.get_auth_status()                           0.64s
      authenticated=True authType='gh-cli' login='shashankmadala'
  !! client.list_models() FAILED: JsonRpcError: JSON-RPC Error -32603: Request
     models.list failed with message: 403 "unauthorized: not authorized to use
     this Copilot feature"
  CopilotClient + start()  [client_start_warm_1]           0.75s
  CopilotClient + start()  [client_start_warm_2]           0.42s
```

Dedicated client-startup characterisation (no credential required):

```
=== 6 starts within ONE process ===
  start #1:   1.67s
  start #2:   0.37s
  start #3:   0.43s
  start #4:   0.50s
  start #5:   0.50s
  start #6:   0.39s
  n=6 min=0.37s max=1.67s mean=0.64s median=0.46s

=== 4 separate PROCESSES (true cold start each) ===
  start #1:   0.56s
  start #1:   0.50s
  start #1:   0.45s
  start #1:   0.48s
```

## Appendix — what the benchmark measures

`scripts/bench_latency.py`, ~600 lines, every phase independently guarded so one
failure cannot kill the run. All session configs are replicas of production code,
so the numbers describe the real design rather than a simplified stand-in.

- **Phase 1** — `client.start()`, `get_auth_status()` preflight, `list_models()`
  cold and cached, full model roster with reasoning-effort support.
- **Phase 2** — detector session, replicating `detector.py::_ensure_session`
  exactly (`model=detector_model`, `available_tools=[]`, system_message replace,
  all three `skip_*`/`enable_config_discovery` flags). Times `create_session`,
  then `send_and_wait` ×3 on one session, then a 4th on a fresh session for
  cold-vs-warm. Prints raw response text each time.
- **Phase 3** — agent session, replicating `runner.py::run_task`
  (`model=settings.model`, temp working dir, `streaming=True`, memory and
  infinite sessions disabled, `skip_*` flags, system append). Registers
  `on_event` and measures send → `SessionIdleData`, plus time-to-first-event
  and the tool-call sequence. Runs the chart task and a trivial no-tool task.
- **Phase 4** — minimal single-turn Q&A (`available_tools=[]`, short system
  prompt) against every small/fast model in the roster plus both configured
  models; prints a sorted model → latency table.

Flags: `--use-cli-login` ignores `COPILOT_GITHUB_TOKEN` and uses the machine's
`gh`/`copilot` login, which is how the two auth paths above were separated.

Phases 2, 3 and 4 never reached the backend, so they were exercised against a
stub client instead — session creation, `send_and_wait` timing, `on_event`
registration and `SessionIdleData` detection, tool-call capture, workspace file
listing, and the sorted fast-path table all ran end-to-end. The phases are
wiring-correct; they are waiting on a credential, not on a fix.
