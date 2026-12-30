"""공유 폴더(/watchq)와 주고받기. 모든 접근은 규약 모듈의 폴더 fd 함수와 읽기·쓰기 함수로만 한다.
하위 폴더는 open_dir로 열고 일이 끝나면 닫는다. 경로 문자열로 하위 폴더에 들어가지 않는다. 동기 코드다(서비스가 잠금 안에서 부른다)."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from typing import Any, Iterator

from ssalmuk_worker import protocol as P

ROOT_TMP = re.compile(r"\.(config\.json|busy\.json|cookie\.inbox|followings\.json)\.[0-9a-f]{16}\.tmp\Z")
CMD_TMP = re.compile(r"\.[0-9a-f]{32}\.json\.[0-9a-f]{16}\.tmp\Z")
PNG_HEAD = b"\x89PNG\r\n\x1a\n"


class QueueLink:
    def __init__(self, path: str) -> None:
        self.path = path
        self.root: int | None = None

    # ---- 루트 ----
    def open(self) -> bool:
        if self.root is not None:
            return True
        try:
            self.root = P.open_root(self.path)
        except P.ProtocolError:
            self.root = None
        return self.root is not None

    def close(self) -> None:
        if self.root is not None:
            try:
                os.close(self.root)
            except OSError:
                pass
            self.root = None

    def alive(self) -> bool:
        """열어 둔 루트 fd가 아직 같은 폴더를 가리키는가(폴더가 바뀌었으면 다시 연다)."""
        if self.root is None:
            return False
        try:
            a, b = os.fstat(self.root), os.stat(self.path, follow_symlinks=False)
        except OSError:
            return False
        return (a.st_ino, a.st_dev) == (b.st_ino, b.st_dev)

    @contextmanager
    def sub(self, name: str) -> Iterator[int]:
        fd = P.open_dir(self.root, name)
        try:
            yield fd
        finally:
            os.close(fd)

    # ---- 읽기 ----
    def read_hello(self) -> dict | None:
        d = P.read_json(self.root, P.HELLO, P.HELLO_MAX)
        return None if d is None else P.check_hello(d)

    def read_status(self) -> dict | None:
        d = P.read_json(self.root, P.STATUS, P.STATUS_MAX)
        return None if d is None else P.check_status(d)

    def read_queue_config(self) -> dict | None:
        """큐의 config.json(검사 통과한 정본) 또는 None(없음·틀림)."""
        try:
            d = P.read_json(self.root, P.CONFIG, P.CONFIG_MAX)
            return None if d is None else P.check_config(d)
        except P.ProtocolError:
            return None

    def config_stat(self) -> os.stat_result | None:
        return P.lstat(self.root, P.CONFIG)

    # ---- 쓰기 ----
    def write_config(self, doc: dict) -> None:
        P.check_config({"version": P.VERSION, **doc})
        P.write_json(self.root, P.CONFIG, doc, P.CONFIG_MAX)

    def write_busy(self, doc: dict) -> None:
        P.write_json(self.root, P.BUSY, doc, P.BUSY_MAX)

    def write_cmd(self, cid: str, doc: dict) -> None:
        with self.sub(P.CMD) as fd:
            P.write_json(fd, f"{cid}.json", doc, P.CMD_MAX)

    def cookie_present(self) -> bool:
        return P.lstat(self.root, P.COOKIE_INBOX) is not None

    def cookie_mtime(self) -> float | None:
        st = P.lstat(self.root, P.COOKIE_INBOX)
        return None if st is None else st.st_mtime

    def write_followings(self, body: bytes) -> None:
        """규약 판 2 followings.json(본문은 P.fit_followings가 만든다)."""
        P.check_followings(P.parse_json(body))
        P.write_bytes(self.root, P.FOLLOWINGS, body, P.FOLLOWINGS_MAX)

    def followings_bytes(self) -> bytes | None:
        try:
            return P.read_bytes(self.root, P.FOLLOWINGS, P.FOLLOWINGS_MAX)
        except P.ProtocolError:
            return None

    def write_cookie(self, doc: dict) -> None:
        P.write_json(self.root, P.COOKIE_INBOX, doc, P.COOKIE_INBOX_MAX)

    def remove_cookie(self, ignore: P.IgnoreList) -> str:
        if P.regular_file(self.root, P.COOKIE_INBOX) is not None:
            try:
                os.unlink(P.COOKIE_INBOX, dir_fd=self.root)
                return "removed"
            except FileNotFoundError:
                return "gone"
        return P.remove_entry(self.root, P.COOKIE_INBOX, ignore)

    # ---- 시작 정리: 자기 임시 파일 ----
    def cleanup_tmp(self) -> int:
        n = self._unlink_matching(self.root, ROOT_TMP)
        try:
            with self.sub(P.CMD) as fd:
                n += self._unlink_matching(fd, CMD_TMP)
        except P.ProtocolError:
            pass
        return n

    @staticmethod
    def _unlink_matching(fd: int, pattern: re.Pattern) -> int:
        n = 0
        for name in os.listdir(fd):
            if pattern.fullmatch(name) and P.regular_file(fd, name) is not None:
                try:
                    os.unlink(name, dir_fd=fd)
                    n += 1
                except FileNotFoundError:
                    pass
        return n

    # ---- 받기 ----
    @staticmethod
    def list_lane(fd: int, pattern: re.Pattern, cap: int) -> tuple[list[str], int]:
        return P.list_names(fd, pattern, cap)

    @staticmethod
    def remove(fd: int, name: str, ignore: P.IgnoreList) -> str:
        """완성 파일을 지운다(일반 파일·링크 수 1일 때 이름만). 그 밖은 remove_entry 규칙."""
        if P.regular_file(fd, name) is not None:
            try:
                os.unlink(name, dir_fd=fd)
                return "removed"
            except FileNotFoundError:
                return "gone"
        return P.remove_entry(fd, name, ignore)

    @staticmethod
    def entry_key(fd: int, name: str) -> tuple[int, int] | None:
        st = P.lstat(fd, name)
        return None if st is None else (st.st_ino, st.st_mtime_ns)

    @staticmethod
    def is_dir(fd: int, name: str) -> bool:
        st = P.lstat(fd, name)
        return st is not None and stat.S_ISDIR(st.st_mode)


# ---- 요청마다 따로 여는 읽기(잠금 없이. 루트를 새로 연다) ----
def read_channels(path: str) -> dict | None:
    fd = P.open_root(path)
    try:
        return P.read_json(fd, P.CHANNELS, P.CHANNELS_MAX)
    finally:
        os.close(fd)


def read_shot(path: str) -> bytes | None:
    """shot.png. 2 MiB 이하이고 PNG 머리로 시작할 때만. 없거나 틀리면 None."""
    fd = P.open_root(path)
    try:
        body = P.read_bytes(fd, P.SHOT, P.SHOT_MAX)
    except P.ProtocolError:
        return None
    finally:
        os.close(fd)
    return body if body is not None and body.startswith(PNG_HEAD) else None


def older_records(raw: bytes, events: bool) -> int:
    """판 오류 파일이 모두 지금보다 낮은 판(규약 판 올림 전 작업기)이면 그런 기록 수, 아니면 0.
    판을 읽을 수 없거나 지금보다 높은 판이 하나라도 있으면 0(보류 대상)."""
    key = "v" if events else "version"
    parts = [x for x in raw.split(b"\n") if x.strip()] if events else [raw]
    old = 0
    for part in parts:
        try:
            d = json.loads(part.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
            continue  # 깨진 줄은 판 판정에 쓰지 않는다(틀린 줄로 센다)
        v = d.get(key) if isinstance(d, dict) else None
        if type(v) is int and v == P.VERSION:
            continue
        if type(v) is not int or v > P.VERSION:
            return 0
        old += 1
    return old


def parse_lines(raw: bytes, boot: str) -> tuple[list[dict[str, Any]], int, bool]:
    """사건 파일 → (정상 줄, 틀린 줄 수, 판 오류 줄이 있음)."""
    good, bad, version = [], 0, False
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            good.append(P.check_event_line(line + b"\n", boot))
        except P.ProtocolError as e:
            if str(e) == "version":
                version = True
            else:
                bad += 1
    return good, bad, version
