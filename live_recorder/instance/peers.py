"""함께 도는 다른 플랫폼에 대해 이 프로세스가 아는 것.

다운로드와 합치기는 이 모듈만 본다. 허브에 물리지 않은 실행은 `Alone`이고 아무것도 바꾸지 않는다.
녹화 시작·녹화 중·합치기의 여유 공간 판단은 여기를 거치지 않는다(늘 직접 잰 값이다).
"""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Mapping

ANSWER_FRESH = 30.0  # 이 시간 안에 답을 받았으면 허브와 이어진 것으로 본다
YES_HOLD = 60.0  # 허브나 다른 플랫폼이 잠깐 답하지 않아도 "녹화 중"을 이어 본다
UNKNOWN_COUNT = 2  # 플랫폼 수를 받은 적이 없을 때


class Alone:
    """허브가 없다. 값을 그대로 돌려준다."""

    coordinated = False

    def others_recording(self) -> bool:
        return False

    def free_to_start(self, measured: int, floor: int) -> int:
        return measured

    def connections(self, wanted: int) -> int:
        return wanted

    async def announce(self, owner: str, amount: int) -> bool:
        return False

    def hold(self, owner: str, amount: int, *, tell: bool = False) -> None:
        pass

    def drop(self, owner: str) -> None:
        pass

    def reserved(self) -> int:
        return 0


class HubPeers(Alone):
    """상태 보고의 답으로 아는 것과, 이 플랫폼이 앞으로 더 쓰겠다고 알리는 디스크 양.

    announce는 양을 적고 그것을 실은 보고에 답을 받은 뒤에만 참이다. 허브가 보고를 하나씩 처리하므로, 두 플랫폼이
    함께 알려도 나중에 처리된 쪽은 먼저 알린 쪽의 양을 뺀 여유를 받는다.
    """

    coordinated = True

    def __init__(self, sync: Callable[[], Awaitable[bool]], nudge: Callable[[], None], count: int | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._sync, self._nudge, self._clock = sync, nudge, clock
        self.count = count
        self._held: dict[str, int] = {}
        self._answered: float | None = None
        self._yes_at: float | None = None
        self._others_reserved = 0

    def accept(self, reply: Mapping[str, Any]) -> None:
        now = self._clock()
        self._answered = now
        self._others_reserved = reply.get("others_reserved_bytes") or 0
        if reply.get("platform_count") is not None:
            self.count = reply["platform_count"]
        if reply["others_recording"] == "yes":
            self._yes_at = now
        elif reply["others_recording"] == "no":
            self._yes_at = None

    def connected(self) -> bool:
        return self._answered is not None and self._clock() - self._answered <= ANSWER_FRESH

    def others_recording(self) -> bool:
        return self._yes_at is not None and self._clock() - self._yes_at <= YES_HOLD

    def free_to_start(self, measured: int, floor: int) -> int:
        """새로 받기 시작해도 되는지 볼 여유 공간. 받는 중인 작업은 직접 잰 값으로 본다."""
        if self.connected():
            return max(0, measured - self._others_reserved)
        if measured <= floor:
            return measured
        return floor + (measured - floor) // (self.count or UNKNOWN_COUNT)

    def connections(self, wanted: int) -> int:
        return wanted if self.connected() else max(1, wanted // (self.count or UNKNOWN_COUNT))

    async def announce(self, owner: str, amount: int) -> bool:
        if not self.connected():
            return False
        self._held[owner] = amount
        try:
            answered = await self._sync()
        except BaseException:
            self.drop(owner)
            raise
        if not answered:
            self.drop(owner)
        return answered

    def hold(self, owner: str, amount: int, *, tell: bool = False) -> None:
        """알린 양을 고친다. tell이면 다음 주기를 기다리지 않고 알린다."""
        before = self._held.get(owner, 0)
        if amount > 0:
            self._held[owner] = amount
        else:
            self._held.pop(owner, None)
        if tell and amount != before:
            self._nudge()

    def drop(self, owner: str) -> None:
        self.hold(owner, 0, tell=True)

    def reserved(self) -> int:
        return sum(self._held.values())
