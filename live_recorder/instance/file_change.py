"""플랫폼이 자기 녹화 폴더에서 실행하는 파일 변경."""

from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
import errno
import logging
import sqlite3
import os
from pathlib import Path
import stat
import threading
import time
from typing import TYPE_CHECKING, Callable

from .. import files
from ..core import link
from ..core.config import Settings
from ..core.link_http import Refused
from ..core.pathguard import Busy, Reservation, guard
from .link_journal import Job, LinkJournal, Payload, _job


if TYPE_CHECKING:
    from ..core.store import Store
    from .state_link import StateClient

log = logging.getLogger("live_recorder.instance.file_change")
INBOX = ".reencode-inbox"


class Denied(Exception):
    def __init__(self, reason: str = "refused") -> None:
        self.reason = reason


def answer(number: str, reason: str = "", dest: str | None = None) -> Payload:
    return link.FILE_CHANGE_RESULT.build(request_id=number, ok=not reason, reason=reason,
                                         **({"dest": dest} if dest else {}))


def stamp(st: os.stat_result) -> dict[str, int]:
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def failure(exc: Exception) -> str:
    if isinstance(exc, Denied):
        return exc.reason
    if isinstance(exc, files.FileError):
        return {404: "not_found", 423: "in_use", 403: "permission"}.get(exc.status, "refused")
    if isinstance(exc, OSError):
        return {errno.EXDEV: "cross_device", errno.EEXIST: "exists", errno.ENOENT: "not_found",
                errno.EBUSY: "mount", errno.EACCES: "permission", errno.EPERM: "permission",
                errno.EROFS: "permission"}.get(exc.errno or 0, "error")
    return "error"


def exists(t: files.Target) -> bool:
    try:
        os.stat(t.name, dir_fd=t.parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@dataclass
class Held:
    body: Payload
    paths: set[Path]
    lock: Reservation


@dataclass
class Run:
    """요청 하나의 실행. 적은 단계와 의도를 복구가 읽을 줄과 같은 꼴로 들고 있는다."""

    journal: LinkJournal
    job: Job
    changed: bool = False  # 파일을 이미 바꿨다. 이 뒤의 오류는 바뀌지 않았다는 까닭으로 답하지 않는다
    pending: tuple[files.Root, str] | None = None  # 잠금 밖에서 지울 삭제 대기 항목

    def step(self, phase: str, intent: Payload | None = None) -> None:
        self.journal.advance(self.job, phase, intent)
        self.job = replace(self.job, phase=phase, intent=self.job.intent if intent is None else intent)


class FileChanges:
    def __init__(self, platform: str, root: Path, manager: files.FileManager,
                 settings: Callable[[], Settings]) -> None:
        self.platform = platform
        self.root = root
        self.fm = manager
        self.settings = settings
        self.store: Store | None = None
        self.serial = threading.Lock()
        self.held: dict[str, Held] = {}
        self.retired: set[str] = set()
        self.inbox: Reservation | None = None

    def attach(self, client: StateClient) -> None:
        """관문을 붙이는 web에서만 부른다. 입구는 끝난 줄 읽기와 복구가 모두 된 뒤에만 열린다."""
        def handler(_platform: str, body: Payload) -> Payload:
            journal = client.journal
            if journal is None:
                raise Refused(501, "unsupported")
            return self.handle(journal, body)

        client.restorers.append(self.restore)
        client.recoveries[link.FILE_CHANGE.name] = self.recover
        client.web_endpoint().register(link.FILE_CHANGE.name, handler)

    def bind(self, store: Store) -> None:
        """끝난 줄을 다시 반영하기 전에 넣는다. 저장소가 변경 번호로 한 번만 받는다."""
        self.store = store

    def close(self) -> None:
        for held in self.held.values():
            held.lock.release()
        self.held.clear()
        self.retired.clear()
        if self.inbox is not None:
            self.inbox.release()
            self.inbox = None

    def open_inbox(self) -> None:
        """인수 폴더를 만들고 자리 잠금에 올린다. 넣고 치우는 것은 허브이고 주인은 놓을 때만 꺼낸다."""
        if self.inbox is not None:
            return
        fd = self.fm._walk(self.owner(), [])
        try:
            try:
                os.mkdir(INBOX, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            if not stat.S_ISDIR(os.stat(INBOX, dir_fd=fd, follow_symlinks=False).st_mode):
                raise Denied()
        finally:
            os.close(fd)
        lock = guard.reserve()
        lock.hold(self.root / self.platform / INBOX)
        self.inbox = lock

    def paths(self, body: Payload) -> set[Path]:
        return {self.root.joinpath(*self.parts(body[key])) for key in ("path", "dest")}

    def restore(self, directory: Path) -> None:
        """공용 복구가 넘기지 않는 완료 줄을 입구를 열기 전에 읽는다."""
        self.restore_done(directory)
        try:
            self.open_inbox()
        except (OSError, files.FileError, Denied):
            pass  # 플랫폼 폴더가 아직 없을 수 있다. 예약을 받을 때 다시 만든다

    def restore_done(self, directory: Path) -> None:
        path = directory / "link.sqlite3"
        if not path.exists():
            return
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Denied()
        active: dict[str, Payload] = {}
        recent: list[Job] = []
        cutoff = time.time() - 86400
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            for row in db.execute("SELECT * FROM operations WHERE kind='file_change' AND phase='done' ORDER BY updated, rowid"):
                job = _job(row)
                if not job.result or not job.result.get("ok"):
                    continue
                body = job.intent["body"]
                if job.updated >= cutoff and body["op"] in ("rename", "move", "replace", "delete"):
                    recent.append(job)
                rid = body.get("reservation_id")
                if rid and body["op"] == "reserve":
                    active[rid] = body
                elif rid and body["op"] in ("release", "publish", "replace"):
                    self.retired.add(rid)
        with guard.change():
            for job in recent:
                self.apply_db(job)
        for rid, body in active.items():
            if rid not in self.retired:
                paths = self.paths(body)
                lock = guard.reserve()
                lock.hold(*paths)
                self.held[rid] = Held(body, paths, lock)

    def release(self, rid: str) -> None:
        held = self.held.pop(rid, None)
        if held:
            held.lock.release()
        self.retired.add(rid)

    def reservation(self, run: Run, body: Payload) -> Payload:
        job = run.job
        rid = body.get("reservation_id")
        if not rid or body["actor"] != "reencode" or not body.get("expected") or "inbox" in body:
            raise Denied()
        self.parts(body["path"])
        if body["op"] == "release":
            held = self.held.get(rid)
            if held and any(held.body[k] != body[k] for k in ("path", "expected")):
                raise Denied("changed")
            self.release(rid)
            return answer(job.operation_id)
        if not body.get("dest"):
            raise Denied()
        if rid in self.held or rid in self.retired:
            raise Denied("conflict")
        paths = self.paths(body)
        self.open_inbox()  # 결과를 받을 자리가 없으면 예약하지 않는다

        def choose(busy: Busy) -> set[Path]:
            with self.target(body["path"]) as src, self.target(body["dest"]) as dst:
                st = self.source(src, body)
                if any(busy(p) for p in paths):
                    raise Denied("in_use")
                locked = self.fm._locks([])
                self.fm._check_unlocked(src, locked)
                self.fm._check_name(dst.parent_fd, files.check_name(dst.name, dots=True), locked)
                if len(paths) > 1 and exists(dst):
                    raise Denied("exists")
                run.step("reserved", dict(body=body, source=stamp(st)))
                return paths

        lock = guard.reserve()
        lock.choose(choose)
        self.held[rid] = Held(body, paths, lock)
        return answer(job.operation_id, dest=body["dest"])

    def handle(self, journal: LinkJournal, body: Payload) -> Payload:
        number = body["request_id"]
        try:
            attempt = journal.begin("file_change", number, body, {"body": body})
        except link.LinkError as exc:
            return answer(number, {"conflict": "conflict", "operation_id": "refused"}.get(exc.reason, "unknown"))
        job = attempt.job
        if attempt.status == "done":
            return job.result if job.result and "ok" in job.result else answer(number, "unknown")
        if attempt.status == "busy":
            return answer(number, "busy")
        run = Run(journal, job)
        with self.serial:
            try:
                result = self.execute(run, body)
            except Exception as exc:
                result = self.settle(run, exc)
            journal.complete(job, result)
        if run.pending:
            # 결과를 적고 차례를 넘긴 뒤에 지운다. 지우다 멈추면 다음 기동이 마저 지운다.
            self.fm._purge(*run.pending)
        return result

    def settle(self, run: Run, exc: Exception) -> Payload:
        """파일을 바꾼 뒤의 오류는 기동 복구와 같은 판정을 한 번 하고, 마저 하지 못하면 판정 불가로 남긴다."""
        number = run.job.operation_id
        if not run.changed:
            return answer(number, failure(exc))
        try:
            result = self.recover(run.job)
        except Exception as again:
            exc, result = again, answer(number, "unknown")
        if result["reason"] == "unknown":
            log.warning("파일 변경의 결과를 확인할 수 없습니다: %s", type(exc).__name__,
                        extra={"event": "file_change_unknown", "reason": type(exc).__name__})
        return result

    def parts(self, path: str, *, user: bool = False, inbox: bool = False,
              internal: bool = False) -> list[str]:
        parts = files.split_rel(path)
        if not parts or parts[0] != self.platform:
            raise Denied("not_owner")
        if len(parts) < 2 or "/".join(parts) != path:
            raise Denied()
        if inbox and (len(parts) < 3 or parts[1] != INBOX):
            raise Denied()
        for i, part in enumerate(parts[1:], 1):
            if not part.startswith("."):
                continue
            if i == 1 and ((inbox and part == INBOX) or (internal and part == files.PENDING_DIR)):
                continue
            if user and part == files.TRASH_DIR and i < len(parts) - 1:
                continue
            raise Denied()
        return parts

    def owner(self) -> files.Root:
        fd = files._open_dir(str(self.root), None)
        try:
            st = os.stat(self.platform, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode):
                raise Denied()
        finally:
            os.close(fd)
        return files.Root(self.platform, self.platform, str(self.root / self.platform),
                          st.st_dev, st.st_ino, "platform")

    def target(self, path: str, *, user: bool = False, inbox: bool = False,
               internal: bool = False) -> files.Target:
        parts = self.parts(path, user=user, inbox=inbox, internal=internal)
        root = self.owner()
        fd = self.fm._walk(root, parts[1:-1])
        try:
            try:
                st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise Denied()
            return files.Target(root, fd, parts[-1], "/".join(parts[1:]))
        except BaseException:
            os.close(fd)
            raise

    def source(self, src: files.Target, body: Payload) -> os.stat_result:
        expected = body.get("expected")
        service = body["actor"] != "user"
        if service and expected is None:
            raise Denied()
        try:
            st = self.fm._lstat(src)
        except files.FileError as exc:
            if expected and exc.status == 404:
                raise Denied("changed") from None
            raise
        if expected is not None and stamp(st) != expected:
            raise Denied("changed")
        if not stat.S_ISREG(st.st_mode) and (service or not stat.S_ISDIR(st.st_mode)):
            raise Denied()
        return st

    def apply_db(self, job: Job) -> None:
        body = job.intent["body"]
        if body["op"] in ("mkdir", "publish"):
            return
        action = "rename" if body["op"] == "replace" else body["op"]
        dest = body.get("dest")
        old = str(self.root.joinpath(*self.parts(body["path"], user=True)))
        new = str(self.root.joinpath(*self.parts(dest, user=True))) if dest else None
        if self.store:
            self.store.handle_file_change(action, old, new, change_id=job.digest, archived=body["actor"] == "archive",
                                          targets=job.file_targets)
        elif job.file_targets is not None:
            raise Denied()  # 경로만 받는 콜백으로는 대상 줄을 가릴 수 없다
        elif self.fm.on_change:
            self.fm.on_change(action, old, new)

    def recover(self, job: Job) -> Payload:
        """이름 바꾸기를 다시 실행하지 않는다. 결과를 확인한 뒤에만 DB와 남은 삭제를 잇는다."""
        body = job.intent["body"]
        op, number = body["op"], job.operation_id
        if job.phase == "intent" or op in ("reserve", "release"):
            return answer(number, "error")
        dest = body.get("dest")
        user = body["actor"] == "user"
        rid = body.get("reservation_id", "")
        with guard.change() as held, ExitStack() as stack:
            src = stack.enter_context(self.target(body["path"], user=user))
            current = stamp(self.fm._lstat(src)) if exists(src) else None
            if op == "mkdir":
                if current is None:
                    return answer(number, "error")
                if current != job.intent.get("result"):
                    return answer(number, "unknown")
                return answer(number, dest=body["path"])
            original = job.intent["source"]
            moved = job.intent.get("moved", dest)
            placed = None
            if moved:
                dst = stack.enter_context(self.target(moved, user=True, internal=op == "delete"))
                placed = stamp(self.fm._lstat(dst)) if exists(dst) else None
            if op in ("publish", "replace"):
                own = self.held.get(rid)
                if not own or any(own.body[k] != body[k] for k in ("path", "dest", "expected")):
                    return answer(number, "unknown")
                same = body["path"] == dest
                result = stack.enter_context(self.target(body["inbox"], inbox=True))
                if exists(result):
                    if (current == original and (same or placed is None)
                            and stamp(self.fm._lstat(result)) == job.intent["result"]):
                        return answer(number, "error")
                    return answer(number, "unknown")
                if placed != job.intent["result"] or (not same and current not in (None, original)):
                    return answer(number, "unknown")
                if op == "publish" and current != original:
                    return answer(number, "unknown")
                self.apply_db(job)
                if op == "replace" and not same and current is not None:
                    for path in own.paths:
                        held.remove(path)
                    self.fm._check_unlocked(src, self.fm._locks(held))
                    self.source(src, body)
                    os.unlink(src.name, dir_fd=src.parent_fd)
                    guard.sync(src.parent_fd, paths=own.paths)
            else:
                if current == original and placed is None:
                    return answer(number, "error")
                confirmed_delete = op == "delete" and job.phase in ("placed", "recorded")
                # 녹화가 비워진 원본 이름에 폴더를 다시 만들 수 있다. 옮긴 폴더의 전제는 그대로 확인한다.
                if current is not None and not (job.file_targets is not None and placed == original
                                                and stat.S_ISDIR(self.fm._lstat(src).st_mode)):
                    return answer(number, "unknown")
                if placed != original and not (confirmed_delete and placed is None):
                    return answer(number, "unknown")
                self.apply_db(job)
        if op in ("publish", "replace"):
            self.release(rid)
        return answer(number, dest=dest)

    def publish(self, run: Run, body: Payload) -> Payload:
        rid = body.get("reservation_id", "")
        own = self.held.get(rid)
        if (body["actor"] != "reencode" or not own or not body.get("expected")
                or not body.get("inbox") or not body.get("result_expected")
                or any(body.get(k) != own.body[k] for k in ("path", "dest"))):
            raise Denied()
        if body["expected"] != own.body["expected"]:
            raise Denied("changed")
        same = body["path"] == body["dest"]
        if same and body["op"] != "replace":
            raise Denied("exists")
        with (guard.change() as held, self.target(body["path"]) as src,
              self.target(body["dest"]) as dst, self.target(body["inbox"], inbox=True) as result):
            # 같은 이름을 잡은 다른 묶음은 남긴다. 인수 폴더는 이 놓기에서만 연다.
            for path in (*own.paths, self.root / self.platform / INBOX):
                if path in held:
                    held.remove(path)
            locked = self.fm._locks(held)
            source = self.source(src, body)
            self.fm._check_unlocked(src, locked)
            st = self.fm._lstat(result)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise Denied()
            if stamp(st) != body["result_expected"]:
                raise Denied("changed")
            if st.st_dev != os.fstat(dst.parent_fd).st_dev:
                raise Denied("cross_device")
            intent = dict(body=body, source=stamp(source), result=stamp(st))
            run.step("ready", intent)
            self.fm.rename_at(result, dst.parent_fd, dst.name, locked, replace=same)
            run.changed = True
            guard.sync(dst.parent_fd, result.parent_fd, paths=own.paths)
            run.step("placed")
            if body["op"] == "replace":
                self.apply_db(run.job)
                run.step("recorded")
                if not same:
                    self.source(src, body)
                    os.unlink(src.name, dir_fd=src.parent_fd)
                    guard.sync(src.parent_fd, paths=own.paths)
                    run.step("removed")
        self.release(rid)
        return answer(run.job.operation_id, dest=body["dest"])

    def execute(self, run: Run, body: Payload) -> Payload:
        op, path = body["op"], body["path"]
        if op in ("publish", "replace"):
            return self.publish(run, body)
        if op in ("reserve", "release"):
            return self.reservation(run, body)
        number = run.job.operation_id
        user = body["actor"] == "user"
        if op not in ("mkdir", "rename", "move", "delete"):
            raise Denied()
        dest = body.get("dest")
        if ("dest" in body) != (op in ("rename", "move")) or "inbox" in body:
            raise Denied()
        with guard.change() as held, self.target(path, user=user) as src:
            if user or op == "delete":
                settings = self.settings()
                if user and (not settings.fm_enabled or settings.fm_readonly):
                    raise Denied()
                if (op == "delete" and not (body["actor"] == "archive" and body.get("delete_mode") == "permanent")
                        and body.get("delete_mode") != ("trash" if settings.fm_trash else "permanent")):
                    raise Denied()
            locked = self.fm._locks(held)
            if op == "mkdir":
                if not user or "expected" in body:
                    raise Denied()
                run.step("ready")
                self.fm.mkdir_at(src.parent_fd, files.check_name(src.name), locked)
                run.changed = True
                guard.sync(src.parent_fd, paths=[self.root / path])
                run.step("placed", dict(body=body, result=stamp(self.fm._lstat(src))))
                return answer(number, dest=path)
            st = self.source(src, body)
            intent = dict(body=body, source=stamp(st))
            folder = stat.S_ISDIR(st.st_mode)
            if folder and self.store:
                if dest:
                    self.parts(dest, user=user)
                targets = self.store.folder_targets(str(self.root / path), str(self.root / dest) if dest else None)
                run.job = replace(run.job, file_targets=targets)
            run.step("ready", intent)

            def sync(*fds: int, paths: list[Path]) -> None:
                if folder and self.store is None and self.fm.on_change:
                    # 대상 줄을 지정할 수 없는 콜백은 종전처럼 잠금 안에서 이어서 부른다.
                    for fd in fds:
                        os.fsync(fd)
                else:
                    guard.sync(*fds, paths=paths)

            # 끝난 줄은 기동 때 DB에 다시 반영하므로, 바뀐 폴더가 디스크에 내려간 뒤에 다음 단계를 적는다.
            if op == "delete":
                def before(rel: str) -> None:
                    run.step("ready", dict(intent, moved=f"{self.platform}/{rel}"))

                pending = self.fm.delete_at(src, locked, body.get("delete_mode") == "trash", before)
                run.changed = True
                paths = [self.root / path]
                if pending:
                    run.pending = (src.root, pending)
                    paths.append(Path(src.root.path) / files.PENDING_DIR / pending)
                elif moved := run.job.intent.get("moved"):
                    paths.append(self.root / moved)
                sync(src.parent_fd, paths=paths)
            elif dest:
                with self.target(dest, user=user) as dst:
                    if op == "rename" and Path(path).parent != Path(dest).parent:
                        raise Denied()
                    self.fm.rename_at(src, dst.parent_fd, files.check_name(dst.name), locked)
                    run.changed = True
                    sync(dst.parent_fd, src.parent_fd, paths=[self.root / path, self.root / dest])
            else:
                raise Denied()
            run.step("placed")
            self.apply_db(run.job)
            run.step("recorded")
        return answer(number, dest=dest)
