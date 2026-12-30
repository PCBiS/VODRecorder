"""허브에 물린 플랫폼의 바깥 관문.

허브에 물린 플랫폼은 허브가 서명해 넘긴 요청만 받는다. 이 미들웨어가 앱의 맨 바깥에서(정적 파일 마운트까지 감싸서) 돈다.
순서: 무서명 예외(`GET /internal/health`) → 내부 제어 접점 분기 → 넘김 머리글이 각각 하나인지 → 한도 안에서 본문 모두 받기 → 서명·시각·순번
→ 신원 읽기 → 본문을 앱에 다시 내주기. 서명을 통과하기 전에는 앱의 어떤 코드도 돌지 않는다.

Host·같은 출처·세션·CSRF·접근 키 확인은 허브가 끝냈다. 여기서는 보지 않는다(허브는 안쪽 이름으로 부른다).
받지 않을 때는 전용 표지(`X-VR-Link-Refused`)를 단 403으로 답한다. 본문 시간 초과는 408, 크기 초과는 413이다.
허브는 크기 초과를 빼고 502로 바꾼다(로그인으로 넘기지 않는다).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

from ..core import link
from ..core.link_http import BODY_TIMEOUT, LinkEndpoint
from ..core.quietlog import Throttle

log = logging.getLogger("live_recorder.web.hubgate")

HEALTH_PATH = "/internal/health"
HEADER_REFUSED = link.HEADER_REFUSED
REFUSED_STATUS = 403
IDENTITY_KEY = "hub_identity"   # scope["state"]에 싣는 이름(request.state.hub_identity)
REFUSED_TEXT = "허브를 거치지 않은 요청은 받지 않습니다"

_SIGNED = (link.HEADER_VERSION, link.HEADER_PLATFORM, link.HEADER_TIME, link.HEADER_BOOT, link.HEADER_SEQ,
           link.HEADER_IDENTITY, link.HEADER_SIGNATURE)
_SIGNED_LOWER = tuple(name.lower().encode("ascii") for name in _SIGNED)

Send = Callable[[dict[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[dict[str, Any]]]


class _Refuse(Exception):
    def __init__(self, reason: str, status: int = REFUSED_STATUS) -> None:
        self.reason, self.status = reason, status


class HubGate:
    def __init__(self, app: Any, *, secret: link.Secret, platform: str, limit: int, per_path: dict[str, int] | None = None,
                 clock: Callable[[], float] = time.time, endpoint: LinkEndpoint | None = None) -> None:
        self.app, self.secret, self.platform = app, secret, platform
        self.limit, self.per_path = limit, dict(per_path or {})
        self.clock = clock
        self.endpoint = endpoint
        # 이 프로세스가 뜨기 전에 서명된 요청은 받지 않는다(다시 뜨며 잃은 순번 기억의 틈을 막는다)
        self.guard = link.ForwardGuard(not_before=link.accept_from(clock()))
        self._quiet = Throttle()

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            # 웹소켓 같은 다른 연결은 서명을 실을 자리가 없다. 받지 않는다
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope["path"] == HEALTH_PATH and scope["method"] in ("GET", "HEAD"):
            # 컨테이너 헬스체크용. DB도 엔진도 보지 않고, 살아 있다는 것 말고는 아무것도 알리지 않는다
            return await self._respond(send, 200, b"" if scope["method"] == "HEAD" else b'{"ok": true}')
        try:
            path = scope["path"]
            if path == "/internal" or path.startswith("/internal/"):
                route = link.ROUTES.get(path)
                if self.endpoint is None or route is None or route.direction != link.HUB_TO_PLATFORM:
                    raise _Refuse("headers")
                return await self.endpoint.serve(scope, receive, send, timeout=BODY_TIMEOUT)
            identity, body = await self._admit(scope, receive)
        except _Refuse as e:
            skipped = self._quiet.take(e.reason)
            if skipped is not None:
                log.warning("허브의 서명이 없는 요청을 받지 않았습니다: %s (그사이 적지 않은 것 %d건)", e.reason, skipped,
                            extra={"event": "hub_gate_refused", "reason": e.reason})
            text = json.dumps({"error": REFUSED_TEXT, "code": "link_refused"}, ensure_ascii=False).encode("utf-8")
            headers = {HEADER_REFUSED: e.reason}
            if e.status == 408:
                headers["connection"] = "close"
            return await self._respond(send, e.status, text, headers)
        scope.setdefault("state", {})[IDENTITY_KEY] = identity
        handed = False

        async def body_once() -> dict[str, Any]:
            nonlocal handed
            if not handed:
                handed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()  # 그 뒤는 끊김 알림만 온다(흘려 보내는 응답이 이것을 듣는다)

        await self.app(scope, body_once, send)

    async def _admit(self, scope: dict[str, Any], receive: Receive) -> tuple[dict[str, Any], bytes]:
        found: dict[bytes, list[bytes]] = {name: [] for name in _SIGNED_LOWER}
        declared: list[bytes] = []
        for name, value in scope.get("headers") or []:
            if name in found:
                found[name].append(value)
            elif name == b"content-length":
                declared.append(value)
        if any(len(values) != 1 for values in found.values()):
            raise _Refuse("headers")
        try:
            version, platform, ts_text, boot, seq_text, identity, signature = (
                found[name][0].decode("ascii") for name in _SIGNED_LOWER)
            ts, seq = int(ts_text), int(seq_text)
            version_number = int(version)
        except (UnicodeDecodeError, ValueError):
            raise _Refuse("headers") from None
        if platform != self.platform:
            raise _Refuse("platform")  # 다른 플랫폼 앞으로 서명된 요청
        limit = self.per_path.get(scope["path"], self.limit)
        try:
            if len(declared) > 1 or (declared and int(declared[0]) > limit):
                raise _Refuse("too_large", 413)
        except ValueError:
            raise _Refuse("headers") from None
        chunks, size = [], 0
        try:
            async with asyncio.timeout(BODY_TIMEOUT):
                while True:
                    message = await receive()
                    if message["type"] != "http.request":
                        raise _Refuse("disconnected")
                    chunk = message.get("body", b"")
                    size += len(chunk)
                    if size > limit:
                        raise _Refuse("too_large", 413)
                    chunks.append(chunk)
                    if not message.get("more_body"):
                        break
        except TimeoutError:
            raise _Refuse("body_timeout", 408) from None
        body = b"".join(chunks)
        # 서명은 실제로 받은 경로와 질의 문자열의 바이트에 건다(풀어 쓴 경로가 아니다)
        raw_path = scope.get("raw_path") or scope["path"].encode("utf-8")
        query = scope.get("query_string") or b""
        target = raw_path + (b"?" + query if query else b"")
        try:
            link.verify_forward(self.secret, signature, platform=platform, method=scope["method"], target=target, ts=ts,
                                boot=boot, seq=seq, identity=identity, headers=scope.get("headers") or [], body=body,
                                version=version_number,
                                now=int(self.clock()), guard=self.guard)
            if version_number != link.LINK_VERSION:
                raise link.LinkError("link_version")  # 판이 다른 허브의 요청은 진짜여도 실행하지 않는다
            read = link.unpack_identity(identity)
            if read["prefix"] != f"/p/{self.platform}":
                raise link.LinkError("prefix")  # 허브는 자기 접두만 보낸다. 다른 접두의 신원은 받지 않는다
            return read, body
        except link.LinkError as e:
            raise _Refuse(e.reason) from None

    @staticmethod
    async def _respond(send: Send, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        out = {"content-type": "application/json", "content-length": str(len(body)), "cache-control": "no-store",
               "x-content-type-options": "nosniff", **{k.lower(): v for k, v in (headers or {}).items()}}
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in out.items()]})
        await send({"type": "http.response.body", "body": body})
