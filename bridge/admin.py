"""The setup page, served on 127.0.0.1 only.

Other websites open in the same browser must not be able to drive it, so every
request must name this computer in Host (blocks DNS rebinding), and every
change must come from this page's own origin (blocks cross-site requests).
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .line_api import LineError
from .service import Service

PAGE = Path(__file__).with_name("static") / "setup.html"
log = logging.getLogger("bridge.admin")


def create_admin_app(svc: Service) -> FastAPI:
    port = svc.s.admin_port
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if request.headers.get("host", "") not in hosts:
            return JSONResponse({"ok": False, "error": "forbidden host"}, status_code=403)
        if request.method != "GET":
            origin = request.headers.get("origin")
            site = request.headers.get("sec-fetch-site")
            # Sec-Fetch-Site is set by the browser itself and pages cannot fake it, so it is the
            # main test. Origin is only used when the browser sends no Sec-Fetch-Site, and some
            # browsers, extensions and privacy settings drop it or send "null".
            if site is not None:
                allowed = site == "same-origin"
            else:
                allowed = origin in (None, "", "null") or origin in origins
            if not allowed:
                log.warning("refused a request: origin=%r sec-fetch-site=%r host=%r",
                            origin, site, request.headers.get("host"))
                return JSONResponse({"ok": False, "error": f"forbidden origin (origin={origin or '-'}, site={site or '-'})"},
                                    status_code=403)
            # A JSON body cannot be sent cross-site without a CORS preflight, which this app never allows.
            if not request.headers.get("content-type", "").startswith("application/json"):
                return JSONResponse({"ok": False, "error": "json only"}, status_code=415)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def ok(**extra):
        return JSONResponse({"ok": True, **extra, "state": svc.state()})

    def fail(msg: str, status: int = 400):
        return JSONResponse({"ok": False, "error": msg, "state": svc.state()}, status_code=status)

    @app.get("/", response_class=HTMLResponse)
    async def page():
        return HTMLResponse(PAGE.read_text(encoding="utf-8"))

    @app.get("/api/state")
    async def state():
        return svc.state()

    @app.post("/api/line")
    async def save_line(request: Request):
        d = await body(request)
        try:
            await svc.save_line(str(d.get("channel_secret") or ""), str(d.get("access_token") or ""))
        except ValueError as e:
            return fail(str(e))
        return ok()

    @app.post("/api/connect")
    async def save_connect(request: Request):
        d = await body(request)
        try:
            await svc.save_connect(str(d.get("mode") or ""), str(d.get("tunnel_token") or ""),
                                   str(d.get("public_hostname") or ""))
        except ValueError as e:
            return fail(str(e))
        return ok()

    @app.post("/api/webhook/check")
    async def check_webhook():
        if not svc.connector.public_url:
            return fail("连线还没建立。")
        try:
            await svc.check_webhook(tries=1)
        except LineError as e:
            return fail(str(e))
        return ok()

    @app.post("/api/muse/cookie")
    async def muse_cookie(request: Request):
        d = await body(request)
        try:
            await svc.paste_cookie(str(d.get("cookie") or ""))
        except ValueError as e:
            return fail(str(e))
        return ok()

    @app.post("/api/muse/check")
    async def muse_check():
        await svc.check_muse()
        return ok()

    @app.post("/api/bind/code")
    async def bind_code():
        if svc.s.owner_user_id:
            return fail("已经绑定了。要换人，请先解除绑定。")
        return ok(code=svc.bridge.new_bind_code())

    @app.post("/api/bind/reset")
    async def bind_reset():
        svc.unbind()
        return ok()

    @app.post("/api/options")
    async def options(request: Request):
        d = await body(request)
        try:
            svc.save_options(bool(d.get("push_when_done")), int(d.get("push_daily_limit") or 0))
        except (TypeError, ValueError):
            return fail("设置值不正确。")
        return ok()

    @app.post("/api/groups")
    async def groups(request: Request):
        d = await body(request)
        try:
            svc.save_groups(bool(d.get("enabled")), str(d.get("keywords") or ""),
                            bool(d.get("alert_push")), int(d.get("keep_days") or 7))
        except (TypeError, ValueError):
            return fail("设置值不正确。")
        return ok()

    @app.post("/api/groups/forget")
    async def groups_forget(request: Request):
        d = await body(request)
        if not svc.forget_group(str(d.get("id") or "")):
            return fail("找不到这个群组。")
        return ok()

    return app
