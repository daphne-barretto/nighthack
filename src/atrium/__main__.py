"""Daemon entrypoint.

Two modes, one pipeline:

* live      — Zoom RTMS + Team Chat webhooks feed the bus
* --replay  — a recorded transcript feeds the *same* bus

Replay exists because RTMS needs developer credits and account-level admin enablement,
which cannot be provisioned from here. Everything downstream of the bus is identical in
both modes, so replay is a real end-to-end exercise of the system, not a mock.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
from pathlib import Path

from aiohttp import web
from copilot import CopilotClient
from dotenv import load_dotenv

# Export .env into os.environ so Copilot / RTMS SDKs can read COPILOT_* and ZM_RTMS_*.
# override=True so a stale shell export of ATRIUM_MODEL etc. cannot silently beat .env.
load_dotenv(override=True)

from .agent.runner import AgentRunner
from .bus import EventBus
from .detect.detector import ActionItemDetector
from .ingest.replay import TranscriptReplay
from .ingest.rtms_ingest import RtmsIngest
from .ingest.teamchat_ingest import TeamChatIngest
from .orchestrator import Orchestrator
from .settings import get_settings
from .store import Store
from .surfaces.base import CompositeSurface, NullSurface
from .surfaces.panel import PanelHub, PanelSurface
from .surfaces.teamchat import TeamChatSurface
from .web.server import build_app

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
        "--skip-preflight",
        action="store_true",
        help="Skip the startup model-availability check.",
    )
    return parser.parse_args(argv)


async def start_shared_client(settings) -> CopilotClient | None:
    """Start the one Copilot CLI client shared by the detector and agent runner.

    Warming it once at boot means the first detection and the first agent task
    skip the multi-second CLI cold start. Returns None on failure so callers
    fall back to lazy per-component clients.
    """
    client = CopilotClient(**settings.copilot_auth_kwargs())
    try:
        async with asyncio.timeout(120):
            await client.start()
        return client
    except Exception:
        log.warning("could not pre-start Copilot client — will start lazily", exc_info=True)
        with contextlib.suppress(Exception):
            await client.stop()
        return None


async def preflight_models(settings, client: CopilotClient | None) -> None:
    """Fail fast if a configured model isn't available to this account.

    Without this, an unavailable model surfaces much later as a swallowed
    exception inside the detector or agent runner — the pipeline just goes
    quiet, which is the hardest possible failure to debug live in a meeting.
    """
    if client is None:
        log.warning("no Copilot client — skipping model preflight")
        return
    try:
        async with asyncio.timeout(60):
            available = {getattr(m, "id", str(m)) for m in await client.list_models()}
    except TimeoutError:
        log.warning("model preflight timed out — continuing without validation")
        return
    except Exception:
        log.warning("model preflight failed — continuing without validation", exc_info=True)
        return

    wanted = {"ATRIUM_MODEL": settings.model, "ATRIUM_DETECTOR_MODEL": settings.detector_model}
    missing = {k: v for k, v in wanted.items() if v not in available}
    if missing:
        raise SystemExit(
            "Configured model(s) unavailable: "
            + ", ".join(f"{k}={v!r}" for k, v in missing.items())
            + "\nAvailable: "
            + ", ".join(sorted(available))
        )
    log.info("models ok: %s (agent), %s (detector)", settings.model, settings.detector_model)


async def run(args: argparse.Namespace) -> None:
    settings = get_settings()
    copilot = await start_shared_client(settings)
    if not args.skip_preflight:
        await preflight_models(settings, copilot)
    bus = EventBus(asyncio.get_running_loop())

    store = Store(settings.db_path)
    await store.connect()

    hub = PanelHub()
    surfaces = [PanelSurface(hub)]
    if settings.team_chat_enabled:
        surfaces.append(TeamChatSurface(settings=settings))
    else:
        log.warning("Team Chat credentials absent — persistent chat delivery disabled")
        surfaces.append(NullSurface())
    surface = CompositeSurface(surfaces)

    orchestrator = Orchestrator(
        bus,
        store,
        surface,
        settings=settings,
        runner=AgentRunner(store, settings, client=copilot),
        detector=ActionItemDetector(store, settings=settings, client=copilot),
    )
    hub.on_action = orchestrator.handle_panel_action
    hub.on_reply = orchestrator.handle_panel_reply

    rtms = RtmsIngest(bus, settings) if settings.rtms_enabled else None
    teamchat = TeamChatIngest(bus, settings)

    app = build_app(
        settings=settings, orchestrator=orchestrator, hub=hub, rtms=rtms, teamchat=teamchat
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.host, settings.port)
    await site.start()
    log.info("serving on http://%s:%s (public: %s)", settings.host, settings.port,
             settings.public_url)

    await orchestrator.start()

    tasks: list[asyncio.Task] = []
    if args.replay:
        replay = TranscriptReplay(bus, args.replay, args.space, speed=args.speed)
        tasks.append(asyncio.create_task(replay.run(), name="replay"))
        log.info("replaying %s at %.1fx into space %s", args.replay, args.speed, args.space)
    elif rtms is not None:
        tasks.append(asyncio.create_task(rtms.run(), name="rtms"))
    else:
        log.warning("no RTMS credentials and no --replay: only Team Chat webhooks will be read")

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
        await orchestrator.stop()
        await surface.close()
        await runner.cleanup()
        await store.close()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
