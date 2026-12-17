"""Wires everything together and holds the state the setup page shows."""
from __future__ import annotations

import asyncio
import logging
import time

from .app import Bridge
from .connector import Connector, clean_hostname
from .line_api import LineAPI, LineError
from . import muse as muse_mod
from .muse import MuseAuthError, MuseClient, MuseError, find_muse_cli, write_cookie
from .settings import CONNECT_MODES, Settings
from .groups import parse_keywords
from .store import Store

log = logging.getLogger("bridge.service")


def explain_test(result: dict) -> str:
    """Turn LINE's webhook test result into advice."""
    if result.get("success"):
        return ""
    code = int(result.get("statusCode") or 0)
    if code == 401:
        return "Channel secret 不正确：LINE 送来的签名验证失败。请重新填写 Channel secret。"
    if code <= 0:
        return "LINE 连不到这个网址。请检查连线方式（隧道或端口转发）是否正常。"
    if code == 404:
        return "网址能连上，但路径不对。Cloudflare 隧道的服务要设成 http://localhost:8000。"
    if code in (502, 503, 504, 530):
        return "网址能连上，但到不了本程序。Cloudflare 隧道的服务要设成 http://localhost:8000。"
    return f"LINE 测试失败：HTTP {code} {result.get('reason') or ''}".strip()


class Service:
    def __init__(self, settings: Settings, line: LineAPI | None = None, muse: MuseClient | None = None,
                 store: Store | None = None, connector_cls=Connector):
        self.s = settings
        self.store = store or Store(settings.data_dir / "state.json")
        self.line = line or LineAPI(settings.access_token, settings.line_api_base)
        self.muse = muse or MuseClient(find_muse_cli(settings.muse_cli))
        self.bridge = Bridge(settings, self.store, self.muse, self.line)
        self.connector = connector_cls(settings, on_url=self.on_public_url)
        self.bot: dict = {}
        self.line_error = ""
        self.muse_state = {"ok": None, "vm_id": "", "error": "", "checked": 0}
        self.webhook = {"endpoint": "", "set": False, "active": None, "test": None, "advice": "", "checked": 0}
        self._webhook_lock = asyncio.Lock()

    # -- lifecycle -------------------------------------------------------------------
    async def start(self) -> None:
        self.bridge.start()
        if self.s.line_ready:
            await self.refresh_bot()
            await self.connector.apply()
        self.bridge.spawn(self.check_muse())

    async def stop(self) -> None:
        await self.connector.stop()
        await self.bridge.stop()

    # -- LINE ------------------------------------------------------------------------------
    async def refresh_bot(self) -> None:
        try:
            info = await self.line.bot_info()
            self.bot = {k: info.get(k) for k in ("displayName", "basicId", "pictureUrl")}
            self.line_error = ""
        except LineError as e:
            self.bot = {}
            self.line_error = ("Channel access token 无效。" if e.status in (401, 403)
                               else f"连不上 LINE：{e}")

    async def save_line(self, secret: str, token: str) -> None:
        secret, token = secret.strip(), token.strip()
        if token:
            self.line.set_token(token)
            await self.refresh_bot()
            if self.line_error:
                self.line.set_token(self.s.access_token)
                raise ValueError(self.line_error)
            self.s.access_token = token
        if secret:
            self.s.channel_secret = secret
        if not self.s.line_ready:
            raise ValueError("Channel secret 和 Channel access token 都要填写。")
        self.s.save()
        if self.connector.status == "running" and self.connector.public_url:
            self.bridge.spawn(self.on_public_url(self.connector.public_url))
        elif self.connector.status in ("stopped", "error"):
            await self.connector.apply()

    async def on_public_url(self, url: str) -> None:
        """The public address is known (or changed): point the LINE webhook at it."""
        endpoint = url.rstrip("/") + "/callback"
        self.webhook = {"endpoint": endpoint, "set": False, "active": None, "test": None,
                        "advice": "正在设置 LINE webhook…", "checked": 0}
        try:
            await self.line.set_webhook(endpoint)
            self.webhook["set"] = True
        except LineError as e:
            self.webhook["advice"] = f"无法设置 webhook 网址：{e}"
            return
        await self.check_webhook()

    async def check_webhook(self, tries: int = 6) -> None:
        async with self._webhook_lock:
            result: dict = {}
            for i in range(tries):
                try:
                    result = await self.line.test_webhook()
                except LineError as e:
                    result = {"success": False, "statusCode": e.status, "reason": str(e)}
                if result.get("success") or int(result.get("statusCode") or 0) == 401:
                    break
                if i < tries - 1:       # a new tunnel address can take a few seconds to work
                    await asyncio.sleep(5)
            active = None
            try:
                info = await self.line.get_webhook()
                active = bool(info.get("active"))
                self.webhook["endpoint"] = info.get("endpoint") or self.webhook["endpoint"]
            except LineError:
                pass
            advice = explain_test(result)
            if not advice and active is False:
                advice = "请到 LINE Developers 主控台 → Messaging API，打开「Use webhook」。"
            self.webhook.update({"test": result, "active": active, "advice": advice, "checked": time.time()})

    # -- connection ------------------------------------------------------------------------
    async def save_connect(self, mode: str, tunnel_token: str = "", public_hostname: str = "") -> None:
        if mode not in CONNECT_MODES:
            raise ValueError("未知的连线方式。")
        host = clean_hostname(public_hostname) or self.s.public_hostname
        if mode in ("cloudflare", "direct") and not host:
            raise ValueError("请填写公开网址（域名）。")
        if mode == "cloudflare" and not (tunnel_token.strip() or self.s.tunnel_token):
            raise ValueError("请填写 Cloudflare 隧道令牌。")
        self.s.connect_mode = mode
        if host:
            self.s.public_hostname = host
        if tunnel_token.strip():
            self.s.tunnel_token = tunnel_token.strip()
        self.s.save()
        if self.s.line_ready:
            await self.connector.apply()

    # -- Muse --------------------------------------------------------------------------------
    async def check_muse(self) -> None:
        if not (muse_mod.MUSE_CLI_DIR / "cookies.txt").exists():
            self.muse_state = {"ok": None, "vm_id": "", "error": "", "checked": time.time()}
            return
        try:
            st = await self.muse.status()
            self.muse_state = {"ok": True, "vm_id": st.get("vm_id", ""), "error": "", "checked": time.time()}
        except MuseAuthError:
            self.muse_state = {"ok": False, "vm_id": "", "checked": time.time(),
                               "error": "Muse 不接受这个 cookie：可能已过期或复制不完整。请重新复制 hatch_sess 再贴一次。"}
        except MuseError as e:
            self.muse_state = {"ok": False, "vm_id": "", "error": str(e), "checked": time.time()}

    async def paste_cookie(self, raw: str) -> None:
        write_cookie(raw)            # raises ValueError on bad input
        await self.check_muse()

    # -- options -----------------------------------------------------------------------------
    def save_options(self, push_when_done: bool, push_daily_limit: int) -> None:
        self.s.push_when_done = bool(push_when_done)
        self.s.push_daily_limit = max(0, min(200, int(push_daily_limit)))
        self.s.save()

    def save_groups(self, enabled: bool, keywords: str, alert_push: bool, keep_days: int) -> None:
        self.s.groups_enabled = bool(enabled)
        self.s.alert_keywords = "\n".join(parse_keywords(keywords))
        self.s.alert_push = bool(alert_push)
        self.s.group_keep_days = max(1, min(90, int(keep_days)))
        self.s.save()

    def forget_group(self, gid: str) -> bool:
        return self.bridge.groups.forget(gid)

    def unbind(self) -> None:
        self.s.owner_user_id = ""
        self.s.save()

    # -- what the setup page shows -------------------------------------------------------------
    def state(self) -> dict:
        b = self.bridge
        basic = self.bot.get("basicId") or ""
        test = self.webhook.get("test") or {}
        steps = {
            "line": self.s.line_ready and not self.line_error and bool(self.bot),
            "muse": bool(self.muse_state.get("ok")),
            "connect": self.connector.status == "running" and bool(test.get("success"))
                       and self.webhook.get("active") is not False,
            "owner": bool(self.s.owner_user_id),
        }
        return {
            "steps": steps,
            "ready": all(steps.values()),
            "line": {"configured": self.s.line_ready, "has_secret": bool(self.s.channel_secret),
                     "has_token": bool(self.s.access_token), "bot": self.bot, "error": self.line_error,
                     "add_friend_url": f"https://line.me/R/ti/p/{basic}" if basic else ""},
            "muse": self.muse_state,
            "connect": {**self.connector.snapshot(), "configured_mode": self.s.connect_mode,
                        "public_hostname": self.s.public_hostname,
                        "has_tunnel_token": bool(self.s.tunnel_token), "port": self.s.port},
            "webhook": self.webhook,
            "owner": {"bound": bool(self.s.owner_user_id), "code": b.bind_code if b.bind_seconds_left() else None,
                      "seconds_left": b.bind_seconds_left()},
            "options": {"push_when_done": self.s.push_when_done, "push_daily_limit": self.s.push_daily_limit},
            "groups": {"enabled": self.s.groups_enabled, "keywords": self.s.alert_keywords,
                       "alert_push": self.s.alert_push, "keep_days": self.s.group_keep_days,
                       "list": [{"id": g.id, "name": g.label(), "count": b.groups.count(g.id),
                                 "today": b.groups.count(g.id, 24)} for g in b.groups.watched()]},
            "bridge": {"busy": b.busy, "queued": b.queue.qsize(), "outbox": len(self.store.outbox)},
            "env_locked": self.s.env_locked,
        }
