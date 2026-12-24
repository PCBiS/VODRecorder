"""SQLite 저장소(/data/app.db): 통나무 기록, 시청 세션, balances 잔액 기록(일일 요약 대조용)."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,              -- ISO8601(+09:00)
  channel_id TEXT,
  type TEXT NOT NULL,            -- watch | hour | claim | recover | state | error ...
  amount INTEGER,                -- 늘어난 통나무(없으면 NULL)
  balance_after INTEGER,
  detail TEXT                    -- JSON
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS watch_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  end_reason TEXT,
  gained INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS balances (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  total INTEGER NOT NULL,
  channels INTEGER NOT NULL,
  data TEXT NOT NULL,            -- JSON {channelId: amount} (보유량이 있는 채널 전부)
  last_event INTEGER             -- 기록할 때의 마지막 events.id(대조 구간을 사건 번호로 나눈다)
);
CREATE INDEX IF NOT EXISTS balances_ts ON balances(ts);
"""

# 통나무가 늘어난 기록으로 셈하는 종류
GAIN_TYPES = ("watch", "hour", "claim", "hour_external")


def now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            cols = [r[1] for r in self.db.execute("PRAGMA table_info(balances)").fetchall()]
            if "last_event" not in cols:  # 옛 판에서 만든 표
                self.db.execute("ALTER TABLE balances ADD COLUMN last_event INTEGER")
            # 앞 프로세스가 닫지 못한 세션은 지금 닫는다
            self.db.execute("UPDATE watch_sessions SET ended_at=?, end_reason='restart' WHERE ended_at IS NULL", (now_iso(),))

    def add_event(self, type_: str, channel_id: str | None = None, amount: int | None = None,
                  balance_after: int | None = None, **detail: Any) -> int:
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO events(ts, channel_id, type, amount, balance_after, detail) VALUES (?,?,?,?,?,?)",
                (now_iso(), channel_id, type_, amount, balance_after,
                 json.dumps(detail, ensure_ascii=False) if detail else None))
            return cur.lastrowid

    def events(self, limit: int = 200, before_id: int | None = None, types: list[str] | None = None) -> list[dict]:
        q = "SELECT * FROM events"
        cond, args = [], []
        if before_id:
            cond.append("id < ?")
            args.append(before_id)
        if types:
            cond.append(f"type IN ({','.join('?' * len(types))})")
            args.extend(types)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d["detail"]) if d["detail"] else {}
            out.append(d)
        return out

    def last_event(self, type_: str) -> dict | None:
        rows = self.events(limit=1, types=[type_])
        return rows[0] if rows else None

    def gained_since(self, since: datetime) -> int:
        with self.lock:
            r = self.db.execute(
                f"SELECT COALESCE(SUM(amount),0) FROM events WHERE ts >= ? AND type IN ({','.join('?' * len(GAIN_TYPES))})",
                (since.isoformat(timespec="seconds"), *GAIN_TYPES)).fetchone()
        return int(r[0] or 0)

    def gained_today(self) -> int:
        start = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.gained_since(start)

    def daily(self, days: int = 14) -> list[dict]:
        """날짜별(한국 시각) 획득량과 종류별 합."""
        start = (datetime.now(KST) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.lock:
            rows = self.db.execute(
                f"SELECT substr(ts,1,10) AS day, type, SUM(amount) AS s, COUNT(*) AS n FROM events "
                f"WHERE ts >= ? AND type IN ({','.join('?' * len(GAIN_TYPES))}) GROUP BY day, type ORDER BY day DESC",
                (start.isoformat(timespec="seconds"), *GAIN_TYPES)).fetchall()
        days_map: dict[str, dict] = {}
        for r in rows:
            d = days_map.setdefault(r["day"], {"day": r["day"], "total": 0})
            d[r["type"]] = int(r["s"] or 0)
            d["total"] += int(r["s"] or 0)
        return list(days_map.values())

    def open_session(self, channel_id: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO watch_sessions(channel_id, started_at) VALUES (?,?)", (channel_id, now_iso()))
            return cur.lastrowid

    def add_session_gain(self, sid: int, amount: int) -> None:
        with self.lock:
            self.db.execute("UPDATE watch_sessions SET gained = gained + ? WHERE id=?", (amount, sid))

    def close_session(self, sid: int, reason: str) -> None:
        with self.lock:
            self.db.execute("UPDATE watch_sessions SET ended_at=?, end_reason=? WHERE id=? AND ended_at IS NULL",
                            (now_iso(), reason, sid))

    def sessions(self, limit: int = 50) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM watch_sessions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]

    # ---- balances(전체 채널 통나무 보유량) ----

    def add_balances(self, amounts: dict[str, int]) -> None:
        with self.lock:
            last = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
            self.db.execute("INSERT INTO balances(ts, total, channels, data, last_event) VALUES (?,?,?,?,?)",
                            (now_iso(), sum(amounts.values()), len(amounts), json.dumps(amounts), last))

    def balances_near(self, ts: str, before: bool) -> dict | None:
        """ts 바로 앞(before) 또는 바로 뒤의 잔액 기록."""
        q = ("SELECT * FROM balances WHERE ts < ? ORDER BY ts DESC LIMIT 1" if before
             else "SELECT * FROM balances WHERE ts >= ? ORDER BY ts ASC LIMIT 1")
        with self.lock:
            r = self.db.execute(q, (ts,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["data"] = json.loads(d["data"])
        return d

    def latest_balances(self) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM balances ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return None
        d = dict(r)
        d["data"] = json.loads(d["data"])
        return d

    def day_summary(self, day: str, scope: set[str] | None = None) -> dict:
        """day(YYYY-MM-DD, 한국 시각)의 채널·종류별 획득과 balances 대조.

        대조: 그날 0시 직전과 다음날 0시 직전의 잔액 기록이 모두 있으면, 채널별 잔액 차이와 기록한 획득을 비교한다.
        통나무를 쓴 경우(승부예측 등)에는 차이가 날 수 있다.
        scope: 보고할 채널(설정 채널과 팔로잉). 주면 '다른 곳에서 쌓인 통나무'와 보유 합계를
        이 채널들과 시청기가 그날 기록한 채널로만 센다. None이면 balances의 모든 채널을 센다."""
        start = f"{day}T00:00:00+09:00"
        end_d = (datetime.fromisoformat(start) + timedelta(days=1)).isoformat(timespec="seconds")
        with self.lock:
            rows = self.db.execute(
                f"SELECT channel_id, type, SUM(amount) AS s, COUNT(*) AS n FROM events WHERE ts >= ? AND ts < ? "
                f"AND type IN ({','.join('?' * len(GAIN_TYPES))}) GROUP BY channel_id, type",
                (start, end_d, *GAIN_TYPES)).fetchall()
            hours = self.db.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND ts < ? AND type='hour'",
                                    (start, end_d)).fetchone()[0]
            hours_ext = self.db.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND ts < ? AND type='hour_external'",
                                        (start, end_d)).fetchone()[0]
            watch_min = self.db.execute(
                "SELECT COALESCE(SUM((julianday(MIN(COALESCE(ended_at, ?), ?)) - julianday(MAX(started_at, ?))) * 1440), 0) "
                "FROM watch_sessions WHERE started_at < ? AND (ended_at IS NULL OR ended_at >= ?)",
                (now_iso(), end_d, start, end_d, start)).fetchone()[0]
        per: dict[str, dict] = {}
        total = 0
        for r in rows:
            d = per.setdefault(r["channel_id"] or "-", {"total": 0})
            d[r["type"]] = int(r["s"] or 0)
            d["total"] += int(r["s"] or 0)
            total += int(r["s"] or 0)
        before = self.balances_near(start, before=True)
        after = self.balances_near(end_d, before=True)
        check = None
        if before and after and before["id"] != after["id"] and after.get("last_event") is not None:
            # 두 잔액 기록 사이에 적은 획득과 잔액 차이를 채널별로 맞춘다(기록 시각이 0시와 달라도 같은 구간끼리 비교)
            with self.lock:
                rec = {r["channel_id"]: int(r["s"] or 0) for r in self.db.execute(
                    f"SELECT channel_id, SUM(amount) AS s FROM events WHERE id > ? AND id <= ? "
                    f"AND type IN ({','.join('?' * len(GAIN_TYPES))}) GROUP BY channel_id",
                    (before.get("last_event") or 0, after["last_event"], *GAIN_TYPES)).fetchall()}
            check = {"from": before["ts"], "to": after["ts"], "channels": {}}
            for cid in set(rec) | set(per):
                if cid == "-":
                    continue
                diff = after["data"].get(cid, 0) - before["data"].get(cid, 0)
                check["channels"][cid] = {"recorded": rec.get(cid, 0), "balances_diff": diff,
                                          "match": diff == rec.get(cid, 0)}
            check["match"] = all(v["match"] for v in check["channels"].values())
            # 시청기가 기록하지 않은 채널에서 늘어난 몫(다른 기기·녹화기·홈 미리보기 등)
            check["unrecorded"] = {cid: amt - before["data"].get(cid, 0) for cid, amt in after["data"].items()
                                   if cid not in check["channels"] and amt - before["data"].get(cid, 0) > 0
                                   and (scope is None or cid in scope)}
        with self.lock:
            stalls = self.db.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND ts < ? AND type='accrual_stalled'",
                                     (start, end_d)).fetchone()[0]
            lost = {r[0]: r[1] for r in self.db.execute(
                "SELECT type, COUNT(*) FROM events WHERE ts >= ? AND ts < ? AND type IN ('hour_expired','hour_vanished') "
                "GROUP BY type", (start, end_d)).fetchall()}
        bal_total = bal_channels = excluded = None
        if after:
            if scope is None:
                bal_total, bal_channels, excluded = after["total"], sum(1 for v in after["data"].values() if v), 0
            else:
                keep = set(scope) | {c for c in per if c != "-"}
                bal_total = sum(v for c, v in after["data"].items() if c in keep)
                bal_channels = sum(1 for c, v in after["data"].items() if c in keep and v)
                excluded = sum(1 for c, v in after["data"].items() if c not in keep and v)
        return {"day": day, "total": total, "channels": per, "hour_claims": hours, "hour_external_claims": hours_ext, "accrual_stalls": stalls,
                "hour_expired": lost.get("hour_expired", 0), "hour_vanished": lost.get("hour_vanished", 0),
                "watch_minutes": round(watch_min or 0), "check": check,
                "balances_total": bal_total, "balances_channels": bal_channels, "balances_excluded": excluded}

    def latest_balances_id(self) -> int | None:
        with self.lock:
            r = self.db.execute("SELECT MAX(id) FROM balances").fetchone()
        return r[0] if r and r[0] is not None else None

    def foreign_gain(self, since_id: int | None, exclude: str | None) -> dict[str, int]:
        """since_id 잔액 기록과 가장 최근 기록 사이에 '시청기가 기록하지 않은' 채널에서 늘어난 몫(큰 것부터 5개).
        시청기가 그 사이에 적립을 기록한 채널(전환 전 채널 등)과 exclude는 뺀다."""
        if since_id is None:
            return {}
        with self.lock:
            old = self.db.execute("SELECT data, last_event FROM balances WHERE id=?", (since_id,)).fetchone()
            new = self.db.execute("SELECT id, data, last_event FROM balances ORDER BY id DESC LIMIT 1").fetchone()
            if not old or not new or new["id"] == since_id:
                return {}
            own = {r[0]: int(r[1] or 0) for r in self.db.execute(
                f"SELECT channel_id, SUM(amount) FROM events WHERE id > ? AND id <= ? "
                f"AND type IN ({','.join('?' * len(GAIN_TYPES))}) GROUP BY channel_id",
                (old["last_event"] or 0, new["last_event"] or 0, *GAIN_TYPES)).fetchall()}
        o, n = json.loads(old["data"]), json.loads(new["data"])
        # 잔액 차이에서 시청기가 같은 구간에 기록한 몫을 뺀 나머지(다른 곳에서 쌓인 몫)
        diff = {cid: amt - o.get(cid, 0) - own.get(cid, 0) for cid, amt in n.items() if cid != exclude}
        diff = {cid: v for cid, v in diff.items() if v > 0}
        return dict(sorted(diff.items(), key=lambda x: -x[1])[:5])
