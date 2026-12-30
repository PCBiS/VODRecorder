"""허브가 `/p/<플랫폼>/…` 요청을 플랫폼으로 넘기는 쪽.

허브 관문(`webapp.to_platform`)이 보낸 이를 정한 뒤 `ctx.forward`로 부른다. 여기서는 그 요청을 서명해 플랫폼의 안쪽 주소로
보내고, 응답을 흘려 보낸다. 신뢰 경계라서 다음을 지킨다.

- 요청 머리글은 허용 목록만 가고(`Cookie`·`Authorization`·`X-CSRF-Token`·`X-Forwarded-*`·바깥의 `X-VR-*`는 가지 않는다),
  응답 머리글도 허용 목록만 돌아온다(`Set-Cookie`·`Location`과 접점 머리글은 바깥에 닿지 않는다).
- 서명은 실제로 보내는 경로와 질의 문자열의 바이트에 건다. 보낼 바이트가 기대한 것과 다르면 보내지 않는다.
- 플랫폼의 응답은 압축을 풀지 않은 바이트 그대로 조각 단위로 흘린다. 응답 객체가 끝날 때(끊김·실패 포함) 연결을 돌려준다.
- HTTP 클라이언트는 쿠키를 저장하지 않는다(플랫폼이 심은 것이 다음 요청에 실리지 않게).
- 읽지 않는 받는 쪽과 도중에 끊긴 플랫폼은 응답을 끝내지 않고 끊는다(잘린 채 끝난 척하지 않는다). 예외 문장은 로그에 남기지 않는다.
- 재시도는 하지 않는다(같은 서명은 받는 쪽이 거부한다).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
import zipfile
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, AsyncIterator, Callable, Iterable, Mapping

import anyio
import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from ..core import link
from ..core.quietlog import Throttle
from ..web import auth, keyauth, shell
from .context import HubContext

log = logging.getLogger("live_recorder.hub.forward")

PREFIX = "/p/"
BODY_LIMIT = 2 * 1024 * 1024        # `/p/`로 시작하는 경로의 요청 본문 상한. 그 밖은 `shell.MAX_BODY`
MAX_CONNECTIONS = 32                # 플랫폼 하나로 가는 동시 연결 수
MAX_KEEPALIVE = 8
KEEPALIVE_EXPIRY = 2.0              # 플랫폼 서버의 유지 시간(기본 5초)보다 짧게: 상대가 닫는 순간의 요청이 깨지지 않게
TIMEOUT = httpx.Timeout(connect=3.0, read=300.0, write=30.0, pool=2.0)
LOG_INTERVAL = 60.0
SEND_TIMEOUT = 60.0                 # 받는 쪽에 조각 하나를 보내는 데 기다리는 시간. 넘으면 끊고 플랫폼 연결을 돌려준다
RETRY_AFTER = "2"
BODY_TIMEOUT = 30.0                 # `/p/` 요청의 본문을 다 받는 데 주는 시간. 넘으면 408이고 넘기지 않는다

METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
BODY_METHODS = ("POST", "PUT", "PATCH")
# 요청: 이 머리글만 넘기고 서명에 묶는다. `Content-Length`는 버퍼한 본문에서 httpx가 정한다(요청자의 값을 베끼지 않는다)
REQUEST_HEADERS = link.FORWARD_HEADERS
# 응답: 이 머리글만 돌려준다. 접점 머리글 둘(차감 종류·경로 꼴)은 접근 키 요청에서만 싣고 허브 관문이 읽고 뗀다
RESPONSE_HEADERS = ("content-type", "content-length", "content-encoding", "content-disposition", "content-range",
                    "content-language", "etag", "last-modified", "cache-control", "accept-ranges", "retry-after")
_LINK_RESPONSE_HEADERS = (link.HEADER_CHARGE.lower(), link.HEADER_ROUTE.lower())
_REFUSED = link.HEADER_REFUSED.lower().encode("ascii")
# 플랫폼 관문이 알리는 거부 까닭. 그 밖의 값은 `other`로 줄여 적는다(받은 값을 로그에 그대로 싣지 않는다)
REFUSAL_REASONS = frozenset({"headers", "platform", "signature", "time", "reused", "boot", "too_large", "link_version",
                             "body_timeout", "disconnected", "identity", "prefix"})

ZIP_FORM = "/api/files/download-zip"
CSRF_FIELD = b"csrf_token"
FORM_TYPE = "application/x-www-form-urlencoded"

WAITING = "이 플랫폼이 아직 허브에 연결되지 않았습니다. 잠시 뒤 다시 시도해 주십시오"
VERSION_MISMATCH = "플랫폼과 허브의 판이 맞지 않습니다"
BAD_TARGET = "요청 주소를 플랫폼에 그대로 전할 수 없습니다"
REFUSED = "플랫폼이 허브의 요청을 받지 않았습니다"
REDIRECT = "플랫폼이 다른 주소로 넘기려 했습니다. 허브에서는 열 수 없습니다"
UNREACHABLE = "플랫폼에 연결하지 못했습니다"
BUSY = "플랫폼으로 가는 연결이 모자랍니다. 잠시 뒤 다시 시도해 주십시오"
CLOSED = "허브가 멈추는 중입니다"
BAD_METHOD = "이 방식은 플랫폼으로 넘기지 않습니다"
DUPLICATE_HEADER = "같은 이름의 머리글이 둘 이상입니다"
DISCONNECTED = "요청을 끝까지 받지 못했습니다"
ABANDONED = "응답을 기다리던 쪽이 연결을 끊어 요청을 그만두었습니다"
BODY_SLOW = "요청 본문을 제때 받지 못했습니다. 다시 시도해 주십시오"
COOKIE_BLOCKED = "요청에 쿠키가 섞여 보내지 않았습니다"
UNAUTHORIZED = "플랫폼이 로그인을 요구했습니다. 허브에서는 열 수 없습니다"
BAD_STATUS = "플랫폼의 응답을 전할 수 없습니다"


def error(status: int, code: str, text: str, headers: Mapping[str, str] | None = None, *,
          keyed: bool = False, state: str | None = None) -> JSONResponse:
    """허브가 스스로 만드는 오류 답. 저장하지 않게 하는 머리글은 허브 관문이 붙인다.
    접근 키 요청(`keyed`)은 키 요청의 꼴(`detail`)이다. 상태 코드와 `code`는 어느 쪽이나 같다."""
    payload = {"detail" if keyed else "error": text, "code": code}
    if state is not None:
        payload["state"] = state
    return JSONResponse(payload, status_code=status, headers=dict(headers or {}))


def body_timeout(keyed: bool = False) -> JSONResponse:
    """본문이 제때 오지 않았다. 남은 본문을 기다리지 않게 연결을 닫는다."""
    return error(408, "body_timeout", BODY_SLOW, {"Connection": "close"}, keyed=keyed)


async def receive_body(request: Request, keyed: bool = False) -> Response | None:
    """요청 본문을 제한 시간 안에 모두 받는다(받은 것은 요청 객체가 쥔다). 받지 못했으면 낼 오류 답을 돌려준다."""
    with anyio.move_on_after(BODY_TIMEOUT):
        try:
            await request.body()
        except ClientDisconnect:
            return error(400, "disconnected", DISCONNECTED, keyed=keyed)
        return None
    return body_timeout(keyed)


async def _cancel_on_disconnect(receive: Receive, scope: anyio.CancelScope) -> None:
    """본문을 다 받은 뒤의 `receive`에서 받는 쪽의 끊김을 기다려 scope를 취소한다.
    끊김이 아닌 것이 오면 그만둔다(되풀이해 읽지 않는다)."""
    if (await receive())["type"] == "http.disconnect":
        scope.cancel()


class RelayAborted(Exception):
    """응답을 끝내지 않고 끊는다. 까닭 이름만 가진다(주소·예외 문장을 싣지 않는다)."""


class RelayResponse(StreamingResponse):
    """플랫폼의 응답을 전하는 응답. 업스트림 닫기를 쥔다.

    제너레이터의 `finally`는 한 번도 돌지 않았으면 실행되지 않는다(본문 없는 응답, 응답을 시작하기 전의 끊김).
    그래서 응답 객체가 `__call__`의 `try/finally`에서 직접 닫는다. 받는 쪽이 도중에 끊어도 취소된 상태에서 닫는다.
    """

    def __init__(self, content: AsyncIterator[bytes] | Iterable[bytes], status_code: int = 200,
                 headers: Iterable[tuple[bytes, bytes]] = (), upstream: httpx.Response | None = None,
                 on_stall: Callable[[], None] | None = None) -> None:
        super().__init__(content, status_code=status_code)
        self.raw_headers = list(headers)
        self._upstream = upstream
        self._on_stall = on_stall

    async def stream_response(self, send: Send) -> None:
        """끊어야 하면 마지막 본문 알림 없이 돌아온다. 서버는 끝나지 않은 응답의 연결을 닫는다."""
        async def timed(message: Message) -> None:
            try:
                with anyio.fail_after(SEND_TIMEOUT):
                    await send(message)
            except TimeoutError:
                if self._on_stall is not None:
                    self._on_stall()
                raise RelayAborted("SendTimeout") from None

        try:
            await super().stream_response(timed)
        except RelayAborted:
            return

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """업스트림 연결을 돌려준다. 여러 번 불러도 한 번만 닫는다."""
        upstream, self._upstream = self._upstream, None
        with anyio.CancelScope(shield=True):
            try:
                closer = getattr(self.body_iterator, "aclose", None)
                if closer is not None:
                    await closer()
            finally:
                if upstream is not None:
                    await upstream.aclose()


async def discard(response: Any) -> None:
    """응답을 보내지 못하게 되었을 때 넘기기가 쥔 연결을 돌려준다."""
    if isinstance(response, RelayResponse):
        await response.aclose()


async def _nothing() -> AsyncIterator[bytes]:
    return
    yield b""


class PlatformBodyLimit(shell.BodyLimit):
    """허브의 본문 상한. `/p/`로 시작하는 경로만 넘길 본문이라 더 크게 받는다. 넘으면 허브가 413을 낸다(저장하지 않는다)."""

    def limit_for(self, path: str) -> int:
        return BODY_LIMIT if path.startswith(PREFIX) else super().limit_for(path)

    async def _reject(self, send: Send) -> None:
        body = json.dumps({"error": shell.TOO_LARGE, "detail": shell.TOO_LARGE, "code": "too_large"},
                          ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})


_BARE_PLATFORM = re.compile(r"/p/([a-z][a-z0-9_]{0,31})\Z")


def slash_redirect(request: Request, peers: Mapping[str, Any]) -> Response | None:
    """`/p/<플랫폼>`(끝 빗금 없음)의 GET·HEAD는 `/p/<플랫폼>/`로 308(질의 문자열 유지). 없는 플랫폼이면 None."""
    if request.method not in ("GET", "HEAD"):
        return None
    try:
        match = _BARE_PLATFORM.match((request.scope.get("raw_path") or b"").decode("ascii"))
    except UnicodeDecodeError:
        return None
    query = request.scope.get("query_string") or b""
    if match is None or match.group(1) not in peers or any(c <= 0x20 or c >= 0x7F for c in query):
        return None
    where = f"{PREFIX}{match.group(1)}/" + ("?" + query.decode("latin-1") if query else "")
    return Response(status_code=308, headers={"Location": where})


def strip_form_token(body: bytes) -> bytes:
    """폼 본문에서 `csrf_token` 필드만 뺀다. 순서와 나머지 필드의 바이트는 그대로 둔다(다시 인코딩하지 않는다)."""
    from urllib.parse import unquote_to_bytes

    kept = [part for part in body.split(b"&")
            if unquote_to_bytes(part.partition(b"=")[0].replace(b"+", b" ")) != CSRF_FIELD]
    return b"&".join(kept)


class Forwarder:
    """플랫폼마다 `httpx.AsyncClient` 하나로 넘긴다. `ctx.forward`에 꽂는다."""

    def __init__(self, ctx: HubContext, *, max_connections: int = MAX_CONNECTIONS, boot: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.ctx = ctx
        self.max_connections = max_connections
        self.transport = transport                          # 시험이 앱을 직접 물릴 때만 준다
        self.boot = boot or link.new_boot(time.time_ns())   # 허브 프로세스에 하나
        self.clock = time.time
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._seq: dict[str, int] = {}                      # 순번은 플랫폼마다 따로 센다
        self._refusals = Throttle(LOG_INTERVAL)
        self._failures = Throttle(LOG_INTERVAL)
        self._closed = False

    # --- 연결 ---------------------------------------------------------------------------------------------------------

    def _client(self, platform: str) -> httpx.AsyncClient:
        client = self._clients.get(platform)
        if client is None:
            peer = self.ctx.peers[platform]
            limits = httpx.Limits(max_connections=self.max_connections, max_keepalive_connections=MAX_KEEPALIVE,
                                  keepalive_expiry=KEEPALIVE_EXPIRY)
            transport = self.transport
            if peer.scheme == "unix" and transport is None:
                transport = httpx.AsyncHTTPTransport(uds=peer.host, limits=limits, trust_env=False)
            client = httpx.AsyncClient(
                trust_env=False, follow_redirects=False, http2=False, timeout=TIMEOUT, transport=transport, limits=limits,
                cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])))   # 어느 도메인의 쿠키도 담지 않는다
            client.headers.clear()   # httpx가 스스로 붙이는 머리글(User-Agent·Accept·Accept-Encoding·Connection)을 모두 지운다
            self._clients[platform] = client
        return client

    async def aclose(self) -> None:
        self._closed = True
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.aclose()

    # --- 요청 ---------------------------------------------------------------------------------------------------------

    @staticmethod
    def _request_headers(request: Request) -> list[tuple[bytes, bytes]] | None:
        """허용 목록의 머리글. 같은 이름이 둘이면 None."""
        out: list[tuple[bytes, bytes]] = []
        seen: set[str] = set()
        for name, value in request.scope.get("headers") or []:
            lowered = name.decode("latin-1").lower()
            if lowered not in REQUEST_HEADERS:
                continue
            if lowered in seen:
                return None
            seen.add(lowered)
            out.append((lowered.encode("ascii"), value))
        return out

    def _log_failed(self, platform: str, reason: str) -> None:
        skipped = self._failures.take(f"{platform}:{reason}")
        if skipped is not None:
            log.warning("플랫폼으로 넘기지 못했습니다: %s %s (그사이 적지 않은 것 %d건)", platform, reason, skipped,
                        extra={"event": "hub_forward_failed", "platform": platform, "reason": reason})

    def _refused(self, platform: str, status: int, reason: str, keyed: bool) -> Response:
        reason = reason if reason in REFUSAL_REASONS else "other"
        skipped = self._refusals.take(f"{platform}:{reason}")
        if skipped is not None:
            log.warning("플랫폼이 허브의 요청을 받지 않았습니다: %s %s (그사이 적지 않은 것 %d건)", platform, reason, skipped,
                        extra={"event": "hub_forward_refused", "platform": platform, "reason": reason})
        if status == 413 and reason == "too_large":
            body = json.dumps({"error": shell.TOO_LARGE, "detail": shell.TOO_LARGE, "code": "too_large"},
                              ensure_ascii=False).encode()
            return Response(body, status_code=413, media_type="application/json")
        return error(502, "link_refused", REFUSED, keyed=keyed)   # 로그인으로 넘기지 않는다. 401로 바꾸지도 않는다

    async def prepare(self, request: Request, platform: str, keyed: bool) -> Response | None:
        """넘길 수 있는지 보고 본문을 받는다. 넘길 수 있으면 None, 아니면 낼 오류 답이다.

        접근 키 요청은 진행 중 자리를 잡기 전에 부른다(본문을 천천히 보내는 요청이 자리를 쥐지 않게). `__call__`도 부른다.
        """
        if request.method not in METHODS:
            return error(405, "method_not_allowed", BAD_METHOD, {"Allow": ", ".join(METHODS)}, keyed=keyed)
        if self._request_headers(request) is None:
            return error(400, "duplicate_header", DUPLICATE_HEADER, keyed=keyed)
        shot = self.ctx.receiver.snapshot(platform)
        if shot is None:
            return error(503, "platform_waiting", WAITING, {"Retry-After": RETRY_AFTER}, keyed=keyed)
        if not shot.version_ok or link.FORWARD not in shot.features:
            return error(502, "link_version", VERSION_MISMATCH, keyed=keyed)
        if self._closed:
            return error(503, "shutting_down", CLOSED, keyed=keyed)
        return await receive_body(request, keyed)

    async def __call__(self, request: Request, platform: str, inner: str, identity: dict[str, Any],
                       key: dict[str, Any] | None) -> Response:
        keyed = key is not None
        failed = await self.prepare(request, platform, keyed)
        if failed is not None:
            return failed
        method = request.method
        headers = self._request_headers(request) or []
        peer = self.ctx.peers[platform]
        body = await request.body()
        content_type = next((v for n, v in headers if n == b"content-type"), b"").decode("latin-1")
        if (key is None and method == "POST" and inner == ZIP_FORM
                and content_type.split(";", 1)[0].strip().lower() == FORM_TYPE):
            body = strip_form_token(body)   # 세션의 CSRF 값은 플랫폼에 보내지 않는다

        if self._closed:   # 본문을 받는 사이에 닫기 시작했으면 새 클라이언트를 만들지 않는다
            return error(503, "shutting_down", CLOSED, keyed=keyed)

        # 서명 대상은 플랫폼이 다시 조립하는 식과 같다: 받은 경로 바이트 + (질의가 있으면 `?` + 질의 바이트)
        query = request.scope.get("query_string") or b""
        target = inner.encode("ascii") + (b"?" + query if query else b"")
        client = self._client(platform)
        url = peer.origin + inner + ("?" + query.decode("latin-1") if query else "")
        try:
            built = client.build_request(method, url, headers=headers,
                                         content=body if body or method in BODY_METHODS else None)
        except (httpx.InvalidURL, ValueError, UnicodeError):
            return error(502, "bad_target", BAD_TARGET, keyed=keyed)
        if built.url.raw_path != target:
            return error(502, "bad_target", BAD_TARGET, keyed=keyed)   # httpx가 주소를 다시 인코딩했다: 허브와 플랫폼이 경로를 다르게 읽는다

        if "cookie" in built.headers:
            return error(502, "cookie_blocked", COOKIE_BLOCKED, keyed=keyed)

        seq = self._seq.get(platform, 0) + 1
        self._seq[platform] = seq
        now = int(self.clock())
        try:
            packed = link.pack_identity(identity)
            signature = link.sign_forward(peer.secret, platform=platform, method=method, target=target, ts=now,
                                          boot=self.boot, seq=seq, identity=packed, headers=built.headers.raw,
                                          body=body)
        except link.LinkError as e:
            return error(502, "bad_target" if e.reason == "target" else "link_error", BAD_TARGET, keyed=keyed)
        built.headers[link.HEADER_VERSION] = str(link.LINK_VERSION)
        built.headers[link.HEADER_PLATFORM] = platform
        built.headers[link.HEADER_TIME] = str(now)
        built.headers[link.HEADER_BOOT] = self.boot
        built.headers[link.HEADER_SEQ] = str(seq)
        built.headers[link.HEADER_IDENTITY] = packed
        built.headers[link.HEADER_SIGNATURE] = signature
        # 보낸 뒤에 받는 쪽이 끊으면 플랫폼이 실행했는지 알 수 없다. 실행한 것으로 보고 차감할 종류를 미리 정해 둔다
        abandoned_charge = keyauth.charge_kind(method, inner) if keyed else None
        return await self._send(client, built, platform, keyed, request.receive, abandoned_charge)

    async def export_logs(self, request: Request, platform: str, *, range_key: str, strict: bool,
                          limit: int, seconds: float) -> tuple[io.BytesIO | None, str]:
        """확인한 세션으로 고정된 로그 묶음 경로를 부른다."""
        if getattr(request.state, "session", None) is None:
            return None, "session_required"
        path = "/api/logs/export"
        body = json.dumps({"range": range_key, "strict": strict}, separators=(",", ":")).encode("ascii")
        delivered = False

        async def receive() -> Message:
            nonlocal delivered
            if delivered:
                # 바깥 응답이 브라우저 끊김을 감시하고 이 태스크를 취소한다.
                await asyncio.Event().wait()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        fixed = Request({"type": "http", "method": "POST", "path": path, "query_string": b"",
                         "headers": [(b"content-type", b"application/json")]}, receive)
        data = io.BytesIO()
        accepted = False
        try:
            with anyio.fail_after(seconds):
                settings = await self.ctx.current_settings()
                identity = {"auth": "session", "prefix": f"/p/{platform}",
                            "client": auth.client_address(request, settings.trusted_proxies)[:64]}
                response = await self(fixed, platform, path, identity, None)
                try:
                    if response.status_code != 200 or not isinstance(response, RelayResponse):
                        return None, f"http_{response.status_code}"
                    length = response.headers.get("content-length", "")
                    if length.isascii() and length.isdecimal() and (len(length) > 20 or int(length) > limit):
                        return None, "too_large"
                    async for chunk in response.body_iterator:
                        if isinstance(chunk, str):
                            return None, "invalid_zip"
                        if data.tell() + len(chunk) > limit:
                            return None, "too_large"
                        data.write(chunk)
                finally:
                    await discard(response)
                if not zipfile.is_zipfile(data):
                    return None, "invalid_zip"
                data.seek(0)
            accepted = True
            return data, ""
        except TimeoutError:
            return None, "timeout"
        except (RelayAborted, httpx.TransportError):
            return None, "incomplete"
        finally:
            if not accepted:
                data.close()

    async def _send(self, client: httpx.AsyncClient, built: httpx.Request, platform: str, keyed: bool,
                    receive: Receive, abandoned_charge: str | None = None) -> Response:
        """보내고 응답 머리글을 기다린다. 그동안 받는 쪽이 끊으면 업스트림 요청을 취소하고 연결 자리를 돌려준다.
        플랫폼은 받은 요청을 끝까지 실행할 수 있으므로, 접근 키 요청은 방식과 경로로 정한 종류(`abandoned_charge`)를
        차감한다(끊어서 한도를 피하지 못하게. 플랫폼이 거부했을 요청도 차감된다). 허브 관문은 끊김을 처리 함수의 취소로
        알려 주지 않는다. 응답 머리글이 오면 감시를 끝낸다(본문을 흘리는 동안의 끊김은 `RelayResponse`가 본다)."""
        upstream: httpx.Response | None = None
        waiting = anyio.CancelScope()
        watcher = asyncio.create_task(_cancel_on_disconnect(receive, waiting))
        try:
            try:
                with waiting:
                    upstream = await client.send(built, stream=True)
            finally:
                watcher.cancel()
                await asyncio.wait([watcher])   # 감시가 끝난 뒤에만 나간다(`receive`를 둘이 읽지 않는다)
        except httpx.PoolTimeout:
            self._log_failed(platform, "PoolTimeout")
            return error(503, "platform_busy", BUSY, {"Retry-After": RETRY_AFTER}, keyed=keyed)
        except httpx.TransportError as e:
            self._log_failed(platform, type(e).__name__)
            return error(502, "platform_unreachable", UNREACHABLE, keyed=keyed)
        except BaseException:
            await self._drop(upstream)          # 감시를 끝내는 사이에 이 태스크가 취소되었을 수 있다
            raise
        if upstream is None or waiting.cancel_called:
            await self._drop(upstream)          # 답이 온 것과 끊김이 겹쳤으면 그 답은 전할 곳이 없다
            answer = error(502, "disconnected", ABANDONED, keyed=keyed)
            if abandoned_charge is not None:
                answer.headers[link.HEADER_CHARGE] = abandoned_charge   # 허브 관문이 읽고 뗀다
            return answer
        try:
            return await self._answer(upstream, platform, built.method, keyed)
        except BaseException:
            await self._drop(upstream)
            raise

    @staticmethod
    async def _drop(upstream: httpx.Response | None) -> None:
        if upstream is not None:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()

    async def _answer(self, upstream: httpx.Response, platform: str, method: str, keyed: bool) -> Response:
        status = upstream.status_code
        raw = upstream.headers.raw
        refused = [value for name, value in raw if name.lower() == _REFUSED]
        if refused:
            await upstream.aclose()
            return self._refused(platform, status, refused[0].decode("latin-1")[:64], keyed)
        if status < 200:
            await upstream.aclose()
            return error(502, "bad_status", BAD_STATUS, keyed=keyed)
        if status == 401:   # 인증은 허브가 한다. 전하면 브라우저가 로그인 화면으로 튄다
            await upstream.aclose()
            return error(502, "platform_unauthorized", UNAUTHORIZED, keyed=keyed)
        if 300 <= status < 400 and status != 304:
            await upstream.aclose()
            return error(502, "redirect_blocked", REDIRECT, keyed=keyed)
        allowed = RESPONSE_HEADERS + (_LINK_RESPONSE_HEADERS if keyed else ())
        out: list[tuple[bytes, bytes]] = []
        seen: set[str] = set()
        for name, value in raw:
            lowered = name.decode("latin-1").lower()
            if lowered == "content-length" and status == 204:
                continue
            if lowered in allowed and lowered not in seen:
                seen.add(lowered)
                out.append((lowered.encode("ascii"), value))
        if method == "HEAD" or status in (204, 304):
            await upstream.aclose()   # 본문이 없다. 연결은 바로 돌려준다
            return RelayResponse(_nothing(), status, out)
        return RelayResponse(self._relay(upstream, platform), status, out, upstream,
                             on_stall=lambda: self._log_failed(platform, "SendTimeout"))

    async def _relay(self, upstream: httpx.Response, platform: str) -> AsyncIterator[bytes]:
        """압축을 풀지 않은 바이트를 받은 조각 그대로 흘린다. 플랫폼이 도중에 끊기면 연결을 끊어 알린다(잘린 채 끝난 척하지 않는다).
        httpx의 예외는 그대로 올리지 않는다(예외 문장이 서버의 오류 추적에 실리지 않게)."""
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        except httpx.TransportError as e:
            self._log_failed(platform, type(e).__name__)
            raise RelayAborted(type(e).__name__) from None
