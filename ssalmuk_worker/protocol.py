"""시청 작업기와 녹화기 확장이 주고받는 /watchq 폴더 규약, 판 2. 표준 라이브러리만 쓴다. 양쪽이 같은 모듈을 쓴다.

/watchq/
  hello.json                작업기 → 확장. 판, boot, 받는 명령·사건·기능(features) 종류
  status.json               작업기 → 확장. 심장박동(seq)과 시청 상태
  channels.json             작업기 → 확장. 팔로우 목록과 수집 그룹
  shot.png                  작업기 → 확장. 화면(read_bytes로만 읽는다)
  events/<boot>-<n>.jsonl   작업기 → 확장. 사건 줄(확장이 읽고 지운다)
  balances/<boot>-<seq>.json  작업기 → 확장. 잔액 기록(확장이 지운다)
  daily/<boot>-<seq>.json   작업기 → 확장. 일일 요약(확장이 지운다)
  cmd-done/<id>.json        작업기 → 확장. 명령 결과(확장이 지운다. 1시간 지난 것은 작업기가 지운다)
  config.json               확장 → 작업기. 설정(엄격 검사, 모르는 키 거절)
  busy.json                 확장 → 작업기. 확장 심장박동(seq), 녹화 중 채널, 쉬기(user_hold), 선택 live 힌트
  cmd/<id>.json             확장 → 작업기. 명령(작업기가 처리 뒤 지운다)
  cookie.inbox              확장 → 작업기. 쿠키 원문(작업기가 읽자마자 지운다). 판 2부터 녹화기 로그인을 확장이 자동으로 넘긴다
  followings.json           확장 → 작업기. 녹화기가 받은 팔로잉 씨앗과 빼는 채널(판 2)
  .worker.lock              작업기 잠금

양쪽 모두 상대 파일을 믿지 않는다. 폴더는 open_dir로 연 fd 기준으로만 다루고(하위 폴더가 링크여도 따라가지 않는다),
파일은 O_NOFOLLOW·일반 파일·링크 수 1·크기 한도를 본 뒤 한도+1 바이트까지만 읽는다. 판·형·범위가 틀리면 ProtocolError.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

VERSION = 2  # 판 2: followings.json 더함, config.channels는 녹화 채널에서 만든다
KST = timezone(timedelta(hours=9))

# ---- 이름 ----
HELLO = "hello.json"
STATUS = "status.json"
CHANNELS = "channels.json"
SHOT = "shot.png"
CONFIG = "config.json"
BUSY = "busy.json"
COOKIE_INBOX = "cookie.inbox"
FOLLOWINGS = "followings.json"
LOCK = ".worker.lock"
EVENTS, BALANCES, DAILY, CMD, CMD_DONE = "events", "balances", "daily", "cmd", "cmd-done"
WORKER_DIRS = (EVENTS, BALANCES, DAILY, CMD, CMD_DONE)
ACCOUNT = "main"

# ---- 한도(바이트) ----
KiB, MiB = 1024, 1024 * 1024
HELLO_MAX = 8 * KiB
STATUS_MAX = 64 * KiB
CHANNELS_MAX = 512 * KiB
SHOT_MAX = 2 * MiB
EVENT_FILE_MAX = 256 * KiB
EVENT_LINE_MAX = 4096          # 줄바꿈 포함 UTF-8 바이트
EVENT_FILE_LINES = 64          # 64 × 4096 = 256 KiB
BALANCES_MAX = 256 * KiB
DAILY_MAX = 128 * KiB
CMD_DONE_MAX = 4 * KiB
CONFIG_MAX = 64 * KiB
BUSY_MAX = 8 * KiB
CMD_MAX = 4 * KiB
COOKIE_INBOX_MAX = 256 * KiB
FOLLOWINGS_MAX = 64 * KiB
FOLLOW_LIST_MAX = 505          # 팔로잉 목록 한 쪽(치지직 응답 크기와 같다)
EXCLUDE_MAX = 200              # 빼는 채널 수 상한
FOLLOW_NAME_MAX = 80
MAX_DEPTH = 8

# ---- 폴더별 상한(파일 수) ----
EVENTS_FILES_MAX = 500
EVENTS_BYTES_MAX = 32 * MiB
BALANCES_FILES_MAX = 500
DAILY_FILES_MAX = 60
CMD_DONE_FILES_MAX = 64
CMD_BATCH = 16
LIST_MAX = 4096                # 폴더 하나에서 이름을 보는 상한(넘는 것은 세기만 한다)

# ---- 시각 ----
HOLD_MAX_SEC = 4 * 3600 + 300  # 쉬기 상한: 4시간 + 여유 5분
COOKIE_MAX_AGE = 600
CMD_MAX_AGE = 600
FUTURE_SKEW = 60
CMD_DONE_KEEP = 3600

# ---- 정규식 ----
HEX16 = re.compile(r"[0-9a-f]{16}\Z")
HEX32 = re.compile(r"[0-9a-f]{32}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
EVENT_NAME = re.compile(r"([0-9a-f]{16})-(\d{10})\.jsonl\Z")
SEQ_NAME = re.compile(r"([0-9a-f]{16})-(\d{10})\.json\Z")      # balances/, daily/
CMD_NAME = re.compile(r"([0-9a-f]{32})\.json\Z")                 # cmd/, cmd-done/
HOURS = re.compile(r"([01]\d|2[0-4]):([0-5]\d)-([01]\d|2[0-4]):([0-5]\d)\Z")
DAILY_AT = re.compile(r"([01]\d|2[0-3]):([0-5]\d)\Z")
_CTRL = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
_CTRL_KEEP_NL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff]")

# ---- 값 목록 ----
PREEMPTS = ("after_claim", "immediate", "never")
# 고정 채널이 켜졌을 때 옮기는 방식(시청 핵심 0.6.1). 없으면 immediate(그 전 동작). 판을 올리지 않으려고 생략할 수 있는 키로 둔다
PIN_SWITCHES = ("immediate", "instant", "preempt")
QUALITIES = ("lowest", "144p-rewrite")
POLICIES = ("watch",)
PHASES = ("waiting_config", "running", "stopping", "error")
COMMANDS = ("reload", "restart", "shot", "view", "cookie_clear", "test")
FEATURES = ("live_hint",)
LIVE_HINT_MAX = 32
LIVE_HINT_MAX_AGE = 150
DEV_ONLY = ("test",)
TEST_KINDS = ("pause", "stuck", "kill", "logout", "mark", "balances", "no_accrual", "offline")
CMD_CODES = ("done", "not_watching", "unknown", "dev_only", "expired", "invalid", "busy", "timeout", "error")
COOKIE_RESULTS = ("ok", "expired", "too_large", "not_regular", "unparsable", "missing_names", "save_failed")
HOLD_ERRORS = ("type", "past", "range", "reason")

# 알림 종류. 모르는 kind는 other로 바꿔 낸다(잃지 않는다). test는 개발판만
NOTIFY_KINDS = ("login", "recover_failed", "hour", "hour_expired", "hour_vanished", "selector_broken", "accrual",
                "accrual_ok", "hour_elsewhere", "test", "other")
# 선택 알림(기본 끔): 시청 핵심이 조건 없이 보내는 것까지 다리가 kind별로 거른다. 켜는 설정 키 → kind
OPTIONAL_NOTIFY = {
    "notify_accrual": ("accrual", "accrual_ok"),           # 적립 정지·재개(시청 핵심은 조건 없이 보낸다)
    "notify_hourly": ("hour",),                            # 1시간 보상 수령
    "notify_hour_lost": ("hour_expired", "hour_vanished"),  # 보상 만료·사라짐(시청 핵심은 조건 없이 보낸다)
    "notify_hour_elsewhere": ("hour_elsewhere",),          # "다른 기기에서 받으세요"
}
NOTIFY_FLAG = {kind: key for key, kinds in OPTIONAL_NOTIFY.items() for kind in kinds}

# 규약 사건 종류 → 줄이기 2단계에서 남길 d 키
EVENT_KEEP: dict[str, tuple[str, ...]] = {
    "watch": ("claim_amount", "during"), "hour": ("claim_amount", "during"), "claim": ("claim_amount", "during"),
    "hour_external": ("claim_amount", "during"),
    "hour_seen": ("claim_amount", "minutes_since_anchor"),
    "hour_external_seen": ("gained", "during"),
    "hour_left_unclaimed": ("reason", "claim_amount", "clicked"),
    "hour_expired": ("claim_amount", "ours", "inherited", "held_sec", "seen_min"),
    "hour_vanished": ("claim_amount", "ours", "inherited", "held_sec", "seen_min"),
    "hour_not_here": ("claim_amount", "inherited", "accrual"),
    "selector_broken": ("fixture",),
    "accrual_suspect": ("eligible_min", "minutes", "foreign"),
    "accrual_stalled": ("eligible_min", "minutes", "foreign"),
    "accrual_recovered": ("minutes", "notified"), "accrual_unknown": ("minutes", "notified"),
    "inactive": ("source", "status", "during", "simulated"), "removed": ("source", "status", "during", "simulated"),
    "offline": ("source", "status", "during", "simulated"),
    "switch": ("frm", "reason", "hour_anchor"),
    "pin": ("cleared",),
    "power_active": ("active",),
    "session_start": ("mode", "quality"),
    "session_end": ("session", "started_at", "reason", "gained"),
    "state": ("state", "prev", "detail"),
    "maintenance": ("reason", "mem_before", "mem_after"), "maintenance_done": ("reason", "mem_before", "mem_after"),
    "recover": ("took_sec",), "recover_failed": ("took_sec",),
    "error": ("error",),
    "login_required": ("reason",),
    "ad": (),
    "manual": ("action",),
    "notify": ("kind", "text", "ch"),
    "daily": ("day", "file", "total"),
    "worker": ("what", "rev", "code", "name", "until", "why"),
    "cookie": ("result",),
    "test": ("kind", "label"), "mark": ("label",),   # 개발판만 내보낸다
}
EVENT_TYPES = tuple(EVENT_KEEP)
D_KEYS_MAX = 24
D_KEY_MAX = 32
D_STR_MAX = 300
NOTIFY_TEXT_MAX = 900


class ProtocolError(ValueError):
    """상대 파일이 규약에 맞지 않는다. 문장에는 값이 아니라 사유 코드만 넣는다."""


# ---- 폴더 ----
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _check_dir_fd(fd: int, name: str) -> int:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        os.close(fd)
        raise ProtocolError(f"dir_not_safe:{name}")
    return fd


def open_root(path: str | os.PathLike) -> int:
    """큐 루트를 연다. 루트 자체가 링크이거나 폴더가 아니거나 내 소유가 아니면 ProtocolError."""
    try:
        fd = os.open(path, _DIR_FLAGS)
    except OSError:
        raise ProtocolError("dir_not_safe:.") from None
    return _check_dir_fd(fd, ".")


def open_dir(root_fd: int, name: str) -> int:
    """하위 폴더를 root_fd 기준으로 연다(O_NOFOLLOW). 링크·폴더 아님·소유 다름이면 ProtocolError(dir_not_safe:<이름>).
    목록·열기·지우기·rename은 모두 돌려준 fd 기준으로 한다."""
    if "/" in name or name in ("", ".", ".."):
        raise ProtocolError(f"dir_not_safe:{name}")
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
    except OSError:
        raise ProtocolError(f"dir_not_safe:{name}") from None
    return _check_dir_fd(fd, name)


def ensure_dir(root_fd: int, name: str) -> int:
    """0700으로 만들고(있으면 그대로) open_dir로 다시 연다."""
    try:
        os.mkdir(name, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    return open_dir(root_fd, name)


def list_names(dir_fd: int, pattern: re.Pattern, cap: int) -> tuple[list[str], int]:
    """정규식에 맞는 이름을 이름순으로 앞 cap개, 그리고 맞지 않는 항목 수. 맞지 않는 항목은 지우지 않는다."""
    names = os.listdir(dir_fd)
    if len(names) > LIST_MAX:
        names = sorted(names)[:LIST_MAX]
    good = sorted(n for n in names if pattern.fullmatch(n))
    return good[:cap], len(names) - len(good)


def count_names(dir_fd: int, pattern: re.Pattern) -> tuple[int, int]:
    """정규식에 맞는 일반 파일 수와 합계 크기."""
    n = size = 0
    for name in os.listdir(dir_fd):
        if pattern.fullmatch(name):
            st = lstat(dir_fd, name)
            if st is not None and stat.S_ISREG(st.st_mode):
                n += 1
                size += st.st_size
    return n, size


def lstat(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None


def regular_file(dir_fd: int, name: str) -> os.stat_result | None:
    """링크가 아니고 링크 수가 1인 일반 파일이면 stat, 아니면 None."""
    st = lstat(dir_fd, name)
    return st if st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None


class IgnoreList:
    """지울 수 없는 항목(정해진 이름 자리의 폴더)을 한 번만 알리려고 (이름, ino, mtime_ns)를 기억한다."""

    def __init__(self, keep: int = 256) -> None:
        self.seen: dict[str, tuple[int, int]] = {}
        self.keep = keep

    def first(self, name: str, st: os.stat_result) -> bool:
        key = (st.st_ino, st.st_mtime_ns)
        if self.seen.get(name) == key:
            return False
        self.seen[name] = key
        while len(self.seen) > self.keep:
            self.seen.pop(next(iter(self.seen)))
        return True


def remove_entry(dir_fd: int, name: str, ignore: IgnoreList) -> str:
    """상대가 쓴 이름 하나를 치운다. 돌려주는 값: gone(없음), removed(지움), dir_new(폴더, 처음 봄), dir_seen(폴더, 본 것).
    폴더는 지우지 않는다(재귀로 지우지 않는다). 링크·FIFO·소켓은 이름만 지운다(unlink는 대상을 따라가지 않는다)."""
    st = lstat(dir_fd, name)
    if st is None:
        return "gone"
    if stat.S_ISDIR(st.st_mode):
        return "dir_new" if ignore.first(name, st) else "dir_seen"
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return "gone"
    return "removed"


# ---- 쓰기 ----
def _dumps(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def write_bytes(dir_fd: int, name: str, body: bytes, limit: int) -> None:
    """dir_fd 기준 임시 파일(O_EXCL·O_NOFOLLOW, 0600)에 다 쓰고 fsync한 뒤 rename한다. 한도를 넘으면 쓰기 전에 거부."""
    if len(body) > limit:
        raise ProtocolError("too_large")
    tmp = f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600,
                 dir_fd=dir_fd)
    try:
        try:
            view = memoryview(body)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def write_json(dir_fd: int, name: str, data: dict, limit: int) -> None:
    """최상위에 version을 넣어 원자적으로 쓴다."""
    write_bytes(dir_fd, name, _dumps({"version": VERSION, **data}), limit)


# ---- 읽기 ----
REOPEN = 3  # 쓰는 쪽의 os.replace가 open과 fstat 사이에 끼었을 때 다시 여는 횟수


def _read_fd_checked(fd: int, limit: int, st: os.stat_result) -> bytes:
    """일반 파일·링크 수 확인 뒤 st 크기와 본문을 한도+1까지 읽는다."""
    if st.st_size > limit:
        raise ProtocolError("too_large")
    chunks, total = [], 0
    while total <= limit:
        b = os.read(fd, min(65536, limit + 1 - total))
        if not b:
            break
        chunks.append(b)
        total += len(b)
    if total > limit:
        raise ProtocolError("too_large")
    return b"".join(chunks)


def read_fd(fd: int, limit: int, st: os.stat_result | None = None) -> bytes:
    """열린 fd에서 한도+1까지만 읽는다. st를 주면 그 값으로 일반 파일·링크 수·크기를 본다."""
    st = st or os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise ProtocolError("not_regular")
    if st.st_nlink != 1:
        raise ProtocolError("not_regular")
    return _read_fd_checked(fd, limit, st)


def read_bytes(dir_fd: int, name: str, limit: int) -> bytes | None:
    """상대가 쓴 파일(바이너리 포함). 없으면 None. FIFO·링크·하드 링크·폴더·큰 파일은 멈추지 않고 ProtocolError.
    연 뒤 os.replace로 교체되어 링크 수가 0인 일반 파일은 REOPEN번까지 다시 연다(그래도 바뀌면 연 파일을 읽는다)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    for attempt in range(REOPEN):
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise ProtocolError("not_regular") from None
        try:
            st = os.fstat(fd)  # fstat은 한 번만 본다: 두 번째 fstat은 첫 번째가 놓친 교체를 볼 수 있다
            # nlink 0: 연 뒤 쓰는 쪽의 os.replace가 파일을 바꿨다. 새 파일을 다시 열어 보고,
            # 계속 바뀌면 열어 둔 파일을 읽는다(이름이 사라져 하드 링크는 될 수 없다).
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 0:
                if attempt < REOPEN - 1:
                    continue
                return _read_fd_checked(fd, limit, st)
            return read_fd(fd, limit, st=st)
        finally:
            os.close(fd)
    raise AssertionError("unreachable")


def depth(obj: Any) -> int:
    """중첩 깊이(스칼라 0, 빈 dict·list 1). 재귀 없이 잰다."""
    best, stack = 0, [(obj, 1)]
    while stack:
        cur, d = stack.pop()
        if isinstance(cur, dict):
            best = max(best, d)
            stack.extend((v, d + 1) for v in cur.values())
        elif isinstance(cur, list):
            best = max(best, d)
            stack.extend((v, d + 1) for v in cur)
    return best


def parse_json(raw: bytes) -> dict:
    """규약 JSON 객체. 깨짐·BOM·깊이 폭탄(RecursionError)·객체 아님·깊이 초과·판 다름은 ProtocolError."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        raise ProtocolError("unparsable") from None
    if not isinstance(data, dict):
        raise ProtocolError("not_object")
    if depth(data) > MAX_DEPTH:
        raise ProtocolError("too_deep")
    v = data.get("version")
    if type(v) is not int or v != VERSION:
        raise ProtocolError("version")
    return data


def read_json(dir_fd: int, name: str, limit: int) -> dict | None:
    raw = read_bytes(dir_fd, name, limit)
    return None if raw is None else parse_json(raw)


# ---- 값 ----
def text(value: Any, limit: int, newlines: bool = False) -> str:
    """제어 문자(줄바꿈은 newlines일 때만 남김)와 짝 없는 서로게이트를 빼고 자른다."""
    s = value if isinstance(value, str) else str(value if value is not None else "")
    return (_CTRL_KEEP_NL if newlines else _CTRL).sub("", s)[:limit]


def integer(value: Any, lo: int, hi: int) -> int | None:
    if type(value) is not int:
        return None
    return value if lo <= value <= hi else None


def num(value: Any, lo: float, hi: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) and lo <= v <= hi else None


def is_flag(value: Any) -> bool:
    return value is True or value is False


def iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, KST).isoformat(timespec="seconds") if epoch is not None else None


class Reject(ProtocolError):
    """검사에 걸린 필드. code는 type:<필드>, range:<필드>, unknown:<키>, missing:<필드> 꼴."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _need(d: dict, key: str) -> Any:
    if key not in d:
        raise Reject(f"missing:{key}")
    return d[key]


def _str(v: Any, key: str, limit: int) -> str:
    if not isinstance(v, str):
        raise Reject(f"type:{key}")
    if len(v) > limit:
        raise Reject(f"range:{key}")
    return v


def _int(v: Any, key: str, lo: int, hi: int) -> int:
    if type(v) is not int:
        raise Reject(f"type:{key}")
    if not lo <= v <= hi:
        raise Reject(f"range:{key}")
    return v


def _flag(v: Any, key: str) -> bool:
    if not is_flag(v):
        raise Reject(f"type:{key}")
    return v


def _hex(v: Any, key: str, pattern: re.Pattern) -> str:
    if not isinstance(v, str):
        raise Reject(f"type:{key}")
    if not pattern.fullmatch(v):
        raise Reject(f"range:{key}")
    return v


def _known(d: dict, allowed: tuple[str, ...] | set[str]) -> None:
    for k in d:
        if k not in allowed:
            raise Reject(f"unknown:{text(k, 32)}")


# ---- config.json (확장 → 작업기) ----
CONFIG_DEFAULTS: dict[str, Any] = {
    "channels": [], "include_followings": False, "preempt": "after_claim", "active_hours": "00:00-24:00",
    "quality": "lowest", "volume": 0.05, "claim_others": True, "notify_hourly": False, "notify_hour_elsewhere": False,
    "notify_accrual": False, "notify_hour_lost": False, "daily_summary": "00:05", "pin": "", "paused": False,
    "pin_switch": "immediate",
}
# 기본값이면 쓰지 않는 키(옛 작업기는 모르는 키가 든 config를 통째로 거절한다)
CONFIG_OMIT_DEFAULT = ("pin_switch",)
CONFIG_KEYS = ("version", "rev", "account", *CONFIG_DEFAULTS)
CONFIG_FLAGS = ("include_followings", "claim_others", "notify_hourly", "notify_hour_elsewhere", "notify_accrual",
                "notify_hour_lost", "paused")
MAX_CHANNELS = 20


def check_config(d: dict) -> dict:
    """엄격 검사. 모르는 키·형 오류·범위 밖이면 Reject(파일 전체 거절). 돌려주는 dict는 기본값을 채운 정본이다."""
    _known(d, CONFIG_KEYS)
    out: dict[str, Any] = {"rev": _int(_need(d, "rev"), "rev", 1, 10**12)}
    if _str(_need(d, "account"), "account", 32) != ACCOUNT:
        raise Reject("range:account")
    out["account"] = ACCOUNT
    for key, default in CONFIG_DEFAULTS.items():
        v = d.get(key, default)
        if key == "channels":
            if not isinstance(v, list):
                raise Reject("type:channels")
            if len(v) > MAX_CHANNELS:
                raise Reject("range:channels")
            chans, seen = [], set()
            for c in v:
                if not isinstance(c, dict) or set(c) - {"id", "name"} or "id" not in c:
                    raise Reject("type:channels")
                cid = _hex(c["id"], "channels", HEX32)
                name = _str(c.get("name", ""), "channels", 80)
                if cid in seen:
                    raise Reject("range:channels")
                seen.add(cid)
                chans.append({"id": cid, "name": text(name, 80)})
            out[key] = chans
        elif key in CONFIG_FLAGS:
            out[key] = _flag(v, key)
        elif key == "preempt":
            if _str(v, key, 32) not in PREEMPTS:
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "pin_switch":
            if _str(v, key, 32) not in PIN_SWITCHES:
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "quality":
            if _str(v, key, 32) not in QUALITIES:
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "active_hours":
            if not HOURS.fullmatch(_str(v, key, 11)):
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "daily_summary":
            if _str(v, key, 5) and not DAILY_AT.fullmatch(v):
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "pin":
            if _str(v, key, 32) and not HEX32.fullmatch(v):
                raise Reject(f"range:{key}")
            out[key] = v
        elif key == "volume":
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise Reject(f"type:{key}")
            if num(v, 0.0, 1.0) is None:
                raise Reject(f"range:{key}")
            out[key] = float(v)
    return out


def notify_enabled(cfg: dict | None, kind: str) -> bool:
    """선택 알림이면 그 설정 키가 켜졌을 때만 True. 설정이 없으면(설정 대기) 선택 알림은 끈다."""
    flag = NOTIFY_FLAG.get(kind)
    return flag is None or bool((cfg or {}).get(flag, False))


# ---- busy.json (확장 → 작업기) ----
def parse_until(v: Any) -> int | None:
    """user_hold.until: epoch 정수 초, 또는 시간대 오프셋이 있는 ISO 8601 문자열(≤ 32자). 그 밖이면 None."""
    if type(v) is int:
        return v if 0 < v < 10**11 else None
    if isinstance(v, str) and 0 < len(v) <= 32:
        try:
            dt = datetime.fromisoformat(v)
        except ValueError:
            return None
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        return int(dt.timestamp())
    return None


def _check_live_hints(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for cid, val in raw.items():
        if len(out) >= LIVE_HINT_MAX:
            break
        if not isinstance(cid, str) or not HEX32.fullmatch(cid) or not isinstance(val, dict):
            continue
        op, at = val.get("open"), val.get("at")
        if not is_flag(op) or type(at) is not int or not (0 <= at <= 10**11):
            continue
        out[cid] = {"open": op, "at": at}
    return out


def check_busy(d: dict) -> dict:
    """busy.json. seq·recording·policy의 형이 틀리면 Reject(파일 거절). user_hold·live의 형 오류는 파일을 거절하지 않는다.
    user_hold는 hold="invalid", hold_error 코드로 돌려주고, live는 틀린 필드·항목만 버린다.
    hold: "none"(null·키 없음, 해제 후보) | "valid"(형이 맞음, 시각 판정은 judge_hold) | "invalid"."""
    _known(d, ("version", "seq", "recording", "policy", "user_hold", "live"))
    out: dict[str, Any] = {"seq": _int(_need(d, "seq"), "seq", 0, 10**12)}
    rec = d.get("recording", [])
    if not isinstance(rec, list) or len(rec) > 32:
        raise Reject("type:recording")
    out["recording"] = [_hex(c, "recording", HEX32) for c in rec]
    pol = d.get("policy", "watch")
    if not isinstance(pol, str):
        raise Reject("type:policy")
    out["policy"] = pol if pol in POLICIES else "watch"
    out["policy_unknown"] = pol not in POLICIES
    out["live"] = _check_live_hints(d.get("live"))
    out["hold"], out["until"], out["hold_error"] = "none", None, None
    uh = d.get("user_hold")
    if uh is None:
        return out
    if not isinstance(uh, dict) or set(uh) - {"until", "reason"} or "until" not in uh or "reason" not in uh:
        out["hold"], out["hold_error"] = "invalid", "type"
        return out
    until = parse_until(uh["until"])
    if until is None:
        out["hold"], out["hold_error"] = "invalid", "type"
        return out
    if uh["reason"] != "user":
        out["hold"], out["hold_error"] = "invalid", "reason"
        return out
    out["hold"], out["until"] = "valid", until
    return out


def judge_hold(until: int, now: float) -> str | None:
    """쉬기 시각 판정(작업기 시계). None이면 유효, past(지금 이하), range(지금 + 4시간 + 300초 초과)."""
    if until <= now:
        return "past"
    if until > now + HOLD_MAX_SEC:
        return "range"
    return None


def hold_label(until: int) -> str:
    return f"쉬기 {datetime.fromtimestamp(until, KST).strftime('%H:%M')}까지"


# ---- cmd/<id>.json (확장 → 작업기) ----
def check_cmd(d: dict, file_id: str, now: float, dev: bool = False) -> tuple[dict, str | None]:
    """(정화한 명령, 끝 코드 또는 None). 끝 코드: unknown(모르는 이름·시험 종류), dev_only, expired, invalid.
    id가 파일 이름과 다르면 Reject(믿을 수 없어 cmd-done을 남기지 않는다)."""
    if d.get("id") != file_id:
        raise Reject("range:id")
    out = {"id": file_id, "name": None, "args": {}}
    try:
        _known(d, ("version", "id", "name", "args", "at"))
        name = _str(_need(d, "name"), "name", 32)
        args = d.get("args", {})
        if not isinstance(args, dict):
            raise Reject("type:args")
        at = _need(d, "at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            raise Reject("type:at")
    except Reject:
        return out, "invalid"
    out["name"] = name
    if name not in COMMANDS:
        return out, "unknown"
    if name == "test":
        kind = args.get("kind")
        if set(args) - {"kind", "label", "minutes"} or kind not in TEST_KINDS:
            return out, "unknown"
        clean = {"kind": kind}
        if isinstance(args.get("label"), str):
            clean["label"] = text(args["label"], 40)
        if integer(args.get("minutes"), 1, 40) is not None:
            clean["minutes"] = args["minutes"]
        out["args"] = clean
    elif args:
        return out, "invalid"
    if now - at > CMD_MAX_AGE or at - now > FUTURE_SKEW:
        return out, "expired"
    if name in DEV_ONLY and not dev:
        return out, "dev_only"
    return out, None


# ---- cookie.inbox (확장 → 작업기) ----
def check_cookie_inbox(d: dict) -> dict:
    _known(d, ("version", "at", "text"))
    at = _need(d, "at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise Reject("type:at")
    body = _need(d, "text")
    if not isinstance(body, str):
        raise Reject("type:text")
    return {"at": float(at), "text": body}


def cookie_age(mtime: float, at: float, now: float) -> str:
    """mtime과 본문 at 둘 다 지금으로부터 10분 안이어야 ok. 하나라도 넘거나 60초 넘게 미래면 expired."""
    for t in (mtime, at):
        if now - t > COOKIE_MAX_AGE or t - now > FUTURE_SKEW:
            return "expired"
    return "ok"


# ---- followings.json (확장 → 작업기, 판 2) ----
def check_followings(d: dict) -> dict:
    """엄격 검사. list가 null이면 아직 받지 못함(씨앗 없음). exclude는 수집에서 빼는 채널(팔로잉 후보에도 적용한다).
    돌려주는 dict: {"at", "list"(None 또는 [{id, name, open}]), "exclude"(list), "truncated"}."""
    _known(d, ("version", "at", "list", "exclude", "truncated"))
    at = d.get("at")
    if at is not None:
        _str(at, "at", 32)
    raw = d.get("list")
    lst = None
    if raw is not None:
        if not isinstance(raw, list):
            raise Reject("type:list")
        if len(raw) > FOLLOW_LIST_MAX:
            raise Reject("range:list")
        lst, seen = [], set()
        for x in raw:
            if not isinstance(x, dict) or set(x) - {"id", "name", "open"} or "id" not in x:
                raise Reject("type:list")
            cid = _hex(x["id"], "list", HEX32)
            if cid in seen:
                continue
            seen.add(cid)
            lst.append({"id": cid, "name": text(_str(x.get("name", ""), "list", FOLLOW_NAME_MAX), FOLLOW_NAME_MAX),
                        "open": _flag(x.get("open", False), "list")})
    ex = d.get("exclude", [])
    if not isinstance(ex, list):
        raise Reject("type:exclude")
    if len(ex) > EXCLUDE_MAX:
        raise Reject("range:exclude")
    exclude = sorted({_hex(c, "exclude", HEX32) for c in ex})
    return {"at": at, "list": lst, "exclude": exclude, "truncated": _flag(d.get("truncated", False), "truncated")}


def fit_followings(at: str | None, lst: list[dict] | None, exclude: list[str]) -> bytes:
    """followings.json 본문(64 KiB 이하). 넘으면 이름을 20자로 → 이름을 비움 → 뒤에서부터 자르고 truncated를 단다."""
    rows = None if lst is None else [{"id": x["id"], "name": text(x.get("name") or "", FOLLOW_NAME_MAX),
                                      "open": x.get("open") is True} for x in lst[:FOLLOW_LIST_MAX]]
    doc = {"version": VERSION, "at": at, "list": rows, "exclude": sorted(set(exclude))[:EXCLUDE_MAX],
           "truncated": lst is not None and len(lst) > FOLLOW_LIST_MAX}
    body = _dumps(doc)
    if len(body) <= FOLLOWINGS_MAX or rows is None:
        return body
    for cut in (20, 0):
        doc["list"] = [{**x, "name": x["name"][:cut]} for x in rows]
        doc["truncated"] = True
        body = _dumps(doc)
        if len(body) <= FOLLOWINGS_MAX:
            return body
    full = doc["list"]
    lo, hi = 0, len(full)
    while lo < hi:  # 한도 안에 드는 가장 긴 앞부분
        mid = (lo + hi + 1) // 2
        doc["list"] = full[:mid]
        if len(_dumps(doc)) <= FOLLOWINGS_MAX:
            lo = mid
        else:
            hi = mid - 1
    doc["list"] = full[:lo]
    return _dumps(doc)


# ---- 작업기가 쓰는 파일의 검사(확장·가짜 확장이 읽을 때) ----
def check_hello(d: dict) -> dict:
    _hex(_need(d, "boot"), "boot", HEX16)
    _str(_need(d, "worker"), "worker", 32)
    _str(_need(d, "core"), "core", 32)
    sha = d.get("core_sha256")
    if sha is not None:
        _hex(sha, "core_sha256", HEX64)
    if d.get("chrome") is not None:
        _str(d["chrome"], "chrome", 64)
    if d.get("account") != ACCOUNT:
        raise Reject("range:account")
    _flag(_need(d, "dev"), "dev")
    _str(_need(d, "started_at"), "started_at", 32)
    for key, cap in (("commands", 16), ("events", 64)):
        v = _need(d, key)
        if not isinstance(v, list) or len(v) > cap or not all(isinstance(x, str) and len(x) <= 32 for x in v):
            raise Reject(f"type:{key}")
    if "features" in d and d["features"] is not None:
        v = d["features"]
        if not isinstance(v, list) or len(v) > 16 or not all(isinstance(x, str) and len(x) <= 32 for x in v):
            raise Reject("type:features")
    return d


def check_status(d: dict) -> dict:
    """확장이 쓰는 필드의 형만 본다(나머지는 표시용. read_json이 크기·깊이를 이미 막았다)."""
    _hex(_need(d, "boot"), "boot", HEX16)
    _int(_need(d, "seq"), "seq", 1, 10**12)
    _str(_need(d, "at"), "at", 32)
    if _need(d, "phase") not in PHASES:
        raise Reject("range:phase")
    for key in ("config", "busy", "cookie", "export"):
        if not isinstance(d.get(key), dict):
            raise Reject(f"type:{key}")
    rev = d["config"].get("rev")
    if rev is not None:
        _int(rev, "config.rev", 1, 10**12)
    hr = d.get("hold_reason")
    if hr is not None:
        _str(hr, "hold_reason", 80)
    uh = d["busy"].get("user_hold")
    if uh is not None and (not isinstance(uh, dict) or not is_flag(uh.get("active"))):
        raise Reject("type:busy.user_hold")
    return d


def _d_value_ok(key: str, v: Any, notify: bool) -> bool:
    if v is None or is_flag(v) or type(v) is int:
        return True
    if isinstance(v, float):
        return math.isfinite(v)
    if isinstance(v, str):
        return len(v) <= (NOTIFY_TEXT_MAX if notify and key == "text" else D_STR_MAX)
    return False


def check_event_line(raw: bytes, boot: str) -> dict:
    """events 파일의 한 줄(줄바꿈 포함 바이트). 파일 이름의 boot와 같아야 한다."""
    if len(raw) > EVENT_LINE_MAX:
        raise ProtocolError("line_too_large")
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        raise ProtocolError("unparsable") from None
    if not isinstance(d, dict) or depth(d) > 3:
        raise ProtocolError("not_object")
    if type(d.get("v")) is not int or d["v"] != VERSION:
        raise ProtocolError("version")
    _known(d, ("v", "boot", "seq", "src", "ts", "type", "ch", "amount", "balance", "d"))
    if _hex(_need(d, "boot"), "boot", HEX16) != boot:
        raise Reject("range:boot")
    _int(_need(d, "seq"), "seq", 1, 10**12)
    src = _need(d, "src")
    if src is not None:
        if not isinstance(src, dict) or set(src) != {"db", "id"}:
            raise Reject("type:src")
        _hex(src["db"], "src.db", HEX16)
        _int(src["id"], "src.id", 1, 10**15)
    _str(_need(d, "ts"), "ts", 32)
    typ = _need(d, "type")
    if typ not in EVENT_TYPES:
        raise Reject("range:type")
    ch = d.get("ch")
    if ch is not None:
        _hex(ch, "ch", HEX32)
    if d.get("amount") is not None:
        _int(d["amount"], "amount", -10**9, 10**9)
    if d.get("balance") is not None:
        _int(d["balance"], "balance", 0, 10**12)
    dd = d.get("d", {})
    if not isinstance(dd, dict) or len(dd) > D_KEYS_MAX:
        raise Reject("type:d")
    for k, v in dd.items():
        if not isinstance(k, str) or len(k) > D_KEY_MAX or not _d_value_ok(k, v, typ == "notify"):
            raise Reject("type:d")
    return d


def check_balances(d: dict) -> dict:
    _hex(_need(d, "boot"), "boot", HEX16)
    _int(_need(d, "seq"), "seq", 1, 10**12)
    src = _need(d, "src")
    if not isinstance(src, dict) or set(src) != {"db", "id"}:
        raise Reject("type:src")
    _hex(src["db"], "src.db", HEX16)
    _int(src["id"], "src.id", 1, 10**15)
    _str(_need(d, "ts"), "ts", 32)
    _int(_need(d, "total"), "total", 0, 10**13)
    _int(_need(d, "count"), "count", 0, 10**7)
    chans = _need(d, "channels")
    if not isinstance(chans, dict):
        raise Reject("type:channels")
    for k, v in chans.items():
        _hex(k, "channels", HEX32)
        _int(v, "channels", 0, 10**12)
    les = d.get("last_event_src")
    if les is not None:
        _int(les, "last_event_src", 0, 10**15)
    _flag(_need(d, "truncated"), "truncated")
    return d


def check_daily(d: dict) -> dict:
    _hex(_need(d, "boot"), "boot", HEX16)
    _int(_need(d, "seq"), "seq", 1, 10**12)
    src = _need(d, "src")
    if not isinstance(src, dict) or set(src) != {"db", "id"}:
        raise Reject("type:src")
    _hex(src["db"], "src.db", HEX16)
    _int(src["id"], "src.id", 1, 10**15)
    day = _str(_need(d, "day"), "day", 10)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise Reject("range:day")
    if not isinstance(_need(d, "summary"), dict):
        raise Reject("type:summary")
    names = _need(d, "names")
    if not isinstance(names, dict) or not all(HEX32.fullmatch(str(k)) and isinstance(v, str) and len(v) <= 80
                                              for k, v in names.items()):
        raise Reject("type:names")
    _str(_need(d, "text"), "text", 8000)
    return d


def check_cmd_done(d: dict, file_id: str) -> dict:
    if d.get("id") != file_id:
        raise Reject("range:id")
    _flag(_need(d, "ok"), "ok")
    if _need(d, "code") not in CMD_CODES:
        raise Reject("range:code")
    _str(d.get("msg", ""), "msg", 200)
    return d


# ---- 심장박동과 순번 ----
class Heartbeat:
    """상대의 순번이 마지막으로 바뀐 때를 자기 단조 시계로 잰다(바뀜만 본다. 작아져도 바뀜이다)."""

    def __init__(self, mono: Callable[[], float] = time.monotonic) -> None:
        self.mono = mono
        self.seq: int | None = None
        self.changed = mono()

    def see(self, seq: int) -> bool:
        if seq != self.seq:
            self.seq, self.changed = seq, self.mono()
            return True
        return False

    def age(self) -> float:
        return self.mono() - self.changed if self.seq is not None else float("inf")


class SeqGuard:
    """받는 쪽의 중복·역행 거르기. 갈래(events·balances·daily)마다 (boot, 갈래)의 마지막 seq를 따로 기억한다.
    seq 카운터는 세 갈래가 함께 쓰므로 한 갈래 안의 빈 번호는 정상이다. boot 기록은 최근 8개만 둔다."""

    BOOTS = 8

    def __init__(self, state: dict | None = None) -> None:
        self.last: dict[str, dict[str, int]] = {}   # boot → {갈래: 마지막 seq}
        for boot, lanes in (state or {}).items():
            if HEX16.fullmatch(str(boot)) and isinstance(lanes, dict):
                self.last[boot] = {str(k): int(v) for k, v in lanes.items() if type(v) is int}

    def accept(self, boot: str, lane: str, seq: int) -> bool:
        lanes = self.last.get(boot)
        if lanes is None:
            lanes = self.last[boot] = {}
            while len(self.last) > self.BOOTS:
                self.last.pop(next(iter(self.last)))
        if seq <= lanes.get(lane, 0):
            return False
        lanes[lane] = seq
        return True

    def state(self) -> dict:
        return {b: dict(v) for b, v in self.last.items()}
