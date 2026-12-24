"""스케줄러의 판단(부작용 없는 함수만). 방송 확인·전환 실행은 watcher가 한다.

우선순위:
1. 사용자가 "지금 이 채널 보기"로 고른 채널(pin). 방송 중일 때만. 수집 그룹·팔로우 목록 밖이어도 된다
   (watcher가 pin의 방송 상태를 따로 확인한다). 고정 채널이 켜졌을 때 옮기는 방식은 `pin_switch`를 따른다.
   - immediate: 바로 옮긴다. 떠나기 전 이미 보이는 1시간 보상은 받는다(기본값)
   - instant: 보상도 누르지 않고 바로 옮긴다(보상 누르기는 watcher가 정한다. 판단은 immediate와 같다)
   - preempt: 다른 채널을 보는 중이면 아래 `preempt` 설정을 따른다(보던 방송이 끝나면 고정 채널로 간다)
2. 수집 그룹(설정 `channels`, 위부터).
3. 그 밖의 팔로우 채널(`include_followings`가 켜져 있을 때, 팔로우 목록 순서로 앞 50개).

- 후보(`candidates`)는 2·3순위를 이어 붙이고 겹침을 뺀다. 통나무가 꺼진 채널은 일정 시간 건너뛴다.
- 방송 중인 후보 가운데 순위가 가장 높은 채널을 본다. 지금 보는 채널보다 높은 순위가 켜지면 `preempt`에 따른다.
  - after_claim: 진행 중인 1시간 보상을 받은 직후 넘어간다(기본값)
  - immediate: 바로 넘어간다
  - never: 지금 방송이 끝날 때까지 유지
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


def parse_hours(spec: str) -> tuple[int, int]:
    a, b = spec.split("-")
    return int(a[:2]) * 60 + int(a[3:]), int(b[:2]) * 60 + int(b[3:])


def in_active_hours(now: datetime, spec: str) -> bool:
    """'HH:MM-HH:MM'(끝은 포함하지 않음). 시작=끝이거나 00:00-24:00이면 하루 종일. 자정을 넘는 범위를 받는다."""
    start, end = parse_hours(spec)
    if start == end or (start == 0 and end == 1440):
        return True
    m = now.hour * 60 + now.minute
    if start < end:
        return start <= m < end
    return m >= start or m < end


def candidates(channels: list[dict], followings: list[str], inactive_until: dict[str, float],
               now_ts: float) -> list[str]:
    order, seen = [], set()
    for cid in [c["id"] for c in channels] + list(followings):
        if cid in seen:
            continue
        seen.add(cid)
        if inactive_until.get(cid, 0) > now_ts:
            continue
        order.append(cid)
    return order


@dataclass
class Decision:
    target: str | None       # 볼 채널(None이면 볼 방송 없음)
    reason: str              # start | stay | ended | preempt | pending | pinned | none | removed(target None일 수 있음)
    better: str | None = None  # after_claim으로 기다리는 더 높은 순위 채널


def choose(order: list[str], live: dict[str, str | None], current: str | None, preempt: str,
           pin: str | None = None, claimed: bool = False, pin_switch: str = "immediate") -> Decision:
    """live: 채널 → 'OPEN' | 'CLOSE' | None(확인 실패). 확인 실패한 채널은 방송 중이 아닌 것으로 본다.
    다만 지금 보는 채널의 확인 실패는 끝난 것으로 보지 않는다(한 번 실패로 전환하지 않게).
    claimed: 방금 1시간 보상을 받았다(after_claim 전환 시점)."""
    on = [c for c in order if live.get(c) == "OPEN"]
    cur_on = current is not None and (live.get(current) == "OPEN" or (current in live and live[current] is None))
    if pin and live.get(pin) == "OPEN":
        if pin == current:
            return Decision(pin, "stay")
        if pin_switch == "preempt" and cur_on and current in order:
            # 고정 채널도 옮기기 설정을 따른다(보던 채널이 목록에서 빠졌으면 기다리지 않는다)
            if preempt == "immediate":
                return Decision(pin, "pinned")
            if preempt == "after_claim":
                return Decision(pin, "pinned") if claimed else Decision(current, "pending", better=pin)
            return Decision(current, "stay", better=pin)
        return Decision(pin, "pinned")
    if pin and pin == current and cur_on:  # 고정 채널을 보는 중에 확인만 한 번 실패했다(목록 밖이어도 옮기지 않음)
        return Decision(pin, "stay")
    if current is not None and not cur_on:
        return Decision(on[0], "ended") if on else Decision(None, "none")
    if current is None:
        return Decision(on[0], "start") if on else Decision(None, "none")
    if current not in order:  # 목록에서 빠졌거나 통나무가 꺼진 채널(방송은 계속될 수 있으니 '방송 종료'로 보지 않는다)
        return Decision(on[0] if on else None, "removed")
    best = on[0] if on else current
    if best == current or order.index(best) > order.index(current):
        return Decision(current, "stay")
    if preempt == "immediate":
        return Decision(best, "preempt")
    if preempt == "after_claim":
        return Decision(best, "preempt") if claimed else Decision(current, "pending", better=best)
    return Decision(current, "stay", better=best)
