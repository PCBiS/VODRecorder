"""시청 핵심 store(app.db) → /watchq 내보내기. 사건(events)·세션 닫기(watch_sessions)·잔액(balances)을 하나의 seq로 낸다.

- 정본은 store다. 다리가 만드는 사건(알림·요약·작업기 상태·쿠키 결과)도 store에 w_ 종류로 먼저 적고 같은 커서로 낸다.
- db 식별자는 app.db 안의 ssalmuk_worker_meta 표에 한 번만 만든다. 커서 파일(data/state/worker-export.json)은 사본이다.
- 커서는 그 줄이 든 파일을 rename으로 완성한 직후에만 전진한다. 완성 뒤 커서를 쓰기 전에 죽으면 같은 src가 다시 나가고
  확장이 (src.db, type, src.id)로 거른다.
- 폴더가 상한(개수·바이트)에 닿으면 내보내기를 멈추고 커서를 유지한다(store에는 계속 쌓인다).
이 모듈은 sqlite3와 규약만 쓴다. 시청 핵심 Store 객체의 db·lock 속성만 빌린다(시청 핵심 코드는 바꾸지 않는다).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from . import protocol as P

log = logging.getLogger("ssalmuk_worker.export")

CURSOR_KEYS = ("events_id", "sessions_closed_id", "balances_id")
W_TYPES = {"w_notify": "notify", "w_daily": "daily", "w_worker": "worker", "w_cookie": "cookie"}
DEV_TYPES = ("test", "mark")
SILENT_SKIP = ("daily_summary",)   # 다리가 요약 루프를 꺼서 생기지 않는다. 생겨도 내보내지 않는다
# 시청 핵심 detail에서 늘 빼는 큰 값
DROP_KEYS = {"selector_broken": ("candidates",), "switch": ("old_claims",), "session_start": ("claims",),
             "maintenance": ("metrics",), "maintenance_done": ("metrics",), "recover": ("steps",),
             "recover_failed": ("steps",)}
ONLY_KEYS = {"accrual_suspect": P.EVENT_KEEP["accrual_suspect"], "accrual_stalled": P.EVENT_KEEP["accrual_stalled"]}
BALANCES_KEEP = 2000
DAILY_KEEP = 200
PART_SEC = 5.0
EVENTS_BATCH, SESSIONS_BATCH, BALANCES_BATCH = 200, 50, 20


def write_private(path: Path, data: dict) -> None:
    """데이터 폴더의 작업기 상태 파일(0600)을 원자적으로 쓴다."""
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_private(path: Path, limit: int = 64 * 1024) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        raw = P.read_fd(fd, limit)
        data = json.loads(raw.decode("utf-8"))
    except (P.ProtocolError, OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def db_id(store: Any) -> str:
    """app.db의 db 식별자. 표가 없으면(새 app.db) 만들고 한 번만 적는다."""
    with store.lock:
        store.db.execute("CREATE TABLE IF NOT EXISTS ssalmuk_worker_meta(k TEXT PRIMARY KEY, v TEXT)")
        row = store.db.execute("SELECT v FROM ssalmuk_worker_meta WHERE k='db'").fetchone()
        if row and isinstance(row[0], str) and P.HEX16.fullmatch(row[0]):
            return row[0]
        new = secrets.token_hex(8)
        store.db.execute("INSERT OR REPLACE INTO ssalmuk_worker_meta(k, v) VALUES ('db', ?)", (new,))
        return new


def _scalar(v: Any, limit: int) -> Any:
    if v is None or P.is_flag(v) or type(v) is int:
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    if isinstance(v, (list, dict)):
        return P.text(json.dumps(v, ensure_ascii=False, default=str), limit)
    return P.text(v, limit)


def make_d(typ: str, detail: dict, dev: bool = False) -> dict:
    """store detail → 평평한 d. 중첩 값은 json.dumps 뒤 300자로 자른 문자열, 문자열은 제어 문자를 뺀다."""
    drop = DROP_KEYS.get(typ, ())
    only = ONLY_KEYS.get(typ)
    keep = P.EVENT_KEEP.get(typ, ())
    d: dict[str, Any] = {}
    items = sorted((detail or {}).items(), key=lambda kv: kv[0] not in keep)  # 남길 키를 먼저
    for k, v in items:
        if not isinstance(k, str) or len(k) > P.D_KEY_MAX or k in drop or (only is not None and k not in only):
            continue
        if typ == "ad" and not (isinstance(v, (str, int, float)) and not isinstance(v, bool)):
            continue
        if typ == "notify" and k == "text":
            d[k] = P.text(v, P.NOTIFY_TEXT_MAX, newlines=True)
        else:
            d[k] = _scalar(v, P.D_STR_MAX)
        if len(d) >= P.D_KEYS_MAX:
            break
    return d


def _line_bytes(line: dict) -> bytes:
    return (json.dumps(line, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def fit_line(line: dict) -> bytes:
    """줄 4 KiB(줄바꿈 포함 UTF-8 바이트) 줄이기: 문자열 100자 → 남길 키만 → truncated(notify는 text 바이트 자르기)."""
    body = _line_bytes(line)
    if len(body) <= P.EVENT_LINE_MAX:
        return body
    d, typ = line["d"], line["type"]
    for k, v in list(d.items()):
        if isinstance(v, str) and not (typ == "notify" and k == "text"):
            d[k] = v[:100]
    body = _line_bytes(line)
    if len(body) <= P.EVENT_LINE_MAX:
        return body
    keep = P.EVENT_KEEP.get(typ, ())
    line["d"] = d = {k: v for k, v in d.items() if k in keep}
    body = _line_bytes(line)
    if len(body) <= P.EVENT_LINE_MAX:
        return body
    if typ == "notify" and isinstance(d.get("text"), str):
        d["truncated"] = True
        t = d["text"]
        while t and len(_line_bytes(line)) > P.EVENT_LINE_MAX:
            over = len(_line_bytes(line)) - P.EVENT_LINE_MAX
            t = t[:max(0, len(t) - max(1, over // 3))]
            d["text"] = t
        body = _line_bytes(line)
        if len(body) <= P.EVENT_LINE_MAX:
            return body
    line["d"] = {"truncated": True}
    return _line_bytes(line)


def _int_or_none(v: Any, lo: int, hi: int) -> int | None:
    return v if type(v) is int and lo <= v <= hi else None


def _hex32_or_none(v: Any) -> str | None:
    return v if isinstance(v, str) and P.HEX32.fullmatch(v) else None


def fit_daily(doc: dict) -> bytes:
    body = P._dumps(doc)
    if len(body) <= P.DAILY_MAX:
        return body
    s = doc["summary"]
    for key in ("channels",):
        if isinstance(s.get(key), dict):
            top = sorted(s[key].items(), key=lambda kv: -(kv[1].get("total", 0) if isinstance(kv[1], dict) else 0))
            s[key] = dict(top[:DAILY_KEEP])
    chk = s.get("check")
    if isinstance(chk, dict):
        for key in ("channels", "unrecorded"):
            if isinstance(chk.get(key), dict):
                chk[key] = dict(list(chk[key].items())[:DAILY_KEEP])
    s["truncated"] = True
    keep = set(s.get("channels") or {}) | set((chk or {}).get("channels") or {}) | set((chk or {}).get("unrecorded") or {})
    doc["names"] = {k: v for k, v in doc["names"].items() if k in keep}
    body = P._dumps(doc)
    if len(body) > P.DAILY_MAX:
        doc["text"] = doc["text"][:2000]
        body = P._dumps(doc)
    return body


def merge_streams(evs: list[dict], ses: list[dict], bal: list[dict]) -> list[tuple[str, dict]]:
    """세 갈래(각각 id 오름차순)를 시각 순서로 섞되, 갈래 안에서는 id 순서를 지킨다(머리끼리만 견주는 병합).
    시청 핵심 ts는 벽시계라 시계가 뒤로 뛰면 같은 갈래 안에서 id 순서와 ts 순서가 어긋난다. 통째로 ts 정렬하면
    큰 id가 먼저 나가 커서가 앞서고, 상한으로 루프가 끊기면 작은 id 행을 영영 내보내지 못한다."""
    lanes = [("events", "ts", evs), ("sessions", "ended_at", ses), ("balances", "ts", bal)]
    pos = [0, 0, 0]
    out: list[tuple[str, dict]] = []
    while True:
        best = None
        for i, (_, key, rows) in enumerate(lanes):
            if pos[i] < len(rows):
                k = (str(rows[pos[i]][key]), i)
                if best is None or k < best[0]:
                    best = (k, i)
        if best is None:
            return out
        i = best[1]
        out.append((lanes[i][0], lanes[i][2][pos[i]]))
        pos[i] += 1


class Exporter:
    """한 스레드에서만 부른다(작업기가 asyncio.to_thread로 하나씩)."""

    def __init__(self, store: Any, data_dir: Path, dirs: dict[str, int], boot: str, *, dev: bool = False,
                 mono: Callable[[], float] = time.monotonic) -> None:
        self.store = store
        self.cursor_path = data_dir / "state" / "worker-export.json"
        self.dirs = dirs
        self.boot = boot
        self.dev = dev
        self.mono = mono
        self.db = db_id(store)
        self.committed = self._load_cursor()
        self.cursor = dict(self.committed)
        self.seq = 0
        self.part: dict | None = None
        self.paused_reason: str | None = None
        self.backlog_files = 0
        self.warned: set[str] = set()

    # ---- 커서 ----
    def _load_cursor(self) -> dict:
        data = read_private(self.cursor_path)
        zero = {k: 0 for k in CURSOR_KEYS}
        if not data or data.get("db") != self.db:
            if data is not None:
                log.warning("내보내기 커서 파일이 이 app.db와 맞지 않아 처음부터 냄", extra={"event": "export_cursor_reset"})
            return zero
        out = {}
        for k in CURSOR_KEYS:
            v = data.get(k)
            if type(v) is not int or v < 0:
                return zero
            out[k] = v
        return out

    def _commit(self) -> None:
        if self.cursor == self.committed:
            return
        write_private(self.cursor_path, {"db": self.db, **self.cursor})
        self.committed = dict(self.cursor)

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    # ---- .part ----
    def _open_part(self, first: int) -> None:
        name = f".{self.boot}-{first:010d}.part"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_APPEND, 0o600,
                     dir_fd=self.dirs[P.EVENTS])
        self.part = {"fd": fd, "name": name, "final": f"{self.boot}-{first:010d}.jsonl", "lines": 0,
                     "opened": self.mono(), "bytes": 0}

    def _append(self, body: bytes, seq: int) -> None:
        if self.part is None:
            self._open_part(seq)
        view = memoryview(body)
        try:
            while view:
                n = os.write(self.part["fd"], view)
                if n == 0:
                    raise OSError("event write made no progress")
                view = view[n:]
        except OSError:
            try:
                os.close(self.part["fd"])
            finally:
                self._rewind_part(self.part["name"])
            raise
        self.part["lines"] += 1
        self.part["bytes"] += len(body)
        if self.part["lines"] >= P.EVENT_FILE_LINES:
            self.rotate(force=True)

    def rotate(self, force: bool = False) -> None:
        """.part를 fsync 뒤 rename해 완성하고 커서를 쓴다. 5초가 지났거나 64줄이 찼거나 force일 때."""
        part = self.part
        if part is None:
            return
        if not force and self.mono() - part["opened"] < PART_SEC:
            return
        try:
            try:
                os.fsync(part["fd"])
            finally:
                os.close(part["fd"])
            os.rename(part["name"], part["final"], src_dir_fd=self.dirs[P.EVENTS], dst_dir_fd=self.dirs[P.EVENTS])
            self.backlog_files += 1
            self._commit()
        except OSError:
            self._rewind_part(part["name"])
            raise
        self.part = None

    def _rewind_part(self, name: str) -> None:
        self.part = None
        self.cursor = dict(self.committed)
        try:
            os.unlink(name, dir_fd=self.dirs[P.EVENTS])
        except FileNotFoundError:
            pass  # 이미 완성한 파일은 그대로 두고, 다시 내보내면 받는 쪽에서 거른다.

    # ---- 상한 ----
    def _counts(self) -> dict:
        ev_n, ev_b = P.count_names(self.dirs[P.EVENTS], P.EVENT_NAME)
        bal_n, _ = P.count_names(self.dirs[P.BALANCES], P.SEQ_NAME)
        day_n, _ = P.count_names(self.dirs[P.DAILY], P.SEQ_NAME)
        return {"events": ev_n, "events_bytes": ev_b, "balances": bal_n, "daily": day_n}

    @staticmethod
    def _full(c: dict) -> bool:
        return (c["events"] >= P.EVENTS_FILES_MAX or c["events_bytes"] >= P.EVENTS_BYTES_MAX
                or c["balances"] >= P.BALANCES_FILES_MAX or c["daily"] >= P.DAILY_FILES_MAX)

    # ---- 한 번 ----
    def export_once(self) -> int:
        """새 기록을 내보낸다. 낸 항목 수를 돌려준다."""
        self.rotate()
        c = self._counts()
        self.backlog_files = c["events"] + c["balances"] + c["daily"]
        if self._full(c):
            if self.paused_reason != "backlog":
                log.warning("공유 폴더가 상한에 닿아 내보내기를 멈춤", extra={"event": "export_backlog", "fields": c})
            self.paused_reason = "backlog"
            return 0
        self.paused_reason = None
        with self.store.lock:
            db = self.store.db
            evs = [dict(r) for r in db.execute("SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?",
                                               (self.cursor["events_id"], EVENTS_BATCH)).fetchall()]
            ses = [dict(r) for r in db.execute(
                "SELECT * FROM watch_sessions WHERE ended_at IS NOT NULL AND id > ? ORDER BY id LIMIT ?",
                (self.cursor["sessions_closed_id"], SESSIONS_BATCH)).fetchall()]
            bal = [dict(r) for r in db.execute("SELECT * FROM balances WHERE id > ? ORDER BY id LIMIT ?",
                                               (self.cursor["balances_id"], BALANCES_BATCH)).fetchall()]
        n = 0
        for stream, row in merge_streams(evs, ses, bal):
            if self._full(c):
                self.paused_reason = "backlog"
                break
            rid = row["id"]
            if stream == "events":
                n += self._emit_event(row, c)
                self.cursor["events_id"] = max(self.cursor["events_id"], rid)
            elif stream == "sessions":
                n += self._emit_session(row)
                self.cursor["sessions_closed_id"] = max(self.cursor["sessions_closed_id"], rid)
            else:
                n += self._emit_balances(row, c)
                self.cursor["balances_id"] = max(self.cursor["balances_id"], rid)
            if self.part is None:  # 열린 .part가 없으면 처리한 항목이 모두 완성 파일에 있거나 내보내지 않은 것이다
                self._commit()
        if self.part is None:
            self._commit()
        return n

    def close(self) -> None:
        self.rotate(force=True)
        if self.part is None:
            self._commit()

    # ---- 항목별 ----
    def _map_type(self, t: str) -> str | None:
        if t in W_TYPES:
            return W_TYPES[t]
        if t in DEV_TYPES:
            return t if self.dev else None
        if t in SILENT_SKIP or t.startswith("w_"):
            return None
        if t in P.EVENT_KEEP and t not in ("notify", "daily", "worker", "cookie", "session_end"):
            return t
        if t not in self.warned:
            self.warned.add(t)
            log.warning(f"내보내지 않는 사건 종류: {P.text(t, 40)}", extra={"event": "export_unknown_type"})
        return None

    def _line(self, typ: str, seq: int, src_id: int, ts: Any, ch: Any, amount: Any, balance: Any, d: dict) -> bytes:
        return fit_line({"v": P.VERSION, "boot": self.boot, "seq": seq, "src": {"db": self.db, "id": src_id},
                         "ts": P.text(ts, 32), "type": typ, "ch": _hex32_or_none(ch),
                         "amount": _int_or_none(amount, -10**9, 10**9), "balance": _int_or_none(balance, 0, 10**12),
                         "d": d})

    def _emit_event(self, row: dict, c: dict) -> int:
        typ = self._map_type(row["type"])
        if typ is None:
            return 0
        try:
            detail = json.loads(row["detail"]) if row.get("detail") else {}
        except (ValueError, RecursionError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        seq = self.next_seq()
        if typ == "daily":
            fname = f"{self.boot}-{seq:010d}.json"
            doc = self._daily_doc(row, detail, seq)
            P.write_bytes(self.dirs[P.DAILY], fname, fit_daily(doc), P.DAILY_MAX)
            c["daily"] += 1
            d = {"day": P.text(detail.get("day"), 10), "file": fname, "total": _int_or_none(detail.get("total"), -10**13, 10**13)}
        else:
            d = make_d(typ, detail, self.dev)
        self._append(self._line(typ, seq, row["id"], row["ts"], row.get("channel_id"), row.get("amount"),
                                row.get("balance_after"), d), seq)
        return 1

    def _daily_doc(self, row: dict, detail: dict, seq: int) -> dict:
        summary = detail.get("summary") if isinstance(detail.get("summary"), dict) else {}
        if P.depth(summary) > P.MAX_DEPTH - 1:
            summary = {"truncated": True}
        names = detail.get("names") if isinstance(detail.get("names"), dict) else {}
        return {"version": P.VERSION, "boot": self.boot, "seq": seq, "src": {"db": self.db, "id": row["id"]},
                "day": P.text(detail.get("day"), 10), "at": P.text(row["ts"], 32),
                "scope_count": _int_or_none(detail.get("scope_count"), 0, 10**7),
                "summary": summary,
                "names": {k: P.text(v, 80) for k, v in names.items() if isinstance(k, str) and P.HEX32.fullmatch(k)},
                "text": P.text(detail.get("text"), 8000, newlines=True)}

    def _emit_session(self, row: dict) -> int:
        seq = self.next_seq()
        d = {"session": row["id"], "started_at": P.text(row.get("started_at"), 32),
             "reason": P.text(row.get("end_reason"), 40), "gained": _int_or_none(row.get("gained"), -10**12, 10**12)}
        self._append(self._line("session_end", seq, row["id"], row["ended_at"], row.get("channel_id"), None, None, d), seq)
        return 1

    def _emit_balances(self, row: dict, c: dict) -> int:
        try:
            data = json.loads(row["data"])
        except (ValueError, RecursionError, TypeError):
            data = {}
        chans = {k: v for k, v in (data.items() if isinstance(data, dict) else [])
                 if isinstance(k, str) and P.HEX32.fullmatch(k) and type(v) is int and 0 <= v <= 10**12}
        truncated = False
        if len(chans) > BALANCES_KEEP:
            chans = dict(sorted(chans.items(), key=lambda kv: -kv[1])[:BALANCES_KEEP])
            truncated = True
        seq = self.next_seq()
        doc = {"version": P.VERSION, "boot": self.boot, "seq": seq, "src": {"db": self.db, "id": row["id"]},
               "ts": P.text(row["ts"], 32), "total": max(0, min(int(row.get("total") or 0), 10**13)),
               "count": max(0, min(int(row.get("channels") or 0), 10**7)), "channels": chans,
               "last_event_src": _int_or_none(row.get("last_event"), 0, 10**15), "truncated": truncated}
        P.write_bytes(self.dirs[P.BALANCES], f"{self.boot}-{seq:010d}.json", P._dumps(doc), P.BALANCES_MAX)
        c["balances"] += 1
        return 1

    def public(self) -> dict:
        return {"events_id": self.committed["events_id"], "balances_id": self.committed["balances_id"],
                "backlog_files": self.backlog_files, "paused_reason": self.paused_reason}
