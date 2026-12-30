"""시청 확장 저장소 watch.sqlite3.

쓰기는 서비스 잠금 안에서만 한다. 조회 API와 로그 묶음은 읽기 전용 연결(ro_connect)을 따로 쓴다(WAL이라 막히지 않는다).
사건·잔액의 (src.db, type, src.id)는 seen 표에 두고 지우지 않는다. 일일 요약은 날짜가 유일 키다.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from ssalmuk_worker import protocol as P

SCHEMA = 1
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seen (
  db TEXT NOT NULL, type TEXT NOT NULL, src_id INTEGER NOT NULL,
  PRIMARY KEY (db, type, src_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, boot TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL, type TEXT NOT NULL,
  ch TEXT, amount INTEGER, balance INTEGER, d TEXT NOT NULL,
  src_db TEXT, src_id INTEGER, received_at REAL NOT NULL,
  UNIQUE (boot, seq));
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_type_ts ON events (type, ts);
CREATE INDEX IF NOT EXISTS events_type_id ON events (type, id);
CREATE TABLE IF NOT EXISTS balances (
  id INTEGER PRIMARY KEY, boot TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL,
  total INTEGER NOT NULL, count INTEGER NOT NULL, channels TEXT NOT NULL, last_event_src INTEGER,
  truncated INTEGER NOT NULL, src_db TEXT, src_id INTEGER, received_at REAL NOT NULL,
  UNIQUE (boot, seq));
CREATE TABLE IF NOT EXISTS daily (
  day TEXT PRIMARY KEY, boot TEXT NOT NULL, seq INTEGER NOT NULL, src_db TEXT, src_id INTEGER,
  at TEXT, scope_count INTEGER, total INTEGER, summary TEXT NOT NULL, names TEXT NOT NULL, text TEXT NOT NULL,
  truncated INTEGER NOT NULL, received_at REAL NOT NULL, notified INTEGER NOT NULL DEFAULT 0);
"""

GAIN_TYPES = ("watch", "hour", "claim", "hour_external")  # 적립 종류(400일 보관, 획득 표)
KEEP_GAIN_DAYS, KEEP_OTHER_DAYS, KEEP_BALANCES_DAYS = 400, 90, 30
PRUNE_BATCH = 1000
CLOSE_CHECKPOINT_WAIT_MS = 1000  # 닫을 때 WAL 정리가 바깥 읽기를 기다리는 한도

# 기록 묶음(시청 탭 "기록" 고르기)
GROUPS: dict[str, tuple[str, ...]] = {
    "gain": GAIN_TYPES + ("hour_seen", "hour_external_seen", "hour_left_unclaimed", "hour_expired", "hour_vanished",
                          "hour_not_here"),
    "accrual": ("accrual_suspect", "accrual_stalled", "accrual_recovered", "accrual_unknown"),
    "channel": ("inactive", "removed", "offline", "switch", "pin", "power_active"),
    "session": ("session_start", "session_end", "state"),
    "maint": ("maintenance", "maintenance_done", "recover", "recover_failed", "error", "login_required", "selector_broken",
              "ad"),
    "notify": ("notify", "daily"),
    "worker": ("worker", "cookie", "manual", "test", "mark"),
}


def _chmod_files(path: Path) -> None:
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        try:
            os.chmod(p, 0o600)
        except FileNotFoundError:
            pass


def _epoch(ts: Any) -> float | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=P.KST)
    return dt.timestamp()


def ro_connect(path: Path, timeout: float = 0.2) -> sqlite3.Connection:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


class WatchStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.db = sqlite3.connect(self.path, timeout=5, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA_SQL)
            if self.meta("schema") is None:
                self.set_meta(schema=SCHEMA)
        except BaseException:
            self.db.close()
            raise
        _chmod_files(self.path)
        self._ro = threading.local()
        # 스레드마다 연 읽기 전용 연결을 모아 둔다. 스레드가 끝나도 연결은 바로 닫히지 않으므로 close()가 직접 닫는다
        self._ro_all: list[sqlite3.Connection] = []
        self._ro_lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        """읽기 전용 연결을 모두 닫고 WAL의 내용을 본체로 옮긴 뒤 닫는다.

        쓰기 연결이 마지막 연결로 닫혀야 SQLite가 `-wal`·`-shm`을 지운다. 저장소 밖의 연결이 남아 지우지 못해도
        내용은 본체로 옮겨 `-wal`을 비운다. 멈추는 길에서 부르므로 예외를 올리지 않고, 두 번 불러도 된다.
        """
        with self._ro_lock:
            if self._closed:
                return
            self._closed = True
            readers, self._ro_all = self._ro_all, []
        for db in readers:
            try:
                db.close()
            except sqlite3.Error:
                pass
        try:
            self.db.execute(f"PRAGMA busy_timeout={CLOSE_CHECKPOINT_WAIT_MS}")  # 읽는 중인 바깥 연결을 오래 기다리지 않는다
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            pass
        finally:
            try:
                self.db.close()
            except sqlite3.Error:
                pass

    # ---- meta ----
    def meta(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def has_meta(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM meta WHERE k=?", (key,)).fetchone() is not None

    def set_meta(self, **values: Any) -> None:
        with self._tx():
            for k, v in values.items():
                self.db.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                                (k, json.dumps(v)))

    def _tx(self):
        db = self.db

        class Tx:
            def __enter__(self_inner):
                db.execute("BEGIN IMMEDIATE")

            def __exit__(self_inner, typ, exc, tb):
                if typ is None:
                    db.execute("COMMIT")
                else:
                    db.execute("ROLLBACK")
                return False

        return Tx()

    # ---- 받기(한 파일 = 한 트랜잭션) ----
    def ingest(self, lane: str, boot: str, entries: list[dict[str, Any]], guard: P.SeqGuard, now: float) -> dict[str, Any]:
        """entries를 가드·seen으로 거른 뒤 넣는다. 가드 상태도 같은 트랜잭션에 저장한다.
        돌려주는 값: {"rows": [새로 넣은 것], "guard": n, "dup": n}. 실패하면 예외(가드는 그대로 둔다)."""
        g = P.SeqGuard(guard.state())
        out: dict[str, Any] = {"rows": [], "guard": 0, "dup": 0}
        with self._tx():
            for e in entries:
                if not g.accept(boot, lane, e["seq"]):
                    out["guard"] += 1
                    continue
                src = e.get("src")
                if src is not None:
                    kind = {"events": e.get("type", ""), "balances": "balances", "daily": "daily_file"}[lane]
                    cur = self.db.execute("INSERT OR IGNORE INTO seen (db, type, src_id) VALUES (?, ?, ?)",
                                          (src["db"], kind, src["id"]))
                    if cur.rowcount == 0:
                        out["dup"] += 1
                        continue
                if self._insert(lane, boot, e, now):
                    out["rows"].append(e)
                else:
                    out["dup"] += 1
            self.db.execute("INSERT INTO meta (k, v) VALUES ('guard', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                            (json.dumps(g.state()),))
        guard.last = g.last
        return out

    def _insert(self, lane: str, boot: str, e: dict[str, Any], now: float) -> bool:
        src = e.get("src") or {}
        if lane == "events":
            cur = self.db.execute(
                "INSERT OR IGNORE INTO events (boot, seq, ts, type, ch, amount, balance, d, src_db, src_id, received_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (boot, e["seq"], e["ts"], e["type"], e.get("ch"), e.get("amount"), e.get("balance"),
                 json.dumps(e.get("d") or {}, ensure_ascii=False), src.get("db"), src.get("id"), now))
            if cur.rowcount:
                e["id"] = cur.lastrowid
            return cur.rowcount > 0
        if lane == "balances":
            cur = self.db.execute(
                "INSERT OR IGNORE INTO balances (boot, seq, ts, total, count, channels, last_event_src, truncated, src_db,"
                " src_id, received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (boot, e["seq"], e["ts"], e["total"], e["count"], json.dumps(e["channels"]), e.get("last_event_src"),
                 int(bool(e["truncated"])), src.get("db"), src.get("id"), now))
            return cur.rowcount > 0
        summary = e["summary"]
        total = summary.get("total")
        cur = self.db.execute(
            "INSERT OR IGNORE INTO daily (day, boot, seq, src_db, src_id, at, scope_count, total, summary, names, text,"
            " truncated, received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e["day"], boot, e["seq"], src.get("db"), src.get("id"), P.text(e.get("at"), 32) or None,
             P.integer(e.get("scope_count"), 0, 10**7), total if type(total) is int else None,
             json.dumps(summary, ensure_ascii=False), json.dumps(e["names"], ensure_ascii=False),
             P.text(e["text"], 8000, newlines=True), 1 if summary.get("truncated") is True else 0, now))
        return cur.rowcount > 0

    def set_notified(self, day: str) -> None:
        with self._tx():
            self.db.execute("UPDATE daily SET notified=1 WHERE day=?", (day,))

    def daily_row(self, day: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM daily WHERE day=?", (day,)).fetchone()
        return dict(row) if row else None

    # ---- 보관 기간(한 시간에 한 번, 1000행씩) ----
    def prune(self, now: float) -> dict[str, int]:
        def cut(days: int) -> str:
            return P.iso(now - days * 86400)

        gain = ",".join("?" * len(GAIN_TYPES))
        with self._tx():
            self.db.execute(f"DELETE FROM events WHERE id IN (SELECT id FROM events WHERE type IN ({gain}) AND ts < ?"
                            f" LIMIT {PRUNE_BATCH})", (*GAIN_TYPES, cut(KEEP_GAIN_DAYS)))
            self.db.execute(f"DELETE FROM events WHERE id IN (SELECT id FROM events WHERE type NOT IN ({gain}) AND ts < ?"
                            f" LIMIT {PRUNE_BATCH})", (*GAIN_TYPES, cut(KEEP_OTHER_DAYS)))
            self.db.execute(f"DELETE FROM balances WHERE id IN (SELECT id FROM balances WHERE ts < ? LIMIT {PRUNE_BATCH})",
                            (cut(KEEP_BALANCES_DAYS),))
        return self.counts()

    def counts(self) -> dict[str, int]:
        return {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("events", "balances", "daily", "seen")}

    # ---- 조회(읽기 전용 연결. 스레드마다 하나) ----
    def ro(self) -> sqlite3.Connection:
        db = getattr(self._ro, "db", None)
        if db is None or self._closed:
            with self._ro_lock:
                if self._closed:  # 닫은 뒤에 다시 열면 옆 파일이 도로 생긴다
                    raise sqlite3.ProgrammingError("시청 저장소가 닫혔습니다")
                db = self._ro.db = ro_connect(self.path)
                self._ro_all.append(db)
        return db


# ---- 읽기 전용 조회(연결을 받는다) ----
def query_events(db: sqlite3.Connection, group: str | None, before_id: int | None, limit: int) -> tuple[list[dict], bool, int]:
    where, args = [], []
    count_where, count_args = [], []
    if group:
        types = GROUPS[group]
        clause = f"type IN ({','.join('?' * len(types))})"
        where.append(clause)
        args += types
        count_where.append(clause)
        count_args += types
    if before_id:
        where.append("id < ?")
        args.append(before_id)
    sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    rows = [dict(r) for r in db.execute(sql, (*args, limit + 1))]
    count_sql = "SELECT COUNT(*) FROM events" + (" WHERE " + " AND ".join(count_where) if count_where else "")
    total = int(db.execute(count_sql, count_args).fetchone()[0])
    return rows[:limit], len(rows) > limit, total


def query_balances(db: sqlite3.Connection, limit: int) -> list[dict]:
    return [dict(r) for r in db.execute("SELECT * FROM balances ORDER BY id DESC LIMIT ?", (limit,))]


def query_days(db: sqlite3.Connection, limit: int = 60) -> list[str]:
    return [r[0] for r in db.execute("SELECT day FROM daily ORDER BY day DESC LIMIT ?", (limit,))]


def query_daily(db: sqlite3.Connection, day: str) -> dict | None:
    row = db.execute("SELECT * FROM daily WHERE day=?", (day,)).fetchone()
    return dict(row) if row else None


def watched_channels(db: sqlite3.Connection, day: str) -> list[str]:
    """그날(KST [D 00:00, D+1 00:00))과 겹친 시청의 채널. 처음 나온 시각 순, 중복 없음.
    (가) 그날 시작한 세션 (나) 그날과 겹친 끝난 세션 (다) 그날의 획득 사건."""
    try:
        start = datetime.fromisoformat(day).replace(tzinfo=P.KST)
    except ValueError:
        return []
    lo, hi = start.timestamp(), (start + timedelta(days=1)).timestamp()
    wide_lo, wide_hi = P.iso(lo - 86400), P.iso(hi + 8 * 86400)
    found: list[tuple[float, str]] = []
    rows = db.execute("SELECT ts, type, ch, d FROM events WHERE ts >= ? AND ts < ? AND type IN (?,?,?,?,?) ORDER BY id",
                      (wide_lo, wide_hi, "session_start", "session_end", "watch", "hour", "claim"))
    for r in rows:
        ch = r["ch"]
        if not isinstance(ch, str) or not P.HEX32.fullmatch(ch):
            continue
        t = _epoch(r["ts"])
        if t is None:
            continue
        if r["type"] == "session_end":
            try:
                d = json.loads(r["d"])
            except ValueError:
                continue
            began = _epoch(d.get("started_at")) if isinstance(d, dict) else None
            if began is None or not (t >= lo and began < hi):
                continue
            found.append((max(began, lo), ch))
        elif lo <= t < hi:
            found.append((t, ch))
    out: list[str] = []
    for _, ch in sorted(found, key=lambda x: x[0]):
        if ch not in out:
            out.append(ch)
    return out


def channel_today(db: sqlite3.Connection, ch: str, day: str) -> dict[str, Any]:
    """채널 하나의 그날(KST) 획득(펼친 창): {"total", "watch", "hour", "claim", "last_watch"(ts|None)}.
    hour에는 다른 곳에서 받은 1시간 보상(hour_external)도 넣는다."""
    out: dict[str, Any] = {"total": 0, "watch": 0, "hour": 0, "claim": 0, "last_watch": None}
    try:
        start = datetime.fromisoformat(day).replace(tzinfo=P.KST)
    except ValueError:
        return out
    lo, hi = P.iso(start.timestamp()), P.iso((start + timedelta(days=1)).timestamp())
    rows = db.execute("SELECT type, COALESCE(SUM(amount), 0) AS n, MAX(ts) AS last FROM events "
                      "WHERE ch=? AND ts >= ? AND ts < ? AND type IN (?,?,?,?) GROUP BY type",
                      (ch, lo, hi, *GAIN_TYPES))
    for r in rows:
        key = "hour" if r["type"] in ("hour", "hour_external") else r["type"]
        n = int(r["n"] or 0)
        out[key] = out.get(key, 0) + n
        out["total"] += n
        if r["type"] == "watch":
            out["last_watch"] = r["last"]
    if out["last_watch"] is None:  # 그날 적립이 없으면 마지막 5분 적립은 그 전 것이라도 보인다
        row = db.execute("SELECT MAX(ts) FROM events WHERE ch=? AND type='watch'", (ch,)).fetchone()
        out["last_watch"] = row[0] if row else None
    return out


def watch_times(db: sqlite3.Connection, ch: str, since: str, limit: int = 24) -> list[str]:
    """채널의 5분 적립 시각(since 이후, 오래된 것부터). 펼친 창의 이번 시간 12칸."""
    rows = db.execute("SELECT ts FROM events WHERE ch=? AND type='watch' AND ts >= ? ORDER BY ts LIMIT ?", (ch, since, limit))
    return [r[0] for r in rows]


def export_events(db: sqlite3.Connection, since: str | None, limit: int) -> tuple[list[dict], bool]:
    sql = "SELECT ts, type, ch, amount, balance, d FROM events" + (" WHERE ts >= ?" if since else "") + " ORDER BY id DESC LIMIT ?"
    rows = [dict(r) for r in db.execute(sql, ((since,) if since else ()) + (limit + 1,))]
    out = []
    for r in rows[:limit]:
        try:
            r["d"] = json.loads(r["d"])
        except ValueError:
            r["d"] = {}
        out.append(r)
    out.reverse()
    return out, len(rows) > limit


def export_daily(db: sqlite3.Connection, limit: int = 60) -> list[dict]:
    return [dict(r) for r in db.execute("SELECT * FROM daily ORDER BY day DESC LIMIT ?", (limit,))]


def names_from(values: Iterable[tuple[str, str]]) -> dict[str, str]:
    return {k: v for k, v in values if isinstance(k, str) and isinstance(v, str) and v}
