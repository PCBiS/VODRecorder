"""내려받기 응답. 받는 쪽이 끊기면 본문과 쥔 자원을 곧바로 닫는다.

Starlette는 끊김을 보면 보내기를 취소한다. 취소가 `send`를 기다리는 자리에 오면 본문 제너레이터에는 예외가
들어가지 않고 버려져, 정리가 가비지 수집까지 밀린다. 한 번도 돌지 않은 제너레이터는 `finally`도 실행되지 않는다.
그래서 응답 객체가 `__call__`의 `try/finally`에서 직접 닫는다.
"""

from __future__ import annotations

import os
import threading
from collections.abc import AsyncIterable, Callable, Iterable, Iterator, Mapping
from urllib.parse import quote

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from . import files


def once(fn: Callable[[], object]) -> Callable[[], None]:
    """여러 번 불러도 한 번만 도는 닫기 함수. 도는 중에 온 호출은 끝날 때까지 기다린다."""
    lock = threading.Lock()
    done = False

    def run() -> None:
        nonlocal done
        with lock:
            if not done:
                done = True
                fn()

    return run


class _SyncBody:
    """동기 본문. 스레드에서 다음 조각을 만드는 중에는 닫지 않고 끝나기를 기다린다."""

    def __init__(self, content: Iterable[bytes]) -> None:
        self._iterator: Iterator[bytes] = iter(content)
        self._lock = threading.Lock()
        self._closed = False

    def __iter__(self) -> _SyncBody:
        return self

    def __next__(self) -> bytes:
        with self._lock:
            if self._closed:
                raise StopIteration
            return next(self._iterator)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            closer = getattr(self._iterator, "close", None)
            if closer is not None:
                closer()


class ClosingResponse(StreamingResponse):
    """끝나거나 끊기면 본문을 닫고 `cleanup`을 부른다.

    `cleanup`은 본문 제너레이터가 시작하지 않았어도 닫혀야 하는 것을 닫는다. 본문의 `finally`와 함께 불릴 수 있어
    `once`로 만든 함수를 넘긴다. 스레드에서 돈다.
    """

    def __init__(self, content: AsyncIterable[bytes] | Iterable[bytes], *, cleanup: Callable[[], object] | None = None,
                 media_type: str | None = None, headers: Mapping[str, str] | None = None) -> None:
        self._sync = None if isinstance(content, AsyncIterable) else _SyncBody(content)
        super().__init__(content if self._sync is None else self._sync, media_type=media_type, headers=headers)
        self._cleanup = cleanup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """앞 단계가 실패해도 다음 단계는 돈다. 취소된 상태에서도 끝까지 닫는다."""
        with anyio.CancelScope(shield=True):
            try:
                closer = getattr(self.body_iterator, "aclose", None)
                if closer is not None:
                    await closer()
            finally:
                try:
                    if self._sync is not None:
                        await anyio.to_thread.run_sync(self._sync.close)
                finally:
                    if self._cleanup is not None:
                        await anyio.to_thread.run_sync(self._cleanup)


def stream_file(fd: int, size: int, name: str) -> ClosingResponse:
    """열린 파일을 내려받기로 보낸다. fd는 응답이 닫는다."""
    close = once(lambda: os.close(fd))
    disposition = "attachment; filename*=UTF-8''" + quote(name, safe="")
    return ClosingResponse(files.iter_fd(fd, close=close), cleanup=close, media_type="application/octet-stream",
                           headers={"Content-Disposition": disposition, "Content-Length": str(size)})
