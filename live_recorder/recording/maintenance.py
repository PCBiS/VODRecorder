"""녹화 루트의 알 수 없는 점 폴더 격리와 파일 없는 기록 주기 검사."""

from __future__ import annotations

import logging
import os
import stat
import time
from pathlib import Path
from typing import Callable, Iterable

from ..core import dotdirs
from ..core import store as st
from ..core.dotdirs import DEFAULT_QUARANTINE_AGE_SECONDS, is_allowed_dotdir
from ..instance import scope
from ..core.config import AppConfig

log = logging.getLogger("live_recorder.maintenance")

MAX_SCAN_DEPTH = 6
DEFAULT_MAINTENANCE_INTERVAL = 3600.0
# 역할 없는 실행, 플랫폼(`serve` 포함), 허브가 같은 고정 보존 목록을 쓴다
CORE_DOT_DIRS: tuple[str, ...] = dotdirs.FIXED_DOT_DIRS

__all__ = ["CORE_DOT_DIRS", "DEFAULT_MAINTENANCE_INTERVAL", "DEFAULT_QUARANTINE_AGE_SECONDS", "MAX_SCAN_DEPTH",
           "MaintenanceRunner", "is_allowed_dotdir"]


class MaintenanceRunner:
    """점 폴더 격리·7일 삭제와 파일 없는 기록 주기 검사를 한 회차로 실행한다."""

    def __init__(
        self,
        cfg: AppConfig,
        store: st.Store,
        *,
        ext_dot_dirs: Callable[[], Iterable[str]] = lambda: (),
        busy_dirs_provider: Callable[[], set[str]] = lambda: set(),
        quarantine_max_age: float = DEFAULT_QUARANTINE_AGE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.ext_dot_dirs = ext_dot_dirs
        self.busy_dirs_provider = busy_dirs_provider
        self.quarantine_max_age = float(quarantine_max_age)
        self.clock = clock
        # 격리·기한 삭제·기록의 형식은 허브의 뿌리 정리와 같은 코드다
        self._keeper = dotdirs.DotDirKeeper(quarantine_max_age=self.quarantine_max_age, clock=clock)

    def allowlist(self) -> tuple[str, ...]:
        seen: list[str] = list(CORE_DOT_DIRS)
        for item in self.ext_dot_dirs() or ():
            if isinstance(item, str) and item and item not in seen:
                seen.append(item)
        return tuple(seen)

    def run_once(self) -> dict[str, int]:
        """한 회차 점검: (설정 켜짐 시) 점 폴더 격리 + 7일 지난 격리 항목 삭제 + 파일 없는 기록 보정."""
        settings = self.store.get_settings()
        quarantined = 0
        purged = 0
        # 플랫폼 역할에서는 `<녹화 루트>/<플랫폼>` 안만 격리·삭제한다. 허브에 물린 플랫폼의 켜고 끄기는 허브의 상태 답이다
        if settings.dotdir_quarantine_enabled:
            quarantined, purged = self._run_dotdir_pass()
        missing_res = self.check_missing_records()
        return {"quarantined": quarantined, "purged": purged, **missing_res}

    def _run_dotdir_pass(self) -> tuple[int, int]:
        record_root_raw = Path(os.path.realpath(self.cfg.record_root))
        own = scope.platform()
        if own:
            candidate = record_root_raw / own
            if os.path.islink(candidate):
                return 0, 0
            scan_root = Path(os.path.realpath(candidate))
            if scan_root != record_root_raw and record_root_raw not in scan_root.parents:
                return 0, 0
        else:
            scan_root = record_root_raw
        if not scan_root.is_dir():
            return 0, 0
        try:
            root_stat = os.lstat(scan_root)
        except OSError:
            return 0, 0
        root_dev = root_stat.st_dev
        allowlist = self.allowlist()
        busy_dirs = set(self.busy_dirs_provider())
        keeper = self._keeper
        visited: set[tuple[int, int]] = set()
        seen_failed_q: set[str] = set()
        seen_failed_p: set[str] = set()
        quarantined = 0
        quarantine_roots: dict[str, Path] = {str(scan_root): scan_root}

        def scan_dir(current: Path, depth: int, q_root: Path) -> None:
            nonlocal quarantined
            cur_real = os.path.realpath(current)
            if cur_real in busy_dirs:
                return
            try:
                st_res = os.lstat(current)
            except OSError:
                return
            if stat.S_ISLNK(st_res.st_mode) or not stat.S_ISDIR(st_res.st_mode):
                return
            ident = (st_res.st_dev, st_res.st_ino)
            if ident in visited:
                return
            visited.add(ident)
            if depth >= MAX_SCAN_DEPTH:
                return
            try:
                entries = sorted(os.scandir(current), key=lambda e: e.name)
            except OSError:
                return
            for entry in entries:
                name = entry.name
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    continue
                if name.startswith("."):
                    if is_allowed_dotdir(name, allowlist):
                        continue
                    try:
                        is_dir = not is_link and entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_link or is_dir:
                        if keeper.quarantine(Path(entry.path), is_link, q_root, seen_failed_q):
                            quarantined += 1
                else:
                    if is_link:
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir and depth + 1 < MAX_SCAN_DEPTH:
                        scan_dir(Path(entry.path), depth + 1, q_root)

        scan_dir(scan_root, 0, scan_root)

        for ch in self.store.list_channels():
            if own and st.output_dir_problem(self.cfg.record_root, ch.output_dir) is not None:
                continue
            ch_real = os.path.realpath(ch.output_dir)
            if ch_real in busy_dirs or not os.path.isdir(ch_real):
                continue
            try:
                ch_st = os.lstat(ch_real)
            except OSError:
                continue
            ch_root = scan_root if ch_st.st_dev == root_dev else Path(ch_real)
            quarantine_roots.setdefault(str(ch_root), ch_root)
            scan_dir(Path(ch_real), 0, ch_root)

        purged = 0
        now_ts = self.clock()
        for q_root in quarantine_roots.values():
            purged += keeper.purge(q_root / dotdirs.QUARANTINE_DIR, now_ts, seen_failed_p)
        # 사라지거나 해결된 실패 기억은 정리해 나중에 다시 생기면 로그를 남긴다
        keeper.settle(seen_failed_q, seen_failed_p)
        return quarantined, purged

    def check_missing_records(self) -> dict[str, int]:
        """녹화·합치기 기록의 파일 존재를 점검해 처음 없어진 시각과 재등장을 기록한다."""
        done_merges = self.store.list_done_merges()
        active_sids = {int(x) for m in self.store.active_merges() for x in (m.get("session_ids") or [])}
        done_merge_sids = {int(x) for m in done_merges for x in (m.get("session_ids") or [])}
        stat_cache: dict[str, bool] = {}
        marked_missing = 0
        marked_reappeared = 0

        for m in done_merges:
            raw = m.get("output_path")
            if not raw:
                continue
            if scope.platform() is not None and st.output_dir_problem(self.cfg.record_root, str(raw)) is not None:
                continue
            mid = int(m["id"])
            exists = st.is_existing_file(raw, stat_cache)
            if not exists:
                if m.get("file_missing_at") is None and m.get("deleted_in_app_at") is None and not m.get("archived_at"):
                    self.store.set_merge_file_state(mid, file_missing_at=st.now_iso(), deleted_in_app_at=None)
                    marked_missing += 1
                    log.warning(
                        "합본 파일이 없어졌다: %s",
                        Path(raw).name,
                        extra={
                            "event": "file_missing",
                            "merge_id": mid,
                            "channel_id": m["channel_id"],
                            "platform": m["platform"],
                            "path": raw,
                        },
                    )
            else:
                if m.get("file_missing_at") is not None or m.get("deleted_in_app_at") is not None or m.get("archived_at"):
                    self.store.set_merge_file_state(mid, file_missing_at=None, deleted_in_app_at=None)
                    marked_reappeared += 1
                    log.info(
                        "없어졌던 합본 파일이 다시 나타났다: %s",
                        Path(raw).name,
                        extra={
                            "event": "file_reappeared",
                            "merge_id": mid,
                            "channel_id": m["channel_id"],
                            "platform": m["platform"],
                            "path": raw,
                        },
                    )

        for s in self.store.list_checkable_sessions():
            sid = int(s["id"])
            if sid in active_sids or sid in done_merge_sids:
                continue
            raw = st.session_check_path(s)
            if not raw:
                continue
            if scope.platform() is not None and st.output_dir_problem(self.cfg.record_root, str(raw)) is not None:
                continue
            exists = st.is_existing_file(raw, stat_cache)
            if not exists:
                if s.get("file_missing_at") is None and s.get("deleted_in_app_at") is None and not s.get("archived_at"):
                    self.store.set_session_file_state(sid, file_missing_at=st.now_iso(), deleted_in_app_at=None)
                    marked_missing += 1
                    log.warning(
                        "녹화 파일이 없어졌다: %s",
                        Path(raw).name,
                        extra={
                            "event": "file_missing",
                            "session_id": sid,
                            "channel_id": s["channel_id"],
                            "platform": s["platform"],
                            "path": raw,
                        },
                    )
            else:
                if s.get("file_missing_at") is not None or s.get("deleted_in_app_at") is not None or s.get("archived_at"):
                    self.store.set_session_file_state(sid, file_missing_at=None, deleted_in_app_at=None)
                    marked_reappeared += 1
                    log.info(
                        "없어졌던 녹화 파일이 다시 나타났다: %s",
                        Path(raw).name,
                        extra={
                            "event": "file_reappeared",
                            "session_id": sid,
                            "channel_id": s["channel_id"],
                            "platform": s["platform"],
                            "path": raw,
                        },
                    )
        return {"marked_missing": marked_missing, "marked_reappeared": marked_reappeared}
