import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge.admin import create_admin_app
from bridge.connector import Connector, caddyfile, clean_hostname
from bridge.line_api import LineError
from bridge.muse import normalize_cookie, write_cookie
from bridge.service import Service, explain_test
from bridge.settings import Settings
from bridge.store import Store

from test_bridge import FakeLine, FakeMuse


# -- fakes ----------------------------------------------------------------------------------
class FakeLineMgmt(FakeLine):
    GOOD = "good-token"

    def __init__(self):
        super().__init__()
        self.token = ""
        self.endpoint = ""
        self.active = True
        self.test_result = {"success": True, "statusCode": 200, "reason": "OK", "detail": "200"}

    def set_token(self, t):
        self.token = t

    async def bot_info(self):
        if self.token != self.GOOD:
            raise LineError(401, "invalid token")
        return {"displayName": "我的 Muse", "basicId": "@123abcd", "userId": "Ubot"}

    async def set_webhook(self, endpoint):
        self.endpoint = endpoint

    async def get_webhook(self):
        return {"endpoint": self.endpoint, "active": self.active}

    async def test_webhook(self, endpoint=None):
        return self.test_result


class FakeConnector:
    def __init__(self, settings, on_url, bin_dir=None):
        self.s, self.on_url = settings, on_url
        self.status, self.public_url, self.applied = "stopped", "", 0

    async def apply(self):
        self.applied += 1
        self.status, self.public_url = "running", "https://abc.trycloudflare.com"
        await self.on_url(self.public_url)

    async def stop(self):
        self.status = "stopped"

    def snapshot(self):
        return {"mode": self.s.connect_mode, "status": self.status, "public_url": self.public_url,
                "message": "", "log": []}


def service(tmp_path, **kw):
    s = Settings(data_dir=tmp_path, **kw)
    line = FakeLineMgmt()
    line.token = s.access_token
    svc = Service(s, line=line, muse=FakeMuse(), store=Store(tmp_path / "state.json"),
                  connector_cls=FakeConnector)
    return svc, line


# -- settings -------------------------------------------------------------------------------
def test_settings_roundtrip_and_env_override(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, channel_secret="a", access_token="b", connect_mode="direct",
                 public_hostname="x.example.com")
    s.save()
    assert Settings.load(tmp_path, env_file=None).public_hostname == "x.example.com"
    monkeypatch.setenv("CONNECT_MODE", "cloudflare")
    monkeypatch.setenv("PORT", "9000")
    s2 = Settings.load(tmp_path, env_file=None)
    assert s2.connect_mode == "cloudflare" and s2.port == 9000
    assert "connect_mode" in s2.env_locked
    if os.name != "nt":
        assert (tmp_path / "settings.json").stat().st_mode & 0o777 == 0o600


# -- service: the setup flow ------------------------------------------------------------------
def test_save_line_rejects_bad_token(tmp_path):
    svc, line = service(tmp_path)
    with pytest.raises(ValueError, match="无效"):
        asyncio.run(svc.save_line("secret", "bad"))
    assert svc.s.access_token == ""


def test_save_line_then_webhook_is_set_and_tested(tmp_path):
    svc, line = service(tmp_path)

    async def go():
        await svc.save_line("S3CRET-VALUE", FakeLineMgmt.GOOD)
    asyncio.run(go())
    assert svc.bot["basicId"] == "@123abcd"
    assert line.endpoint == "https://abc.trycloudflare.com/callback"
    assert svc.webhook["test"]["success"] and svc.webhook["active"] is True
    st = svc.state()
    assert st["steps"]["line"] and st["steps"]["connect"]
    assert st["line"]["add_friend_url"] == "https://line.me/R/ti/p/@123abcd"
    dumped = json.dumps(st)                          # secrets never go back to the page
    assert "S3CRET-VALUE" not in dumped and FakeLineMgmt.GOOD not in dumped
    assert Settings.load(tmp_path, env_file=None).channel_secret == "S3CRET-VALUE"


def test_webhook_advice(tmp_path):
    svc, line = service(tmp_path, channel_secret="s", access_token=FakeLineMgmt.GOOD)
    line.active = False
    asyncio.run(svc.on_public_url("https://abc.trycloudflare.com"))
    assert "Use webhook" in svc.webhook["advice"]
    assert not svc.state()["steps"]["connect"]
    line.active = True
    line.test_result = {"success": False, "statusCode": 401, "reason": "Unauthorized"}
    asyncio.run(svc.check_webhook(tries=1))
    assert "Channel secret" in svc.webhook["advice"]


def test_explain_test():
    assert explain_test({"success": True}) == ""
    assert "连不到" in explain_test({"success": False, "statusCode": -1})
    assert "localhost" in explain_test({"success": False, "statusCode": 530})


def test_save_connect_validation(tmp_path):
    svc, _ = service(tmp_path, channel_secret="s", access_token=FakeLineMgmt.GOOD)
    with pytest.raises(ValueError):
        asyncio.run(svc.save_connect("direct", public_hostname=""))
    with pytest.raises(ValueError):
        asyncio.run(svc.save_connect("cloudflare", public_hostname="a.example.com"))
    asyncio.run(svc.save_connect("cloudflare", tunnel_token="tok", public_hostname="https://A.example.com/callback"))
    assert svc.s.public_hostname == "a.example.com" and svc.connector.applied == 1


# -- admin page ---------------------------------------------------------------------------------
def admin_client(tmp_path):
    svc, line = service(tmp_path)
    return TestClient(create_admin_app(svc), base_url="http://127.0.0.1:8765"), svc, line


ORIGIN = {"Origin": "http://127.0.0.1:8765"}


def test_admin_blocks_foreign_host_and_origin(tmp_path):
    c, _, _ = admin_client(tmp_path)
    assert c.get("/api/state").status_code == 200
    assert c.get("/api/state", headers={"Host": "evil.example:8765"}).status_code == 403
    assert c.post("/api/bind/code", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/bind/code", json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/bind/code", json={}, headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-site"}).status_code == 403
    assert c.post("/api/bind/code", json={}, headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_admin_accepts_same_origin_without_origin_header(tmp_path):
    # e.g. Firefox with strict privacy settings: Origin missing or "null" on same-origin requests
    for headers in ({}, {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
                    {"Sec-Fetch-Site": "same-origin"}, {"Origin": "http://localhost:8765"},
                    {"Origin": "chrome-extension://abc", "Sec-Fetch-Site": "same-origin"}):
        c, _, _ = admin_client(tmp_path)
        assert c.post("/api/bind/code", json={}, headers=headers).status_code == 200, headers
    assert c.post("/api/bind/code", content="x", headers={**ORIGIN, "Content-Type": "text/plain"}).status_code == 415


def test_admin_full_flow(tmp_path):
    c, svc, line = admin_client(tmp_path)
    assert "LINE ⇄ Muse" in c.get("/").text
    r = c.post("/api/line", json={"channel_secret": "s", "access_token": "nope"}, headers=ORIGIN)
    assert r.status_code == 400 and "无效" in r.json()["error"]
    r = c.post("/api/line", json={"channel_secret": "s", "access_token": FakeLineMgmt.GOOD}, headers=ORIGIN)
    assert r.json()["ok"] and r.json()["state"]["steps"]["connect"]
    code = c.post("/api/bind/code", json={}, headers=ORIGIN).json()["code"]
    assert len(code) == 6 and c.get("/api/state").json()["owner"]["code"] == code
    r = c.post("/api/options", json={"push_when_done": True, "push_daily_limit": 3},
               headers=ORIGIN)
    assert r.json()["state"]["options"] == {"push_when_done": True, "push_daily_limit": 3}
    r = c.post("/api/muse/cookie", json={"cookie": "foo=bar"}, headers=ORIGIN)
    assert r.status_code == 400 and "hatch_sess" in r.json()["error"]


# -- Muse cookie ------------------------------------------------------------------------------------
def test_normalize_cookie():
    assert normalize_cookie("abc123") == "hatch_sess=abc123"
    assert normalize_cookie("Cookie: hatch_sess=a;  x=y") == "hatch_sess=a; x=y"
    assert normalize_cookie('{"hatch_sess": "a"}') == '{"hatch_sess": "a"}'
    with pytest.raises(ValueError):
        normalize_cookie("x=y")


def test_write_cookie(tmp_path):
    (tmp_path / "tokens.json").write_text("{}")
    write_cookie("abc", tmp_path)
    assert (tmp_path / "cookies.txt").read_text() == "hatch_sess=abc\n"
    assert not (tmp_path / "tokens.json").exists()


# -- connector ------------------------------------------------------------------------------------------
def test_clean_hostname_and_caddyfile():
    assert clean_hostname(" https://Bot.Example.com/callback ") == "bot.example.com"
    cf = caddyfile("bot.example.com", 8000)
    assert "bot.example.com {" in cf and "handle /callback" in cf and "reverse_proxy 127.0.0.1:8000" in cf


@pytest.fixture
def fake_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = Path(__file__).with_name("fake_cloudflared.py")
    if os.name == "nt":
        (bin_dir / "cloudflared.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
        pytest.skip("connector test uses a POSIX wrapper")
    exe = bin_dir / "cloudflared"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    exe.chmod(0o755)
    return bin_dir


def run_connector(tmp_path, bin_dir, **kw):
    urls = []

    async def on_url(u):
        urls.append(u)

    async def go():
        conn = Connector(Settings(data_dir=tmp_path, **kw), on_url, bin_dir=bin_dir)
        await conn.apply()
        for _ in range(100):
            if conn.status in ("running", "error") and (urls or conn.status == "error"):
                break
            await asyncio.sleep(0.1)
        snap = conn.snapshot()
        await conn.stop()
        return snap
    return asyncio.run(go()), urls


def test_connector_quick_tunnel(tmp_path, fake_bin):
    snap, urls = run_connector(tmp_path, fake_bin, connect_mode="quick")
    assert snap["status"] == "running"
    assert urls == ["https://fake-words-here.trycloudflare.com"]


def test_connector_named_tunnel(tmp_path, fake_bin):
    snap, urls = run_connector(tmp_path, fake_bin, connect_mode="cloudflare",
                               tunnel_token="good-token", public_hostname="bot.example.com")
    assert urls == ["https://bot.example.com"]


def test_connector_bad_tunnel_token(tmp_path, fake_bin):
    snap, urls = run_connector(tmp_path, fake_bin, connect_mode="cloudflare",
                               tunnel_token="bad", public_hostname="bot.example.com")
    assert snap["status"] == "error" and "invalid tunnel token" in snap["message"]
    assert urls == []


def test_check_muse_messages(tmp_path, monkeypatch):
    import bridge.muse as muse_mod
    from bridge.muse import MuseAuthError

    class AuthFail(FakeMuse):
        async def status(self):
            raise MuseAuthError("expired")

    monkeypatch.setattr(muse_mod, "MUSE_CLI_DIR", tmp_path / "cli")
    cfg = Settings(data_dir=tmp_path)
    svc = Service(cfg, line=FakeLine(), muse=AuthFail(), store=Store(tmp_path / "s.json"),
                  connector_cls=FakeConnector)
    asyncio.run(svc.check_muse())
    assert svc.muse_state["ok"] is None and svc.muse_state["error"] == ""    # nothing pasted yet
    write_cookie("abc", tmp_path / "cli")
    asyncio.run(svc.check_muse())
    assert svc.muse_state["ok"] is False and "hatch_sess" in svc.muse_state["error"]


def test_admin_group_settings_and_forget(tmp_path):
    c, svc, _ = admin_client(tmp_path)
    r = c.post("/api/groups", json={"enabled": True, "keywords": "急, 报价\n客诉", "alert_push": False,
                                    "keep_days": 500}, headers=ORIGIN)
    g = r.json()["state"]["groups"]
    assert g["enabled"] and g["keywords"] == "急\n报价\n客诉" and g["keep_days"] == 90 and g["list"] == []
    svc.bridge.groups.watch("Cx", "group", "群")
    svc.bridge.groups.append("Cx", "U1", "A", "hi")
    assert c.get("/api/state").json()["groups"]["list"][0]["count"] == 1
    assert c.post("/api/groups/forget", json={"id": "Cx"}, headers=ORIGIN).json()["ok"]
    assert c.post("/api/groups/forget", json={"id": "Cx"}, headers=ORIGIN).status_code == 400
    assert Settings.load(tmp_path, env_file=None).groups_enabled
