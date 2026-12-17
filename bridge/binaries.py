"""Find cloudflared / caddy, or download the official build into data/bin."""
from __future__ import annotations

import io
import logging
import os
import platform
import shutil
import stat
import tarfile
from pathlib import Path

import httpx

log = logging.getLogger("bridge.binaries")


def _os_arch() -> tuple[str, str]:
    system = platform.system().lower()            # windows | linux | darwin
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    return system, arch


def exe_name(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def _cloudflared_url(system: str, arch: str) -> tuple[str, bool]:
    base = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
    if system == "windows":
        return base + "cloudflared-windows-amd64.exe", False
    if system == "darwin":
        return base + f"cloudflared-darwin-{arch}.tgz", True
    return base + f"cloudflared-linux-{arch}", False


def _caddy_url(system: str, arch: str) -> tuple[str, bool]:
    # Caddy's official download service returns the plain binary.
    return f"https://caddyserver.com/api/download?os={system}&arch={arch}", False


SOURCES = {"cloudflared": _cloudflared_url, "caddy": _caddy_url}


def find(name: str, bin_dir: Path) -> str | None:
    local = bin_dir / exe_name(name)
    if local.is_file():
        return str(local)
    return shutil.which(name)


def ensure(name: str, bin_dir: Path, client: httpx.Client | None = None) -> str:
    """Path to the tool, downloading it into bin_dir the first time. Blocking."""
    found = find(name, bin_dir)
    if found:
        return found
    system, arch = _os_arch()
    url, is_tgz = SOURCES[name](system, arch)
    log.info("downloading %s from %s", name, url)
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=300)
    try:
        r = client.get(url)
        r.raise_for_status()
        data = r.content
    finally:
        if own:
            client.close()
    if is_tgz:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            member = next(m for m in tar.getmembers() if m.isfile() and Path(m.name).name == name)
            data = tar.extractfile(member).read()
    if len(data) < 1_000_000:
        raise RuntimeError(f"download of {name} looks wrong ({len(data)} bytes)")
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / exe_name(name)
    tmp = target.with_suffix(".part")
    tmp.write_bytes(data)
    if os.name != "nt":
        tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(tmp, target)
    return str(target)
