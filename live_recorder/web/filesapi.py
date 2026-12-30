"""파일 관리자의 주소들. 역할 없는 실행·플랫폼의 web과 허브가 함께 쓴다.

목록·내려받기는 `Desk.reader`로 직접 읽고, 바꾸기는 `Desk.changes`에 맡긴다. 이 모듈은 녹화 엔진과 저장소를 모른다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import parse_qs, quote

import anyio

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import StrictStr, ValidationError

from .. import files
from ..core.config import Settings
from ..core.naming import seoul
from ..streaming import ClosingResponse, once, stream_file
from .auth import Strict

log = logging.getLogger("live_recorder.web")


class Changes(Protocol):
    """파일을 바꾸는 쪽. `files.FileManager`가 이 꼴이고, 허브는 주인에게 맡기는 것을 준다."""

    def mkdir(self, root_key: object, rel: object, name: object) -> None: ...

    def rename(self, root_key: object, rel: object, new_name: object) -> str: ...

    def move(self, root_key: object, rels: object, dest_root: object, dest_rel: object) -> int: ...

    def delete(self, root_key: object, rels: object, mode: object, trash_enabled: bool) -> int: ...


@dataclass
class Desk:
    """주소들이 쓰는 것. `annotate`는 목록의 항목에 덧붙이는 함수로 스레드에서 부른다."""

    reader: files.FileManager
    changes: Changes
    settings: Callable[[], Awaitable[Settings]]
    fresh_settings: Callable[[], Awaitable[Settings]]
    annotate: Callable[[str, str, list[dict[str, Any]]], Any]
    zip_semaphore: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(2))
    off_roots: Callable[[list[files.Root]], set[str]] | None = None


# 아래 모델의 필드 이름은 files.FIELDS와 같아야 한다(시험이 확인한다)
class DownloadZipBody(Strict):
    root: StrictStr
    paths: list[StrictStr]


def _parse_zip_json(raw: bytes) -> DownloadZipBody:
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise files.FileError(400, "요청 본문이 올바른 JSON이 아닙니다") from None
    if not isinstance(data, dict):
        raise files.FileError(400, "요청 본문은 객체여야 합니다")
    try:
        return DownloadZipBody.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None


def _parse_zip_form(raw: bytes) -> DownloadZipBody:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise files.FileError(400, "요청 본문 인코딩이 올바르지 않습니다") from None
    qs = parse_qs(text, keep_blank_values=True)
    unknown = set(qs) - {"root", "paths", "csrf_token"}
    if unknown:
        raise files.FileError(400, "알 수 없는 필드가 있습니다")
    roots = qs.get("root") or []
    if len(roots) != 1:
        raise files.FileError(400, "root가 올바르지 않습니다")
    paths = qs.get("paths") or []
    try:
        return DownloadZipBody.model_validate({"root": roots[0], "paths": paths})
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None


class MkdirBody(Strict):
    root: StrictStr
    path: StrictStr = ""
    name: StrictStr


class RenameBody(Strict):
    root: StrictStr
    path: StrictStr
    new_name: StrictStr


class MoveBody(Strict):
    root: StrictStr
    paths: list[StrictStr]
    dest_root: StrictStr
    dest_path: StrictStr = ""


class DeleteBody(Strict):
    root: StrictStr
    paths: list[StrictStr]
    mode: StrictStr


def build(app: FastAPI, desk: Desk) -> APIRouter:
    file_manager = desk.reader

    @app.exception_handler(files.FileError)
    async def file_error(request: Request, exc: files.FileError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    async def require_files() -> Settings:
        """꺼져 있으면 파일 관련 경로가 모두 거부한다. 이 라우터의 모든 경로에 걸린다."""
        settings = await desk.settings()
        if not settings.fm_enabled:
            raise files.FileError(403, "파일 관리자가 꺼져 있습니다")
        return settings

    def writable(settings: Settings) -> None:
        if settings.fm_readonly:
            raise files.FileError(403, "읽기 전용입니다")

    fm = APIRouter(prefix="/api/files", dependencies=[Depends(require_files)])

    @fm.get("/roots")
    async def files_roots(settings: Settings = Depends(require_files)):
        roots = await asyncio.to_thread(file_manager.roots)
        usage = {u["key"]: u for u in await asyncio.to_thread(file_manager.usage)}
        shown = [{"key": r.key, "label": r.label, "source": r.source, "usage": usage.get(r.key)} for r in roots]
        if desk.off_roots is not None:
            off = await asyncio.to_thread(desk.off_roots, roots)
            for entry, root in zip(shown, roots):
                entry["off"] = root.key in off
        return {"roots": shown,
                "readonly": settings.fm_readonly, "delete_mode": "trash" if settings.fm_trash else "permanent",
                "show_hidden": settings.fm_show_hidden, "fields": files.FIELDS}

    @fm.get("/list")
    async def files_list(root: str, path: str = "", settings: Settings = Depends(require_files)):
        data = await asyncio.to_thread(file_manager.list_dir, root, path, settings.fm_show_hidden)
        try:  # 켜진 확장이 항목에 덧붙인다. 루트의 실제 경로는 화면에 보내지 않는다
            owner = await asyncio.to_thread(file_manager.get_root, data["root"])
            await asyncio.to_thread(desk.annotate, owner.path, data["path"], data["entries"])
        except files.FileError:
            pass
        return data

    @fm.get("/download")
    async def files_download(root: str, path: str):
        settings = await desk.fresh_settings()
        fd, size, name = await asyncio.to_thread(file_manager.open_file, root, path, settings.fm_show_hidden)
        return stream_file(fd, size, name)

    @fm.post("/download-zip")
    async def files_download_zip(request: Request):
        """고른 파일·폴더를 압축하지 않은(STORE) ZIP으로 내려받는다."""
        settings = await desk.fresh_settings()
        raw = await request.body()
        ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        body = _parse_zip_form(raw) if ctype == "application/x-www-form-urlencoded" else _parse_zip_json(raw)
        if not desk.zip_semaphore.acquire(blocking=False):
            raise files.FileError(429, "동시에 할 수 있는 일괄 다운로드는 2개까지입니다. 잠시 뒤 다시 시도하십시오")
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                desk.zip_semaphore.release()

        try:
            max_bytes = settings.fm_zip_max_gib * (1024 ** 3)
            plan = await asyncio.to_thread(file_manager.prepare_zip, body.root, body.paths, settings.fm_show_hidden, max_bytes)
        except BaseException:
            release()
            raise

        stamp = datetime.now(timezone.utc).astimezone(seoul()).strftime("%Y%m%d-%H%M%S")
        zip_name = f"{plan.folder_name}_{stamp}.zip"
        disposition = "attachment; filename*=UTF-8''" + quote(zip_name, safe="")
        log.info(
            "일괄 다운로드 시작 %s (파일 %d개, 빠진 %d개, %d bytes)",
            zip_name, plan.file_count, plan.missing_count, plan.total_bytes,
            extra={"event": "files_zip_start", "file_count": plan.file_count,
                   "missing_count": plan.missing_count, "bytes": plan.total_bytes},
        )
        streamer = files.ZipStreamer(plan)
        completed = False

        def finish() -> None:
            disconnected = not completed
            try:
                streamer.close()
            finally:
                release()
                level = logging.WARNING if disconnected else logging.INFO
                log.log(
                    level,
                    "일괄 다운로드 끝 %s (파일 %d개, 보낸 %d bytes, 빠진 %d개, 끊김=%s)",
                    zip_name, plan.file_count, streamer.sent_bytes, plan.missing_count, disconnected,
                    extra={"event": "files_zip_end", "file_count": plan.file_count,
                           "missing_count": plan.missing_count, "bytes": streamer.sent_bytes,
                           "disconnected": disconnected},
                )

        finish_once = once(finish)  # 본문의 finally와 응답이 함께 부른다

        async def stream():
            nonlocal completed
            try:
                while True:
                    chunk = await asyncio.to_thread(streamer.next_chunk)
                    if chunk is None:
                        completed = True
                        break
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await asyncio.to_thread(finish_once)

        return ClosingResponse(
            stream(),
            cleanup=finish_once,
            media_type="application/zip",
            headers={"Content-Disposition": disposition, "Content-Length": str(plan.total_bytes)},
        )

    @fm.post("/mkdir")
    async def files_mkdir(body: MkdirBody, settings: Settings = Depends(require_files)):
        writable(settings)
        await asyncio.to_thread(desk.changes.mkdir, body.root, body.path, body.name)
        return {"ok": True}

    @fm.post("/rename")
    async def files_rename(body: RenameBody, settings: Settings = Depends(require_files)):
        writable(settings)
        return {"path": await asyncio.to_thread(desk.changes.rename, body.root, body.path, body.new_name)}

    @fm.post("/move")
    async def files_move(body: MoveBody, settings: Settings = Depends(require_files)):
        writable(settings)
        return {"moved": await asyncio.to_thread(desk.changes.move, body.root, body.paths, body.dest_root, body.dest_path)}

    @fm.post("/delete")
    async def files_delete(body: DeleteBody, settings: Settings = Depends(require_files)):
        writable(settings)
        return {"deleted": await asyncio.to_thread(desk.changes.delete, body.root, body.paths, body.mode, settings.fm_trash)}

    return fm
