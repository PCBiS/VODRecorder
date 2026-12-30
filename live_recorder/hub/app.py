"""허브의 웹 입구. 생존 확인과 제어 요청은 안쪽 웹 앱에 넘기지 않는다."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Mapping

from ..core.config import AppConfig, ConfigError
from ..core.link_http import BODY_TIMEOUT as BODY_TIMEOUT, Receive, Send, read_body as _read_body, respond as _respond
from ..core.locks import InstanceLocks
from ..core.quietlog import Throttle
from . import peers as peer_config
from .peers import Peer
from .statelink import STATE_PATH, StateReceiver
from .store import SEED_IMPORTED, SEED_NAME, HubStore

log = logging.getLogger("live_recorder.hub.app")

HEALTH_PATH = "/status/hub"
REFUSAL_LOG_INTERVAL = 60.0
ENV_TRUSTED_PROXIES = "LIVE_RECORDER_TRUSTED_PROXIES"  # 한 프로세스 방식과 같은 이름·뜻이다


class HubApp:
    """허브의 맨 바깥. 상태 보고 받기와 헬스체크 주소만 직접 받고, 그 밖의 요청은 안쪽 웹 앱(`webapp`)에 넘긴다.

    상태 보고는 서명만으로 받는 경로라 안쪽 앱의 관문(Host·출처·세션)에 닿지 않게 여기서 끝낸다. 안쪽 앱이 없으면 404다.
    """

    def __init__(self, receiver: StateReceiver, inner: Any = None, *,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.receiver = receiver
        self.inner = inner
        self._refusals = Throttle(REFUSAL_LOG_INTERVAL, monotonic)

    def _log_refusal(self, reason: str) -> None:
        """받지 않은 까닭을 로그에 남기되 같은 까닭은 1분에 한 줄만 적는다(이 경로는 서명 없이도 닿는다)."""
        skipped = self._refusals.take(reason)
        if skipped is None:
            return
        log.warning("상태 보고를 받지 않았습니다: %s (그사이 적지 않은 것 %d건)", reason, skipped,
                    extra={"event": "hub_state_refused", "reason": reason})

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" and self.inner is not None:
            await self.inner(scope, receive, send)
            return
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return
        method, path = scope["method"], scope["path"]
        if path == HEALTH_PATH and method in ("GET", "HEAD"):
            if any(k.lower() == b"authorization" and v.strip().lower().startswith(b"bearer ")
                   for k, v in scope.get("headers", ())):
                return await _respond(send, 403)
            body = json.dumps({"ok": True, "role": "hub"}).encode()
            return await _respond(send, 200, b"" if method == "HEAD" else body, {"content-type": "application/json"})
        if path == "/internal" or path.startswith("/internal/"):
            await self.receiver.endpoint.serve(scope, receive, send, timeout=BODY_TIMEOUT,
                                               refused=self._log_refusal if path == STATE_PATH else None)
            return
        if path == HEALTH_PATH or self.inner is None:
            return await _respond(send, 404)
        await self.inner(scope, receive, send)


def read_peers() -> dict[str, Peer]:
    """환경변수의 플랫폼 목록(틀리면 ConfigError). 자료 폴더를 만들기 전에 부른다. 비밀 변수는 여기서 환경에서 빠진다."""
    return peer_config.read_peers(os.environ)


def open_store(cfg: AppConfig) -> HubStore:
    """허브 DB를 열고 처음이면 설정 씨앗을 넣는다. 환경변수의 신뢰할 프록시는 뜰 때마다 저장값을 바꾼다."""
    store = HubStore(cfg.hub_db_path)
    try:
        if store.import_seed(cfg.instance_dir / SEED_NAME) == SEED_IMPORTED:
            log.info("이전 도구가 남긴 허브 설정을 가져왔습니다", extra={"event": "hub_settings_seed_imported"})
        proxies = os.environ.get(ENV_TRUSTED_PROXIES)
        if proxies is not None:
            store.set_settings({"trusted_proxies": proxies})  # 빈 값이면 비운다. 틀리면 ConfigError로 뜨지 않는다
            log.info("환경변수로 신뢰할 프록시를 정했다", extra={"event": "trusted_proxies_env"})
    except BaseException:
        store.close()
        raise
    return store


def run(cfg: AppConfig, peers: Mapping[str, Peer], host: str = "127.0.0.1", port: int = 8080) -> None:
    import signal

    import uvicorn

    if not cfg.hub:
        raise ConfigError("허브 역할이 아닙니다")
    locks = InstanceLocks(cfg.lock_paths)
    locks.acquire()  # 허브 DB를 열기 전에 쥔다
    try:
        store = open_store(cfg)
    except BaseException:
        locks.release()
        raise
    try:
        from ..core import telegram
        from ..web import shell
        from . import filedesk, postproc, webapp
        from .context import HubContext
        from .forward import Forwarder
        from .notify import HubNotifier

        shell.concurrency_limit()  # 틀린 값이면 계정을 만들기 전에 끝낸다(ConfigError)
        receiver = StateReceiver(peers, store, record_root=cfg.record_root,
                                 telegram_ready=lambda: telegram.is_configured(cfg.telegram_path))
        ctx = HubContext(cfg=cfg, store=store, peers=peers, receiver=receiver)
        ctx.notifier = HubNotifier(cfg, store, receiver)
        ctx.postproc = postproc.build(cfg, receiver)
        ctx.desk = filedesk.build(ctx)
        ctx.forward = Forwarder(ctx)   # 플랫폼으로 넘기기. 앱이 끝날 때(lifespan) 연결을 닫는다
        app = HubApp(receiver, webapp.create_app(ctx))
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: None)  # 정리 뒤 종료 코드 0으로 끝나게(web.run과 같다)
        log.info("허브를 시작합니다(플랫폼 %s)", ", ".join(sorted(app.receiver.peers)), extra={"event": "hub_started"})
        from ..supervisor import watch_parent
        server = uvicorn.Server(shell.server_config(app, host, port))
        watch_parent(server)
        server.run()
    finally:
        store.close()
        locks.release()
