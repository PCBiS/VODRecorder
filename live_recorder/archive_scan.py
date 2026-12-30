"""플랫폼과 허브가 함께 쓰는 아카이브 후보 규칙."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Generator

from . import files
from .core.pathguard import Locked, guard

AGE = 30 * 60
LONG = re.compile(r"^\[(\d{4}-\d{2}-\d{2}) ")
SHORT = re.compile(r"^\[(\d{2})(\d{2})(\d{2})_\d{6}\] ")


def eligible(name: str) -> bool:
    lower = name.lower()
    return (not name.startswith(".") and "\n" not in name and lower.endswith((".mp4", ".ts"))
            and not any(x in lower for x in (".part.", ".raw.", ".remux.")))


def portable(name: str) -> bool:
    """접점(JSON)과 허브 DB에 실을 수 있는 이름인가. 하나 때문에 목록 전체가 실패하지 않게 그 이름만 뺀다."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\n" not in name and "\\" not in name


def broadcast_date(name: str, mtime: float) -> str:
    if match := LONG.match(name):
        return match[1]
    if match := SHORT.match(name):
        return f"20{match[1]}-{match[2]}-{match[3]}"
    return datetime.fromtimestamp(mtime).date().isoformat()


def stamp(st: os.stat_result) -> dict[str, int]:
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def scan(fm: files.FileManager, root: files.Root, *, prefix: Path, after: str = "",
         metadata: dict[Path, tuple[str, str]] | None = None) -> Generator[dict[str, Any], None, None]:
    """이름 마디 순으로 훑는다. 쪽 사이에 줄 수가 달라져도 앞의 줄 수를 건너뛰지 않는다."""
    cursor = Path(after).parts
    cutoff = time.time() - AGE
    with guard.change() as held:
        locked = fm._locks(held)

    def walk(fd: int, rel: Path, busy: bool, locks: Locked) -> Generator[dict[str, Any], None, None]:
        try:
            busy = busy or files.identity(os.fstat(fd)) in locks.trees
            for name in sorted(os.listdir(fd)):
                if name.startswith(".") or not portable(name):
                    continue
                path = prefix / rel / name
                if path.parts < cursor[:len(path.parts)]:
                    continue
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    yield from walk(files._open_dir(name, fd), rel / name, busy, locks)
                elif (stat.S_ISREG(st.st_mode) and eligible(name) and st.st_mtime <= cutoff
                      and path.parts > cursor):
                    full = Path(root.path) / rel / name
                    kind, channel = (metadata or {}).get(full, ("download" if metadata is None else "unknown", "unknown"))
                    yield dict(path=str(path), channel=channel or "unknown", kind=kind,
                               date=broadcast_date(name, st.st_mtime), stamp=stamp(st), locked=busy or locks.busy(full))
        finally:
            os.close(fd)

    yield from walk(fm._walk(root, []), Path(), False, locked)
