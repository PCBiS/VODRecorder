"""인증에 쓰는 상태 묶음: 세션, 실패 제한, 검증 대기열, 접근 키 저장소, 계정 캐시.

플랫폼 쪽 문맥(`WebContext`)과 허브 문맥이 같은 묶음을 쓴다. 로그인·첫 설정·접근 키 경로는 이 묶음의 이름만 본다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import PROGRAM_NAME
from ..core import secretstore
from ..core.extensions import PUBLIC, VIEW
from . import auth
from .auth import SESSION_COOKIE, LoginLimiter, Sessions, VerifyQueue
from .keyauth import RateLimiter
from .shell import SAFE_METHODS, has_valid_csrf, request_path

log = logging.getLogger("live_recorder.web")


@dataclass(kw_only=True)
class AuthState:
    sessions: Sessions = field(default_factory=Sessions)
    limiter: LoginLimiter = field(default_factory=LoginLimiter)
    # 첫 설정의 코드 실패는 로그인 제한을 꺼 두어도 따로 제한한다(같은 주소 10분 5번, 전체 10분 20번)
    setup_limiter: LoginLimiter = field(default_factory=lambda: LoginLimiter(limit=5, window=600.0, global_limit=20))
    limiter_state: dict[str, bool] = field(default_factory=lambda: {"enabled": True})
    # 틀린 접근 키는 로그인과 같은 주소별 규칙(주소 10분 5번)으로 따로 센다(서로를 막지 않는다).
    # 접근 키는 256비트라 전체 한도를 두지 않는다. 실패했을 때만 센다
    key_limiter: LoginLimiter = field(default_factory=lambda: LoginLimiter(global_limit=None))
    verify_queue: VerifyQueue = field(default_factory=VerifyQueue)  # 비밀번호·설정 코드 검증은 한 번에 하나씩(대기 수 상한)
    key_limiter_state: dict[str, bool] = field(default_factory=lambda: {"enabled": True})
    keys: Any = None  # 접근 키 저장소(core.apikeys.KeyStore). 기능을 끄면 None
    key_rates: RateLimiter = field(default_factory=RateLimiter)
    _account_cache: dict[str, Any] = field(default_factory=lambda: {"mtime": None, "generation": None})

    def account_path(self) -> Path:
        """계정 파일의 자리. 문맥이 정한다."""
        raise NotImplementedError

    @staticmethod
    def db(fn: Callable, *args: Any, **kwargs: Any):
        return asyncio.to_thread(fn, *args, **kwargs)

    async def account_generation(self) -> str | None:
        """CLI가 다른 프로세스에서 비밀번호를 바꿔도 알아챈다(파일 수정 시각으로 다시 읽음)."""
        cache = self._account_cache
        path = self.account_path()
        try:
            mtime = (await asyncio.to_thread(os.stat, path)).st_mtime_ns
        except FileNotFoundError:
            mtime = None
        if mtime != cache["mtime"]:
            cache["generation"] = await asyncio.to_thread(secretstore.account_generation, path)
            cache["mtime"] = mtime
        return cache["generation"]

    def forget_account(self) -> None:
        self._account_cache["mtime"] = None


def deny(request: Request, status: int, message: str, api_prefixes: tuple[str, ...] = ("/api/",)) -> Response:
    """로그인이 없을 때의 답. API와 바꾸는 요청은 JSON으로, 화면 문서를 여는 요청은 로그인 화면으로 보낸다."""
    if request_path(request).startswith(api_prefixes) or request.method not in ("GET", "HEAD"):
        return JSONResponse({"error": message}, status_code=status)
    return RedirectResponse("/login", status_code=303)


async def admit(ctx, request: Request, level: str, form_paths: tuple[str, ...] = (),
                api_prefixes: tuple[str, ...] = ("/api/",)) -> tuple[str, Any]:
    """세션으로 온 요청의 판정. 돌려주는 것은 (종류, 값)이다.

    - ("public", None): 누구나 여는 경로
    - ("view", None): 계정이 없는 보기 전용 모드에서 열리는 경로
    - ("session", 세션): 로그인한 요청(바꾸는 요청이면 CSRF까지 확인했다)
    - ("denied", 응답): 열지 않는다
    계정을 만들거나 지우면 다음 요청부터 바뀐다(재시작 불필요).
    """
    if level == PUBLIC:
        return "public", None
    generation = await ctx.account_generation()
    if generation is None:
        if level == VIEW:
            return "view", None
        return "denied", JSONResponse({"error": auth.view_only_guide(), "view_only": True}, status_code=403)
    current = await ctx.current_settings()
    session = ctx.sessions.get(request.cookies.get(SESSION_COOKIE), current.session_minutes, generation)
    if session is None:
        return "denied", deny(request, 401, "로그인이 필요합니다", api_prefixes)  # 기본 거부
    if request.method not in SAFE_METHODS and not await has_valid_csrf(request, session["csrf"], form_paths):
        return "denied", JSONResponse({"error": "CSRF 토큰이 없거나 틀립니다"}, status_code=403)
    return "session", session


def create_env_account(cfg, environ=os.environ) -> None:
    """첫 기동 때 환경변수로 관리자 계정을 만든다(계정이 이미 있으면 아무것도 하지 않는다)."""
    user, password = environ.get("LIVE_RECORDER_ADMIN_USER"), environ.get("LIVE_RECORDER_ADMIN_PASSWORD")
    if user and password and not secretstore.account_exists(cfg.account_path):
        secretstore.create_account(cfg.account_path, user, password)
        secretstore.clear_setup_code(cfg.setup_code_path)
        log.info("환경변수로 관리자 계정을 만들었다", extra={"event": "account_created"})


async def announce_account_state(cfg) -> None:
    """서버가 뜰 때: 계정이 없으면 설정 코드를 준비해 알리고, 있으면 남은 코드를 지운다."""
    if not await asyncio.to_thread(secretstore.account_exists, cfg.account_path):
        code, created = await asyncio.to_thread(secretstore.ensure_setup_code, cfg.setup_code_path, cfg.account_path)
        if not secretstore.setup_code_enabled():
            # 코드 없이 누구나 계정을 만들 수 있다. 시작할 때마다 한 번 알린다
            log.warning(secretstore.SETUP_CODE_WARNING, extra={"event": "setup_code_disabled"})
            sys.stderr.write(f"[{PROGRAM_NAME}] {secretstore.SETUP_CODE_WARNING}. 화면 /setup 에서 만드십시오\n")
        elif created and code:
            auth.announce_setup_code(code)
        else:
            sys.stderr.write(f"[{PROGRAM_NAME}] 관리자 계정이 없습니다. 화면 /setup 에서 만드십시오. "
                             "설정 코드는 python -m live_recorder account setup-code 로 볼 수 있습니다\n")
    else:
        await asyncio.to_thread(secretstore.clear_setup_code, cfg.setup_code_path)
