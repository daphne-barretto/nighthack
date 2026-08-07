#!/usr/bin/env python
"""Measure REAL end-to-end latency of the Atrium Copilot paths.

Run:
    cd /Users/shashankmadala/Desktop/nighthack
    PYTHONPATH=src .venv/bin/python scripts/bench_latency.py

    # ignore COPILOT_GITHUB_TOKEN and use this machine's `copilot`/`gh` login:
    PYTHONPATH=src .venv/bin/python scripts/bench_latency.py --use-cli-login

Every phase is independently guarded: a failure in one phase is reported and the
run continues. Nothing here mocks the backend — all numbers are wall-clock times
against the real Copilot service.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv(override=True)

USE_CLI_LOGIN = "--use-cli-login" in sys.argv
if USE_CLI_LOGIN:
    # load_dotenv(override=True) has already stomped any shell-level unset, so
    # clear the token here to force Settings onto the logged-in-user path.
    import os

    os.environ.pop("COPILOT_GITHUB_TOKEN", None)
    os.environ.pop("GITHUB_TOKEN", None)

# The SDK logs a full traceback for every failed JSON-RPC call, which drowns the
# timing output. We report failures ourselves.
logging.getLogger("copilot").setLevel(logging.CRITICAL)
logging.getLogger("copilot._jsonrpc").setLevel(logging.CRITICAL)

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from copilot import CopilotClient, PermissionHandler  # noqa: E402
from copilot.session_events import (  # noqa: E402
    AssistantMessageData,
    SessionIdleData,
)

from atrium.agent.runner import SYSTEM_APPENDIX  # noqa: E402
from atrium.detect.detector import _SYSTEM_PROMPT  # noqa: E402
from atrium.settings import get_settings  # noqa: E402

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

TRANSCRIPT = (
    "Dana: In Q3 cohort A is at 82 percent, B is at 61, and C is around 74.\n"
    "Priya: Could you plot the Q3 weekly results for all three cohorts? "
    "A line chart would be great."
)

AGENT_TASK_TOOL = (
    "Write a python script that plots the line 1,2,3 with matplotlib and save it "
    "as chart.png in the current directory. Then stop."
)

AGENT_TASK_NOTOOL = "Reply with exactly: standup moved to 10am"

FASTPATH_QUESTION = "What is the capital of France? Answer in one short sentence."

FAST_HINTS = (
    "mini",
    "haiku",
    "small",
    "flash",
    "lite",
    "nano",
    "turbo",
    "instant",
)

RESULTS: dict[str, Any] = {"phases": {}, "models": [], "fastpath": []}


def auth_kwargs(settings: Any) -> dict[str, Any]:
    """Settings.copilot_auth_kwargs(), unless --use-cli-login forces the CLI path.

    Settings reads `.env` directly, so clearing the environment is not enough to
    escape the configured token.
    """
    if USE_CLI_LOGIN:
        return {}
    return settings.copilot_auth_kwargs()

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def hr(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)
    sys.stdout.flush()


def report(label: str, seconds: float, extra: str = "") -> None:
    line = f"  {label:<52} {seconds:8.2f}s"
    if extra:
        line += f"   {extra}"
    print(line)
    sys.stdout.flush()


def fail(label: str, exc: BaseException, *, verbose: bool = False) -> None:
    print(f"  !! {label} FAILED: {type(exc).__name__}: {exc}")
    if verbose:
        traceback.print_exc()
    sys.stdout.flush()


def is_auth_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "not authenticated",
            "authentication failed",
            "bad credentials",
            "unauthorized",
            "not authorized",
            "401",
            "403",
        )
    )


class Timer:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def __enter__(self) -> Timer:
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.elapsed = time.perf_counter() - self._t0


def text_of(event: Any) -> str:
    if event is None:
        return "<no event>"
    data = getattr(event, "data", None)
    if isinstance(data, AssistantMessageData):
        return data.content or "<empty content>"
    return f"<non-assistant event: {type(data).__name__}>"


def preview(text: str, limit: int = 900) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + f"… [+{len(text) - limit} chars]"


# --------------------------------------------------------------------------
# Phase 1 — client startup
# --------------------------------------------------------------------------


async def phase1(settings: Any) -> tuple[CopilotClient | None, list[Any]]:
    hr("PHASE 1 — client startup")
    client: CopilotClient | None = None
    models: list[Any] = []

    try:
        async with asyncio.timeout(180):
            with Timer() as t:
                client = CopilotClient(**auth_kwargs(settings))
                await client.start()
        report("CopilotClient(...) + await client.start()", t.elapsed)
        RESULTS["phases"]["client_start"] = t.elapsed
    except Exception as exc:
        fail("client.start()", exc)
        RESULTS["phases"]["client_start"] = None
        return None, []

    # -- auth preflight ----------------------------------------------------
    # Without this, an expired token surfaces as four identical stack traces in
    # four different phases instead of one clear "your credential is dead".
    try:
        async with asyncio.timeout(60):
            with Timer() as t:
                status = await client.get_auth_status()
        report("await client.get_auth_status()", t.elapsed)
        print(
            f"      authenticated={status.isAuthenticated} "
            f"authType={status.authType!r} login={status.login!r}"
        )
        RESULTS["auth"] = {
            "authenticated": bool(status.isAuthenticated),
            "auth_type": status.authType,
            "login": status.login,
            "status_message": status.statusMessage,
        }
    except Exception as exc:
        fail("client.get_auth_status()", exc)
        RESULTS["auth"] = {"error": f"{type(exc).__name__}: {exc}"}

    try:
        async with asyncio.timeout(120):
            with Timer() as t:
                models = await client.list_models()
        report("await client.list_models()", t.elapsed, f"({len(models)} models)")
        RESULTS["phases"]["list_models"] = t.elapsed
    except Exception as exc:
        fail("client.list_models()", exc)
        RESULTS["phases"]["list_models"] = None
        RESULTS["blocked"] = f"{type(exc).__name__}: {exc}"
        if is_auth_error(exc):
            print()
            print("  " + "!" * 74)
            print("  BLOCKED — the Copilot backend rejected this credential.")
            print("  No inference latency can be measured. Numbers will NOT be invented.")
            print(f"  Backend said: {exc}")
            print("  " + "!" * 74)
        return client, []

    # Second call to show the cache effect.
    try:
        with Timer() as t:
            await client.list_models()
        report("await client.list_models()  [cached]", t.elapsed)
        RESULTS["phases"]["list_models_cached"] = t.elapsed
    except Exception as exc:
        fail("client.list_models() cached", exc)

    print()
    print("  FULL LIST OF AVAILABLE MODEL IDS")
    print("  " + "-" * 74)
    print(f"  {'id':<34} {'name':<30} {'reasoning efforts'}")
    print("  " + "-" * 74)
    for m in models:
        efforts = ",".join(m.supported_reasoning_efforts or []) or "-"
        print(f"  {m.id:<34} {m.name[:30]:<30} {efforts}")
        RESULTS["models"].append(
            {
                "id": m.id,
                "name": m.name,
                "reasoning_efforts": m.supported_reasoning_efforts,
                "default_reasoning_effort": m.default_reasoning_effort,
            }
        )
    print("  " + "-" * 74)
    sys.stdout.flush()
    return client, models


# --------------------------------------------------------------------------
# Phase 2 — detector session (current design)
# --------------------------------------------------------------------------


async def make_detector_session(client: CopilotClient, model: str) -> Any:
    """Byte-for-byte replica of ActionItemDetector._ensure_session."""
    return await client.create_session(
        model=model,
        on_permission_request=PermissionHandler.approve_all,
        system_message={"mode": "replace", "content": _SYSTEM_PROMPT},
        available_tools=[],
        skip_custom_instructions=True,
        skip_embedding_retrieval=True,
        enable_config_discovery=False,
    )


async def phase2(client: CopilotClient, settings: Any) -> None:
    hr(f"PHASE 2 — detector session (model={settings.detector_model})")
    sessions: list[Any] = []
    timings: list[float] = []

    try:
        async with asyncio.timeout(120):
            with Timer() as t:
                session = await make_detector_session(client, settings.detector_model)
        sessions.append(session)
        report("create_session(detector config)  [COLD]", t.elapsed)
        RESULTS["phases"]["detector_create_cold"] = t.elapsed

        for i in range(1, 4):
            try:
                async with asyncio.timeout(120):
                    with Timer() as t:
                        event = await session.send_and_wait(TRANSCRIPT, timeout=60)
                timings.append(t.elapsed)
                warm = "warm (same session)" if i > 1 else "first turn (same session)"
                report(f"send_and_wait #{i}  [{warm}]", t.elapsed)
                RESULTS["phases"][f"detector_send_{i}"] = t.elapsed
                print(f"      raw response: {preview(text_of(event))}")
                sys.stdout.flush()
            except Exception as exc:
                fail(f"detector send_and_wait #{i}", exc)

        # 4th call on a FRESH session — cold-vs-warm comparison.
        try:
            async with asyncio.timeout(120):
                with Timer() as tc:
                    fresh = await make_detector_session(client, settings.detector_model)
            sessions.append(fresh)
            report("create_session(detector config)  [2nd, warm client]", tc.elapsed)
            RESULTS["phases"]["detector_create_warm"] = tc.elapsed

            async with asyncio.timeout(120):
                with Timer() as ts:
                    event = await fresh.send_and_wait(TRANSCRIPT, timeout=60)
            report("send_and_wait #4  [FRESH session, cold turn]", ts.elapsed)
            report("  -> fresh total (create + send)", tc.elapsed + ts.elapsed)
            RESULTS["phases"]["detector_send_4_fresh"] = ts.elapsed
            print(f"      raw response: {preview(text_of(event))}")
            sys.stdout.flush()
        except Exception as exc:
            fail("detector fresh session", exc)

        if timings:
            print()
            report("detector inference min", min(timings))
            report("detector inference max", max(timings))
            report("detector inference mean", sum(timings) / len(timings))
    except Exception as exc:
        fail("phase 2", exc)
    finally:
        for s in sessions:
            with contextlib.suppress(Exception):
                await s.disconnect()


# --------------------------------------------------------------------------
# Phase 3 — agent session (current design)
# --------------------------------------------------------------------------


async def run_agent_task(
    client: CopilotClient,
    settings: Any,
    prompt: str,
    label: str,
) -> None:
    """Replica of AgentRunner.run_task session config, minus the custom tools."""
    workspace = Path(tempfile.mkdtemp(prefix="atrium-bench-"))
    loop = asyncio.get_running_loop()
    idle = asyncio.Event()
    first_event_at: list[float] = []
    tool_calls: list[str] = []
    messages: list[str] = []
    t_send = 0.0

    def on_event(event: Any) -> None:
        # Called from an SDK thread.
        loop.call_soon_threadsafe(_handle, event)

    def _handle(event: Any) -> None:
        data = getattr(event, "data", None)
        if not first_event_at:
            first_event_at.append(time.perf_counter())
        name = type(data).__name__
        if name == "ToolExecutionStartData":
            tool_calls.append(getattr(data, "tool_name", "?"))
        elif isinstance(data, AssistantMessageData) and data.content:
            messages.append(data.content)
        elif isinstance(data, SessionIdleData):
            idle.set()

    session = None
    try:
        async with asyncio.timeout(120):
            with Timer() as tcreate:
                session = await client.create_session(
                    model=settings.model,
                    working_directory=str(workspace),
                    streaming=True,
                    system_message={"mode": "append", "content": SYSTEM_APPENDIX},
                    memory={"enabled": False},
                    infinite_sessions={"enabled": False},
                    skip_custom_instructions=True,
                    skip_embedding_retrieval=True,
                    enable_config_discovery=False,
                    on_permission_request=PermissionHandler.approve_all,
                    on_event=on_event,
                )
        report(f"[{label}] create_session(agent config)", tcreate.elapsed)
        RESULTS["phases"][f"agent_create_{label}"] = tcreate.elapsed

        t0 = time.perf_counter()
        async with asyncio.timeout(300):
            await session.send(prompt)
            t_send = time.perf_counter() - t0
            await idle.wait()
        total = time.perf_counter() - t0
        ttfe = (first_event_at[0] - t0) if first_event_at else float("nan")

        report(f"[{label}] session.send() returned", t_send)
        report(f"[{label}] time to first session event", ttfe)
        report(f"[{label}] send -> SessionIdleData (TOTAL)", total)
        report(f"[{label}] create + send -> idle (WALL)", tcreate.elapsed + total)
        RESULTS["phases"][f"agent_send_idle_{label}"] = total
        RESULTS["phases"][f"agent_wall_{label}"] = tcreate.elapsed + total
        print(f"      tool calls ({len(tool_calls)}): {tool_calls}")
        print(f"      files written: {sorted(p.name for p in workspace.iterdir())}")
        if messages:
            print(f"      final message: {preview(messages[-1], 400)}")
        sys.stdout.flush()
    except Exception as exc:
        fail(f"agent task [{label}]", exc)
    finally:
        if session is not None:
            with contextlib.suppress(Exception):
                await session.disconnect()


async def phase3(client: CopilotClient, settings: Any) -> None:
    hr(f"PHASE 3 — agent session (model={settings.model})")
    await run_agent_task(client, settings, AGENT_TASK_TOOL, "tool-task")
    print()
    await run_agent_task(client, settings, AGENT_TASK_NOTOOL, "no-tool-task")


# --------------------------------------------------------------------------
# Phase 4 — fast-path hypothesis
# --------------------------------------------------------------------------

FASTPATH_SYSTEM = "You answer questions directly and briefly. No preamble."


async def fastpath_once(client: CopilotClient, model_id: str) -> dict[str, Any]:
    row: dict[str, Any] = {"model": model_id}
    session = None
    try:
        async with asyncio.timeout(120):
            with Timer() as tc:
                session = await client.create_session(
                    model=model_id,
                    on_permission_request=PermissionHandler.approve_all,
                    system_message={"mode": "replace", "content": FASTPATH_SYSTEM},
                    available_tools=[],
                    skip_custom_instructions=True,
                    skip_embedding_retrieval=True,
                    enable_config_discovery=False,
                )
            row["create"] = tc.elapsed

            with Timer() as ts:
                event = await session.send_and_wait(FASTPATH_QUESTION, timeout=30)
            row["send"] = ts.elapsed
            row["total"] = tc.elapsed + ts.elapsed
            row["answer"] = preview(text_of(event), 160)
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if session is not None:
            with contextlib.suppress(Exception):
                await session.disconnect()
    return row


async def phase4(client: CopilotClient, settings: Any, models: list[Any]) -> None:
    hr("PHASE 4 — fast-path hypothesis (minimal single-turn Q&A)")

    candidates: list[str] = []
    for m in models:
        low = m.id.lower()
        if any(h in low for h in FAST_HINTS):
            candidates.append(m.id)
    # Always include the models Atrium is actually configured with, for comparison.
    for extra in (settings.detector_model, settings.model):
        if extra and extra not in candidates:
            candidates.append(extra)

    if not candidates:
        print("  no fast-looking models found; benchmarking configured models only")
        candidates = [settings.detector_model, settings.model]

    print(f"  candidates ({len(candidates)}): {candidates}")
    print()
    sys.stdout.flush()

    rows: list[dict[str, Any]] = []
    for model_id in candidates:
        row = await fastpath_once(client, model_id)
        rows.append(row)
        if "error" in row:
            print(f"  {model_id:<34} ERROR  {row['error']}")
        else:
            print(
                f"  {model_id:<34} create={row['create']:6.2f}s "
                f"send={row['send']:6.2f}s  TOTAL={row['total']:6.2f}s"
            )
            print(f"      -> {row['answer']}")
        sys.stdout.flush()

    ok = [r for r in rows if "error" not in r]
    ok.sort(key=lambda r: r["total"])
    RESULTS["fastpath"] = rows

    print()
    print("  SORTED FAST-PATH TABLE (fastest first)")
    print("  " + "-" * 74)
    print(f"  {'model':<34} {'create':>9} {'send':>9} {'total':>9}")
    print("  " + "-" * 74)
    for r in ok:
        print(
            f"  {r['model']:<34} {r['create']:8.2f}s {r['send']:8.2f}s {r['total']:8.2f}s"
        )
    for r in rows:
        if "error" in r:
            print(f"  {r['model']:<34} {'ERR':>9}  {r['error'][:40]}")
    print("  " + "-" * 74)
    sys.stdout.flush()


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


async def main() -> None:
    settings = get_settings()
    hr("ATRIUM LATENCY BASELINE")
    print(f"  agent model     (ATRIUM_MODEL)          = {settings.model}")
    print(f"  detector model  (ATRIUM_DETECTOR_MODEL) = {settings.detector_model}")
    print(f"  auth kwargs keys                        = {list(auth_kwargs(settings))}")
    print(f"  started at                              = {time.strftime('%Y-%m-%d %H:%M:%S')}")
    sys.stdout.flush()

    t_all = time.perf_counter()
    client, models = await phase1(settings)

    if client is None:
        print("\n!! Copilot backend unreachable — remaining phases skipped.")
        return

    if RESULTS.get("blocked"):
        print()
        print("  Phases 2-4 require a working Copilot credential. SKIPPED.")
        print("  Measuring the auth-free part of startup instead (process spawn only).")
        # client.start() spawns/attaches the local CLI runtime and needs no
        # credential, so it is still measurable and still on the critical path.
        for label in ("client_start_warm_1", "client_start_warm_2"):
            try:
                async with asyncio.timeout(120):
                    with Timer() as t:
                        c2 = CopilotClient(**auth_kwargs(settings))
                        await c2.start()
                report(f"CopilotClient + start()  [{label}]", t.elapsed)
                RESULTS["phases"][label] = t.elapsed
                with contextlib.suppress(Exception):
                    await c2.stop()
            except Exception as exc:
                fail(label, exc)
        await finish(t_all, client)
        return

    try:
        await phase2(client, settings)
    except Exception as exc:
        fail("phase 2 (outer)", exc)

    try:
        await phase3(client, settings)
    except Exception as exc:
        fail("phase 3 (outer)", exc)

    try:
        await phase4(client, settings, models)
    except Exception as exc:
        fail("phase 4 (outer)", exc)

    await finish(t_all, client)


async def finish(t_all: float, client: CopilotClient) -> None:
    hr("SUMMARY")
    for key, value in RESULTS["phases"].items():
        if value is None:
            print(f"  {key:<44} FAILED")
        else:
            print(f"  {key:<44} {value:8.2f}s")
    if RESULTS.get("blocked"):
        print()
        print(f"  BLOCKED: {RESULTS['blocked']}")
    print()
    report("benchmark wall clock", time.perf_counter() - t_all)

    out = REPO_ROOT / "scripts" / "bench_latency_results.json"
    out.write_text(json.dumps(RESULTS, indent=2))
    print(f"  raw json -> {out}")

    with contextlib.suppress(Exception):
        await client.stop()


if __name__ == "__main__":
    asyncio.run(main())
