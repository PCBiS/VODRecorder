"""시청 핵심(chzzk_log_ssalmuk 0.6.1) 접점 감싸기. 시청 핵심 코드는 바꾸지 않는다(폴더 해시 고정).

- QueueNotifier: 주입 notifier. 알림을 store에 w_notify로 적어 /watchq 사건으로 내보낸다. 텔레그램 토큰은 없다.
  시청 핵심이 설정 조건 없이 보내는 선택 알림(적립 정지·재개, 보상 만료·사라짐)과 플래그가 있는 선택 알림(1시간 보상,
  "다른 기기에서 받으세요")을 kind별로 걸러 기본 끔으로 만든다(규약 config의 notify_* 플래그로 켠다).
- to_core_config: 규약 config → 시청 핵심 Config. CHZZK_CHANNEL 환경변수를 읽지 않는다(env_default=False).
- accept_cookie, run_cmd, reduce_status, reduce_channels, daily_build, render_daily_text.
- 팔로잉 씨앗(규약 판 2): read_followings, FollowSeed. 녹화기가 받은 팔로잉을 watcher.set_followings로 넣고, 빼는 채널은
  시청 후보(follow_ids)에서만 거른다. 시청 핵심 코드는 바꾸지 않고 Watcher 객체의 set_followings만 감싼다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from chzzk_log_ssalmuk import cookies
from chzzk_log_ssalmuk.config import Config

from . import protocol as P

log = logging.getLogger("ssalmuk_worker.bridge")

PREFIX = "[chzzk-log-ssalmuk] "
# 규약 config에서 시청 핵심 Config로 넘기는 키(notify_accrual·notify_hour_lost는 다리만 쓴다)
CORE_KEYS = ("channels", "include_followings", "preempt", "active_hours", "quality", "volume", "claim_others",
             "notify_hourly", "notify_hour_elsewhere", "daily_summary", "pin", "paused", "pin_switch")
NOT_WATCHING = "지금 시청 중이 아닙니다"


def now_iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(t, P.KST).isoformat(timespec="seconds") if t is not None else \
        datetime.now(P.KST).isoformat(timespec="seconds")


# ---- 알림 ----
class QueueNotifier:
    """시청 핵심 notifier 계약: `async send(kind, text) -> dict`(예외를 내지 않는다), `configured()`, `public()`.
    같은 kind 30분 묶음은 확장이 한다. 다리는 kind별 기본 끔 거르기만 한다(규약 config의 notify_* 플래그)."""

    def __init__(self, store: Any, cfg: Callable[[], dict | None], cur: Callable[[], str | None] = lambda: None,
                 dev: bool = False, clock: Callable[[], float] | None = None) -> None:
        self.store = store
        self.cfg = cfg
        self.cur = cur
        self.dev = dev
        self.clock = clock
        self.sent = 0
        self.errors = 0
        self.filtered: dict[str, int] = {}
        self.last: dict | None = None

    def kind_of(self, kind: str) -> str:
        if kind not in P.NOTIFY_KINDS or (kind == "test" and not self.dev):
            return "other"
        return kind

    async def send(self, kind: str, text: str) -> dict:
        try:
            k = self.kind_of(str(kind))
            if not P.notify_enabled(self.cfg(), k):
                self.filtered[k] = self.filtered.get(k, 0) + 1
                return {"skipped": "filtered"}
            body = str(text)
            if body.startswith(PREFIX):
                body = body[len(PREFIX):]
            body = P.text(body, P.NOTIFY_TEXT_MAX, newlines=True)
            ch = self.cur()
            ch = ch if isinstance(ch, str) and P.HEX32.fullmatch(ch) else None
            self.store.add_event("w_notify", ch, kind=k, text=body, ch=ch)
            self.sent += 1
            self.last = {"kind": k, "at": now_iso(self.clock() if self.clock else None)}
            return {"queue": "ok"}
        except Exception as e:  # noqa: BLE001 - 계약상 예외를 내지 않는다
            self.errors += 1
            log.warning(f"알림을 큐에 적지 못함: {type(e).__name__}", extra={"event": "notify_queue_error"})
            return {"queue": "error"}

    def configured(self) -> bool:
        return True

    def public(self) -> dict:
        return {"configured": True, "via": "queue", "sent": self.sent, "errors": self.errors,
                "filtered": dict(self.filtered), "last": self.last}


# ---- 설정 ----
def to_core_config(clean: dict, mode: str = "headless") -> Config:
    """규약 config(check_config 통과값) → 시청 핵심 Config. mode·hold_hour_claim_min은 다리가 정하고, poll_sec·idle_check_sec는
    시청 핵심 기본값이다. 빈 dict라도 환경변수 CHZZK_CHANNEL을 읽지 않는다(env_default=False)."""
    d = {k: clean[k] for k in CORE_KEYS}
    d["channels"] = [dict(c) for c in clean["channels"]]
    d.update(mode=mode, hold_hour_claim_min=0)
    return Config.from_dict(d, env_default=False)


# ---- 쿠키 ----
def _missing_names(text: str) -> bool:
    try:
        data = json.loads(text.lstrip("﻿").strip())
    except Exception:  # noqa: BLE001 - 깨진 원문은 parse가 unparsable로 판정한다
        return False
    if not isinstance(data, dict):
        return False
    for d in (data, data.get("chzzk") if isinstance(data.get("chzzk"), dict) else {}):
        if all(isinstance(d.get(n), str) and d.get(n).strip() for n in cookies.NAMES):
            return False
    return True


def accept_cookie(root_fd: int, data_dir: Path, now: float, ignore: P.IgnoreList) -> tuple[str, bool] | None:
    """cookie.inbox를 받는다. 없으면 None, 있으면 (결과 코드, 새로 알릴 것인가).
    열고 바로 fstat한 값을 보관한 뒤 곧바로 지우고(형·크기·나이 검사 전에), 보관한 값으로 검사한다. 폴더는 지우지 않는다.
    원문·값·parse 오류문은 어디에도 남기지 않는다."""
    name = P.COOKIE_INBOX
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=root_fd)
    except FileNotFoundError:
        return None
    except OSError:
        st = P.lstat(root_fd, name)
        if st is None:
            return None
        if stat.S_ISDIR(st.st_mode):
            return "not_regular", ignore.first(name, st)
        try:
            os.unlink(name, dir_fd=root_fd)
        except FileNotFoundError:
            pass
        return "not_regular", True
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return "not_regular", ignore.first(name, st)
        try:
            os.unlink(name, dir_fd=root_fd)
        except FileNotFoundError:
            pass
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return "not_regular", True
        if st.st_size > P.COOKIE_INBOX_MAX:
            return "too_large", True
        try:
            raw = P.read_fd(fd, P.COOKIE_INBOX_MAX, st=st)
        except P.ProtocolError as e:
            return ("too_large" if str(e) == "too_large" else "not_regular"), True
        try:
            body = P.check_cookie_inbox(P.parse_json(raw))
        except P.ProtocolError:
            return "unparsable", True
        if P.cookie_age(st.st_mtime, body["at"], now) != "ok":
            return "expired", True
        if _missing_names(body["text"]):
            return "missing_names", True
        # 시청 핵심 parse는 ValueError 밖의 예외도 낸다(깊은 중첩 RecursionError, 큰 정수 expirationDate OverflowError 등).
        # 원문은 이미 지웠으므로 어떤 예외든 결과 코드로 바꾸고, 예외 이름만 남긴다(메시지는 버린다)
        try:
            values, expires, kind = cookies.parse(body["text"])
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, ValueError):
                log.warning(f"쿠키 원문을 읽지 못함: {type(e).__name__}", extra={"event": "cookie_parse_error"})
            return "unparsable", True
        try:
            cookies.save(data_dir, values, expires, kind)
        except Exception as e:  # noqa: BLE001 - 디스크 가득 등
            log.warning(f"쿠키를 저장하지 못함: {type(e).__name__}", extra={"event": "cookie_save_error"})
            return "save_failed", True
        return "ok", True
    finally:
        os.close(fd)


# ---- 팔로잉 씨앗(규약 판 2) ----
def read_followings(root_fd: int) -> dict | None:
    """followings.json(검사 통과값) 또는 None(없음). 틀리면 ProtocolError."""
    d = P.read_json(root_fd, P.FOLLOWINGS, P.FOLLOWINGS_MAX)
    return None if d is None else P.check_followings(d)


class FollowSeed:
    """Watcher 하나에 붙는다. set_followings를 감싸 빼는 채널을 시청 후보(follow_ids)에서만 거른다(팔로우 목록 표시와
    일일 요약 범위는 그대로 둔다). 핵심이 Chrome 탭 안에서 스스로 받아도 같은 감싸기를 지난다."""

    def __init__(self, watcher: Any, follow_max: int) -> None:
        self.watcher = watcher
        self.follow_max = follow_max
        self.exclude: frozenset[str] = frozenset()
        self.seeded_at: str | None = None
        self.count: int | None = None
        orig = watcher.set_followings  # 바운드 메서드(클래스는 건드리지 않는다)

        def set_followings(lst: list[dict], at: str | None) -> None:
            orig(lst, at)
            self.refilter()

        watcher.set_followings = set_followings
        self.refilter()

    def refilter(self) -> None:
        w = self.watcher
        w.follow_ids = [x["id"] for x in (w.follow_list or []) if x.get("id") not in self.exclude][:self.follow_max]

    def apply(self, doc: dict) -> bool:
        """검사 통과한 followings.json을 넣는다. 목록이 있으면 씨앗을 넣고(True), 없으면 빼는 채널만 다시 거른다."""
        self.exclude = frozenset(doc.get("exclude") or ())
        lst = doc.get("list")
        if lst is None:
            self.refilter()
            return False
        self.watcher.set_followings([dict(x) for x in lst], doc.get("at"))
        self.seeded_at, self.count = doc.get("at"), len(lst)
        return True


# ---- 명령 ----
async def run_cmd(watcher: Any, name: str, args: dict, data_dir: Path) -> tuple[bool, str, str]:
    """명령 하나를 실행한다. (ok, code, msg). msg는 값 없는 짧은 글이다."""
    try:
        if name == "view":
            watcher.note_view()
            return True, "done", ""
        if name == "cookie_clear":
            cookies.store_path(data_dir).unlink(missing_ok=True)
            watcher.on_cookies_changed()
            return True, "done", ""
        if name in ("reload", "restart", "shot"):
            res = await watcher.command(name)
        elif name == "test":
            res = await watcher.command("test", **args)
        else:
            return False, "unknown", ""
    except asyncio.TimeoutError:
        return False, "timeout", ""
    except Exception as e:  # noqa: BLE001 - ConfigReadOnly 등
        return False, "error", type(e).__name__
    if not isinstance(res, dict):
        return False, "error", "result"
    if res.get("ok"):
        return True, "done", ""
    err = str(res.get("error") or "")
    if err == NOT_WATCHING:
        return False, "not_watching", ""
    return False, "error", P.text(err, 200)


# ---- 상태 줄이기 ----
def _t(v: Any, n: int) -> str | None:
    return P.text(v, n) if isinstance(v, str) else None


def _i(v: Any, lo: int = -10**12, hi: int = 10**12) -> int | None:
    return P.integer(v, lo, hi)


def _n(v: Any, lo: float = 0, hi: float = 10**6) -> float | None:
    return P.num(v, lo, hi)


def _b(v: Any) -> bool | None:
    return v if P.is_flag(v) else None


def _h(v: Any) -> str | None:
    return v if isinstance(v, str) and P.HEX32.fullmatch(v) else None


def _live(v: Any) -> bool | None:
    return True if v == "OPEN" else False if v == "CLOSE" else None


def _quality(q: Any) -> dict | None:
    if not isinstance(q, dict) or not isinstance(q.get("mode"), str):
        return None
    return {"mode": P.text(q["mode"], 20), "ok": _b(q.get("ok")), "try": _i(q.get("try"), 0, 10**6),
            "picked": _t(q.get("picked"), 40), "height": _i(q.get("height"), 0, 10**5), "error": _t(q.get("error"), 80)}


def _login(v: Any) -> dict | None:
    if not isinstance(v, dict) or not P.is_flag(v.get("ok")):
        return None
    return {"ok": v["ok"], "at": _t(v.get("at"), 32)}


def reduce_status(st: dict, cfg_clean: dict | None) -> dict:
    """watcher.status()에서 규약의 키만 형을 맞춰 고른다. 형이 다른 키는 null로 둔다."""
    cands = []
    for row in (st.get("candidates") or [])[:50]:
        if not isinstance(row, dict) or not _h(row.get("id")):
            continue
        iu = row.get("inactive_until")
        cands.append({"id": row["id"], "name": P.text(row.get("name") or "", 80), "live": _live(row.get("live")),
                      "title": _t(row.get("title"), 100), "viewers": _i(row.get("viewers"), 0, 10**9),
                      "inactive": bool(row.get("inactive")),
                      "inactive_until": P.iso(iu) if P.num(iu, 0, 10**11) is not None else None,
                      "balance": _i(row.get("balance"), 0, 10**12),
                      "tier": row.get("tier") if row.get("tier") in ("group", "follow") else None,
                      "following": bool(row.get("following")), "rank": _i(row.get("rank"), 0, 10**6)})
    info = st.get("info") if isinstance(st.get("info"), dict) else {}
    ch = info.get("channel") if isinstance(info.get("channel"), dict) else {}
    lv = info.get("live") if isinstance(info.get("live"), dict) else {}
    acc = st.get("accrual") if isinstance(st.get("accrual"), dict) else {}
    rec = st.get("recover") if isinstance(st.get("recover"), dict) else {}
    ses = st.get("session") if isinstance(st.get("session"), dict) else {}
    sb = st.get("sandbox") if isinstance(st.get("sandbox"), dict) else {}
    group_empty = {c["id"] for c in (cfg_clean or {}).get("channels", []) if not c.get("name")}
    found = {k: P.text(v, 80) for k, v in (st.get("found_names") or {}).items()
             if isinstance(k, str) and k in group_empty and isinstance(v, str)}
    return {
        "state": P.text(st.get("state") or "", 24), "detail": P.text(st.get("detail") or "", 200),
        "since": _t(st.get("since"), 32),
        "current": _h(st.get("current")), "current_name": _t(st.get("current_name"), 80),
        "watching": bool(st.get("watching")), "pin": _h(st.get("pin")), "pending_better": _h(st.get("pending_better")),
        "candidates": cands,
        "hour": {"anchor": _t(st.get("hour_anchor"), 32), "eta": _t(st.get("hour_eta"), 32),
                 "fail": _i(st.get("hour_fail"), 0, 10**6), "selector_broken": bool(st.get("selector_broken"))},
        "accrual": {"state": _t(acc.get("state"), 24), "eligible_min": _n(acc.get("eligible_min")),
                    "episode": _b(acc.get("episode")), "episode_min": _n(acc.get("episode_min")),
                    "suspect_min": _n(acc.get("suspect_min")), "stalled_min": _n(acc.get("stalled_min"))},
        "recover": {"level": _i(rec.get("level"), 0, 100), "since": _t(rec.get("since"), 32) if isinstance(rec.get("since"), str) else None,
                    "count": _i(rec.get("count"), 0, 10**9), "last": _t(rec.get("last"), 200)},
        "restarts": _i(st.get("restarts"), 0, 10**9) or 0, "switches": _i(st.get("switches"), 0, 10**9) or 0,
        "session": {"id": _i(ses.get("id"), 0, 10**15), "minutes": _n(ses.get("minutes"), 0, 10**7)},
        "today": _i(st.get("today"), 0, 10**9) or 0,
        "info": {"channel": {"name": _t(ch.get("name"), 80)},
                 "live": {"status": _t(lv.get("status"), 16), "title": _t(lv.get("title"), 100),
                          "viewers": _i(lv.get("viewers"), 0, 10**9), "category": _t(lv.get("category"), 60)},
                 "balance": _i(info.get("balance"), 0, 10**12), "tier": _i(info.get("tier"), 0, 100),
                 "multiplier": _n(info.get("multiplier"), 0, 100), "quality": _quality(info.get("quality")),
                 "ad": _b(info.get("ad")), "login": _login(info.get("login")),
                 "last_poll": _t(info.get("last_poll"), 32)},
        "sandbox": {"requested": bool(sb.get("requested")), "active": _b(sb.get("active")),
                    "detail": P.text(sb.get("detail") or "", 200)},
        "memory_mb": _i(st.get("memory_mb"), 0, 10**7),
        "chrome": P.text(st.get("chrome_version") or "", 64),
        "hold_reason": _t(st.get("hold_reason"), 80),
        "config_error": _t(st.get("config_error"), 200),
        "found_names": dict(list(found.items())[:20]),
        "login_block": bool(st.get("login_block")),
    }


def fit_status(doc: dict) -> bytes:
    """64 KiB 줄이기: 후보 제목 비움 → 후보 20행 → found_names 비움 → 후보 비움과 detail 표시."""
    body = P._dumps(doc)
    steps = (lambda d: [c.update(title=None) for c in d.get("candidates", [])],
             lambda d: d.update(candidates=d.get("candidates", [])[:20]),
             lambda d: d.update(found_names={}),
             lambda d: d.update(candidates=[], detail=P.text(f"{d.get('detail', '')} status_truncated", 200)))
    for step in steps:
        if len(body) <= P.STATUS_MAX:
            break
        step(doc)
        body = P._dumps(doc)
    return body


def reduce_channels(view: dict, boot: str, at: str) -> bytes:
    def row(r: dict, group: bool) -> dict | None:
        if not isinstance(r, dict) or not _h(r.get("id")):
            return None
        out = {"id": r["id"], "name": P.text(r.get("name") or "", 80), "live": _live(r.get("live")),
               "viewers": _i(r.get("viewers"), 0, 10**9), "rank": _i(r.get("rank"), 0, 10**6),
               "balance": _i(r.get("balance"), 0, 10**12)}
        if group:
            out["following"] = bool(r.get("following"))
        return out

    doc = {"version": P.VERSION, "boot": boot, "at": at, "follow_known": bool(view.get("follow_known")),
           "follow_at": _t(view.get("follow_at"), 32), "follow_checked_at": _t(view.get("follow_checked_at"), 32),
           "include_followings": bool(view.get("include_followings")), "current": _h(view.get("current")),
           "pin": _h(view.get("pin")),
           "group": [x for x in (row(r, True) for r in (view.get("group") or [])[:20]) if x],
           "follows": [x for x in (row(r, False) for r in (view.get("follows") or [])) if x]}
    body = P._dumps(doc)
    if len(body) > P.CHANNELS_MAX:
        doc["truncated"] = True
        lo, hi = 0, len(doc["follows"])
        full = doc["follows"]
        while lo < hi:  # 한도 안에 드는 가장 긴 앞부분
            mid = (lo + hi + 1) // 2
            doc["follows"] = full[:mid]
            if len(P._dumps(doc)) <= P.CHANNELS_MAX:
                lo = mid
            else:
                hi = mid - 1
        doc["follows"] = full[:lo]
        body = P._dumps(doc)
    return body


# ---- 일일 요약 ----
class Labels:
    """watcher.ch_label의 이름표를 루프 스레드에서 복사해 둔 것(설정 이름 → 찾은 이름 → 팔로우 이름 → 방송 이름 → ID 앞 8자)."""

    def __init__(self, cfg_names: dict, found: dict, follow: dict, live: dict, follow_known: bool) -> None:
        self.maps = (dict(cfg_names), dict(found), dict(follow), dict(live))
        self.follow_known = follow_known

    @classmethod
    def of(cls, watcher: Any) -> "Labels":
        return cls({c["id"]: c["name"] for c in watcher.cfg.channels}, watcher.found_names, watcher.follow_names,
                   {k: (v or {}).get("name") for k, v in watcher.live_info.items()}, bool(watcher.follow_known))

    def __call__(self, cid: str | None) -> str:
        if not cid:
            return "-"
        for m in self.maps:
            if m.get(cid):
                return m[cid]
        return cid[:8]


def render_daily_text(day: str, s: dict, label: Labels) -> str:
    """시청 핵심 Watcher.daily_text(0.6.1)의 문구를 그대로 옮겼다. 시험이 같은 store·scope로 시청 핵심 결과와 견준다."""
    ext = f", 그중 다른 곳에서 {s['hour_external_claims']}회" if s.get("hour_external_claims") else ""
    lines = [f"[chzzk-log-ssalmuk] {day} 요약",
             f"획득 +{s['total']:,} (1시간 보상 {s['hour_claims'] + s.get('hour_external_claims', 0)}회{ext}, 시청 약 {s['watch_minutes']}분)"]
    for cid, d in sorted(s["channels"].items(), key=lambda x: -x[1]["total"]):
        parts = [f"시청 {d.get('watch', 0)}", f"1시간 {d.get('hour', 0) + d.get('hour_external', 0)}", f"기타 {d.get('claim', 0)}"]
        if d.get("hour_external"):
            parts.append(f"그중 다른 곳에서 받은 1시간 {d['hour_external']}")
        lines.append(f"- {label(cid)}: +{d['total']:,} ({', '.join(parts)})")
    chk = s["check"]
    if chk is None:
        lines.append("balances 대조: 그날 앞뒤 잔액 기록이 없어 하지 못함")
    else:
        bad = [cid for cid, v in chk["channels"].items() if not v["match"]]
        lines.append("balances 대조: " + ("일치" if not bad else
                     "불일치 " + ", ".join(f"{label(c)}(기록 {chk['channels'][c]['recorded']}, "
                                           f"잔액 차이 {chk['channels'][c]['balances_diff']})" for c in bad)))
    if chk and chk.get("unrecorded"):
        u = chk["unrecorded"]
        lines.append(f"다른 곳에서 쌓인 통나무 +{sum(u.values()):,} (채널 {len(u)}개, 시청기 기록 밖)")
    if s.get("accrual_stalls"):
        lines.append(f"적립 정지 {s['accrual_stalls']}회(재생은 정상인데 5분 적립이 없던 구간)")
    if s.get("hour_expired") or s.get("hour_vanished"):
        parts = []
        if s.get("hour_expired"):
            parts.append(f"만료 {s['hour_expired']}회(1시간 안에 받지 못함)")
        if s.get("hour_vanished"):
            parts.append(f"그 밖에 사라짐 {s['hour_vanished']}회")
        lines.append("받지 못한 1시간 보상: " + ", ".join(parts))
    if s["balances_total"] is not None:
        note = f", 팔로잉·설정 밖 {s['balances_excluded']}개 채널은 뺌" if s.get("balances_excluded") else ""
        fol = "" if label.follow_known else " (팔로잉 목록을 아직 받지 못해 설정 채널과 시청기가 기록한 채널만)"
        lines.append(f"수집 채널 보유 {s['balances_total']:,} (채널 {s['balances_channels']}개{note}){fol}")
    return "\n".join(lines)


def daily_build(store: Any, day: str, scope: set[str] | None, label: Labels) -> tuple[dict, str, dict]:
    """요약을 한 번만 계산한다(store.day_summary 한 번). (summary, 문구, 이름표)."""
    s = store.day_summary(day, scope)
    text = render_daily_text(day, s, label)
    ids = set(s.get("channels") or {})
    chk = s.get("check") or {}
    ids |= set(chk.get("channels") or {}) | set(chk.get("unrecorded") or {})
    names = {cid: P.text(label(cid), 80) for cid in ids if isinstance(cid, str) and P.HEX32.fullmatch(cid)}
    return s, text, names
