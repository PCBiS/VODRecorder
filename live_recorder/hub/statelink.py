"""허브가 상태 보고를 받아 희망 선택을 답한다."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import threading
import time
import unicodedata
from typing import Any, Callable, Mapping, Sequence

from ..core import link
from ..core.link_http import MAX_BODY as MAX_BODY, LinkClient, LinkEndpoint, Refused as Refused
from .peers import Peer
from .store import HubStore, HubStoreError, Selection

log = logging.getLogger("live_recorder.hub.statelink")

STATE_PATH = link.STATE_PATH
FEATURES: tuple[str, ...] = ("state", link.FORWARD)  # 허브가 내놓는 기능. 넘기기는 상대도 내놓을 때만 쓴다
RESERVE_KEPT = 180.0                    # 보고가 끊긴 플랫폼이 알린 디스크 양을 이만큼 더 센다
STALE_AFTER = 30.0                      # 이 시간 동안 보고가 없으면 "응답 없음"으로 본다
_NAME_FORBIDDEN = ("Cc", "Cf", "Cs", "Zl", "Zp")   # 제어·서식 문자, 짝 없는 대리 부호, 줄 바꿈 문자


def _display_name(value: str | None) -> str | None:
    """보고의 표시 이름을 검사한다(글인지와 40자 상한은 접점 형식이 본다). 틀리면 이름만 버린다."""
    if value is None or not value.strip():
        return None
    if any(unicodedata.category(char) in _NAME_FORBIDDEN for char in value):
        return None
    return value


@dataclass(frozen=True)
class Snapshot:
    """플랫폼 하나의 마지막 보고(메모리에만 둔다)."""

    generation: str
    seq: int
    received: float          # 받은 시각(단조 시계)
    version_ok: bool         # 접점 판이 허브와 같은가
    features: tuple[str, ...]
    report: dict[str, Any]


@dataclass(frozen=True)
class PlatformAccess:
    chosen: Selection
    shot: Snapshot | None
    state: str
    open: bool


class StateReceiver:
    def __init__(self, peers: Mapping[str, Peer], store: HubStore, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, record_root: Path | None = None,
                 telegram_ready: Callable[[], bool] | None = None) -> None:
        self.record_root = record_root
        self.peers = dict(peers)
        self.store = store
        self.clock, self.monotonic = clock, monotonic
        self.telegram_ready = telegram_ready
        self.extra_features: list[str] = []
        self.endpoint = LinkEndpoint(link.PLATFORM_TO_HUB, {p: peer.secret for p, peer in peers.items()}, clock=clock)
        self._clients = {p: LinkClient(p, peer.secret, peer.scheme, peer.host, peer.port, link.HUB_TO_PLATFORM)
                         for p, peer in peers.items()}
        self.endpoint.register(link.STATE_REPORT.name, self._state)
        self._report_locks = {p: threading.Lock() for p in peers}
        self._lock = threading.Lock()
        self._snapshots: dict[str, Snapshot] = {}

    def snapshot(self, platform: str) -> Snapshot | None:
        with self._lock:
            return self._snapshots.get(platform)

    def platform_open(self, platform: str) -> PlatformAccess:
        """선택을 읽는 시점의 보고로 화면과 자료를 열지 정한다. DB를 읽으므로 작업 스레드에서 부른다."""
        # _observe와 같은 순서로 잠근다. 선택을 읽는 사이 보고가 바뀌지 않고 다른 플랫폼의 보고는 막지 않는다.
        with self._report_locks[platform]:
            shot = self.snapshot(platform)
            chosen = self.store.selection(platform)
            if shot is None:
                state = "waiting"
            elif self.monotonic() - shot.received > STALE_AFTER:
                state = "lost"
            elif not shot.version_ok:
                state = "version"
            else:
                state = "ok"
            opened = chosen.selected or (state == "ok" and shot is not None and bool(shot.report["selected"]))
            return PlatformAccess(chosen, shot, state, opened)

    def responding(self, platform: str) -> bool:
        shot = self.snapshot(platform)
        return shot is not None and self.monotonic() - shot.received <= STALE_AFTER

    def send(self, platform: str, path: str, data: dict[str, Any]) -> dict[str, Any]:
        """최근 보고가 확인된 플랫폼에만 보낸다. 동기 HTTP 호출 중에는 상태 잠금을 잡지 않는다."""
        route = link.ROUTES.get(path)
        if route is None or route.direction != link.HUB_TO_PLATFORM:
            raise link.LinkError("path")
        if platform not in self._clients:
            raise link.LinkError("platform")
        shot = self.snapshot(platform)
        if shot is None:
            raise link.LinkError("not_reported", unsent=True)
        if self.monotonic() - shot.received > STALE_AFTER:
            raise link.LinkError("stale", unsent=True)
        if not shot.version_ok:
            raise link.LinkError("link_version", unsent=True)
        if route.feature not in shot.features:
            raise link.LinkError("unsupported", unsent=True)
        return self._clients[platform].send(path, data)

    def handle(self, header_values: Callable[[str], Sequence[str]], body: bytes) -> tuple[bytes, dict[str, str]]:
        return self.endpoint.handle(STATE_PATH, header_values, body)

    def _state(self, platform: str, report: dict[str, Any]) -> dict[str, Any]:
        version = report["link_version"]
        if link.boot_start(report["generation"]) is None:
            raise Refused(400, "format")
        try:
            features: tuple[str, ...] = link.check_peer(version, report["features"])
            version_ok = True
        except link.LinkError:
            features, version_ok = (), False
        try:
            chosen, others = self._observe(platform, report, version_ok, features)
        except HubStoreError:
            raise Refused(400, "range") from None
        advertised = list(dict.fromkeys((*FEATURES, *self.extra_features, *self.endpoint.features)))
        reserved = self._others_reserved(platform, others)
        free = self._disk_free(platform)
        hub_settings = self.store.settings()
        tg_ok = False
        if hub_settings["notify_enabled"] and self.telegram_ready is not None:
            try:
                tg_ok = bool(self.telegram_ready())
            except Exception:  # noqa: BLE001 - 깨진 비밀 파일이 상태 보고와 플랫폼 제어를 멈추지 않게 한다
                tg_ok = False
        notify_usable = bool(hub_settings["notify_enabled"]) and tg_ok
        return link.STATE_REPLY.build(
            link_version=link.LINK_VERSION, features=advertised, selected=chosen.selected,
            selection=chosen.number, others_recording=self._others_recording(platform),
            others_reserved_bytes=reserved, platform_count=len(self.peers),
            disk_ok=free is None or free > reserved, disk_free_bytes=free,
            notify_enabled=notify_usable,
            dotdir_quarantine_enabled=bool(hub_settings["dotdir_quarantine_enabled"]),
            fm_enabled=bool(hub_settings["fm_enabled"]),
            fm_roots=list(hub_settings["fm_roots"]),
            fm_readonly=bool(hub_settings["fm_readonly"]),
            fm_show_hidden=bool(hub_settings["fm_show_hidden"]),
            fm_trash=bool(hub_settings["fm_trash"]),
            fm_zip_max_gib=int(hub_settings["fm_zip_max_gib"]),
        )

    # ---- 다른 플랫폼 ----
    def _others_recording(self, platform: str) -> str:
        """다른 플랫폼이 녹화하거나 마무리하는가. 하나라도 그러면 yes, 모르는 곳이 있으면 unknown이다."""
        unknown = False
        for other in self.peers:
            if other == platform:
                continue
            shot = self.snapshot(other)
            if shot is not None and self.responding(other):
                count = shot.report.get("activity_count") if shot.version_ok else None
                if count:
                    return "yes"
                unknown |= count is None
            else:
                unknown |= self._may_be_busy(other)
        return "unknown" if unknown else "no"

    def _may_be_busy(self, platform: str) -> bool:
        """응답이 없는 플랫폼. 켠 적이 없거나, 마지막 보고에서 꺼진 것과 남은 일이 없는 것을 확인했으면 녹화하지 않는다고 본다."""
        if self.store.selection(platform).selected:
            return True
        busy = self.store.busy(platform)
        return busy if busy is not None else self.store.opt_in(platform) is not None

    def activity(self) -> dict[str, Any]:
        """모든 플랫폼의 녹화와 마무리 수, 알 수 없는 플랫폼의 이름. 후처리는 모르는 곳이 있으면 멈춘다."""
        work = {platform: self._work(platform) for platform in sorted(self.peers)}
        known = [counts for counts in work.values() if counts is not None]
        return {"recording": sum(r for r, _ in known), "finalizing": sum(f for _, f in known),
                "unknown": [platform for platform, counts in work.items() if counts is None]}

    def recording_states(self) -> dict[str, str]:
        """플랫폼마다 녹화나 마무리를 하는가(yes·no·unknown). 가진 보고만 읽고 플랫폼에 묻지 않는다."""
        work = {platform: self._work(platform) for platform in sorted(self.peers)}
        return {platform: "unknown" if counts is None else "yes" if any(counts) else "no" for platform, counts in work.items()}

    def _work(self, platform: str) -> tuple[int, int] | None:
        """그 플랫폼의 녹화 수와 마무리 수. 알 수 없으면 None이다."""
        shot = self.snapshot(platform)
        if shot is not None and self.responding(platform):
            count = shot.report.get("activity_count") if shot.version_ok else None
            if count is None:
                return None
            left = min(shot.report["unfinished"], count)
            return count - left, left
        try:
            return None if self._may_be_busy(platform) else (0, 0)
        except HubStoreError:
            return None

    def _device(self, platform: str) -> int | None:
        try:
            return os.stat(self.record_root / platform).st_dev if self.record_root is not None else None
        except OSError:
            return None

    def _others_reserved(self, platform: str, others: Mapping[str, int]) -> int:
        """같은 저장소에 다른 플랫폼이 더 쓰겠다고 알린 양의 합. 어느 저장소인지 잴 수 없으면 같은 곳으로 본다."""
        if not others:
            return 0
        own = self._device(platform)
        total = 0
        for other, amount in others.items():
            device = self._device(other)
            if own is None or device is None or device == own:
                total += amount
        return total

    def _disk_free(self, platform: str) -> int | None:
        if self.record_root is None:
            return None
        for folder in (self.record_root / platform, self.record_root):
            try:
                return shutil.disk_usage(folder).free
            except OSError:
                continue
        return None

    def _reservations(self, platform: str) -> dict[str, int]:
        """`_lock`을 쥔 채 부른다. 자기 보고를 적는 것과 한 번에 읽어야 함께 알린 둘 가운데 뒤의 것이 앞의 것을 본다."""
        now = self.monotonic()
        return {other: amount for other, shot in self._snapshots.items()
                if other != platform and now - shot.received <= RESERVE_KEPT
                and (amount := shot.report.get("reserved_bytes") or 0) > 0}

    def _observe(self, platform: str, report: dict[str, Any], version_ok: bool,
                 features: tuple[str, ...]) -> tuple[Selection, dict[str, int]]:
        """순서 판정부터 DB 반영과 활동 시각 갱신까지 한 번에 한다. 늦은 보고에도 희망 상태만 답한다."""
        generation, seq = report["generation"], report["seq"]
        start = link.boot_start(generation)
        assert start is not None
        # DB를 기다리는 동안에도 이벤트 루프의 조회는 마지막으로 채택한 보고를 읽는다.
        with self._report_locks[platform]:
            now = self.monotonic()
            last = self.snapshot(platform)
            restarted = last is not None and generation != last.generation
            if last is not None:
                if not restarted and seq <= last.seq:
                    return self._late(platform)
                last_start = link.boot_start(last.generation)
                assert last_start is not None
                if restarted and start <= last_start and now - last.received <= STALE_AFTER:
                    return self._late(platform)
            if version_ok and "state" in features:
                chosen = self.store.observe(platform, applied_number=report["applied_selection"],
                                            applied_selected=report.get("applied_selected"), opt_in=report.get("opt_in"),
                                            busy=report.get("activity_count") != 0 or report["selected"],
                                            name=_display_name(report.get("name")))
            else:
                chosen = self.store.selection(platform)
            if restarted:
                log.info("플랫폼 인스턴스가 다시 떴습니다: %s", platform,
                         extra={"event": "hub_platform_restarted", "platform": platform})
            current = Snapshot(generation, seq, now, version_ok, features, report)
            with self._lock:
                self._snapshots[platform] = current
                return chosen, self._reservations(platform)

    def _late(self, platform: str) -> tuple[Selection, dict[str, int]]:
        chosen = self.store.selection(platform)
        with self._lock:
            return chosen, self._reservations(platform)
