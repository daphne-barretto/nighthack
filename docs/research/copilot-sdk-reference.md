# `github-copilot-sdk` v1.0.8 — API Capability Reference

Source read: `/Users/shashankmadala/Desktop/nighthack/.venv/lib/python3.12/site-packages/copilot/`
Package version: `1.0.8` (`copilot.__version__`). Pinned CLI runtime: `CLI_VERSION = "1.0.73"` (`_cli_version.py`). Wire protocol: `SDK_PROTOCOL_VERSION = 3`, minimum accepted `_MIN_PROTOCOL_VERSION = 3` (`client.py:1180`).

Everything below is quoted from the installed source. Line numbers are `file:line`.

---

## 0. Package layout

| File | Lines | Role |
|---|---|---|
| `client.py` | 4469 | `CopilotClient`, transports, model/session metadata types |
| `session.py` | 2966 | `CopilotSession`, all config TypedDicts, hooks, permissions, MCP config |
| `tools.py` | 410 | `Tool`, `define_tool`, `ToolResult`, `ToolBinaryResult` |
| `generated/rpc.py` | 31125 | Auto-generated JSON-RPC request/response types + `ServerRpc`/`SessionRpc` namespaces |
| `generated/session_events.py` | 10215 | Auto-generated event payloads (115-member `SessionEventData` union) |
| `rpc.py` / `session_events.py` | 13 / 10 | Public re-export shims for the two `generated/` modules |
| `_mode.py` | 347 | `ToolSet`, `BUILTIN_TOOLS_ISOLATED`, `mode="empty"` policy |
| `_cli_download.py` | 557 | First-use CLI binary download + cache |
| `_jsonrpc.py` | 516 | `JsonRpcClient` transport (threaded reader, futures) |
| `_ffi_runtime_host.py` | 514 | In-process (FFI) runtime host |
| `canvas.py`, `copilot_request_handler.py`, `session_fs_provider.py` | — | Canvas/extension UI, LLM-request interception, virtual session FS |

`copilot/__init__.py` exports 159 names (`__all__`, lines 198–358). `copilot.session_events.__all__` has 331 names; `copilot.rpc.__all__` has 1050.

---

## 1. `CopilotClient`

### 1.1 Full `__init__` signature — `client.py:1345-1364`

```python
class CopilotClient:
    def __init__(
        self,
        *,
        connection: RuntimeConnection | None = None,
        working_directory: str | None = None,
        log_level: LogLevel = "info",                  # Literal["none","error","warning","info","debug","all"]
        env: dict[str, str] | None = None,
        github_token: str | None = None,
        base_directory: str | None = None,             # -> COPILOT_HOME
        use_logged_in_user: bool | None = None,        # None => not bool(github_token)
        telemetry: TelemetryConfig | None = None,
        session_fs: SessionFsConfig | None = None,
        request_handler: CopilotRequestHandler | None = None,
        session_idle_timeout_seconds: int | None = None,
        enable_remote_sessions: bool = False,
        on_list_models: Callable[[], list[ModelInfo] | Awaitable[list[ModelInfo]]] | None = None,
        on_github_telemetry: Callable[[GitHubTelemetryNotification], None | Awaitable[None]] | None = None,
        mode: CopilotClientMode = "copilot-cli",       # Literal["copilot-cli", "empty"]
    ):
```

Constructor is **non-blocking except for one thing**: for stdio/TCP/in-process transports it calls `_resolve_runtime_entrypoint` (`client.py:1541`), which resolves `explicit path > $COPILOT_CLI_PATH > _get_or_download_cli()`. On a cold cache, **the constructor itself performs the CLI download synchronously** (`client.py:1185-1201` → `_cli_download.get_or_download_cli`). `for_inprocess()` additionally downloads the native runtime library (`include_runtime_lib=True`, `client.py:1481`).

`_validate_environment_options` (`client.py:1262`) rejects `env`, `telemetry`, and `working_directory` when `connection=RuntimeConnection.for_inprocess()`.

### 1.2 Public methods

| Method | Line | Wire call | Notes |
|---|---|---|---|
| `async start() -> None` | 1686 | `connect` (or `ping` fallback) | idempotent when already `"connected"` |
| `async stop() -> None` | 1786 | `runtime.shutdown`, `session.destroy`×N | raises `ExceptionGroup[StopError]` |
| `async force_stop() -> None` | 1927 | none | kills process, no graceful path |
| `async create_session(**kw) -> CopilotSession` | 1995 | `session.create` (+ optional `session.options.update`, `session.eventLog.registerInterest`) | |
| `async resume_session(session_id, **kw) -> CopilotSession` | 2667 | `session.resume` (+ same extras) | |
| `async ping(message=None) -> PingResponse` | 3256 | `ping` | |
| `async get_status() -> GetStatusResponse` | 3279 | `status.get` | `version: str`, `protocol_version: int` |
| `async get_auth_status() -> GetAuthStatusResponse` | 3299 | `auth.getStatus` | |
| `async list_models() -> list[ModelInfo]` | 3320 | `models.list` | **cached** |
| `async list_sessions(filter=None) -> list[SessionMetadata]` | 3370 | `session.list` | |
| `async get_session_metadata(session_id) -> SessionMetadata \| None` | 3405 | `session.getMetadata` | O(1) lookup |
| `async delete_session(session_id) -> None` | 3435 | `session.delete` | irreversible, deletes disk state |
| `async get_last_session_id() -> str \| None` | 3468 | | |
| `async get_foreground_session_id() -> str \| None` | 3493 | | TUI+server mode |
| `async set_foreground_session_id(session_id) -> None` | 3517 | | |
| `on_lifecycle(handler)` / `on_lifecycle(event_type, handler)` | 3543-3558 | — | returns unsubscribe callable |
| `rpc -> ServerRpc` (property) | 1593 | — | raises if not started |
| `runtime_port -> int \| None` (property) | 1600 | — | TCP transport only |
| `__aenter__` / `__aexit__` | 1654 / 1672 | — | `start()` / `stop()` |

Lifecycle event types (`client.py:1071`): `"session.created" | "session.deleted" | "session.updated" | "session.foreground" | "session.background"` → dataclasses `SessionCreatedEvent`, `SessionDeletedEvent`, `SessionUpdatedEvent`, `SessionForegroundEvent`, `SessionBackgroundEvent`.

### 1.3 What `start()` actually does — `client.py:1686-1784`

```python
async def start(self) -> None:
    if self._state == "connected":
        return
    ...
    if not self._is_external_server:
        await self._start_cli_server()      # spawn subprocess OR load FFI lib
    await self._connect_to_server()          # JsonRpcClient over stdio pipes or TCP socket
    await self._verify_protocol_version()    # "connect" handshake; falls back to "ping"
    if self._session_fs_config:  await self._set_session_fs_provider()
    if self._request_handler is not None:  await self._set_llm_inference_provider()
    self._state = "connected"
```

`_start_cli_server` (`client.py:3850-4035`) spawns:

```
<cli_path> --headless --no-auto-update --log-level <level> [--auth-token-env COPILOT_SDK_AUTH_TOKEN]
           [--no-auto-login] [--session-idle-timeout N] [--remote] (--stdio | --port N)
```

via `subprocess.Popen` with `bufsize=0`. Env injected: `COPILOT_SDK_AUTH_TOKEN`, `COPILOT_CONNECTION_TOKEN`, `COPILOT_HOME`, `COPILOT_DISABLE_KEYTAR` (empty mode), OTEL vars.

**Does it download a runtime?** The download happens in `__init__`, not in `start()`. `_get_or_download_cli` (`client.py:1185`) → `_cli_download.get_or_download_cli()`:

- Cache: macOS `~/Library/Caches/github-copilot-sdk/cli/1.0.73/copilot`; Linux `~/.cache/...`; Windows `%LOCALAPPDATA%\...` (`_cli_download.py:57-86`).
- `urlopen(..., timeout=30)` for `SHA256SUMS.txt`, `urlopen(..., timeout=120)` for the archive, `_MAX_RETRIES = 3` (`_cli_download.py:45,128,255`). In-process runtime lib uses `timeout=600` (`_cli_download.py:419`).
- Disable with `COPILOT_SKIP_CLI_DOWNLOAD=1`; override cache dir with `COPILOT_CLI_EXTRACT_DIR`; override URL with `COPILOT_CLI_DOWNLOAD_BASE_URL`.

**How long can `start()` block?**
- stdio: `Popen` returns immediately and `_start_cli_server` returns without waiting (`client.py:4000-4002`). Blocking cost is then the `connect` handshake round-trip while the CLI boots.
- TCP: waits for the `"listening on port N"` stdout line under `asyncio.wait_for(..., timeout=10.0)` → `RuntimeError("Timeout waiting for CLI server to start")` (`client.py:4025-4034`).
- in-process: `await asyncio.to_thread(host.start_blocking)` — no timeout at all (`client.py:4091`).
- Cold cache (in `__init__`): up to 3 × 120 s for the CLI archive, plus up to 600 s for the FFI lib.
- `stop()` bounds: `_RUNTIME_SHUTDOWN_TIMEOUT_SECONDS = 10`, `_CLI_PROCESS_EXIT_TIMEOUT_SECONDS = 5` (`client.py:1181-1182`).

### 1.4 Connection pooling / warm-up

There is **no pooling and no warm-up primitive**. What exists:

- One `CopilotClient` owns exactly one runtime (one subprocess, one FFI host, or one attached URI). All sessions created from that client multiplex over the same `JsonRpcClient` — `self._sessions: dict[str, CopilotSession]` (`client.py:1525`).
- `RuntimeConnection.for_uri(url, connection_token=...)` (`client.py:418`) attaches to an **already-running** runtime — this is the pooling mechanism: keep one long-lived runtime process and attach short-lived clients. `_is_external_server = True` skips process spawn entirely (`client.py:1466,1713`).
- `client.runtime_port` (`client.py:1600`) exposes the TCP port so a second client can attach to the same runtime.
- `list_models()` results are memoized in `self._models_cache` guarded by `self._models_cache_lock` (`client.py:1527-1528`); cleared on `stop()`/`force_stop()`.
- `start()` is idempotent; `create_session()` auto-calls it (`client.py:2229-2230`).

### 1.5 `list_models()` return shape — `client.py:3320-3368`

Returns `list[ModelInfo]`, cached after the first success. If `on_list_models` was supplied to the constructor, the handler (sync or async) is called **instead of** `models.list`, and its result is cached the same way.

```python
@dataclass
class ModelInfo:                       # client.py:889
    id: str
    name: str
    capabilities: ModelCapabilities
    policy: ModelPolicy | None = None
    billing: ModelBilling | None = None
    supported_reasoning_efforts: list[str] | None = None
    default_reasoning_effort: str | None = None

@dataclass
class ModelCapabilities:               # client.py:814
    supports: ModelSupports            # vision: bool = False, reasoning_effort: bool = False
    limits: ModelLimits                # max_prompt_tokens, max_context_window_tokens, vision: ModelVisionLimits|None

@dataclass
class ModelVisionLimits:               # client.py:730
    supported_media_types: list[str] | None = None
    max_prompt_images: int | None = None
    max_prompt_image_size: int | None = None

@dataclass
class ModelPolicy:  state: str; terms: str                                     # client.py:837
@dataclass
class ModelBilling: multiplier: float | None; token_prices: ModelBillingTokenPrices | None  # client.py:862
```

---

## 2. `create_session()` — complete keyword surface

`client.py:1995-2070`. Every parameter is **keyword-only**; every one defaults to `None` unless noted.

```python
async def create_session(
    self,
    *,
    on_permission_request: _PermissionHandlerFn | None = None,
    model: str | None = None,
    session_id: str | None = None,
    client_name: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,            # Literal["low","medium","high","xhigh"]
    reasoning_summary: ReasoningSummary | None = None,          # Literal["none","concise","detailed"]
    context_tier: ContextTier | None = None,                    # Literal["default","long_context"]
    tools: list[Tool] | None = None,
    system_message: SystemMessageConfig | None = None,
    tool_search: ToolSearchConfig | None = None,
    available_tools: list[str] | ToolSet | None = None,
    excluded_tools: list[str] | ToolSet | None = None,
    on_user_input_request: UserInputHandler | None = None,
    hooks: SessionHooks | None = None,
    working_directory: str | None = None,
    provider: ProviderConfig | None = None,
    capi: CapiSessionOptions | None = None,
    providers: list[NamedProviderConfig] | None = None,
    models: list[ProviderModelConfig] | None = None,
    enable_session_telemetry: bool | None = None,
    enable_citations: bool | None = None,
    excluded_builtin_agents: list[str] | None = None,
    session_limits: SessionLimitsConfig | None = None,
    skip_custom_instructions: bool | None = None,
    custom_agents_local_only: bool | None = None,
    coauthor_enabled: bool | None = None,
    manage_schedule_enabled: bool | None = None,
    model_capabilities: ModelCapabilitiesOverride | None = None,
    streaming: bool | None = None,
    include_sub_agent_streaming_events: bool | None = None,     # wire default True
    mcp_servers: dict[str, MCPServerConfig] | None = None,
    mcp_oauth_token_storage: Literal["persistent", "in-memory"] | None = None,
    embedding_cache_storage: Literal["persistent", "in-memory"] | None = None,
    custom_agents: list[CustomAgentConfig] | None = None,
    default_agent: DefaultAgentConfig | dict[str, Any] | None = None,
    agent: str | None = None,
    config_directory: str | None = None,
    enable_config_discovery: bool | None = None,
    skip_embedding_retrieval: bool | None = None,
    organization_custom_instructions: str | None = None,
    enable_on_demand_instruction_discovery: bool | None = None,
    enable_file_hooks: bool | None = None,
    enable_host_git_operations: bool | None = None,
    enable_session_store: bool | None = None,
    enable_skills: bool | None = None,
    skill_directories: list[str] | None = None,
    plugin_directories: list[str] | None = None,
    instruction_directories: list[str] | None = None,
    disabled_skills: list[str] | None = None,
    infinite_sessions: InfiniteSessionConfig | None = None,
    large_output: LargeToolOutputConfig | None = None,
    memory: MemoryConfiguration | None = None,
    on_event: Callable[[SessionEvent], None] | None = None,
    commands: list[CommandDefinition] | None = None,
    on_elicitation_request: ElicitationHandler | None = None,
    on_mcp_auth_request: McpAuthHandler | None = None,
    enable_mcp_apps: bool = False,                               # NOTE: bool, not None
    on_exit_plan_mode_request: ExitPlanModeHandler | None = None,
    on_auto_mode_switch_request: AutoModeSwitchHandler | None = None,
    create_session_fs_handler: CreateSessionFsHandler | None = None,
    github_token: str | None = None,
    remote_session: RemoteSessionMode | None = None,             # Enum: EXPORT/OFF/ON
    cloud: CloudSessionOptions | None = None,
    canvases: list[CanvasDeclaration] | None = None,
    request_canvas_renderer: bool | None = None,
    request_extensions: bool | None = None,
    extension_sdk_path: str | None = None,
    extension_info: ExtensionInfo | None = None,
    canvas_provider: CanvasProviderIdentity | None = None,
    canvas_handler: CanvasHandler | None = None,
    exp_assignments: CopilotExpAssignmentResponse | None = None,
    enable_managed_settings: bool | None = None,
) -> CopilotSession:
```

`resume_session` (`client.py:2667-2743`) takes a positional `session_id: str` plus **the same keyword set**, minus `cloud`, plus `continue_pending_work: bool | None = None` and `open_canvases: list[OpenCanvasInstance] | None = None`.

### 2.1 The specifically-requested options

| Option | Type / default | Wire key | Semantics (source) |
|---|---|---|---|
| `model` | `str \| None` | `model` | Model id, e.g. `"gpt-4"`. Omitted from payload when falsy (`client.py:2276`). |
| `working_directory` | `str \| None` | `workingDirectory` | Session cwd; falsy → omitted (`client.py:2349`). |
| `streaming` | `bool \| None` | `streaming` | Only sent when not `None` (`client.py:2353`); otherwise runtime default applies. |
| `tools` | `list[Tool] \| None` | `tools` | Serialized to `{name, description, parameters?, overridesBuiltInTool?, skipPermission?, defer?, metadata?}` (`client.py:2232-2249`). |
| `system_message` | `SystemMessageConfig \| None` | `systemMessage` | Union of append/replace/customize (`session.py:243-336`). Callable section actions are stripped to `{"action":"transform"}` and answered via a client callback (`client.py:1204-1236`). |
| `memory` | `MemoryConfiguration \| None` | `memory` | `{"enabled": bool}` (`session.py:1167`). Empty mode defaults to `{"enabled": False}`. |
| `infinite_sessions` | `InfiniteSessionConfig \| None` | `infiniteSessions` | `enabled: bool` (default True), `background_compaction_threshold: float` (0.80), `buffer_exhaustion_threshold: float` (0.95) (`session.py:1100-1118`). Manually camel-cased at `client.py:2460-2472`. |
| `skip_custom_instructions` | `bool \| None` | — | **Not on `session.create`.** Sent afterward via a second RPC `session.options.update` (`client.py:2649`, `_apply_post_create_options_patch` at `client.py:4292`, `_post_create_options_patch` at `_mode.py:279`). |
| `skip_embedding_retrieval` | `bool \| None` | `skipEmbeddingRetrieval` | Empty mode defaults to `True` (`_mode.py:196`). |
| `enable_config_discovery` | `bool \| None` | `enableConfigDiscovery` | Discovers `.mcp.json` / `.vscode/mcp.json` and skill dirs from cwd and merges with explicit values (explicit wins on collision). Custom-instruction files load regardless (`client.py:2156-2162`). |
| `available_tools` | `list[str] \| ToolSet \| None` | `availableTools` | Allowlist across built-ins + MCP + custom. Custom tools must be listed explicitly or they are hidden. Bare `"*"` rejected (`_mode.py:129`). Plain `str` rejected (`_mode.py:120`). |
| `excluded_tools` | `list[str] \| ToolSet \| None` | `excludedTools` | Denylist; ignored when `available_tools` set. SDK **always** sends `payload["toolFilterPrecedence"] = "excluded"` (`client.py:2302`). |
| `on_permission_request` | `_PermissionHandlerFn \| None` | `requestPermission: bool` | Must be callable or `ValueError` (`client.py:2227`). |
| `on_user_input_request` | `UserInputHandler \| None` | `requestUserInput: true` | Enables the `ask_user` tool path. |
| `on_event` | `Callable[[SessionEvent], None] \| None` | — | Local only; registered via `session.on(on_event)` (`client.py:2561`). |

### 2.2 MCP servers, tool sets, timeouts, turns, reasoning, temperature, context

- **MCP servers** — `mcp_servers: dict[str, MCPServerConfig]` → `mcpServers`. `_mcp_servers_to_wire` (`client.py:286-299`) renames only `working_directory` → `cwd`; all other keys pass through verbatim. Related: `mcp_oauth_token_storage` (default `"in-memory"` for multitenant safety), `on_mcp_auth_request`, `enable_mcp_apps`, `enable_config_discovery`.
- **Tool sets** — `available_tools` / `excluded_tools` accept a `ToolSet` builder (`_mode.py:36`); `tool_search: ToolSearchConfig` controls deferral; `default_agent: {"excluded_tools": [...]}`; `custom_agents[].tools`; `excluded_builtin_agents`.
- **Session resume** — no option on `create_session`; a separate `resume_session()` method (see §3).
- **Forking / cloning** — no `create_session` option. Raw RPC only: `client.rpc.sessions.fork(...)` (see §3.3).
- **Timeouts** — there is **no per-session timeout option**. Timeouts exist at three other layers:
  - client-level `session_idle_timeout_seconds` → `--session-idle-timeout` on the CLI process (`client.py:3892`), server-wide idle cleanup.
  - per-RPC: every generated `SessionRpc`/`ServerRpc` method takes `*, timeout: float | None = None`; `JsonRpcClient.request` defaults to `timeout=None` = **wait forever** (`_jsonrpc.py:138-193`).
  - `send_and_wait(timeout=60.0)` — a client-side wait only.
  - MCP servers have their own `timeout: int` (milliseconds) per server config.
- **Max turns / iterations** — **does not exist** anywhere in the SDK. The nearest analogues are `session_limits: {"max_ai_credits": float}` (experimental, `session.py:1121`) and `infinite_sessions` compaction thresholds.
- **Reasoning effort** — `reasoning_effort: Literal["low","medium","high","xhigh"]`, plus `reasoning_summary: Literal["none","concise","detailed"]`. Also per-custom-agent: `CustomAgentConfig.reasoning_effort` (`session.py:1085`). Changeable mid-session via `session.set_model(...)`.
- **Temperature** — **not exposed**. Grep across the package finds no `temperature`, `top_p`, or `top_k` parameter. Sampling knobs are limited to reasoning effort / summary / verbosity (`Verbosity` appears only in read-only event payloads and `SessionUpdateOptionsParams.verbosity`).
- **Context** — `context_tier: Literal["default","long_context"]`; `ProviderConfig.max_prompt_tokens` / `max_output_tokens`; `ProviderModelConfig.max_context_window_tokens`; `model_capabilities: ModelCapabilitiesOverride` (`session.py:129`) with nested `ModelLimitsOverride` / `ModelSupportsOverride` / `ModelVisionLimitsOverride`; `infinite_sessions` compaction; `large_output: LargeToolOutputConfig` (`enabled`, `max_size_bytes` default 50 KB, `output_directory`).

### 2.3 Wire payload construction order (`client.py:2275-2513`)

Unconditional keys the SDK always sets: `toolFilterPrecedence="excluded"`, `requestPermission=bool(handler)`, `requestElicitation=bool(handler)`, `requestExitPlanMode`, `requestAutoModeSwitch`, `includeSubAgentStreamingEvents` (defaults `True`), `envValueMode="direct"`, `sessionId` (client-generated UUID unless `cloud` and no explicit id), plus W3C trace context via `get_trace_context()`.

Non-cloud sessions are **registered locally before the RPC** so `sessionFs.*` callbacks issued during `session.create` processing route correctly (`client.py:2580-2586`). Cloud sessions register inline from the reader thread via `on_response_inline` (`client.py:2598-2611`).

---

## 3. Session reuse, resume, history

### 3.1 Resume / reattach

`CopilotClient.resume_session(session_id: str, *, ...)` — `client.py:2667`. Issues `session.resume` (`client.py:3200`), rehydrates `workspace_path`, `capabilities`, `openCanvases`. It re-registers the full local handler set, so **you must re-pass `tools`, `hooks`, `on_permission_request`, `commands`, `on_event`** — none of that survives across processes.

There is **no `get_session()`**. `_get_session(session_id)` (`client.py:4380`) is private and only looks in the in-memory dict. Discovery helpers instead:

```python
await client.list_sessions(SessionListFilter(repository="owner/repo"))  # client.py:3370
await client.get_session_metadata(session_id)                          # client.py:3405
await client.get_last_session_id()                                     # client.py:3468
```

`SessionMetadata`: `session_id, start_time: datetime, modified_time: datetime, is_remote: bool, summary: str|None, context: SessionContext|None` (`client.py:1008`).

Raw RPC alternative: `client.rpc.sessions.open(SessionOpenParams)` — *"Creates or resumes a local session"* (`generated/rpc.py:28216`); `client.rpc.sessions.connect(...)` for remote sessions.

### 3.2 Reusing one session for multiple prompts

**Yes.** `send()` is a plain `session.send` RPC (`session.py:1520-1587`) with no once-only guard, and history lives in the runtime session. `send_and_wait` is a thin wrapper that subscribes, sends, and waits for `SessionIdleData`.

```python
session = await client.create_session(...)
await session.send_and_wait("first task")
await session.send_and_wait("second task")   # sees the first turn's history
```

Delivery control: `mode: Literal["enqueue","immediate"]`. The lower-level `session.rpc.send_messages(SendMessagesRequest(messages=[...]))` appends N user messages and runs **exactly one** turn over the result; an empty list runs a turn over existing history with no new user message (`generated/rpc.py:29721`). `SendRequest` also exposes `billable`, `prepend`, `required_tool`, `source`, `wait`, which `session.send()` does not surface.

`await session.get_events() -> list[SessionEvent]` (`session.py:2768`) replays the whole history via `session.getMessages`.

### 3.3 Clearing history / forking

**There is no `clear()`, `reset()`, `fork()`, or `clone()` on `CopilotClient` or `CopilotSession`.** What exists:

```python
# Truncate: removes the given event AND all later events.  generated/rpc.py:29535
await session.rpc.history.truncate(HistoryTruncateRequest(event_id="..."))

# Compact: LLM-summarize history to reduce context.        generated/rpc.py:29529
await session.rpc.history.compact(HistoryCompactRequest(custom_instructions=None))
await session.rpc.history.cancel_background_compaction()
await session.rpc.history.abort_manual_compaction()
await session.rpc.history.summarize_for_handoff()          # -> markdown summary

# Pending message queue (NOT history).                     generated/rpc.py:29568
await session.rpc.queue.clear()
await session.rpc.queue.pending_items()
await session.rpc.queue.remove_most_recent()

# Fork: server-side clone of persisted history.            generated/rpc.py:28221
res = await client.rpc.sessions.fork(
    SessionsForkRequest(session_id=src_id, name="branch-a", to_event_id=None)
)
# SessionsForkResult(session_id: str, name: str | None)
forked = await client.resume_session(res.session_id, ...)
```

`SessionsForkRequest` fields (`generated/rpc.py:8592`): `session_id` (source), `name` (optional label), `to_event_id` (*"the fork includes only events before this ID"*).

Practical "clear history": either `client.delete_session(id)` then `create_session()`, or `history.truncate` to the earliest event id from `get_events()`. Fork + truncate is the closest thing to a branch-and-reset.

Also available: `await session.rpc.suspend()` — *"Suspends the session while preserving persisted state for later resume"* (`generated/rpc.py:29711`).

---

## 4. Latency levers

### 4.1 Is `create_session` a network call, a local RPC, or both?

**From the SDK's side it is purely local RPC**: `await self._client.request("session.create", payload)` (`client.py:2609`) over stdio pipes, a loopback TCP socket, or the in-process FFI C ABI. No `http`/`requests`/`aiohttp` call exists in `client.py`.

**From the runtime's side it can be both.** The `session.create` handler does bootstrap work that reaches the network depending on the options you pass, and the RPC does not return until that work finishes. The docstrings name the network-touching ones explicitly:

- `enable_managed_settings=True` → *"the runtime self-fetches enterprise managed settings … at session bootstrap"* (`client.py:2201`).
- `exp_assignments` → *"When absent, the session does not block on ExP"* (`client.py:2196`) — i.e. when the runtime fetches ExP itself, session creation **does** block on it.
- `mcp_servers` — HTTP/SSE servers connect and list tools; stdio servers are spawned as child processes.
- `enable_config_discovery=True` — filesystem scans of the working directory.
- Embedding retrieval, skills, plugins, custom instructions, session store — all resolved at create time.

### 4.2 Does a session hold a subprocess?

**No.** The subprocess is owned by the *client* (`self._cli_process`, `client.py:1522`). All sessions from one client are logical objects inside that single runtime process (`self._sessions: dict[str, CopilotSession]`, `client.py:1525`). `CopilotSession.__init__` (`session.py:1425`) allocates only Python state — handler dicts and locks.

Indirect subprocesses: each **stdio MCP server** (`MCPStdioServerConfig.command`) spawns a child *of the runtime*, per session that configures it. That is the dominant per-session process cost.

### 4.3 Levers, ranked by expected impact

**Transport / process level**

1. Run **one long-lived runtime** and attach with `RuntimeConnection.for_uri(...)` — `_is_external_server=True` skips process spawn entirely (`client.py:1466, 1713`).
2. `RuntimeConnection.for_inprocess()` — no subprocess, no pipes. Experimental; rejects `env`/`telemetry`/`working_directory`.
3. Pre-warm the binary cache (`python -m copilot download-runtime`) or pin `COPILOT_CLI_PATH` so the constructor never downloads.
4. Call `await client.start()` once at boot; reuse the client for every session (`start()` early-returns when connected).
5. Prefer stdio over TCP — TCP adds a stdout scan for the port line, bounded at 10 s (`client.py:4025`).

**Session-create payload level** (each removes runtime bootstrap work)

| Option | Value | Removes |
|---|---|---|
| `enable_config_discovery` | `False` | `.mcp.json` / `.vscode/mcp.json` / skill-dir scanning |
| `skip_embedding_retrieval` | `True` | embedding index build/query |
| `enable_skills` | `False` | skill discovery + loading |
| `enable_session_store` | `False` | cross-session store init |
| `enable_file_hooks` | `False` | `.github/hooks/` scan |
| `enable_on_demand_instruction_discovery` | `False` | instruction-file discovery |
| `enable_host_git_operations` | `False` | git probes on the host FS |
| `enable_session_telemetry` | `False` | telemetry pipeline |
| `memory` | `{"enabled": False}` | memory read/write |
| `enable_managed_settings` | leave **unset** | a synchronous enterprise-settings fetch |
| `exp_assignments` | supply your own, or leave unset | ExP blocking (docstring: absent ⇒ does not block) |
| `mcp_servers` | `{}` or minimal | MCP server startup / tool listing |
| `available_tools` | narrow `ToolSet` | tool-catalog assembly + prompt size |
| `tool_search` | `{"enabled": True, "defer_threshold": N}` | up-front tool definitions in the prompt |
| `embedding_cache_storage` | `"in-memory"` | disk cache setup |
| `mcp_oauth_token_storage` | `"in-memory"` | OS keychain probe |
| `disabled_skills`, `excluded_builtin_agents`, `plugin_directories=[]` | — | loading work |

Setting `mode="empty"` on the client applies most of these restrictive defaults automatically (`_mode.py:188-276`) but requires `base_directory`/`session_fs`/URI connection and a non-`None` `available_tools` (`_mode.py:319-347`).

**Extra round-trips to avoid**

- Passing **any** of `skip_custom_instructions`, `custom_agents_local_only`, `coauthor_enabled`, `manage_schedule_enabled` triggers a **second** RPC, `session.options.update`, after `session.create` (`client.py:2649`; patch builder `_mode.py:279`). In `mode="empty"` that patch is unconditional.
- Passing `on_mcp_auth_request` triggers a **third** RPC, `session.eventLog.registerInterest` (`client.py:2626-2630`).
- Registering a custom `tool_search_tool` override causes a `tools.getCurrentMetadata` round trip on **every** tool-search invocation (`session.py:1970-1976`).

**First-token latency**

- `streaming=True` → `assistant.message_delta` events (see §5). This is the only way to surface partial text.
- `include_sub_agent_streaming_events=False` cuts sub-agent delta volume (default is `True`, `client.py:2357`).
- `reasoning_effort="low"` and `reasoning_summary="none"`.
- `context_tier="default"` rather than `"long_context"`.
- Supply `on_list_models` to skip the `models.list` call; otherwise rely on the per-client cache.
- Smaller prompts: `system_message` in `"customize"` mode removing `environment_context` / `tool_instructions` sections; `available_tools` allowlist; `default_agent={"excluded_tools": [...]}`.
- `capi={"enable_web_socket_responses": True}` (default when the model advertises `ws:/responses`) keeps a persistent socket; set `False` only behind WebSocket-hostile proxies.
- `AssistantUsageData` reports `time_to_first_token: timedelta` and `inter_token_latency: timedelta` — use these to measure rather than guess.

---

## 5. Streaming and events

### 5.1 Envelope — `generated/session_events.py`

```python
@dataclass
class SessionEvent:
    data: SessionEventData          # 115-member union
    id: UUID
    timestamp: datetime
    type: SessionEventType          # Enum, 113 members
    agent_id: str | None = None     # set for sub-agent events
    ephemeral: bool | None = None
    parent_id: UUID | None = None
    raw_type: str | None = None
```

Subscribe with `session.on(handler) -> unsubscribe` (`session.py:1714`) or `create_session(on_event=...)`. Handlers are **synchronous callables** dispatched from the JSON-RPC reader path; there is no async handler support. `session_event_from_dict` / `session_event_to_dict` are the (de)serializers.

### 5.2 Token-level streaming

**Yes** — `assistant.message_delta` carries text deltas:

```python
@dataclass
class AssistantMessageDeltaData:
    delta_content: str
    message_id: str
    parent_tool_call_id: str | None = None
```

Recipe:

```python
def on_evt(e: SessionEvent) -> None:
    match e.data:
        case AssistantMessageStartData() as d:   sys.stdout.write("")           # message_id, phase
        case AssistantMessageDeltaData() as d:   sys.stdout.write(d.delta_content)
        case AssistantReasoningDeltaData() as d: ...                            # reasoning tokens
        case AssistantMessageData() as d:        final_text = d.content         # complete message
        case SessionIdleData():                  done.set()

session = await client.create_session(streaming=True, on_event=on_evt, ...)
```

Ordering per turn: `assistant.turn_start` → `model.call_start` → `assistant.message_start` → N × `assistant.message_delta` → `assistant.message` → `assistant.usage` → `assistant.turn_end` → `session.idle`.

Other delta events: `assistant.reasoning_delta` (`AssistantReasoningDeltaData(delta_content, reasoning_id)`), `assistant.tool_call_delta` (`AssistantToolCallDeltaData(input_delta, tool_call_id, tool_name?, tool_type?)` — streams tool-call JSON arguments), `assistant.streaming_delta` (`AssistantStreamingDeltaData(total_response_size_bytes)` — a byte counter only, no text), `tool.execution_partial_result` (`ToolExecutionPartialResultData(partial_output, tool_call_id)`).

### 5.3 Every `*Data` class in `session_events.py` (114 classes)

Format: `field: type` — trailing `= None` means optional.

**Session lifecycle**

- `SessionStartData`: `copilot_version: str`, `producer: str`, `session_id: str`, `start_time: datetime`, `version: int`, `already_in_use=None`, `context: WorkingDirectoryContext=None`, `context_tier=None`, `detached_from_spawning_parent_session_id=None`, `reasoning_effort=None`, `reasoning_summary=None`, `remote_steerable=None`, `selected_model=None`, `session_limits: SessionLimitsConfig=None`, `verbosity=None`
- `SessionResumeData`: `event_count: int`, `resume_time: datetime`, `already_in_use=None`, `context=None`, `context_tier=None`, `continue_pending_work=None`, `events_file_size_bytes=None`, `reasoning_effort=None`, `reasoning_summary=None`, `remote_steerable=None`, `selected_model=None`, `session_limits=None`, `session_was_active=None`, `verbosity=None`
- `SessionIdleData`: `aborted: bool=None`
- `SessionErrorData`: `error_type: str`, `message: str`, `eligible_for_auto_switch=None`, `error_code=None`, `provider_call_id=None`, `service_request_id=None`, `stack=None`, `status_code=None`, `url=None`
- `SessionInfoData`: `info_type: str`, `message: str`, `tip=None`, `url=None`
- `SessionWarningData`: `message: str`, `warning_type: str`, `url=None`
- `SessionTitleChangedData`: `title: str`
- `SessionModelChangeData`: `new_model: str`, `cause=None`, `context_tier=None`, `previous_model=None`, `previous_reasoning_effort=None`, `previous_reasoning_summary=None`, `previous_verbosity=None`, `reasoning_effort=None`, `reasoning_summary=None`, `verbosity=None`
- `SessionModeChangedData`: `new_mode: SessionMode`, `previous_mode: SessionMode`
- `SessionPermissionsChangedData`: `allow_all_permissions: bool`, `previous_allow_all_permissions: bool`, `allow_all_permission_mode: PermissionAllowAllMode=None`, `previous_allow_all_permission_mode=None`
- `SessionSessionLimitsChangedData`: `session_limits: SessionLimitsConfig | None`
- `SessionPlanChangedData`: `operation: PlanChangedOperation`
- `SessionTodosChangedData`: *(no fields)*
- `SessionWorkspaceFileChangedData`: `operation: WorkspaceFileChangedOperation`, `path: str`
- `SessionContextChangedData`: `cwd: str`, `base_commit=None`, `branch=None`, `git_root=None`, `head_commit=None`, `host_type=None`, `repository=None`, `repository_host=None`
- `SessionHandoffData`: `handoff_time: datetime`, `source_type: HandoffSourceType`, `context=None`, `host=None`, `remote_session_id=None`, `repository=None`, `summary=None`
- `SessionRemoteSteerableChangedData`: `remote_steerable: bool`
- `SessionShutdownData`: `code_changes: ShutdownCodeChanges`, `model_metrics: dict[str, ShutdownModelMetric]`, `session_start_time: int`, `shutdown_type: ShutdownType`, `total_api_duration: timedelta`, `conversation_tokens=None`, `current_model=None`, `current_tokens=None`, `error_reason=None`, `events_file_size_bytes=None`, `system_tokens=None`, `token_details=None`, `tool_definitions_tokens=None`, `total_nano_aiu=None`, `_total_premium_requests=None`
- `SessionTaskCompleteData`: `success: bool=None`, `summary: str=None`

**Context / compaction / usage**

- `SessionUsageInfoData`: `current_tokens: int`, `messages_length: int`, `token_limit: int`, `conversation_tokens=None`, `is_initial=None`, `system_tokens=None`, `tool_definitions_tokens=None`
- `SessionUsageCheckpointData`: `total_nano_aiu: float`, `_model_cache_state=None`, `_total_premium_requests=None`
- `SessionCompactionStartData`: `conversation_tokens=None`, `model=None`, `system_tokens=None`, `tool_definitions_tokens=None`
- `SessionCompactionCompleteData`: `success: bool`, `checkpoint_number=None`, `checkpoint_path=None`, `compaction_tokens_used=None`, `conversation_tokens=None`, `custom_instructions=None`, `error=None`, `messages_removed=None`, `post_compaction_tokens=None`, `pre_compaction_messages_length=None`, `pre_compaction_tokens=None`, `request_id=None`, `service_request_id=None`, `status_code=None`, `summary_content=None`, `system_tokens=None`, `tokens_removed=None`, `tool_definitions_tokens=None`
- `SessionTruncationData`: `messages_removed_during_truncation: int`, `performed_by: str`, `post_truncation_messages_length: int`, `post_truncation_tokens_in_messages: int`, `pre_truncation_messages_length: int`, `pre_truncation_tokens_in_messages: int`, `token_limit: int`, `tokens_removed_during_truncation: int`
- `SessionSnapshotRewindData`: `events_removed: int`, `up_to_event_id: str`

**Scheduling / autopilot**

- `SessionScheduleCreatedData`: `id: int`, `prompt: str`, `at=None`, `cron=None`, `display_prompt=None`, `interval: timedelta=None`, `recurring=None`, `self_paced=None`, `tz=None`
- `SessionScheduleCancelledData`: `id: int`
- `SessionScheduleRearmedData`: `id: int`, `next_run_at: int`
- `SessionAutopilotObjectiveChangedData`: `operation: AutopilotObjectiveChangedOperation`, `id=None`, `status=None`

**User / assistant / model**

- `UserMessageData`: `content: str`, `agent_mode=None`, `attachments: list[Attachment]=None`, `delivery=None`, `interaction_id=None`, `is_autopilot_continuation=None`, `native_document_path_fallback_paths=None`, `parent_agent_task_id=None`, `source=None`, `supported_native_document_mime_types=None`, `transformed_content=None`
- `PendingMessagesModifiedData`: *(no fields)*
- `AssistantTurnStartData`: `turn_id: str`, `interaction_id=None`, `model=None`
- `AssistantTurnRetryData`: `turn_id: str`, `model=None`, `reason=None`
- `AssistantTurnEndData`: `turn_id: str`, `model=None`
- `AssistantIntentData`: `intent: str`
- `AssistantServerToolProgressData`: `kind: str`, `output_index: int`, `status: str`
- `AssistantReasoningData`: `content: str`, `reasoning_id: str`
- **`AssistantReasoningDeltaData`**: `delta_content: str`, `reasoning_id: str`
- **`AssistantToolCallDeltaData`**: `input_delta: str`, `tool_call_id: str`, `tool_name=None`, `tool_type=None`
- **`AssistantStreamingDeltaData`**: `total_response_size_bytes: int`
- **`AssistantMessageStartData`**: `message_id: str`, `phase=None`
- **`AssistantMessageDeltaData`**: `delta_content: str`, `message_id: str`, `parent_tool_call_id=None`
- `AssistantMessageData`: `content: str`, `message_id: str`, `api_call_id=None`, `citations=None`, `client_request_id=None`, `encrypted_content=None`, `interaction_id=None`, `model=None`, `output_tokens=None`, `parent_tool_call_id=None`, `phase=None`, `reasoning_opaque=None`, `reasoning_text=None`, `reasoning_wire_field=None`, `request_id=None`, `server_tools=None`, `service_request_id=None`, `tool_requests: list[AssistantMessageToolRequest]=None`, `turn_id=None`
- `AssistantIdleData`: `aborted: bool=None`
- `AssistantUsageData`: `model: str`, `api_call_id=None`, `api_endpoint=None`, `cache_expires_at=None`, `cache_read_tokens=None`, `cache_write_tokens=None`, `content_filter_triggered=None`, `copilot_usage=None`, `cost: float=None`, `duration: timedelta=None`, `finish_reason=None`, `initiator=None`, `input_tokens=None`, **`inter_token_latency: timedelta=None`**, `output_tokens=None`, `parent_tool_call_id=None`, `provider_call_id=None`, `_quota_snapshots=None`, `reasoning_effort=None`, `reasoning_tokens=None`, `service_request_id=None`, **`time_to_first_token: timedelta=None`**
- `ModelCallStartData`: `turn_id: str`, `model=None`
- `ModelCallFailureData`: `source: ModelCallFailureSource`, `api_call_id=None`, `api_endpoint=None`, `bad_request_kind=None`, `duration=None`, `error_code=None`, `error_message=None`, `error_type=None`, `failure_kind=None`, `initiator=None`, `is_auto=None`, `is_byok=None`, `max_output_tokens=None`, `max_prompt_tokens=None`, `model=None`, `provider_call_id=None`, `_quota_snapshots=None`, `reasoning_effort=None`, `request_fingerprint=None`, `service_request_id=None`, `status_code=None`, `transport=None`
- `AbortData`: `reason: AbortReason`

**Tools / skills / sub-agents**

- `ToolUserRequestedData`: `tool_call_id: str`, `tool_name: str`, `arguments: Any=None`
- `ToolExecutionStartData`: `tool_call_id: str`, `tool_name: str`, `arguments=None`, `display_verbatim=None`, `mcp_server_name=None`, `mcp_tool_name=None`, `model=None`, `parent_tool_call_id=None`, `shell_tool_info=None`, `tool_description=None`, `turn_id=None`
- `ToolExecutionPartialResultData`: `partial_output: str`, `tool_call_id: str`
- `ToolExecutionProgressData`: `progress_message: str`, `tool_call_id: str`
- `ToolExecutionCompleteData`: `success: bool`, `tool_call_id: str`, `error=None`, `interaction_id=None`, `is_user_requested=None`, `mcp_meta=None`, `model=None`, `parent_tool_call_id=None`, `result: ToolExecutionCompleteResult=None`, `sandboxed=None`, `tool_description=None`, `tool_telemetry=None`, `turn_id=None`
- `ToolSearchActivatedData`: `strategy: str`, `tool_names: list[str]`
- `SkillInvokedData`: `content: str`, `name: str`, `path: str`, `allowed_tools=None`, `description=None`, `model=None`, `plugin_name=None`, `plugin_version=None`, `source=None`, `trigger=None`
- `SubagentStartedData`: `agent_description: str`, `agent_display_name: str`, `agent_name: str`, `tool_call_id: str`, `model=None`
- `SubagentCompletedData`: `agent_display_name: str`, `agent_name: str`, `tool_call_id: str`, `duration=None`, `model=None`, `total_tokens=None`, `total_tool_calls=None`
- `SubagentFailedData`: `agent_display_name: str`, `agent_name: str`, `error: str`, `tool_call_id: str`, `duration=None`, `model=None`, `total_tokens=None`, `total_tool_calls=None`
- `SubagentSelectedData`: `agent_display_name: str`, `agent_name: str`, `tools: list[str] | None`
- `SubagentDeselectedData`: *(no fields)*

**Hooks**

- `HookStartData`: `hook_invocation_id: str`, `hook_type: str`, `input: Any=None`
- `HookEndData`: `hook_invocation_id: str`, `hook_type: str`, `success: bool`, `error: HookEndError=None`, `output: Any=None`
- `HookProgressData`: `message: str`, `temporary: bool=None`

**Requests routed back to the SDK client**

- `PermissionRequestedData`: `permission_request: PermissionRequest`, `request_id: str`, `prompt_request: PermissionPromptRequest=None`, `resolved_by_hook: bool=None`
- `PermissionCompletedData`: `request_id: str`, `result: PermissionResult`, `tool_call_id=None`
- `UserInputRequestedData`: `question: str`, `request_id: str`, `allow_freeform=None`, `choices: list[str]=None`, `tool_call_id=None`
- `UserInputCompletedData`: `request_id: str`, `answer=None`, `was_freeform=None`
- `ElicitationRequestedData`: `message: str`, `request_id: str`, `elicitation_source=None`, `mode=None`, `requested_schema=None`, `tool_call_id=None`, `url=None`
- `ElicitationCompletedData`: `request_id: str`, `action=None`, `content: dict=None`
- `SamplingRequestedData`: `mcp_request_id: Any`, `request_id: str`, `server_name: str`
- `SamplingCompletedData`: `request_id: str`
- `ExternalToolRequestedData`: `request_id: str`, `session_id: str`, `tool_call_id: str`, `tool_name: str`, `arguments: Any=None`, `traceparent=None`, `tracestate=None`, `working_directory=None`
- `ExternalToolCompletedData`: `request_id: str`
- `CommandQueuedData`: `command: str`, `request_id: str`
- `CommandExecuteData`: `args: str`, `command: str`, `command_name: str`, `request_id: str`
- `CommandCompletedData`: `request_id: str`
- `CommandsChangedData`: `commands: list[CommandsChangedCommand]`
- `AutoModeSwitchRequestedData`: `request_id: str`, `error_code=None`, `retry_after_seconds=None`
- `AutoModeSwitchCompletedData`: `request_id: str`, `response: AutoModeSwitchResponse`
- `SessionLimitsExhaustedRequestedData`: `max_ai_credits: float`, `request_id: str`, `used_ai_credits: float`
- `SessionLimitsExhaustedCompletedData`: `request_id: str`, `response: SessionLimitsExhaustedResponse`
- `ExitPlanModeRequestedData`: `actions: list[ExitPlanModeAction]`, `plan_content: str`, `recommended_action: ExitPlanModeAction`, `request_id: str`, `summary: str`
- `ExitPlanModeCompletedData`: `request_id: str`, `approved=None`, `auto_approve_edits=None`, `feedback=None`, `selected_action=None`

**MCP**

- `McpOauthRequiredData`: `reason: McpOauthRequestReason`, `request_id: str`, `server_name: str`, `server_url: str`, `http_response=None`, `resource_metadata=None`, `static_client_config=None`, `www_authenticate_params=None`
- `McpOauthCompletedData`: `outcome: McpOauthCompletionOutcome`, `request_id: str`
- `McpHeadersRefreshRequiredData`: `reason`, `request_id: str`, `server_name: str`, `server_url: str`
- `McpHeadersRefreshCompletedData`: `outcome`, `request_id: str`
- `McpToolsListChangedData` / `McpResourcesListChangedData` / `McpPromptsListChangedData`: `server_name: str`
- `McpAppToolCallCompleteData`: `duration_ms: float`, `server_name: str`, `success: bool`, `tool_name: str`, `arguments=None`, `error=None`, `result=None`, `tool_meta=None`
- `SessionMcpServersLoadedData`: `servers: list[McpServersLoadedServer]`
- `SessionMcpServerStatusChangedData`: `server_name: str`, `status: McpServerStatus`, `error=None`

**Registry / config / capabilities**

- `SessionToolsUpdatedData`: `model: str`
- `SessionSkillsLoadedData`: `skills: list[SkillsLoadedSkill]`
- `SessionCustomAgentsUpdatedData`: `agents`, `errors: list[str]`, `warnings: list[str]`
- `SessionExtensionsLoadedData`: `extensions: list[ExtensionsLoadedExtension]`
- `SessionBackgroundTasksChangedData`: *(no fields)*
- `CapabilitiesChangedData`: `ui: CapabilitiesChangedUI=None`
- `SessionAutoModeResolvedData`: `chosen_model: str`, `candidate_models=None`, `category_scores=None`, `confidence=None`, `predicted_label=None`, `reasoning_bucket=None`
- `SessionManagedSettingsResolvedData`: `bypass_permissions_disabled: bool`, `device_managed: bool`, `fail_closed: bool`, `managed_keys: list[str]`, `server_managed: bool`, `source`, `settings: Any=None`
- `SessionManagedSettingsEnforcedData`: `action`, `fail_closed: bool`, `message: str`, `setting: str`, `escalation=None`

**System / assets / canvas / misc**

- `SystemMessageData`: `content: str`, `role: SystemMessageRole`, `metadata=None`, `name=None`
- `SystemNotificationData`: `content: str`, `kind: SystemNotification`
- `SessionBinaryAssetData`: `asset_id: str`, `byte_length: int`, `data: str`, `mime_type: str`, `type: BinaryAssetType`, `description=None`, `metadata=None`
- `SessionCustomNotificationData`: `name: str`, `payload: Any`, `source: str`, `subject=None`, `version=None`
- `SessionCanvasOpenedData`: `canvas_id: str`, `extension_id: str`, `instance_id: str`, `extension_name=None`, `icon=None`, `input=None`, `status=None`, `title=None`, `url=None`
- `SessionCanvasClosedData` / `SessionCanvasUnavailableData` / `SessionCanvasRemovedData`: `canvas_id: str`, `extension_id: str`, `instance_id: str`
- `SessionCanvasRecordedData`: `canvas_id: str`, `extension_id: str`, `instance_id: str`, `input=None`, `title=None`
- `SessionCanvasRegistryChangedData`: `canvases: list[CanvasRegistryChangedCanvas]`
- `SessionExtensionsAttachmentsPushedData`: `attachments: list[Attachment]`
- `RawSessionEventData`: `raw: Any` — fallback for unrecognized payloads (`SessionEventType.UNKNOWN = "unknown"`)
- `Data` — *"Backward-compatible shim for manually constructed event payloads"* (`generated/session_events.py:306`), attribute bag, not a dataclass

`SessionEventType` has 114 enum members (including `UNKNOWN = "unknown"`); `SessionEventData` is a 115-member union (114 `*Data` classes + `Data`).

---

## 6. MCP / connectors

### 6.1 Config types — `session.py:1038-1060`

```python
class MCPStdioServerConfig(TypedDict, total=False):
    tools: list[str]                                   # [] = none, ["*"] = all
    type: NotRequired[Literal["local", "stdio"]]
    timeout: NotRequired[int]                          # milliseconds
    command: str
    args: NotRequired[list[str]]
    env: NotRequired[dict[str, str]]
    working_directory: NotRequired[str]                # -> wire key "cwd"

class MCPHTTPServerConfig(TypedDict, total=False):
    tools: list[str]
    type: Literal["http", "sse"]
    timeout: NotRequired[int]
    url: str
    headers: NotRequired[dict[str, str]]

MCPServerConfig = MCPStdioServerConfig | MCPHTTPServerConfig
```

Wire conversion (`client.py:286-299`) only renames `working_directory` → `cwd`; **all other keys pass through unchanged**, so `tools`, `type`, `timeout`, `command`, `args`, `env`, `url`, `headers` are already the wire names.

### 6.2 `ToolSearchConfig` — `session.py:1145-1165`

```python
class ToolSearchConfig(TypedDict, total=False):
    enabled: bool
    defer_threshold: int      # wire: deferThreshold
```

Docstring: *"When the total tool count exceeds the deferral threshold, MCP and external tools are marked as deferred and surfaced through the built-in `tool_search_tool`."* Override the search tool itself by registering a `Tool` named `tool_search_tool` with `overrides_built_in_tool=True`; that handler receives `ToolInvocation.available_tools: list[CurrentToolMetadata]` (populated only for that tool — `tools.py:56-63`, `session.py:1965-1976`). Customize in-prompt guidance via the `tool_instructions` system-message section.

`CurrentToolMetadata` (`generated/rpc.py`): `description: str`, `name: str`, `defer_loading: bool|None`, `input_schema: dict|None`, `mcp_server_name: str|None`, `mcp_tool_name: str|None`, `namespaced_name: str|None`.

### 6.3 `ToolSet` and `BUILTIN_TOOLS_ISOLATED` — `_mode.py:36-107`

```python
class ToolSet:
    def add_builtin(self, name: str | Iterable[str]) -> ToolSet   # -> "builtin:<name>"
    def add_custom(self, name: str) -> ToolSet                    # -> "custom:<name>"
    def add_mcp(self, tool_name: str) -> ToolSet                  # -> "mcp:<name>"
    def to_list(self) -> list[str]
    def __iter__(self); def __len__(self)

BUILTIN_TOOLS_ISOLATED: list[str] = [
    "ask_user", "task_complete", "exit_plan_mode", "task", "read_agent",
    "write_agent", "list_agents", "send_inbox", "context_board", "skill",
]
```

Names must match `^[a-zA-Z0-9_-]+$` or be `"*"`. A bare `"*"` entry in a filter list is rejected — you must source-qualify (`builtin:*` / `mcp:*` / `custom:*`). Classification is decided by the runtime at registration time, not by name parsing.

### 6.4 `McpAuthHandler` — `session.py:384-442`

```python
class McpAuthRequest(TypedDict, total=False):
    requestId: Required[str]; serverName: Required[str]; serverUrl: Required[str]
    reason: Required[Literal["initial", "refresh", "reauth", "upscope"]]
    wwwAuthenticateParams: McpAuthWwwAuthenticateParams   # resourceMetadataUrl, scope, error
    resourceMetadata: str
    staticClientConfig: McpAuthStaticClientConfig         # clientId (req), clientSecret, grantType, publicClient

class McpAuthToken(TypedDict, total=False):
    accessToken: Required[str]; tokenType: str; expiresIn: int

class McpAuthResult(TypedDict, total=False):
    kind: Required[Literal["token", "cancelled"]]
    accessToken: str; tokenType: str; expiresIn: int

class McpAuthContext(TypedDict): sessionId: str

McpAuthHandler = Callable[[McpAuthRequest, McpAuthContext],
                          McpAuthResult | McpAuthToken | None
                          | Awaitable[McpAuthResult | McpAuthToken | None]]
```

Passing `on_mcp_auth_request` also issues `session.eventLog.registerInterest` for `mcp.oauth_required` (`client.py:2626`). If the runtime raises an OAuth request and no handler is registered, the SDK logs a warning and drops it (`session.py:1846-1853`).

### 6.5 Attaching a Slack / Notion MCP — exact code shape

```python
from copilot import CopilotClient, PermissionHandler, ToolSet

client = CopilotClient()
await client.start()

session = await client.create_session(
    model="gpt-5",
    on_permission_request=PermissionHandler.approve_all,
    streaming=True,
    mcp_servers={
        # remote / hosted connector
        "slack": {
            "type": "http",
            "url": "https://mcp.slack.example/mcp",
            "headers": {"Authorization": f"Bearer {slack_token}"},
            "tools": ["*"],
            "timeout": 30_000,
        },
        # local stdio connector
        "notion": {
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "@notionhq/notion-mcp-server"],
            "env": {"NOTION_TOKEN": notion_token},
            "working_directory": "/tmp",     # -> wire "cwd"
            "tools": ["search", "fetch"],    # allowlist within the server
            "timeout": 30_000,
        },
    },
    mcp_oauth_token_storage="in-memory",     # or "persistent" (OS keychain)
    on_mcp_auth_request=my_mcp_auth_handler, # only if the server uses OAuth
    enable_config_discovery=False,           # don't also merge .mcp.json
    available_tools=(ToolSet()
                     .add_builtin(["bash", "str_replace_editor"])
                     .add_mcp("*")
                     .add_custom("*")),
    tool_search={"enabled": True, "defer_threshold": 40},
)
```

Runtime management of the same servers (`generated/rpc.py:28954-29034`):

```python
await session.rpc.mcp.list()
await session.rpc.mcp.list_tools(MCPListToolsRequest(server_name="slack"))
await session.rpc.mcp.enable(...) / .disable(...) / .reload()
await session.rpc.mcp.start_server(...) / .restart_server(...) / .stop_server(...)
await session.rpc.mcp.is_server_running(...)
await session.rpc.mcp_resources.read(...) / .list(...) / .list_templates(...)
```

Relevant events to watch: `session.mcp_servers_loaded`, `session.mcp_server_status_changed`, `mcp.tools.list_changed`, `mcp.oauth_required`.

---

## 7. Custom tools

### 7.1 Types — `tools.py:21-78`

```python
ToolResultType = Literal["success", "failure", "rejected", "denied", "timeout"]

@dataclass
class ToolBinaryResult:
    data: str = ""                                   # base64
    mime_type: str = ""
    type: Literal["image", "resource"] = "image"
    description: str = ""

@dataclass
class ToolResult:
    text_result_for_llm: str = ""
    result_type: ToolResultType = "success"
    error: str | None = None
    binary_results_for_llm: list[ToolBinaryResult] | None = None
    session_log: str | None = None
    tool_telemetry: dict[str, Any] | None = None
    tool_references: list[str] | None = None
    _from_exception: bool = field(default=False, repr=False)

@dataclass
class ToolInvocation:
    session_id: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    arguments: Any = None
    available_tools: list[CurrentToolMetadata] | None = None   # only for tool_search_tool

ToolHandler = Callable[[ToolInvocation], ToolResult | Awaitable[ToolResult]]

@dataclass
class Tool:
    name: str
    description: str
    handler: ToolHandler | None = None
    parameters: dict[str, Any] | None = None          # JSON Schema
    overrides_built_in_tool: bool = False
    skip_permission: bool = False
    defer: Literal["auto", "never"] | None = None
    metadata: dict[str, Any] | None = None
```

### 7.2 `define_tool` — `tools.py:128-138` (3 overloads at 85/98/113)

```python
def define_tool(
    name: str | None = None,
    *,
    description: str | None = None,
    handler: Callable[[Any, ToolInvocation], Any] | None = None,
    params_type: type[BaseModel] | None = None,
    overrides_built_in_tool: bool = False,
    skip_permission: bool = False,
    defer: Literal["auto", "never"] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Tool | Callable[[Callable[[Any, ToolInvocation], Any]], Tool]:
```

Handler shape is auto-detected from the signature (`tools.py:203-219`): 0 params → `fn()`; 1 param annotated `ToolInvocation` → `fn(invocation)`; 1 Pydantic param → `fn(params)`; 2 params → `fn(params, invocation)`. JSON Schema comes from `params_type.model_json_schema()`.

Return normalization (`_normalize_result`, `tools.py:319`): `None` → empty success; `str` → success with that text; `ToolResult` → passthrough; anything else → `json.dumps` (Pydantic models via `model_dump()`), raising `TypeError` on failure.

Error handling: `ValidationError` → `ToolResult(result_type="failure", text="Invalid tool arguments:\n…")`. Any other exception → `ToolResult(text_result_for_llm="Invoking this tool produced an error. Detailed information is not available.", result_type="failure", error=str(exc), _from_exception=True)`. `_from_exception=True` routes the response through the top-level `error` field so the CLI renders its standard message (`session.py:2013-2024`).

`skip_permission=True` → wire `skipPermission: true` (`client.py:2243`): the tool executes without a permission prompt.

Three usage forms:

```python
@define_tool(description="Fetch issue details")
def lookup_issue(params: LookupIssueParams) -> str: ...

tool = define_tool("lookup_issue", description="…", handler=fn, params_type=P)

tool = define_tool("lookup_issue", description="…", params_type=P)   # declaration-only, handler=None
```

### 7.3 Can a tool return an image/binary? — **Not through the normal handler path in 1.0.8.**

The wire type supports it — `ExternalToolTextResultForLlm.binary_results_for_llm: list[ExternalToolTextResultForLlmBinaryResultsForLlm]` where each entry is `{data, mime_type, type, description?, metadata?}` (`generated/rpc.py:19033`). But the Python SDK's response builder drops it:

```python
# session.py:2036-2048
await self.rpc.tools.handle_pending_tool_call(
    HandlePendingToolCallRequest(
        request_id=request_id,
        result=ExternalToolTextResultForLlm(
            text_result_for_llm=tool_result.text_result_for_llm,
            error=tool_result.error,
            result_type=tool_result.result_type,
            tool_references=tool_result.tool_references,
            tool_telemetry=tool_result.tool_telemetry,
        ),
    )
)
```

`binary_results_for_llm` and `session_log` are **never forwarded** — set them on `ToolResult` and they are silently discarded. `convert_mcp_call_tool_result` (`tools.py:362-410`) does populate `binary_results_for_llm` from MCP image/resource blocks, so any code relying on it to bridge MCP results through a custom tool loses the images too.

Workaround (verified against `_handle_broadcast_event`, `session.py:1792-1810` — with no local handler the SDK simply returns and leaves the request pending):

```python
from copilot.rpc import HandlePendingToolCallRequest, ExternalToolTextResultForLlm
from copilot.session_events import ExternalToolRequestedData

screenshot = define_tool("screenshot", description="…", params_type=P)  # handler=None

def on_evt(e):
    match e.data:
        case ExternalToolRequestedData() as d if d.tool_name == "screenshot":
            asyncio.ensure_future(session.rpc.tools.handle_pending_tool_call(
                HandlePendingToolCallRequest(
                    request_id=d.request_id,
                    result=ExternalToolTextResultForLlm(
                        text_result_for_llm="Screenshot captured.",
                        binary_results_for_llm=[{"data": b64, "mimeType": "image/png", "type": "image"}],
                    ),
                )
            ))
```

Note the richer `contents` field on the same wire type — a union covering `text`, `terminal`, `shellExit`, `image`, `audio`, `resourceLink`, `resource` — which the SDK also never populates.

---

## 8. Permissions

### 8.1 Handler contract — `session.py:343-376`

```python
@dataclass
class PermissionNoResult:
    kind: Literal["no-result"] = "no-result"     # v1 servers only; v2 rejects it

PermissionRequestResult = PermissionDecision | PermissionNoResult

_PermissionHandlerFn = Callable[
    [PermissionRequest, dict[str, str]],          # (request, {"session_id": ...})
    PermissionRequestResult | Awaitable[PermissionRequestResult],
]

class PermissionHandler:
    @staticmethod
    def approve_all(request, invocation) -> PermissionRequestResult:
        return PermissionDecisionApproveOnce()
```

`PermissionHandler` has exactly **one** helper: `approve_all`. There is no `deny_all`/`ask` helper.

Execution path (`session.py:2070-2119`): the handler runs, `PermissionNoResult` returns without responding, otherwise the decision is sent via `permissions.handlePendingPermissionRequest`. **Any exception in the handler responds `PermissionDecisionUserNotAvailable()`** — fail-closed. No handler at all → the request stays pending as an event for another client to resolve (`session.py:1832-1833`); the internal `_handle_permission_request` path returns `PermissionDecisionUserNotAvailable()` (`session.py:2499-2501`).

### 8.2 `PermissionRequest` variants — 10 classes (`generated/session_events.py`)

```python
PermissionRequest = (PermissionRequestShell | PermissionRequestWrite | PermissionRequestRead
                   | PermissionRequestMcp | PermissionRequestUrl | PermissionRequestMemory
                   | PermissionRequestCustomTool | PermissionRequestHook
                   | PermissionRequestExtensionManagement | PermissionRequestExtensionPermissionAccess)
```

| Class | Attributes |
|---|---|
| `PermissionRequestShell` | `can_offer_session_approval: bool`, `commands: list[PermissionRequestShellCommand]`, `full_command_text: str`, `has_write_file_redirection: bool`, `intention: str`, `possible_paths: list[str]`, `possible_urls: list[PermissionRequestShellPossibleUrl]`, `request_sandbox_bypass=None`, `request_sandbox_bypass_reason=None`, `tool_call_id=None`, `warning=None` |
| `PermissionRequestShellCommand` | `identifier: str`, `read_only: bool` |
| `PermissionRequestShellPossibleUrl` | `url: str` |
| `PermissionRequestWrite` | `can_offer_session_approval: bool`, `diff: str`, `file_name: str`, `intention: str`, `new_file_contents=None`, `request_sandbox_bypass=None`, `request_sandbox_bypass_reason=None`, `tool_call_id=None` |
| `PermissionRequestRead` | `intention: str`, `path: str`, `request_sandbox_bypass=None`, `request_sandbox_bypass_reason=None`, `tool_call_id=None` |
| `PermissionRequestMcp` | `read_only: bool`, `server_name: str`, `tool_name: str`, `tool_title: str`, `args: Any=None`, `tool_call_id=None` |
| `PermissionRequestUrl` | `intention: str`, `url: str`, `request_sandbox_bypass=None`, `request_sandbox_bypass_reason=None`, `tool_call_id=None` |
| `PermissionRequestMemory` | `fact: str`, `action: {STORE,VOTE}=None`, `citations=None`, `direction: {UPVOTE,DOWNVOTE}=None`, `reason=None`, `subject=None`, `tool_call_id=None` |
| `PermissionRequestCustomTool` | `tool_description: str`, `tool_name: str`, `args: Any=None`, `tool_call_id=None` |
| `PermissionRequestHook` | `tool_name: str`, `hook_message=None`, `tool_args: Any=None`, `tool_call_id=None` |
| `PermissionRequestExtensionManagement` | `operation: str`, `extension_name=None`, `tool_call_id=None` |
| `PermissionRequestExtensionPermissionAccess` | `capabilities: list[str]`, `extension_name: str`, `tool_call_id=None` |

`PermissionRequestedData.prompt_request` carries a parallel 11-member `PermissionPromptRequest` union — the UI-oriented view. It adds `PermissionPromptRequestCommands` (instead of `Shell`), `PermissionPromptRequestPath` (`access_kind: READ|SHELL|WRITE`, `paths: list[str]`), and every variant carries `auto_approval: PermissionAutoApproval | None` where `PermissionAutoApproval = {recommendation: AutoApprovalRecommendation, reason: str|None}`.

`PermissionResult` (in `PermissionCompletedData.result`) is a 9-member union: `PermissionApproved`, `PermissionApprovedForSession(approval)`, `PermissionApprovedForLocation(approval, location_key)`, `PermissionCancelled(reason?)`, `PermissionDeniedByRules(rules: list[PermissionRule])`, `PermissionDeniedNoApprovalRuleAndCouldNotRequestFromUser`, `PermissionDeniedInteractivelyByUser(feedback?, force_reject?)`, `PermissionDeniedByContentExclusionPolicy(message, path)`, `PermissionDeniedByPermissionRequestHook(interrupt?, message?)`.

### 8.3 `PermissionDecision*` in `copilot.rpc`

`PermissionDecision` is a 15-member union. The `kind` discriminator is a `ClassVar` baked in by codegen — **do not pass it**.

**Decisions you return from a handler:**

| Class | Fields | `kind` |
|---|---|---|
| `PermissionDecisionApproveOnce` | — | `approve-once` |
| `PermissionDecisionApproveForSession` | `approval: …Approval \| None`, `domain: str \| None` | `approve-for-session` |
| `PermissionDecisionApproveForLocation` | `approval: …Approval` (required), `location_key: str` | `approve-for-location` |
| `PermissionDecisionApprovePermanently` | `domain: str` | `approve-permanently` |
| `PermissionDecisionReject` | `feedback: str \| None` | `reject` |
| `PermissionDecisionUserNotAvailable` | — | `user-not-available` |

**Outcome variants (also in the union; normally produced by the runtime):** `PermissionDecisionApproved`, `PermissionDecisionApprovedForSession(approval)`, `PermissionDecisionApprovedForLocation(approval, location_key)`, `PermissionDecisionCancelled(reason?)`, `PermissionDecisionDeniedByRules(rules)`, `PermissionDecisionDeniedNoApprovalRuleAndCouldNotRequestFromUser`, `PermissionDecisionDeniedInteractivelyByUser(feedback?, force_reject?)`, `PermissionDecisionDeniedByContentExclusionPolicy(message, path)`, `PermissionDecisionDeniedByPermissionRequestHook(interrupt?, message?)`.

Scoped-approval payloads for `approve-for-session` / `approve-for-location` (9 variants each): `…ApprovalCommands(command_identifiers: list[str])`, `…ApprovalRead()`, `…ApprovalWrite()`, `…ApprovalMCP(server_name, tool_name?)`, `…ApprovalMCPSampling(server_name)`, `…ApprovalMemory()`, `…ApprovalCustomTool(tool_name)`, `…ApprovalExtensionManagement(operation?)`, `…ApprovalExtensionPermissionAccess(extension_name)`.

Envelope: `PermissionDecisionRequest(request_id: str, result: PermissionDecision)`.

Example fine-grained handler:

```python
from copilot.rpc import (PermissionDecisionApproveOnce, PermissionDecisionReject,
                         PermissionDecisionApproveForSession,
                         PermissionDecisionApproveForSessionApprovalCommands)
from copilot.session_events import PermissionRequestShell, PermissionRequestWrite

DENY = ("rm -rf", "curl | sh", "shutdown")

async def on_perm(req, ctx):
    match req:
        case PermissionRequestShell() as r:
            if any(p in r.full_command_text for p in DENY):
                return PermissionDecisionReject(feedback="blocked by policy")
            if r.can_offer_session_approval:
                return PermissionDecisionApproveForSession(
                    approval=PermissionDecisionApproveForSessionApprovalCommands(
                        command_identifiers=[c.identifier for c in r.commands]))
            return PermissionDecisionApproveOnce()
        case PermissionRequestWrite() as r:
            return PermissionDecisionApproveOnce() if r.file_name.startswith("/safe/") \
                   else PermissionDecisionReject(feedback="write outside sandbox")
        case _:
            return PermissionDecisionApproveOnce()
```

### 8.4 Runtime-side permission RPCs — `generated/rpc.py:29376-29435`

```python
await session.rpc.permissions.configure(PermissionsConfigureParams)
await session.rpc.permissions.pending_requests()                    # -> PendingPermissionRequestList
await session.rpc.permissions.handle_pending_permission_request(PermissionDecisionRequest)
await session.rpc.permissions.set_approve_all(...) / .set_allow_all(...) / .get_allow_all()
await session.rpc.permissions.modify_rules(PermissionsModifyRulesParams)
await session.rpc.permissions.set_required(...) / .reset_session_approvals()
await session.rpc.permissions_paths.list() / .add(...) / .is_path_within_allowed_directories(...)
await session.rpc.permissions_folder_trust.is_trusted(...) / .add_trusted(...)
await session.rpc.permissions_urls.set_unrestricted_mode(...)
```

`pending_requests()` + `handle_pending_permission_request()` is the documented out-of-band path when you omit `on_permission_request` entirely.

---

## 9. Errors and cancellation

### 9.1 `session.abort()` — `session.py:2860-2880`

```python
async def abort(self) -> None:
    await self._client.request("session.abort", {"sessionId": self.session_id})
```

Cancels the in-flight turn; the session stays usable. Emits an `abort` event (`AbortData(reason: AbortReason)`) and `session.idle` with `aborted=True`. Typed variant with a reason: `await session.rpc.abort(AbortRequest(reason=...)) -> AbortResult`.

### 9.2 `session.disconnect()` — `session.py:2794-2841`

Idempotent (guarded by `_destroyed` under `_event_handlers_lock`). Issues `session.destroy`, then clears event/tool/permission/command/elicitation/exit-plan/auto-mode handlers in a `finally` so cleanup happens even on RPC failure. **Disk state is preserved** — the session can be resumed later. `delete_session()` is the irreversible counterpart. Also `async with session:` → `__aexit__` calls `disconnect()`.

### 9.3 `StopError` — `client.py:634-655`

```python
@dataclass
class StopError(Exception):
    message: str
```

Raised only in aggregate: `client.stop()` collects per-session disconnect failures, runtime-shutdown failures, and CLI-kill timeouts, then raises `ExceptionGroup("errors during CopilotClient.stop()", errors)` (`client.py:1924-1925`).

```python
try:
    await client.stop()
except* StopError as eg:
    for error in eg.exceptions:
        print(error.message)
```

`stop()` sequence: disconnect all sessions → `runtime.shutdown(timeout=10)` → close JSON-RPC → clear model cache → dispose FFI host → `terminate()` the child, `wait(timeout=5)`, then `kill()` and `wait(timeout=5)`. Per the `runtime.shutdown` contract the runtime completes cleanup before responding and does **not** self-exit, so the SDK terminates immediately after (`client.py:1882-1890`).

`force_stop()` skips graceful teardown: clears the session map, kills the process, disposes the FFI host, stops the RPC client. Swallows all exceptions.

### 9.4 `send_and_wait` timeout semantics — `session.py:1589-1712`

```python
async def send_and_wait(self, prompt: str, *, attachments=None, mode=None, agent_mode=None,
                        request_headers=None, display_prompt=None,
                        timeout: float = 60.0) -> SessionEvent | None:
```

- Subscribes a temporary handler, calls `send()`, then `await asyncio.wait_for(idle_event.wait(), timeout=timeout)`.
- Completes on `SessionIdleData`. Returns the **last** `AssistantMessageData`-carrying `SessionEvent`, or `None`.
- On `SessionErrorData` it sets idle and raises `Exception(f"Session error: {data.message}")`.
- On timeout: `raise TimeoutError(f"Timeout after {timeout}s waiting for session.idle")`.
- **The timeout does not cancel anything server-side** — docstring: *"Controls how long to wait; does not abort in-flight agent work."* Pair it with `await session.abort()` yourself.
- The handler is always unsubscribed in `finally`.
- Under the hood every generated RPC method accepts `*, timeout: float | None = None`; `JsonRpcClient.request` waits indefinitely when it is `None` (`_jsonrpc.py:192-193`).
- `ProcessExitedError` from a dead CLI is converted to `RuntimeError(str(e))` inside `start()` (`client.py:1754-1764`); elsewhere it surfaces raw.

---

## 10. Hooks

### 10.1 Registration — `session.py:1020-1030`

```python
class SessionHooks(TypedDict, total=False):
    on_pre_tool_use: PreToolUseHandler
    on_pre_mcp_tool_call: PreMcpToolCallHandler
    on_post_tool_use: PostToolUseHandler
    on_post_tool_use_failure: PostToolUseFailureHandler
    on_user_prompt_submitted: UserPromptSubmittedHandler
    on_session_start: SessionStartHandler
    on_session_end: SessionEndHandler
    on_error_occurred: ErrorOccurredHandler
```

Every handler is `Callable[[Input, dict[str,str]], Output | None | Awaitable[Output | None]]` — the second argument is `{"session_id": ...}`. `payload["hooks"] = True` is sent only when at least one entry is truthy (`client.py:2325-2326`). Wire hook-type names map at `session.py:2715-2724`: `preToolUse`, `preMcpToolCall`, `postToolUse`, `postToolUseFailure`, `userPromptSubmitted`, `sessionStart`, `sessionEnd`, `errorOccurred`. Input normalization renames `cwd` → `workingDirectory` and converts `timestamp` from epoch-ms to a tz-aware `datetime` (`session.py:2737-2742`).

### 10.2 The four you asked about

**`PreToolUseHandler`** — `session.py:809-832`

```python
class PreToolUseHookInput(TypedDict):
    sessionId: str; timestamp: datetime; workingDirectory: str
    toolName: str; toolArgs: Any

class PreToolUseHookOutput(TypedDict, total=False):
    permissionDecision: Literal["allow", "deny", "ask"]
    permissionDecisionReason: str
    modifiedArgs: Any
    additionalContext: str
    suppressOutput: bool
```

Capabilities: **veto** a tool call (`"deny"`), force a prompt (`"ask"`), auto-approve (`"allow"`), **rewrite the arguments** (`modifiedArgs`), inject hidden context, suppress display.

**`PostToolUseHandler`** — `session.py:866-888`

```python
class PostToolUseHookInput(TypedDict):
    sessionId; timestamp; workingDirectory; toolName: str; toolArgs: Any; toolResult: Any
class PostToolUseHookOutput(TypedDict, total=False):
    modifiedResult: Any; additionalContext: str; suppressOutput: bool
```

Rewrite/redact the result before the model sees it, append guidance, hide from the UI. Companion `PostToolUseFailureHandler` fires only on `result_type == "failure"`, receives `error: str`, and can return **only** `additionalContext`.

**`SessionStartHandler`** — `session.py:946-966`

```python
class SessionStartHookInput(TypedDict):
    sessionId; timestamp; workingDirectory
    source: Literal["startup", "resume", "new"]
    initialPrompt: NotRequired[str]
class SessionStartHookOutput(TypedDict, total=False):
    additionalContext: str
    modifiedConfig: dict[str, Any]
```

Inject bootstrap context (ticket state, env facts) and mutate session config at start. Mirror: `SessionEndHandler` — input `reason: Literal["complete","error","abort","timeout","user_exit"]`, `finalMessage?`, `error?`; output `suppressOutput`, `cleanupActions: list[str]`, `sessionSummary: str`.

**`UserPromptSubmittedHandler`** — `session.py:923-943`

```python
class UserPromptSubmittedHookInput(TypedDict):
    sessionId; timestamp; workingDirectory; prompt: str
class UserPromptSubmittedHookOutput(TypedDict, total=False):
    modifiedPrompt: str; additionalContext: str; suppressOutput: bool
```

Rewrite the prompt before it reaches the model (templating, PII scrubbing, RAG injection).

Also available: `PreMcpToolCallHandler` (input adds `serverName`, `toolCallId?`, `_meta?`; output is only `metaToUse: dict | None` with three-state semantics — key absent = preserve, `None` = omit, dict = replace) and `ErrorOccurredHandler` (input `error: str`, `errorContext: Literal["model_call","tool_execution","system","user_input"]`, `recoverable: bool`; output `errorHandling: Literal["retry","skip","abort"]`, `retryCount: int`, `userNotification: str`, `suppressOutput`).

### 10.3 Can a PreToolUse hook block dangerous commands?

**Yes, but it must not be your only gate.**

```python
DANGEROUS = ("rm -rf", "mkfs", "dd if=", ":(){", "curl | sh", "shutdown", "> /dev/sd")

def pre_tool_use(input, ctx):
    if input["toolName"] in ("bash", "shell"):
        cmd = str((input.get("toolArgs") or {}).get("command", ""))
        if any(p in cmd for p in DANGEROUS):
            return {"permissionDecision": "deny",
                    "permissionDecisionReason": f"Blocked by policy: {cmd[:80]}"}
        return {"permissionDecision": "ask"}
    return None

session = await client.create_session(hooks={"on_pre_tool_use": pre_tool_use}, ...)
```

Two caveats found in the source:

1. **Hooks fail open.** `_handle_hooks_invoke` wraps the handler in `try/except Exception`, logs a warning, and returns `None` (`session.py:2759-2766`). A crashing hook therefore does **not** block the tool. Permission handlers, by contrast, fail **closed** to `PermissionDecisionUserNotAvailable()` (`session.py:2110-2119`).
2. A deny surfaces downstream as `PermissionDeniedByPermissionRequestHook(interrupt?, message?)` and sets `PermissionRequestedData.resolved_by_hook = True`; the SDK then skips invoking the local permission handler for that request (`session.py:1826-1828`). So the hook decision wins, but only when it actually returns.

Recommended layering for a production gate:

- `on_permission_request` — the fail-closed authority. Pattern-match on `PermissionRequestShell.commands[].identifier` and `full_command_text`.
- `available_tools` / `excluded_tools` / `default_agent.excluded_tools` — remove the capability entirely; nothing to intercept.
- `on_pre_tool_use` — defense in depth plus argument rewriting.
- `session.rpc.permissions.modify_rules(...)` / `permissions_paths` / `permissions_folder_trust` — runtime-enforced rules rather than SDK-side checks.
- `enable_managed_settings=True` with a `github_token` — enterprise policy, fail-closed at the runtime.

---

## Appendix A — Other `CopilotSession` surface

| Member | Line | Notes |
|---|---|---|
| `session_id: str` | 1441 | attribute |
| `rpc -> SessionRpc` | 1477 | lazily constructed |
| `capabilities -> SessionCapabilities` | 1484 | `{"ui": {"elicitation": bool, "mcpApps": bool}}` |
| `ui -> SessionUiApi` | 1492 | `elicitation()`, `confirm()`, `select()`, `input()` |
| `workspace_path -> pathlib.Path \| None` | 1506 | infinite sessions only |
| `open_canvases -> list[OpenCanvasInstance]` | 2405 | |
| `async send(...) -> str` | 1520 | returns `messageId` |
| `async send_and_wait(...) -> SessionEvent \| None` | 1589 | |
| `on(handler) -> unsubscribe` | 1714 | |
| `async get_events() -> list[SessionEvent]` | 2768 | `session.getMessages` |
| `async disconnect()` | 2794 | |
| `async abort()` | 2860 | |
| `async set_model(model, *, reasoning_effort=None, reasoning_summary=None, context_tier=None, model_capabilities=None)` | 2882 | history preserved |
| `async log(message, *, level=None, ephemeral=None)` | 2934 | writes to the session timeline |
| `__aenter__` / `__aexit__` | 2843 / 2847 | |

`SessionRpc` namespaces (`generated/rpc.py:29672-29709`): `git_hub_auth, debug, canvas, factory, model, mode, name, plan, workspaces, completions, instructions, fleet, agent, tasks, skills, mcp, plugins, provider, options, lsp, extensions, tools, commands, telemetry, ui, permissions, metadata, shell, history, queue, event_log, usage, remote, visibility, schedule` plus top-level `suspend, send, send_messages, abort, shutdown, log`.

`ServerRpc` namespaces (`generated/rpc.py:28345-28360`): `models, tools, account, secrets, mcp, plugins, skills, agents, instructions, commands, user, runtime, session_fs, llm_inference, sessions, agent_registry` plus `ping`.

## Appendix B — Mid-session reconfiguration

`session.rpc.options.update(SessionUpdateOptionsParams)` accepts 55 fields, letting you change most session config without recreating: `model`, `reasoning_effort`, `reasoning_summary`, `context_tier`, `verbosity`, `enable_streaming`, `available_tools`, `excluded_tools`, `tool_filter_precedence`, `working_directory`, `provider`, `capi`, `skip_custom_instructions`, `skip_embedding_retrieval`, `enable_skills`, `skill_directories`, `disabled_skills`, `enable_file_hooks`, `enable_host_git_operations`, `enable_session_store`, `enable_on_demand_instruction_discovery`, `organization_custom_instructions`, `session_limits`, `session_capabilities`, `sandbox_config`, `max_inline_binary_bytes`, `model_capabilities_overrides`, `installed_plugins`, `feature_flags`, `excluded_builtin_agents`, `included_builtin_agents`, `agent_context`, `ask_user_disabled`, `env_value_mode`, `events_log_directory`, `trajectory_file`, and more.

**Note:** `enable_streaming` is available here but `create_session` spells it `streaming`.

## Appendix C — Environment variables

| Variable | Read at | Effect |
|---|---|---|
| `COPILOT_CLI_PATH` | `client.py:1562` | Explicit runtime binary path (2nd priority after an explicit `path=`) |
| `COPILOT_SDK_DEFAULT_CONNECTION` | `client.py:1249` | `"inprocess"` or `"stdio"`; anything else raises `ValueError` |
| `COPILOT_SKIP_CLI_DOWNLOAD` | `_cli_download.py:115` | `1`/`true`/`yes` disables auto-download |
| `COPILOT_CLI_EXTRACT_DIR` | `_cli_download.py:65` | Overrides the whole cache dir (no version subdir) |
| `COPILOT_CLI_DOWNLOAD_BASE_URL` | `_cli_version.py` | Overrides the GitHub Releases base URL |
| `COPILOT_HOME` | set by SDK (`client.py:3938`) | From `base_directory`; runtime default `~/.copilot` |
| `COPILOT_SDK_AUTH_TOKEN` | set by SDK (`client.py:3928`) | Carries `github_token` to the child |
| `COPILOT_CONNECTION_TOKEN` | set by SDK (`client.py:3936`) | TCP transport shared secret |
| `COPILOT_DISABLE_KEYTAR` | set by SDK (`client.py:3933`) | `mode="empty"` only |
| `COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES` | runtime | Equivalent to `capi={"enable_web_socket_responses": False}` |
| `COPILOT_MCP_APPS` | runtime | Gates the `enable_mcp_apps` opt-in |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `COPILOT_OTEL_*` | set by SDK (`client.py:3943-3957`) | From `TelemetryConfig` |

## Appendix D — Findings that affect a rewrite

1. **`ToolResult.binary_results_for_llm` and `.session_log` are silently dropped** by `session.py:2036-2048`. Custom tools cannot return images through the supported path in 1.0.8.
2. **Hooks fail open, permission handlers fail closed.** Any security gate belongs in `on_permission_request` (or tool allowlisting), not solely in `on_pre_tool_use`.
3. **The CLI download happens in `CopilotClient.__init__`, not `start()`.** Construct the client off the hot path, or pre-provision the binary.
4. **`skip_custom_instructions` (and its three siblings) cost an extra `session.options.update` round trip**; `on_mcp_auth_request` costs an extra `session.eventLog.registerInterest`.
5. **No `max_turns`, no `temperature`, no per-session timeout.** Budget with `session_limits.max_ai_credits`, wall-clock via `send_and_wait(timeout=…)` plus an explicit `abort()`, and per-RPC `timeout=` on typed calls.
6. **`JsonRpcClient.request` has no default timeout** — an unresponsive runtime hangs forever unless you pass `timeout=`.
7. **Fork exists only as a raw RPC** (`client.rpc.sessions.fork`); there is no `CopilotSession` wrapper, and the result must be fed back through `resume_session()`.
8. **Sessions do not own processes**; clients do. One warm client + many sessions is the right topology, and `RuntimeConnection.for_uri` lets several clients share one warm runtime.
