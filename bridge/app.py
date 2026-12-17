"""LINE webhook <-> Muse bridge.

Design goals:
  * Only the owner's LINE account can reach Muse; everyone else is ignored.
  * Zero push by default: answers go back as free replies. A reply token lasts
    about a minute, so an answer that takes longer is kept in an outbox and
    delivered when the owner taps the "查看结果" quick-reply button (which
    brings a fresh, free reply token).
  * Multi-turn: every message goes to the same Muse side chat, so Muse keeps
    the conversation. "/new" starts a fresh side chat.
  * Group chats (optional): text of groups the owner switched on with /watch is
    kept on this computer only; Muse sees it only when the owner asks for a
    /summary, in a separate side chat, fenced as data it must not act on.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from .groups import GroupLog, matches, message_text, parse_keywords, summary_prompt, SUMMARY_MAX_HOURS
from .line_api import FETCH_DATA, LineAPI, text_message, verify_signature, with_quick_reply
from .muse import MuseAuthError, MuseClient, MuseError, is_assistant
from .settings import Settings
from .store import Store
from .text import split_bubbles

log = logging.getLogger("bridge")

NEW_DATA = "action=new"
MAX_PER_REPLY = 5
BIND_TTL = 600          # seconds a binding code stays valid
BIND_MAX_TRIES = 5

HELP = (
    "直接输入文字，就会传给你的 Muse，回答会传回这里；同一个话题可以连续追问。\n\n"
    "Muse 想得久的时候会先回「处理中」，做完后点「查看结果」就能拿到回答（不占 LINE 的推送额度）。\n\n"
    "指令：\n"
    "/new  开一个新话题（Muse 新侧聊）\n"
    "/status  检查 Muse 连线和待看结果\n"
    "查看结果  取回做完的回答\n"
    "/help  显示这段说明"
)

GROUP_HELP = (
    "\n\n群组：\n"
    "/groups  列出正在记录的群组\n"
    "/summary 编号 小时  整理某个群组的摘要，例如 /summary 1 或 /summary 1 48\n"
    "（在群里发 /watch 开始记录、/unwatch 停止并删除记录）"
)
GROUP_JOIN = ("大家好，我是群主的 Muse 小帮手。\n"
              "群主在群里发送 /watch 之后，我才会开始记录本群的文字消息（用于整理摘要）；在那之前我什么都不记录。")
SUMMARY_TITLE = "LINE 群组摘要"

FETCH_WORDS = {"查看结果", "结果", "?", "？", "/fetch", "/result"}
WATCH_WORDS = {"/watch", "/记录", "/開始記錄"}
UNWATCH_WORDS = {"/unwatch", "/停止记录", "/停止記錄"}
GROUPS_WORDS = {"/groups", "/群组", "/群組"}
SUMMARY_RE = re.compile(r"^/(?:summary|摘要)(?:\s+(\d+))?(?:\s+(\d+))?\s*$", re.I)
NEW_WORDS = {"/new", "/新话题", "新话题"}
HELP_WORDS = {"/help", "help", "/帮助", "帮助"}
STATUS_WORDS = {"/status", "/状态"}


@dataclass
class Turn:
    text: str
    future: asyncio.Future
    started: float = field(default_factory=time.monotonic)
    thread: str = "main"          # "main" (the conversation) or "summary" (group summaries)


def friendly_error(e: Exception) -> str:
    if isinstance(e, MuseAuthError):
        return ("⚠️ Muse 登录已过期，这条消息没有送到 Muse。\n"
                "请在电脑浏览器打开 muse.ai 确认已登录，复制新的 hatch_sess cookie，"
                "贴到设置网页（桌面上的「LINE-Muse Setup」）第 2 步，然后再发一次。")
    if isinstance(e, MuseError):
        return f"⚠️ 调用 Muse 出错，这条消息可能没有送到：\n{e}"
    return f"⚠️ 桥接程序出错：{type(e).__name__}: {e}"


class Bridge:
    def __init__(self, cfg: Settings, store: Store, muse: MuseClient, line: LineAPI):
        self.cfg, self.store, self.muse, self.line = cfg, store, muse, line
        self.queue: asyncio.Queue[Turn] = asyncio.Queue()
        self.current: Turn | None = None
        self.followup_until = 0.0
        self.bind_code: str | None = None
        self.bind_expires = 0.0
        self.bind_tries = 0
        self._tasks: set[asyncio.Task] = set()
        self.groups = GroupLog(cfg.data_dir / "groups")
        self._names: dict[tuple[str, str], str] = {}

    def help_text(self) -> str:
        return HELP + (GROUP_HELP if self.cfg.groups_enabled else "")

    # -- owner binding ---------------------------------------------------------------
    def new_bind_code(self) -> str:
        self.bind_code = f"{secrets.randbelow(1_000_000):06d}"
        self.bind_expires = time.monotonic() + BIND_TTL
        self.bind_tries = 0
        return self.bind_code

    def bind_seconds_left(self) -> int:
        if not self.bind_code:
            return 0
        return max(0, int(self.bind_expires - time.monotonic()))

    async def _try_bind(self, ev: dict, uid: str, token: str | None) -> None:
        """No owner yet: the person who sends the code shown on the setup page becomes the owner."""
        msg = ev.get("message") or {}
        text = (msg.get("text") or "").strip() if ev.get("type") == "message" else ""
        live = bool(self.bind_code) and self.bind_seconds_left() > 0
        if live and uid and secrets.compare_digest(text.encode("utf-8"), self.bind_code.encode()):
            self.cfg.owner_user_id = uid
            self.cfg.save()
            self.bind_code = None
            log.info("owner bound")
            if token:
                await self.line.reply(token, [text_message("✅ 绑定成功！现在开始，你在这里说的话都会传给你的 Muse。\n\n" + self.help_text())])
            return
        if live and re.fullmatch(r"\d{6}", text):
            self.bind_tries += 1
            if self.bind_tries >= BIND_MAX_TRIES:
                self.bind_code = None
            if token:
                await self.line.reply(token, [text_message("验证码不正确。")])
            return
        if token and ev.get("type") in ("message", "follow"):
            await self.line.reply(token, [text_message(
                "这个 bot 还没完成设置。\n请在电脑的设置页面按「产生验证码」，再把 6 位数验证码发到这里。")])

    # -- lifecycle -------------------------------------------------------------------
    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    async def _guard(coro):
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background task failed")

    def start(self) -> None:
        self.spawn(self._worker())
        self.spawn(self._followup_loop())
        self.spawn(self._housekeeping())

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def busy(self) -> bool:
        return self.current is not None or not self.queue.empty()

    # -- Muse side -------------------------------------------------------------------
    async def _ensure_thread(self) -> str:
        s = self.store
        if not s.thread_id:
            s.thread_id = await self.muse.new_thread(self.cfg.thread_title)
            s.last_seq, s.seq_initialized = 0, True
            s.save()
            log.info("created Muse side chat %s", s.thread_id)
        elif not s.seq_initialized:
            msgs = await self.muse.history(s.thread_id, 20)
            s.last_seq = max([int(m.get("seq") or 0) for m in msgs] or [0])
            s.seq_initialized = True
            s.save()
        return s.thread_id

    async def _ask_summary(self, text: str) -> str:
        s = self.store
        if not s.summary_thread_id:
            s.summary_thread_id = await self.muse.new_thread(SUMMARY_TITLE)
            s.save()
        r = await self.muse.send(text, s.summary_thread_id, self.cfg.muse_wait)
        if r.text is None:
            return "Muse 没有在时限内整理完。可以到 Muse App 的「LINE 群组摘要」侧聊查看。"
        return r.text or "（Muse 没有回传文字。）"

    async def _ask(self, text: str, thread: str = "main") -> str:
        if thread == "summary":
            return await self._ask_summary(text)
        thread = await self._ensure_thread()
        r = await self.muse.send(text, thread, self.cfg.muse_wait)
        if r.text is None:
            return (f"Muse 在 {max(1, self.cfg.muse_wait // 60)} 分钟内没有回复。"
                    "它可能还在做，之后的回答会自动收进「查看结果」。")
        if r.seq:
            self.store.last_seq = max(self.store.last_seq, r.seq)
            self.store.save()
        return r.text or "（Muse 回复了，但没有文字内容，可能是图片或文件，请到 Muse App 查看。）"

    async def _worker(self) -> None:
        while True:
            turn = await self.queue.get()
            self.current = turn
            try:
                result = await self._ask(turn.text, turn.thread)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # report every failure back to LINE
                log.warning("Muse turn failed: %s", e)
                result = friendly_error(e)
            finally:
                self.current = None
                self.followup_until = time.monotonic() + self.cfg.followup_minutes * 60
            if not turn.future.done():
                turn.future.set_result(result)

    async def _followup_loop(self) -> None:
        """After a turn, watch the side chat for a while for extra Muse messages
        (Muse sometimes answers "on it" first and the real result later)."""
        while True:
            await asyncio.sleep(self.cfg.followup_interval)
            if self.busy or time.monotonic() > self.followup_until or not self.store.thread_id:
                continue
            try:
                msgs = await self.muse.history(self.store.thread_id, 10)
            except Exception as e:
                log.info("follow-up check failed: %s", e)
                continue
            if self.busy:
                continue
            new = sorted((m for m in msgs if is_assistant(m)
                          and int(m.get("seq") or 0) > self.store.last_seq),
                         key=lambda m: int(m.get("seq") or 0))
            if not new:
                continue
            self.store.last_seq = int(new[-1].get("seq") or 0)
            bubbles: list[str] = []
            for m in new:
                bubbles += split_bubbles(m.get("text") or "")
            self.store.add_outbox(bubbles)   # also saves last_seq
            log.info("follow-up: %d new Muse message(s) to outbox", len(new))
            await self._maybe_push()

    async def _housekeeping(self) -> None:
        """Drop group records older than the retention period, at start and then hourly."""
        while True:
            try:
                await asyncio.to_thread(self.groups.prune, self.cfg.group_keep_days)
            except Exception as e:
                log.info("group prune failed: %s", e)
            await asyncio.sleep(3600)

    # -- LINE side: delivery -----------------------------------------------------------
    def _buttons(self, force_fetch: bool = False) -> list[tuple[str, str]]:
        n = len(self.store.outbox)
        if n:
            return [(f"查看结果 ({n})", FETCH_DATA)]
        if force_fetch:
            return [("查看结果", FETCH_DATA)]
        return []

    async def _reply(self, token: str, texts: list[str], force_fetch: bool = False) -> bool:
        msgs = with_quick_reply([text_message(t) for t in texts], self._buttons(force_fetch))
        return await self.line.reply(token, msgs)

    async def _deliver_by_reply(self, token: str, answer: str) -> None:
        bubbles = split_bubbles(answer) or ["（空白回复）"]
        now, rest = bubbles[:MAX_PER_REPLY], bubbles[MAX_PER_REPLY:]
        self.store.add_outbox(rest, front=True)
        if not await self._reply(token, now):
            self.store.add_outbox(now, front=True)   # token expired: keep it for 查看结果

    def _deliver_late(self, fut: asyncio.Future) -> None:
        if fut.cancelled():
            return
        self.store.add_outbox(split_bubbles(fut.result()) or ["（空白回复）"])
        self.spawn(self._maybe_push())

    async def _maybe_push(self) -> None:
        owner = self.cfg.owner_user_id
        if not (self.cfg.push_when_done and owner and self.store.outbox):
            return
        if not self.store.can_push(self.cfg.push_daily_limit):
            log.info("push skipped: daily limit reached")
            return
        bubbles = self.store.take_outbox(MAX_PER_REPLY)
        msgs = with_quick_reply([text_message(t) for t in bubbles], self._buttons())
        if await self.line.push(owner, msgs):
            self.store.count_push()
        else:
            self.store.add_outbox(bubbles, front=True)

    # -- LINE side: events -------------------------------------------------------------
    async def on_event(self, ev: dict) -> None:
        if ev.get("mode") == "standby":
            return
        src = ev.get("source") or {}
        if src.get("type") in ("group", "room"):
            await self.on_group_event(ev, src)
            return
        if src.get("type") != "user":
            return
        uid, token = src.get("userId") or "", ev.get("replyToken")
        owner = self.cfg.owner_user_id

        if not owner:                       # not bound yet: only the binding code is accepted
            await self._try_bind(ev, uid, token)
            return
        if uid != owner:
            log.info("ignored event from a non-owner")
            return
        if not self.store.check_and_mark(ev.get("webhookEventId")):
            return                          # LINE redelivered an event we already handled
        if not token:
            return

        kind = ev.get("type")
        if kind == "follow":
            await self._reply(token, ["你好！我会把你的消息转给 Muse。\n\n" + self.help_text()])
        elif kind == "postback":
            data = (ev.get("postback") or {}).get("data")
            if data == FETCH_DATA:
                await self.fetch(token)
            elif data == NEW_DATA:
                await self.new_topic(token)
        elif kind == "message":
            msg = ev.get("message") or {}
            if msg.get("type") != "text":
                await self._reply(token, ["目前只支持文字消息。"])
            else:
                await self.on_text(ev, token, msg.get("text") or "")

    async def on_text(self, ev: dict, token: str, raw: str) -> None:
        text = raw.strip()
        word = text.lower()
        if not text:
            return
        if word in HELP_WORDS:
            return await self._reply(token, [self.help_text()])
        if word in GROUPS_WORDS:
            return await self.list_groups(token)
        m = SUMMARY_RE.match(text)
        if m:
            return await self.summarize(ev, token, m.group(1), m.group(2))
        if word in FETCH_WORDS:
            return await self.fetch(token)
        if word in NEW_WORDS:
            return await self.new_topic(token)
        if word in STATUS_WORDS:
            return await self.status(token, ev)
        await self.ask(ev, token, text)

    async def ask(self, ev: dict, token: str, text: str, thread: str = "main") -> None:
        turn = Turn(text, asyncio.get_running_loop().create_future(), thread=thread)
        ahead = self.queue.qsize() + (1 if self.current else 0)
        self.queue.put_nowait(turn)
        if ahead:
            turn.future.add_done_callback(self._deliver_late)
            await self._reply(token, [f"已收到，前面还有 {ahead} 个任务。完成后点「查看结果」。"],
                              force_fetch=True)
            return

        await self.line.loading(self.cfg.owner_user_id, 60)
        remaining = self._remaining(ev)
        try:
            await asyncio.wait_for(asyncio.shield(turn.future), timeout=remaining)
        except asyncio.TimeoutError:
            pass
        if turn.future.done():
            await self._deliver_by_reply(token, turn.future.result())
            return
        turn.future.add_done_callback(self._deliver_late)
        note = "Muse 还在处理，做完后点「查看结果」。"
        if self.cfg.push_when_done:
            note += "\n（做完也会自动推送给你。）"
        await self._reply(token, [note], force_fetch=True)

    def _remaining(self, ev: dict) -> float:
        """Seconds left to answer with this event's reply token."""
        budget = float(self.cfg.reply_budget)
        ts = ev.get("timestamp")
        if not ts:
            return budget
        left = ts / 1000 + budget - time.time()
        return max(0.0, min(budget, left))

    async def fetch(self, token: str) -> None:
        if self.store.outbox:
            bubbles = self.store.take_outbox(MAX_PER_REPLY)
            if not await self._reply(token, bubbles):
                self.store.add_outbox(bubbles, front=True)
            return
        if self.busy:
            mins = int((time.monotonic() - self.current.started) // 60) if self.current else 0
            waiting = self.queue.qsize()
            msg = f"Muse 还在处理（已经 {mins} 分钟）。"
            if waiting:
                msg += f"后面还有 {waiting} 个任务在排队。"
            await self._reply(token, [msg + "稍后再点「查看结果」。"], force_fetch=True)
            return
        await self._reply(token, ["目前没有新的结果。"])

    async def new_topic(self, token: str) -> None:
        if self.busy:
            await self._reply(token, ["Muse 正在处理上一个任务，做完后再开新话题。"], force_fetch=True)
            return
        try:
            sid = await asyncio.wait_for(self.muse.new_thread(self.cfg.thread_title),
                                         timeout=self.cfg.reply_budget)
        except Exception as e:
            await self._reply(token, [friendly_error(e) if not isinstance(e, asyncio.TimeoutError)
                                      else "⚠️ 开新话题超时，请稍后再试。"])
            return
        s = self.store
        s.thread_id, s.last_seq, s.seq_initialized = sid, 0, True
        s.save()
        await self._reply(token, ["✅ 已开新话题。接下来的消息会在 Muse 的新侧聊里继续。"])

    async def status(self, token: str, ev: dict) -> None:
        lines = []
        if self.busy:
            lines.append("Muse 正在处理一个任务，这时先不打扰它检查连线。")
        else:
            try:
                st = await asyncio.wait_for(self.muse.status(), timeout=max(5.0, self._remaining(ev) - 5))
                lines.append(f"✅ Muse 连线正常（VM {st.get('vm_id', '?')}）")
            except asyncio.TimeoutError:
                lines.append("⚠️ 检查 Muse 连线超时。")
            except Exception as e:
                lines.append(friendly_error(e))
        lines.append(f"目前话题：{'已建立' if self.store.thread_id else '尚未建立'}")
        lines.append(f"待查看结果：{len(self.store.outbox)} 则")
        if self.cfg.push_when_done:
            self.store.can_push(self.cfg.push_daily_limit)
            lines.append(f"今天推送：{self.store.push_count}/{self.cfg.push_daily_limit}")
        else:
            lines.append("推送：关闭（不占 LINE 额度）")
        await self._reply(token, ["\n".join(lines)])


    # -- group chats -------------------------------------------------------------------
    async def on_group_event(self, ev: dict, src: dict) -> None:
        kind = src.get("type")
        gid = src.get("groupId") or src.get("roomId") or ""
        uid = src.get("userId") or ""
        token = ev.get("replyToken")
        etype = ev.get("type")
        if not gid:
            return
        if etype == "leave":                 # the bot was removed: delete what it recorded
            if self.groups.forget(gid):
                log.info("removed from a group; its records were deleted")
            return
        owner = self.cfg.owner_user_id
        if not (self.cfg.groups_enabled and owner):
            return
        if not self.store.check_and_mark(ev.get("webhookEventId")):
            return
        if etype == "join":
            if token:
                await self.line.reply(token, [text_message(GROUP_JOIN)])
            return
        if etype != "message":
            return
        msg = ev.get("message") or {}
        text = message_text(msg)
        word = text.strip().lower()
        if uid == owner and word in WATCH_WORDS:
            name = await self.line.chat_name(kind, gid)
            g = self.groups.watch(gid, kind, name)
            log.info("started recording a group")
            if token:
                await self.line.reply(token, [text_message(
                    f"📝 从现在起，我会记录「{g.label()}」的文字消息，只存在群主的电脑上，"
                    f"保留 {self.cfg.group_keep_days} 天，用来帮群主整理摘要。\n"
                    "群主发送 /unwatch 就会停止记录并删除记录。")])
            return
        if uid == owner and word in UNWATCH_WORDS:
            self.groups.forget(gid)
            log.info("stopped recording a group")
            if token:
                await self.line.reply(token, [text_message("已停止记录，本群的记录也已删除。")])
            return
        if not self.groups.is_watched(gid):
            return
        name = await self._member_name(kind, gid, uid)
        ts = ev.get("timestamp")
        self.groups.append(gid, uid, name, text, ts / 1000 if ts else None)
        if uid != owner and msg.get("type") == "text":
            hit = matches(text, parse_keywords(self.cfg.alert_keywords))
            if hit:
                await self._alert(self.groups.groups[gid].label(), name, text, hit)

    async def _member_name(self, kind: str, gid: str, uid: str) -> str:
        key = (gid, uid)
        if key not in self._names:
            if len(self._names) > 2000:
                self._names.clear()
            self._names[key] = await self.line.member_name(kind, gid, uid)
        return self._names[key]

    async def _alert(self, group: str, name: str, text: str, keyword: str) -> None:
        bubble = f"🔔 关键词「{keyword}」｜{group}\n{name or '成员'}：{text[:300]}"
        owner = self.cfg.owner_user_id
        if self.cfg.alert_push and self.store.can_push(self.cfg.push_daily_limit):
            if await self.line.push(owner, [text_message(bubble)]):
                self.store.count_push()
                return
        self.store.add_outbox([bubble])      # shown with 查看结果 (free)

    async def list_groups(self, token: str) -> None:
        if not self.cfg.groups_enabled:
            await self._reply(token, ["群组功能没有开启。请在电脑的设置网页「选项」里打开。"])
            return
        groups = self.groups.watched()
        if not groups:
            await self._reply(token, [
                "目前没有在记录的群组。\n\n"
                "1. 在 LINE Developers 主控台的 Messaging API 分页，打开「Allow bot to join group chats」\n"
                "2. 把这个官方帐号邀请进群组\n"
                "3. 你在群里发送 /watch"])
            return
        lines = ["正在记录的群组："]
        for i, g in enumerate(groups, 1):
            lines.append(f"{i}. {g.label()} — 24 小时内 {self.groups.count(g.id, 24)} 则，"
                         f"共 {self.groups.count(g.id)} 则")
        lines.append("\n发送 /summary 编号 小时 整理摘要，例如 /summary 1 或 /summary 1 48。")
        await self._reply(token, ["\n".join(lines)])

    async def summarize(self, ev: dict, token: str, index: str | None, hours: str | None) -> None:
        if not self.cfg.groups_enabled:
            await self._reply(token, ["群组功能没有开启。请在电脑的设置网页「选项」里打开。"])
            return
        groups = self.groups.watched()
        if not groups:
            await self.list_groups(token)
            return
        if index is None and len(groups) > 1:
            await self.list_groups(token)
            return
        i = int(index or 1)
        if not 1 <= i <= len(groups):
            await self._reply(token, [f"没有第 {i} 个群组。发送 /groups 看编号。"])
            return
        g = groups[i - 1]
        h = max(1, min(SUMMARY_MAX_HOURS, int(hours or 24)))
        recs = self.groups.recent(g.id, h)
        if not recs:
            await self._reply(token, [f"「{g.label()}」最近 {h} 小时没有记录。"])
            return
        prompt, n = summary_prompt(g, recs, h)
        log.info("group summary requested (%d messages)", n)
        await self.ask(ev, token, prompt, thread="summary")


def create_public_app(cfg: Settings, bridge: Bridge) -> FastAPI:
    """The only app reachable from the internet: POST /callback, nothing else."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/callback")
    async def callback(request: Request):
        body = await request.body()
        if not cfg.channel_secret:
            return PlainTextResponse("not configured", status_code=503)
        if not verify_signature(cfg.channel_secret, body, request.headers.get("x-line-signature", "")):
            log.warning("rejected a request with a bad signature")
            return PlainTextResponse("bad signature", status_code=401)
        try:
            events = json.loads(body).get("events", [])
        except ValueError:
            return PlainTextResponse("bad body", status_code=400)
        for ev in events:                    # answer LINE at once; work in the background
            bridge.spawn(bridge.on_event(ev))
        return PlainTextResponse("OK")

    return app
