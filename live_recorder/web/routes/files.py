"""경로 묶음: 파일 관리자. 허용 루트와 잠금 대상은 중심부와 다른 묶음·확장이 `ctx`에 단 원천에서 모은다.
주소 자체는 허브와 함께 쓰는 `web.filesapi`에 있다. 다른 묶음을 부르지 않는다."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter

from ... import files
from ...core import store as st
from ...core.config import Settings
from ...instance import scope
from ...platforms import registry
from .. import filesapi

if TYPE_CHECKING:
    from ..context import WebContext


def make_manager(ctx: "WebContext", after_check=None) -> files.FileManager:
    engine = ctx.engine

    def file_roots() -> list[tuple[str, str, str]]:
        """설정한 목록, 플랫폼 역할의 자기 플랫폼 폴더, 채널 저장 폴더, 켜진 확장이 내놓은 폴더.
        플랫폼 역할에서는 설정한 목록도 자기 플랫폼 폴더 안인 것만 내놓는다."""
        settings = engine.store.get_settings()
        own = scope.platform()
        out = [(path, path, "setting") for path in settings.fm_roots
               if not own or st.output_dir_problem(ctx.cfg.record_root, path) is None]
        if own:
            try:
                out.append((str(st.output_root(ctx.cfg.record_root)), f"플랫폼: {own}", "platform"))
            except st.ValidationError:
                pass
        for ch in engine.store.list_channels():
            if own and st.output_dir_problem(ctx.cfg.record_root, ch.output_dir) is not None:
                continue
            out.append((ch.output_dir, f"채널: {ch.name}", "channel"))
        return out + ctx.extensions.file_roots()  # 켜진 확장의 허용 폴더(다시보기 저장 폴더 등)

    def protected():
        for platform in registry.known_names():
            folder = ctx.cfg.record_root / platform
            yield folder
            yield folder / "downloads"

    def locked() -> list:
        return list(engine.locked_paths()) + ctx.extensions.lock_targets()

    def on_change(op: str, old_real: str, new_real: str | None) -> None:
        if engine.store is not None:
            engine.store.handle_file_change(op, old_real, new_real)

    return files.FileManager(ctx.cfg.data_dir, file_roots, locked, after_check=after_check, log_dir=ctx.cfg.log_dir,
                             on_change=on_change, protected=protected)


def build(ctx: "WebContext") -> APIRouter:
    async def fresh() -> Settings:
        return await ctx.db(ctx.engine.store.get_settings)

    return filesapi.build(ctx.app, filesapi.Desk(
        reader=ctx.file_manager, changes=ctx.file_manager, settings=ctx.current_settings, fresh_settings=fresh,
        annotate=ctx.extensions.file_annotations, zip_semaphore=ctx.zip_semaphore))
