"""Chrome을 앱이 직접 띄우고 CDP 웹소켓으로 조작한다(Playwright 없이).

왜: Playwright는 페이지에 붙을 때 `Network.enable`을 기본 버퍼로 켠다. 그러면 렌더러가 응답 본문을 쌓아
메모리가 시간당 약 200 MB씩 는다(장시간 시험으로 확인). 평소 30초 조회는 도메인을 켜지 않은 연결로
`Runtime.evaluate`만 하고, 화질 메뉴처럼 마우스가 필요한 일에만 Playwright를 잠깐 붙인다.

표준 라이브러리만 쓴다(웹소켓 클라이언트 포함). 텍스트 프레임만 다룬다.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import struct
import urllib.request
from typing import Any, Callable


class CDPError(Exception):
    pass


class Closed(CDPError):
    """웹소켓이 닫혔다(Chrome이 죽었거나 탭이 닫힘)."""


class _WS:
    async def open(self, url: str) -> None:
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.r, self.w = await asyncio.wait_for(
            asyncio.open_connection(host, int(port), limit=64 * 1024 * 1024), 10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.w.write((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await self.w.drain()
        head = await asyncio.wait_for(self.r.readuntil(b"\r\n\r\n"), 10)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise CDPError(head.split(b"\r\n")[0].decode(errors="replace"))

    async def send(self, text: str) -> None:
        data = text.encode()
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.w.write(bytes(hdr) + mask + masked)
        await self.w.drain()

    async def recv(self) -> str:
        buf = b""
        while True:
            b0, b1 = await self.r.readexactly(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await self.r.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await self.r.readexactly(8))[0]
            payload = await self.r.readexactly(n)
            op = b0 & 0x0F
            if op == 0x8:
                raise Closed("websocket closed")
            if op in (0x9, 0xA):
                continue
            buf += payload
            if b0 & 0x80:
                return buf.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.w.close()
        except Exception:
            pass


class Conn:
    """CDP 웹소켓 연결 하나(브라우저 또는 페이지 대상)."""

    def __init__(self, url: str, on_close: Callable[[], None] | None = None):
        self.url = url
        self.ws = _WS()
        self.seq = 0
        self.wait: dict[int, asyncio.Future] = {}
        self.handlers: dict[str, list[Callable[[dict], Any]]] = {}
        self.on_close = on_close
        self.closed = False
        self.task: asyncio.Task | None = None

    async def open(self) -> "Conn":
        await self.ws.open(self.url)
        self.task = asyncio.create_task(self._reader(), name="cdp-reader")
        return self

    def on(self, method: str, fn: Callable[[dict], Any]) -> None:
        self.handlers.setdefault(method, []).append(fn)

    async def _reader(self) -> None:
        try:
            while True:
                m = json.loads(await self.ws.recv())
                if "id" in m:
                    f = self.wait.pop(m["id"], None)
                    if f is not None and not f.done():
                        f.set_result(m)
                    continue
                for fn in self.handlers.get(m.get("method", ""), []):
                    try:
                        r = fn(m.get("params") or {})
                        if asyncio.iscoroutine(r):
                            asyncio.create_task(r)
                    except Exception:
                        pass
        except (Closed, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            return
        finally:
            self._fail()

    def _fail(self) -> None:
        if self.closed:
            return
        self.closed = True
        for f in self.wait.values():
            if not f.done():
                f.set_exception(Closed("connection closed"))
        self.wait.clear()
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                pass

    async def call(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        if self.closed:
            raise Closed("connection closed")
        self.seq += 1
        fut = asyncio.get_running_loop().create_future()
        self.wait[self.seq] = fut
        try:
            await self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params or {}}))
            m = await asyncio.wait_for(fut, timeout)
        finally:
            self.wait.pop(self.seq, None)
        if "error" in m:
            raise CDPError(f"{method}: {m['error'].get('message')}")
        return m.get("result") or {}

    async def close(self) -> None:
        on_close, self.on_close = self.on_close, None  # 일부러 닫을 때는 고장으로 알리지 않는다
        if self.task:
            self.task.cancel()
        self.ws.close()
        self._fail()
        self.on_close = on_close


class EvalError(CDPError):
    pass


_FUNC = re.compile(r"^(async\s+)?(function\b|(\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)")


async def evaluate(conn: Conn, fn: str, arg: Any = None, timeout: float = 30) -> Any:
    """Playwright `page.evaluate(fn, arg)`와 같은 뜻: 함수 문자열을 인자 하나로 불러 값을 JSON으로 받는다.
    fn이 함수가 아닌 식이면 그대로 평가한다."""
    src = fn.strip()
    if _FUNC.match(src):
        expr = f"({src})({json.dumps(arg) if arg is not None else ''})"
    else:
        expr = src
    r = await conn.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True,
                                             "userGesture": True}, timeout=timeout)
    if "exceptionDetails" in r:
        d = r["exceptionDetails"]
        raise EvalError((d.get("exception") or {}).get("description") or d.get("text") or "exception")
    return (r.get("result") or {}).get("value")


def http_json(port: int, path: str, timeout: float = 5) -> Any:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read())
