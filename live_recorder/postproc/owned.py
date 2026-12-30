"""허브 대기열의 파일 처리. 요청 본문과 다음 단계를 작업에 먼저 적는다."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import errno
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING
import uuid

from reencode_worker.protocol import SOURCE_EXT, ProtocolError, regular_file

from .. import files
from ..core import link
from ..core.pathguard import guard
from ..hub.filedesk import REASONS
from .client import Client, DONE, JobError
from .placement import LocalPlacement

if TYPE_CHECKING:
    from ..hub.filedesk import FileDesk


MAX_ACTIVE = 50  # 작업 목록 한 화면. 기다리는 예약과 결과도 한 자리씩 쓴다.
BATCH = 16
RETRY = 30.0    # 주인이 없거나 파일이 쓰는 중인 인계를 다시 해 보기까지(초)
INBOX = ".reencode-inbox"


@contextmanager
def directory(root: Path, relative: Path):
    """경로의 어느 마디에서도 링크를 따라가지 않는다."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        for part in relative.parts:
            if part in ("/", ".."):
                raise JobError("경로가 올바르지 않습니다")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def identity(fd: int, name: str) -> dict | None:
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise JobError("일반 파일이 아니거나 링크 수가 다릅니다 (changed)")
    return stamp(st)


def stamp(st: os.stat_result) -> dict[str, int]:
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def reason(code: str) -> str:
    return REASONS.get(code, (500, "플랫폼이 응답하지 않거나 파일을 바꿀 수 없습니다"))[1] + f" ({code})"


class HubPlacement(LocalPlacement):
    def __init__(self, client: Client, desk: FileDesk):
        super().__init__(client)
        self.desk = desk
        self.running: dict[int, asyncio.Task] = {}
        self.turns: dict[str, asyncio.Lock] = {}
        self.consumer: asyncio.Task | None = None
        self.stopping = False
        self.offset = 0
        self.clock = time.monotonic
        self.later: dict[int | str, float] = {}   # 인계 줄 번호나 플랫폼 → 다시 해 볼 때
        # 다른 방식의 미전송 요청은 원본 전제를 알 수 없다. 재전송 대상에서 먼저 뺀다.
        for job in client.jobs:
            if job.get("request") and job["state"] not in DONE and "owner" not in job:
                job.pop("request")
                job.update(state="failed", detail="원본의 예약 기록이 없습니다", ended_at=time.time())

    def _source(self, src: Path) -> dict:
        parts = src.relative_to(self.root).parts
        owner = parts[0] if len(parts) > 1 else ""
        if owner not in self.desk.receiver.peers:
            if not owner or owner in self.desk.owners or not any(
                Path(base).resolve() in src.resolve().parents for base, *_ in self.desk.hub_roots()
            ):
                raise JobError("플랫폼이나 허브에 등록된 폴더 안의 원본만 받습니다")
            owner = ""
        st = regular_file(src)
        if st is None:
            raise JobError("원본이 없거나 링크가 있는 파일입니다")
        return dict(owner=owner, expected=stamp(st))

    async def source(self, src: Path) -> dict:
        return await asyncio.to_thread(self._source, src)

    def _change(self, job: dict, op: str, **fields) -> None:
        body = link.FILE_CHANGE.build(request_id=uuid.uuid4().hex, actor="reencode", op=op,
                                      path=job["source"], dest=job["dest"], expected=job["expected"],
                                      reservation_id=job["reservation_id"], **fields)
        job.update(state="waiting", phase=op, change=body, detail="플랫폼의 응답을 기다립니다")

    def _reserve(self, job: dict, dest: str) -> None:
        job.update(reservation_id=uuid.uuid4().hex, dest=dest)
        self._change(job, "reserve")

    def _full(self) -> bool:
        return sum(j["state"] not in DONE for j in self.client.jobs) >= MAX_ACTIVE

    async def submit(self, job: dict) -> None:
        if self._full():
            raise JobError("후처리 대기열이 가득 찼습니다", 503)
        if any(j["state"] not in DONE and j["source"] == job["source"] for j in self.client.jobs):
            raise JobError("후처리가 쓰는 파일입니다", 423)
        if not job["owner"]:
            return await super().submit(job)
        self._reserve(job, job["final_output"] or job["side_output"])
        self.client.jobs.append(job)
        self.running[job["id"]] = asyncio.current_task()
        try:
            try:
                self.client._save()
            except OSError:
                self.client.jobs.remove(job)
                raise
            await self._advance(job, first=True)
        finally:
            self.running.pop(job["id"], None)

    def pending(self, job: dict) -> bool:
        if job["id"] in self.running:
            return True
        if not job.get("phase"):
            return False
        self.running[job["id"]] = asyncio.create_task(self._resume(job))
        return True

    async def _resume(self, job: dict) -> None:
        try:
            await self._advance(job)
        except Exception as e:
            self.client._once("advance:" + job["key"], "후처리 작업 %s을 이어 가지 못했습니다: %s", job["id"], type(e).__name__)
        finally:
            self.running.pop(job["id"], None)

    def tick(self) -> None:
        if self.consumer is None or self.consumer.done():
            self.consumer = asyncio.create_task(self._consume_once())

    async def _consume_once(self) -> None:
        try:
            await self.consume()
        except Exception as exc:
            self.client._once("handoff", "후처리 인계를 읽거나 저장하지 못했습니다: %s", type(exc).__name__)

    async def _ack(self, job: dict) -> None:
        # 요청까지 쓴 작업만 확정한다. DB를 쓰기 전까지 목록에서 뺄 수 없다.
        if job.get("handoff_id") and not job.get("request"):
            await asyncio.to_thread(self.desk.store.finish_handoff, job["handoff_id"], "job", str(job["id"]))
            job.pop("handoff_id", None)
            self.client._save()

    async def consume(self) -> None:
        """작업 파일과 허브 DB 사이에서 멈췄으면 이미 적은 작업의 번호로 인계만 마친다."""
        for job in list(self.client.jobs):
            if job.get("handoff_id"):
                await self._ack(job)
        enabled = self.client.config.get("enabled")
        while True:
            # 첫 묶음 전체가 응답하지 않을 때도 뒤의 플랫폼을 살핀다. 끝까지 보면 다시 맨 앞부터다.
            offset = self.offset if enabled else 0
            pending = await asyncio.to_thread(self.desk.store.next_handoffs, offset + BATCH)
            if not pending:
                self.offset = 0
                return
            if len(pending) <= offset:
                offset = 0
            rows = pending[offset:offset + BATCH]
            self.offset = 0
            groups: dict[str, list] = {}
            for row in rows:
                groups.setdefault(row["platform"], []).append(row)
            results = await asyncio.gather(*(self._consume_owner(group, enabled) for group in groups.values()),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if enabled and len(rows) == BATCH and not self._full():
                self.offset = offset + BATCH
            if enabled or self.stopping or len(rows) < BATCH or any(j.get("handoff_id") for j in self.client.jobs):
                return

    async def _consume_owner(self, rows: list, enabled: bool) -> None:
        for row in rows:
            if self.stopping:
                return
            previous = next((j for j in self.client.jobs if j.get("handoff") and
                             all(j["handoff"][k] == row[k] for k in ("key", "path", "size", "mtime_ns"))), None)
            if previous:
                if previous.get("request"):
                    if not enabled:
                        previous["cancel_requested"] = True
                    continue
                await asyncio.to_thread(self.desk.store.finish_handoff, row["id"], "job", str(previous["id"]))
                continue
            if enabled and self.client.config.get("enabled"):
                if self._full():
                    return
                if self.clock() < max(self.later.get(row["platform"], 0.0), self.later.get(row["id"], 0.0)):
                    continue
                try:
                    job = await self.client.create({"path": row["path"]}, auto=True, handoff=row)
                except JobError as exc:
                    if exc.status in (423, 503):   # 503은 그 플랫폼 전체를, 423은 그 파일만 미룬다
                        self.later[row["platform"] if exc.status == 503 else row["id"]] = self.clock() + RETRY
                        continue
                    if Path(row["path"]).suffix.lower() in SOURCE_EXT:
                        self.client.log.warning("자동 후처리 작업을 넣지 못했다: %s", exc)
                except (OSError, subprocess.SubprocessError):
                    self.later[row["id"]] = self.clock() + RETRY
                    continue
                else:
                    await self._ack(job)
                    continue
            await asyncio.to_thread(self.desk.store.finish_handoff, row["id"], "skipped")

    async def drain(self) -> None:
        if self.consumer:
            self.stopping = True
            await self.consumer
        if self.running:
            await asyncio.gather(*list(self.running.values()))
        self.turns.clear()

    async def finish(self, job: dict, st: dict) -> None:
        suffix = ".failed.mp4" if st["state"] == "failed" else ".mp4"
        result = self.staging / (job["key"] + suffix)
        if "owner" not in job:
            # 다른 방식에서 가져온 작업에 주인이나 원본 전제를 추측해 채우지 않는다.
            self.client._complete(job, "failed", "원본의 예약 기록이 없습니다", clean_staging=False)
            return
        job.update(worker_state=st["state"], worker_detail=st["detail"], phase="inspect", state="waiting",
                   result_path=str(result.relative_to(self.root)), detail="결과를 검사합니다")
        self.pending(job)

    def _inspect(self, job: dict) -> dict:
        result = self.root / job["result_path"]
        with directory(self.root, Path(job["result_path"]).parent) as fd:
            seen = identity(fd, result.name)
            if not seen or not seen["size"]:
                raise JobError("작업기 결과가 없거나 비어 있습니다")
            checks = self.verify(job, job, result)
            if identity(fd, result.name) != seen:
                raise JobError(reason("changed"))
        side = job["side_output"]
        state = job["worker_state"]
        if state == "failed" or False in checks.values():
            dest = side + ".failed"
            bad = ", ".join(name for name, value in checks.items() if value is False)
            why = job["worker_detail"].rstrip(". ") if state == "failed" else f"검증 실패({bad})"
            outcome = ["failed", f"{why}. 결과는 {Path(dest).name}로 남겼습니다"]
        else:
            job["output_bytes"] = seen["size"]
            short = self._short_saving(job, self.root / side)
            dest = side if job["keep_original"] or short or None in checks.values() else job["final_output"]
            detail = "검증 통과. 원본을 교체했습니다" if dest != side else "검증 통과. 원본은 그대로 두었습니다"
            if None in checks.values():
                unchecked = ", ".join(name for name, value in checks.items() if value is None)
                detail = f"확인하지 못한 검사({unchecked})가 있어 원본은 그대로 두었습니다"
            outcome = ["done", detail + short]
        return dict(result_expected=seen, output_bytes=seen["size"], verify=job["verify"], target=dest,
                    outcome=outcome, saving_pct=job.get("saving_pct"))

    def _move_result(self, job: dict) -> None:
        src, dst = Path(job["result_path"]), Path(job["inbox"])
        expected = job["result_expected"]
        with directory(self.root, src.parent) as before, directory(self.root, dst.parent) as after:
            current = identity(after, dst.name)
            if current is None:
                if identity(before, src.name) != expected:
                    raise JobError(reason("changed"))
                if expected["dev"] != os.fstat(after).st_dev:
                    raise JobError(reason("cross_device"))
                files._renameat2(before, src.name, after, dst.name)
            elif current != expected or identity(before, src.name) is not None:
                raise JobError(reason("exists"))
            os.fsync(after)
            os.fsync(before)
            if identity(after, dst.name) != expected:
                raise JobError(reason("changed"))
            original = job["verify"]
            self.verify(job, job, self.root / dst)
            if job["verify"] != original or identity(after, dst.name) != expected:
                raise JobError("인수 폴더에서 결과가 바뀌었습니다 (changed)")

    def _local(self, job: dict) -> None:
        """허브 폴더만 직접 바꾼다. 작업 중 설정 또는 원본이 바뀌었으면 원본을 지키고 멈춘다."""
        src, result, dst = (Path(job[k]) for k in ("source", "result_path", "target"))
        paths = (self.root / src, self.root / result, self.root / dst)
        with guard.change(), directory(self.root, src.parent) as folder, directory(self.root, result.parent) as stage:
            if not any(Path(base).resolve() in (self.root / src).resolve().parents for base, *_ in self.desk.hub_roots()):
                raise JobError(reason("not_owner"))
            if identity(folder, dst.name) != job["result_expected"]:
                if identity(folder, src.name) != job["expected"] or identity(stage, result.name) != job["result_expected"]:
                    raise JobError(reason("changed"))
                if dst == src:
                    os.replace(result.name, dst.name, src_dir_fd=stage, dst_dir_fd=folder)
                else:
                    files._renameat2(stage, result.name, folder, dst.name)
                guard.sync(folder, stage, paths=paths)
            if identity(folder, dst.name) != job["result_expected"]:
                raise JobError(reason("changed"))
            if dst != src and job["target"] == job["final_output"] and identity(folder, src.name) is not None:
                if identity(folder, src.name) != job["expected"]:
                    raise JobError(reason("changed"))
                os.unlink(src.name, dir_fd=folder)
                guard.sync(folder, paths=paths)

    def _publish(self, job: dict) -> None:
        op = "replace" if job["target"] == job["final_output"] else "publish"
        self._change(job, op, inbox=job["inbox"], result_expected=job["result_expected"])

    def _placed(self, job: dict) -> None:
        job["result_path"] = job["output"] = job["target"]
        self._end(job)

    def _failure(self, job: dict, message: str) -> None:
        for field in ("inbox", "target"):
            if job.get(field) and (st := regular_file(self.root / job[field])) and stamp(st) == job.get("result_expected"):
                job["result_path"] = job[field]
                break
        job["outcome"] = ["failed", message + ". 결과 위치를 확인하십시오: " + job["result_path"]]
        if job.get("owner") and job["phase"] != "reserve":
            self._change(job, "release")
        else:
            self._end(job)

    async def _process(self, job: dict) -> None:
        state = job["worker_state"]
        if job["phase"] == "inspect":
            if state == "canceled" or (state == "failed" and not os.path.lexists(self.root / job["result_path"])):
                job["outcome"] = [state, job["worker_detail"]]
                if job["owner"]:
                    self._change(job, "release")
                else:
                    self._end(job)
                return
            job.update(await asyncio.to_thread(self._inspect, job.copy()))
            if job["owner"]:
                inbox = f"{job['owner']}/{INBOX}/vr-{uuid.uuid4().hex}.mp4"
                job.update(phase="moving", inbox=inbox, detail="결과를 인수 폴더로 옮기고 있습니다")
            else:
                job.update(phase="local", detail="결과를 허브 폴더에 놓고 있습니다")
            return
        if job["phase"] == "local":
            await asyncio.to_thread(self._local, job.copy())
            self._placed(job)
            return
        await asyncio.to_thread(self._move_result, job.copy())
        job["result_path"] = job["inbox"]
        if job["target"] != job["dest"]:
            # 검증 뒤에야 알게 된 실패본·원본 보존 이름은 같은 원본 전제로 다시 예약한다.
            job["retarget"] = True
            self._change(job, "release")
        else:
            self._publish(job)

    def _release(self, job: dict, state: str, detail: str) -> None:
        job.update(outcome=[state, detail])
        self._change(job, "release")

    async def _advance(self, job: dict, *, first: bool = False) -> None:
        """한 번의 전송만 기다린다. 답을 잃으면 다음 돌기에 같은 본문으로 다시 묻는다."""
        while job.get("phase"):
            op = job["phase"]
            self.client._save()
            if op in ("inspect", "moving", "local"):
                try:
                    await self._process(job)
                except (JobError, OSError, ValueError, subprocess.SubprocessError) as exc:
                    code = {errno.EXDEV: "cross_device", errno.EEXIST: "exists"}.get(getattr(exc, "errno", None))
                    self._failure(job, reason(code) if code else str(exc) if isinstance(exc, JobError) else "결과를 처리하지 못했습니다")
                continue
            body = job["change"]
            try:
                # 한 플랫폼의 변경은 어차피 직렬이다. 응답이 느려도 공용 스레드는 하나만 쓴다.
                async with self.turns.setdefault(job["owner"], asyncio.Lock()):
                    if self.stopping:
                        return
                    reply = await asyncio.to_thread(self.desk.receiver.send, job["owner"], link.FILE_PATH, body)
            except link.LinkError as e:
                if first and op == "reserve" and e.unsent:
                    self._reject(job, e.reason, unsent=True)
                job["detail"] = reason(e.reason)
                return
            if reply["request_id"] != body["request_id"] or reply["reason"] == "busy":
                return
            if op == "release":
                if not reply["ok"]:
                    # 플랫폼이 실행 전 중단을 error로 확정하면 옛 번호는 그 답만 준다.
                    # 답을 잃었을 때와 달리 같은 예약을 풀 새 요청을 적는다.
                    if reply["reason"] == "error":
                        self._change(job, "release")
                    job["detail"] = reason(reply["reason"])
                    return
                if job.pop("retarget", False):
                    self._reserve(job, job["target"])
                    continue
                self._end(job)
                return
            if op in ("publish", "replace"):
                if reply["ok"]:
                    self._placed(job)
                else:
                    self._failure(job, reason(reply["reason"]))
                continue
            if job.get("cancel_requested") and job.get("handoff_id"):
                # 취소한 인계를 남겨 두면 다음 돌기에 같은 작업이 다시 생긴다
                await asyncio.to_thread(self.desk.store.finish_handoff, job["handoff_id"], "skipped")
                job.pop("handoff_id")
            if not reply["ok"]:
                if first:
                    self._reject(job, reply["reason"])
                if job.get("target"):
                    self._failure(job, reason(reply["reason"]))
                    return
                job["outcome"] = ["failed", reason(reply["reason"])]
                self._end(job)
                return
            if job.get("cancel_requested"):
                self._release(job, "canceled", "작업을 취소했습니다")
                continue
            if job.get("target"):
                self._publish(job)
                continue
            job.pop("phase")
            job.pop("change")
            job.update(state="queued", detail="작업기에 보냈습니다")
            try:
                self.client._send(job)
            except (OSError, ProtocolError):
                self._release(job, "failed", "작업기에 요청을 쓰지 못했습니다")
                await self._advance(job)
                if first:
                    raise JobError("작업기에 요청을 쓰지 못했습니다", 503) from None
            return

    def _reject(self, job: dict, code: str, *, unsent: bool = False) -> None:
        self.client.jobs.remove(job)
        self.client._save()
        raise JobError(reason(code), 503 if unsent or code == "error" else 423 if code == "in_use" else 400)

    def _end(self, job: dict) -> None:
        if job.get("request") and job.get("handoff_id"):
            # 작업기에 보내지 못한 인계는 다음 돌기에 다시 꺼낸다.
            self.client.jobs.remove(job)
            self.client._save()
            return
        job.pop("request", None)
        job.pop("phase", None)
        job.pop("change", None)
        self.client._complete(job, *job.pop("outcome"), clean_staging=False)
        self.client._save()
