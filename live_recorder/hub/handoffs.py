"""허브의 후처리 인계 수신."""

from __future__ import annotations

import contextlib
import logging
import re
import time
from typing import Any, Callable

from ..core import link
from .statelink import StateReceiver
from .store import HubStore

log = logging.getLogger("live_recorder.hub.handoffs")

PRUNE_INTERVAL = 3600.0
_INT64_MAX = 2**63 - 1
_INT64_MIN = -(2**63)
_CANONICAL_UINT = re.compile(r"(?:0|[1-9][0-9]*)\Z")


def _validate(platform: str, data: dict[str, Any]) -> str | None:
    """서명 머리글의 플랫폼 기준으로 인계 본문을 검사한다. 어긋나면 사유 코드를 돌려준다."""
    key = data["key"]
    session = data["session"]
    path = data["path"]
    size = data["size"]
    mtime_ns = data["mtime_ns"]
    kind = data["kind"]

    if not (0 <= session <= _INT64_MAX) or not (0 <= size <= _INT64_MAX) or not (_INT64_MIN <= mtime_ns <= _INT64_MAX):
        return "range"
    if not kind or not kind.strip():
        return "kind"

    parts = key.split(":")
    if len(parts) != 3 or parts[0] != platform:
        return "key_platform"
    if not _CANONICAL_UINT.match(parts[1]) or not _CANONICAL_UINT.match(parts[2]):
        return "key_format"
    if int(parts[1]) != session or int(parts[2]) > _INT64_MAX:
        return "session_mismatch"

    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return "path"
    segments = path.split("/")
    if len(segments) < 2 or segments[0] != platform:
        return "path_platform"
    for seg in segments:
        if not seg or seg.startswith("."):
            return "path_segment"
    return None


class HubHandoffs:
    """플랫폼이 보낸 후처리 인계를 검증·저장하고 답한다."""

    def __init__(
        self,
        store: HubStore,
        receiver: StateReceiver,
        *,
        clock: Callable[[], float] = time.time,
        postproc_enabled: bool = True,
    ) -> None:
        self.store = store
        self.receiver = receiver
        self.clock = clock
        self.postproc_enabled = postproc_enabled
        self._last_prune = 0.0
        self.receiver.endpoint.register(link.HANDOFF.name, self.handle)

    def handle(self, platform: str, data: dict[str, Any]) -> dict[str, Any]:
        key = str(data["key"])
        reason = _validate(platform, data)
        if reason is not None:
            log.warning(
                "후처리 인계를 거부했습니다: %s",
                reason,
                extra={"event": "hub_handoff_rejected", "platform": platform, "reason": reason},
            )
            return {"key": key, "accepted": False}
        now = self.clock()
        _, job = self.store.record_handoff(
            platform=platform,
            key=key,
            session=int(data["session"]),
            path=str(data["path"]),
            size=int(data["size"]),
            mtime_ns=int(data["mtime_ns"]),
            kind=str(data["kind"]),
            now=now,
            skipped=not self.postproc_enabled,
        )
        if now - self._last_prune >= PRUNE_INTERVAL:
            self._last_prune = now
            with contextlib.suppress(Exception):
                self.store.prune_handoffs(now)
        reply: dict[str, Any] = {"key": key, "accepted": True}
        if job:
            reply["job"] = job
        return reply
