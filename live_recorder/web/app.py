"""웹 서버 뼈대: 앱 만들기, 인증, 접근 관문, 정적 파일, 공통 오류 형식, 화면 문서.

기능별 경로는 `routes/`의 묶음이 만든다(채널·녹화, 기록, 쿠키, 설정, 파일 관리자, 로그 보기·내려받기, 다시보기).
묶음끼리는 서로 부르지 않고 `WebContext`만 쓴다. 켜진 확장의 경로·접근 규칙·화면 파일도 여기서 붙인다.
엔진은 같은 프로세스에서 돌고, 웹 API는 `Engine`의 메서드를 직접 부른다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from ..core import apikeys, childenv, secretstore
from ..core import store as st
from .. import PROGRAM_NAME
from ..core.config import AppConfig, ConfigError
from ..core.extensions import ExtensionError, ExtensionHost, read_enabled
from ..instance import archive, file_change, link_notify, scope, state_link
from ..platforms import registry
from ..recording.engine import Engine, Timings
from . import auth, hubgate, keyauth
from .access import KEY_NONE, KEY_OPERATE, KEY_VIEW, LOGIN, PUBLIC, VIEW, AccessTable, rule_matches
from .auth import SESSION_COOKIE, VIEW_ONLY_GUIDE, announce_setup_code  # noqa: F401
from .authstate import admit, announce_account_state, create_env_account
from .context import WebContext
from .page import SLOT as SLOT, IndexPage as IndexPage, render_slots as render_slots
from .shell import (CONCURRENCY_ENV, DEFAULT_CONCURRENCY, HOSTS_ENV, MAX_BODY, SAFE_METHODS, STATIC_CACHE_CONTROL,  # noqa: F401
                    TOO_LARGE, UI_DIR, BodyLimit, UIStaticFiles, allowed_web_hosts, concurrency_limit, content_security_policy,
                    harden, has_valid_csrf, host_allowed, hsts_enabled, hub_root_paths, install_error_handlers, is_hub_root,
                    request_path, same_origin, server_config)
from .routes import apikeys as apikey_routes
from .routes import channels, cookies, files, history, logs, merges, settings

log = logging.getLogger("live_recorder.web")

# 화면 뼈대(app.js)가 순서대로 불러오는 화면별 스크립트. index.html의 lr-scripts와 같아야 한다(시험이 본다)
CORE_SCRIPTS = ("/static/views/channels.js", "/static/views/history.js",
                "/static/views/files.js", "/static/views/cookies.js", "/static/views/logs.js", "/static/views/settings.js",
                "/static/views/settings-hub.js", "/static/views/settings-platform.js")
CORE_STYLES: tuple[str, ...] = ()
HUB_SCRIPTS = ("/static/views/files.js", "/static/views/settings-hub.js")  # 허브에 물린 플랫폼은 불러오지 않는다


CSRF_FORM_PATHS = ("/api/files/download-zip",)  # CSRF 값을 폼 필드로 받는 경로(숨은 폼 제출)
BODY_LIMITS: dict[str, int] = {"/api/cookies/upload": 2 * 1024 * 1024}  # 더 큰 본문이 필요한 경로(쿠키 파일 글 256 KiB를 JSON에 싣는다)


def _route_keys(router) -> list[tuple[str, str]]:
    """묶음의 모든 경로(방법, 경로 꼴). 묶음 안에 또 넣은 묶음(include_router)까지 편다(keyauth.flat_routes와 같은 방식)."""
    from fastapi.routing import iter_route_contexts

    out = []
    for c in iter_route_contexts(getattr(router, "routes", [])):
        if isinstance(c.original_route, APIRoute):
            out += [(m, c.path) for m in sorted(c.methods or ())]
    return out


def _check_extension_routes(host: ExtensionHost, core_routes: list[tuple[str, str]]) -> tuple[list, list]:
    """확장 경로에 접근 규칙이 없거나 다른 경로와 겹치면 서버를 띄우지 않는다."""
    routers, rules, key_rules = [], [], []
    taken = {k: "중심부" for k in core_routes}
    for ext in host.active:
        router = ext.routes(host.ctx(ext))
        if router is None:
            continue
        for rule in ext.access_rules:
            if rule.level not in (PUBLIC, VIEW, LOGIN):
                raise ExtensionError(f"{ext.name}: 모르는 접근 수준 {rule.level!r}")
            rules.append((rule.method, rule.path, rule.level))
            if rule.key not in (KEY_NONE, KEY_VIEW, KEY_OPERATE):
                raise ExtensionError(f"{ext.name}: 모르는 키 권한 {rule.key!r}")
            key_rules.append((rule.method, rule.path, rule.key))  # 확장의 경로는 확장이 밝힌다
        for method, path in _route_keys(router):
            if path.startswith("/static"):
                raise ExtensionError(f"{ext.name}: /static 아래 경로는 등록할 수 없습니다: {path}")
            if not any(rule.method == method and rule_matches(rule.path, path) for rule in ext.access_rules):
                raise ExtensionError(f"{ext.name}: 접근 규칙이 없는 경로 {method} {path}")
            if (method, path) in taken:
                raise ExtensionError(f"{ext.name}: 경로 {method} {path}가 {taken[(method, path)]}와 겹칩니다")
            taken[(method, path)] = f"{ext.name} 확장"
        routers.append(router)
    # 한 경로를 가리키는 규칙이 묶음 규칙(*)보다 먼저 맞도록(다른 확장의 묶음 규칙에 가리지 않게) 앞에 둔다
    key_rules.sort(key=lambda r: r[1].endswith("*"))
    return routers, rules, key_rules


def _upgrade_store(cfg: AppConfig) -> None:
    """이전 빌드의 저장소면 켠 확장을 정하기 전에 먼저 옮긴다(사본을 남기고 한 번). 깨진 저장소는 엔진이 알린다."""
    if cfg.db_path.exists():
        try:
            st.Store(cfg.db_path, cfg.record_root, None if cfg.attached else cfg.telegram_path).close()
        except st.StoreError:
            pass


def create_app(cfg: AppConfig, timings: Timings | None = None, disk_free: Callable[[Path], int] | None = None,
               files_after_check: Callable | None = None) -> FastAPI:
    engine = Engine(cfg, timings, disk_free=disk_free)
    csp = content_security_policy()
    _upgrade_store(cfg)
    # 켜진 확장은 서버가 뜰 때 정한다(도는 동안 바꾸지 않는다). 꺼진 확장은 아무것도 등록하지 않는다
    extensions = ExtensionHost.load(cfg, read_enabled(cfg.db_path), engine.events, disk_free=engine.disk_free)
    engine.ext_lock_targets = extensions.lock_targets
    engine.ext_dot_dirs = extensions.allowed_dot_dirs
    engine.ext_active = lambda: extensions.active
    own = scope.platform()
    state_client = state_link.StateClient.from_env(engine, registry.find(own) if own else None, extensions)
    # 허브에 물린 플랫폼: 허브가 서명해 넘긴 요청만 받고, 계정·설정 코드·접근 키 파일(허브 몫)은 읽지도 쓰지도 않는다
    attached = scope.attached()
    if attached and state_client is None:
        raise ConfigError("허브에 물린 플랫폼인데 이 설치본에 그 플랫폼이 없습니다")
    if attached and isinstance(engine.notifier, link_notify.LinkNotifier):
        engine.notifier.attach_button_endpoint()

    # 계정은 웹 밖에서 만든다: CLI `account create` 또는 첫 기동 때의 환경변수
    startup_env = dict(os.environ)
    proxy_secret = None if attached else auth.read_proxy_secret()  # 틀린 값이면 뜨지 않는다
    if not attached:
        auth.session_max_hours()  # 틀린 값이면 뜨지 않는다
    childenv.forget_startup_secrets()  # 읽은 비밀번호·프록시 비밀 값은 환경에서 지운다(하위 프로세스·진단에 남지 않게)
    if not attached:
        create_env_account(cfg, startup_env)
    del startup_env

    def open_extensions(store) -> None:
        """엔진이 저장소를 연 뒤, 녹화 감시와 server_started보다 먼저: 켜진 확장의 저장소를 열고 사건 듣기를 건다."""
        extensions.bind(store, engine.gate_for, engine.notifier, engine.live_states,
                        engine.live_states_with_ids, peers=engine.peers)  # 요청 창구와 알림을 함께 쓴다
        extensions.open()

    engine.store_ready.append(open_extensions)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await engine.start()
        if not attached:  # 물린 플랫폼의 계정·설정 코드·신뢰할 프록시는 허브가 다룬다
            await announce_account_state(cfg)
        proxies = None if attached else os.environ.get("LIVE_RECORDER_TRUSTED_PROXIES")
        if proxies is not None:
            # 컨테이너 환경변수로 신뢰할 프록시를 정한다. 기동할 때마다 저장값을 이 값으로 바꾼다(빈 값이면 비운다)
            try:
                await asyncio.to_thread(engine.store.set_settings, {"trusted_proxies": proxies})
            except ConfigError:
                await engine.stop()
                raise
            log.info("환경변수로 신뢰할 프록시를 정했다", extra={"event": "trusted_proxies_env"})
        try:
            await extensions.start()
        except BaseException:
            await extensions.stop()
            await engine.stop()  # 확장 저장소를 옮기지 못하면 서버는 뜨지 않는다(녹화도 멈춘다)
            raise
        # 기본 실행기는 종료 때 진행 중인 재귀 삭제를 기다린다. 별도 스레드에서 항목 사이에 멈춘다.
        stop_cleanup = threading.Event()
        try:
            async with state_link.reporting(state_client):
                # 이전 세대의 파일 변경을 판정한 뒤에 지운다(판정은 삭제 대기로 옮겨 둔 폴더를 본다)
                threading.Thread(target=ctx.file_manager.cleanup_pending, args=(stop_cleanup,),
                                 name="pending-delete", daemon=True).start()
                yield
        finally:
            stop_cleanup.set()
            if changes is not None:
                changes.close()
            if ctx.keys is not None:
                await asyncio.to_thread(ctx.keys.flush)  # 마지막 사용 시각·횟수
            await extensions.stop()
            await engine.stop()

    # 자동 API 문서 경로를 끈다
    # 허브에 물린 플랫폼은 넘김(3xx)을 내지 않는다: 끝 빗금 자동 넘김도 끈다(허브가 주소를 정한다)
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, title=PROGRAM_NAME,
                  redirect_slashes=not attached)
    st.reserve_dirs(cfg.data_dir, cfg.log_dir)  # 저장 폴더로 쓸 수 없는 폴더
    if cfg.platform:  # 녹화 루트가 자료 폴더 안에 있는 배치에서도 허브 몫 폴더(비밀 파일·확장 자료)는 저장 폴더가 될 수 없다
        st.reserve_tree(cfg.data_dir / "hub")
    ctx = WebContext(cfg=cfg, engine=engine, app=app, extensions=extensions)
    ctx.file_manager = files.make_manager(ctx, after_check=files_after_check)
    changes = None
    if attached:
        # 허브가 맡긴 파일 변경은 관문을 붙이는 web에서만 받는다. 자기 설정과 저장소는 엔진이 연 것을 쓴다
        changes = file_change.FileChanges(own, cfg.record_root, ctx.file_manager, lambda: engine.store.get_settings())
        changes.attach(state_client)
        archive.attach(state_client, changes)
        engine.store_ready.append(changes.bind)
        engine.ext_dot_dirs = lambda: (*extensions.allowed_dot_dirs(), file_change.INBOX)
    ctx.keys = apikeys.KeyStore(cfg.api_keys_path, declared=extensions.key_extras) if apikeys.enabled() and not attached else None
    app.state.engine = engine
    app.state.proxy_secret = proxy_secret  # auth.is_trusted_peer가 읽는다
    if proxy_secret is not None:
        log.info("프록시 비밀 헤더를 쓴다. 헤더가 맞는 요청만 신뢰할 프록시로 본다", extra={"event": "proxy_secret_on"})
    app.state.files = ctx.file_manager
    app.state.sessions = ctx.sessions
    app.state.limiter = ctx.limiter
    app.state.keys = ctx.keys
    app.state.key_rates = ctx.key_rates
    app.state.extensions = extensions
    app.state.state_client = state_client
    if state_client is not None:
        state_client.status_hooks.append(lambda _status: ctx.forget_settings())

    manifest = extensions.ui_manifest()
    core_scripts = [path for path in CORE_SCRIPTS if not (attached and path in HUB_SCRIPTS)]
    index_page = IndexPage(UI_DIR, core_scripts + manifest["scripts"], list(CORE_STYLES) + manifest["styles"],
                           extensions.html_fragments(), role="attached" if attached else "all")

    core_routers = [auth.build_attached(index_page) if attached else auth.build(ctx, index_page),
                    channels.build(ctx), history.build(ctx), cookies.build(ctx),
                    settings.build(ctx), files.build(ctx), logs.build(ctx), merges.build(ctx)]
    # 접근 키 관리는 허브 몫이다. 허브에 물린 플랫폼은 자기 경로 표로 만드는 API 문서만 낸다
    core_routers.append(apikey_routes.build_docs(ctx) if attached else apikey_routes.build(ctx))
    ext_routers, ext_rules, ext_key_rules = _check_extension_routes(extensions, [k for r in core_routers for k in _route_keys(r)])
    access = AccessTable(tuple(ext_rules), tuple(ext_key_rules))
    access.extras = tuple((r.method, r.path, r.key_extra) for ext in extensions.active for r in ext.access_rules if r.key_extra)
    app.state.access = access

    async def trusted_proxies() -> tuple[str, ...]:
        return (await ctx.current_settings()).trusted_proxies

    web_hosts = allowed_web_hosts()

    async def attached_guard(request: Request, call_next) -> Response:
        """허브가 확인해 서명으로 묶어 보낸 신원만 본다. Host·출처·세션·CSRF·키 확인은 허브가 끝냈다."""
        identity = getattr(request.state, hubgate.IDENTITY_KEY, None)
        level = access.level(request.method, request_path(request))
        if identity is None:
            # 바깥 관문(HubGate)을 거치지 않은 요청이 여기까지 왔다(조립 실수). 열지 않는다
            return JSONResponse({"error": hubgate.REFUSED_TEXT, "code": "link_refused"}, status_code=403)
        if identity["auth"] == "key":
            response = await keyauth.handle_forwarded(ctx, request, call_next, identity, access)
        elif level == PUBLIC or identity["auth"] == "session":
            response = await call_next(request)
        elif level == VIEW:
            request.state.view_only = True  # 계정이 없는 보기 전용 모드
            response = await call_next(request)
        else:
            response = JSONResponse({"error": auth.view_only_guide(), "view_only": True}, status_code=403)
        if 300 <= response.status_code < 400 and response.status_code != 304:
            # 물린 플랫폼은 넘김을 내지 않는다(허브는 Location을 전하지 않는다). 남아 있으면 조용히 깨지지 않게 오류로 낸다
            log.error("허브에 물린 플랫폼이 넘김 응답을 냈습니다", extra={"event": "hub_gate_redirect"})
            response = JSONResponse({"error": "이 주소는 허브에서 열어 주십시오", "code": "redirect_blocked"}, status_code=500)
        return response

    @app.middleware("http")
    async def guard(request: Request, call_next):
        """접근 관문. 확장 경로도 같은 관문을 거친다."""
        path = request_path(request)
        if attached:
            return harden(await attached_guard(request, call_next), csp, keep_cache=path.startswith("/static/"))
        if not host_allowed(request.headers.get("host"), web_hosts):
            return JSONResponse({"error": "허용하지 않는 Host입니다", "code": "bad_host"}, status_code=400)
        unsafe = request.method not in SAFE_METHODS
        level = access.level(request.method, path)
        response: Response
        bearer = keyauth.bearer_value(request) if ctx.keys is not None else None
        try:
            if unsafe and not await same_origin(request, trusted_proxies):
                response = JSONResponse({"error": "다른 출처의 요청"}, status_code=403)
            elif bearer is not None:
                # 접근 키 요청: 세션 쿠키·CSRF를 보지 않는다. 키 권한은 접근 규칙 표가 정한다
                response = await keyauth.handle(ctx, request, call_next, bearer, access)
            else:
                kind, value = await admit(ctx, request, level, CSRF_FORM_PATHS)
                if kind == "denied":
                    response = value
                else:
                    if kind == "view":
                        request.state.view_only = True  # 보기 전용 모드(계정 없음)
                    elif kind == "session":
                        request.state.session = value
                    response = await call_next(request)
        except secretstore.SecretFileError as e:
            # 관문에서 계정·키 파일을 읽다 깨진 것을 만나도 알아볼 수 있는 오류로(로그인이 필요한 경로, Bearer 요청)
            log.error("비밀 파일을 읽지 못함", extra={"event": "secret_file_broken"})
            response = JSONResponse({"error": str(e), "code": "secret_file_broken"}, status_code=500)
        # 화면 문서·API는 저장하지 않는다. /static/은 UIStaticFiles가 정한다
        proxies = await trusted_proxies() if hsts_enabled() else ()
        return harden(response, csp, keep_cache=path.startswith("/static/"), request=request, trusted_proxies=proxies)

    # 본문 크기 상한. Starlette는 나중에 더한 미들웨어가 바깥에서 먼저 돈다: 관문 뒤에 더해 관문보다 먼저 본문 크기를 본다
    if attached:
        # 허브에 물린 플랫폼은 바깥 관문 하나가 본문 한도와 허브의 서명을 함께 본다(서명은 받은 본문 전체에 걸려 있다)
        app.add_middleware(hubgate.HubGate, secret=state_client.config.secret, platform=own, limit=MAX_BODY,
                           per_path=BODY_LIMITS, endpoint=state_client.web_endpoint())
    else:
        app.add_middleware(BodyLimit, limit=MAX_BODY, per_path=BODY_LIMITS)

    # 확장이 밝힌 오류(status·detail·extra)도 같은 꼴로 낸다
    async def extension_error(request: Request, exc: Exception):
        return JSONResponse({**getattr(exc, "extra", {}), "error": exc.detail}, status_code=exc.status)

    for ext in extensions.active:
        for error in ext.http_errors:
            app.add_exception_handler(error, extension_error)

    install_error_handlers(app, (scope.PlatformMismatch, st.ValidationError))

    # 확장의 화면 파일(/static/ext/<이름>/...). 중심부 화면 자산보다 먼저 붙인다
    for ext in extensions.active:
        if ext.static_dir is not None:
            app.mount(f"/static/ext/{ext.name}", UIStaticFiles(directory=ext.static_dir), name=f"ext-{ext.name}")
    app.mount("/static", UIStaticFiles(directory=UI_DIR), name="static")
    for router in core_routers + ext_routers:
        app.include_router(router)
    return app


def run(cfg: AppConfig, host: str = "127.0.0.1", port: int = 8080) -> None:
    """기본 바인딩은 127.0.0.1이다."""
    import signal

    import uvicorn

    # uvicorn은 정리를 끝낸 뒤 받은 신호를 원래 처리기로 다시 보낸다. 기본 처리기면 종료코드가 143이 되므로
    # 아무것도 하지 않는 처리기를 먼저 걸어 정상 종료(0)로 끝나게 한다.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: None)
    server = uvicorn.Server(server_config(create_app(cfg), host, port, attached=cfg.attached))
    from ..supervisor import watch_parent
    watch_parent(server)
    server.run()
