"""점 폴더 격리와 기한 삭제에서 함께 쓰는 부분.

역할 없는 실행과 플랫폼의 주기 점검, 허브의 뿌리 정리가 같은 보존 목록·격리 형식·기한 규칙을 쓴다.
어디를 훑을지는 부르는 쪽이 정한다. 이 모듈은 폴더 하나를 격리하는 일과 격리 폴더 하나를 비우는 일만 한다.
"""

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

from . import naming

log = logging.getLogger("live_recorder.maintenance")

TRASH_DIR = ".trash"
QUARANTINE_DIR = ".recorder-quarantine"
PENDING_DIR = ".recorder-trash-pending"
WORK_DIR = ".work"
STAGING_DIR = ".reencode-staging"
INBOX_DIR = ".reencode-inbox"
# 설정·역할·켜진 확장과 무관하게 늘 남기는 이름. 보존 목록은 여기 한 곳에만 둔다: 이름을 만드는 코드가 이 프로세스에
# 없거나 꺼져 있어도(다른 역할, 꺼진 확장) 그 폴더가 격리되지 않아야 한다
FIXED_DOT_DIRS: tuple[str, ...] = (TRASH_DIR, QUARANTINE_DIR, PENDING_DIR, WORK_DIR, STAGING_DIR, INBOX_DIR)
DEFAULT_QUARANTINE_AGE_SECONDS = 7 * 86400.0

Failure = tuple[str, int | None]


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


def measure(path: Path, is_link: bool) -> int:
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


def _failure_signature(err: OSError) -> Failure:
    return (type(err).__name__, err.errno)


def _error_code(err: OSError) -> str:
    if err.errno == errno.EXDEV:
        return "cross_filesystem"
    if err.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "permission_denied"
    return type(err).__name__


class DotDirKeeper:
    """점 폴더를 격리 폴더로 옮기고 기한이 지난 격리 항목을 지운다. 같은 실패는 바뀔 때까지 한 번만 기록한다."""

    def __init__(self, *, quarantine_max_age: float = DEFAULT_QUARANTINE_AGE_SECONDS,
                 clock: Callable[[], float] = time.time) -> None:
        self.quarantine_max_age = float(quarantine_max_age)
        self.clock = clock
        self._failed_quarantine: dict[str, Failure] = {}
        self._failed_purge: dict[str, Failure] = {}

    def quarantine(self, src: Path, is_link: bool, q_root: Path, seen_failed: set[str]) -> bool:
        """`src`(점 폴더나 점 링크 자체)를 `q_root`의 격리 폴더로 이름만 바꿔 옮기고 곁에 기록을 남긴다."""
        size = measure(src, is_link)
        q_dir = q_root / QUARANTINE_DIR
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
            log.info(
                "앱이 만들지 않은 점 폴더를 격리했다: %s (%d bytes)",
                src_key,
                size,
                extra={"event": "dotdir_quarantined", "path": src_key, "bytes": size, "result": "quarantined"},
            )
            return True
        except OSError as e:
            sig = _failure_signature(e)
            seen_failed.add(src_key)
            if self._failed_quarantine.get(src_key) != sig:
                self._failed_quarantine[src_key] = sig
                log.warning(
                    "점 폴더 격리에 실패했다: %s (%s)",
                    src_key,
                    _error_code(e),
                    extra={"event": "dotdir_quarantine_failed", "path": src_key, "bytes": size, "result": _error_code(e)},
                )
            return False

    def purge(self, q_dir: Path, now_ts: float, seen_failed: set[str],
              proceed: Callable[[], bool] | None = None) -> int:
        """격리 폴더 하나에서 기한이 지난 항목을 지운다. `proceed`가 거짓을 답하면 그 항목부터 지우지 않고 끝낸다."""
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
                                if proceed is not None and not proceed():
                                    return purged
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
            if proceed is not None and not proceed():
                return purged
            try:
                is_link = entry.is_symlink()
                if size is None:
                    size = measure(entry_path, is_link)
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
                seen_failed.add(ep_key)
                if self._failed_purge.get(ep_key) != sig:
                    self._failed_purge[ep_key] = sig
                    log.warning(
                        "격리 항목 삭제에 실패했다: %s (%s)",
                        orig_path,
                        _error_code(e),
                        extra={"event": "dotdir_purge_failed", "path": orig_path, "bytes": int(size or 0), "result": _error_code(e)},
                    )
        return purged

    def settle(self, seen_failed_quarantine: set[str], seen_failed_purge: set[str]) -> None:
        """이번 회차에 다시 실패하지 않았고 대상도 사라진 실패 기억을 지운다. 나중에 다시 생기면 다시 기록한다."""
        for memory, seen in ((self._failed_quarantine, seen_failed_quarantine), (self._failed_purge, seen_failed_purge)):
            for stale in set(memory) - seen:
                if not os.path.lexists(stale):
                    memory.pop(stale, None)
