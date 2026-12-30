"""경로 묶음이 같이 쓰는 것. 묶음끼리는 서로 부르지 않고 이 객체만 쓴다.

다른 일에 끼는 기능(다시보기·클립 등)은 확장이다. 확장은 확장 접점(core.extensions)으로만 끼어든다.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException

from ..core import store as st
from ..core.config import AppConfig, Settings
from ..core.extensions import ExtensionHost
from ..instance import scope
from ..platforms import registry
from ..recording.engine import Engine
from ..streaming import stream_file  # noqa: F401  (경로 묶음이 여기서 가져간다)
from .authstate import AuthState


@dataclass
class WebContext(AuthState):
    cfg: AppConfig
    engine: Engine
    app: FastAPI
    extensions: ExtensionHost
    file_manager: Any = None
    zip_semaphore: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(2))
    _settings_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "value": None})

    @property
    def store(self):
        return self.engine.store

    def account_path(self) -> Path:
        return self.cfg.account_path

    async def current_settings(self) -> Settings:
        """요청마다 저장소를 읽지 않도록 1초 동안 재사용한다."""
        cache = self._settings_cache
        now = time.monotonic()
        if cache["value"] is None or now - cache["at"] > 1.0:
            cache["value"] = await asyncio.to_thread(self.engine.store.get_settings)
            cache["at"] = now
        return cache["value"]

    def forget_settings(self) -> None:
        self._settings_cache["value"] = None

    async def disk_info(self) -> dict[str, int] | None:
        """녹화 디스크의 여유 공간."""
        def work() -> dict[str, int]:
            probe = st.output_root(self.cfg.record_root)
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            total = shutil.disk_usage(probe).total
            return {"free": int(self.engine.disk_free(probe)), "total": int(total)}
        try:
            return await asyncio.to_thread(work)
        except (OSError, st.ValidationError):
            return None

    @staticmethod
    def need_platform(platform: str | None):
        found = registry.find(scope.select(platform, registry.DEFAULT))
        if found is None:
            raise HTTPException(404, "없는 플랫폼")
        return found

    async def need_usable_platform(self, platform: str | None):
        """꺼진 플랫폼이면 409와 "먼저 켜 주십시오" 안내."""
        found = self.need_platform(platform)
        if not await asyncio.to_thread(self.engine.platform_on, found.id):
            raise HTTPException(409, found.opt_in_notice(self.cfg).get("need_enable") or "먼저 이 플랫폼을 켜 주십시오")
        return found

    def need_channel_id(self, channel_id: str, platform: str | None = None) -> str:
        """채널은 (플랫폼, 채널 ID)다. 주소의 채널 ID와 `?platform=`(없으면 기본 플랫폼)으로 가리킨다."""
        if not self.need_platform(platform).valid_channel_id(channel_id):
            raise HTTPException(404, "없는 채널")
        return channel_id
