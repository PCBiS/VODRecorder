"""파일 변경과 쓰기 시작을 직렬화한다.

스레드에서만 잠근다. 저장소를 열어 둔 채 들어오지 않는다. 긴 작업은 자리만
남겨 놓고 잠금을 놓는다. 저장소에 경로가 보이는 때부터는 그 줄이 자리를 지킨다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Self

log = logging.getLogger("live_recorder.engine")
Identity = tuple[int, int]
Busy = Callable[[Path], bool]


def identity(st: os.stat_result) -> Identity:
    return st.st_dev, st.st_ino


class Locked:
    """기존 항목과 조상, 아직 없는 첫 마디, 작업 폴더 자체를 구분한다."""

    def __init__(self, paths: Iterable[str | Path]) -> None:
        self.ids: set[Identity] = set()
        self.storage: set[Identity] = set()
        self.exact: set[Path] = set()
        self.names: set[tuple[Identity, str]] = set()
        self.trees: set[Identity] = set()
        for raw in paths:
            path = Path(os.path.abspath(raw))
            # 마지막 링크 자체와 실제 부모 양쪽을 보호한다.
            parent = path.parent.resolve()
            self.exact.add(parent / path.name)
            child = path.name
            try:
                st = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                self.ids.add(identity(st))
                if stat.S_ISDIR(st.st_mode):
                    self.trees.add(identity(st))
            for ancestor in (parent, *parent.parents):
                try:
                    key = identity(ancestor.stat())
                except (FileNotFoundError, NotADirectoryError):
                    child = ancestor.name
                    continue
                if child:
                    self.names.add((key, child))
                    child = ""
                self.ids.add(key)

    def busy(self, path: Path) -> bool:
        if path in self.exact:
            return True
        try:
            if identity(path.lstat()) in self.ids:
                return True
        except (FileNotFoundError, NotADirectoryError):
            pass
        try:
            return (identity(path.parent.stat()), path.name) in self.names
        except (FileNotFoundError, NotADirectoryError):
            return False


class PathGuard:
    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._local = threading.local()
        self._held: dict[Reservation, set[Path]] = {}
        self._sources: set[Callable[[int | None], Iterable[str]]] = set()

    def track(self, source: Callable[[int | None], Iterable[str]], enabled: bool) -> None:
        """세션 줄로 넘어간 미생성 이름도 다른 작업이 고르지 않게 한다."""
        with self.change():
            if enabled:
                self._sources.add(source)
            else:
                self._sources.discard(source)

    @property
    def checking(self) -> bool:
        """변경 검사 중인 스레드에서는 조회 오류를 숨기거나 작업 폴더를 펼치지 않는다."""
        return bool(getattr(self._local, "checking", False))

    @contextmanager
    def change(self) -> Iterator[list[Path]]:
        with self._mutex:
            self._local.started = time.monotonic()
            self._local.phase = "변경 검사"
            self._local.checking = True
            try:
                yield [p for group in self._held.values() for p in group]
            finally:
                self._local.checking = False
                self._warn()

    def _warn(self) -> None:
        if time.monotonic() - self._local.started >= 1:
            log.warning("파일 자리 잠금을 1초 이상 쥐었습니다 (%s)", self._local.phase)

    def sync(self, *fds: int, paths: Iterable[Path]) -> None:
        """change 안에서만 쓴다. 잠금을 다시 잡은 뒤에는 이전 잠금 목록을 재사용하지 않는다."""
        if not self.checking:
            raise RuntimeError("파일 자리 잠금이 필요합니다")
        self._warn()
        lock = self.reserve()
        # hold는 같은 잠금을 다시 잡으므로 여기서 바로 등록한다.
        self._held[lock] = set(paths)
        self._local.checking = False
        self._mutex.release()
        try:
            for fd in fds:
                os.fsync(fd)
        finally:
            self._mutex.acquire()
            self._local.checking = True
            self._local.started = time.monotonic()
            self._local.phase = "동기화 후 반영"
            del self._held[lock]

    def paths(self) -> list[Path]:
        with self.change() as paths:
            return paths

    def reserve(self, session_id: int | None = None) -> Reservation:
        return Reservation(self, session_id)


class Reservation:
    def __init__(self, guard: PathGuard, session_id: int | None) -> None:
        self._session_id = session_id
        self._guard = guard
        self._closed = False
        self._handed_off = False

    def choose(self, select: Callable[[Busy], Iterable[Path]], *, active: bool = True) -> Path | None:
        """고른 이름들을 한 번에 잡고 대표 경로를 돌려준다."""
        with self._guard.change() as paths:
            if self._closed:  # 취소 뒤 늦게 실행된 스레드
                raise RuntimeError("이미 놓은 자리입니다")
            if active:
                for source in self._guard._sources:
                    paths.extend(Path(p) for p in source(self._session_id))
            chosen = tuple(select(Locked(paths).busy))
            if not chosen:
                return None
            first = chosen[0]
            self._guard._held.setdefault(self, set()).update(chosen)
            return first

    def hold(self, *paths: Path) -> None:
        self.choose(lambda _: paths, active=False)

    def release(self) -> None:
        with self._guard.change():
            self._closed = True
            self._guard._held.pop(self, None)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    async def __aenter__(self) -> Self:
        return self

    def handoff(self) -> None:
        """세션이 이미 경로를 보호한다. 수신기를 시작하는 길에 대기 지점을 더하지 않는다."""
        asyncio.get_running_loop().run_in_executor(None, self.release)
        self._handed_off = True

    async def __aexit__(self, *exc: object) -> None:
        if not self._handed_off:
            await asyncio.shield(asyncio.to_thread(self.release))


guard = PathGuard()
