"""녹화 루트의 알 수 없는 점 폴더 격리와 파일 없는 기록 주기 검사."""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from .. import files
from ..core import naming
from ..core import store as st
from ..core.config import AppConfig

log = logging.getLogger("live_recorder.maintenance")

MAX_SCAN_DEPTH = 6
DEFAULT_MAINTENANCE_INTERVAL = 3600.0
DEFAULT_QUARANTINE_AGE_SECONDS = 7 * 86400.0
CORE_DOT_DIRS: tuple[str, ...] = (files.TRASH_DIR, files.QUARANTINE_DIR)


def is_allowed_dotdir(name: str, allowlist: Iterable[str]) -> bool:
    """등록된 이름(정확히 일치) 또는 접두(`접두*`)와 맞으면 True."""
    for pattern in allowlist:
        if not pattern:
            continue
        if pattern.endswith("*"):
            if name.startswith(pattern[:-1]):
                return True
        elif name == pattern:
            return True
    return False


def _measure_dotdir(path: Path, is_link: bool) -> int:
    """심볼릭 링크를 따라가지 않고 점 폴더(또는 점 링크 자체)의 바이트 크기를 센다."""
    if is_link:
        try:
            return int(os.lstat(path).st_size)
        except OSError:
            return 0
    total = 0
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                        stack.append(Path(entry.path))
                    else:
                        total += int(est.st_size)
        except OSError:
            continue
    return total


def _failure_signature(err: OSError) -> tuple[str, int | None]:
    return (type(err).__name__, err.errno)


def _error_code(err: OSError) -> str:
    if err.errno == errno.EXDEV:
        return "cross_filesystem"
    if err.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "permission_denied"
    return type(err).__name__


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
        self._failed_quarantine: dict[str, tuple[str, int | None]] = {}
        self._failed_purge: dict[str, tuple[str, int | None]] = {}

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
        if settings.dotdir_quarantine_enabled:
            quarantined, purged = self._run_dotdir_pass()
        missing_res = self.check_missing_records()
        return {"quarantined": quarantined, "purged": purged, **missing_res}

    def _run_dotdir_pass(self) -> tuple[int, int]:
        record_root_raw = Path(os.path.realpath(self.cfg.record_root))
        if not record_root_raw.is_dir():
            return 0, 0
        try:
            root_stat = os.lstat(record_root_raw)
        except OSError:
            return 0, 0
        root_dev = root_stat.st_dev
        allowlist = self.allowlist()
        busy_dirs = set(self.busy_dirs_provider())
        visited: set[tuple[int, int]] = set()
        seen_failed_q: set[str] = set()
        seen_failed_p: set[str] = set()
        quarantined = 0
        quarantine_roots: dict[str, Path] = {str(record_root_raw): record_root_raw}

        def quarantine_target(src: Path, is_link: bool, q_root: Path) -> None:
            nonlocal quarantined
            size = _measure_dotdir(src, is_link)
            q_dir = q_root / files.QUARANTINE_DIR
            src_key = str(src)
            try:
                if os.path.islink(q_dir):
                    raise OSError(errno.ELOOP, "격리 폴더가 심볼릭 링크입니다")
                q_dir.mkdir(mode=0o700, exist_ok=True)
                stamp = datetime.fromtimestamp(self.clock(), tz=timezone.utc).astimezone(naming.KST).strftime("%Y%m%d-%H%M%S")
                safe_name = naming._truncate_bytes(src.name, 220) or "dotdir"
                dst = q_dir / f"{stamp}-{safe_name}"
                meta = q_dir / f"{dst.name}.json"
                idx = 1
                while os.path.lexists(dst) or os.path.lexists(meta):
                    dst = q_dir / f"{stamp}-{idx}-{safe_name}"
                    meta = q_dir / f"{dst.name}.json"
                    idx += 1
                os.rename(src, dst)
                payload = {
                    "original_path": src_key,
                    "name": src.name,
                    "size": size,
                    "quarantined_at": datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat(timespec="milliseconds"),
                    "kind": "symlink" if is_link else "dir",
                }
                fd = os.open(meta, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fp:
                    json.dump(payload, fp, ensure_ascii=False)
                self._failed_quarantine.pop(src_key, None)
                quarantined += 1
                log.info(
                    "앱이 만들지 않은 점 폴더를 격리했다: %s (%d bytes)",
                    src_key,
                    size,
                    extra={"event": "dotdir_quarantined", "path": src_key, "bytes": size, "result": "quarantined"},
                )
            except OSError as e:
                sig = _failure_signature(e)
                seen_failed_q.add(src_key)
                if self._failed_quarantine.get(src_key) != sig:
                    self._failed_quarantine[src_key] = sig
                    log.warning(
                        "점 폴더 격리에 실패했다: %s (%s)",
                        src_key,
                        _error_code(e),
                        extra={"event": "dotdir_quarantine_failed", "path": src_key, "bytes": size, "result": _error_code(e)},
                    )

        def scan_dir(current: Path, depth: int, q_root: Path) -> None:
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
                        quarantine_target(Path(entry.path), is_link, q_root)
                else:
                    if is_link:
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir and depth + 1 < MAX_SCAN_DEPTH:
                        scan_dir(Path(entry.path), depth + 1, q_root)

        scan_dir(record_root_raw, 0, record_root_raw)

        for ch in self.store.list_channels():
            ch_real = os.path.realpath(ch.output_dir)
            if ch_real in busy_dirs or not os.path.isdir(ch_real):
                continue
            try:
                ch_st = os.lstat(ch_real)
            except OSError:
                continue
            ch_root = record_root_raw if ch_st.st_dev == root_dev else Path(ch_real)
            quarantine_roots.setdefault(str(ch_root), ch_root)
            scan_dir(Path(ch_real), 0, ch_root)

        # 사라지거나 해결된 실패 캐시는 정리해 나중에 다시 생기면 로그를 남긴다
        for stale in set(self._failed_quarantine) - seen_failed_q:
            if not os.path.lexists(stale):
                self._failed_quarantine.pop(stale, None)

        purged = 0
        now_ts = self.clock()
        for q_root in quarantine_roots.values():
            purged += self._purge_quarantine_dir(q_root / files.QUARANTINE_DIR, now_ts, seen_failed_p)
        for stale in set(self._failed_purge) - seen_failed_p:
            if not os.path.lexists(stale):
                self._failed_purge.pop(stale, None)
        return quarantined, purged

    def _purge_quarantine_dir(self, q_dir: Path, now_ts: float, seen_failed_p: set[str]) -> int:
        if os.path.islink(q_dir) or not os.path.isdir(q_dir):
            return 0
        try:
            entries = sorted(os.scandir(q_dir), key=lambda e: e.name)
        except OSError:
            return 0
        purged = 0
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.name.endswith(".json"):
                try:
                    is_reg = not entry.is_symlink() and entry.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if is_reg:
                    target = q_dir / entry.name[:-5]
                    if not os.path.lexists(target):
                        try:
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                            if now_ts - mtime >= self.quarantine_max_age:
                                os.unlink(entry_path)
                        except OSError:
                            pass
                    continue
            meta_path = q_dir / f"{entry.name}.json"
            q_ts: float | None = None
            orig_path = str(entry_path)
            size: int | None = None
            if os.path.isfile(meta_path) and not os.path.islink(meta_path):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        if isinstance(meta.get("original_path"), str):
                            orig_path = meta["original_path"]
                        if isinstance(meta.get("size"), int) and not isinstance(meta.get("size"), bool):
                            size = meta["size"]
                        if isinstance(meta.get("quarantined_at"), str):
                            dt = datetime.fromisoformat(meta["quarantined_at"])
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            q_ts = dt.timestamp()
                except (OSError, ValueError):
                    pass
            if q_ts is None:
                try:
                    q_ts = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
            if now_ts - q_ts < self.quarantine_max_age:
                continue
            try:
                is_link = entry.is_symlink()
                if size is None:
                    size = _measure_dotdir(entry_path, is_link)
                if is_link or not entry.is_dir(follow_symlinks=False):
                    os.unlink(entry_path)
                else:
                    shutil.rmtree(entry_path)
                try:
                    os.unlink(meta_path)
                except FileNotFoundError:
                    pass
                self._failed_purge.pop(str(entry_path), None)
                purged += 1
                log.info(
                    "7일 지난 격리 항목을 삭제했다: %s (%d bytes)",
                    orig_path,
                    size,
                    extra={"event": "dotdir_purged", "path": orig_path, "bytes": size, "result": "purged"},
                )
            except OSError as e:
                sig = _failure_signature(e)
                ep_key = str(entry_path)
                seen_failed_p.add(ep_key)
                if self._failed_purge.get(ep_key) != sig:
                    self._failed_purge[ep_key] = sig
                    log.warning(
                        "격리 항목 삭제에 실패했다: %s (%s)",
                        orig_path,
                        _error_code(e),
                        extra={"event": "dotdir_purge_failed", "path": orig_path, "bytes": int(size or 0), "result": _error_code(e)},
                    )
        return purged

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
            mid = int(m["id"])
            exists = st.is_existing_file(raw, stat_cache)
            if not exists:
                if m.get("file_missing_at") is None and m.get("deleted_in_app_at") is None:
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
                if m.get("file_missing_at") is not None or m.get("deleted_in_app_at") is not None:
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
            exists = st.is_existing_file(raw, stat_cache)
            if not exists:
                if s.get("file_missing_at") is None and s.get("deleted_in_app_at") is None:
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
                if s.get("file_missing_at") is not None or s.get("deleted_in_app_at") is not None:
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
