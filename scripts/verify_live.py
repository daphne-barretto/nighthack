"""Live end-to-end verification.

Boots the real daemon — real HTTP server, real WebSocket panel, real agent
backend — drives it the way a meeting would, and checks what actually comes out.
Everything here is the production code path; the only thing simulated is Zoom
itself, by publishing the same ``ConversationEvent`` that RTMS publishes.

Run:  PYTHONPATH=src .venv/bin/python scripts/verify_live.py
      PYTHONPATH=src .venv/bin/python scripts/verify_live.py --backend local

Exit code is 0 only if every scenario passes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import shutil
import tempfile
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)

from atrium.agent.backends import build_backend  # noqa: E402
from atrium.bus import EventBus  # noqa: E402
from atrium.detect.detector import ActionItemDetector  # noqa: E402
from atrium.models import ConversationEvent, EventKind, Source  # noqa: E402
from atrium.orchestrator import Orchestrator  # noqa: E402
from atrium.settings import Settings  # noqa: E402
from atrium.store import Store  # noqa: E402
from atrium.surfaces.panel import PanelHub, PanelSurface  # noqa: E402
from atrium.web.server import build_app  # noqa: E402

SPACE = "verify-space"
PORT = 8771

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str, float]] = []

    def add(self, name: str, ok: bool, detail: str = "", seconds: float = 0.0) -> None:
        self.rows.append((name, ok, detail, seconds))
        mark = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        timing = f"{seconds:6.2f}s" if seconds else "       "
        print(f"  [{mark}] {timing}  {name}")
        if detail:
            print(f"           {DIM}{detail}{RESET}")

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _, _ in self.rows)

    def summary(self) -> str:
        passed = sum(1 for _, ok, _, _ in self.rows if ok)
        return f"{passed}/{len(self.rows)} checks passed"


class Panel:
    """A WebSocket client that behaves like the real panel."""

    def __init__(self, session: aiohttp.ClientSession, space: str) -> None:
        self._session = session
        self._space = space
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.frames: list[dict] = []
        self.leader = False
        self._pump: asyncio.Task | None = None

    async def open(self) -> None:
        self.ws = await self._session.ws_connect(
            f"http://127.0.0.1:{PORT}/ws/panel?space={self._space}"
        )
        self._pump = asyncio.create_task(self._read())
        await self.ws.send_json({"type": "hello", "meetingUuid": self._space, "zoom": False})
        await asyncio.sleep(0.15)

    async def _read(self) -> None:
        assert self.ws is not None
        async for message in self.ws:
            if message.type is aiohttp.WSMsgType.TEXT:
                frame = message.json()
                self.frames.append(frame)
                if frame.get("type") == "role":
                    self.leader = bool(frame.get("leader"))

    async def close(self) -> None:
        if self._pump:
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
        if self.ws:
            await self.ws.close()

    def of(self, kind: str, since: int = 0) -> list[dict]:
        return [f for f in self.frames[since:] if f.get("type") == kind]

    def mark(self) -> int:
        """Position in the stream, so a wait can look forward from *here*.

        Needed because a fast backend can deliver every frame of a scenario
        before the first wait is even called — waiting for "one more" would then
        hang forever on work that already succeeded.
        """
        return len(self.frames)

    async def wait_for(self, kind: str, since: int, timeout: float = 30.0) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if frames := self.of(kind, since):
                return frames[-1]
            await asyncio.sleep(0.05)
        return None


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="auto")
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="atrium-verify-"))
    settings = Settings(
        ATRIUM_AGENT_BACKEND=args.backend,
        ATRIUM_WORKSPACE_ROOT=str(root / "ws"),
        ATRIUM_DB_PATH=str(root / "atrium.db"),
        ATRIUM_PUBLIC_URL=f"http://127.0.0.1:{PORT}",
        ATRIUM_WARM_POOL_SIZE=1,
        ATRIUM_VETO_SECONDS=0,
        ATRIUM_TASK_BUDGET_SECONDS=180,
    )

    print(f"\n{YELLOW}Atrium live verification{RESET}")
    print(f"{DIM}workspace: {root}{RESET}\n")

    report = Report()
    boot = time.perf_counter()
    backend = await build_backend(settings)
    report.add(
        "backend starts and authenticates",
        True,
        f"{backend.name} — {await backend.health()}",
        time.perf_counter() - boot,
    )

    store = Store(settings.db_path)
    await store.connect()
    bus = EventBus(asyncio.get_running_loop(), maxsize=settings.bus_queue_size)
    hub = PanelHub()
    orch = Orchestrator(
        bus,
        store,
        PanelSurface(hub),
        backend,
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, backend=backend),
    )
    hub.on_action = orch.handle_panel_action
    hub.on_ask = orch.handle_panel_ask

    app = build_app(settings=settings, orchestrator=orch, hub=hub, store=store)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    await orch.start()

    async def say(text: str, speaker: str = "Dana") -> None:
        await orch.handle_event(
            ConversationEvent(
                space_id=SPACE,
                source=Source.MEETING_TRANSCRIPT,
                kind=EventKind.UTTERANCE,
                speaker=speaker,
                text=text,
            )
        )

    session = aiohttp.ClientSession()
    panel = Panel(session, SPACE)
    await panel.open()

    try:
        report.add("panel connects and is elected leader", panel.leader)

        # ── 1. ambient noise costs nothing ──────────────────────────────────
        before = len(panel.frames)
        for line in [
            "yeah",
            "I think that went well last quarter.",
            "One sec, let me share my screen.",
            "I wonder if we should switch to TypeScript at some point.",
        ]:
            await say(line)
        await asyncio.sleep(1.0)
        new_kinds = {f.get("type") for f in panel.frames[before:]}
        report.add(
            "ordinary conversation starts nothing",
            not (new_kinds & {"answer", "task", "chat", "proposal"}),
            f"frames seen: {sorted(new_kinds) or 'none'}",
        )

        # ── 2. the sub-five-second answer path ──────────────────────────────
        mark = panel.mark()
        started = time.perf_counter()
        await say("Atrium, what is 12 percent of 4800?")
        answer = await panel.wait_for("answer", mark, timeout=30)
        elapsed = time.perf_counter() - started
        text = (answer or {}).get("text", "")
        report.add(
            "spoken question is answered",
            answer is not None and "576" in text,
            f"answer: {text[:70]!r}",
            elapsed,
        )
        report.add(
            "answer arrives within 5s",
            answer is not None and elapsed < 5.0,
            f"budget 5.00s, actual {elapsed:.2f}s",
        )
        report.add(
            "the answer is offered to meeting chat",
            bool((answer or {}).get("postToChat")),
        )

        # ── 3. echo needs no model ──────────────────────────────────────────
        mark = panel.mark()
        started = time.perf_counter()
        await say('Atrium, post "standup moved to 10am" in the chat')
        chat = await panel.wait_for("chat", mark, timeout=10)
        elapsed = time.perf_counter() - started
        report.add(
            "literal chat request posts verbatim",
            chat is not None and chat.get("message") == "standup moved to 10am",
            f"message: {(chat or {}).get('message')!r}",
            elapsed,
        )
        report.add("echo path is under 1s (no model call)", elapsed < 1.0)

        # ── 4. the deliverable path ─────────────────────────────────────────
        mark = panel.mark()
        started = time.perf_counter()
        await say("Atrium, plot 82, 61 and 74 as a labelled bar chart")
        task = await panel.wait_for("task", mark, timeout=20)
        report.add("deliverable request starts an agent", task is not None)

        activity = await panel.wait_for("task.activity", mark, timeout=60)
        report.add(
            "agent progress streams to the panel while it works",
            activity is not None,
            f"first tool: {(activity or {}).get('tool')}",
        )

        artifact = await panel.wait_for("artifact", mark, timeout=180)
        elapsed = time.perf_counter() - started
        report.add(
            "the produced file reaches the panel",
            artifact is not None,
            f"file: {(artifact or {}).get('filename')}",
            elapsed,
        )

        done = await panel.wait_for("task.done", mark, timeout=60)
        report.add(
            "task completes cleanly",
            done is not None and done.get("status") == "completed",
            f"summary: {(done or {}).get('summary', '')[:70]!r}",
        )

        # ── 5. the artifact is actually fetchable over HTTP ──────────────────
        if artifact and artifact.get("url"):
            async with session.get(artifact["url"]) as response:
                body = await response.read()
            report.add(
                "artifact URL serves the real bytes",
                response.status == 200 and len(body) > 0,
                f"HTTP {response.status}, {len(body)} bytes",
            )
            # The task id is the only access control on a public endpoint.
            forged = artifact["url"].replace(artifact["url"].split("/")[-2], "*")
            async with session.get(forged) as response:
                report.add(
                    "artifact URL cannot be guessed with a glob",
                    response.status == 404,
                    f"GET .../*/{artifact['filename']} -> HTTP {response.status}",
                )

        # ── 6. the sandbox held ─────────────────────────────────────────────
        home_pollution = [
            p.name
            for p in Path.home().iterdir()
            if p.is_file() and p.stat().st_mtime > boot and p.suffix in {".png", ".txt", ".csv"}
        ]
        report.add(
            "the agent wrote nothing outside its workspace",
            not home_pollution,
            f"unexpected files in $HOME: {home_pollution}" if home_pollution else "",
        )

        # ── 7. reconnect does not re-post to chat ───────────────────────────
        second = Panel(session, SPACE)
        await second.open()
        replayed = [f for f in second.frames if f.get("replay")]
        report.add(
            "a reconnecting panel is caught up",
            bool(replayed),
            f"{len(replayed)} frames replayed",
        )
        report.add(
            "every replayed frame is marked so it is not re-posted",
            all(f.get("replay") for f in second.of("answer") + second.of("chat")),
        )
        report.add(
            "a second panel is told it does not lead",
            second.leader is False,
            "otherwise every result posts once per open panel",
        )
        await second.close()

        # ── 8. health reports reality ───────────────────────────────────────
        async with session.get(f"http://127.0.0.1:{PORT}/healthz") as response:
            health = await response.json()
        report.add(
            "health endpoint reports the live backend",
            health.get("backend", {}).get("ok") is True,
            f"backend={health.get('backend', {}).get('name')}",
        )

    finally:
        await panel.close()
        await session.close()
        await orch.stop()
        await backend.close()
        await runner.cleanup()
        await store.close()
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n{'─' * 62}")
    print(f"{GREEN if report.ok else RED}{report.summary()}{RESET}\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
