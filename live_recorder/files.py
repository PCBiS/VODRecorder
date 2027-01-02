"""파일 관리자.

웹의 경로 입력은 `FileManager.resolve()` 하나를 거친다. 이 함수는
1. 경로 문자열을 검사하고(절대 경로, `..`, 역슬래시, NUL 거부),
2. 심볼릭 링크를 풀어 정규화한 위치가 허용 루트 안인지 보고,
3. 그 위치를 루트 디렉터리부터 한 단계씩 `O_NOFOLLOW`로 다시 연다.
조작은 3에서 연 디렉터리 fd를 기준(`dir_fd`)으로 한다. 2와 3 사이에 누가 폴더를 심볼릭 링크로
바꿔치기해도 3에서 거부되고, 연 뒤에 바꿔도 fd는 원래 폴더를 가리킨다(검사와 사용 사이의 경합 방지).

잠금은 경로 문자열이 아니라 (장치, inode)로 비교한다. 대소문자나 유니코드 정규화가 다른 이름으로
같은 파일을 가리켜도 같은 항목으로 본다.
"""

from __future__ import annotations

import ctypes
import sys
import errno
import hashlib
import logging
import secrets
import os
import shutil
import stat
import struct
import threading
import time
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

from .core.pathguard import Locked, guard, identity

log = logging.getLogger("live_recorder.web")
PENDING_DIR = ".recorder-trash-pending"
TRASH_DIR = ".trash"
QUARANTINE_DIR = ".recorder-quarantine"
PART_SUFFIXES = (".part",)
FORBIDDEN_ROOTS = ("/", "/proc", "/sys", "/dev", "/etc", "/boot", "/run", "/bin", "/sbin", "/lib", "/lib64", "/usr",
                   "/System", "/Library", "/Applications", "/cores")  # 뒤의 넷은 macOS의 시스템 경로
NEW_FORBIDDEN_ROOTS = ("/root",)  # 기존 등록 루트는 유지하고 경고만 남기며, 신규 추가만 거부한다
FM_ALLOWED_BASES_ENV = "LIVE_RECORDER_FM_ALLOWED_BASES"
_warned_roots_lock = threading.Lock()
_warned_new_forbidden = False
MAX_NAME_BYTES = 255
MAX_ITEMS = 200
ZIP_MAX_KEEP_FDS = 64
ZIP_MAX_ENTRIES = 10_000
ZIP_MAX_DEPTH = 32
ZIP_PLAN_TIMEOUT = 30.0
_ZIP64_LIMIT = 0xFFFFFFFF
_ZIP_DD_SIG = 0x08074B50
_ZIP_FLAGS = 0x0808  # bit 3: data descriptor, bit 11: UTF-8 filename
_ZIP_VERSION = 45
_MISSING_ENTRY_NAME = "_빠진_파일.txt"
ZIP_ENTRY_OVERHEAD = 148  # LFH(30) + ZIP64 extra(20) + DD(24) + CDH(46) + ZIP64 extra(28)
ZIP_FOOTER_BYTES = 98     # ZIP64 EOCD(56) + ZIP64 Locator(20) + EOCD(22)
RENAME_NOREPLACE = 1
RENAME_EXCL_DARWIN = 0x00000004  # macOS <sys/stdio.h>의 RENAME_EXCL
_AT_FDCWD = -100

# 화면과 서버가 주고받는 필드 이름은 여기 한 곳에서 정한다.
# 웹 API의 요청 모델(web.py)과 화면(app.js의 FILE_FIELDS)이 이 표와 같은지 시험이 확인한다.
FIELDS: dict[str, tuple[str, ...]] = {
    "list": ("root", "path"),
    "download": ("root", "path"),
    "download_zip": ("root", "paths"),
    "mkdir": ("root", "path", "name"),
    "rename": ("root", "path", "new_name"),
    "move": ("root", "paths", "dest_root", "dest_path"),
    "delete": ("root", "paths", "mode"),
}
ENTRY_FIELDS = ("name", "path", "type", "size", "mtime", "locked", "symlink")


class FileError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Root:
    key: str
    label: str
    path: str  # 정규화한 실제 경로
    dev: int
    ino: int
    source: str  # channel | platform | replay | setting


@dataclass
class Target:
    root: Root
    parent_fd: int  # 호출한 쪽이 닫는다(close())
    name: str  # 루트 자체면 ""
    rel: str  # 루트 기준 상대 경로(정규화한 실제 위치)

    def close(self) -> None:
        try:
            os.close(self.parent_fd)
        except OSError:
            pass

    def __enter__(self) -> "Target":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _renameat2(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    """대상 이름이 있으면 실패한다. 덮어쓰지 않는다.
    리눅스는 renameat2(RENAME_NOREPLACE), macOS는 renameatx_np(RENAME_EXCL)다."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        r = libc.renameatx_np(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), RENAME_EXCL_DARWIN)
    else:
        r = libc.renameat2(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), RENAME_NOREPLACE)
    if r != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def check_name(name: object, *, dots: bool = False) -> str:
    """새 이름에 `/`, `\\`, `..`이 있거나 비었으면 거부한다. 숨김 이름(점으로 시작)과 `.part`로 끝나는 이름도
    받지 않는다. 기동 복구가 완성된 파일을 남은 임시 파일로 잘못 보지 않게 하기 위해서다. `dots`는 앱이 지은 한 마디 이름에만 쓴다: 방송 제목의
    `...`이 그대로 들어간다."""
    if not isinstance(name, str):
        raise FileError(400, "이름이 올바르지 않습니다")
    if (not name or name in (".", "..") or "/" in name or "\\" in name or (not dots and ".." in name) or "\x00" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name) or name != name.strip()
            or len(name.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES):
        raise FileError(400, "이름에 쓸 수 없는 문자가 있거나 너무 깁니다")
    if name.startswith(".") or name.casefold().endswith(PART_SUFFIXES):
        raise FileError(400, "점으로 시작하는 이름과 .part로 끝나는 이름은 쓸 수 없습니다")
    return name


def split_rel(path: object) -> list[str]:
    """루트 기준 상대 경로를 나눈다. 절대 경로, `..`, 역슬래시, NUL은 거부한다."""
    if path is None:
        path = ""
    if not isinstance(path, str) or len(path) > 4096 or "\x00" in path or "\\" in path:
        raise FileError(400, "경로가 올바르지 않습니다")
    if path.startswith("/"):
        raise FileError(400, "절대 경로는 쓸 수 없습니다")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise FileError(400, "'..'은 쓸 수 없습니다")
    return parts


def _open_dir(name: str, dir_fd: int | None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(name, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(name, flags)


def identity_set(paths: Iterable[str | os.PathLike]) -> set[tuple[int, int]]:
    """잠긴 파일과 그 위 모든 폴더의 (장치, inode). 아직 없는 파일은 있는 가장 가까운 폴더부터 센다."""
    out: set[tuple[int, int]] = set()
    for raw in paths:
        p = Path(os.path.abspath(raw))
        while True:
            try:
                st = os.lstat(p)
            except OSError:
                if p.parent == p:
                    break
                p = p.parent
                continue
            out.add((st.st_dev, st.st_ino))
            if p.parent == p:
                break
            p = p.parent
    return out


def is_hidden(name: str) -> bool:
    """숨김 파일과 임시 파일(.part)."""
    return name.startswith(".") or name.endswith(PART_SUFFIXES)


def _fm_allowed_bases(environ: dict[str, str] | None = None) -> tuple[str, ...] | None:
    """선택적 허용 상위 폴더 목록(미설정이면 None). 설정돼 있으면 유효한 절대 경로만 남긴다."""
    raw = (os.environ if environ is None else environ).get(FM_ALLOWED_BASES_ENV)
    if raw is None or not raw.strip():
        return None
    return tuple(os.path.realpath(entry) for item in raw.split(",") if (entry := item.strip()) and os.path.isabs(entry))


def is_new_forbidden_root(path: str) -> bool:
    """신규 허용 루트로 지정할 수 없는 경로(/root 및 그 하위)인가."""
    if not os.path.isabs(path):
        return False
    real = os.path.realpath(path)
    return any(real == f or real.startswith(f.rstrip(os.sep) + os.sep) for f in NEW_FORBIDDEN_ROOTS)


def _warn_new_forbidden_root() -> None:
    """기존에 등록된 신규 금지 루트를 유지할 때 프로세스당 1회만 경고한다(경로·비밀값 미포함)."""
    global _warned_new_forbidden
    should_log = False
    with _warned_roots_lock:
        if not _warned_new_forbidden:
            _warned_new_forbidden = True
            should_log = True
    if should_log:
        log.warning("권장하지 않는 기존 허용 루트가 유지되고 있습니다. 다른 경로로 옮기십시오",
                    extra={"event": "fm_root_warning", "reason": "legacy_forbidden_root"})


class FileManager:
    def __init__(self, data_dir: Path, roots: Callable[[], list[tuple[str, str, str]]],
                 locked_paths: Callable[[], list[str]], *, after_check: Callable[[Root, list[str]], None] | None = None,
                 protected: Callable[[], Iterable[Path]] = tuple,
                 log_dir: Path | None = None, on_change: Callable[[str, str, str | None], None] | None = None):
        """roots: (실제 경로, 표시 이름, 출처) 목록을 돌려주는 함수. locked_paths: 진행 중인 파일 경로 목록."""
        self.data_dir = Path(os.path.realpath(data_dir))
        self.log_dir = Path(os.path.realpath(log_dir)) if log_dir else None
        self._roots_source = roots
        self._locked_source = locked_paths
        self._protected = protected
        self.after_check = after_check  # 시험용. 검사와 사용 사이에 끼어들 자리
        self.on_change = on_change

    # ---- 루트 ----
    def root_problem(self, path: str, *, reject_new: bool = False) -> str | None:
        """허용 루트로 쓸 수 없는 이유. 없으면 None."""
        if not os.path.isabs(path):
            return "절대 경로가 아닙니다"
        real = os.path.realpath(path)
        if PENDING_DIR in Path(real).parts:
            return "삭제 대기 폴더입니다"
        if not os.path.isdir(real):
            return "폴더가 없습니다"
        if real == "/" or any(real == f or real.startswith(f + os.sep) for f in FORBIDDEN_ROOTS if f != "/"):
            return "시스템 경로이거나 그 하위입니다"
        if reject_new and is_new_forbidden_root(real):
            return "신규 허용 루트로 지정할 수 없는 경로입니다"
        bases = _fm_allowed_bases()
        if bases is not None and not any(real == b or real.startswith(b.rstrip(os.sep) + os.sep) for b in bases):
            return "허용된 상위 폴더 밖입니다"
        data = str(self.data_dir)
        if real == data or real.startswith(data + os.sep) or data.startswith(real.rstrip(os.sep) + os.sep):
            return "데이터 폴더(비밀 저장소)를 포함합니다"
        if self.log_dir:
            logs = str(self.log_dir)
            if real == logs or real.startswith(logs + os.sep) or logs.startswith(real.rstrip(os.sep) + os.sep):
                return "로그 폴더를 포함합니다"
        return None

    def roots(self) -> list[Root]:
        out: dict[str, Root] = {}
        for path, label, source in self._roots_source():
            if self.root_problem(path):
                continue
            real = os.path.realpath(path)
            if is_new_forbidden_root(real):
                _warn_new_forbidden_root()
            if real in out:
                continue
            st = os.stat(real)
            key = hashlib.sha256(real.encode("utf-8", "surrogateescape")).hexdigest()[:16]
            out[real] = Root(key, label, real, st.st_dev, st.st_ino, source)
        return list(out.values())

    def get_root(self, key: object) -> Root:
        for r in self.roots():
            if r.key == key:
                return r
        raise FileError(404, "허용 루트가 아닙니다")

    # ---- 경로 해석 ----
    def resolve(self, root_key: object, rel: object, *, follow_last: bool = True) -> Target:
        """모든 파일 경로가 거치는 함수. 실제 위치가 허용 루트 안일 때만 그 부모 폴더의 fd를 연다."""
        root = self.get_root(root_key)
        parts = split_rel(rel)
        joined = os.path.join(root.path, *parts) if parts else root.path
        if parts and not follow_last:
            real_parent = os.path.realpath(os.path.dirname(joined))
            real = os.path.join(real_parent, parts[-1])
        else:
            real = os.path.realpath(joined)
        # 심볼릭 링크를 푼 위치가 어느 허용 루트 안인가. 요청한 루트를 먼저 본다
        owner = None
        for candidate in [root] + [r for r in self.roots() if r.key != root.key]:
            if real == candidate.path or real.startswith(candidate.path.rstrip(os.sep) + os.sep):
                owner = candidate
                break
        if owner is None:
            raise FileError(403, "허용 루트 밖입니다")
        rel_parts = [p for p in os.path.relpath(real, owner.path).split(os.sep) if p not in ("", ".")]
        if PENDING_DIR in Path(real).parts or PENDING_DIR in parts:
            raise FileError(404, "경로가 없습니다")
        if self.after_check:
            self.after_check(owner, rel_parts)
        fd = self._walk(owner, rel_parts[:-1])
        return Target(owner, fd, rel_parts[-1] if rel_parts else "", "/".join(rel_parts))

    def _walk(self, root: Root, parts: list[str]) -> int:
        try:
            fd = _open_dir(root.path, None)
        except OSError:
            raise FileError(404, "허용 루트를 열 수 없습니다") from None
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (root.dev, root.ino):
            os.close(fd)
            raise FileError(409, "허용 루트가 바뀌었습니다")
        for part in parts:
            try:
                nxt = _open_dir(part, fd)
            except OSError as e:
                os.close(fd)
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise FileError(409, "경로가 바뀌었습니다(심볼릭 링크)") from None
                raise FileError(404, "경로가 없습니다") from None
            os.close(fd)
            fd = nxt
        return fd

    # ---- 잠금 ----
    def locked_ids(self) -> set[tuple[int, int]]:
        return identity_set([*self._locked_source(), *guard.paths()])

    def _locks(self, held: list[Path]) -> Locked:
        try:
            locked = Locked([*self._locked_source(), *held])
            # 설정 루트가 같은 경로를 먼저 내놓더라도 구조 폴더는 보호한다.
            folders = [Path(path) for path, _, source in self._roots_source() if source != "setting"]
            folders.extend(self._protected())
            locked.storage.update(identity_set(p.resolve() for p in folders if p.is_dir()))
            return locked
        except Exception as exc:
            log.warning("파일 잠금 목록을 확인하지 못했습니다 (%s)", type(exc).__name__)
            raise FileError(423, "잠금 목록을 확인할 수 없어 변경할 수 없습니다") from None

    def _check_name(self, fd: int, name: str, locked: Locked) -> None:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st and identity(st) in locked.storage:
            raise FileError(423, "저장 폴더 자체나 그 상위 폴더는 변경할 수 없습니다")
        if ((st and identity(st) in locked.ids) or (identity(os.fstat(fd)), name) in locked.names
                or any(self._inside(fd, tree) for tree in locked.trees)):
            raise FileError(423, "녹화·마무리·다운로드 중인 파일이나 그 파일이 든 폴더입니다")

    def _check_unlocked(self, t: Target, locked: Locked) -> None:
        self._lstat(t)
        self._check_name(t.parent_fd, t.name, locked)

    @staticmethod
    def _lstat(t: Target) -> os.stat_result:
        try:
            return os.stat(t.name, dir_fd=t.parent_fd, follow_symlinks=False) if t.name else os.fstat(t.parent_fd)
        except FileNotFoundError:
            raise FileError(404, "항목이 없습니다") from None

    # ---- 조회 ----
    @staticmethod
    def _check_hidden(rel: object, show_hidden: bool, *, status: int = 404, allow_trash_inner: bool = False) -> None:
        """숨김을 끈 상태에서는 `.`으로 시작하는 경로 조각이나 `.part` 파일을 거부한다.
        변경 작업의 이동·삭제에서는 `.trash` 내부 항목의 복원·비우기를 위해 첫 조각 `.trash`만 예외로 둔다."""
        if show_hidden or not isinstance(rel, str):
            return
        parts = [p for p in rel.split("/") if p and p != "."]
        if allow_trash_inner and len(parts) >= 2 and parts[0] == TRASH_DIR:
            parts = parts[1:]
        if any(is_hidden(p) for p in parts):
            raise FileError(status, "숨김 항목은 변경할 수 없습니다" if status == 403 else "경로가 없습니다")

    def list_dir(self, root_key: object, rel: object, show_hidden: bool) -> dict:
        self._check_hidden(rel, show_hidden)
        locked = self.locked_ids()
        with self.resolve(root_key, rel) as t:
            self._check_hidden(t.rel, show_hidden)  # 심볼릭 링크를 푼 실제 경로의 단계 이름도 본다
            try:
                fd = _open_dir(t.name, t.parent_fd) if t.name else os.dup(t.parent_fd)
            except NotADirectoryError:
                raise FileError(400, "폴더가 아닙니다") from None
            except OSError as e:
                if e.errno == errno.ENOTDIR:
                    raise FileError(400, "폴더가 아닙니다") from None
                if e.errno == errno.ELOOP:
                    raise FileError(409, "경로가 바뀌었습니다(심볼릭 링크)") from None
                raise FileError(404, "경로가 없습니다") from None
            try:
                entries = []
                with os.scandir(fd) as it:
                    for entry in it:
                        if entry.name == PENDING_DIR or (not show_hidden and is_hidden(entry.name)):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        link = stat.S_ISLNK(st.st_mode)
                        is_dir = stat.S_ISDIR(st.st_mode) or (link and entry.is_dir())
                        entries.append({
                            "name": entry.name,
                            "path": "/".join(p for p in (t.rel, entry.name) if p),
                            "type": "dir" if is_dir else "file",
                            "size": None if is_dir else st.st_size,
                            "mtime": st.st_mtime,
                            "locked": (st.st_dev, st.st_ino) in locked,
                            "symlink": link,
                        })
            finally:
                os.close(fd)
            entries.sort(key=lambda e: (e["type"] != "dir", unicodedata.normalize("NFC", e["name"]).casefold(), e["name"]))
            return {"root": t.root.key, "path": t.rel, "entries": entries[:5000], "truncated": len(entries) > 5000}

    def usage(self) -> list[dict]:
        out = []
        for r in self.roots():
            try:
                du = shutil.disk_usage(r.path)
            except OSError:
                continue
            out.append({"key": r.key, "label": r.label, "source": r.source, "total": du.total, "used": du.used, "free": du.free})
        return out

    def open_file(self, root_key: object, rel: object, show_hidden: bool = True) -> tuple[int, int, str]:
        """내려받기. (fd, 크기, 이름). 호출한 쪽이 fd를 닫는다."""
        self._check_hidden(rel, show_hidden)
        with self.resolve(root_key, rel) as t:
            self._check_hidden(t.rel, show_hidden)  # 심볼릭 링크를 푼 실제 경로의 단계 이름도 본다
            if not t.name:
                raise FileError(400, "폴더는 내려받을 수 없습니다")
            try:
                # O_NONBLOCK: FIFO 같은 것을 열다 멈추지 않게. 일반 파일인지 본 뒤 다시 막는 읽기로 돌린다
                fd = os.open(t.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=t.parent_fd)
            except OSError as e:
                raise FileError(409 if e.errno == errno.ELOOP else 404, "파일을 열 수 없습니다") from None
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                raise FileError(400, "일반 파일이 아닙니다")
            os.set_blocking(fd, True)
            return fd, st.st_size, t.name

    # ---- 일괄 ZIP 내려받기 ----
    def prepare_zip(self, root_key: object, rels: object, show_hidden: bool = False,
                    max_bytes: int = 100 * 1024 ** 3,
                    max_entries: int | None = None,
                    max_depth: int | None = None,
                    plan_timeout: float | None = None) -> "ZipPlan":
        """고른 파일·폴더를 재귀로 모아 무압축 ZIP 스트리밍 계획과 Content-Length를 만든다."""
        if not isinstance(rels, list) or not rels or not all(isinstance(r, str) for r in rels):
            raise FileError(400, "내려받을 항목을 고르십시오")
        if len(rels) > MAX_ITEMS:
            raise FileError(400, f"항목은 1~{MAX_ITEMS}개입니다")
        entry_limit = ZIP_MAX_ENTRIES if max_entries is None else max_entries
        depth_limit = ZIP_MAX_DEPTH if max_depth is None else max_depth
        timeout = ZIP_PLAN_TIMEOUT if plan_timeout is None else plan_timeout
        deadline = time.monotonic() + timeout
        limit_label = (f"{max_bytes // (1024 ** 3)} GiB"
                       if max_bytes >= 1024 ** 3 and max_bytes % (1024 ** 3) == 0
                       else f"{max_bytes} bytes")

        def check_deadline() -> None:
            if time.monotonic() > deadline:
                raise FileError(503, "일괄 다운로드 준비 시간이 초과되었습니다. 항목을 나누어 다시 시도하십시오")

        targets: list[Target] = []
        try:
            for rel in rels:
                check_deadline()
                self._check_hidden(rel, show_hidden)
                t = self.resolve(root_key, rel)
                targets.append(t)
                self._check_hidden(t.rel, show_hidden)
                if not t.name:
                    raise FileError(400, "허용 루트 자체는 내려받을 수 없습니다")

            parent_lists = [t.rel.split("/")[:-1] for t in targets]
            if len({t.root.key for t in targets}) == 1:
                base_parts = list(parent_lists[0])
                for pl in parent_lists[1:]:
                    limit = min(len(base_parts), len(pl))
                    i = 0
                    while i < limit and base_parts[i] == pl[i]:
                        i += 1
                    base_parts = base_parts[:i]
            else:
                base_parts = []

            single_dir = len(targets) == 1 and stat.S_ISDIR(self._lstat(targets[0]).st_mode)
            if single_dir:
                folder_raw = targets[0].name
            elif base_parts:
                folder_raw = base_parts[-1]
            else:
                folder_raw = Path(targets[0].root.path).name or "files"
            folder_name = _safe_zip_label(folder_raw)

            locked = self.locked_ids()
            entries: list[ZipEntry] = []
            missing: list[tuple[str, str]] = []
            seen_rel: set[tuple[str, tuple[str, ...]]] = set()
            seen_arcnames: set[str] = set()
            total_zip_bytes = ZIP_FOOTER_BYTES
            kept_fds = 0

            def claim_arc(raw_arc: str) -> str:
                safe_arc = _unique_arcname(_zip_text(raw_arc), seen_arcnames)
                seen_arcnames.add(safe_arc)
                return safe_arc

            def add_missing(key: tuple[str, tuple[str, ...]], raw_arc: str, reason: str) -> None:
                if key not in seen_rel:
                    if len(missing) >= entry_limit:
                        raise FileError(413, f"고른 항목이 최대 개수({entry_limit}개)를 넘습니다")
                    seen_rel.add(key)
                    missing.append((claim_arc(raw_arc), reason))

            def add_regular_file(parent_fd: int, name: str, rel_parts: tuple[str, ...], arcname: str,
                                 root: Root, top_level: bool) -> None:
                nonlocal total_zip_bytes, kept_fds
                check_deadline()
                key = (root.key, rel_parts)
                if key in seen_rel:
                    return
                try:
                    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    add_missing(key, arcname, "항목이 없습니다" if top_level else "열 수 없는 파일")
                    return
                except OSError:
                    add_missing(key, arcname, "열 수 없는 파일")
                    return
                if stat.S_ISLNK(st.st_mode):
                    return
                if (st.st_dev, st.st_ino) in locked:
                    add_missing(key, arcname, "잠긴 파일")
                    return
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent_fd)
                except OSError as e:
                    if top_level and e.errno == errno.ELOOP:
                        raise FileError(409, "경로가 바뀌었습니다(심볼릭 링크)") from None
                    add_missing(key, arcname, "열 수 없는 파일")
                    return
                fd_owned = True
                try:
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode):
                        os.close(fd)
                        fd_owned = False
                        add_missing(key, arcname, "일반 파일이 아닙니다")
                        return
                    os.set_blocking(fd, True)
                    if len(entries) >= entry_limit:
                        raise FileError(413, f"고른 파일이 최대 개수({entry_limit}개)를 넘습니다")
                    size = fst.st_size
                    safe_arc = claim_arc(arcname)
                    name_bytes = safe_arc.encode("utf-8")
                    entry_bytes = ZIP_ENTRY_OVERHEAD + 2 * len(name_bytes) + size
                    if total_zip_bytes + entry_bytes > max_bytes:
                        raise FileError(413, f"고른 파일의 전체 크기가 최대 한도({limit_label})를 넘습니다")
                    total_zip_bytes += entry_bytes
                    dostime, dosdate = _dos_datetime(fst.st_mtime)
                    keep_fd: int | None = None
                    if kept_fds < ZIP_MAX_KEEP_FDS:
                        keep_fd = fd
                        fd_owned = False
                        kept_fds += 1
                    else:
                        os.close(fd)
                        fd_owned = False
                finally:
                    if fd_owned:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                seen_rel.add(key)
                entries.append(ZipEntry(
                    arcname=safe_arc,
                    name_bytes=name_bytes,
                    size=size,
                    dostime=dostime,
                    dosdate=dosdate,
                    root=root,
                    rel_parts=rel_parts,
                    fd=keep_fd,
                ))

            def walk_dir(dir_fd: int, rel_prefix: tuple[str, ...], arc_prefix: tuple[str, ...], root: Root,
                         depth: int = 1) -> None:
                check_deadline()
                if depth > depth_limit:
                    raise FileError(413, f"폴더 깊이가 최대 한도({depth_limit}단계)를 넘습니다")
                try:
                    with os.scandir(dir_fd) as it:
                        children = list(it)
                except OSError:
                    return
                children.sort(key=lambda e: (unicodedata.normalize("NFC", e.name).casefold(), e.name))
                for child in children:
                    check_deadline()
                    if child.name == PENDING_DIR or (not show_hidden and is_hidden(child.name)):
                        continue
                    child_rel = (*rel_prefix, child.name)
                    child_arc = (*arc_prefix, child.name)
                    key = (root.key, child_rel)
                    try:
                        cst = child.stat(follow_symlinks=False)
                    except OSError:
                        add_missing(key, "/".join(child_arc), "열 수 없는 파일")
                        continue
                    if stat.S_ISLNK(cst.st_mode):
                        continue
                    if stat.S_ISDIR(cst.st_mode):
                        if depth >= depth_limit:
                            raise FileError(413, f"폴더 깊이가 최대 한도({depth_limit}단계)를 넘습니다")
                        try:
                            sub_fd = _open_dir(child.name, dir_fd)
                        except OSError:
                            add_missing(key, "/".join(child_arc), "열 수 없는 폴더")
                            continue
                        try:
                            walk_dir(sub_fd, child_rel, child_arc, root, depth + 1)
                        finally:
                            os.close(sub_fd)
                    else:
                        add_regular_file(dir_fd, child.name, child_rel, "/".join(child_arc), root, top_level=False)

            try:
                for t in targets:
                    check_deadline()
                    rel_parts = tuple(t.rel.split("/"))
                    if base_parts and len(rel_parts) > len(base_parts) and list(rel_parts[:len(base_parts)]) == base_parts:
                        arc_parts = rel_parts[len(base_parts):]
                    else:
                        arc_parts = rel_parts
                    arcname = "/".join(arc_parts)
                    key = (t.root.key, rel_parts)
                    try:
                        st = os.stat(t.name, dir_fd=t.parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        add_missing(key, arcname, "항목이 없습니다")
                        continue
                    except OSError:
                        add_missing(key, arcname, "열 수 없는 파일")
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        try:
                            dir_fd = _open_dir(t.name, t.parent_fd)
                        except OSError as e:
                            if e.errno == errno.ELOOP:
                                raise FileError(409, "경로가 바뀌었습니다(심볼릭 링크)") from None
                            add_missing(key, arcname, "열 수 없는 폴더")
                            continue
                        try:
                            walk_dir(dir_fd, rel_parts, arc_parts, t.root, depth=1)
                        finally:
                            os.close(dir_fd)
                    else:
                        add_regular_file(t.parent_fd, t.name, rel_parts, arcname, t.root, top_level=True)

                if not entries:
                    if missing and all(r == "항목이 없습니다" for _, r in missing):
                        raise FileError(404, "항목이 없습니다")
                    if missing and any(r == "잠긴 파일" for _, r in missing):
                        raise FileError(423, "잠긴 파일뿐이라 내려받을 파일이 없습니다")
                    raise FileError(400, "내려받을 파일이 없습니다")

                file_count = len(entries)
                if missing:
                    if len(entries) + 1 > entry_limit:
                        raise FileError(413, f"고른 파일이 최대 개수({entry_limit}개)를 넘습니다")
                    missing_name = _MISSING_ENTRY_NAME
                    idx = 1
                    while missing_name in seen_arcnames:
                        missing_name = f"_빠진_파일_{idx}.txt"
                        idx += 1
                    missing_bytes = "".join(f"{p}\t{reason}\n" for p, reason in missing).encode("utf-8")
                    missing_name_bytes = missing_name.encode("utf-8")
                    missing_entry_bytes = ZIP_ENTRY_OVERHEAD + 2 * len(missing_name_bytes) + len(missing_bytes)
                    if total_zip_bytes + missing_entry_bytes > max_bytes:
                        raise FileError(413, f"고른 파일의 전체 크기가 최대 한도({limit_label})를 넘습니다")
                    total_zip_bytes += missing_entry_bytes
                    dostime, dosdate = _dos_datetime(time.time())
                    entries.append(ZipEntry(
                        arcname=missing_name,
                        name_bytes=missing_name_bytes,
                        size=len(missing_bytes),
                        dostime=dostime,
                        dosdate=dosdate,
                        inline_data=missing_bytes,
                    ))

                total_bytes = zip_total_bytes((len(e.name_bytes), e.size) for e in entries)
                return ZipPlan(
                    folder_name=folder_name,
                    entries=entries,
                    total_bytes=total_bytes,
                    file_count=file_count,
                    missing_count=len(missing),
                    file_manager=self,
                )
            except BaseException:
                for entry in entries:
                    if entry.fd is not None:
                        try:
                            os.close(entry.fd)
                        except OSError:
                            pass
                        entry.fd = None
                raise
        finally:
            for t in targets:
                t.close()

    def reopen_zip_entry(self, root: Root, rel_parts: tuple[str, ...]) -> int | None:
        if not rel_parts:
            return None
        try:
            parent_fd = self._walk(root, list(rel_parts[:-1]))
        except FileError:
            return None
        try:
            fd = os.open(rel_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent_fd)
        except OSError:
            return None
        finally:
            os.close(parent_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                return None
            os.set_blocking(fd, True)
            return fd
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return None

    # ---- 변경 ----
    def mkdir_at(self, fd: int, name: str, locked: Locked) -> None:
        self._check_name(fd, name, locked)
        os.mkdir(name, 0o755, dir_fd=fd)

    def rename_at(self, t: Target, fd: int, name: str, locked: Locked, *, replace: bool = False) -> None:
        """호출자가 연 두 자리의 잠금과 폴더 포함 관계를 검사한다."""
        self._check_unlocked(t, locked)
        self._check_name(fd, name, locked)
        src = self._lstat(t)
        if stat.S_ISDIR(src.st_mode) and self._inside(fd, identity(src)):
            raise FileError(400, "폴더를 자기 안으로 옮길 수 없습니다")
        if replace:
            os.replace(t.name, name, src_dir_fd=t.parent_fd, dst_dir_fd=fd)
        else:
            _renameat2(t.parent_fd, t.name, fd, name)

    def mkdir(self, root_key: object, rel: object, name: object, show_hidden: bool = True) -> None:
        name = check_name(name)
        self._check_hidden(rel, show_hidden, status=403)
        with guard.change() as held, self.resolve(root_key, rel) as t:
            self._check_hidden(t.rel, show_hidden, status=403)
            fd = _open_dir(t.name, t.parent_fd) if t.name else os.dup(t.parent_fd)
            try:
                self.mkdir_at(fd, name, self._locks(held))
            except FileExistsError:
                raise FileError(409, "같은 이름이 이미 있습니다") from None
            finally:
                os.close(fd)

    def rename(self, root_key: object, rel: object, new_name: object, show_hidden: bool = True) -> str:
        new_name = check_name(new_name)
        self._check_hidden(rel, show_hidden, status=403)
        with guard.change() as held, self.resolve(root_key, rel, follow_last=False) as t:
            self._check_hidden(t.rel, show_hidden, status=403)
            if not t.name:
                raise FileError(400, "허용 루트 자체는 바꿀 수 없습니다")
            locked = self._locks(held)
            old_real = os.path.join(t.root.path, t.rel)
            try:
                self.rename_at(t, t.parent_fd, new_name, locked)
            except OSError as e:
                raise self._os_error(e) from None
            new_rel = "/".join(p for p in (t.rel.rsplit("/", 1)[0] if "/" in t.rel else "", new_name) if p)
            if self.on_change:
                self.on_change("rename", old_real, os.path.join(t.root.path, new_rel))
            return new_rel

    def move(self, root_key: object, rels: object, dest_root: object, dest_rel: object, show_hidden: bool = True) -> int:
        items = self._items(rels)
        self._check_hidden(dest_rel, show_hidden, status=403)
        for rel in items:
            self._check_hidden(rel, show_hidden, status=403, allow_trash_inner=True)
        moved = 0
        for rel in items:
            with guard.change() as held, self.resolve(dest_root, dest_rel) as d:
                self._check_hidden(d.rel, show_hidden, status=403)
                dest_fd = _open_dir(d.name, d.parent_fd) if d.name else os.dup(d.parent_fd)
                dest_real = os.path.join(d.root.path, d.rel) if d.rel else d.root.path
                try:
                    with self.resolve(root_key, rel, follow_last=False) as t:
                        self._check_hidden(t.rel, show_hidden, status=403, allow_trash_inner=True)
                        if not t.name:
                            raise FileError(400, "허용 루트 자체는 옮길 수 없습니다")
                        locked = self._locks(held)
                        old_real = os.path.join(t.root.path, t.rel)
                        try:
                            self.rename_at(t, dest_fd, t.name, locked)
                        except OSError as e:
                            raise self._os_error(e) from None
                        if self.on_change:
                            self.on_change("move", old_real, os.path.join(dest_real, t.name))
                        moved += 1
                finally:
                    os.close(dest_fd)
        return moved

    @staticmethod
    def _inside(dir_fd: int, ident: tuple[int, int]) -> bool:
        """dir_fd가 ident 폴더 자신이거나 그 아래인가."""
        fd = os.dup(dir_fd)
        try:
            for _ in range(4096):
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) == ident:
                    return True
                parent = os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
                pst = os.fstat(parent)
                os.close(fd)
                fd = parent
                if (pst.st_dev, pst.st_ino) == (st.st_dev, st.st_ino):
                    return False
            return False
        finally:
            os.close(fd)

    def delete(self, root_key: object, rels: object, mode: object, trash_enabled: bool, show_hidden: bool = True) -> int:
        """화면이 알려 준 방식(mode)과 설정이 다르면 아무것도 하지 않는다."""
        expected = "trash" if trash_enabled else "permanent"
        if mode != expected:
            raise FileError(409, "삭제 방식이 바뀌었습니다. 화면을 새로 고친 뒤 다시 확인하십시오")
        items = self._items(rels)
        for rel in items:
            self._check_hidden(rel, show_hidden, status=403, allow_trash_inner=True)
        done = 0
        for rel in items:
            pending = None
            with guard.change() as held, self.resolve(root_key, rel, follow_last=False) as t:
                self._check_hidden(t.rel, show_hidden, status=403, allow_trash_inner=True)
                if not t.name:
                    raise FileError(400, "허용 루트 자체는 지울 수 없습니다")
                old_real = os.path.join(t.root.path, t.rel)
                pending = self.delete_at(t, self._locks(held), trash_enabled)
                if self.on_change:
                    self.on_change("delete", old_real, None)
                done += 1
            if pending:
                self._purge(t.root, pending)
        return done

    def delete_at(self, t: Target, locked: Locked, trash: bool,
                  before: Callable[[str], None] | None = None) -> str | None:
        if t.rel.split("/")[0] == TRASH_DIR and trash:
            raise FileError(400, "휴지통 안의 항목은 휴지통으로 옮길 수 없습니다")
        self._check_unlocked(t, locked)
        st = self._lstat(t)
        if trash:
            self._to_trash(t, locked, before)
        elif stat.S_ISDIR(st.st_mode):
            return self._stage_delete(t, st, before)
        elif stat.S_ISREG(st.st_mode) and st.st_dev == t.root.dev:
            # 파일은 placed 전 중단을 종전처럼 판정 불가로 둔다. 대기 이름은 복구 근거로 쓰지 않는다.
            return self._stage_delete(t, st)
        else:
            os.unlink(t.name, dir_fd=t.parent_fd)
        return None

    def _stage_delete(self, t: Target, st: os.stat_result,
                      before: Callable[[str], None] | None = None) -> str | None:
        """같은 장치 번호라도 마운트가 다르면 이름을 옮길 수 없다."""
        if st.st_dev != t.root.dev:
            raise FileError(400, "다른 파일 시스템의 폴더는 지울 수 없습니다")
        name = f"{secrets.randbits(128):039d}"
        root_fd = self._walk(t.root, [])
        try:
            try:
                os.mkdir(PENDING_DIR, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            fd = _open_dir(PENDING_DIR, root_fd)
            try:
                if os.fstat(fd).st_dev != st.st_dev:
                    raise FileError(400, "삭제 대기 폴더의 장치가 다릅니다")
                if before:
                    before(f"{PENDING_DIR}/{name}")
                _renameat2(t.parent_fd, t.name, fd, name)
                return name
            finally:
                os.close(fd)
        except OSError as exc:
            if exc.errno == errno.EXDEV and stat.S_ISREG(st.st_mode):
                os.unlink(t.name, dir_fd=t.parent_fd)
                return None
            if exc.errno == errno.EBUSY:
                raise FileError(409, "마운트 지점이거나 사용 중인 폴더는 지울 수 없습니다") from None
            raise self._os_error(exc) from None
        finally:
            os.close(root_fd)

    def _purge(self, root: Root, name: str | None = None, *, stop: threading.Event | None = None) -> None:
        """잠금 밖에서만 호출한다. 기동 때는 직접 만든 번호 형식만 처리한다."""
        try:
            fd = self._walk(root, [PENDING_DIR])
        except FileError as exc:
            if exc.status != 404 or name:
                log.warning("삭제 대기 폴더를 열 수 없습니다")
            return
        try:
            if os.fstat(fd).st_dev != root.dev:
                log.warning("삭제 대기 폴더의 장치가 다릅니다")
                return
            for item in [name] if name else os.listdir(fd):
                if stop is not None and stop.is_set():
                    return
                if len(item) != 39 or not item.isascii() or not item.isdigit():
                    continue
                try:
                    st = os.stat(item, dir_fd=fd, follow_symlinks=False)
                    if st.st_dev != root.dev:
                        log.warning("삭제 대기 항목의 장치가 다릅니다")
                    elif stat.S_ISREG(st.st_mode):
                        os.unlink(item, dir_fd=fd)
                    elif stat.S_ISDIR(st.st_mode):
                        shutil.rmtree(item, dir_fd=fd)
                    else:
                        log.warning("삭제 대기 항목의 형식이 다릅니다")
                except OSError:
                    log.warning("삭제 대기 항목이 남았습니다. 다음 기동 때 다시 지웁니다")
        except OSError:
            log.warning("삭제 대기 목록을 읽을 수 없습니다")
        finally:
            os.close(fd)

    def cleanup_pending(self, stop: threading.Event | None = None) -> None:
        try:
            for root in self.roots():
                if stop is not None and stop.is_set():
                    return
                self._purge(root, stop=stop)
        except Exception:
            log.warning("삭제 대기 폴더를 확인하지 못했습니다")

    def _to_trash(self, t: Target, locked: Locked, before: Callable[[str], None] | None = None) -> None:
        """휴지통은 그 항목이 든 허용 루트 아래 `.trash`다. 같은 이름이 있으면 시각을 붙인다."""
        root_fd = self._walk(t.root, [])
        try:
            try:
                os.mkdir(TRASH_DIR, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            trash_fd = _open_dir(TRASH_DIR, root_fd)
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                for n in range(1000):
                    candidate = t.name if n == 0 else f"{t.name}.{stamp}" + (f"-{n}" if n > 1 else "")
                    self._check_name(trash_fd, candidate, locked)
                    if before:
                        before(f"{TRASH_DIR}/{candidate}")
                    try:
                        _renameat2(t.parent_fd, t.name, trash_fd, candidate)
                        return
                    except FileExistsError:
                        continue
                    except OSError as e:
                        if e.errno == errno.EEXIST:
                            continue
                        raise self._os_error(e) from None
                raise FileError(409, "휴지통에 같은 이름이 너무 많습니다")
            finally:
                os.close(trash_fd)
        finally:
            os.close(root_fd)

    @staticmethod
    def _items(rels: object) -> list[str]:
        if not isinstance(rels, list) or not 1 <= len(rels) <= MAX_ITEMS or not all(isinstance(r, str) for r in rels):
            raise FileError(400, f"항목은 1~{MAX_ITEMS}개입니다")
        return rels

    @staticmethod
    def _os_error(e: OSError) -> FileError:
        if e.errno == errno.EEXIST or e.errno == errno.ENOTEMPTY:
            return FileError(409, "같은 이름이 이미 있습니다")
        if e.errno == errno.ENOENT:
            return FileError(404, "항목이 없습니다")
        if e.errno == errno.EXDEV:
            return FileError(400, "다른 파일 시스템으로는 옮길 수 없습니다")
        if e.errno == errno.EINVAL:
            return FileError(400, "폴더를 자기 안으로 옮길 수 없습니다")
        if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return FileError(403, "권한이 없습니다")
        return FileError(500, "파일 작업에 실패했습니다")


def iter_fd(fd: int, chunk: int = 1 << 20, close: Callable[[], None] | None = None) -> Iterator[bytes]:
    """내려받기 응답용. 연 fd에서 읽고 끝나면 닫는다. 다른 곳도 닫는 fd는 한 번만 닫는 `close`를 준다."""
    try:
        while True:
            data = os.read(fd, chunk)
            if not data:
                return
            yield data
    finally:
        if close is None:
            os.close(fd)
        else:
            close()


def _dos_datetime(mtime: float) -> tuple[int, int]:
    tm = time.localtime(mtime)
    if tm.tm_year < 1980:
        return 0, (1 << 5) | 1
    if tm.tm_year > 2107:
        return (23 << 11) | (59 << 5) | 29, ((2107 - 1980) << 9) | (12 << 5) | 31
    dostime = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
    dosdate = ((tm.tm_year - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
    return dostime, dosdate


def _zip_text(text: str) -> str:
    """디스크 이름의 surrogateescape 바이트를 UTF-8 대체 문자(U+FFFD)로 바꾼다. 정상 문자열은 그대로다."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return os.fsencode(text).decode("utf-8", "replace")


def _unique_arcname(arcname: str, seen: set[str]) -> str:
    """대체 뒤 겹치는 ZIP 안 이름은 확장자 앞에 ` (2)`처럼 번호를 붙인다."""
    if arcname not in seen:
        return arcname
    parent, sep, base = arcname.rpartition("/")
    stem, ext = os.path.splitext(base)
    n = 2
    while True:
        candidate = f"{parent}{sep}{stem} ({n}){ext}"
        if candidate not in seen:
            return candidate
        n += 1


def _safe_zip_label(name: str) -> str:
    name = _zip_text(name)
    cleaned = "".join("_" if (c in '/\\:*?"<>|' or ord(c) < 32 or ord(c) == 127) else c for c in name).strip(" .")
    return cleaned or "files"


def zip_total_bytes(items: Iterable[tuple[int, int]]) -> int:
    """UTF-8 경로 길이와 파일 크기 목록으로 무압축 ZIP64 전체 바이트 길이를 정확히 센다."""
    return ZIP_FOOTER_BYTES + sum(ZIP_ENTRY_OVERHEAD + 2 * name_len + size for name_len, size in items)


@dataclass
class ZipEntry:
    arcname: str
    name_bytes: bytes
    size: int
    dostime: int
    dosdate: int
    root: Root | None = None
    rel_parts: tuple[str, ...] = ()
    fd: int | None = None
    inline_data: bytes | None = None


@dataclass
class ZipPlan:
    folder_name: str
    entries: list[ZipEntry]
    total_bytes: int
    file_count: int
    missing_count: int
    file_manager: FileManager
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for entry in self.entries:
            if entry.fd is not None:
                try:
                    os.close(entry.fd)
                except OSError:
                    pass
                entry.fd = None


class ZipStreamer:
    """무압축(STORE) ZIP64 스트림을 1 MiB 조각으로 만든다. Content-Length와 실제 길이를 반드시 맞춘다."""

    def __init__(self, plan: ZipPlan, chunk_size: int = 1 << 20):
        self.plan = plan
        self.chunk_size = chunk_size
        self.sent_bytes = 0
        self._lock = threading.Lock()
        self._closed = False
        self._phase = "entries"
        self._idx = 0
        self._entry_started = False
        self._header_offset = 0
        self._offset = 0
        self._remaining = 0
        self._crc = 0
        self._cur_fd: int | None = None
        self._inline_pos = 0
        self._cd_records: list[bytes] = []
        self._zero_buf: bytes | None = None

    def next_chunk(self) -> bytes | None:
        with self._lock:
            if self._closed or self._phase == "done":
                return None
            out = self._step()
            if out is not None:
                self.sent_bytes += len(out)
            return out

    def _step(self) -> bytes | None:
        if self._phase == "cd":
            parts = self._cd_records
            self._cd_records = []
            cd_offset = self._offset
            cd_size = sum(len(r) for r in parts)
            eocd64_offset = cd_offset + cd_size
            count = len(self.plan.entries)
            eocd64 = struct.pack(
                "<4sQ2H2L4Q",
                b"PK\x06\x06",
                44,
                _ZIP_VERSION,
                _ZIP_VERSION,
                0,
                0,
                count,
                count,
                cd_size,
                cd_offset,
            )
            loc64 = struct.pack("<4sLQL", b"PK\x06\x07", 0, eocd64_offset, 1)
            eocd = struct.pack(
                "<4s4H2LH",
                b"PK\x05\x06",
                0,
                0,
                min(count, 0xFFFF),
                min(count, 0xFFFF),
                min(cd_size, _ZIP64_LIMIT),
                min(cd_offset, _ZIP64_LIMIT),
                0,
            )
            parts.extend((eocd64, loc64, eocd))
            tail = b"".join(parts)
            self._offset += len(tail)
            self._phase = "done"
            self.plan.close()
            return tail

        entry = self.plan.entries[self._idx]
        if not self._entry_started:
            self._header_offset = self._offset
            lfh = struct.pack(
                "<4s2B4H3L2H",
                b"PK\x03\x04",
                _ZIP_VERSION,
                0,
                _ZIP_FLAGS,
                0,
                entry.dostime,
                entry.dosdate,
                0,
                _ZIP64_LIMIT,
                _ZIP64_LIMIT,
                len(entry.name_bytes),
                20,
            )
            extra_lfh = struct.pack("<HHQQ", 0x0001, 16, 0, 0)
            head = lfh + entry.name_bytes + extra_lfh
            self._offset += len(head)
            self._crc = 0
            self._remaining = entry.size
            self._inline_pos = 0
            if entry.inline_data is None:
                fd = entry.fd
                entry.fd = None
                if fd is None and entry.root is not None:
                    fd = self.plan.file_manager.reopen_zip_entry(entry.root, entry.rel_parts)
                self._cur_fd = fd
            self._entry_started = True
            return head

        if self._remaining > 0:
            if entry.inline_data is not None:
                end = min(len(entry.inline_data), self._inline_pos + min(self.chunk_size, self._remaining))
                buf = entry.inline_data[self._inline_pos:end]
                self._inline_pos = end
                if buf:
                    self._crc = zlib.crc32(buf, self._crc)
                    self._remaining -= len(buf)
                    self._offset += len(buf)
                    return buf
            elif self._cur_fd is not None:
                try:
                    buf = os.read(self._cur_fd, min(self.chunk_size, self._remaining))
                except OSError:
                    buf = b""
                if buf:
                    self._crc = zlib.crc32(buf, self._crc)
                    self._remaining -= len(buf)
                    self._offset += len(buf)
                    return buf
                self._close_cur_fd()

            # 전송 중 파일이 줄거나 읽을 수 없게 되어도 미리 계산한 길이를 0으로 채워 맞춘다
            n = min(self.chunk_size, self._remaining)
            if n == self.chunk_size:
                if self._zero_buf is None:
                    self._zero_buf = b"\x00" * self.chunk_size
                pad = self._zero_buf
            else:
                pad = b"\x00" * n
            self._crc = zlib.crc32(pad, self._crc)
            self._remaining -= n
            self._offset += n
            return pad

        self._close_cur_fd()
        crc = self._crc & 0xFFFFFFFF
        dd = struct.pack("<LLQQ", _ZIP_DD_SIG, crc, entry.size, entry.size)
        self._offset += len(dd)
        cdh = struct.pack(
            "<4s4B4H3L5H2L",
            b"PK\x01\x02",
            _ZIP_VERSION,
            3,
            _ZIP_VERSION,
            0,
            _ZIP_FLAGS,
            0,
            entry.dostime,
            entry.dosdate,
            crc,
            _ZIP64_LIMIT,
            _ZIP64_LIMIT,
            len(entry.name_bytes),
            28,
            0,
            0,
            0,
            0o100644 << 16,
            _ZIP64_LIMIT,
        )
        extra_cdh = struct.pack("<HHQQQ", 0x0001, 24, entry.size, entry.size, self._header_offset)
        self._cd_records.append(cdh + entry.name_bytes + extra_cdh)
        self._idx += 1
        self._entry_started = False
        if self._idx >= len(self.plan.entries):
            self._phase = "cd"
        return dd

    def _close_cur_fd(self) -> None:
        if self._cur_fd is not None:
            try:
                os.close(self._cur_fd)
            except OSError:
                pass
            self._cur_fd = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._close_cur_fd()
            self.plan.close()
