"""같은 까닭의 로그를 정한 간격에 한 줄로 줄인다.

서명 없이도 닿는 경로의 거부 로그에 쓴다: 틀린 요청을 쏟아 로그를 채우지 못하게 한다.
까닭은 정해진 몇 가지만 넣는다(받은 값을 열쇠로 쓰면 표가 끝없이 커진다).
"""

from __future__ import annotations

import threading
import time
from typing import Callable


class Throttle:
    def __init__(self, interval: float = 60.0, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.interval, self._monotonic = interval, monotonic
        self._seen: dict[str, tuple[float, int]] = {}  # 까닭 → (마지막으로 적은 때, 그 뒤 적지 않은 수)
        self._lock = threading.Lock()

    def take(self, reason: str) -> int | None:
        """지금 적어도 되면 그사이 적지 않은 수를, 아직이면 None을 돌려준다."""
        now = self._monotonic()
        with self._lock:
            last, skipped = self._seen.get(reason, (float("-inf"), 0))
            if now - last < self.interval:
                self._seen[reason] = (last, skipped + 1)
                return None
            self._seen[reason] = (now, 0)
            return skipped
