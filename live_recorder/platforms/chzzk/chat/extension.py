"""Opt-in Chzzk chat extension. No worker imports during recorder startup."""
import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from live_recorder.core.extensions import AccessRule, Extension, LOGIN, KEY_VIEW, LogFile
from live_recorder.streaming import ClosingResponse
from . import reader, workerlog

HERE = Path(__file__).resolve().parent
EXPORT = ("exports", "exports/{ident}")  # 원문 식별값이 든 원본 사본. 채팅 읽기와 따로 준다
READ = ("broadcasts", "messages", "participants", "image/{key}")


def available():
    value = os.getenv("CHAT_WORKER_QUEUE")
    if not value:
        return False
    path = Path(value)
    mounted = os.path.ismount(path)
    if not mounted and Path("/proc/self/mountinfo").exists():
        mounted = any(row.split()[4] == str(path) for row in Path("/proc/self/mountinfo").read_text().splitlines())
    return (path.is_absolute() and not path.is_symlink() and mounted
            and path.stat().st_uid == os.getuid() and os.access(path, os.W_OK))


async def body(request):
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 512 * 1024:
            raise HTTPException(413, "요청이 너무 큽니다")
        data.extend(part)
    try:
        obj = json.loads(data)
        if isinstance(obj, dict):
            return obj
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "잘못된 요청입니다")


def read(root, fn, *args):
    try:
        with reader.open_index(root) as db:
            return fn(db, *args)
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "채팅 색인을 열 수 없습니다. 작업기 상태를 확인하세요") from None
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "조회 조건을 확인해 주세요") from None


def by_key(request):
    """접근 키로 온 요청(직접 또는 허브가 넘긴 것)."""
    identity = getattr(request.state, "hub_identity", None) or {}
    return getattr(request.state, "api_key", None) is not None or identity.get("auth") == "key"


def archive(root, name):
    if (not isinstance(name, str) or not re.fullmatch(r"[^./][^/]*/[^./][^/]*_(live|off)\.jsonl", name)
            or "\x00" in name):
        raise HTTPException(400, "올바르지 않은 기록입니다")
    path = root / name
    if path.parent.is_symlink() or path.is_symlink():
        raise HTTPException(403, "허용되지 않은 경로입니다")
    if not path.exists():
        path = path.with_suffix(".jsonl.gz")
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise HTTPException(404, "기록을 찾을 수 없습니다")
    return path


class Chat(Extension):
    name = "chzzk_chat"
    title = "채팅"
    description = "치지직 방송 중·방송 밖 채팅을 별도 작업기로 수집하고 검색합니다."
    version = "1.0"
    requires_platforms = ("chzzk",)
    ui_dir = HERE / "ui"
    static_dir = HERE / "static"
    scripts = ("chat.js",)
    styles = ("chat.css",)
    log_fields = workerlog.FIELDS
    html = {"nav": "nav.html", "views": "view.html", "settings-tabs": "tab.html", "settings-panels": "panel.html"}
    access_rules = tuple(AccessRule("GET", "/api/chat/" + path, LOGIN, KEY_VIEW, key_extra="chat_read") for path in READ) + tuple(
        AccessRule("GET", "/api/chat/" + path, LOGIN, KEY_VIEW, key_extra="chat_export") for path in EXPORT) + (
        AccessRule("GET", "/api/chat/state", LOGIN), AccessRule("PUT", "/api/chat/settings", LOGIN),
        AccessRule("GET", "/api/chat/download", LOGIN), AccessRule("POST", "/api/chat/delete", LOGIN),
        AccessRule("POST", "/api/chat/mcp", LOGIN, KEY_VIEW, key_extra="chat_read"))

    def available(self, cfg):
        try:
            from chat_worker import protocol
            return available()
        except (ImportError, OSError):
            return False

    def open_storage(self, ctx):
        from .control import Control
        from .export import Cache
        ctx.chat = Control(ctx)
        ctx.chat.exports, ctx.chat.export_cache = {}, Cache()
        try:
            ctx.chat.load()
        except Exception:
            ctx.chat.broken = True

    async def start(self, ctx):
        c = ctx.chat
        task = getattr(c, "task", None)
        if not c.broken and (task is None or task.done()):
            c.task = asyncio.create_task(c.run())

    async def stop(self, ctx):
        if hasattr(ctx.chat, "task"):
            await ctx.chat.stop()

    def log_export(self, ctx):
        rows = getattr(ctx.chat, "worker_rows", None)
        return [LogFile("ext/chzzk_chat/worker.jsonl", list(rows))] if rows else []

    def diagnostics(self, ctx):
        from .control import safe_status
        s = safe_status(ctx.chat.queue)
        rows = list(s["channels"].values())
        return dict(online=s["online"], channels=len(rows), connected=sum(x["state"] == "connected" for x in rows),
                    failing=sum("failing" in x for x in rows),
                    last=max((x.get("last", 0) for x in rows), default=0),
                    workerLogSkipped=getattr(ctx.chat, "worker_skipped", 0), **s["storage"])

    def routes(self, ctx):
        from chat_worker import protocol as p
        from live_recorder.platforms import registry
        from .control import safe_status, snapshot, name_for, ID
        router = APIRouter(prefix="/api/chat")

        @router.get("/state")
        async def state():
            c = ctx.chat
            result = safe_status(c.queue)
            ids = {r["id"] for r in c.rows if r.get("enabled")}
            result["channels"] = {k: v for k, v in result["channels"].items() if k in ids}
            for key in ("waiting", "idle"):
                if isinstance(result.get(key), list):
                    result[key] = [x for x in result[key] if x in ids]
            result["events"] = [e for e in result.get("events") or [] if e.get("id") in ids]
            result.update(rows=c.rows, settings=c.settings, follows=c.follows, broken=c.broken)
            return result

        @router.put("/settings")
        async def settings(request: Request):
            c = ctx.chat
            data = await body(request)
            try:
                limit, excluded = data["limit"], data["excluded"]
                if (not isinstance(excluded, list) or not all(isinstance(x, str) and ID.fullmatch(x) for x in excluded)
                        or type(data["recording"]) is not bool or not isinstance(data["channels"], list)):
                    raise ValueError
                rows = []
                for entry in data["channels"]:
                    cid = registry.get("chzzk").parse_channel(entry["id"])
                    if entry["source"] not in ("manual", "follow"):
                        raise ValueError
                    enabled = entry["enabled"]
                    if entry["source"] == "manual" and not any(
                            x["id"] == cid and x["source"] == "manual" for x in c.settings["channels"]):
                        enabled = False
                    rows.append(dict(id=cid, name=name_for(entry.get("name"), cid),
                                     enabled=enabled, source=entry["source"]))
                cfg = dict(limit=limit, excluded=excluded, recording=data["recording"],
                           channels=rows, delete=data["delete"], gap=data.get("gap", c.settings.get("gap", p.GAP_DEFAULT)))
                p.validate(dict(cfg, version=1))
                c.refresh(cfg)
            except (KeyError, TypeError, ValueError, RecursionError):
                raise HTTPException(400, "채널 주소, 중복, 수집 상한, 방송 확인 간격(5~600초)을 확인해 주세요") from None
            except OSError:
                raise HTTPException(503, "작업기 설정을 저장하지 못했습니다") from None
            c.broken = False
            await self.start(ctx)
            return await state()

        @router.get("/broadcasts")
        def broadcasts(request: Request):
            args = {k: v for k, v in request.query_params.items() if k in ("from", "to", "session", "streamer")}
            items = read(ctx.chat.root, reader.broadcasts, args)
            videos = ctx.store.chat_recordings(self.requires_platforms[0], [x["session_id"] for x in items])
            for item in items:
                item["recorded"] = item["session_id"] in videos
            return items

        @router.get("/messages")
        def messages(request: Request, broadcast: str, field: str = "message", q: str = "", offset: int = 0):
            if field not in ("message", "nickname", "uid") or not 0 <= offset <= 10_000_000:
                raise HTTPException(400, "조회 조건을 확인해 주세요")
            if field == "uid" and by_key(request):
                raise HTTPException(403, "접근 키로는 사용자 ID 검색을 할 수 없습니다")
            param = {"message": "query", "nickname": "user", "uid": "uid"}[field]
            return read(ctx.chat.root, reader.messages, {param: q}, [broadcast], offset, 150, True)

        @router.get("/participants")
        def participants(broadcast: str):
            return [dict(nickname=row["nickname"], count=row["n"])
                    for row in read(ctx.chat.root, reader.chatters, broadcast, 100)]

        @router.get("/image/{key}")
        def image(key: str):
            folder = ctx.chat.root / ".chzzk-emoji" / "files"
            if not re.fullmatch("[a-f0-9]{32}", key) or folder.is_symlink() or folder.parent.is_symlink():
                raise HTTPException(404)
            path = folder / key
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024**2:
                raise HTTPException(404)
            data = path.read_bytes()
            for signature, mime in ((b"GIF8", "gif"), (b"\x89PNG", "png"), (b"RIFF", "webp"), (b"\xff\xd8", "jpeg")):
                if data.startswith(signature):
                    return Response(data, media_type="image/" + mime)
            raise HTTPException(404)

        from . import export

        @router.get("/exports")
        def exports():
            return read(ctx.chat.root, export.manifest, ctx)

        @router.get("/exports/{ident}")
        def sidecar(ident: str):
            plan = ctx.chat.exports.get(ident)
            if not plan:
                raise HTTPException(404, "내보내기 목록을 다시 조회해 주세요")
            return ClosingResponse(export.download(ctx.chat.root, plan), media_type="application/gzip",
                                   headers={"Cache-Control": "no-store", "Content-Length": str(plan[0]["bytes"])})

        @router.get("/download")
        def download(broadcast: str):
            path = archive(ctx.chat.root, broadcast)
            file = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")
            def blocks():
                with file:
                    while chunk := file.read(65536):
                        yield chunk
            suffix = ".gz" if path.suffix == ".gz" else ""
            return ClosingResponse(blocks(), cleanup=file.close, media_type="application/octet-stream",
                                   headers={"Content-Disposition": f'attachment; filename="chat.jsonl{suffix}"'})

        @router.post("/delete")
        async def delete(request: Request):
            c = ctx.chat
            if not c.settings["delete"]:
                raise HTTPException(403, "설정에서 삭제를 허용해 주세요")
            name = (await body(request)).get("broadcast")
            if archive(c.root, name).suffix != ".gz":
                raise HTTPException(409, "압축이 완료된 기록만 지울 수 있습니다")
            status = snapshot(c.queue, "status.json")
            if not safe_status(c.queue)["online"] or (c.queue / "delete.json").exists():
                raise HTTPException(409, "작업기 응답을 기다리고 있습니다")
            p.publish(c.queue, "delete.json", path=name, boot=status.get("boot"))
            return {"queued": True}

        @router.post("/mcp")
        async def mcp(request: Request):
            from .mcp import handle
            key = getattr(request.state, "api_key", None)
            if not key or key.get("chat_read") is not True:
                raise HTTPException(403, "채팅 읽기 키가 필요합니다")
            return await asyncio.to_thread(handle, ctx, key["name"], await body(request))

        return router


EXTENSION = Chat()
