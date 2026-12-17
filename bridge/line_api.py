"""The few LINE Messaging API calls the bridge needs."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging

import httpx

log = logging.getLogger("bridge.line")

FETCH_DATA = "action=fetch"


def verify_signature(channel_secret: str, body: bytes, signature: str) -> bool:
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature or "")


def text_message(text: str) -> dict:
    return {"type": "text", "text": text}


def with_quick_reply(messages: list[dict], labels: list[tuple[str, str]]) -> list[dict]:
    """Attach quick-reply buttons (label, postback data) to the last message."""
    if not messages or not labels:
        return messages
    items = [{
        "type": "action",
        "action": {"type": "postback", "label": label[:20], "data": data, "displayText": label[:300]},
    } for label, data in labels[:13]]
    messages = [dict(m) for m in messages]
    messages[-1]["quickReply"] = {"items": items}
    return messages


class LineError(RuntimeError):
    def __init__(self, status: int, text: str):
        super().__init__(f"LINE API HTTP {status}: {text[:300]}")
        self.status = status


class LineAPI:
    def __init__(self, access_token: str, base: str = "https://api.line.me",
                 client: httpx.AsyncClient | None = None):
        self.base = base.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=15)
        self.set_token(access_token)

    def set_token(self, access_token: str) -> None:
        self._headers = {"Authorization": f"Bearer {access_token}"}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, payload: dict) -> bool:
        try:
            r = await self._client.post(self.base + path, json=payload, headers=self._headers)
        except httpx.HTTPError as e:
            log.warning("LINE %s failed: %s", path, e)
            return False
        if r.status_code >= 300:
            log.warning("LINE %s -> HTTP %s: %s", path, r.status_code, r.text[:300])
            return False
        return True

    async def reply(self, reply_token: str, messages: list[dict]) -> bool:
        """Free. A reply token works once, and only for about a minute."""
        return await self._post("/v2/bot/message/reply",
                                {"replyToken": reply_token, "messages": messages[:5]})

    async def push(self, to: str, messages: list[dict]) -> bool:
        """Counts against the monthly message quota."""
        return await self._post("/v2/bot/message/push", {"to": to, "messages": messages[:5]})

    async def loading(self, chat_id: str, seconds: int = 60) -> bool:
        """The typing animation in a 1:1 chat. Not a message, so it is free."""
        seconds = max(5, min(60, int(seconds) // 5 * 5))
        return await self._post("/v2/bot/chat/loading/start",
                                {"chatId": chat_id, "loadingSeconds": seconds})

    # -- group chats ---------------------------------------------------------------------------
    async def chat_name(self, kind: str, chat_id: str) -> str:
        """The group's name ("" for multi-person chats, which have none, or on error)."""
        if kind != "group":
            return ""
        try:
            return (await self._call("GET", f"/v2/bot/group/{chat_id}/summary")).get("groupName") or ""
        except LineError:
            return ""

    async def member_name(self, kind: str, chat_id: str, user_id: str) -> str:
        """Display name of a member of a group or multi-person chat ("" on error)."""
        if not user_id:
            return ""
        path = "group" if kind == "group" else "room"
        try:
            return (await self._call("GET", f"/v2/bot/{path}/{chat_id}/member/{user_id}")).get("displayName") or ""
        except LineError:
            return ""

    # -- channel management (used by the setup page) -----------------------------------------
    async def _call(self, method: str, path: str, payload: dict | None = None, timeout: float = 15) -> dict:
        try:
            r = await self._client.request(method, self.base + path, json=payload,
                                           headers=self._headers, timeout=timeout)
        except httpx.HTTPError as e:
            raise LineError(0, str(e))
        if r.status_code >= 300:
            raise LineError(r.status_code, r.text)
        try:
            return r.json() if r.content else {}
        except ValueError:
            return {}

    async def bot_info(self) -> dict:
        """displayName, basicId (@xxxx), userId of the bot. Fails if the token is wrong."""
        return await self._call("GET", "/v2/bot/info")

    async def set_webhook(self, endpoint: str) -> None:
        await self._call("PUT", "/v2/bot/channel/webhook/endpoint", {"endpoint": endpoint})

    async def get_webhook(self) -> dict:
        """{endpoint, active}. 'active' is the console's "Use webhook" switch (no API to turn it on)."""
        return await self._call("GET", "/v2/bot/channel/webhook/endpoint")

    async def test_webhook(self, endpoint: str | None = None) -> dict:
        """LINE sends a signed test request; returns {success, statusCode, reason, detail}."""
        return await self._call("POST", "/v2/bot/channel/webhook/test",
                                {"endpoint": endpoint} if endpoint else {}, timeout=40)
