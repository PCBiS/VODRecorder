"""인스턴스 잠금.

녹화 엔진과 허브가 함께 쓴다. 허브는 플랫폼 코드를 불러오지 않아야 하므로 엔진이 아니라 여기에 둔다.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Iterable


class StartupError(RuntimeError):
    pass


class AlreadyRunning(StartupError):
    pass


class InstanceLock:
    """같은 데이터 폴더로 두 인스턴스가 뜨지 못하게 한다."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            # 허브에 물리지 않은 플랫폼을 자기 폴더만 붙여 띄운 경우가 여기다: 자료 뿌리와 허브 폴더의 잠금을 만들 수 없다
            raise StartupError(f"잠금 파일을 만들 수 없습니다: {self.path} ({e.strerror or type(e).__name__}). "
                               "자료 폴더를 쓸 수 있는지 확인하십시오. 허브 없이 혼자 뜨는 플랫폼은 자료 폴더 전체를 붙여야 합니다") from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise AlreadyRunning(f"이미 실행 중인 인스턴스가 있습니다: {self.path}") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    @staticmethod
    def held(path: Path) -> bool:
        """다른 프로세스가 잠그고 있는지 본다(CLI용)."""
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)


class InstanceLocks:
    """역할이 쥘 잠금 여럿을 앞에서부터 쥔다. 하나라도 못 쥐면 먼저 쥔 것을 풀고 AlreadyRunning이다."""

    def __init__(self, paths: Iterable[Path]):
        self._locks = [InstanceLock(path) for path in paths]

    def acquire(self) -> None:
        taken: list[InstanceLock] = []
        try:
            for lock in self._locks:
                lock.acquire()
                taken.append(lock)
        except BaseException:
            for lock in reversed(taken):
                lock.release()
            raise

    def release(self) -> None:
        for lock in reversed(self._locks):
            lock.release()
