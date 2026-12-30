"""허브의 API 문서와, 접근 키로 열 수 있는 허브 자기 경로.

`/api/openapi.json`은 허브 자기 경로만 담고, 열린 플랫폼은 문서 주소만 알린다. 플랫폼 문서를 받아 오거나 합치지 않는다.
`/api/guide`는 안내 글 한 벌에 열린 플랫폼의 접두를 붙인다.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.routing import APIRoute, RouteContext, iter_route_contexts

from .. import PROGRAM_NAME
from ..web.access import KEY_NONE, KEY_VIEW
from ..web.guide_page import render as render_guide
from ..web.routes.apikeys import GUIDE, openapi_document
from .context import HubContext

ARCHIVE_SCOPE = "archive"
# 접근 키로 열 수 있는 허브 자기 경로와 필요한 권한. 관문(webapp.guard)과 기계용 문서가 함께 본다. 없는 경로는 키로 403이다
KEY_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/api/openapi.json"): KEY_VIEW,
    ("GET", "/api/guide"): KEY_VIEW,
    ("GET", "/api/archive/candidates"): ARCHIVE_SCOPE,
    ("GET", "/api/archive/recording"): ARCHIVE_SCOPE,
    ("POST", "/api/archive/delete"): ARCHIVE_SCOPE,
    ("POST", "/api/archive/notify"): ARCHIVE_SCOPE,
}
# 플랫폼이 보고한 이름이 표·코드·태그·링크가 되지 않게 모양이 같은 전각 글자로 바꾼다. 안내 화면은 역빗금 이스케이프와
# 문자 참조를 풀지 않으므로 원문과 화면에서 함께 읽히는 방법을 쓴다
_MARKUP = str.maketrans({"|": "｜", "`": "｀", "<": "＜", ">": "＞", "[": "［", "]": "］", "*": "＊", "\\": "＼"})
_BEFORE = "\n## 인증\n"


def key_opens(scope: str, method: str, path: str) -> bool:
    """그 권한(scope)의 키로 허브의 이 경로를 여는가. 아카이브 키는 아카이브 경로만, 보기·운영 키는 문서만 연다."""
    need = KEY_ROUTES.get((method, path))
    if need is None:
        return False
    return (scope == ARCHIVE_SCOPE) == (need == ARCHIVE_SCOPE)


class _KeyAccess:
    """`openapi_document`가 묻는 접근 규칙(경로의 키 권한)."""

    def key(self, method: str, path: str) -> str:
        return KEY_ROUTES.get((method, path), KEY_NONE)


def _documented(app: FastAPI) -> list[RouteContext]:
    """문서에 실을 경로. 먼저 골라야 세션 전용 경로의 스키마가 문서에 섞이지 않는다."""
    return [c for c in iter_route_contexts(app.routes)
            if isinstance(c.original_route, APIRoute) and c.path is not None
            and any((method, c.path) in KEY_ROUTES for method in c.methods or ())]


def open_platforms(ctx: HubContext) -> list[dict[str, str]]:
    """열린 플랫폼과 문서 주소. 순서는 `GET /api/platforms`와 같다. DB를 읽으므로 작업 스레드에서 부른다."""
    return [{"id": pid, "name": ctx.store.platform_name(pid), "prefix": f"/p/{pid}",
             "openapi": f"/p/{pid}/api/openapi.json", "guide": f"/p/{pid}/api/guide"}
            for pid in ctx.peers if ctx.receiver.platform_open(pid).open]


def platform_section(platforms: list[dict[str, str]]) -> str:
    """안내 글의 "플랫폼 주소" 절."""
    if not platforms:
        return "\n## 플랫폼 주소\n\n열려 있는 플랫폼이 없습니다.\n"
    rows = "".join(f"| {' '.join(p['name'].split()).translate(_MARKUP)} | {p['prefix']} | {p['openapi']} |\n" for p in platforms)
    return ("\n## 플랫폼 주소\n\n플랫폼의 경로는 아래 접두 뒤에 붙여 부릅니다.\n\n"
            f"| 플랫폼 | 접두 | OpenAPI |\n|---|---|---|\n{rows}")


def guide_text(platforms: list[dict[str, str]]) -> str:
    head, mark, tail = GUIDE.read_text(encoding="utf-8").partition(_BEFORE)
    return head + platform_section(platforms) + mark + tail


def build(ctx: HubContext) -> APIRouter:
    r = APIRouter()
    cache: dict[str, Any] = {}

    @r.get("/api/openapi.json")
    async def openapi_json() -> dict[str, Any]:
        if "doc" not in cache:
            cache["doc"] = openapi_document(ctx.app, _KeyAccess(), routes=_documented(ctx.app))
        return {**cache["doc"], "x-platforms": await ctx.db(open_platforms, ctx)}

    @r.get("/api/guide")
    async def guide(request: Request, format: str | None = None) -> Response:
        text = guide_text(await ctx.db(open_platforms, ctx))
        # 브라우저로 열면 문서 화면, 프로그램이 받으면 원문 그대로(플랫폼의 안내 글과 같다)
        if format != "md" and "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(render_guide(text, PROGRAM_NAME))
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    return r


__all__ = ["KEY_ROUTES", "build", "guide_text", "key_opens", "open_platforms"]
