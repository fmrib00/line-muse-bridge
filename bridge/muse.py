"""Talks to Muse through the unofficial muse-cli command-line client.

muse-cli is run as a subprocess (one call at a time) and prints JSON.
Exit codes, from muse-cli's own main(): 2 = login (cookies) expired or invalid,
3 = gateway error, 4 = timeout.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .procs import child_preexec

log = logging.getLogger("bridge.muse")

EXIT_AUTH = 2
# Where muse-cli keeps its login (the same path on every OS).
MUSE_CLI_DIR = Path.home() / ".config" / "muse-cli"


def normalize_cookie(raw: str) -> str:
    """Accept 'hatch_sess=...; other=...', a JSON object, or the bare hatch_sess value."""
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if not text:
        raise ValueError("请贴上 cookie。")
    if text.startswith("{"):
        try:
            if not json.loads(text).get("hatch_sess"):
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("JSON 里没有 hatch_sess。")
        return text
    if "=" not in text:
        return f"hatch_sess={text}"
    if "hatch_sess=" not in text:
        raise ValueError("cookie 里必须有 hatch_sess。")
    return " ".join(text.split())


def write_cookie(raw: str, config_dir: Path | None = None) -> None:
    d = config_dir or MUSE_CLI_DIR
    d.mkdir(parents=True, exist_ok=True)
    f = d / "cookies.txt"
    f.write_text(normalize_cookie(raw) + "\n", encoding="utf-8")
    if os.name != "nt":
        f.chmod(0o600)
    (d / "tokens.json").unlink(missing_ok=True)   # make muse-cli log in again with the new cookie


class MuseError(RuntimeError):
    pass


class MuseAuthError(MuseError):
    pass


@dataclass
class MuseReply:
    text: str | None      # None: Muse did not answer within the wait
    seq: int = 0          # position of the reply in the chat history


def find_muse_cli(configured: str = "") -> str:
    if configured:
        return configured
    # Installed into the same virtualenv as this bridge?
    here = Path(sys.executable).parent
    for name in ("muse-cli.exe", "muse-cli"):
        if (here / name).is_file():
            return str(here / name)
    return shutil.which("muse-cli") or ""


def is_assistant(msg: dict) -> bool:
    return "assistant" in str(msg.get("role") or "").lower()


class MuseClient:
    def __init__(self, exe: str):
        self.exe = exe
        self._lock = asyncio.Lock()   # one muse-cli call at a time

    # -- process plumbing ----------------------------------------------------------
    def _run_sync(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_COLOR="1")
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["preexec_fn"] = child_preexec()
        return subprocess.run([self.exe, *args], capture_output=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL, **kwargs)

    async def _call_once(self, args: list[str], timeout: float):
        if not self.exe:
            raise MuseError("找不到 muse-cli，请重新运行安装程序。")
        try:
            p = await asyncio.to_thread(self._run_sync, args, timeout)
        except subprocess.TimeoutExpired:
            raise MuseError(f"muse-cli {args[0]} timed out after {int(timeout)}s")
        except OSError as e:
            raise MuseError(f"could not start muse-cli: {e}")
        stdout = p.stdout.decode("utf-8", "replace")
        stderr = p.stderr.decode("utf-8", "replace").strip()
        if p.returncode == EXIT_AUTH:
            raise MuseAuthError(stderr[-300:] or "login expired")
        if p.returncode != 0:
            raise MuseError(f"muse-cli {args[0]} exit {p.returncode}: {stderr[-300:]}")
        try:
            return json.loads(stdout)
        except ValueError:
            raise MuseError(f"muse-cli {args[0]} printed no JSON: {stdout[-200:]!r}")

    async def _call(self, args: list[str], timeout: float):
        """Run one muse-cli command (one at a time)."""
        async with self._lock:
            return await self._call_once(args, timeout)

    # -- Muse operations ---------------------------------------------------------------
    async def send(self, text: str, thread: str | None, wait: int) -> MuseReply:
        args = ["send", text, "--wait", str(wait)]
        if thread:
            args += ["--thread", thread]
        d = await self._call(args, timeout=wait + 90)
        reply = d.get("reply") if isinstance(d, dict) else None
        if not reply:
            return MuseReply(text=None)
        return MuseReply(text=reply.get("text") or "", seq=int(reply.get("seq") or 0))

    async def history(self, thread: str | None, limit: int = 10) -> list[dict]:
        args = ["history", "--limit", str(limit)]
        if thread:
            args += ["--thread", thread]
        d = await self._call(args, timeout=90)
        return d if isinstance(d, list) else []

    async def new_thread(self, title: str) -> str:
        d = await self._call(["session-start", "--title", title], timeout=90)
        sid = (d or {}).get("session_id") or (d or {}).get("id")
        if not sid:
            raise MuseError(f"session-start returned no id: {d!r}"[:300])
        return sid

    async def status(self) -> dict:
        d = await self._call(["status"], timeout=90)
        return d if isinstance(d, dict) else {}
