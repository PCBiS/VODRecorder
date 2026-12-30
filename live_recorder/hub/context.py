"""허브 앱의 경로들이 함께 쓰는 것. 인증 상태 묶음은 플랫폼 쪽 문맥과 같은 것(`web.authstate.AuthState`)이다."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..core.config import AppConfig, Settings
from ..web.authstate import AuthState
from .peers import Peer
from .statelink import StateReceiver
from .store import HubStore


@dataclass
class HubContext(AuthState):
    cfg: AppConfig
    store: HubStore
    peers: Mapping[str, Peer]
    receiver: StateReceiver
    app: Any = None
    # 넘기기(요청, 플랫폼, 안쪽 주소, 신원, 키) → 응답. 없으면 `/p/…`는 "아직 준비되지 않음"으로 답한다.
    # 키 요청의 응답에는 플랫폼이 알려 준 차감 종류·경로 꼴 머리글을 그대로 실어 돌려준다(허브 관문이 읽고 뗀다)
    # 플랫폼의 응답을 전한 것은 `forward.RelayResponse`다(허브 관문이 그 응답의 Cache-Control을 덮지 않는다)
    forward: Any = None
    notifier: Any = None
    handoffs: Any = None
    desk: Any = None      # 파일 관리자. `filedesk.FileDesk`
    postproc: Any = None  # 후처리 대기열. 작업기 설정이 없으면 None이고 그 주소도 없다
    key_pending: dict[tuple[str, str], int] = field(default_factory=dict)  # 넘겨 놓고 아직 끝나지 않은 키 요청 수
    _settings_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "value": None})

    def account_path(self) -> Path:
        return self.cfg.account_path

    async def current_settings(self) -> Settings:
        """허브의 설정을 녹화 쪽과 같은 설정 객체로 내준다. 나머지 값은 기본값이다. 1초 동안 재사용한다."""
        cache = self._settings_cache
        now = time.monotonic()
        if cache["value"] is None or now - cache["at"] > 1.0:
            values = await asyncio.to_thread(self.store.settings)
            # `store.settings`는 허브 몫 설정(`HUB_STORED_SETTING_TYPES`)만 준다
            stored: dict[str, Any] = {key: tuple(value) if isinstance(value, list) else value for key, value in values.items()}
            cache["value"] = dataclasses.replace(Settings(), **stored)
            cache["at"] = now
        current: Settings = cache["value"]
        return current

    def forget_settings(self) -> None:
        self._settings_cache["value"] = None
