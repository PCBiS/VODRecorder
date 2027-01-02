"""접근 키 관리와 API 문서.

- `GET/POST /api/keys`, `PUT/DELETE /api/keys/{key_id}`: 관리자(로그인한 세션)만. 키로는 열리지 않는다.
- `GET /api/openapi.json`: 키로 열 수 있는 경로만 담은 기계용 문서. 접근 규칙 표와 경로 정의에서 만든다.
- `GET /api/guide`: 사람과 AI용 안내 글(마크다운). 저장소의 `docs/API.md`와 같은 글이다(시험이 견준다).
  브라우저(Accept에 text/html)가 열면 같은 글을 목차가 있는 문서 화면으로 보인다. `?format=md`면 늘 원문이다.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from ... import PROGRAM_NAME, __version__
from ...core import apikeys
from ..access import KEY_NONE, KEY_OPERATE
from ..guide_page import render as render_guide

log = logging.getLogger("live_recorder.web")

GUIDE = Path(__file__).resolve().parent.parent / "api_guide.md"
DISABLED = "접근 키 기능이 꺼져 있습니다"
PERMISSION_TEXT = {"view": "보기", "operate": "운영", "archive": "아카이브"}
ERRORS = {"401": "접근 키가 없거나 맞지 않습니다", "403": "권한이 없거나 키로 열 수 없는 경로입니다",
          "404": "찾을 수 없습니다", "409": "지금은 할 수 없습니다(녹화 중, 꺼진 플랫폼 등)", "422": "입력이 맞지 않습니다",
          "429": "요청 제한을 넘었습니다(Retry-After 초 뒤 다시)"}


class KeyPermission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_read: StrictBool | None = None
    extras: list[StrictStr] | None = None


class KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StrictStr
    scope: StrictStr
    expiry: StrictStr = "none"
    chat_read: StrictBool = False
    extras: list[StrictStr] | None = None


_ID = r"(?<![\w-])[A-Z]{2,3}-\d+(?:[~·]\d+)*(?:,\s*\d+(?:~\d+)?(?![\d.]?\d))*"
_IDS = rf"{_ID}(?:\s*[,·]\s*{_ID})*"


def clean_text(text: str) -> str:
    """경로 설명(docstring)에 든 개발용 요구 번호를 뗀다. 문서에는 뜻만 남긴다."""
    import re

    text = re.sub(rf"\s*\(\s*{_IDS}\s*\)", "", text)
    text = re.sub(rf"(?m)^(\s*){_IDS}\s*(?:보기 경로)?[.:]?\s*", r"\1", text)
    text = re.sub(rf"(?<![\w-]){_IDS}[.:]\s*", "", text)
    return text.strip()


def openapi_document(app, access, routes=None) -> dict[str, Any]:
    """키로 열 수 있는 경로만. 경로마다 필요한 권한(`x-permission`)·입력·응답·오류.
    routes를 주면 앱의 전체 경로 대신 그것만 본다(남는 경로의 스키마만 문서에 실린다)."""
    doc = get_openapi(title=f"{PROGRAM_NAME} API", version=__version__, routes=app.routes if routes is None else routes,
                      description="접근 키(`Authorization: Bearer vr_…`)로 부를 수 있는 경로입니다. 안내 글은 /api/guide 에 있습니다.")
    doc.setdefault("components", {}).setdefault("securitySchemes", {})["bearer"] = {"type": "http", "scheme": "bearer"}
    doc["components"].setdefault("schemas", {})["Error"] = {
        "type": "object", "required": ["detail", "code"],
        "properties": {"detail": {"type": "string"}, "code": {"type": "string"}}}
    doc["security"] = [{"bearer": []}]
    for path, ops in list(doc.get("paths", {}).items()):
        for method in list(ops):
            perm = access.key(method.upper(), path)
            if perm == KEY_NONE:
                del ops[method]
                continue
            op = ops[method]
            op["x-permission"] = perm
            if path == "/api/chat/exports" or path.startswith("/api/chat/exports/"):
                op["x-chat-export"] = True
                op["description"] = "채팅 원본 내보내기(chat_export) 권한이 필요합니다."
            elif path.startswith("/api/chat/"):
                op["x-chat-read"] = True
                op["description"] = "채팅 읽기 표시를 켠 키만 사용할 수 있습니다."
            for field in ("summary", "description"):
                if op.get(field):
                    op[field] = clean_text(op[field])
            op["description"] = (op.get("description") or "").strip() + f"\n\n필요한 권한: {PERMISSION_TEXT[perm]}"
            responses = op.setdefault("responses", {})
            for code, text in ERRORS.items():
                if code == "403" or code not in responses:
                    responses[code] = {"description": text,
                                       "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
            responses.pop("400", None)
        if not ops:
            del doc["paths"][path]
    return doc


def build_keys(ctx) -> APIRouter:
    r = APIRouter()

    def need_keys():
        if ctx.keys is None:
            raise HTTPException(404, DISABLED)
        return ctx.keys

    @r.get("/api/keys")
    async def keys_list():
        if ctx.keys is None:
            return {"enabled": False, "keys": [], "max": apikeys.MAX_KEYS}
        return {"enabled": True, "keys": await ctx.db(ctx.keys.list), "max": apikeys.MAX_KEYS,
                "scopes": ctx.keys.scopes, "extras": sorted(ctx.keys.declared()), "expiries": list(apikeys.EXPIRY_DAYS), "guide": "/api/guide",
                "openapi": "/api/openapi.json"}

    @r.post("/api/keys", status_code=201)
    async def keys_create(body: KeyBody):
        store = need_keys()
        if await ctx.account_generation() is None:
            raise HTTPException(403, "관리자 계정이 없어 접근 키를 만들 수 없습니다")  # 보기 전용 모드
        try:
            value, row = await ctx.db(store.create, body.name, body.scope, body.expiry, body.chat_read, body.extras)
        except apikeys.ApiKeyError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        log.info("접근 키 발급", extra={"event": "api_key_created", "key_name": row["name"], "key_prefix": row["prefix"],
                                        "scope": row["scope"]})
        return {"value": value, "key": row,
                "note": "이 값은 지금만 보입니다. 다시 볼 수 없으니 안전한 곳에 적어 두십시오."}

    @r.put("/api/keys/{key_id}")
    async def keys_permissions(key_id: str, body: KeyPermission):
        store = need_keys()
        if await ctx.account_generation() is None:
            raise HTTPException(403, "관리자 로그인이 필요합니다")
        rows = {k["id"]: k for k in await ctx.db(store.list)}
        try:
            if key_id not in rows or not await ctx.db(store.set_extras, key_id, body.chat_read, body.extras):
                raise HTTPException(404, "없는 접근 키")
        except apikeys.ApiKeyError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if body.extras is not None:
            log.info("덧붙은 권한 변경", extra={"event": "api_key_extras_changed", "key_name": rows[key_id]["name"],
                                               "key_prefix": rows[key_id]["prefix"]})
        else:
            log.info("채팅 읽기 허용" if body.chat_read else "채팅 읽기 회수",
                     extra={"event": "api_key_chat_changed", "key_name": rows[key_id]["name"],
                            "key_prefix": rows[key_id]["prefix"]})
        return {"ok": True}

    @r.delete("/api/keys/{key_id}")
    async def keys_revoke(key_id: str):
        store = need_keys()
        rows = {k["id"]: k for k in await ctx.db(store.list)}
        if key_id not in rows or not await ctx.db(store.revoke, key_id):
            raise HTTPException(404, "없는 접근 키")
        ctx.key_rates.forget(key_id)
        log.info("접근 키 폐기", extra={"event": "api_key_revoked", "key_name": rows[key_id]["name"],
                                        "key_prefix": rows[key_id]["prefix"]})
        return {"ok": True}

    return r


def build(ctx) -> APIRouter:
    """접근 키 관리와 API 문서(역할 없는 실행). 허브는 키 관리만, 허브에 물린 플랫폼은 문서만 낸다."""
    r = APIRouter()
    r.include_router(build_keys(ctx))
    r.include_router(build_docs(ctx))
    return r


def outer_prefix(request: Request) -> str:
    """허브가 넘긴 요청이면 바깥 주소의 접두(`/p/<플랫폼>`), 아니면 빈 글."""
    identity = getattr(request.state, "hub_identity", None)
    return identity["prefix"] if identity else ""


def build_docs(ctx) -> APIRouter:
    """API 문서 둘(OpenAPI, 안내 글). 이 앱의 경로 표로 만든다. 접근 키 파일은 읽지 않는다."""
    r = APIRouter()

    @r.get("/api/openapi.json")
    async def openapi_json(request: Request):
        cache = ctx.app.state.__dict__.setdefault("_openapi", {})
        if "doc" not in cache:
            cache["doc"] = openapi_document(ctx.app, ctx.app.state.access)
        prefix = outer_prefix(request)
        # 허브 뒤에서는 바깥 주소가 `<접두>/api/…`다. 경로 표는 그대로 두고 서버 주소로 알린다
        return {**cache["doc"], "servers": [{"url": prefix}]} if prefix else cache["doc"]

    @r.get("/api/guide")
    async def guide(request: Request, format: str | None = None):
        text = GUIDE.read_text(encoding="utf-8")
        if not outer_prefix(request):
            text = text.partition("\n## 허브 전용 아카이브\n")[0]
        # 브라우저로 열면 문서 화면, 프로그램(curl, AI 도구 등)이 받으면 원문 그대로
        if format != "md" and "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(render_guide(text, PROGRAM_NAME, outer_prefix(request)))
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    return r


__all__ = ["build", "build_docs", "build_keys", "openapi_document", "KEY_OPERATE"]
