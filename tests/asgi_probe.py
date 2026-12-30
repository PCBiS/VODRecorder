"""앱을 ASGI로 직접 부르고 받는 쪽의 끊김을 정한 때에 낸다. 응답을 보내는 동안의 정리를 시험한다."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import threading

from starlette.responses import StreamingResponse

WAIT = 10.0  # 앱 호출이 끝나지 않으면 실패로 본다


@contextlib.contextmanager
def no_gc():
    """가비지 수집을 끈다. 버려진 제너레이터가 수집 때문에 풀려 통과하는 일을 막는다."""
    gc.collect()
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


def drive(web, method: str, path: str, *, mode: str, query: str = "", body: bytes = b"",
          headers: dict[str, str] | None = None, on_message=None, after=None, gone_when: threading.Event | None = None):
    """mode: done(끊지 않는다), mid(첫 본문 조각을 받다가 끊는다), early(본문을 다 읽기 전에 곧바로 끊는다),
    thread(gone_when이 켜지면 끊는다).
    after는 앱 호출이 돌아온 직후에 다른 작업이 끼기 전에 부른다. 그 값이 결과의 "after"다."""
    sent_headers = {"host": "testserver", "cookie": "; ".join(f"{k}={v}" for k, v in web.client.cookies.items()),
                    "x-csrf-token": web.csrf, **(headers or {})}
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
             "query_string": query.encode(), "client": ("testclient", 50000), "server": ("testserver", 80),
             "headers": [(k.encode(), v.encode("latin-1")) for k, v in sent_headers.items()]}

    async def run():
        result = {"status": None, "headers": {}, "body": bytearray()}
        requested = False
        blocked, gone, complete = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def receive():
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": body, "more_body": False}
            if mode == "mid":
                await blocked.wait()
                await asyncio.sleep(0.2)  # 안쪽이 다음 조각을 만들어 보내기에서 멈출 때까지
            elif mode == "done":
                await complete.wait()
            elif mode == "thread":
                await asyncio.to_thread(gone_when.wait, WAIT)
            gone.set()
            return {"type": "http.disconnect"}

        async def send(message):
            if gone.is_set() and mode != "done":
                return  # 서버는 끊긴 연결에 보내는 것을 버린다
            if on_message is not None:
                on_message(message)
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                result["headers"] = {k.decode(): v.decode("latin-1") for k, v in message["headers"]}
                return
            result["body"] += message.get("body", b"")
            if mode == "mid" and message.get("body"):
                blocked.set()
                await gone.wait()
                await asyncio.sleep(0.05)  # 끊김을 본 쪽의 취소가 먼저 닿게 한다
            if not message.get("more_body", False):
                complete.set()

        await asyncio.wait_for(web.app(scope, receive, send), WAIT)
        if after is not None:
            result["after"] = after()
        result["body"] = bytes(result["body"])
        return result

    return web.on_loop(run)


def hold_after_start(monkeypatch) -> None:
    """응답 시작 알림을 보낸 자리에서 붙든다. 여기서 끊기면 본문 제너레이터는 한 번도 돌지 않는다."""
    real = StreamingResponse.stream_response

    async def stream_response(self, send):
        async def held(message):
            await send(message)
            if message["type"] == "http.response.start":
                await asyncio.sleep(WAIT * 2)

        await real(self, held)

    monkeypatch.setattr(StreamingResponse, "stream_response", stream_response)


class Fds:
    """내려받기가 연 파일의 닫기를 센다. 번호는 다시 쓰이므로 그 파일의 것인지까지 본다."""

    def __init__(self, monkeypatch):
        self.opened: list[tuple[int, int]] = []  # (fd, inode)
        self.closes: dict[int, int] = {}  # inode → 닫은 수
        self.bad: list[int] = []  # 이미 닫힌 번호를 또 닫음
        self.events: list[str] = []
        self._real_close = os.close
        monkeypatch.setattr(os, "close", self._close)

    def watch(self, fd: int) -> None:
        self.opened.append((fd, os.fstat(fd).st_ino))

    def _close(self, fd):
        watched = [ino for number, ino in self.opened if number == fd]
        if watched:
            try:
                ino = os.fstat(fd).st_ino
            except OSError:
                self.bad.append(fd)
            else:
                if ino in watched:
                    self.closes[ino] = self.closes.get(ino, 0) + 1
                    self.events.append("close")
        return self._real_close(fd)

    def counts(self) -> list[int]:
        return [self.closes.get(ino, 0) for _, ino in self.opened]


def track_fdopen(monkeypatch) -> list:
    """os.fdopen이 만든 파일 객체를 모은다. 닫혔는지는 closed로 본다."""
    made: list = []
    real = os.fdopen

    def fdopen(*args, **kwargs):
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(os, "fdopen", fdopen)
    return made
