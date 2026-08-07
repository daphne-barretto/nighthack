"""Measure the Claude Agent SDK as an Atrium backend.

The question this answers: can a request go from "someone finished speaking" to
"answer in the Zoom chat" in under five seconds?

A one-shot `claude -p` subprocess cannot — process boot alone measured 5-14s. So
the thing being measured here is a *persistent* client: pay the boot cost once at
daemon start, then keep the process warm and send many prompts through it.

Run: PYTHONPATH=src .venv/bin/python scripts/bench_claude_backend.py
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
)

QUESTIONS = [
    "What is 12 percent of 4800? Reply with just the number.",
    "Who is on a call if Dana, Priya and Marcus joined? List the names only.",
    "Convert 3.5 hours to minutes. Just the number.",
    "What is the capital of France? One word.",
]

TRANSCRIPT = """Dana: In Q3 cohort A is at 82 percent, B is at 61, and C is around 74.
Priya: Could you plot the Q3 weekly results for all three cohorts? A line chart would be great.
Marcus: I can take that, I'll have it Wednesday."""


def _fmt(label: str, values: list[float]) -> str:
    if not values:
        return f"{label:<34} (no data)"
    return (
        f"{label:<34} n={len(values)}  "
        f"min={min(values):6.2f}s  median={statistics.median(values):6.2f}s  "
        f"max={max(values):6.2f}s"
    )


async def _drain(client: ClaudeSDKClient) -> tuple[str, float | None]:
    """Collect the text of one response; return (text, api_duration_seconds)."""
    text: list[str] = []
    api_ms: float | None = None
    async for message in client.receive_response():
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    text.append(block.text)
        elif isinstance(message, ResultMessage):
            raw = getattr(message, "duration_api_ms", None)
            if raw:
                api_ms = raw / 1000.0
    return "".join(text).strip(), api_ms


async def bench_answer_path(model: str, rounds: int = 4) -> list[float]:
    """The sub-five-second path: warm process, no tools, no workspace."""
    print(f"\n### answer path — model={model}, tools disabled, persistent client")
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=(
            "You answer questions asked out loud in a live meeting. Reply with the "
            "answer only: no preamble, no restating the question, at most two short "
            "sentences."
        ),
        allowed_tools=[],
        setting_sources=[],
        permission_mode="bypassPermissions",
        max_turns=1,
    )

    timings: list[float] = []
    boot = time.perf_counter()
    async with ClaudeSDKClient(options=options) as client:
        print(f"  connect (paid once at daemon boot): {time.perf_counter() - boot:.2f}s")
        for i in range(rounds):
            question = QUESTIONS[i % len(QUESTIONS)]
            start = time.perf_counter()
            await client.query(question)
            answer, api_s = await _drain(client)
            elapsed = time.perf_counter() - start
            timings.append(elapsed)
            api = f"{api_s:.2f}s" if api_s else "?"
            print(f"  [{i + 1}] {elapsed:5.2f}s (api {api:>6}) -> {answer[:60]!r}")
    return timings


async def bench_detector(model: str, rounds: int = 3) -> list[float]:
    """Ambient extraction with a schema, so the JSON is guaranteed well-formed."""
    print(f"\n### detector path — model={model}, structured output")
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=(
            "Extract concrete work requests from meeting transcript lines. "
            "Return only requests somebody actually made."
        ),
        allowed_tools=[],
        setting_sources=[],
        permission_mode="bypassPermissions",
        max_turns=1,
    )
    timings: list[float] = []
    async with ClaudeSDKClient(options=options) as client:
        for i in range(rounds):
            start = time.perf_counter()
            await client.query(
                f"{TRANSCRIPT}\n\nReturn JSON: "
                '{"action_items":[{"title":"...","brief":"...","confidence":0.0}]}'
            )
            answer, _ = await _drain(client)
            elapsed = time.perf_counter() - start
            timings.append(elapsed)
            print(f"  [{i + 1}] {elapsed:5.2f}s -> {answer[:110]!r}")
    return timings


async def bench_agent(model: str, workspace: Path) -> float | None:
    """The deliverable path: real tools, real file, in a sandboxed workspace."""
    print(f"\n### agent path — model={model}, real tools, workspace={workspace}")
    workspace.mkdir(parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        model=model,
        cwd=str(workspace),
        system_prompt=(
            "You are an agent in a live meeting. Do the simplest thing that "
            "satisfies the request, then stop. Speed matters more than polish."
        ),
        allowed_tools=["Bash", "Write", "Read"],
        setting_sources=[],
        permission_mode="bypassPermissions",
    )
    start = time.perf_counter()
    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(
                "Plot the values 82, 61 and 74 as a labelled bar chart using "
                "matplotlib and save it as chart.png in the current directory."
            )
            answer, _ = await _drain(client)
        elapsed = time.perf_counter() - start
        produced = sorted(p.name for p in workspace.iterdir())
        print(f"  total {elapsed:.2f}s -> {answer[:80]!r}")
        print(f"  files produced: {produced}")
        return elapsed
    except Exception as exc:  # noqa: BLE001 - benchmark must report, not crash
        print(f"  FAILED: {type(exc).__name__}: {exc}")
        return None


async def main() -> int:
    print("=" * 74)
    print("Atrium backend benchmark — Claude Agent SDK, persistent client")
    print("=" * 74)

    results: dict[str, list[float]] = {}

    for model in ("haiku", "sonnet"):
        try:
            results[f"answer/{model}"] = await bench_answer_path(model)
        except Exception as exc:  # noqa: BLE001
            print(f"  answer path FAILED for {model}: {type(exc).__name__}: {exc}")

    try:
        results["detector/haiku"] = await bench_detector("haiku")
    except Exception as exc:  # noqa: BLE001
        print(f"  detector FAILED: {type(exc).__name__}: {exc}")

    workspace = Path("/tmp/atrium-bench-ws")
    agent_elapsed = await bench_agent("sonnet", workspace)

    print("\n" + "=" * 74)
    print("SUMMARY")
    print("=" * 74)
    for label, values in results.items():
        print(_fmt(label, values))
    if agent_elapsed is not None:
        print(f"{'agent/sonnet (chart, cold session)':<34} {agent_elapsed:.2f}s")
    print("\nNote: connect cost is paid once per daemon, not per request.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
