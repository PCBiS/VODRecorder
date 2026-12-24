"""적립 정지 감지(부작용 없는 상태기). 같은 계정의 동시 시청 대비.

같은 계정이 다른 곳(다른 기기, 홈 미리보기, 다른 세션)에서 보면 이쪽 5분 적립이 멈출 수 있다. 시청기는 재생이
정상이어도 통나무가 쌓이지 않는 것을 알아야 한다.

- '적격 시간'만 센다: 재생이 진행 중(verdict ok), 광고 아님, 음소거 아님, 이번 log-power 조회 성공, 상태 WATCHING,
  복구 중 아님. 광고·복구·재시작·조회 실패 시간은 세지 않는다.
- 적립(watch 증가)이 보이면 적격 시간을 0으로 돌린다. 1시간 보상만 들어온 것은 적립으로 보지 않는다.
- 정상 5분 적립 간격은 실측 4.5~5.5분, 가장 긴 정상 간격은 재시작 뒤 광고 129초가 낀 7.3분이었다(이 경우는
  재시작이 기준을 다시 잡는다). 그래서 적격 12분(창 두 개를 놓침)에 의심, 16분(세 개)에 정지로 본다.
- 조회 실패가 2분을 넘게 이어지면 '모름'으로 두고 세지 않는다.
- 회차(episode): 의심이 시작되면 열리고 적립이 보여야 닫힌다. 같은 채널의 새로고침·재시작(`rebase`)이나 '모름'을
  거쳐도 닫히지 않는다. 그래서 정지 알림은 회차마다 한 번(2시간 넘게 이어지면 한 번 더), 회차가 닫힐 때 복구를 한 번
  알린다. 채널을 바꾸거나 시청을 그만두면(`reset`) 회차를 버린다.
"""

from __future__ import annotations

from dataclasses import dataclass

SUSPECT_SEC = 720
STALLED_SEC = 960
UNKNOWN_SEC = 120
RENOTIFY_SEC = 7200


@dataclass
class Accrual:
    suspect_sec: float = SUSPECT_SEC
    stalled_sec: float = STALLED_SEC
    state: str = "unknown"          # unknown | ok | suspect | stalled
    eligible: float = 0.0           # 마지막 적립 뒤 적격 시간(초)
    fail_sec: float = 0.0           # 이어진 조회 실패 시간
    episode_start: float | None = None   # 회차가 열린 때(호출자 시계, 적격 시간을 거슬러 잡음)
    suspect_logged: bool = False    # 이 회차에 의심을 이미 알렸는가(사건 중복 방지)
    stalled_logged: bool = False    # 이 회차에 정지를 이미 알렸는가
    notified_at: float | None = None
    last_episode_min: int | None = None  # 방금 닫힌 회차의 길이(분)
    last_episode_notified: bool = False  # 방금 닫힌 회차에 정지를 알렸는가(복구 알림을 보낼지)

    def reset(self) -> None:
        """채널을 바꾸거나 시청을 그만둘 때. 회차도 버린다."""
        self.rebase()
        self.state = "unknown"
        self.episode_start = None
        self.suspect_logged = self.stalled_logged = False
        self.notified_at = None

    def rebase(self) -> None:
        """같은 채널의 새로고침·Chrome 재시작 뒤. 적격 시간만 다시 센다(회차와 알림 래치는 그대로)."""
        self.eligible = 0.0
        self.fail_sec = 0.0

    @property
    def in_episode(self) -> bool:
        return self.episode_start is not None

    def tick(self, now: float, dt: float, eligible: bool, poll_ok: bool, gained: bool) -> str | None:
        """한 번의 조회 결과를 넣는다. 알릴 일이 생기면 그 이름을 돌려준다:
        ok(처음 정상 판단) · suspect · stalled · recovered · unknown. 같은 회차 안의 되풀이는 돌려주지 않는다."""
        dt = max(0.0, min(dt, 300.0))  # 한 번에 5분 넘게 세지 않는다(잠든 루프·긴 광고 대기)
        prev = self.state
        if gained:
            self.eligible = 0.0
            self.fail_sec = 0.0
            self.state = "ok"
            if self.in_episode:
                self.last_episode_min = round((now - self.episode_start) / 60)
                self.last_episode_notified = self.notified_at is not None
                self.notified_at = None
                self.episode_start = None
                self.suspect_logged = self.stalled_logged = False
                return "recovered"
            return "ok" if prev != "ok" else None
        if not poll_ok:
            self.fail_sec += dt
            if self.fail_sec >= UNKNOWN_SEC and prev != "unknown":
                self.state = "unknown"
                return "unknown"
            return None
        self.fail_sec = 0.0
        if eligible:
            self.eligible += dt
        if self.eligible >= self.stalled_sec:
            self.state = "stalled"
        elif self.eligible >= self.suspect_sec:
            self.state = "suspect"
        elif self.in_episode:
            self.state = "stalled" if self.stalled_logged else "suspect"  # 기준만 다시 잡은 회차는 그대로 둔다
        elif prev == "unknown" and self.eligible > 0:
            self.state = "ok"
        if self.state in ("suspect", "stalled") and self.episode_start is None:
            self.episode_start = now - self.eligible
        if self.state == "stalled" and not self.stalled_logged:
            self.stalled_logged = self.suspect_logged = True
            return "stalled"
        if self.state == "suspect" and not self.suspect_logged:
            self.suspect_logged = True
            return "suspect"
        if self.state == "ok" and prev == "unknown":
            return "ok"
        return None

    def should_notify(self, now: float) -> bool:
        """매 조회마다 불러도 된다. 정지 회차마다 한 번, 2시간 넘게 이어지면 한 번 더."""
        if not self.stalled_logged or self.state != "stalled":  # '모름' 동안은 미룬다
            return False
        if self.notified_at is None or now - self.notified_at >= RENOTIFY_SEC:
            self.notified_at = now
            return True
        return False

    def episode_minutes(self, now: float) -> int:
        return round((now - self.episode_start) / 60) if self.episode_start is not None else 0

    def public(self, now: float | None = None) -> dict:
        return {"state": self.state, "eligible_min": round(self.eligible / 60, 1), "episode": self.in_episode,
                "episode_min": self.episode_minutes(now) if now is not None and self.in_episode else None,
                "suspect_min": round(self.suspect_sec / 60), "stalled_min": round(self.stalled_sec / 60)}
