"""아카이브 전용 허브 경로."""

from __future__ import annotations

import ipaddress
import logging
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from .. import files
from ..archive_scan import eligible, scan, stamp
from ..core import link, telegram
from ..core.pathguard import Locked, guard
from ..web.auth import client_address
from .context import HubContext
from .filedesk import ANSWER_PAUSE, FileDesk

log = logging.getLogger("live_recorder.hub.archive")
HOURLY = 1000
HOURLY_LIMIT_ENV = "LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT"
CANDIDATE_TTL = 86400
CANDIDATE_TTL_ENV = "LIVE_RECORDER_ARCHIVE_CANDIDATE_TTL"
ALLOWED_CIDRS_ENV = "LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS"
MAX_SEEN_CLIENTS = 4096
now = time.time
PAGE = 256
Item = dict[str, Any]


def _env_int(name: str, default: int, *, min_value: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s 값이 올바른 정수가 아닙니다; 기본값 %d 사용", name, default,
                    extra={"event": "archive_config_invalid", "option": name})
        return default
    if value < min_value:
        log.warning("%s 값이 허용 범위 미만입니다; 기본값 %d 사용", name, default,
                    extra={"event": "archive_config_invalid", "option": name})
        return default
    return value


def hourly_limit() -> int:
    return _env_int(HOURLY_LIMIT_ENV, HOURLY, min_value=0)


def candidate_ttl() -> int:
    return _env_int(CANDIDATE_TTL_ENV, CANDIDATE_TTL, min_value=1)


def allowed_cidrs() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None:
    raw = os.environ.get(ALLOWED_CIDRS_ENV)
    if raw is None or not raw.strip():
        return None
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.warning("%s에 잘못된 IP/CIDR이 있어 무시합니다", ALLOWED_CIDRS_ENV,
                        extra={"event": "archive_config_invalid", "option": ALLOWED_CIDRS_ENV})
    return tuple(nets)


def _ip_allowed(addr: str, nets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if any(ip in net for net in nets):
        return True
    return isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and any(ip.ipv4_mapped in net for net in nets)


def _client_addr(ctx: HubContext, request: Request) -> str:
    trusted = tuple(ctx.store.settings().get("trusted_proxies") or ())
    return client_address(request, trusted)


def platform_items(desk: FileDesk, platform: str, locks: Locked) -> tuple[list[Item], str]:
    """한 쪽이라도 실패하면 그 플랫폼의 일부 목록을 완전한 것처럼 내보내지 않는다."""
    rows: list[Item] = []
    cursor = ""
    states = set()
    while True:
        query = link.ARCHIVE_QUERY.build(limit=PAGE, cursor=cursor or None)
        page = link.ARCHIVE_PAGE.read(desk.receiver.send(platform, link.ARCHIVE_PATH, query))
        states.add(page["recording"])
        for item in page["items"]:
            path = Path(item["path"])
            if (not path.parts or path.parts[0] != platform or len(path.parts) < 2
                    or str(path) != item["path"] or any(p.startswith(".") for p in path.parts)
                    or not eligible(path.name) or path.parts <= Path(cursor).parts):
                raise link.LinkError("path")
            full = desk.root / path
            item["locked"] = item["locked"] or locks.busy(full) or any(parent in locks.exact for parent in full.parents)
            rows.append(dict(item, platform=platform))
            cursor = item["path"]
        if not page.get("cursor"):
            break
        if not page["items"] or page["cursor"] != cursor:
            raise link.LinkError("cursor")
    shot = desk.receiver.snapshot(platform)
    if shot is not None and shot.report.get("activity_count"):
        states.add("yes")
    return rows, combined(states)


def combined(states: set[str]) -> str:
    return "yes" if "yes" in states else "unknown" if "unknown" in states else "no"


def hub_roots(desk: FileDesk) -> tuple[list[files.Root], bool]:
    # 허용 폴더 목록이 링크를 풀어 다른 경로를 보이더라도 그 링크는 따라가지 않는다.
    paths = {str(Path(path)) for path, _, _ in desk.hub_roots()}
    roots = [root for root in desk.local.roots() if root.path in paths]
    return roots, len(roots) != len(paths)


def candidates(desk: FileDesk) -> Item:
    locks = Locked(desk.locked())
    states, errors = {}, {}
    items = []
    for platform in sorted(desk.receiver.peers):
        try:
            rows, states[platform] = platform_items(desk, platform, locks)
        except link.LinkError as exc:
            states[platform], errors[platform] = "unknown", exc.reason
        else:
            items.extend(rows)
    seen = set()
    roots, failed = hub_roots(desk)
    if failed:
        errors["hub"] = "folder"
    for root in roots:
        try:
            found = list(scan(desk.local, root, prefix=Path(root.path)))
        except (files.FileError, OSError):
            errors["hub"] = "folder"
            continue
        for item in found:
            if item["path"] not in seen:
                seen.add(item["path"])
                items.append(dict(item, platform="hub", folder=""))
    desk.store.issue_archive(items, now(), ttl=candidate_ttl())
    return dict(items=items, platforms=states, recording=combined(set(states.values())), errors=errors)


class NotifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: StrictStr = Field(min_length=1, max_length=2000)


class DeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[StrictStr] = Field(min_length=1, max_length=100)


def local_delete(desk: FileDesk, item: Item, mode: str) -> str:
    path = Path(item["path"])
    with guard.change() as held:
        if mode != "permanent":
            return "refused"
        roots, _ = hub_roots(desk)
        for root in roots:
            if not path.is_relative_to(root.path):
                continue
            rel = path.relative_to(root.path)
            if not rel.parts or any(part.startswith(".") for part in rel.parts):
                return "refused"
            fd = desk.local._walk(root, list(rel.parts[:-1]))
            with files.Target(root, fd, rel.name, str(rel)) as target:
                locked = desk.local._locks(held)
                st = desk.local._lstat(target)
                if not stat.S_ISREG(st.st_mode) or stamp(st) != item["stamp"]:
                    return "changed"
                pending = desk.local.delete_at(target, locked, False)
                break
        else:
            return "not_owner"
    if pending:
        desk.local._purge(root, pending)
    return ""


def remote_delete(desk: FileDesk, item: Item, mode: str, resumed: bool) -> str:
    body = link.FILE_CHANGE.build(actor="archive", op="delete", request_id=item["id"], path=item["path"],
                                  expected=item["stamp"], delete_mode=mode)
    # 답을 잃었을 때는 전송 봉투만 새로 만든다. 작업 번호는 플랫폼의 실행 기록과 맞아야 한다.
    for attempt in range(3):
        if attempt:
            desk.pause(ANSWER_PAUSE)
        if item["expires_at"] <= now():
            return "unknown" if attempt or resumed else "expired"
        try:
            reply = desk.receiver.send(item["platform"], link.FILE_PATH, body)
        except link.LinkError as exc:
            if exc.unsent and not attempt and not resumed:
                return "unsent" if exc.reason == "transport" else exc.reason
            continue
        if reply["request_id"] == item["id"] and reply["reason"] != "busy":
            return "" if reply["ok"] else (reply["reason"] or "refused")
    return "unknown"


def delete_one(desk: FileDesk, item: Item, mode: str, resumed: bool) -> str:
    if item["expires_at"] <= now():
        return "expired"
    if item["locked"]:
        return "in_use"
    try:
        if item["platform"] == "hub":
            # 기동 전 끊긴 허브 작업은 결과를 모른다. 새 파일에 다시 시도하지 않는다.
            return "unknown" if resumed else local_delete(desk, item, mode)
        path = desk.root / item["path"]
        locks = Locked(desk.locks())
        if locks.busy(path) or any(parent in locks.exact for parent in path.parents):
            return "in_use"
        return remote_delete(desk, item, mode, resumed)
    except files.FileError as exc:
        return {423: "in_use", 409: "changed", 404: "not_found"}.get(exc.status, "refused")
    except OSError:
        return "error"


def delete_batch(desk: FileDesk, ids: list[str], key: str) -> Item:
    jobs = desk.store.prepare_archive(ids, now(), hourly_limit())
    if jobs is None:
        raise HTTPException(429, "시간당 원본 삭제 한도를 넘었습니다", headers={"Retry-After": "3600"})
    for ident, job in jobs.items():
        if "result" in job:
            result = job["result"]
            if not result.get("ok") and result.get("reason") == "unknown":
                log.warning("아카이브 삭제 대상 미확정: %s %s", key, ident,
                            extra={"event": "archive_delete_unknown", "reason": "unknown"})
            continue
        item = job["item"]
        reason = delete_one(desk, item, job["mode"], job["resumed"])
        result = dict(id=ident, ok=not reason, mode=job["mode"], reason=reason)
        if not reason:
            log.info("아카이브 원본 삭제: %s %s %s", key, ident, item["platform"],
                     extra={"event": "archive_deleted", "platform": item["platform"]})
        elif reason == "unknown":
            log.warning("아카이브 삭제 결과 미확정: %s %s %s", key, ident, item["platform"],
                        extra={"event": "archive_delete_unknown", "platform": item["platform"], "reason": "unknown"})
        desk.store.finish_archive(ident, result)
        job["result"] = result
    return {"results": [jobs[ident]["result"] for ident in ids]}


def build(ctx: HubContext) -> APIRouter:
    seen_lock = threading.Lock()
    seen_clients: set[tuple[str, str]] = set()

    def check_client(request: Request) -> None:
        addr = _client_addr(ctx, request)
        nets = allowed_cidrs()
        if nets is not None and not _ip_allowed(addr, nets):
            log.warning("아카이브 비허용 주소 거부: %s", addr,
                        extra={"event": "archive_client_denied", "client": addr})
            raise HTTPException(403, "허용되지 않은 주소에서의 아카이브 요청입니다")
        api_key = getattr(request.state, "api_key", None)
        key_id = str(api_key.get("id") or api_key.get("name") or "") if isinstance(api_key, dict) else ""
        key_name = str(api_key.get("name") or "") if isinstance(api_key, dict) else ""
        pair = (key_id, addr)
        first = False
        with seen_lock:
            if pair not in seen_clients and len(seen_clients) < MAX_SEEN_CLIENTS:
                seen_clients.add(pair)
                first = True
        if first:
            log.info("아카이브 키 새 클라이언트 주소: %s %s", key_name, addr,
                     extra={"event": "archive_client_seen", "key_name": key_name, "client": addr})

    router = APIRouter(dependencies=[Depends(check_client)])

    @router.get("/api/archive/candidates")
    def listing() -> Item:
        if ctx.desk is None:
            raise HTTPException(503, "파일 관리자가 준비되지 않았습니다")
        try:
            return candidates(ctx.desk)
        except (OSError, files.FileError):
            raise HTTPException(503, "아카이브 후보를 읽을 수 없습니다") from None

    @router.get("/api/archive/recording")
    def recording() -> Item:
        states = ctx.receiver.recording_states()
        return dict(recording=combined(set(states.values())), platforms=states)

    serial = threading.Lock()

    @router.post("/api/archive/delete")
    def delete(body: DeleteBody, request: Request) -> Item:
        if request.query_params or any(not ident.isascii() or not ident.isalnum() or len(ident) > 64 for ident in body.ids):
            raise HTTPException(422, "후보 번호 목록만 지정하십시오")
        if ctx.desk is None:
            raise HTTPException(503, "파일 관리자가 준비되지 않았습니다")
        with serial:
            return delete_batch(ctx.desk, body.ids, request.state.api_key["name"])

    @router.post("/api/archive/notify")
    def notify(body: NotifyBody) -> Item:
        text = telegram.clean_control(body.text).strip()
        if not text:
            raise HTTPException(422, "알림 글을 입력하십시오")
        result = ctx.notifier.archive(text)
        if result == "limited":
            raise HTTPException(429, "분당 알림 한도를 넘었습니다", headers={"Retry-After": "60"})
        return {"queued": result == "queued", "reason": result}

    return router
