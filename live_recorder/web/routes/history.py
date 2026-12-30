"""경로 묶음: 기록. 다른 묶음을 부르지 않는다."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

from ...core.store import is_existing_file, session_check_path
from ...instance import scope
from ...platforms import registry

if TYPE_CHECKING:
    from ..context import WebContext

log = logging.getLogger("live_recorder.web")

SESSION_KEYS = ("id", "channel_id", "live_id", "title", "source", "note", "started_at", "ended_at", "end_reason",
                "end_detail", "exit_code", "bytes", "media_seconds", "finalize_status", "finalize_detail",
                "first_media_time", "last_media_time", "quality_label", "url_refreshes", "platform", "video_codec",
                "file_missing_at", "deleted_in_app_at", "archived_at")
VIEW_SESSION_KEYS = ("id", "ch", "channel_name", "title", "source", "started_at", "ended_at", "end_reason",
                     "exit_code", "bytes", "media_seconds", "finalize_status", "first_media_time", "last_media_time",
                     "url_refreshes", "file", "file_exists", "timemachine", "video_codec")  # 화면이 수신 방식 표시를 감출지


def build(ctx: "WebContext") -> APIRouter:
    r = APIRouter()
    engine = ctx.engine

    def _session_file_exists(row: dict[str, Any], stat_cache: dict[str, bool]) -> bool | None:
        raw = session_check_path(row)
        if not raw:
            return None
        return is_existing_file(raw, stat_cache)

    def _merge_item(row: dict[str, Any], group_val: Any, stat_cache: dict[str, bool], *, include_meta: bool = True) -> dict[str, Any]:
        vr = row.get("verify_result")
        out_path = row.get("output_path")
        file_exists: bool | None = None
        if row.get("status") == "done" and out_path:
            file_exists = is_existing_file(out_path, stat_cache)
        item: dict[str, Any] = {
            "id": row["id"],
            "group": group_val,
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
            "started_at": row.get("started_at"),
            "ended_at": row.get("ended_at"),
        }
        if include_meta:
            item["file_missing_at"] = row.get("file_missing_at")
            item["archived_at"] = row.get("archived_at")
            item["deleted_in_app_at"] = row.get("deleted_in_app_at")
        return item

    def _merge_map(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        own = scope.platform()
        wanted = {(pid, it["channel_id"], it["live_id"])
                  for it in items
                  if it.get("live_id") and (pid := scope.legacy_platform(it, registry.DEFAULT)) is not None
                  and (own is None or pid == own)}
        if not wanted:
            return {}
        active_or_done = ("done", "queued", "waiting", "running", "paused", "verifying", "moving")
        by_group_sids: dict[tuple[str, tuple[int, ...]], dict[str, Any]] = {}
        for m in engine.store.list_merges(limit=500):
            m_pid = m["platform"] if own is None else scope.legacy_platform(m, registry.DEFAULT)
            if m_pid is None or (own is not None and m_pid != own):
                continue
            key = (m_pid, m["channel_id"], m["live_id"])
            if key not in wanted:
                continue
            prefix = "" if m_pid == registry.DEFAULT else f"{m_pid}:"
            gk = f"{prefix}{m['channel_id']}:{m['live_id']}"
            sids_key = tuple(sorted(int(x) for x in (m.get("session_ids") or [])))
            cur = by_group_sids.get((gk, sids_key))
            if cur is None:
                by_group_sids[(gk, sids_key)] = m
            elif cur["status"] not in active_or_done and m["status"] in active_or_done:
                by_group_sids[(gk, sids_key)] = m
        out: dict[str, list[dict[str, Any]]] = {}
        for (gk, _), m in by_group_sids.items():
            out.setdefault(gk, []).append(m)
        return out

    def _load_history_sync(lo_iso: str | None, hi_iso: str | None, limit: int) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, bool], str]:
        if lo_iso is not None and hi_iso is not None:
            rows = list(reversed(engine.store.sessions_between(lo_iso, hi_iso)[-2000:]))
        else:
            rows = list(reversed(engine.store.list_sessions(None, max(1, min(limit, 200)))))
        order = {(ch.platform, ch.channel_id): (i, ch.name) for i, ch in enumerate(engine.store.list_channels(), 1)}
        stat_cache: dict[str, bool] = {}
        out = []
        own = scope.platform()
        for row in rows:
            pid = scope.legacy_platform(row, registry.DEFAULT)
            if pid is None or (own is not None and pid != own):
                continue
            item = {k: row.get(k) for k in SESSION_KEYS}
            path = row["output_path"] or row["final_path"]
            item["file"] = Path(path).name if path else None
            item["file_exists"] = _session_file_exists(row, stat_cache)
            index, name = order.get((pid, row["channel_id"]), (0, None))
            item["ch"], item["channel_name"] = index, name
            found = registry.find(pid)
            item["timemachine"] = bool(found and found.features.timemachine)  # 화면이 수신 방식 표시를 감출지
            # 같은 방송 묶음. 기본 플랫폼은 예전과 같은 값이고 다른 플랫폼은 앞에 플랫폼을 붙인다
            prefix = "" if pid == registry.DEFAULT else f"{pid}:"
            item["group"] = f"{prefix}{row['channel_id']}:{row['live_id']}" if row.get("live_id") else None
            out.append(item)
        merges_by_group = _merge_map(out)
        # 합치기 출력 파일도 같은 스레드·같은 stat_cache에서 한 번에 확인한다
        for mlist in merges_by_group.values():
            for m in mlist:
                if m.get("status") == "done" and m.get("output_path"):
                    is_existing_file(m["output_path"], stat_cache)
        return out, merges_by_group, stat_cache, engine.store.history_start()

    def _parse_range(start: str | None, end: str | None) -> tuple[str | None, str | None]:
        if not start and not end:
            return None, None
        try:
            lo = datetime.fromisoformat(start or "1970-01-01T00:00:00+00:00").astimezone(timezone.utc)
            hi = datetime.fromisoformat(end or "2999-01-01T00:00:00+00:00").astimezone(timezone.utc)
        except ValueError:
            raise HTTPException(400, "시각 형식이 틀립니다") from None
        if hi <= lo or hi - lo > timedelta(days=40):
            raise HTTPException(400, "구간이 틀립니다(40일까지)")
        return lo.isoformat(timespec="milliseconds"), hi.isoformat(timespec="milliseconds")

    @r.get("/api/view/sessions")
    async def view_sessions(start: str | None = None, end: str | None = None, limit: int = 50):
        """보기 전용 기록. 채널 ID·방송 ID(live_id)·종료·마무리 상세 문장(경로가 들어갈 수 있다)은 넣지 않는다.
        같은 방송 묶음은 이 응답 안에서만 쓰는 번호로 준다."""
        lo_iso, hi_iso = _parse_range(start, end)
        groups: dict[str, int] = {}
        raw_items, merges_by_group, stat_cache, earliest = await ctx.db(_load_history_sync, lo_iso, hi_iso, limit)
        out = []
        for item in raw_items:
            g = item.pop("group")
            view_item = {k: item[k] for k in VIEW_SESSION_KEYS}
            view_item["group"] = groups.setdefault(g, len(groups) + 1) if g else None
            out.append(view_item)
        view_merges = []
        for g, num in groups.items():
            for m in merges_by_group.get(g) or ():
                item = _merge_item(m, num, stat_cache, include_meta=False)
                item.pop("detail", None)  # 보기 전용 응답에는 상세 문장(경로 포함 가능성)을 넣지 않는다
                view_merges.append(item)
        return {"sessions": out, "merges": view_merges, "disk": await ctx.disk_info(), "earliest": earliest}

    @r.get("/api/sessions")
    async def session_list(limit: int = 30, start: str | None = None, end: str | None = None):
        # earliest: 이보다 앞선 주에는 기록이 있을 수 없다(설치 시각과 가장 이른 녹화 중 앞선 것)
        lo_iso, hi_iso = _parse_range(start, end)
        items, merges_by_group, stat_cache, earliest = await ctx.db(_load_history_sync, lo_iso, hi_iso, limit)
        return {"sessions": items,
                "merges": [_merge_item(m, gk, stat_cache) for gk, mlist in merges_by_group.items() for m in mlist],
                "disk": await ctx.disk_info(),
                "earliest": earliest}

    @r.get("/api/sessions/missing")
    async def missing_sessions_summary():
        """지울 수 있는 파일 없는 기록 수(녹화·합치기)를 확인한다."""
        return await ctx.db(engine.store.missing_records, True)

    @r.post("/api/sessions/clean-missing")
    async def clean_missing_sessions():
        """파일 없는 기록을 지운다. 열린·마무리 전·진행 중 합치기·남은 합본의 원본 기록은 제외한다."""
        res = await ctx.db(engine.store.missing_records, False)
        log.info(
            "파일 없는 기록을 정리했다: 총 %d건(녹화 %d건, 합치기 %d건)",
            res["total"],
            res["sessions"],
            res["merges"],
            extra={"event": "missing_records_cleaned", "count": res["total"]},
        )
        return {"deleted": res["total"], "sessions": res["sessions"], "merges": res["merges"]}

    return r
