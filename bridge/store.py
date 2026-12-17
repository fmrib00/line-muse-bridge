"""Small JSON state file: the Muse side chat in use, undelivered answers, seen webhook ids."""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

MAX_SEEN = 1000


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.thread_id: str | None = None
        self.summary_thread_id: str | None = None   # Muse side chat for group summaries
        self.last_seq: int = 0          # newest Muse message already handed to LINE
        self.seq_initialized: bool = False
        self.outbox: list[str] = []     # text bubbles waiting for "查看结果"
        self.seen: list[str] = []       # webhookEventIds already handled
        self.push_day: str = ""
        self.push_count: int = 0
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.thread_id = d.get("thread_id")
        self.summary_thread_id = d.get("summary_thread_id")
        self.last_seq = int(d.get("last_seq") or 0)
        self.seq_initialized = bool(d.get("seq_initialized"))
        self.outbox = list(d.get("outbox") or [])
        self.seen = list(d.get("seen") or [])[-MAX_SEEN:]
        self.push_day = d.get("push_day") or ""
        self.push_count = int(d.get("push_count") or 0)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "thread_id": self.thread_id,
            "summary_thread_id": self.summary_thread_id,
            "last_seq": self.last_seq,
            "seq_initialized": self.seq_initialized,
            "outbox": self.outbox,
            "seen": self.seen[-MAX_SEEN:],
            "push_day": self.push_day,
            "push_count": self.push_count,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- webhook de-duplication ------------------------------------------------
    def check_and_mark(self, event_id: str | None) -> bool:
        """True if this event is new (and records it); False if already handled."""
        if not event_id:
            return True
        if event_id in self.seen:
            return False
        self.seen.append(event_id)
        self.seen = self.seen[-MAX_SEEN:]
        self.save()
        return True

    # -- outbox ------------------------------------------------------------------
    def add_outbox(self, bubbles: list[str], front: bool = False) -> None:
        if not bubbles:
            return
        self.outbox = bubbles + self.outbox if front else self.outbox + bubbles
        self.save()

    def take_outbox(self, n: int) -> list[str]:
        taken, self.outbox = self.outbox[:n], self.outbox[n:]
        self.save()
        return taken

    # -- push budget ---------------------------------------------------------------
    def can_push(self, limit: int) -> bool:
        today = date.today().isoformat()
        if self.push_day != today:
            self.push_day, self.push_count = today, 0
        return self.push_count < limit

    def count_push(self) -> None:
        self.push_count += 1
        self.save()
