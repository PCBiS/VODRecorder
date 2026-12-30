"""가짜 확장: /watchq 규약의 확장 쪽을 흉내 낸다(시험 보조 모듈. 규약 모듈만 쓴다).

모든 폴더 접근은 protocol.open_dir fd 기준, shot.png는 protocol.read_bytes로만 읽는다. 받은 사건은 SeqGuard(갈래별)와
(src.db, type, src.id)로 거르고, daily 파일은 (src.db, id)와 day로도 거른 뒤 지운다.
"""

from __future__ import annotations

import os
import secrets
import time
from typing import Any, Callable

from ssalmuk_worker import protocol as P

MISSING = object()


class FakeExt:
    def __init__(self, queue: str | os.PathLike, state: dict | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.root = P.open_root(queue)
        self.clock = clock
        state = state or {}
        self.busy_seq = int(state.get("busy_seq", 0))
        self.guard = P.SeqGuard(state.get("guard"))
        self.seen = {tuple(x) for x in state.get("seen", [])}
        self.days = set(state.get("days", []))
        self.daily_seen = {tuple(x) for x in state.get("daily_seen", [])}
        self.events: list[dict] = []
        self.balances: list[dict] = []
        self.daily: list[dict] = []
        self.done: dict[str, dict] = {}
        self.dropped = {"dup": 0, "guard": 0, "bad": 0}
        self.recording: list[str] = []
        self.user_hold: Any = None
        self.cookie_written: float | None = None
        self.worker_hb = P.Heartbeat()

    def close(self) -> None:
        os.close(self.root)

    def state(self) -> dict:
        return {"busy_seq": self.busy_seq, "guard": self.guard.state(), "seen": sorted(self.seen),
                "days": sorted(self.days), "daily_seen": sorted(self.daily_seen)}

    def _dir(self, name: str) -> int:
        return P.open_dir(self.root, name)

    # ---- 쓰기 ----
    def write_config(self, rev: int, **over: Any) -> dict:
        doc = {"rev": rev, "account": "main", **over}
        P.write_json(self.root, P.CONFIG, doc, P.CONFIG_MAX)
        return doc

    def write_raw(self, name: str, body: bytes, dirname: str | None = None) -> None:
        fd = self._dir(dirname) if dirname else self.root
        try:
            P.write_bytes(fd, name, body, 1 << 20)
        finally:
            if dirname:
                os.close(fd)

    def write_busy(self, user_hold: Any = MISSING, bump: bool = True, seq: int | None = None) -> int:
        """user_hold: MISSING이면 앞 값 유지, None이면 null로 쓴다."""
        if user_hold is not MISSING:
            self.user_hold = user_hold
        if seq is not None:
            self.busy_seq = seq
        elif bump:
            self.busy_seq += 1
        doc: dict[str, Any] = {"seq": self.busy_seq, "recording": list(self.recording), "policy": "watch",
                               "user_hold": self.user_hold}
        P.write_json(self.root, P.BUSY, doc, P.BUSY_MAX)
        return self.busy_seq

    def write_cmd(self, name: str, args: dict | None = None, at: float | None = None, cid: str | None = None) -> str:
        cid = cid or secrets.token_hex(16)
        fd = self._dir(P.CMD)
        try:
            P.write_json(fd, f"{cid}.json", {"id": cid, "name": name, "args": args or {},
                                             "at": self.clock() if at is None else at}, P.CMD_MAX)
        finally:
            os.close(fd)
        return cid

    def worker_alive(self) -> bool:
        """status.json의 seq가 30초 안에 바뀌었는가(작업기 심장박동)."""
        try:
            st = self.status()
        except P.ProtocolError:
            st = None
        if st is not None:
            self.worker_hb.see(st["seq"])
        return self.worker_hb.age() <= 30

    def write_cookie(self, text: str, at: float | None = None, mtime: float | None = None, force: bool = False) -> bool:
        """작업기 심장박동이 30초 넘게 끊겼으면 쓰지 않는다(확장 의무). 그때는 False."""
        if not force and not self.worker_alive():
            return False
        now = self.clock()
        P.write_json(self.root, P.COOKIE_INBOX, {"at": now if at is None else at, "text": text}, P.COOKIE_INBOX_MAX)
        if mtime is not None:
            os.utime(P.COOKIE_INBOX, (mtime, mtime), dir_fd=self.root, follow_symlinks=False)
        self.cookie_written = now
        return True

    def cookie_cleanup(self, start: bool = False) -> list[str]:
        """확장 쪽 정리: 시작할 때 자기 임시 파일, 쓴 지 10분이 지나도 남은 cookie.inbox."""
        gone = []
        if start:
            for name in os.listdir(self.root):
                if name.startswith(".cookie.inbox.") and name.endswith(".tmp") and P.regular_file(self.root, name):
                    os.unlink(name, dir_fd=self.root)
                    gone.append(name)
        if self.cookie_written is not None and self.clock() - self.cookie_written > P.COOKIE_MAX_AGE:
            if P.regular_file(self.root, P.COOKIE_INBOX):
                os.unlink(P.COOKIE_INBOX, dir_fd=self.root)
                gone.append(P.COOKIE_INBOX)
            self.cookie_written = None
        return gone

    # ---- 읽기 ----
    def hello(self) -> dict | None:
        d = P.read_json(self.root, P.HELLO, P.HELLO_MAX)
        return None if d is None else P.check_hello(d)

    def status(self) -> dict | None:
        d = P.read_json(self.root, P.STATUS, P.STATUS_MAX)
        return None if d is None else P.check_status(d)

    def channels(self) -> dict | None:
        return P.read_json(self.root, P.CHANNELS, P.CHANNELS_MAX)

    def shot(self) -> bytes | None:
        body = P.read_bytes(self.root, P.SHOT, P.SHOT_MAX)
        if body is not None and not body.startswith(b"\x89PNG\r\n\x1a\n"):
            raise P.ProtocolError("not_png")
        return body

    def collect(self) -> dict:
        """완성 파일을 읽고 걸러 저장한 뒤 지운다. 새로 받은 수를 돌려준다."""
        got = {"events": 0, "balances": 0, "daily": 0, "done": 0}
        for dirname, pattern in ((P.EVENTS, P.EVENT_NAME), (P.BALANCES, P.SEQ_NAME), (P.DAILY, P.SEQ_NAME)):
            fd = self._dir(dirname)
            try:
                names, _ = P.list_names(fd, pattern, 10_000)
                for name in names:
                    boot = name[:16]
                    if dirname == P.EVENTS:
                        raw = P.read_bytes(fd, name, P.EVENT_FILE_MAX) or b""
                        for line in raw.splitlines(keepends=True):
                            try:
                                d = P.check_event_line(line, boot)
                            except P.ProtocolError:
                                self.dropped["bad"] += 1
                                continue
                            if not self.guard.accept(boot, "events", d["seq"]):
                                self.dropped["guard"] += 1
                                continue
                            key = (d["src"]["db"], d["type"], d["src"]["id"]) if d["src"] else None
                            if key is not None and key in self.seen:
                                self.dropped["dup"] += 1
                                continue
                            if key is not None:
                                self.seen.add(key)
                            self.events.append(d)
                            got["events"] += 1
                    else:
                        try:
                            d = P.read_json(fd, name, P.BALANCES_MAX if dirname == P.BALANCES else P.DAILY_MAX)
                            d = P.check_balances(d) if dirname == P.BALANCES else P.check_daily(d)
                        except P.ProtocolError:
                            self.dropped["bad"] += 1
                            d = None
                        if d is not None:
                            lane = "balances" if dirname == P.BALANCES else "daily"
                            key = (d["src"]["db"], lane, d["src"]["id"])
                            if not self.guard.accept(d["boot"], lane, d["seq"]):
                                self.dropped["guard"] += 1
                            elif key in (self.seen if lane == "balances" else self.daily_seen) or \
                                    (lane == "daily" and d["day"] in self.days):
                                self.dropped["dup"] += 1
                            else:
                                (self.seen if lane == "balances" else self.daily_seen).add(key)
                                if lane == "daily":
                                    self.days.add(d["day"])
                                    self.daily.append(d)
                                else:
                                    self.balances.append(d)
                                got[lane] += 1
                    if P.regular_file(fd, name):
                        os.unlink(name, dir_fd=fd)
            finally:
                os.close(fd)
        fd = self._dir(P.CMD_DONE)
        try:
            names, _ = P.list_names(fd, P.CMD_NAME, 10_000)
            for name in names:
                try:
                    d = P.check_cmd_done(P.read_json(fd, name, P.CMD_DONE_MAX) or {}, name[:-5])
                    self.done[d["id"]] = d
                    got["done"] += 1
                except P.ProtocolError:
                    self.dropped["bad"] += 1
                if P.regular_file(fd, name):
                    os.unlink(name, dir_fd=fd)
        finally:
            os.close(fd)
        return got

    def worker_events(self, what: str | None = None) -> list[dict]:
        return [e for e in self.events if e["type"] == "worker" and (what is None or e["d"].get("what") == what)]
