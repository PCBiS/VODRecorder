"""가짜 작업기: /watchq 규약의 작업기 쪽을 흉내 낸다(시험 보조 모듈. 규약 모듈만 쓴다).

hello·status·channels·cmd-done·events·balances·daily를 쓰고, cmd/·cookie.inbox·busy.json·config.json을 읽는다.
ssalmuk_fake_ext.py(확장 쪽 흉내)와 거울 모양이다.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ssalmuk_worker import protocol as P

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class FakeWorker:
    def __init__(self, queue: str | os.PathLike, *, boot: str | None = None, dev: bool = False, worker: str | None = None,
                 clock: Callable[[], float] = time.time, dirs: bool = True) -> None:
        from live_recorder import __version__

        self.q = Path(queue)
        self.root = P.open_root(self.q)
        self.boot = boot or secrets.token_hex(8)
        self.dev = dev
        self.worker = worker or __version__
        self.clock = clock
        self.seq = 0       # status seq
        self.lane_seq = 0  # events·balances·daily가 함께 쓰는 순번
        self.src_id = 0
        self.src_db = secrets.token_hex(8)
        self.status_over: dict[str, Any] = {}
        if dirs:
            for name in P.WORKER_DIRS:
                (self.q / name).mkdir(mode=0o700, exist_ok=True)

    def close(self) -> None:
        os.close(self.root)

    def iso(self, t: float | None = None) -> str:
        return datetime.fromtimestamp(self.clock() if t is None else t, P.KST).isoformat(timespec="seconds")

    # ---- 작업기가 쓰는 것 ----
    def hello(self, **over: Any) -> dict:
        doc = {"boot": self.boot, "worker": self.worker, "core": "0.6.0", "account": "main", "dev": self.dev,
               "started_at": self.iso(), "chrome": "131.0", "commands": list(P.COMMANDS),
               "events": list(P.EVENT_TYPES)[:64], **over}
        P.write_json(self.root, P.HELLO, doc, P.HELLO_MAX)
        return doc

    def status(self, **over: Any) -> dict:
        """status.json을 쓴다(seq+1). over는 이번 한 번, status_over는 계속 쓰는 값."""
        self.seq += 1
        doc: dict[str, Any] = {
            "boot": self.boot, "seq": self.seq, "at": self.iso(), "phase": "running", "state": "watching",
            "config": {}, "busy": {}, "cookie": {"present": False, "names": []}, "export": {},
            "sandbox": {"requested": True, "active": True}, "info": {}, "hour": {}, "accrual": {"state": "ok"},
        }
        doc.update(self.status_over)
        doc.update(over)
        P.write_json(self.root, P.STATUS, doc, P.STATUS_MAX)
        return doc

    def channels(self, **over: Any) -> dict:
        doc = {"boot": self.boot, "at": self.iso(), "follow_known": True, "include_followings": True, "current": None,
               "pin": "", "group": [], "follows": [], "truncated": False, **over}
        P.write_json(self.root, P.CHANNELS, doc, P.CHANNELS_MAX)
        return doc

    def shot(self, body: bytes = PNG) -> None:
        P.write_bytes(self.root, P.SHOT, body, 4 * P.SHOT_MAX)

    def next_seq(self) -> int:
        self.lane_seq += 1
        return self.lane_seq

    def next_src(self) -> dict:
        self.src_id += 1
        return {"db": self.src_db, "id": self.src_id}

    def line(self, type: str, *, ch: str | None = None, amount: int | None = None, balance: int | None = None,
             d: dict | None = None, ts: str | None = None, src: Any = "auto", seq: int | None = None, v: int = P.VERSION) -> dict:
        out: dict[str, Any] = {"v": v, "boot": self.boot, "seq": seq or self.next_seq(),
                               "src": self.next_src() if src == "auto" else src, "ts": ts or self.iso(), "type": type,
                               "d": d or {}}
        if ch is not None:
            out["ch"] = ch
        if amount is not None:
            out["amount"] = amount
        if balance is not None:
            out["balance"] = balance
        return out

    def events(self, lines: list[dict | bytes], name: str | None = None) -> str:
        first = next((x["seq"] for x in lines if isinstance(x, dict)), self.lane_seq or 1)
        name = name or f"{self.boot}-{first:010d}.jsonl"
        body = b"".join(x if isinstance(x, bytes) else json.dumps(x, ensure_ascii=False).encode() + b"\n" for x in lines)
        self.write_raw(P.EVENTS, name, body)
        return name

    def balances(self, total: int = 100, channels: dict | None = None, **over: Any) -> str:
        seq = self.next_seq()
        chans = channels if channels is not None else {}
        doc = {"boot": self.boot, "seq": seq, "src": self.next_src(), "ts": self.iso(), "total": total,
               "count": len(chans), "channels": chans, "truncated": False, **over}
        name = f"{self.boot}-{seq:010d}.json"
        self.write_raw(P.BALANCES, name, json.dumps({"version": P.VERSION, **doc}).encode())
        return name

    def daily(self, day: str, text: str = "", names: dict | None = None, summary: dict | None = None, **over: Any) -> str:
        seq = self.next_seq()
        doc = {"boot": self.boot, "seq": seq, "src": self.next_src(), "day": day, "at": self.iso(), "scope_count": 1,
               "summary": summary if summary is not None else {"total": 10}, "names": names or {},
               "text": text or f"[chzzk-log-ssalmuk] {day} 요약\n시청 적립 10", **over}
        name = f"{self.boot}-{seq:010d}.json"
        self.write_raw(P.DAILY, name, json.dumps({"version": P.VERSION, **doc}).encode())
        return name

    def write_raw(self, dirname: str, name: str, body: bytes) -> None:
        fd = P.open_dir(self.root, dirname)
        try:
            P.write_bytes(fd, name, body, 1 << 24)
        finally:
            os.close(fd)

    def done(self, cid: str, ok: bool = True, code: str = "done", msg: str = "", **over: Any) -> None:
        doc = {"id": cid, "ok": ok, "code": code, "msg": msg, "at": self.iso(), **over}
        self.write_raw(P.CMD_DONE, f"{cid}.json", json.dumps({"version": P.VERSION, **doc}).encode())

    # ---- 확장이 쓴 것 읽기 ----
    def read(self, name: str) -> dict | None:
        p = self.q / name
        return json.loads(p.read_text()) if p.exists() else None

    def busy(self) -> dict | None:
        return self.read(P.BUSY)

    def config(self) -> dict | None:
        return self.read(P.CONFIG)

    def cmds(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted((self.q / P.CMD).glob("*.json"))]

    def lane(self, dirname: str) -> list[str]:
        return sorted(p.name for p in (self.q / dirname).iterdir())

    def take_cookie(self, result: str = "ok", at: float | None = None) -> dict:
        """cookie.inbox를 읽어 지우고 status에 결과를 싣는다."""
        p = self.q / P.COOKIE_INBOX
        doc = json.loads(p.read_bytes())
        p.unlink()
        self.status_over["cookie"] = {"present": result == "ok", "names": ["A", "B"] if result == "ok" else [],
                                      "inbox": {"at": self.iso(at), "result": result}}
        self.status()
        return doc
