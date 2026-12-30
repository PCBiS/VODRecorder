"""허브의 로그 경로."""

from __future__ import annotations

import asyncio
import json
import logging
import zipfile
from datetime import datetime, timezone
from functools import partial
from typing import Any, AsyncIterator, Awaitable, BinaryIO, Callable, cast

import anyio
from fastapi import APIRouter, HTTPException, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from .. import logexport
from ..web.routes.logs import ExportBody, build_view
from . import forward
from .context import HubContext

PLATFORM_ZIP_MAX = 32 * 1024 * 1024
PLATFORM_ZIP_SECONDS = 60.0
COPY_BYTES = 256 * 1024
BUSY = "로그 묶음을 만드는 중입니다. 끝난 뒤 다시 누르십시오"
log = logging.getLogger("live_recorder.hub")


class _ZipOutput:
    """ZIP 조각을 받는 탐색 불가 출력. 내보낸 조각은 들고 있지 않는다."""

    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> int:
        if data:
            self.chunks.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> list[bytes]:
        chunks, self.chunks = self.chunks, []
        return chunks


async def _bundle(ctx: HubContext, request: Request, body: ExportBody, files: dict[str, bytes],
                  manifest: dict[str, Any]) -> AsyncIterator[bytes]:
    out = _ZipOutput()
    sources: list[dict[str, Any]] = []
    with zipfile.ZipFile(cast(BinaryIO, out), "w", zipfile.ZIP_DEFLATED) as archive:
        for name in list(files):
            await anyio.to_thread.run_sync(archive.writestr, name, files.pop(name))
            for chunk in out.take():
                yield chunk
        for platform in sorted(ctx.peers):
            access = await ctx.db(ctx.receiver.platform_open, platform)
            if not access.open:
                sources.append({"platform": platform, "status": "off", "reason": "off" if access.state == "ok" else access.state})
                continue
            if access.state != "ok":
                sources.append({"platform": platform, "status": "failed", "reason": access.state})
                continue
            if not isinstance(ctx.forward, forward.Forwarder):
                sources.append({"platform": platform, "status": "failed", "reason": "not_ready"})
                continue
            data, reason = await ctx.forward.export_logs(request, platform, range_key=body.range, strict=body.strict,
                                                        limit=PLATFORM_ZIP_MAX, seconds=PLATFORM_ZIP_SECONDS)
            if data is None:
                sources.append({"platform": platform, "status": "failed", "reason": reason})
                continue
            name = f"platforms/{platform}.zip"
            with data, archive.open(zipfile.ZipInfo(name), "w") as member:
                size = 0
                while chunk := data.read(COPY_BYTES):
                    size += member.write(chunk)
                    for part in out.take():
                        yield part
            for part in out.take():
                yield part
            manifest["files"][name] = {"lines": None, "bytes": size}
            sources.append({"platform": platform, "status": "included", "file": name})
        manifest["sources"] = sources
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
    for part in out.take():
        yield part
    log.info("로그 묶음을 내려 줬다", extra={"event": "log_export"})


class _BundleResponse(Response):
    """묶음을 만드는 때부터 전송 또는 끊김까지 허브의 한 자리를 쓴다."""

    def __init__(self, lock: asyncio.Lock, prepare: Callable[[], Awaitable[forward.RelayResponse]]) -> None:
        super().__init__()
        self.lock, self.prepare = lock, prepare

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.lock.locked():
            await JSONResponse({"detail": BUSY}, status_code=409)(scope, receive, send)
            return
        async with self.lock:
            response = None
            sending = anyio.CancelScope()
            watcher = asyncio.create_task(forward._cancel_on_disconnect(receive, sending))
            try:
                with sending:
                    response = await self.prepare()
                    await response.stream_response(send)
            finally:
                with anyio.CancelScope(shield=True):
                    watcher.cancel()
                    await asyncio.wait([watcher])
                    if response is not None:
                        await response.aclose()


def build(ctx: HubContext) -> APIRouter:
    router = build_view(ctx.cfg, ctx.sessions)
    lock = asyncio.Lock()

    @router.post("/api/logs/export")
    async def export_logs(request: Request, body: ExportBody) -> Response:
        if getattr(request.state, "session", None) is None:
            raise HTTPException(403, "로그인한 세션이 필요합니다")
        proxy: bytes | None = request.app.state.proxy_secret

        async def prepare() -> forward.RelayResponse:
            build_files = partial(logexport.hub_files, ctx.cfg, range_key=body.range, strict=body.strict,
                                  session_secrets=ctx.sessions.secrets(),
                                  proxy_secret=proxy.decode("ascii") if proxy else None,
                                  now=datetime.now(timezone.utc))
            name, files, manifest = await anyio.to_thread.run_sync(build_files)
            return forward.RelayResponse(_bundle(ctx, request, body, files, manifest), headers=[
                (b"content-type", b"application/zip"),
                (b"content-disposition", f'attachment; filename="{name}"'.encode("ascii")),
                (b"cache-control", b"no-store"),
            ])

        return _BundleResponse(lock, prepare)

    return router
