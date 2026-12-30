"""양방향 제어 접점의 HTTP 전송과 검증. 앱·플랫폼·저장소를 알지 않는다."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import socket
import time
import uuid
from typing import Any, Awaitable, Callable, Mapping, Sequence

from . import link
from .quietlog import Throttle

log = logging.getLogger("live_recorder.core.link_http")

METHOD = "POST"
MAX_BODY = 1024 * 1024
HTTP_TIMEOUT = 5
BODY_TIMEOUT = 10.0
_SIGNED = (link.HEADER_VERSION, link.HEADER_PLATFORM, link.HEADER_TIME, link.HEADER_REQUEST, link.HEADER_SIGNATURE)
HeaderValues = Callable[[str], Sequence[str]]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
Handler = Callable[[str, dict[str, Any]], dict[str, Any]]


class Refused(Exception):
    """검증 거부 사유에는 받은 값을 넣지 않는다."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


def _unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in items:
        if key in out:
            raise link.LinkError("duplicate")
        out[key] = value
    return out


def _decode(message: link.Message, body: bytes) -> dict[str, Any]:
    return message.read(json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields))


def _encode(message: link.Message, data: dict[str, Any]) -> bytes:
    body = json.dumps(message.build(**data), ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_BODY:
        raise link.LinkError("too_long")
    return body


def _headers(values: HeaderValues) -> dict[str, str]:
    result = {}
    for name in _SIGNED:
        found = values(name)
        if len(found) != 1:
            raise link.LinkError("headers")
        result[name] = found[0]
    return result


def _sign(secret: link.Secret, platform: str, direction: str, path: str, ts: int, request_id: str,
          body: bytes, *, reply: bool) -> dict[str, str]:
    signature = link.sign(secret, direction=direction, platform=platform, method=METHOD, path=path,
                          ts=ts, request_id=request_id, body=body, reply=reply)
    return {"Content-Type": "application/json", link.HEADER_VERSION: str(link.LINK_VERSION),
            link.HEADER_PLATFORM: platform, link.HEADER_TIME: str(ts), link.HEADER_REQUEST: request_id,
            link.HEADER_SIGNATURE: signature}


class LinkClient:
    """한 번에 한 봉투를 직접 보낸다. 프록시·넘김·자동 재시도를 쓰지 않는다."""

    def __init__(self, platform: str, secret: link.Secret, scheme: str, host: str, port: int | None,
                 direction: str) -> None:
        self.platform, self.secret, self.direction = platform, secret, direction
        self.scheme, self.host, self.port = scheme, host, port
        self.guard = link.OnceGuard()

    def send(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        route = link.ROUTES.get(path)
        if route is None or route.direction != self.direction:
            raise link.LinkError("path")
        body = _encode(route.request, data)
        request_id = uuid.uuid4().hex
        headers = _sign(self.secret, self.platform, route.direction, path, int(time.time()), request_id, body, reply=False)
        connection = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        try:
            host = "localhost" if self.scheme == "unix" else self.host
            with contextlib.closing(connection(host, self.port, timeout=HTTP_TIMEOUT)) as conn:
                try:
                    if self.scheme == "unix":
                        conn.sock = socket.socket(socket.AF_UNIX)
                        conn.sock.settimeout(HTTP_TIMEOUT)
                        conn.sock.connect(self.host)
                    else:
                        conn.connect()
                except OSError:
                    raise link.LinkError("transport", unsent=True) from None
                conn.auto_open = 0  # 여기부터는 다시 연결하지 않는다. 한 번이라도 보냈을 수 있다.
                conn.request(METHOD, path, body=body, headers=headers)
                with conn.getresponse() as response:
                    if (response.status != 200 or len(response.headers.get_all("Content-Type", [])) != 1
                            or response.headers.get_content_type() != "application/json"):
                        raise link.LinkError("http_reply")
                    return self._read_reply(response, path, route, request_id)
        except link.LinkError:
            raise
        except (OSError, http.client.HTTPException):
            raise link.LinkError("transport") from None
        except (ValueError, RecursionError):
            raise link.LinkError("format") from None

    def _read_reply(self, response: http.client.HTTPResponse, path: str, route: link.Route,
                    request_id: str) -> dict[str, Any]:
        headers = _headers(lambda name: response.headers.get_all(name, []))
        if headers[link.HEADER_PLATFORM] != self.platform:
            raise link.LinkError("platform")
        lengths = response.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or (lengths and not lengths[0].isdecimal()):
            raise link.LinkError("headers")
        if lengths and int(lengths[0]) > MAX_BODY:
            raise link.LinkError("too_long")
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise link.LinkError("too_long")
        if lengths and int(lengths[0]) != len(body):
            raise link.LinkError("transport")
        version = int(headers[link.HEADER_VERSION])
        reply_id = headers[link.HEADER_REQUEST]
        link.verify(self.secret, headers[link.HEADER_SIGNATURE], direction=route.reply.direction, platform=self.platform,
                    method=METHOD, path=path, ts=int(headers[link.HEADER_TIME]), request_id=reply_id, body=body,
                    version=version, now=int(time.time()), guard=self.guard, reply=True)
        if reply_id != request_id:
            raise link.LinkError("reply_id")
        if version != link.LINK_VERSION:
            raise link.LinkError("link_version")
        reply = _decode(route.reply, body)
        if version != reply.get("link_version", version):
            raise link.LinkError("header_version")
        return reply


async def read_body(scope: dict[str, Any], receive: Receive, limit: int) -> bytes | None:
    lengths = [v for k, v in scope.get("headers") or [] if k.lower() == b"content-length"]
    if len(lengths) > 1:
        return None
    try:
        declared = int(lengths[0]) if lengths else None
    except ValueError:
        return None
    if declared is not None and (not lengths[0].isdigit() or declared > limit):
        return None
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        chunk = message.get("body", b"")
        if len(body) + len(chunk) > limit:
            return None
        body.extend(chunk)
        if not message.get("more_body"):
            return bytes(body) if declared is None or len(body) == declared else None


async def respond(send: Send, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
    out = {"content-length": str(len(body)), "cache-control": "no-store", "x-content-type-options": "nosniff",
           **{k.lower(): v for k, v in (headers or {}).items()}}
    await send({"type": "http.response.start", "status": status,
                "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in out.items()]})
    await send({"type": "http.response.body", "body": body})


class LinkEndpoint:
    """서명 머리글이 정한 플랫폼과 검사한 요청만 이름으로 등록한 동기 처리 함수에 건넨다."""

    def __init__(self, direction: str, secrets: Mapping[str, link.Secret], *,
                 clock: Callable[[], float] = time.time, journal_ready: Callable[[], bool] = lambda: False) -> None:
        self.direction, self.clock = direction, clock
        self._secrets = dict(secrets)
        self._guards = {platform: link.OnceGuard() for platform in secrets}
        self._handlers: dict[str, Handler] = {}
        self._refusals = Throttle()
        self._journal_ready = journal_ready
        self._needs_journal = {link.FILE_CHANGE.name}

    def register(self, name: str, handler: Handler, *, requires_journal: bool = False) -> None:
        if not any(r.direction == self.direction and r.request.name == name for r in link.ROUTES.values()):
            raise link.LinkError("path")
        if name in self._handlers:
            raise link.LinkError("duplicate")
        if requires_journal:
            self._needs_journal.add(name)
        self._handlers[name] = handler

    def _handler(self, name: str) -> Handler | None:
        if name in self._needs_journal and not self._journal_ready():
            return None
        return self._handlers.get(name)

    @property
    def features(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(r.feature for r in link.ROUTES.values() if self._handler(r.request.name) is not None))

    def _check(self, values: HeaderValues) -> dict[str, str]:
        try:
            headers = _headers(values)
            int(headers[link.HEADER_VERSION])
            int(headers[link.HEADER_TIME])
        except ValueError:
            raise Refused(400, "headers") from None
        if headers[link.HEADER_PLATFORM] not in self._secrets:
            raise Refused(401, "platform")
        return headers

    def handle(self, path: str, values: HeaderValues, body: bytes) -> tuple[bytes, dict[str, str]]:
        return self._handle(path, self._check(values), body)

    def _handle(self, path: str, headers: dict[str, str], body: bytes) -> tuple[bytes, dict[str, str]]:
        route = link.ROUTES.get(path)
        if route is None or route.direction != self.direction:
            raise Refused(404, "path")
        if len(body) > MAX_BODY:
            raise Refused(413, "too_long")
        platform, request_id = headers[link.HEADER_PLATFORM], headers[link.HEADER_REQUEST]
        secret = self._secrets[platform]
        version = int(headers[link.HEADER_VERSION])
        try:
            link.verify(secret, headers[link.HEADER_SIGNATURE], direction=self.direction, platform=platform,
                        method=METHOD, path=path, ts=int(headers[link.HEADER_TIME]), request_id=request_id,
                        body=body, version=version, now=int(self.clock()), guard=self._guards[platform])
        except link.LinkError as e:
            raise Refused(401, e.reason) from None
        if version != link.LINK_VERSION and route.request is not link.STATE_REPORT:
            raise Refused(409, "link_version")
        handler = self._handler(route.request.name)
        if handler is None:
            raise Refused(501, "unsupported")
        try:
            data = _decode(route.request, body)
        except (ValueError, RecursionError):
            raise Refused(400, "format") from None
        if data.get("platform", platform) != platform or data.get("link_version", version) != version:
            raise Refused(400, "mismatch")
        try:
            wire = _encode(route.reply, handler(platform, data))
            return wire, _sign(secret, platform, route.reply.direction, path, int(self.clock()), request_id, wire, reply=True)
        except Refused:
            raise
        except Exception as exc:
            log.error("제어 요청을 처리할 수 없습니다: %s", type(exc).__name__,
                      extra={"event": "link_handler_failed", "reason": type(exc).__name__})
            raise Refused(500, "handler") from None

    def _log_refusal(self, reason: str) -> None:
        skipped = self._refusals.take(reason)
        if skipped is not None:
            log.warning("제어 요청을 받지 않았습니다: %s (그사이 적지 않은 것 %d건)", reason, skipped,
                        extra={"event": "link_control_refused", "reason": reason, "count": skipped})

    async def serve(self, scope: dict[str, Any], receive: Receive, send: Send, *,
                    timeout: float = BODY_TIMEOUT, refused: Callable[[str], None] | None = None) -> None:
        record = refused or self._log_refusal
        path = scope["path"]
        route = link.ROUTES.get(path)
        if (route is None or route.direction != self.direction or scope["method"] != METHOD
                or scope.get("query_string") or (scope.get("raw_path") or path.encode()) != path.encode()):
            record("path")
            return await respond(send, 404)
        raw = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope.get("headers") or []]

        def values(name: str) -> list[str]:
            return [v for k, v in raw if k == name.lower()]

        types = values("content-type")
        if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
            record("content_type")
            return await respond(send, 400)
        try:
            headers = self._check(values)
            try:
                body = await asyncio.wait_for(read_body(scope, receive, MAX_BODY), timeout=timeout)
            except TimeoutError:
                record("body_timeout")
                return await respond(send, 408, headers={"connection": "close"})
            if body is None:
                record("too_long")
                return await respond(send, 413)
            wire, out = await asyncio.to_thread(self._handle, path, headers, body)
        except Refused as e:
            if e.status != 500:
                record(e.reason)
            return await respond(send, e.status)
        await respond(send, 200, wire, out)
