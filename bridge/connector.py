"""Makes the webhook reachable from the internet, in one of three ways:

  quick       Cloudflare quick tunnel: no account, no domain. The address
              (*.trycloudflare.com) changes on every start; on_url() is called
              each time so the LINE webhook can be updated.
  cloudflare  A Cloudflare tunnel you created, with your own hostname. Its
              public hostname must point to http://localhost:<port>.
  direct      Your own domain pointing at this computer, ports 80/443
              forwarded by the router. Caddy gets the HTTPS certificate.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from . import binaries
from .procs import child_preexec
from .settings import Settings

log = logging.getLogger("bridge.connector")

STARTUP_TIMEOUT = 90


def clean_hostname(value: str) -> str:
    """'https://bot.example.com/callback' -> 'bot.example.com'"""
    value = (value or "").strip()
    if "://" in value:
        value = urlsplit(value).netloc
    return value.split("/")[0].strip().lower()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def caddyfile(hostname: str, port: int) -> str:
    return (
        "{\n\tadmin off\n}\n\n"
        f"{hostname} {{\n"
        "\thandle /callback {\n"
        f"\t\treverse_proxy 127.0.0.1:{port}\n"
        "\t}\n"
        "\thandle {\n\t\trespond 404\n\t}\n"
        "}\n"
    )


class Connector:
    def __init__(self, settings: Settings, on_url: Callable[[str], Awaitable[None]],
                 bin_dir: Path | None = None):
        self.s = settings
        self.on_url = on_url
        self.bin_dir = bin_dir or settings.data_dir / "bin"
        self.status = "stopped"       # stopped | starting | running | error
        self.mode = ""
        self.public_url = ""
        self.message = ""
        self.lines: deque[str] = deque(maxlen=80)
        self._proc: subprocess.Popen | None = None
        self._task: asyncio.Task | None = None
        self._log_path = settings.data_dir / "connector.log"

    def snapshot(self) -> dict:
        return {"mode": self.mode, "status": self.status, "public_url": self.public_url,
                "message": self.message, "log": list(self.lines)[-15:]}

    # -- control ---------------------------------------------------------------------
    async def apply(self) -> None:
        """(Re)start with the current settings."""
        await self.stop()
        self.mode = self.s.connect_mode
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._kill()
        self.status, self.public_url, self.message = "stopped", "", ""

    async def _run(self) -> None:
        backoff = 5
        while True:
            try:
                url = await self._start_once()
                self.status, self.public_url, self.message = "running", url, ""
                log.info("reachable at %s", url)
                try:
                    await self.on_url(url)
                except Exception:
                    log.exception("on_url failed")
                backoff = 5
                code = await asyncio.to_thread(self._proc.wait)
                self.status, self.message = "error", f"连接程序意外停止（代码 {code}），稍后自动重启。"
                log.warning("connector process exited with %s", code)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.status, self.message = "error", str(e)
                log.warning("connector failed: %s", e)
            self._kill()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    # -- one start attempt ------------------------------------------------------------------
    async def _start_once(self) -> str:
        self.status, self.public_url = "starting", ""
        mode = self.mode
        if mode in ("cloudflare", "direct") and not clean_hostname(self.s.public_hostname):
            raise RuntimeError("请填写公开网址（域名）。")
        if mode == "cloudflare" and not self.s.tunnel_token.strip():
            raise RuntimeError("请填写 Cloudflare 隧道令牌。")
        tool = "caddy" if mode == "direct" else "cloudflared"
        if not binaries.find(tool, self.bin_dir):
            self.message = f"第一次使用，正在下载 {tool}…"
        exe = await asyncio.to_thread(binaries.ensure, tool, self.bin_dir)
        self.message = f"正在启动 {tool}…"

        if mode == "quick":
            mport = free_port()
            self._spawn([exe, "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{mport}",
                         "--url", f"http://127.0.0.1:{self.s.port}"])
            host = await self._poll_quicktunnel(mport)
            await self._poll_ready(mport)      # the address exists before the tunnel is connected
            return f"https://{host}"

        if mode == "cloudflare":
            mport = free_port()
            self._spawn([exe, "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{mport}", "run"],
                        env={"TUNNEL_TOKEN": self.s.tunnel_token.strip()})
            await self._poll_ready(mport)
            return f"https://{clean_hostname(self.s.public_hostname)}"

        # direct
        host = clean_hostname(self.s.public_hostname)
        cdir = self.s.data_dir / "caddy"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "Caddyfile").write_text(caddyfile(host, self.s.port), encoding="utf-8")
        self._spawn([exe, "run", "--config", str(cdir / "Caddyfile"), "--adapter", "caddyfile"],
                    env={"XDG_DATA_HOME": str(cdir / "data"), "XDG_CONFIG_HOME": str(cdir / "config")})
        await asyncio.sleep(3)
        self._check_alive()
        return f"https://{host}"

    async def _poll_quicktunnel(self, mport: int) -> str:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        async with httpx.AsyncClient(timeout=3) as c:
            while time.monotonic() < deadline:
                self._check_alive()
                try:
                    host = (await c.get(f"http://127.0.0.1:{mport}/quicktunnel")).json().get("hostname")
                    if host:
                        return host
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(1)
        raise RuntimeError("快速隧道启动超时，请检查网络。")

    async def _poll_ready(self, mport: int) -> None:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        async with httpx.AsyncClient(timeout=3) as c:
            while time.monotonic() < deadline:
                self._check_alive()
                try:
                    r = await c.get(f"http://127.0.0.1:{mport}/ready")
                    if r.status_code == 200 and (r.json().get("readyConnections") or 0) > 0:
                        return
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(1)
        if self.mode == "quick":
            raise RuntimeError("连不上 Cloudflare。请检查网络，或防火墙是否挡住了 cloudflared。")
        raise RuntimeError("Cloudflare 隧道连不上，请检查隧道令牌和网络。")

    # -- process plumbing ------------------------------------------------------------------
    def _check_alive(self) -> None:
        if self._proc and self._proc.poll() is not None:
            tail = " / ".join(list(self.lines)[-3:])
            raise RuntimeError(f"连接程序启动失败：{tail or '没有输出'}")

    def _spawn(self, cmd: list[str], env: dict | None = None) -> None:
        self.lines.clear()
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["preexec_fn"] = child_preexec()
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env={**os.environ, **(env or {})}, **kwargs)
        threading.Thread(target=self._pump, args=(self._proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen) -> None:
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._log_path, "a", encoding="utf-8") as f:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self.lines.append(line[-300:])
                    f.write(line + "\n")
                    f.flush()

    def _kill(self) -> None:
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
