"""Daemon entrypoint.

Two modes, one pipeline:

* live      — Zoom RTMS webhooks feed the bus
* --replay  — a recorded transcript feeds the *same* bus

Everything downstream of the bus is identical in both, so replay is a real
end-to-end exercise rather than a mock. It is also the only way to work on this
without a provisioned Zoom account.

Startup is deliberately loud. The previous version created its model client
lazily inside the detector, so an expired credential surfaced as a swallowed
exception and a pipeline that simply went quiet — every meeting looked like the
product was broken with no indication why. Boot now proves the backend works
before accepting a single utterance, or refuses to start.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv

# Export .env into os.environ so the RTMS SDK can read ZM_RTMS_*.
#
# override=False (the default) so an explicit shell variable wins, which is what
# `ATRIUM_PORT=9000 python -m atrium` obviously ought to do. The risk this trades
# against — a stale export silently beating .env — is covered by the startup
# banner, which prints the settings actually in effect.
load_dotenv(override=False)

from .agent.backends import BackendUnavailable, build_backend  # noqa: E402
from .bus import EventBus  # noqa: E402
from .detect.detector import ActionItemDetector  # noqa: E402
from .ingest.replay import TranscriptReplay  # noqa: E402
from .ingest.rtms_ingest import RtmsIngest  # noqa: E402
from .ingest.teamchat_ingest import TeamChatIngest  # noqa: E402
from .orchestrator import Orchestrator  # noqa: E402
from .settings import get_settings  # noqa: E402
from .store import Store  # noqa: E402
from .surfaces.panel import PanelHub, PanelSurface  # noqa: E402
from .surfaces.teamchat import TeamChatSurface  # noqa: E402
from .web.server import build_app  # noqa: E402

log = logging.getLogger("atrium")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="atrium")
    parser.add_argument(
        "--replay",
        type=Path,
        help="Replay a JSONL transcript through the live pipeline instead of joining Zoom.",
    )
    parser.add_argument("--space", default="replay-space", help="Space id to use for replay.")
    parser.add_argument("--speed", type=float, default=1.0, help="Replay speed multiplier.")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument(
        "--backend",
        default=None,
        help="Override ATRIUM_AGENT_BACKEND (claude, copilot, local, auto).",
    )
    return parser.parse_args(argv)


def _banner(settings, backend_name: str) -> None:
    """Say plainly what will and will not work, before anyone joins a call."""
    lines = [
        f"backend        : {backend_name}",
        f"wake words     : {', '.join(settings.wake_words)}",
        f"ambient        : {'on' if settings.ambient else 'off (addressed requests only)'}",
        f"guard          : {'enforcing' if settings.enforce_guard else 'OFF — agents unsandboxed'}",
        f"listening on   : {settings.host}:{settings.port}",
        f"public url     : {settings.public_url}",
        f"RTMS (listen)  : {'configured' if settings.rtms_enabled else 'NOT configured'}",
        f"Team Chat      : {'configured' if settings.team_chat_enabled else 'not configured'}",
    ]
    log.info("Atrium ready\n    " + "\n    ".join(lines))
    if not settings.rtms_enabled:
        log.warning(
            "No RTMS credentials: Atrium cannot hear a meeting. "
            "Type into the panel, or run with --replay."
        )
    if settings.public_url.startswith("http://localhost"):
        log.warning(
            "ATRIUM_PUBLIC_URL is localhost — Zoom cannot reach webhooks or "
            "artifact images. Start a tunnel and set it."
        )


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    if args.backend:
        settings.agent_backend = args.backend

    try:
        backend = await build_backend(settings)
    except BackendUnavailable as exc:
        log.error("No agent backend is available.\n%s", exc)
        log.error(
            "Fix one of:\n"
            "  * Claude  — install the CLI and sign in (`claude`), or set ANTHROPIC_API_KEY\n"
            "  * Copilot — set COPILOT_GITHUB_TOKEN to a PAT on a Copilot-entitled account\n"
            "  * Offline — ATRIUM_AGENT_BACKEND=local for a deterministic, no-network demo"
        )
        return 2

    bus = EventBus(asyncio.get_running_loop(), maxsize=settings.bus_queue_size)
    store = Store(settings.db_path)
    await store.connect()

    hub = PanelHub()
    panel = PanelSurface(hub)
    chat = TeamChatSurface(settings=settings) if settings.team_chat_enabled else None
    if chat is None:
        log.info("Team Chat not configured — results stay in the panel and meeting chat")

    orchestrator = Orchestrator(
        bus,
        store,
        panel,
        backend,
        chat=chat,
        settings=settings,
        detector=ActionItemDetector(store, settings=settings, backend=backend),
    )
    hub.on_action = orchestrator.handle_panel_action
    hub.on_ask = orchestrator.handle_panel_ask

    def on_meeting_state(space_id: str, live: bool) -> None:
        # RTMS stopped (or was interrupted): the meeting is over, so cancel its
        # running work, drop its state, and forget the panel replay buffer.
        # Without this, every meeting's state accrued for the daemon's lifetime.
        if not live:
            log.info("meeting ended: %s — releasing its state", space_id)
            orchestrator.end_space(space_id)
            hub.forget(space_id)

    rtms = (
        RtmsIngest(bus, settings, on_meeting_state=on_meeting_state)
        if settings.rtms_enabled
        else None
    )
    teamchat = TeamChatIngest(bus, settings)

    app = build_app(
        settings=settings,
        orchestrator=orchestrator,
        hub=hub,
        rtms=rtms,
        teamchat=teamchat,
        store=store,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.host, settings.port)
    await site.start()
    log.info("serving on http://%s:%s", settings.host, settings.port)

    await orchestrator.start()
    _banner(settings, backend.name)

    tasks: list[asyncio.Task] = []
    if args.replay:
        replay = TranscriptReplay(bus, args.replay, args.space, speed=args.speed)
        tasks.append(asyncio.create_task(replay.run(), name="replay"))
        log.info("replaying %s at %.1fx into space %s", args.replay, args.speed, args.space)
    elif rtms is not None:
        tasks.append(asyncio.create_task(rtms.run(), name="rtms"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if rtms is not None:
            await rtms.close()
        await orchestrator.stop()
        await backend.close()
        if chat is not None:
            await chat.close()
        await runner.cleanup()
        await store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
