"""허브에서만 여는 남은 후처리 결과 목록과 삭제 조건."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import stat
import time

from fastapi import APIRouter, HTTPException

from reencode_worker import protocol

from .client import Client, DONE, HELLO_STALE, JobError
from .owned import INBOX, HubPlacement, directory, identity, stamp

LIMIT = 500
UNKNOWN = "작업기 상태를 확인할 수 없습니다"
BROKEN = "작업 목록이 손상되었습니다"
ACTIVE = "진행 중인 작업이 쓰는 파일입니다"
PATHS = ("source", "output", "side_output", "final_output", "target", "dest", "inbox", "result_path", "path")


def folders(client: Client) -> dict[tuple[str, str], Path]:
    assert isinstance(client.placement, HubPlacement)
    result = {("staging", ""): Path(protocol.STAGING_NAME)}
    for owner in sorted(client.placement.desk.owners):
        result["inbox", owner] = Path(owner) / INBOX
    return result


def wire_stamp(values: dict[str, int]) -> dict[str, str]:
    # 브라우저의 숫자 범위를 넘는 inode와 나노초도 그대로 돌려받는다.
    return {k: str(v) for k, v in values.items()}


def broken(client: Client) -> bool:
    if client.list_broken:
        return True
    try:
        client.state_path.with_name("jobs.json.broken").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def references(job: dict, root: Path):
    for data in (job, job.get("change"), job.get("request"), job.get("handoff")):
        if isinstance(data, dict):
            for field in PATHS:
                path = data.get(field)
                if isinstance(path, str) and path:
                    yield root / path


def worker_keys(client: Client) -> set[str] | None:
    """캐시만 믿지 않는다. 기동 직후에는 오래된 소식도 순번이 처음 바뀐 것으로 보인다."""
    if client.queue is None or client.hello is None or client.hello_hb.age() > HELLO_STALE:
        return None
    data = protocol.read_json(client.queue / "worker" / "hello.json")
    if not data or "running" not in data or type(data.get("seq")) is not int or data["seq"] <= 0:
        return None
    at = data.get("at")
    if type(at) not in (int, float) or not time.time() - HELLO_STALE <= at <= time.time() + HELLO_STALE:
        return None
    running = data["running"]
    if running is not None and (not isinstance(running, str) or not protocol.parse_key(running)):
        return None
    return {k for k in (running, client.hello["running"]) if k}


def queue_reason(queue: Path, key: str) -> str:
    pair = protocol.parse_key(key)
    if pair is None:
        return UNKNOWN
    name = key + ".json"
    with directory(queue, Path("requests")) as fd:
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return "작업 요청이 남아 있습니다"
    with directory(queue, Path("state")) as fd:
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return ""
        data = protocol.read_json(queue / "state" / name)
        if data is None or protocol.check_state(data, *pair)["state"] not in DONE:
            return "작업이 끝났는지 확인할 수 없습니다"
    return ""


class Checks:
    """목록 한 번 또는 삭제 한 건에 쓸 작업 참조를 모은다. 끝난 작업도 인수 파일의 키를 찾을 때 쓴다."""

    def __init__(self, client: Client):
        self.root, self.queue = client.root, client.queue
        self.active: set[str] = set()
        self.paths: set[Path] = set()
        self.finished_keys: dict[Path, set[str]] = {}
        self.problem = BROKEN if broken(client) else ""
        for job in client.jobs:
            key = job.get("key") or ""
            paths = set(references(job, self.root))
            if job.get("state") not in DONE:
                self.active.add(key)
                self.paths.update(paths)
                continue
            for path in paths:
                self.finished_keys.setdefault(path, set()).add(key)
        try:
            self.running = worker_keys(client)
        except (OSError, protocol.ProtocolError):
            self.running = None

    def reason(self, kind: str, path: Path, st: os.stat_result) -> str:
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return "링크가 없는 일반 파일만 지울 수 있습니다"
        name = path.name
        if name.endswith(".part"):
            return "작업 중인 임시 파일입니다"
        keys = self.finished_keys.get(path, set()).copy()
        if kind == "staging":
            key = name.removesuffix(".mp4").removesuffix(".failed")
            if not name.endswith(".mp4") or not protocol.parse_key(key):
                return "결과 파일 이름이 아닙니다"
            keys.add(key)
        elif not re.fullmatch(r"vr-[0-9a-f]{32}\.mp4", name):
            return "인수 파일 이름이 아닙니다"
        if self.problem:
            return self.problem
        if path in self.paths or keys & self.active:
            return ACTIVE
        if self.running is None or self.queue is None:
            return UNKNOWN
        if keys & self.running:
            return ACTIVE
        try:
            for key in keys:
                if why := queue_reason(self.queue, key):
                    return why
        except (OSError, protocol.ProtocolError):
            return UNKNOWN
        return ""


def listing(client: Client, checks: Checks | None = None) -> dict:
    checks = checks or Checks(client)
    items: list[dict] = []
    truncated = False
    for (kind, platform), folder in folders(client).items():
        try:
            with directory(client.root, folder) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    if len(items) >= LIMIT:
                        return dict(items=items, truncated=True)
                    try:
                        entry.name.encode("utf-8")
                        st = entry.stat(follow_symlinks=False)
                    except (OSError, UnicodeError):
                        truncated = True
                        continue
                    reason = checks.reason(kind, client.root / folder / entry.name, st)
                    items.append(dict(kind=kind, platform=platform, name=entry.name, size=st.st_size,
                                      mtime=st.st_mtime, stamp=wire_stamp(stamp(st)),
                                      deletable=not reason, reason=reason))
        except FileNotFoundError:
            continue
        except OSError:
            truncated = True
    return dict(items=items, truncated=truncated)


def delete(client: Client, body: dict) -> None:
    """이벤트 루프에서 저장·재검사·삭제를 한 번에 한다. 중간에 다른 작업으로 넘어가지 않는다."""
    kind, platform, name, expected = (body.get(k) for k in ("kind", "platform", "name", "stamp"))
    if (len(body) != 4 or not all(isinstance(s, str) for s in (kind, platform, name))
            or not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name
            or not isinstance(expected, dict) or set(expected) != {"dev", "ino", "size", "mtime_ns"}
            or not all(isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,24}", v) for v in expected.values())):
        raise JobError("결과 파일의 위치와 식별값을 확인하십시오")
    folder = folders(client).get((kind, platform))
    if folder is None:
        raise JobError("결과 폴더가 올바르지 않습니다")
    if broken(client):
        raise JobError(BROKEN, 409)
    try:
        client._save()
    except (OSError, ValueError, TypeError):
        raise JobError("작업 목록을 저장하지 못했습니다", 503) from None

    changed = "결과 파일이 바뀌었습니다. 목록을 새로 고치십시오"
    try:
        with directory(client.root, folder) as fd:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            why = Checks(client).reason(kind, client.root / folder / name, st)
            if why:
                raise JobError(why, 409)
            try:
                current = identity(fd, name)
            except JobError:
                raise JobError(changed, 409) from None
            if current is None or wire_stamp(current) != expected:
                raise JobError(changed, 409)
            os.unlink(name, dir_fd=fd)
    except (OSError, UnicodeError):
        raise JobError("결과 파일을 확인하거나 지울 수 없습니다", 409) from None
    client.log.info("남은 후처리 결과 삭제 %s %s 1개", kind, platform,
                    extra={"event": "reencode_leftover_deleted", "reason": kind, "platform": platform, "count": 1})


def build(client: Client) -> APIRouter:
    router = APIRouter()

    @router.get("/api/reencode/leftovers")
    async def read() -> dict:
        # 작업 참조만 루프에서 모으고 폴더 순회는 밖에서 한다.
        return await asyncio.to_thread(listing, client, Checks(client))

    @router.post("/api/reencode/leftovers/delete")
    async def remove(body: dict) -> dict:
        try:
            delete(client, body)
        except JobError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        return {"deleted": 1}

    return router
