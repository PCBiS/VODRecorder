"""허브의 점 폴더 정리.

녹화 루트 바로 아래의 점 이름만 본다. 일반 폴더에는 이름이 무엇이든 들어가지 않고 링크는 따라가지 않는다.
목록의 플랫폼 모두가 이번 기동 뒤에 온전한 보고를 보내고 있을 때만 격리와 기한 삭제를 한다. 하나라도 아직 보고하지
않았거나, 보고가 끊겼거나, 접점 판이 다르거나, 점 폴더 목록이 불완전하면 아무것도 옮기거나 지우지 않는다.
격리·기한·기록의 형식은 플랫폼의 주기 점검과 같은 코드(`core.dotdirs`)다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable, Iterable

from ..core import dotdirs
from .statelink import STALE_AFTER, StateReceiver
from .store import HubStore

log = logging.getLogger("live_recorder.hub.dotdirs")

INTERVAL = 3600.0     # 한 회차를 마친 뒤 다음 회차까지
RETRY = 60.0          # 보고를 기다리느라 미룬 회차를 다시 해 보기까지
FIRST_DELAY = 60.0    # 뜬 뒤 첫 회차까지(플랫폼의 첫 보고를 기다린다)

Hold = tuple[str, str]   # (미루는 까닭, 플랫폼)


class HubDotDirs:
    def __init__(self, record_root: Path, store: HubStore, receiver: StateReceiver, *,
                 keep: Iterable[Path] = (), quarantine_max_age: float = dotdirs.DEFAULT_QUARANTINE_AGE_SECONDS,
                 clock: Callable[[], float] = time.time, interval: float | None = None, retry: float | None = None,
                 first_delay: float | None = None) -> None:
        self.record_root = record_root
        self.store = store
        self.receiver = receiver
        self.keep = tuple(keep)   # 허브의 자료·로그 폴더. 녹화 루트의 점 폴더 안에 두었어도 옮기지 않는다
        self.clock = clock
        self.keeper = dotdirs.DotDirKeeper(quarantine_max_age=quarantine_max_age, clock=clock)
        self.interval = INTERVAL if interval is None else interval
        self.retry = RETRY if retry is None else retry
        self.first_delay = FIRST_DELAY if first_delay is None else first_delay
        self.held: Hold | None = None   # 마지막 회차를 미루거나 멈춘 까닭
        self._logged: Hold | None = None
        self._stopping = threading.Event()
        self._task: asyncio.Task[None] | None = None
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    # ---- 해도 되는가 ----
    def _view(self) -> tuple[Hold | None, tuple[str, ...]]:
        """(미루는 까닭, 보존 목록). 판단과 목록을 같은 보고들에서 한 번에 읽는다."""
        names = list(dotdirs.FIXED_DOT_DIRS)
        if self._stopping.is_set():
            return ("stopping", ""), tuple(names)
        platforms = sorted(self.receiver.peers)
        if not platforms:
            return ("no_platforms", ""), tuple(names)
        now = self.receiver.monotonic()
        for platform in platforms:
            shot = self.receiver.snapshot(platform)   # 허브가 뜬 뒤에 받은 것만 있다(메모리에만 둔다)
            if shot is None:
                return ("not_reported", platform), tuple(names)
            if now - shot.received > STALE_AFTER:
                return ("lost", platform), tuple(names)
            if not shot.version_ok:
                return ("link_version", platform), tuple(names)
            if shot.report.get("dot_dirs_complete") is not True:
                return ("dot_dirs_incomplete", platform), tuple(names)
            for name in shot.report["dot_dirs"]:
                if name not in names:
                    names.append(name)
        return None, tuple(names)

    def hold(self) -> Hold | None:
        return self._view()[0]

    def allowlist(self) -> tuple[str, ...]:
        """고정 보존 목록과 플랫폼들이 지금 알리고 있는 이름."""
        return self._view()[1]

    def _note(self, hold: Hold | None) -> None:
        self.held = hold
        if hold is not None and hold != self._logged and hold[0] != "stopping":
            log.info("점 폴더 정리를 미룹니다: %s %s", hold[0], hold[1],
                     extra={"event": "hub_dotdir_held", "reason": hold[0], "platform": hold[1]})
        self._logged = hold

    def _kept_identities(self) -> set[tuple[int, int]]:
        """지킬 폴더와 그 조상들. 적힌 경로와 링크를 푼 경로를 모두 따라 올라가 링크로 둔 폴더도 잡는다."""
        found: set[tuple[int, int]] = set()
        for folder in self.keep:
            for start in (Path(os.path.abspath(folder)), Path(os.path.realpath(folder))):
                for path in (start, *start.parents):
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    found.add((st.st_dev, st.st_ino))
        return found

    # ---- 한 회차 ----
    def run_once(self) -> dict[str, int]:
        result = {"quarantined": 0, "purged": 0}
        if not self.store.settings()["dotdir_quarantine_enabled"]:
            self._note(None)
            return result
        hold = self.hold()
        self._note(hold)
        if hold is not None:
            return result
        root = Path(os.path.realpath(self.record_root))
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            return result
        kept = self._kept_identities()
        seen_failed_q: set[str] = set()
        seen_failed_p: set[str] = set()
        for entry in entries:
            if not entry.name.startswith("."):
                continue   # 일반 폴더는 보지도 들어가지도 않는다
            try:
                is_link = entry.is_symlink()
                is_dir = not is_link and entry.is_dir(follow_symlinks=False)
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not (is_link or is_dir) or (st.st_dev, st.st_ino) in kept:
                continue
            # 항목마다 다시 본다: 도는 동안 보고가 끊기면 다음 항목부터 멈춘다
            hold, allowlist = self._view()
            if hold is not None:
                self._note(hold)
                return result
            if dotdirs.is_allowed_dotdir(entry.name, allowlist):
                continue
            if self.keeper.quarantine(Path(entry.path), is_link, root, seen_failed_q):
                result["quarantined"] += 1

        def proceed() -> bool:
            hold = self.hold()
            if hold is not None:
                self._note(hold)
            return hold is None

        result["purged"] = self.keeper.purge(root / dotdirs.QUARANTINE_DIR, self.clock(), seen_failed_p, proceed)
        self.keeper.settle(seen_failed_q, seen_failed_p)
        return result

    # ---- 주기 ----
    async def run(self) -> None:
        delay = self.first_delay
        while True:
            await self._sleep(delay)
            try:
                await asyncio.to_thread(self.run_once)
            except Exception as exc:  # noqa: BLE001 - 한 회차의 오류가 허브나 다음 회차를 멈추지 않게 한다
                log.error("점 폴더 정리를 마치지 못했습니다: %s", type(exc).__name__,
                          extra={"event": "hub_dotdir_failed", "reason": type(exc).__name__})
            delay = self.retry if self.held is not None else self.interval

    def start(self) -> None:
        if self._task is None:
            self._stopping.clear()
            self._task = asyncio.create_task(self.run(), name="hub-dotdirs")

    async def stop(self) -> None:
        """돌고 있는 회차는 다음 항목에서 멈춘다."""
        self._stopping.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
