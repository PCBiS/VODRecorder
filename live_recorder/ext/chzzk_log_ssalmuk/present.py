"""화면에 보낼 값 만들기. 작업기가 쓴 값은 형을 다시 보고 규약 text()로 자른다.
화면은 여기서 만든 문구를 그대로 textContent로 넣는다."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ssalmuk_worker import protocol as P

from .config import reject_text

COOKIE_RESULT_TEXT = {
    "ok": "받았습니다", "expired": "너무 늦게 받아 버렸습니다(10분)", "too_large": "너무 큽니다",
    "not_regular": "파일이 올바르지 않습니다", "unparsable": "쿠키 형식을 읽을 수 없습니다",
    "missing_names": "필요한 쿠키 이름이 없습니다", "save_failed": "작업기가 저장하지 못했습니다",
    "not_taken": "작업기가 받지 않았습니다",
}
CMD_CODE_TEXT = {
    "done": "끝났습니다", "not_watching": "지금 시청 중이 아닙니다", "unknown": "모르는 명령입니다",
    "dev_only": "개발판에서만 됩니다", "expired": "너무 늦게 받았습니다", "invalid": "명령이 올바르지 않습니다",
    "busy": "작업기가 준비 중입니다", "timeout": "시간 안에 끝나지 않았습니다", "error": "오류가 났습니다",
    "no_answer": "응답이 없습니다(12분)", "pending": "기다리는 중",
}
HOLD_ERROR_TEXT = {"type": "쉬기 값의 형식이 틀렸습니다", "past": "이미 지난 시각입니다", "range": "4시간 5분보다 깁니다",
                   "reason": "사유 값이 틀렸습니다"}
ACCRUAL_TEXT = {"ok": "적립 중", "unknown": "확인 중", "suspect": "적립이 의심스러움", "stalled": "적립 멈춤"}
PHASE_TEXT = {"waiting_config": "설정을 기다리는 중입니다", "running": "동작 중", "stopping": "멈추는 중", "error": "작업기 오류"}
CMD_NAME_TEXT = {"reload": "새로고침", "restart": "Chrome 다시 띄우기", "shot": "화면 가져오기", "view": "시청 탭 보는 중",
                 "cookie_clear": "쿠키 지우기", "test": "시험 명령"}
EVENT_TYPE_TEXT = {
    "watch": "시청 적립", "hour": "1시간 보상", "claim": "기타 보상", "hour_external": "다른 곳 1시간 보상",
    "hour_seen": "1시간 보상 보임", "hour_external_seen": "다른 곳 보상 확인", "hour_left_unclaimed": "1시간 보상 남김",
    "hour_expired": "보상 만료", "hour_vanished": "보상 사라짐", "hour_not_here": "보상이 여기 없음",
    "selector_broken": "버튼을 찾지 못함", "accrual_suspect": "적립 의심", "accrual_stalled": "적립 멈춤",
    "accrual_recovered": "적립 회복", "accrual_unknown": "적립 모름", "inactive": "채널 쉼", "removed": "채널 빠짐",
    "offline": "방송 꺼짐", "switch": "채널 옮김", "pin": "고정", "power_active": "통나무 상태", "session_start": "시청 시작",
    "session_end": "시청 끝", "state": "상태", "maintenance": "정비", "maintenance_done": "정비 끝", "recover": "복구",
    "recover_failed": "복구 실패", "error": "오류", "login_required": "로그인 필요", "ad": "광고 대기", "manual": "직접 조작",
    "notify": "알림", "daily": "일일 요약", "worker": "작업기", "cookie": "쿠키", "test": "시험", "mark": "표시",
}
# 사건 d의 키 → 요약에 쓰는 이름
D_LABELS = {
    "claim_amount": "양", "during": "중", "minutes": "분", "reason": "사유", "state": "상태", "prev": "이전", "detail": "내용",
    "kind": "종류", "text": "글", "what": "일", "rev": "판", "code": "코드", "name": "이름", "until": "까지", "why": "까닭",
    "result": "결과", "mode": "방식", "quality": "화질", "gained": "얻음", "eligible_min": "적립 가능 분", "frm": "앞 채널",
    "source": "출처", "status": "상태", "action": "조작", "label": "표시", "day": "날", "total": "합계", "took_sec": "걸린 초",
    "error": "오류", "cleared": "풀림", "active": "켜짐", "mem_before": "메모리 전", "mem_after": "메모리 뒤",
}
WORKER_WHAT_TEXT = {"start": "작업기 시작", "stop": "작업기 멈춤", "config_applied": "설정 반영", "config_rejected": "설정 거절",
                    "hold_on": "쉬기 걸림", "hold_off": "쉬기 풀림"}


def _s(v: Any, limit: int) -> str | None:
    return P.text(v, limit) if isinstance(v, str) else None


def _i(v: Any, lo: int = 0, hi: int = 10**12) -> int | None:
    return P.integer(v, lo, hi)


def _n(v: Any, lo: float = 0, hi: float = 10**9) -> float | None:
    return P.num(v, lo, hi)


def _b(v: Any) -> bool | None:
    return v if P.is_flag(v) else None


def _h(v: Any) -> str | None:
    return v if isinstance(v, str) and P.HEX32.fullmatch(v) else None


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def hhmm(epoch: float | None) -> str:
    return datetime.fromtimestamp(epoch, P.KST).strftime("%H:%M") if epoch is not None else ""


def cookie_result_text(code: Any) -> str:
    return COOKIE_RESULT_TEXT.get(code, P.text(code, 24)) if isinstance(code, str) else ""


def cmd_code_text(code: Any) -> str:
    return CMD_CODE_TEXT.get(code, P.text(code, 24)) if isinstance(code, str) else ""


def hold_error_text(code: Any) -> str:
    return HOLD_ERROR_TEXT.get(code, P.text(code, 24)) if isinstance(code, str) else ""


def config_error_text(code: Any) -> str:
    return reject_text(code) if isinstance(code, str) and code else ""


def accrual_text(state: Any) -> str:
    return ACCRUAL_TEXT.get(state, P.text(state, 24)) if isinstance(state, str) else ""


def status_view(st: dict | None) -> dict | None:
    """status.json에서 화면에 쓰는 값만 골라 형을 보고 자른다(check_status는 일부 필드만 본다)."""
    if not st:
        return None
    info, live = _d(st.get("info")), _d(_d(st.get("info")).get("live"))
    quality, login = _d(info.get("quality")), _d(info.get("login"))
    hour, acc, ses, sb = _d(st.get("hour")), _d(st.get("accrual")), _d(st.get("session")), _d(st.get("sandbox"))
    cfg, busy, cookie, export = _d(st.get("config")), _d(st.get("busy")), _d(st.get("cookie")), _d(st.get("export"))
    uh = busy.get("user_hold")
    uh = _d(uh) if isinstance(uh, dict) else None
    inbox = _d(cookie.get("inbox"))
    mode = _s(quality.get("mode"), 20)
    names = [P.text(n, 40) for n in cookie.get("names", []) if isinstance(n, str)][:4] if isinstance(cookie.get("names"), list) else []
    return {
        "phase": _s(st.get("phase"), 20), "phase_text": PHASE_TEXT.get(st.get("phase"), ""),
        "state": _s(st.get("state"), 24), "detail": _s(st.get("detail"), 200), "since": _s(st.get("since"), 32),
        "current": _h(st.get("current")), "current_name": _s(st.get("current_name"), 80), "watching": _b(st.get("watching")),
        "pin": _h(st.get("pin")),
        "live": {"title": _s(live.get("title"), 100), "viewers": _i(live.get("viewers"), 0, 10**9),
                 "status": _s(live.get("status"), 16)},
        "quality": {"mode": mode, "height": _i(quality.get("height"), 0, 10**5), "test": mode == "144p-rewrite"},
        "ad": info.get("ad") is True,
        "login": {"ok": _b(login.get("ok")), "at": _s(login.get("at"), 32)},
        "today": _i(st.get("today"), 0, 10**9),
        "session_minutes": _n(_d(ses).get("minutes"), 0, 10**7),
        "hour": {"eta": _s(hour.get("eta"), 32), "anchor": _s(hour.get("anchor"), 32), "fail": _i(hour.get("fail"), 0, 10**6),
                 "selector_broken": hour.get("selector_broken") is True},
        "accrual": {"state": _s(acc.get("state"), 24), "state_text": accrual_text(acc.get("state")),
                    "eligible_min": _n(acc.get("eligible_min"))},
        "sandbox": {"requested": _b(sb.get("requested")), "active": _b(sb.get("active")), "detail": _s(sb.get("detail"), 200)},
        "chrome": _s(st.get("chrome"), 64), "memory_mb": _i(st.get("memory_mb"), 0, 10**7), "restarts": _i(st.get("restarts"), 0, 10**9),
        "hold_reason": _s(st.get("hold_reason"), 80),
        "config": {"rev": _i(cfg.get("rev"), 1), "error": _s(cfg.get("error"), 60),
                   "error_text": config_error_text(cfg.get("error"))},
        "busy": {"seen_seq": _i(busy.get("seen_seq"), 0), "recording_n": len(busy.get("recording") or []) if isinstance(busy.get("recording"), list) else 0,
                 "live_hints": _i(busy.get("live_hints"), 0, 64),
                 "user_hold": None if uh is None else {"until_epoch": _i(uh.get("until_epoch"), 0, 10**11),
                                                       "active": _b(uh.get("active")), "released": _b(uh.get("released"))},
                 "hold_error": _s(busy.get("hold_error"), 16)},
        "cookie": {"present": cookie.get("present") is True, "names": names, "saved_at": _s(cookie.get("saved_at"), 32),
                   "expires": _n(cookie.get("expires"), 0, 10**11),
                   "inbox": {"at": _s(inbox.get("at"), 32), "result": _s(inbox.get("result"), 24)}},
        "export": {"paused_reason": _s(export.get("paused_reason"), 24), "backlog_files": _i(export.get("backlog_files"), 0, 10**7)},
        "errors": [P.text(e, 40) for e in st.get("errors", []) if isinstance(e, str)][:8] if isinstance(st.get("errors"), list) else [],
        "login_block": st.get("login_block") is True,
    }


def hello_view(h: dict | None) -> dict | None:
    if not h:
        return None
    return {"worker": _s(h.get("worker"), 32), "core": _s(h.get("core"), 32), "chrome": _s(h.get("chrome"), 64),
            "dev": h.get("dev") is True, "started_at": _s(h.get("started_at"), 32)}


def channels_view(doc: dict | None, cfg_queue: dict, followed: set[str] | None = None) -> dict:
    """channels.json(검사 함수 없음)을 형을 보고 줄이고 설정과 합친다. 수집 그룹에 있는 채널은 팔로우 줄에 다시 넣지 않고,
    팔로우 여부는 확장이 받은 팔로잉(followed)으로 정한다(작업기 씨앗에는 1순위 채널을 넣지 않는다)."""
    doc = doc or {}

    def row(r: Any, group: bool) -> dict | None:
        if not isinstance(r, dict) or not _h(r.get("id")):
            return None
        out = {"id": r["id"], "name": P.text(r.get("name") or "", 80) if isinstance(r.get("name"), str) else "",
               "live": r.get("live") if P.is_flag(r.get("live")) else None, "viewers": _i(r.get("viewers"), 0, 10**9), "rank": _i(r.get("rank"), 0, 10**6),
               "balance": _i(r.get("balance"), 0, 10**12)}
        if group:
            out["following"] = r.get("following") is True
        return out

    def rows(key: str, group: bool, cap: int) -> list[dict]:
        v = doc.get(key)
        return [x for x in (row(r, group) for r in (v[:cap] if isinstance(v, list) else [])) if x]

    group = rows("group", True, 20)
    seen = {r["id"] for r in group}
    for c in cfg_queue.get("channels", []):  # 작업기가 아직 모르는 설정 채널도 보인다
        if c["id"] not in seen:
            group.append({"id": c["id"], "name": c.get("name") or "", "live": None, "viewers": None, "rank": None,
                          "balance": None, "following": False})
    cfg_names = {c["id"]: c.get("name") or "" for c in cfg_queue.get("channels", [])}
    for r in group:
        if not r["name"] and cfg_names.get(r["id"]):
            r["name"] = cfg_names[r["id"]]
        if followed is not None:
            r["following"] = r["id"] in followed
    in_group = {r["id"] for r in group}
    follows = [r for r in rows("follows", False, 5000) if r["id"] not in in_group]
    return {"group": group, "follows": follows, "current": _h(doc.get("current")),
            "pin": cfg_queue.get("pin") or "", "include_followings": bool(cfg_queue.get("include_followings")),
            "truncated": doc.get("truncated") is True, "follow_at": _s(doc.get("follow_at"), 32)}


def summary_of(d: Any) -> str:
    if not isinstance(d, dict):
        return ""
    parts = []
    for k, v in list(d.items())[:6]:
        if v is None or isinstance(v, (dict, list)):
            continue
        if k == "what" and v in WORKER_WHAT_TEXT:
            parts.append(WORKER_WHAT_TEXT[v])
            continue
        label = D_LABELS.get(k, P.text(k, 16))
        value = ("예" if v else "아니요") if isinstance(v, bool) else P.text(v, 120)
        parts.append(f"{label} {value}")
    return " · ".join(parts)[:300]


def event_row(r: dict, names: dict[str, str]) -> dict:
    try:
        d = json.loads(r["d"]) if isinstance(r.get("d"), str) else (r.get("d") or {})
    except ValueError:
        d = {}
    ch = r.get("ch")
    return {"id": r.get("id"), "ts": P.text(r.get("ts"), 32), "type": P.text(r.get("type"), 32),
            "type_text": EVENT_TYPE_TEXT.get(r.get("type"), P.text(r.get("type"), 32)),
            "ch": ch, "ch_name": names.get(ch, "") if ch else "", "amount": r.get("amount"), "balance": r.get("balance"),
            "summary": summary_of(d)}


def channel_label(ch: str, *maps: dict[str, str]) -> str:
    for m in maps:
        name = m.get(ch)
        if isinstance(name, str) and name.strip():
            return P.text(name.strip(), 80)
    return ch[:8]


# ---- 채널 요약(펼친 창) ----
SUMMARY_STATE_TEXT = {
    "unknown": "작업기 소식이 없습니다", "no_login": "녹화기 치지직 로그인이 없습니다", "off": "통나무 모으기 꺼짐",
    "paused": "시청 멈춤", "rest": "쉬는 중", "watching": "모으는 중", "offline": "방송 없음", "inactive": "잠시 쉬는 채널",
    "queued": "대기", "not_candidate": "후보가 아닙니다",
}
OFF_HINT = "채널 수정 창이나 설정 > 시청에서 켤 수 있습니다"
NOT_CANDIDATE_HINT = {"auto_off": "자동 녹화가 꺼진 녹화 채널은 후보가 아닙니다",
                      "follow_off": "팔로우한 채널을 후보에 넣지 않게 해 두었습니다",
                      "none": "녹화 채널(자동 녹화)이나 팔로우한 채널만 후보가 됩니다",
                      "over": f"1순위는 앞 {P.MAX_CHANNELS}개까지입니다"}


def hour_anchor(status: dict | None) -> float | None:
    """1시간 보상 창의 시작(작업기 status.hour.anchor, epoch)."""
    return _epoch_of(_d((status or {}).get("hour")).get("anchor"))


def hour_slots(anchor: float | None, now: float, times: list[str] | None) -> dict:
    """이번 1시간 보상 창의 5분 칸 12개(받은 칸 1)와 지금 칸 번호. 창 시작을 모르면 둘 다 None."""
    if anchor is None or now < anchor:
        return {"slots": None, "slot_now": None}
    slots = [0] * 12
    for ts in times or []:
        e = _epoch_of(ts)
        if e is not None and e >= anchor:
            i = int((e - anchor) // 300)
            if 0 <= i < 12:
                slots[i] = 1
    return {"slots": slots, "slot_now": min(11, int((now - anchor) // 300))}


def _epoch_of(ts: Any) -> float | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=P.KST)).timestamp()


def channel_summary(cid: str, *, now: float, status: dict | None, link: str | None, group: list[dict],
                    follow: list[dict] | None, exclude: set[str], include_followings: bool, recording: set[str],
                    login: bool, rest: bool, paused: bool, today: dict | None, shot_at: float | None,
                    names: dict[str, str], slot_times: list[str] | None = None) -> dict:
    """채널 하나의 통나무 상태(값과 짧은 문구만. 배치는 화면이 정한다)."""
    st = status or {}
    g = next((r for r in group if r.get("id") == cid), None)
    f = next((x for x in (follow or []) if x.get("id") == cid), None)
    cands = [c for c in (st.get("candidates") if isinstance(st.get("candidates"), list) else []) if isinstance(c, dict)]
    cand = next((c for c in cands if c.get("id") == cid), None)
    cur = _h(st.get("current"))
    watching = link == "ok" and cur == cid and st.get("watching") is True
    collect = cid not in exclude
    info, ses, hour, acc = _d(st.get("info")), _d(st.get("session")), _d(st.get("hour")), _d(st.get("accrual"))
    tier = "group" if g is not None else ("follow" if f is not None else None)
    hint = ""
    if link != "ok":
        state = "unknown"
    elif not login:
        state = "no_login"
    elif not collect:
        state, hint = "off", OFF_HINT
    elif watching:
        state = "watching"
    elif paused:
        state = "paused"
    elif rest:
        state = "rest"
    elif cand is not None:
        if cand.get("live") is False:
            state = "offline"
        elif cand.get("inactive") is True:
            state = "inactive"
        else:
            state = "queued"
    else:
        state = "not_candidate"
        if g is not None and not g.get("auto_record"):
            hint = NOT_CANDIDATE_HINT["auto_off"]
        elif g is not None and g.get("over"):
            hint = NOT_CANDIDATE_HINT["over"]
        elif f is not None and not include_followings:
            hint = NOT_CANDIDATE_HINT["follow_off"]
        elif g is None and f is None:
            hint = NOT_CANDIDATE_HINT["none"]
    position = cands.index(cand) + 1 if cand is not None else None
    watch = None
    if watching:
        minutes = _n(ses.get("minutes"), 0, 10**7)
        anchor = _epoch_of(hour.get("anchor"))
        hour_min = None if anchor is None else max(0, min(60, int((now - anchor) // 60)))
        last = _epoch_of((today or {}).get("last_watch"))
        q = _d(info.get("quality"))
        height = _i(q.get("height"), 0, 10**5)
        watch = {"since": P.iso(now - minutes * 60) if minutes is not None else None,
                 "minutes": round(minutes) if minutes is not None else None,
                 "quality": "144p 시험" if q.get("mode") == "144p-rewrite" else (f"{height}p" if height else None),
                 "hour_minutes": hour_min, "hour_eta": _s(hour.get("eta"), 32),
                 "last_watch": P.iso(last) if last else None, "next_watch": P.iso(last + 300) if last else None,
                 "accrual": _s(acc.get("state"), 24), "accrual_text": accrual_text(acc.get("state")),
                 "together": cid in recording, **hour_slots(anchor, now, slot_times)}
    balance = _i(info.get("balance"), 0, 10**12) if watching else None
    if balance is None and cand is not None:
        balance = _i(cand.get("balance"), 0, 10**12)
    cur_name = channel_label(cur, names, {cur: _s(st.get("current_name"), 80) or ""}) if cur else None
    return {
        "id": cid, "name": channel_label(cid, names) if (names.get(cid) or "").strip() else (f or {}).get("name") or "",
        "tier": tier, "collect": collect, "auto_record": g.get("auto_record") if g else None, "recording": cid in recording,
        "state": state, "state_text": SUMMARY_STATE_TEXT[state], "hint": hint,
        "position": position, "candidates_n": len(cands),
        "current": {"id": cur, "name": cur_name} if cur and link == "ok" else None,
        "live": None if cand is None else (cand.get("live") if P.is_flag(cand.get("live")) else None),
        "watch": watch, "balance": balance,
        "today": None if today is None else {k: today.get(k) for k in ("total", "watch", "hour", "claim")},
        "shot": {"at": P.iso(shot_at) if shot_at else None, "kind": ("watching" if watching else "last") if shot_at else None},
    }
