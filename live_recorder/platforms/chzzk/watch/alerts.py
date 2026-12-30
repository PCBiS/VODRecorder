"""시청 알림. 중심부 ctx.notify로 보낸다.

- 사건 notify 줄은 새로 저장된 것만, 사건 시각이 30분 안인 것만 보낸다. 모르는 kind는 other로 본다.
- 같은 kind는 30분(1800초) 안에 다시 보내지 않는다(중심부 억제 장치에 key=kind로 맡긴다).
- 묶지 않는 kind(다른 기기, 시험, 응답 돌아옴, 일일 요약)는 kind마다 10분 5건·1시간 20건까지만 보낸다.
- test는 작업기가 개발판(hello.dev)일 때만 보낸다.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any, Callable

KINDS = ("login", "recover_failed", "hour", "hour_expired", "hour_vanished", "selector_broken", "accrual",
         "accrual_ok", "hour_elsewhere", "test", "other")
TITLES = {
    "login": "시청: 치지직 로그인 갱신 필요", "selector_broken": "시청: 버튼을 찾지 못함", "recover_failed": "시청: 복구 실패",
    "other": "시청 알림", "hour": "시청: 1시간 보상", "hour_expired": "시청: 보상 만료·사라짐",
    "hour_vanished": "시청: 보상 만료·사라짐", "hour_elsewhere": "시청: 다른 기기에서 받으세요", "accrual": "시청: 적립 정지",
    "accrual_ok": "시청: 적립 재개", "test": "시청: 시험 알림", "worker_stale": "시청: 작업기 응답 없음",
    "worker_back": "시청: 작업기 응답 돌아옴", "daily": "시청: 일일 요약",
}
NO_GROUP = ("hour_elsewhere", "test", "worker_back", "daily")  # 묶지 않는 kind(대신 kind별 상한)
GROUP_SEC = 1800
STALE_SEC = 1800  # 사건 시각이 이보다 오래되면 보내지 않는다
KIND_RATE = ((600, 5), (3600, 20))
CORE_HEAD = "[chzzk-log-ssalmuk]"  # 다리가 떼지만 남았으면 한 번 더 뗀다
TEXT_MAX = 900
DAILY_LIMIT = 3400
CHANNELS_SHOWN = 20
MORE_NOTE = "…(나머지는 시청 탭 일일 요약에서 보실 수 있습니다)"
# 시청기는 녹화기 치지직 로그인을 그대로 쓴다
LOGIN_NOTE = ("녹화기와 같은 치지직 로그인이라 성인 방송 녹화에도 영향이 있습니다. "
              "쿠키 탭에서 치지직 쿠키를 새로 넣어 주십시오")


def _epoch(ts: Any) -> float | None:
    from ssalmuk_worker import protocol as P

    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=P.KST)
    return dt.timestamp()


class Alerts:
    def __init__(self, notify: Callable[..., str] | None, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic) -> None:
        self.notify = notify
        self.clock, self.mono = clock, mono
        self.counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.counts_lock = threading.Lock()  # 1초 루프가 세고 API 스레드의 스냅숏이 public()으로 읽는다
        self.sent: dict[str, deque] = defaultdict(lambda: deque(maxlen=KIND_RATE[-1][1]))
        self._sent_lock = threading.Lock()
        self._sent_seq = 0

    def _count(self, kind: str, result: str) -> str:
        with self.counts_lock:
            self.counts[kind][result] += 1
        return result

    def _rate_ok(self, kind: str) -> bool:
        now = self.mono()
        with self._sent_lock:
            q = self.sent[kind]
            while q and now - q[0][0] > KIND_RATE[-1][0]:
                q.popleft()
            return all(sum(1 for t, _ in q if now - t <= window) < n for window, n in KIND_RATE)

    def send(self, kind: str, body: str) -> str:
        title = TITLES.get(kind, TITLES["other"])
        if kind in NO_GROUP:
            if not self._rate_ok(kind):
                return self._count(kind, "limited")
        if self.notify is None:
            return self._count(kind, "off")
        slot: list[Any] = [None, False]  # [등록한 (시각, 순번) 항목, 이미 되돌림 여부]

        def on_result(outcome: str) -> None:
            if outcome == "sent":
                return
            with self._sent_lock:
                slot[1] = True
                entry = slot[0]
                if entry is not None:
                    q = self.sent[kind]
                    try:
                        q.remove(entry)
                    except ValueError:
                        pass
                    slot[0] = None

        try:
            kwargs: dict[str, Any] = {"key": kind, "dedupe_seconds": 0 if kind in NO_GROUP else GROUP_SEC}
            if kind in NO_GROUP:
                kwargs["on_result"] = on_result
            result = self.notify(title, body, **kwargs)
        except Exception:  # noqa: BLE001 - 알림 때문에 받기가 멈추지 않게
            result = "error"
        if kind in NO_GROUP and result == "queued":
            with self._sent_lock:
                if not slot[1]:
                    self._sent_seq += 1
                    entry = (self.mono(), self._sent_seq)
                    slot[0] = entry
                    self.sent[kind].append(entry)
        return self._count(kind, str(result))

    def from_event(self, row: dict, dev: bool) -> tuple[str, str] | None:
        """새로 저장된 사건 줄 → (kind, 본문) 또는 None(보내지 않음. 까닭은 센다)."""
        from ssalmuk_worker import protocol as P

        if row.get("type") != "notify":
            return None
        d = row.get("d") if isinstance(row.get("d"), dict) else {}
        kind = d.get("kind") if d.get("kind") in KINDS else "other"
        t = _epoch(row.get("ts"))
        if t is None or self.clock() - t > STALE_SEC:
            self._count(kind, "stale_skip")
            return None
        if kind == "test" and not dev:
            self._count(kind, "dev_only")
            return None
        body = P.text(d.get("text"), TEXT_MAX, newlines=True).strip()
        if body.startswith(CORE_HEAD):
            body = body[len(CORE_HEAD):].strip()
        if kind == "login":
            body = f"{body}\n{LOGIN_NOTE}" if body else LOGIN_NOTE
        return kind, body

    def public(self) -> dict[str, dict[str, int]]:
        with self.counts_lock:
            return {k: dict(v) for k, v in self.counts.items()}


def yesterday(now: float) -> str:
    from ssalmuk_worker import protocol as P

    return (datetime.fromtimestamp(now, P.KST) - timedelta(days=1)).strftime("%Y-%m-%d")


def daily_text(day: str, text: str, watched: list[str], names: list[dict[str, str]], limit: int | None = None) -> str:
    """작업기 글의 시청 핵심 머리를 바꾸고 "그날 시청한 채널" 줄을 붙인다. limit이면 채널 줄을 줄여 맞춘다."""
    from .present import channel_label

    lines = (text or "").split("\n")
    if lines and lines[0].strip() == f"{CORE_HEAD} {day} 요약":
        lines[0] = f"{day} 요약"
    body = "\n".join(lines).rstrip()
    labels = [channel_label(ch, *names) for ch in watched]

    def line(shown: list[str], more: int, cut: bool) -> str:
        if not shown and not more:
            return "그날 시청한 채널: 없음"
        if not shown:
            return f"그날 시청한 채널: {more}개" + (MORE_NOTE if cut else "")
        out = "그날 시청한 채널: " + ", ".join(shown)
        if more:
            out += f" 외 {more}개"
        return out + (MORE_NOTE if cut else "")

    shown = labels[:CHANNELS_SHOWN]
    more = len(labels) - len(shown)
    result = f"{body}\n{line(shown, more, False)}" if body else line(shown, more, False)
    if limit is None or len(result) <= limit:
        return result
    while shown:
        shown = shown[:-1]
        more += 1
        result = f"{body}\n{line(shown, more, True)}" if body else line(shown, more, True)
        if len(result) <= limit:
            return result
    return result
