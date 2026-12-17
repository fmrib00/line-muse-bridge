"""Run the bridge:  python -m bridge  [--no-browser]

Two local servers:
  127.0.0.1:8000  POST /callback, the LINE webhook (reached through the tunnel or Caddy)
  127.0.0.1:8765  the setup page (this computer only)
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import logging.handlers
import os
import signal
import socket
import sys
import webbrowser

import uvicorn

from . import __version__
from .admin import create_admin_app
from .app import create_public_app
from .procs import kill_children_on_exit
from .service import Service
from .settings import Settings

log = logging.getLogger("bridge")


def setup_logging(settings: Settings) -> None:
    # pythonw.exe (no console) has no stdout/stderr; give libraries somewhere to write.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(settings.data_dir / "bridge.log", maxBytes=1_000_000,
                                             backupCount=3, encoding="utf-8"),
        logging.StreamHandler(),
    ]
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


class Server(uvicorn.Server):
    """uvicorn re-raises Ctrl+C/SIGTERM after it stops, which would end the
    process before cleanup runs. We handle the signals ourselves instead."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def server(app, host: str, port: int) -> Server:
    cfg = uvicorn.Config(app, host=host, port=port, log_config=None, access_log=False,
                         lifespan="off", log_level="warning")
    return Server(cfg)


def on_stop_signal(loop: asyncio.AbstractEventLoop, stop) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop)
        except (NotImplementedError, RuntimeError):      # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop))


def port_busy(host: str, port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind((host, port))
            return False
        except OSError:
            return True


async def amain(open_browser: bool) -> None:
    settings = Settings.load()
    setup_logging(settings)
    url = f"http://127.0.0.1:{settings.admin_port}/"
    if port_busy("127.0.0.1", settings.admin_port) or port_busy(settings.host, settings.port):
        # Most likely the bridge is already running (e.g. started at logon): just show its page.
        log.warning("port %s or %s is in use; is the bridge already running?", settings.admin_port, settings.port)
        if open_browser:
            webbrowser.open(url)
        return
    kill_children_on_exit()
    svc = Service(settings)
    public = server(create_public_app(settings, svc.bridge), settings.host, settings.port)
    admin = server(create_admin_app(svc), "127.0.0.1", settings.admin_port)
    log.info("line-muse-bridge %s  setup page: %s   webhook: http://%s:%s/callback",
             __version__, url, settings.host, settings.port)

    def stop():
        public.should_exit = admin.should_exit = True

    loop = asyncio.get_running_loop()
    on_stop_signal(loop, stop)
    await svc.start()
    if open_browser and not (settings.line_ready and settings.owner_user_id):
        loop.call_later(1.5, webbrowser.open, url)
    try:
        results = await asyncio.gather(public.serve(), admin.serve(), return_exceptions=True)
        if not (public.started and admin.started):
            log.error("could not start (port %s or %s in use?) %s", settings.port, settings.admin_port,
                      [r for r in results if isinstance(r, BaseException)])
    finally:
        await svc.stop()
        await svc.line.aclose()


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m bridge")
    p.add_argument("--no-browser", action="store_true", help="do not open the setup page")
    p.add_argument("--open", action="store_true", help="only open the setup page of a running bridge")
    args = p.parse_args()
    if args.open:
        webbrowser.open(f"http://127.0.0.1:{Settings.load().admin_port}/")
        return
    try:
        asyncio.run(amain(open_browser=not args.no_browser))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
