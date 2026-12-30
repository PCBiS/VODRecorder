"""허브에 물린 플랫폼의 허브 몫 설정 적용.

파일 관리자 6개와 점 폴더 격리 1개는 상태 답으로 받은 값을 쓴다.
상태 답을 받은 적이 없으면 보수적으로(파일 관리자 꺼짐, 격리 안 함) 둔다.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from ..core.config import Settings

if TYPE_CHECKING:
    from .state_link import HubStatus, StateClient

_DEFAULT_ZIP_MAX_GIB = Settings().fm_zip_max_gib


def apply_hub_settings(base: Settings, status: HubStatus | None) -> Settings:
    """로컬 설정 위에 상태 답의 파일 관리자 6·격리 1을 덮어쓴다. 답이 없으면 보수적 기본값이다."""
    if status is None:
        return dataclasses.replace(
            base,
            fm_enabled=False,
            fm_roots=(),
            fm_readonly=False,
            fm_trash=False,
            fm_show_hidden=False,
            fm_zip_max_gib=_DEFAULT_ZIP_MAX_GIB,
            dotdir_quarantine_enabled=False,
        )
    return dataclasses.replace(
        base,
        fm_enabled=bool(status.fm_enabled) if status.fm_enabled is not None else False,
        fm_roots=tuple(status.fm_roots) if status.fm_roots is not None else (),
        fm_readonly=bool(status.fm_readonly) if status.fm_readonly is not None else False,
        fm_trash=bool(status.fm_trash) if status.fm_trash is not None else False,
        fm_show_hidden=bool(status.fm_show_hidden) if status.fm_show_hidden is not None else False,
        fm_zip_max_gib=status.fm_zip_max_gib if status.fm_zip_max_gib is not None else _DEFAULT_ZIP_MAX_GIB,
        dotdir_quarantine_enabled=(
            bool(status.dotdir_quarantine_enabled) if status.dotdir_quarantine_enabled is not None else False
        ),
    )


def attach_store_overlay(engine: Any, client: StateClient) -> None:
    """물린 플랫폼의 저장소가 허브 비밀 파일을 열지 않고 상태 답의 파일 관리자·격리 값을 내놓게 붙인다."""
    def bind(store: Any) -> None:
        if getattr(store, "_hub_settings_overlaid", False):
            return
        store.telegram_path = None
        orig_get = store.get_settings

        def overlaid_get_settings() -> Settings:
            return apply_hub_settings(orig_get(), client.status)

        store.get_settings = overlaid_get_settings
        store._hub_settings_overlaid = True

    engine.store_ready.append(bind)
    if getattr(engine, "store", None) is not None:
        bind(engine.store)
