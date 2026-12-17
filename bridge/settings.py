"""Settings: saved by the setup page in data/settings.json.

Environment variables (or a .env file) override the file, which suits Docker.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# Settings the setup page edits and saves. Env var name -> attribute.
SAVED = {
    "LINE_CHANNEL_SECRET": "channel_secret",
    "LINE_CHANNEL_ACCESS_TOKEN": "access_token",
    "OWNER_USER_ID": "owner_user_id",
    "CONNECT_MODE": "connect_mode",
    "TUNNEL_TOKEN": "tunnel_token",
    "PUBLIC_HOSTNAME": "public_hostname",
    "PUSH_WHEN_DONE": "push_when_done",
    "PUSH_DAILY_LIMIT": "push_daily_limit",
    "GROUPS_ENABLED": "groups_enabled",
    "ALERT_KEYWORDS": "alert_keywords",
    "ALERT_PUSH": "alert_push",
    "GROUP_KEEP_DAYS": "group_keep_days",
}
# Settings that only come from the environment.
ENV_ONLY = {
    "MUSE_CLI": "muse_cli",
    "MUSE_WAIT": "muse_wait",
    "REPLY_BUDGET": "reply_budget",
    "FOLLOWUP_MINUTES": "followup_minutes",
    "FOLLOWUP_INTERVAL": "followup_interval",
    "MUSE_THREAD_TITLE": "thread_title",
    "HOST": "host",
    "PORT": "port",
    "ADMIN_PORT": "admin_port",
    "LINE_API_BASE": "line_api_base",
}
CONNECT_MODES = ("quick", "cloudflare", "direct")


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines; real environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _convert(current, raw: str):
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    return raw.strip()


@dataclass
class Settings:
    # LINE
    channel_secret: str = ""
    access_token: str = ""
    owner_user_id: str = ""
    # How LINE reaches this computer
    connect_mode: str = "quick"          # quick | cloudflare | direct
    tunnel_token: str = ""               # cloudflare mode
    public_hostname: str = ""            # cloudflare and direct modes
    # Push (counts against the LINE monthly quota)
    push_when_done: bool = False
    push_daily_limit: int = 5
    # Group chats (off by default; each group is switched on by the owner with /watch)
    groups_enabled: bool = False
    alert_keywords: str = ""             # comma or newline separated
    alert_push: bool = False             # push keyword alerts (counts toward push_daily_limit)
    group_keep_days: int = 7
    # Muse
    muse_cli: str = ""
    muse_wait: int = 600
    thread_title: str = "LINE"
    # Timing
    reply_budget: float = 45.0
    followup_minutes: int = 10
    followup_interval: int = 30
    # Server
    host: str = "127.0.0.1"
    port: int = 8000                     # public webhook (only /callback)
    admin_port: int = 8765               # setup page, this computer only
    line_api_base: str = "https://api.line.me"
    data_dir: Path = Path("data")
    env_locked: list = field(default_factory=list)

    @property
    def path(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def line_ready(self) -> bool:
        return bool(self.channel_secret and self.access_token)

    @classmethod
    def load(cls, data_dir: Path | None = None, env_file: Path | None = Path(".env")) -> "Settings":
        if env_file is not None:
            load_dotenv(env_file)
        data_dir = Path(data_dir or os.environ.get("DATA_DIR") or "data")
        s = cls(data_dir=data_dir)
        if s.path.is_file():
            try:
                saved = json.loads(s.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            for attr in SAVED.values():
                if attr in saved:
                    setattr(s, attr, saved[attr])
        for env, attr in {**SAVED, **ENV_ONLY}.items():
            raw = os.environ.get(env)
            if raw is not None and raw.strip() != "":
                setattr(s, attr, _convert(getattr(s, attr), raw))
                if env in SAVED:
                    s.env_locked.append(attr)
        s.line_api_base = s.line_api_base.rstrip("/")
        if s.connect_mode not in CONNECT_MODES:
            s.connect_mode = "quick"
        return s

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        data = {attr: getattr(self, attr) for attr in SAVED.values()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)        # holds the LINE token
        os.replace(tmp, self.path)
