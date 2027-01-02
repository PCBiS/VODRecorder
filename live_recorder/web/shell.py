"""웹 서버의 바깥 껍데기: 본문 한도, Host 검사, 같은 출처·CSRF 확인, 보안 머리글, 화면 자산, 서버 설정.

녹화 엔진·저장소·플랫폼을 모른다. 플랫폼 쪽 앱(`app.py`)과 허브 앱(`hub/`)이 함께 쓴다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse

from ..core import secretstore
from ..core.config import ConfigError, check_socket
from . import auth

log = logging.getLogger("live_recorder.web")

UI_DIR = Path(__file__).resolve().parent.parent / "webui"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
STATIC_CACHE_CONTROL = "no-cache"  # 쓸 때마다 서버에 묻는다(저장은 해도 된다)

MAX_BODY = 1024 * 1024  # 요청 본문의 기본 상한(1 MiB)
CONCURRENCY_ENV = "LIVE_RECORDER_MAX_CONNECTIONS"  # 동시 연결·요청 상한(uvicorn limit_concurrency)
DEFAULT_CONCURRENCY = 200


_HUB_LIST = re.compile(r"const\s+HUB_ROOT_PATHS\s*=\s*(\[[^\]]*\])")


def hub_root_paths(ui_dir: Path = UI_DIR) -> tuple[str, ...]:
    """허브 뿌리에서 받는 주소(로그인·첫 설정·세션·계정·접근 키)의 앞머리 목록. 화면 스크립트(`boot.js`)의 한 줄이 정본이다:
    화면의 도우미, 화면 문서의 접두 붙이기, 허브의 경로 표가 이 목록 하나를 본다."""
    boot_js = ui_dir / "boot.js"
    if not boot_js.is_file():
        return ()
    match = _HUB_LIST.search(boot_js.read_text(encoding="utf-8"))
    if not match:
        raise ValueError("boot.js에서 HUB_ROOT_PATHS 목록을 찾지 못했습니다")
    return tuple(json.loads(match.group(1)))


def is_hub_root(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == base or path.startswith((base + "/", base + "?", base + "#")) for base in roots)


def concurrency_limit() -> int:
    raw = os.environ.get(CONCURRENCY_ENV, "").strip()
    if not raw:
        return DEFAULT_CONCURRENCY
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{CONCURRENCY_ENV}는 정수입니다") from None
    if value < 20:
        raise ConfigError(f"{CONCURRENCY_ENV}는 20 이상입니다(화면·다운로드·API를 함께 쓰면 연결이 여럿 열립니다)")
    return value


HOSTS_ENV = "LIVE_RECORDER_ALLOWED_WEB_HOSTS"  # 받을 Host 이름(쉼표 구분). 비면 모두 받는다


def allowed_web_hosts() -> tuple[str, ...]:
    raw = os.environ.get(HOSTS_ENV, "")
    return tuple(h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip())


def host_allowed(host_header: str | None, allowed: tuple[str, ...]) -> bool:
    """Host 머리글 검사(DNS 리바인딩 막기). 목록이 비면 모두, IP 주소와 localhost는 늘 받는다."""
    if not allowed:
        return True
    import ipaddress

    host = (host_header or "").strip().lower()
    if host.startswith("["):  # [IPv6]:포트
        name = host[1:host.find("]")] if "]" in host else ""
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    name = name.rstrip(".")
    if not name:
        return False
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name in allowed


TOO_LARGE = "요청 본문이 너무 큽니다"


class BodyLimit:
    """요청 본문 크기 상한. 본문을 읽기 전에 Content-Length를 보고, 길이를 밝히지 않은(chunked) 본문은 받은 양을 세다가
    넘으면 끊는다. 넘으면 413. 관문(guard)보다 바깥에서 돈다."""

    def __init__(self, app, limit: int = MAX_BODY, per_path: dict[str, int] | None = None):
        self.app, self.limit, self.per_path = app, limit, dict(per_path or {})

    def limit_for(self, path: str) -> int:
        """이 경로의 본문 상한. 허브가 경로로 상한을 달리 정할 때 바꿔 쓴다."""
        return self.per_path.get(path, self.limit)

    async def _reject(self, send) -> None:
        body = json.dumps({"error": TOO_LARGE, "detail": TOO_LARGE, "code": "too_large"}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = self.limit_for(scope.get("path", ""))
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        return await self._reject(send)
                except ValueError:
                    return await self._reject(send)
        received = 0
        state = {"started": False, "rejected": False}
        shared = scope.setdefault("state", {})   # 안쪽 앱의 `request.state`. 접근 키 기록이 실제로 나간 413을 적게 한다

        async def counted():
            nonlocal received
            if state["rejected"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    # 넘으면 곧바로 413을 보내고 연결을 끊은 것으로 알린다(앱이 그 뒤에 보내는 응답은 버린다)
                    if not state["started"]:
                        state["rejected"] = shared["body_too_large"] = True
                        await self._reject(send)
                    return {"type": "http.disconnect"}
            return message

        async def tracked(message):
            if state["rejected"]:
                return
            if message.get("type") == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, counted, tracked)
        except Exception:
            if not state["rejected"]:
                raise


class UIStaticFiles(StaticFiles):
    """화면 자산(`/static/`). 빌드가 파일 시각을 고정하므로 Starlette 기본 ETag(수정 시각·크기)로는
    크기가 같은 채 내용만 바뀐 파일을 가려내지 못한다. ETag를 내용의 SHA-256으로 만들고, 304는 ETag가 같을 때만 준다
    (If-Modified-Since만 온 요청에는 늘 새 내용을 준다). 파일이 작아서 요청마다 다시 계산한다."""

    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result)
        with open(full_path, "rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        response.headers["etag"] = f'"{digest[:32]}"'
        response.headers["cache-control"] = STATIC_CACHE_CONTROL
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response

    def is_not_modified(self, response_headers: Headers, request_headers: Headers) -> bool:
        if not request_headers.get("if-none-match"):
            return False  # 시각 비교(If-Modified-Since)는 쓰지 않는다. 시각이 빌드마다 같다
        return super().is_not_modified(response_headers, request_headers)


def content_security_policy() -> str:
    """썸네일은 브라우저가 직접 부른다. CDN이 예고 없이 바뀌므로 그림만 https 어디서나 받는다
. 스크립트·스타일·요청은 그대로 이 서버뿐이다."""
    return ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


HSTS_ENV = "LIVE_RECORDER_HSTS"
HSTS_VALUE = "max-age=31536000; includeSubDomains"
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"


def request_path(request: Request) -> str:
    """접근 제어·권한 판정에 쓰는 경로. ASGI scope의 path를 기준으로 삼는다."""
    return request.scope.get("path", request.url.path)


def hsts_enabled() -> bool:
    return os.environ.get(HSTS_ENV, "").strip() == "1"


def _digest_equal(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


async def same_origin(request: Request, trusted_proxies: Callable[[], Awaitable[tuple[str, ...]]]) -> bool:
    """Origin을 이 서버의 Host와 견준다. 신뢰할 프록시에서 온 요청이고 X-Forwarded-Host가 있으면
    그 값(마지막 값)과 견준다. 그 밖의 요청에서는 X-Forwarded-Host를 읽지 않는다.
    직접 HTTPS이거나 신뢰 프록시의 X-Forwarded-Proto 값이 정확히 1개(https)일 때만 Origin의 https:// 스킴을 요구한다."""
    site = request.headers.get("sec-fetch-site")
    if site and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin:
        if origin == "null":
            # Referrer-Policy: no-referrer 환경에서 브라우저가 같은 출처 <form> 제출에 Origin: null과 Sec-Fetch-Site: same-origin을 보낸다
            return site == "same-origin"
        forwarded_hosts = auth.forwarded_values(request, "x-forwarded-host")
        forwarded_protos = auth.forwarded_values(request, "x-forwarded-proto")
        trusted_peer = False
        if forwarded_hosts or (request.url.scheme != "https" and forwarded_protos):
            trusted_peer = auth.is_trusted_peer(request, await trusted_proxies())
        host = request.headers.get("host", "")
        if forwarded_hosts and trusted_peer:
            host = forwarded_hosts[-1]
        scheme, sep, rest = origin.partition("://")
        origin_host = rest if sep else origin
        if origin_host.lower() != host.lower():
            return False
        external_https = request.url.scheme == "https" or (
            trusted_peer and len(forwarded_protos) == 1 and forwarded_protos[0].lower() == "https"
        )
        if external_https and (not sep or scheme.lower() != "https"):
            return False
    return True


def form_csrf_tokens(raw: bytes) -> list[str]:
    """폼 본문(`application/x-www-form-urlencoded`)에 든 `csrf_token` 값 전부."""
    return parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).get("csrf_token") or []


def is_form(request: Request) -> bool:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    return ctype == "application/x-www-form-urlencoded"


async def has_valid_csrf(request: Request, expected: str, form_paths: tuple[str, ...] = ()) -> bool:
    if _digest_equal(request.headers.get("x-csrf-token", ""), expected):
        return True
    # 숨은 폼 제출(브라우저 기본 다운로드)은 헤더 대신 폼 필드의 CSRF 토큰을 보낸다
    if request.method == "POST" and request_path(request) in form_paths and is_form(request):
        tokens = form_csrf_tokens(await request.body())
        return len(tokens) == 1 and _digest_equal(tokens[0], expected)
    return False


def install_error_handlers(app, bad_request: tuple[type[Exception], ...] = ()) -> None:
    """공통 오류 형식: {"error": 문장}. bad_request에 더한 예외도 400으로 낸다."""

    async def as_bad_request(request: Request, exc: Exception):
        return JSONResponse({"error": str(exc)}, status_code=400)

    for kind in (*bad_request, ConfigError, secretstore.AccountError):
        app.add_exception_handler(kind, as_bad_request)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        """입력 검사 오류. 보낸 값(input)은 되돌려 주지 않는다(비밀번호·쿠키가 응답에 실리지 않게)."""
        errors = [{"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(RecursionError)
    async def too_deep(request: Request, exc: Exception):
        return JSONResponse({"error": "입력의 구조가 너무 깊습니다", "code": "too_deep"}, status_code=400)

    @app.exception_handler(secretstore.SecretFileError)
    async def broken_secret(request: Request, exc: Exception):
        log.error("비밀 파일을 읽지 못함", extra={"event": "secret_file_broken"})
        return JSONResponse({"error": str(exc), "code": "secret_file_broken"}, status_code=500)


def harden(response: Response, csp: str, *, keep_cache: bool, request: Request | None = None,
           trusted_proxies: tuple[str, ...] = ()) -> Response:
    """모든 응답에 붙이는 보안 머리글. 화면 문서·API는 저장하지 않는다(`keep_cache`면 응답이 정한 값을 둔다)."""
    response.headers["Content-Security-Policy"] = csp
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = PERMISSIONS_POLICY
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if hsts_enabled() and request is not None and auth.request_is_https(request, trusted_proxies):
        response.headers["Strict-Transport-Security"] = HSTS_VALUE
    if not keep_cache:
        response.headers["Cache-Control"] = "no-store"
    return response


def server_config(app, host: str, port: int, *, attached: bool = False):
    import uvicorn

    uds = os.environ.get("LIVE_RECORDER_LINK_SOCKET")
    if uds is not None:
        if not attached:
            raise ConfigError("접점 소켓은 허브에 물린 플랫폼에서만 쓸 수 있습니다")
        check_socket(uds)
    return uvicorn.Config(app, host=host, port=port, uds=uds, log_config=None, access_log=False,
                          timeout_graceful_shutdown=5, server_header=False,
                          limit_concurrency=concurrency_limit(),  # 동시 연결 상한(넘으면 503)
                          proxy_headers=False)  # 전달 머리글은 앱이 신뢰 프록시 설정으로만 본다
