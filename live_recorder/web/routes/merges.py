"""경로 묶음: 나뉜 녹화 합치기와 조각 정리. 다른 묶음을 부르지 않는다."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import StrictBool, StrictInt, StrictStr

from ...core.store import is_existing_file
from ...platforms import registry
from ...recording import merge as merge_mod
from ..auth import Strict

if TYPE_CHECKING:
    from ..context import WebContext


class MergeGroupBody(Strict):
    platform: StrictStr | None = None
    channel_id: StrictStr
    live_id: StrictStr
    session_ids: list[StrictInt] | None = None
    allow_gaps: StrictBool = False


class FragmentDeleteBody(Strict):
    scope: Literal["merged", "all"] = "merged"
    ids: list[StrictInt] | None = None
    keys: list[StrictStr] | None = None
    all: StrictBool = False


def _group_key(platform: str, channel_id: str, live_id: str) -> str:
    prefix = "" if platform == registry.DEFAULT else f"{platform}:"
    return f"{prefix}{channel_id}:{live_id}"


def merge_payload(row: dict[str, Any], stat_cache: dict[str, bool] | None = None) -> dict[str, Any]:
    """응답용 합치기 정보(호스트 절대 경로는 내보내지 않는다)."""
    vr = row.get("verify_result")
    out_path = row.get("output_path")
    file_exists: bool | None = None
    if row.get("status") == "done" and out_path:
        file_exists = is_existing_file(out_path, stat_cache)
    return {
        "id": row["id"],
        "group": _group_key(row["platform"], row["channel_id"], row["live_id"]),
        "platform": row["platform"],
        "channel_id": row["channel_id"],
        "live_id": row["live_id"],
        "session_ids": row.get("session_ids") or [],
        "file": Path(out_path).name if out_path else None,
        "file_exists": file_exists,
        "status": row["status"],
        "detail": row.get("detail") or "",
        "auto": bool(row.get("auto")),
        "bytes": row.get("bytes"),
        "source_bytes": row.get("source_bytes"),
        "media_seconds": row.get("media_seconds"),
        "progress": float(row.get("progress") or 0.0),
        "verified": bool(vr.get("passed")) if isinstance(vr, dict) else None,
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "ended_at": row.get("ended_at"),
        "fragments_deleted": bool(row.get("fragments_deleted_at")),
        "file_missing_at": row.get("file_missing_at"),
        "archived_at": row.get("archived_at"),
        "deleted_in_app_at": row.get("deleted_in_app_at"),
    }


def build(ctx: "WebContext") -> APIRouter:
    r = APIRouter()
    engine = ctx.engine

    @r.get("/api/merges")
    async def merges_list(limit: int = 100):
        """합치기 작업 목록."""
        def load() -> list[dict[str, Any]]:
            stat_cache: dict[str, bool] = {}
            return [merge_payload(m, stat_cache) for m in engine.store.list_merges(None, max(1, min(limit, 500)))]

        return {"merges": await ctx.db(load)}

    @r.get("/api/merges/fragments")
    async def fragment_list(scope: str = "merged"):
        """정리할 수 있는 조각 묶음 목록."""
        try:
            bundles = await ctx.db(engine.merger.list_fragment_bundles, scope)
        except merge_mod.MergeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return {"bundles": bundles, "scope": scope, "total_bytes": sum(int(b.get("bytes") or 0) for b in bundles)}

    @r.post("/api/merges/fragments/delete")
    async def fragment_delete(body: FragmentDeleteBody):
        """선택한 조각 묶음이나 전체를 삭제한다."""
        if not body.all and not body.ids and not body.keys:
            return JSONResponse({"error": "삭제할 조각 묶음을 고르십시오"}, status_code=400)
        try:
            deleted, freed = await ctx.db(
                lambda: engine.merger.delete_fragments(scope=body.scope, ids=body.ids, keys=body.keys, delete_all=body.all)
            )
        except merge_mod.MergeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return {"deleted": deleted, "freed_bytes": freed}

    @r.post("/api/merges/check")
    async def merge_check(body: MergeGroupBody):
        """구간별 합치기 가능 여부와 빈틈·겹침·끊긴 이유를 확인한다."""
        platform = engine.store.resolve_platform(body.channel_id, body.platform)
        elig = await ctx.db(
            lambda: merge_mod.check_group(
                engine.store, ctx.cfg, ctx.cfg.ffprobe, engine.disk_free,
                platform, body.channel_id, body.live_id,
                session_ids=body.session_ids, allow_gaps=body.allow_gaps, auto=False,
            )
        )
        return {
            "eligible": elig.eligible,
            "auto_eligible": elig.auto_eligible,
            "reason": elig.reason,
            "held": elig.reason == merge_mod.PAST_HOLD_REASON,  # 지난 부분을 받는 동안에는 단추를 내지 않는다
            "warning": elig.warning,
            "gaps": elig.gaps,
            "overlaps": elig.overlaps,
            "total_bytes": elig.total_bytes,
            "free_bytes": elig.free_bytes,
            "required_bytes": elig.required_bytes,
            "enough_space": elig.enough_space,
            "file": elig.output_path.name if elig.output_path else None,
            "sessions": [int(s["id"]) for s in elig.sessions],
            "runs": elig.runs,
            "excluded": elig.excluded,
            "ignored_session_ids": elig.ignored_session_ids,
        }

    @r.post("/api/merges", status_code=201)
    async def merge_create(body: MergeGroupBody):
        """나뉜 녹화 묶음(또는 구간)을 합치기 대기열에 넣는다."""
        platform = engine.store.resolve_platform(body.channel_id, body.platform)
        try:
            row = await ctx.db(
                lambda: engine.merger.enqueue(
                    platform, body.channel_id, body.live_id,
                    session_ids=body.session_ids, allow_gaps=body.allow_gaps, auto=False,
                )
            )
        except merge_mod.MergeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return {"merge": merge_payload(row)}

    @r.get("/api/merges/{merge_id}")
    async def merge_detail(merge_id: int):
        """합치기 작업 하나의 상태."""
        def load() -> dict[str, Any] | None:
            row = engine.store.get_merge(merge_id)
            return merge_payload(row, {}) if row is not None else None

        payload = await ctx.db(load)
        if payload is None:
            raise HTTPException(404, "없는 합치기 작업입니다")
        return {"merge": payload}

    return r
