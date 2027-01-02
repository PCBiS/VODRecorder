"""허브의 웹 앱: 로그인·첫 설정·세션·비밀번호, 접근 키 관리, 플랫폼 목록·고르기·동의, `/p/<플랫폼>/…`의 관문.

로그인·첫 설정·접근 키 경로는 역할 없는 실행과 같은 묶음(`web.auth.build`, `web.routes.apikeys.build_keys`)이다.
허브는 플랫폼의 경로 표를 모른다: `/p/<플랫폼>/…`은 누가 보냈는지(세션·보기 전용·접근 키)만 정해 넘기고, 열어도 되는
경로인지는 플랫폼이 판정한다. 상태 보고 받기(`/internal/link/state`)는 이 앱 바깥에서 받는다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, cast

import anyio
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
import httpx
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from .. import NAME_SLOT, PROGRAM_NAME, about
from ..core import apikeys, childenv, link, secretstore, telegram
from ..core.config import HUB_STORED_SETTING_TYPES, ConfigError, Settings
from ..core.extensions import LOGIN, PUBLIC, VIEW
from ..postproc import ASSET_DIR, leftovers
from ..postproc import routes as postproc_routes
from ..web import auth, filesapi, keyauth, shell
from ..web.access import access_level
from ..web.authstate import admit, announce_account_state, create_env_account
from ..web.page import IndexPage
from ..web.routes import apikeys as apikey_routes
from . import archive, docs, forward, keygate, logs
from .context import HubContext
from .dotdirs import HubDotDirs
from .handoffs import HubHandoffs
from .notify import HubNotifier, telegram_allowed_users
from .statelink import PlatformAccess
from .store import ConsentRequired, HubStoreError, UnknownPlatform

log = logging.getLogger("live_recorder.hub")

PREFIX = "/p/"
PLATFORM_PATH = re.compile(r"/p/([a-z][a-z0-9_]{0,31})(/.*)?\Z")
# 넘기지 않는 안쪽 주소: 인코딩된 빗금·역빗금·점·NUL, 역빗금, 빈 마디, 점 마디, 그리고 인코딩할 까닭이 없는 글자
# (영문자·숫자·`-`·`_`·`~`)를 퍼센트 인코딩한 것. 허브와 플랫폼이 경로를 다르게 읽을 틈을 없앤다
_BAD_INNER = re.compile(r"%(?:2[def]|3[0-9]|4[1-9a-f]|5[0-9acf]|6[1-9a-f]|7[0-9ae]|00)|\\|//|/\.{1,2}(/|\Z)", re.IGNORECASE)
# 플랫폼이 알려 주는 경로 꼴(감사 기록에 그대로 적는다)로 받는 모양
ROUTE_SHAPE = re.compile(r"/[A-Za-z0-9/_.{}*-]{0,127}\Z")


def split_platform_path(raw_path: bytes) -> tuple[str, str] | None:
    """받은 그대로의 경로(인코딩을 풀지 않은 바이트)를 (플랫폼, 안쪽 주소)로 가른다. 넘길 수 없는 꼴이면 None."""
    try:
        text = raw_path.decode("ascii")
    except UnicodeDecodeError:
        return None
    m = PLATFORM_PATH.match(text)
    if m is None or m.group(2) is None or _BAD_INNER.search(m.group(2)):
        return None
    if m.group(2) == "/internal" or m.group(2).startswith("/internal/"):
        return None   # 플랫폼의 안쪽 전용 주소(서명 없이 답하는 것이 있다)는 넘기지 않는다
    return m.group(1), m.group(2)
ZIP_FORM = "/api/files/download-zip"  # CSRF 값을 폼 필드로 받는 플랫폼 경로(숨은 폼 제출)
NOT_READY = "이 플랫폼 화면은 아직 허브에서 열 수 없습니다"
NO_PLATFORM = "없는 플랫폼입니다"
OFF_REASONS = {
    "waiting": "아직 플랫폼에서 상태를 보내지 않았습니다.",
    "lost": "플랫폼의 상태 보고가 끊겼습니다.",
    "version": "허브와 플랫폼의 접점 판이 맞지 않습니다.",
    "off": "전역설정 > 플랫폼에서 다시 켤 수 있습니다.",
}
NEED_CONSENT = "이 플랫폼은 고지에 동의해야 켤 수 있습니다"
NOT_REPORTED = "이 플랫폼이 아직 허브에 연결되지 않았습니다. 플랫폼이 뜬 뒤 다시 시도해 주십시오"

# 허브 자신의 경로. 적지 않은 경로는 로그인이 필요하다(기본 거부)
ACCESS: tuple[tuple[str, str, str], ...] = (
    ("GET", "/login", PUBLIC),
    ("GET", "/status", PUBLIC),
    ("GET", "/status/{platform}", PUBLIC),
    ("GET", "/api/mode", PUBLIC),
    ("POST", "/api/login", PUBLIC),
    ("GET", "/static/*", PUBLIC),
    ("HEAD", "/static/*", PUBLIC),
    ("GET", "/", VIEW),
    ("GET", "/setup", VIEW),
    ("POST", "/api/setup", VIEW),
    ("GET", "/api/platforms", VIEW),
)


def no_platform(ctx: HubContext, request: Request) -> JSONResponse:
    """`/p/…`의 404. 접근 키 요청은 키 오류의 꼴이다. 키를 확인하기 전에 답하므로 키가 맞는지는 드러나지 않는다."""
    if ctx.keys is not None and keyauth.bearer_value(request) is not None:
        return forward.error(404, "not_found", NO_PLATFORM, keyed=True)
    return JSONResponse({"error": NO_PLATFORM}, status_code=404)


def strip_link_headers(response: Any) -> Response:
    """플랫폼이 허브에게만 알리는 머리글(차감 종류, 경로 꼴, 거부 표지)은 바깥으로 내보내지 않는다."""
    for name in (link.HEADER_CHARGE, link.HEADER_ROUTE, link.HEADER_REFUSED):
        if name in response.headers:
            del response.headers[name]
    return cast(Response, response)


def relayed(request: Request, response: Any) -> Response:
    """넘기기가 전한 플랫폼의 응답인가를 요청에 적고(그 응답의 `Cache-Control`은 덮지 않는다), 접점 머리글을 뗀다.
    허브가 스스로 만든 답(오류·거부)은 이것이 아니므로 `no-store`가 붙는다."""
    request.state.forwarded = isinstance(response, forward.RelayResponse)
    return strip_link_headers(response)


class EnableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agree: StrictBool = False


class TelegramBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: StrictStr | None = None
    chat_id: StrictStr | None = None


class HubPages(IndexPage):
    """허브의 화면 문서."""

    def __init__(self, postproc: bool = False) -> None:
        scripts = ["/static/views/platforms.js", "/static/views/files.js", "/static/views/log-merge.js",
                   "/static/views/logs.js", "/static/views/settings.js", "/static/views/settings-hub.js"]
        styles: list[str] = []
        fragments = {"fm-roots": "·플랫폼", "export-files": "플랫폼 묶음, "}
        if postproc:
            scripts.append("/static/ext/reencode/reencode.js")
            styles.append("/static/ext/reencode/reencode.css")
            for slot, name in (("reencode-tab", "tab.html"), ("reencode-panel", "panel.html"),
                               ("files-top", "files-top.html"), ("reencode-leftovers", "leftovers.html")):
                fragments[slot] = (ASSET_DIR / "ui" / name).read_text(encoding="utf-8")
        super().__init__(shell.UI_DIR, scripts, styles, fragments, filename="hub.html", role="hub")


def _applied(access: PlatformAccess) -> tuple[bool | None, bool | None]:
    """(적용 대기, 지금 일하는 중). 보고가 없거나 끊겼으면 옛 값을 지금 상태로 보이지 않고 모름(None)이다.

    적용 대기는 허브의 변경 번호가 0보다 큰데 플랫폼이 알린 적용 번호가 그것과 다른 것이다(플랫폼이 아직 받지 못했거나
    거부했다). 일하는 중은 플랫폼이 보고한 `selected`다.
    """
    chosen, shot = access.chosen, access.shot
    if shot is None or access.state in ("waiting", "lost"):
        return None, None
    pending = chosen.number > 0 and shot.report["applied_selection"] != chosen.number
    return pending, bool(shot.report["selected"])


def platform_rows(ctx: HubContext) -> list[dict[str, Any]]:
    rows = []
    for platform in ctx.peers:   # 화면의 순서는 플랫폼 목록 설정에 적은 순서다
        access = ctx.receiver.platform_open(platform)
        chosen = access.chosen
        pending, running = _applied(access)
        rows.append({"id": platform, "name": ctx.store.platform_name(platform), "prefix": f"/p/{platform}", "state": access.state, "open": access.open,
                     "selected": chosen.selected, "chosen": chosen.number > 0, "pending": pending, "running": running,
                     "needs_consent": ctx.store.opt_in(platform), "consented": bool(chosen.consent)})
    return rows


def build_platforms(ctx: HubContext) -> APIRouter:
    r = APIRouter()

    def need(platform: str) -> str:
        if platform not in ctx.peers:
            raise HTTPException(404, NO_PLATFORM)
        return platform

    def row(platform: str) -> dict[str, Any]:
        return next(x for x in platform_rows(ctx) if x["id"] == platform)

    def overall() -> tuple[bool, dict[str, str]]:
        rows = {p: ctx.receiver.platform_open(p) for p in sorted(ctx.peers)}
        ok = all(row.state == "ok" or not row.chosen.selected for row in rows.values())
        return ok, {p: row.state for p, row in rows.items()}

    @r.get("/status")
    async def hub_status() -> JSONResponse:
        # 켜기로 한 플랫폼이 하나라도 정상이 아니면 200을 주지 않는다. 컨테이너가 살아 있는지는 `/status/hub`가 답한다
        ok, states = await ctx.db(overall)
        return JSONResponse({"ok": ok, "role": "hub", "platforms": states}, status_code=200 if ok else 503)

    @r.get("/status/{platform}")
    async def platform_status(platform: str) -> dict[str, Any]:
        need(platform)
        access = await ctx.db(ctx.receiver.platform_open, platform)
        return {"platform": platform, "state": access.state, "selected": access.chosen.selected,
                "pending": _applied(access)[0]}

    @r.get("/api/platforms")
    async def platforms() -> dict[str, Any]:
        return {"platforms": await ctx.db(platform_rows, ctx)}

    @r.post("/api/platforms/{platform}/enable")
    async def enable(platform: str, body: EnableBody | None = None) -> Any:
        """켠다. 고지 동의가 필요한 플랫폼은 동의 기록이 있거나 `agree`가 참이어야 한다. 한 번도 연결되지 않은 플랫폼은 켜지 않는다."""
        need(platform)
        try:
            await ctx.db(ctx.store.choose, platform, True, agree=bool(body and body.agree))
        except ConsentRequired:
            return JSONResponse({"error": NEED_CONSENT, "code": "consent_required"}, status_code=409)
        except UnknownPlatform:
            return JSONResponse({"error": NOT_REPORTED, "code": "not_reported"}, status_code=409)
        log.info("플랫폼을 켰습니다: %s", platform, extra={"event": "hub_platform_selected", "platform": platform})
        return {"platform": await ctx.db(row, platform)}

    @r.post("/api/platforms/{platform}/disable")
    async def disable(platform: str) -> dict[str, Any]:
        need(platform)
        await ctx.db(ctx.store.choose, platform, False)
        log.info("플랫폼을 껐습니다: %s", platform, extra={"event": "hub_platform_unselected", "platform": platform})
        return {"platform": await ctx.db(row, platform)}

    return r


def build_settings(ctx: HubContext) -> APIRouter:
    """허브 설정(알림 15·로그인 3·파일 관리자 6·격리 1·화면 모양 2)과 알림 비밀·시험 전송, 이 서버의 판."""
    r = APIRouter()
    list_keys = {key for key, kind in HUB_STORED_SETTING_TYPES.items() if kind is list}

    def payload() -> dict[str, Any]:
        return {
            "settings": ctx.store.settings(),
            "telegram": telegram.configured(ctx.cfg.telegram_path),
            "events": [{"key": f"notify_{k}", "label": label, "required": required}
                       for k, (label, required) in telegram.EVENTS.items()],
        }

    @r.get("/api/settings")
    async def settings_get() -> dict[str, Any]:
        return cast(dict[str, Any], await ctx.db(payload))

    def check_roots(paths: tuple[str, ...]) -> None:
        """파일 관리자가 보이지 않을 폴더는 저장하지 않는다. 플랫폼 폴더는 늘 보이므로 따로 더하지 않는다."""
        existing = {os.path.realpath(p) for p in ctx.store.settings()["fm_roots"] if os.path.isabs(p)}
        for path in paths:
            is_new = os.path.realpath(path) not in existing
            problem = ctx.desk.reader.root_problem(path, reject_new=is_new) or (
                "플랫폼 폴더와 겹칩니다" if ctx.desk.overlaps_platform(path) else None
            )
            if problem:
                raise ConfigError(f"허용 루트로 쓸 수 없습니다({problem}): {path}")

    @r.patch("/api/settings")
    async def settings_patch(body: dict[str, Any]) -> dict[str, Any]:
        for key, value in body.items():
            if key not in HUB_STORED_SETTING_TYPES:
                raise ConfigError(f"허브의 설정이 아닙니다: {key}")
            if value is None or isinstance(value, dict) or (isinstance(value, list) and key not in list_keys):
                raise ConfigError(f"값의 형식이 틀립니다: {key}")
        if "fm_roots" in body and ctx.desk is not None:
            await ctx.db(check_roots, Settings.validate("fm_roots", body["fm_roots"]))
        try:
            await ctx.db(lambda: ctx.store.set_settings(body, telegram_path=ctx.cfg.telegram_path))
        except HubStoreError as e:
            raise ConfigError(str(e)) from None
        ctx.forget_settings()
        current = await ctx.current_settings()
        if (current.login_limit_enabled and not ctx.limiter_state["enabled"]) or body.get("login_limit_enabled") is False:
            ctx.limiter.clear()
        ctx.limiter_state["enabled"] = current.login_limit_enabled
        return cast(dict[str, Any], await ctx.db(payload))

    @r.put("/api/notify/secret")
    async def notify_secret_put(body: TelegramBody) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True)

        def work() -> dict[str, bool]:
            current = secretstore.telegram_load(ctx.cfg.telegram_path)
            merged = dict(current)
            for k, v in changes.items():
                if v is not None:
                    merged[k] = v.strip()
            if ctx.store.settings().get("notify_enabled") and not (merged.get("bot_token") and merged.get("chat_id")):
                raise ConfigError("알림이 켜져 있는 동안에는 봇 토큰과 chat_id를 비울 수 없습니다")
            try:
                saved = secretstore.telegram_save(ctx.cfg.telegram_path, changes.get("bot_token"),
                                                  changes.get("chat_id"))
            except ValueError as e:
                raise ConfigError(str(e)) from None
            if ctx.notifier is not None:
                ctx.notifier.target_saved(current, saved)
            return telegram.configured(ctx.cfg.telegram_path)

        return {"telegram": await ctx.db(work)}

    @r.post("/api/notify/test")
    async def notify_test() -> dict[str, Any]:
        if ctx.notifier is not None:
            ok, detail = await ctx.notifier.send_test()
        else:
            async with httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                         follow_redirects=False) as client:
                ok, detail = await telegram.send_test(
                    client, telegram_path=ctx.cfg.telegram_path, api_base=ctx.cfg.telegram_api_base,
                    allow_http=ctx.cfg.allow_http, notify_label=ctx.cfg.notify_label,
                )
        return {"ok": ok, "detail": detail}

    @r.get("/api/about")
    async def about_get() -> dict[str, Any]:
        return await asyncio.to_thread(about.collect_hub, ctx.cfg, postproc=ctx.postproc is not None)

    return r


def create_app(ctx: HubContext) -> FastAPI:
    cfg = ctx.cfg
    csp = shell.content_security_policy()
    startup_env = dict(os.environ)
    proxy_secret = auth.read_proxy_secret()   # 틀린 값이면 뜨지 않는다
    auth.session_max_hours()                  # 틀린 값이면 뜨지 않는다
    telegram_allowed_users()                  # 틀린 값이면 뜨지 않는다
    childenv.forget_startup_secrets()         # 읽은 비밀번호·프록시 비밀 값은 환경에서 지운다
    create_env_account(cfg, startup_env)
    del startup_env

    def declared() -> set[str]:
        return {name for pid in ctx.peers if (shot := ctx.receiver.snapshot(pid)) is not None
                and shot.version_ok and ctx.receiver.responding(pid) for name in shot.report.get("key_extras", ())}

    ctx.keys = apikeys.KeyStore(cfg.api_keys_path, hub=True, declared=declared) if apikeys.enabled() else None
    if ctx.notifier is None:
        ctx.notifier = HubNotifier(cfg, ctx.store, ctx.receiver)
    if ctx.handoffs is None:
        ctx.handoffs = HubHandoffs(ctx.store, ctx.receiver, postproc_enabled=ctx.postproc is not None)
    if ctx.receiver.telegram_ready is None:
        ctx.receiver.telegram_ready = lambda: telegram.is_configured(ctx.cfg.telegram_path)
    # 녹화 루트 바로 아래의 점 폴더 정리. 플랫폼은 자기 폴더 안만 정리한다
    dot_dirs = HubDotDirs(cfg.record_root, ctx.store, ctx.receiver, keep=(cfg.data_dir, cfg.log_dir))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await announce_account_state(cfg)
        if ctx.notifier is not None:
            ctx.notifier.start()
        if ctx.postproc is not None:
            ctx.postproc.start()
        if ctx.desk is not None:
            ctx.desk.start()
        dot_dirs.start()
        try:
            yield
        finally:
            await dot_dirs.stop()
            if ctx.desk is not None:
                await asyncio.to_thread(ctx.desk.stop)
            if ctx.postproc is not None:
                await ctx.postproc.stop_loop()
            if ctx.notifier is not None:
                await ctx.notifier.stop()
            closer = getattr(ctx.forward, "aclose", None)
            if closer is not None:
                await closer()   # 넘기기가 쥔 연결은 요청이 모두 끝난 뒤 닫는다
            if ctx.keys is not None:
                await asyncio.to_thread(ctx.keys.flush)  # 마지막 사용 시각·횟수

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, title=PROGRAM_NAME)
    ctx.app = app
    app.state.proxy_secret = proxy_secret  # auth.is_trusted_peer가 읽는다
    if proxy_secret is not None:
        log.info("프록시 비밀 헤더를 쓴다. 헤더가 맞는 요청만 신뢰할 프록시로 본다", extra={"event": "proxy_secret_on"})
    app.state.sessions, app.state.limiter, app.state.keys, app.state.key_rates = ctx.sessions, ctx.limiter, ctx.keys, ctx.key_rates
    app.state.hub = ctx
    app.state.dotdirs = dot_dirs
    web_hosts = shell.allowed_web_hosts()
    off_page = (shell.UI_DIR / "platform-off.html").read_text(encoding="utf-8").replace(NAME_SLOT, PROGRAM_NAME)

    async def trusted_proxies() -> tuple[str, ...]:
        return (await ctx.current_settings()).trusted_proxies

    async def to_platform(request: Request, platform: str, inner: str) -> Response:
        """`/p/<플랫폼>/…`: 보낸 이를 정해 넘긴다. 열어도 되는 경로인지는 플랫폼이 판정한다. inner는 인코딩을 풀지 않은 안쪽 경로다."""
        if platform not in ctx.peers:
            return no_platform(ctx, request)
        outer = f"{PREFIX}{platform}"
        bearer = keyauth.bearer_value(request) if ctx.keys is not None else None
        key = None
        if bearer is not None:
            # 접근 키 요청: 세션 쿠키·CSRF를 보지 않는다
            found = await keygate.identify(ctx, request, bearer)
            if isinstance(found, Response):
                return found
            if found["scope"] == "archive":
                return keyauth.error(403, keyauth.NOT_FOR_KEYS)
            key = found
            identity: dict[str, Any] = {"auth": "key"}
        else:
            # 폼 필드의 CSRF 값은 받은 그대로가 ZIP 주소일 때만 받는다(넘기기가 그 필드를 빼는 조건과 같아야 한다)
            form_paths = (f"{outer}{ZIP_FORM}",) if inner == ZIP_FORM else ()
            kind, value = "slow", None
            # 그 주소는 CSRF 확인이 본문(폼)을 읽는다: 넘기기와 같은 제한 시간을 건다
            with anyio.move_on_after(forward.BODY_TIMEOUT if form_paths else None):
                kind, value = await admit(ctx, request, VIEW, form_paths, (f"{outer}/api/",))
            if kind == "slow":
                return forward.body_timeout()   # 세션 쪽이다(접근 키 요청은 위에서 갈라진다)
            if kind == "denied":
                return cast(Response, value)
            if kind == "view" and request.method not in ("GET", "HEAD"):
                # 보기 전용에 열리는 바꾸는 경로는 플랫폼에 없다. 본문을 읽기 전에 플랫폼과 같은 꼴로 거부한다
                return JSONResponse({"error": auth.view_only_guide(), "view_only": True}, status_code=403)
            identity = {"auth": "session" if kind == "session" else "view"}
        # 고지 글은 로그인한 세션에서 정확히 이 경로로만 받는다. 키의 본문 수신과 한도 처리는 관문 뒤에 둔다.
        notice = (identity["auth"] == "session" and request.method == "GET"
                  and inner == "/api/platforms" and not request.scope.get("query_string"))
        if not notice:
            access = await ctx.db(ctx.receiver.platform_open, platform)
            if not access.open:
                state = "off" if access.state == "ok" else access.state
                if key is not None:
                    await keygate.record(ctx, key, request.method, 409, None)
                elif request.method == "GET" and inner == "/":
                    return Response(off_page.replace("{{REASON}}", OFF_REASONS[state]), status_code=409,
                                    media_type="text/html")
                return forward.error(409, "platform_off", "플랫폼이 꺼져 있습니다.", keyed=key is not None, state=state)
        settings = await ctx.current_settings()
        identity.update(prefix=outer, client=auth.client_address(request, settings.trusted_proxies)[:64])
        if ctx.forward is None:
            return forward.error(503, "not_ready", NOT_READY, keyed=key is not None)
        if key is None:
            return relayed(request, await ctx.forward(request, platform, inner, identity, None))
        # 접근 키 요청: 본문을 다 받은 뒤 남은 대기를 싣고 자리를 잡는다. 잡은 자리는 넘기기가 어떻게 끝나든(예외·취소 포함)
        # 여기서 푼다. 넘기지 못한 요청은 자리를 잡지 않았으므로 풀지도 않는다(같은 키의 다른 요청의 자리다)
        status, charge, shape, held = 502, None, None, False
        try:
            prepare = getattr(ctx.forward, "prepare", None)
            failed = await (prepare(request, platform, True) if prepare is not None else forward.receive_body(request, True))
            if failed is None:
                identity.update(keygate.open_request(ctx, key, request.method))
                held = True
                response = cast(Response, await ctx.forward(request, platform, inner, identity, key))
            else:
                response = failed
            status = response.status_code
            charge, shape = response.headers.get(link.HEADER_CHARGE), response.headers.get(link.HEADER_ROUTE)
            if shape is not None and not ROUTE_SHAPE.match(shape):
                shape = None
        finally:
            if held:
                keygate.release(ctx, key, request.method, charge)
        try:
            await keygate.record(ctx, key, request.method, keyauth.sent_status(request, status), shape)
        except BaseException:
            await forward.discard(response)   # 내보내지 못하게 된 응답이 쥔 연결을 돌려준다
            raise
        return relayed(request, response)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """허브의 접근 관문. Host·같은 출처·세션·CSRF·접근 키를 여기서 끝낸다."""
        path = shell.request_path(request)
        response: Response
        try:
            if not shell.host_allowed(request.headers.get("host"), web_hosts):
                response = JSONResponse({"error": "허용하지 않는 Host입니다", "code": "bad_host"}, status_code=400)
            elif request.method not in shell.SAFE_METHODS and not await shell.same_origin(request, trusted_proxies):
                response = JSONResponse({"error": "다른 출처의 요청"}, status_code=403)
            elif path.startswith(PREFIX):
                target = split_platform_path(request.scope.get("raw_path") or path.encode("utf-8"))
                if target is None:
                    response = forward.slash_redirect(request, ctx.peers) or no_platform(ctx, request)
                    if response.status_code == 308 and ctx.keys is not None and keyauth.bearer_value(request) is not None:
                        found = await keygate.identify(ctx, request, keyauth.bearer_value(request) or "")
                        if isinstance(found, Response):
                            response = found
                        elif found["scope"] == "archive":
                            response = keyauth.error(403, keyauth.NOT_FOR_KEYS)
                else:
                    response = await to_platform(request, *target)
            elif ctx.keys is not None and keyauth.bearer_value(request) is not None:
                found = await keyauth.verify(ctx, request, keyauth.bearer_value(request) or "")
                if isinstance(found, Response):
                    response = found
                elif docs.key_opens(found["scope"], request.method, path):
                    kind = keyauth.charge_kind(request.method, path)
                    wait = ctx.key_rates.take(found["id"], kind)
                    if wait is not None:
                        response = keyauth.error(429, keyauth.LIMITED)
                        response.headers["Retry-After"] = str(int(wait) + 1)
                    else:
                        request.state.api_key = found
                        response = await keyauth.normalize(await call_next(request))
                    await keygate.record(ctx, found, request.method, keyauth.sent_status(request, response.status_code), path)
                else:
                    response = keyauth.error(403, keyauth.NOT_FOR_KEYS)
            elif path.startswith("/api/archive/"):
                response = keyauth.error(403, "아카이브 전용 키가 필요합니다")
            else:
                form_paths = (ZIP_FORM,) if path == ZIP_FORM else ()   # 숨은 폼으로 내는 ZIP만 CSRF 값을 필드로 받는다
                kind, value = await admit(ctx, request, access_level(request.method, path, ACCESS), form_paths)
                if kind == "denied":
                    response = value
                else:
                    if kind == "view":
                        request.state.view_only = True
                    elif kind == "session":
                        request.state.session = value
                    response = await call_next(request)
        except secretstore.SecretFileError as e:
            log.error("비밀 파일을 읽지 못함", extra={"event": "secret_file_broken"})
            response = JSONResponse({"error": str(e), "code": "secret_file_broken"}, status_code=500)
        # 플랫폼이 낸 응답의 Cache-Control은 덮지 않는다(플랫폼 화면 자산의 조건부 요청이 살아 있게). 플랫폼이 정하지 않았거나
        # 허브가 스스로 낸 답(거부·없는 플랫폼 포함)은 저장하지 않는다. 허브의 화면 자산은 성공한 답만 자기 값을 둔다
        forwarded = getattr(request.state, "forwarded", False) and "cache-control" in response.headers
        asset = path.startswith("/static/") and response.status_code < 400
        proxies = await trusted_proxies() if shell.hsts_enabled() else ()
        return shell.harden(response, csp, keep_cache=forwarded or asset, request=request, trusted_proxies=proxies)

    app.add_middleware(forward.PlatformBodyLimit, limit=shell.MAX_BODY)   # `/p/`는 2 MiB, 나머지는 1 MiB
    shell.install_error_handlers(app)
    if ctx.postproc is not None:
        app.mount("/static/ext/reencode", shell.UIStaticFiles(directory=ASSET_DIR / "static"), name="reencode-static")
    app.mount("/static", shell.UIStaticFiles(directory=shell.UI_DIR), name="static")
    # 로그인·첫 설정 묶음은 인증 상태 묶음의 이름만 쓴다(플랫폼 쪽 문맥과 같은 바탕이다)
    for router in (auth.build(cast(Any, ctx), HubPages(postproc=ctx.postproc is not None)), apikey_routes.build_keys(ctx),
                   build_platforms(ctx), build_settings(ctx), archive.build(ctx), logs.build(ctx), docs.build(ctx)):
        app.include_router(router)
    if ctx.postproc is not None:
        app.include_router(postproc_routes.build(lambda: ctx.postproc))  # 적지 않은 경로라 로그인한 세션만 쓴다
        app.include_router(leftovers.build(ctx.postproc))
    if ctx.desk is not None:
        app.include_router(filesapi.build(app, ctx.desk.api(ctx)))
    return app


__all__ = ["ACCESS", "HubPages", "create_app", "platform_rows", "LOGIN"]
