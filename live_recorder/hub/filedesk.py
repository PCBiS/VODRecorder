"""허브의 파일 관리자. 읽기는 허브가 직접 하고, 바꾸기는 그 파일의 주인이 한다.

- `<녹화 루트>/<플랫폼>/` 아래는 그 플랫폼의 것이다. 보고했는지, 켰는지, 이 허브에 물려 있는지와 상관없다.
  허브는 링크를 푼 실제 경로를 `FILE_CHANGE`로 보내고, 플랫폼은 풀지 않고 자기 잠금 안에서 바꾼다.
- 허브가 직접 바꾸는 것은 허브 폴더, 곧 설정에서 더한 폴더(`fm_roots`)뿐이다. 플랫폼 폴더와 겹치는 폴더는
  허브 폴더로 받지 않는다. 바꿀 때는 허브 폴더만 아는 관리자를 쓰므로 그 사이에 링크로 바꿔도 밖으로 나가지 못한다.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Protocol

from .. import files
from ..core import link
from ..core.config import AppConfig, Settings
from ..platforms import registry
from ..web import filesapi
from .statelink import StateReceiver
from .store import HubStore

log = logging.getLogger("live_recorder.hub.files")

ANSWER_WAIT = 20.0    # 답을 잃었거나 앞선 요청이 끝나지 않았을 때 같은 번호로 다시 묻는 시간
ANSWER_PAUSE = 0.5

NOT_ATTACHED = "이 플랫폼은 허브에 물려 있지 않아 파일을 바꿀 수 없습니다"
NOT_ANSWERING = "이 플랫폼이 응답하지 않아 파일을 바꿀 수 없습니다. 플랫폼이 뜬 뒤 다시 시도하십시오"
NO_RESULT = "결과를 확인하지 못했습니다. 잠시 뒤 목록을 새로 고쳐 확인하십시오"
OTHER_OWNER = "다른 플랫폼이나 허브 폴더로는 옮길 수 없습니다"
REASONS: dict[str, tuple[int, str]] = {
    "in_use": (423, "녹화·마무리·다운로드 중이거나 후처리가 쓰는 파일, 또는 저장 폴더 자체입니다"),
    "not_owner": (403, "이 플랫폼의 폴더가 아닙니다"),
    "not_found": (404, "항목이 없습니다"),
    "exists": (409, "같은 이름이 이미 있습니다"),
    "refused": (400, "플랫폼이 거부했습니다. 파일 관리자 설정이 막 바뀌었거나 바꿀 수 없는 항목입니다"),
    "changed": (409, "그사이 파일이 바뀌었습니다. 목록을 새로 고치십시오"),
    "cross_device": (400, "다른 파일 시스템으로는 옮길 수 없습니다"),
    "permission": (403, "권한이 없습니다"),
    "mount": (409, "마운트 지점이거나 사용 중인 폴더는 바꿀 수 없습니다"),
    "unknown": (500, "플랫폼이 결과를 확인하지 못했습니다. 목록을 새로 고쳐 확인하십시오"),
}


class Host(Protocol):
    """`api`가 쓰는 허브 문맥."""

    postproc: Any

    async def current_settings(self) -> Settings: ...


class FileDesk:
    def __init__(self, cfg: AppConfig, store: HubStore, receiver: StateReceiver, *,
                 locks: Callable[[], Iterable[Path]] = tuple, monotonic: Callable[[], float] = time.monotonic,
                 pause: Callable[[float], None] = time.sleep) -> None:
        self.given_root = Path(os.path.abspath(cfg.record_root))
        self.root = Path(os.path.realpath(cfg.record_root))
        self.store, self.receiver, self.locks = store, receiver, locks
        self.monotonic, self.pause = monotonic, pause
        self.owners = frozenset((*registry.known_names(), *receiver.peers))
        self.reader = files.FileManager(cfg.data_dir, self.all_roots, self.locked, log_dir=cfg.log_dir)
        self.local = files.FileManager(cfg.data_dir, self.hub_roots, self.locked, log_dir=cfg.log_dir)
        self.zip_semaphore = threading.BoundedSemaphore(2)
        self.zip_key_semaphore = threading.BoundedSemaphore(1)
        self._stopping = threading.Event()
        self._cleanup: threading.Thread | None = None

    # ---- 수명 ----
    def start(self) -> None:
        """앞선 실행이 지우다 만 폴더를 마저 지운다. 허브 폴더만 본다(플랫폼 폴더는 그 플랫폼이 한다)."""
        self._stopping.clear()
        self._cleanup = threading.Thread(target=self.local.cleanup_pending, args=(self._stopping,), daemon=True,
                                         name="hub-files-cleanup")
        self._cleanup.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._cleanup is not None:
            self._cleanup.join(10)

    # ---- 폴더 ----
    def platform_roots(self) -> list[tuple[str, str, str]]:
        """물린 플랫폼의 폴더와, 그 안에 있다고 플랫폼이 보고한 저장 폴더. 보고한 폴더는 이름을 보이는 데만 쓴다."""
        out = []
        for platform in sorted(self.receiver.peers):
            folder = self.root / platform
            if folder.is_symlink() or not folder.is_dir():
                continue
            name = self.store.platform_name(platform)
            out.append((str(folder), f"플랫폼: {name}", "platform"))
            shot = self.receiver.snapshot(platform)
            for path in shot.report["roots"] if shot is not None else ():
                inside = self._inside_platform(platform, path)
                if inside is not None:
                    out.append((str(folder / inside), f"{name}: {inside}", "channel"))
        return out

    def _inside_platform(self, platform: str, path: str) -> PurePosixPath | None:
        if "\x00" in path:
            return None
        folder = self.root / platform
        for base in (self.given_root / platform, folder):
            try:
                inside = PurePosixPath(path).relative_to(base)
            except ValueError:
                continue
            if inside.parts and ".." not in inside.parts and Path(os.path.realpath(folder / inside)) == folder / inside:
                return inside
        return None

    def overlaps_platform(self, path: str) -> bool:
        """플랫폼 폴더이거나, 그 안이거나, 그것을 품은 폴더인가. 다른 이름으로 붙인 같은 폴더도 같은 것으로 본다."""
        real = Path(os.path.realpath(path))
        above = files.identity_set([real])
        for name in self.owners:
            folder = self.root / name
            if real == folder or folder in real.parents or real in folder.parents:
                return True
            try:
                own, other = os.stat(folder), os.stat(real)
            except OSError:
                continue
            if (own.st_dev, own.st_ino) in above or (other.st_dev, other.st_ino) in files.identity_set([folder.resolve()]):
                return True
        return False

    def hub_roots(self) -> list[tuple[str, str, str]]:
        return [(path, path, "setting") for path in self.store.settings()["fm_roots"] if not self.overlaps_platform(path)]

    def all_roots(self) -> list[tuple[str, str, str]]:
        return self.platform_roots() + self.hub_roots()

    def locked(self) -> list[str]:
        """각 플랫폼이 자기 폴더 안에서 쓰는 파일과 허브의 후처리가 쓰는 파일을 잠금으로 본다.
        플랫폼 파일을 정말 바꿀 수 있는지는 주인이 그때 다시 정한다."""
        out = [str(path) for path in self.locks()]
        for platform in self.receiver.peers:
            shot = self.receiver.snapshot(platform)
            for path in (shot.report.get("busy_paths") or ()) if shot is not None else ():
                inside = self._inside_platform(platform, path)
                if inside is not None:
                    out.append(str(self.root / platform / inside))
        return out

    # ---- 주인 판정 ----
    def _place(self, root_key: object, rel: object, *, follow_last: bool) -> tuple[str | None, str, files.Target]:
        """(주인 플랫폼 또는 None, 녹화 루트 기준 실제 경로, 닫은 자리). 주인이 플랫폼이 아니면 경로는 빈 글이다."""
        with self.reader.resolve(root_key, rel, follow_last=follow_last) as t:
            real = Path(t.root.path, *t.rel.split("/")) if t.rel else Path(t.root.path)
        try:
            inside = real.relative_to(self.root)
        except ValueError:
            return None, "", t
        if not inside.parts or inside.parts[0] not in self.owners:
            return None, "", t
        if inside.parts[0] not in self.receiver.peers:
            raise files.FileError(403, NOT_ATTACHED)
        return inside.parts[0], inside.as_posix(), t

    def _item(self, root_key: object, rel: object, what: str) -> tuple[str | None, str, files.Target]:
        owner, path, t = self._place(root_key, rel, follow_last=False)
        if not t.name:
            raise files.FileError(400, f"허용 루트 자체는 {what} 수 없습니다")
        return owner, path, t

    # ---- 바꾸기 ----
    def mkdir(self, root_key: object, rel: object, name: object, show_hidden: bool = True) -> None:
        name = files.check_name(name)
        files.FileManager._check_hidden(rel, show_hidden, status=403)
        owner, path, t = self._place(root_key, rel, follow_last=True)
        files.FileManager._check_hidden(t.rel, show_hidden, status=403)
        if owner is None:
            return self.local.mkdir(root_key, rel, name, show_hidden)
        self._ask(owner, "mkdir", f"{path}/{name}")

    def rename(self, root_key: object, rel: object, new_name: object, show_hidden: bool = True) -> str:
        new_name = files.check_name(new_name)
        files.FileManager._check_hidden(rel, show_hidden, status=403)
        owner, path, t = self._item(root_key, rel, "바꿀")
        files.FileManager._check_hidden(t.rel, show_hidden, status=403)
        if owner is None:
            return self.local.rename(root_key, rel, new_name, show_hidden)
        self._ask(owner, "rename", path, dest=str(PurePosixPath(path).with_name(new_name)))
        return PurePosixPath(t.rel).with_name(new_name).as_posix()

    def move(self, root_key: object, rels: object, dest_root: object, dest_rel: object, show_hidden: bool = True) -> int:
        items = files.FileManager._items(rels)
        files.FileManager._check_hidden(dest_rel, show_hidden, status=403)
        for rel in items:
            files.FileManager._check_hidden(rel, show_hidden, status=403, allow_trash_inner=True)

        def one(rel: str) -> None:
            dest_owner, dest, d = self._place(dest_root, dest_rel, follow_last=True)
            files.FileManager._check_hidden(d.rel, show_hidden, status=403)
            owner, path, t = self._item(root_key, rel, "옮길")
            files.FileManager._check_hidden(t.rel, show_hidden, status=403, allow_trash_inner=True)
            if owner != dest_owner:
                raise files.FileError(400, OTHER_OWNER)
            if owner is None:
                self.local.move(root_key, [rel], dest_root, dest_rel, show_hidden)
            else:
                self._ask(owner, "move", path, dest=f"{dest}/{t.name}")

        return self._each(items, one, "옮겼습니다")

    def delete(self, root_key: object, rels: object, mode: object, trash_enabled: bool, show_hidden: bool = True) -> int:
        """화면이 알려 준 방식과 설정이 다르면 아무것도 하지 않는다. 플랫폼도 자기가 받은 설정과 다시 견준다."""
        expected = "trash" if trash_enabled else "permanent"
        if mode != expected:
            raise files.FileError(409, "삭제 방식이 바뀌었습니다. 화면을 새로 고친 뒤 다시 확인하십시오")
        items = files.FileManager._items(rels)
        for rel in items:
            files.FileManager._check_hidden(rel, show_hidden, status=403, allow_trash_inner=True)

        def one(rel: str) -> None:
            owner, path, t = self._item(root_key, rel, "지울")
            files.FileManager._check_hidden(t.rel, show_hidden, status=403, allow_trash_inner=True)
            if owner is None:
                self.local.delete(root_key, [rel], mode, trash_enabled, show_hidden)
            else:
                self._ask(owner, "delete", path, delete_mode=expected)

        return self._each(items, one, "지웠습니다")

    @staticmethod
    def _each(rels: object, one: Callable[[str], None], did: str) -> int:
        done = 0
        for rel in files.FileManager._items(rels):
            try:
                one(rel)
            except files.FileError as e:
                if done:
                    raise files.FileError(e.status, f"{e.message} (앞의 {done}개는 {did})") from None
                raise
            done += 1
        return done

    def _ask(self, platform: str, op: str, path: str, **fields: str) -> None:
        """주인에게 한 번 시킨다. 답을 잃으면 같은 번호로 다시 묻고, 끝내 모르면 됐다고도 안 됐다고도 하지 않는다."""
        number = uuid.uuid4().hex
        try:
            for value in (path, *fields.values()):
                value.encode("utf-8")   # 접점은 UTF-8 이름만 옮긴다
            body = link.FILE_CHANGE.build(request_id=number, op=op, path=path, actor="user", **fields)
        except (link.LinkError, UnicodeEncodeError):
            raise files.FileError(400, "경로가 올바르지 않습니다") from None
        until = self.monotonic() + ANSWER_WAIT
        sent = False
        while True:
            try:
                reply = self.receiver.send(platform, link.FILE_PATH, body)
            except link.LinkError as e:
                if e.unsent and not sent:
                    log.warning("파일 변경을 맡기지 못했습니다: %s", e.reason,
                                extra={"event": "hub_file_change_unsent", "platform": platform, "reason": e.reason})
                    raise files.FileError(503, NOT_ANSWERING) from None
                sent = True
            else:
                sent = True
                if reply["request_id"] == number and reply["ok"]:
                    return
                if reply["request_id"] == number and reply["reason"] != "busy":
                    status, message = REASONS.get(reply["reason"], (500, "파일 작업에 실패했습니다"))
                    raise files.FileError(status, message)
            if self.monotonic() >= until:
                log.warning("파일 변경의 결과를 받지 못했습니다", extra={"event": "hub_file_change_unknown", "platform": platform})
                raise files.FileError(504, NO_RESULT)
            self.pause(ANSWER_PAUSE)

    # ---- 주소 ----
    def off_roots(self, roots: list[files.Root]) -> set[str]:
        off = {self.root / name for name in self.receiver.peers if not self.store.selection(name).selected}
        return {root.key for root in roots if root.source in {"platform", "channel"}
                and any(Path(root.path).is_relative_to(folder) for folder in off)}

    def api(self, host: Host) -> filesapi.Desk:
        def annotate(root: str, folder: str, entries: list[dict[str, Any]]) -> None:
            queue = host.postproc
            notes = queue.annotate(root, folder, entries) if queue is not None else {}
            for entry in entries:
                if entry["path"] in notes:
                    entry.setdefault("ext", {})["reencode"] = notes[entry["path"]]

        return filesapi.Desk(reader=self.reader, changes=self, settings=host.current_settings,
                             fresh_settings=host.current_settings, annotate=annotate,
                             zip_semaphore=self.zip_semaphore, zip_key_semaphore=self.zip_key_semaphore,
                             off_roots=self.off_roots)


def build(ctx: Any) -> FileDesk:
    return FileDesk(ctx.cfg, ctx.store, ctx.receiver,
                    locks=lambda: ctx.postproc.lock_targets() if ctx.postproc is not None else ())
