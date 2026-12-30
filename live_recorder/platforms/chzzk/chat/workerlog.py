"""채팅 작업기의 사건 기록(`<CHAT_DATA>/.chat-log`, chat_worker/worklog.py)을 로그 묶음에 넣을 줄로 읽는다.

다른 프로세스가 쓴 파일이라 그대로 믿지 않는다. 아는 사건과 필드만 꼴을 검사해 새로 만든다."""

import json
import os
import re
from collections import deque
from pathlib import Path

LINES = 2000
TAIL = 512 * 1024

EVENTS = {"worker_start", "worker_stop", "log_dropped", "channel_state", "channel_crash", "channel_restarted",
          "chat_gap", "link_dropped", "session_failed", "save_failed", "lookup_failed",
          "lookup_blocked", "broadcast_id_mismatch", "room_changed", "room_recheck", "title_changed", "config_invalid",
          "reconcile_failed", "hold_expired", "hints_expired", "cookie_rejected", "publish_failed", "index_errors",
          "storage_failed", "image_failed", "loop_stall", "slow_cycle"}
WORDS = {
    "phase": {"start", "ongoing", "end", "sum"},
    "stage": {"first", "retry", "slow", "clear", "index", "publish"},
    "state": {"starting", "connected", "throttled", "low_space", "switching", "restricted", "stopped", "error", "retry"},
    "reason": {"login", "penalized", "restricted", "missing room", "unknown live state", "missing broadcast identity",
               "no content", "response size", "config", "reconcile"},
}
SHAPES = {
    "ts": re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+00:00"),
    "run": re.compile(r"[0-9a-f]{8}"),
    "channel_id": re.compile(r"[0-9a-f]{32}"),
    "live_id": re.compile(r"\d{1,20}"),
    "release": re.compile(r"\d{1,4}(?:\.\d{1,4}){1,3}"),
}
NUMBERS = {"seconds", "count", "skipped", "failed", "links", "wait", "files"}
ERROR = re.compile(r"[A-Z][A-Za-z]{0,40}(?:Error|Exception|OK)|Restricted|Penalized|Throttled|Fatal|TimeoutError"
                   r"|IncompleteRead|RemoteDisconnected|BadStatusLine|LineTooLong|Invalid(?:Status|Handshake|Message|Upgrade)|PayloadTooBig")
FIELDS = {**{k: "code" for k in (*WORDS, "run", "release", "error", "held")}, **{k: "keep" for k in NUMBERS}}


def clean(row):
    """허용한 것만 남긴 새 줄. 시각이나 사건을 모르면 None."""
    if not isinstance(row, dict) or not isinstance(row.get("event"), str) or row["event"] not in EVENTS:
        return None
    out = {"event": row["event"]}
    for key, value in row.items():
        if key in SHAPES:
            ok = isinstance(value, str) and SHAPES[key].fullmatch(value)
        elif key in WORDS:
            ok = isinstance(value, str) and value in WORDS[key]
        elif key in NUMBERS:
            ok = type(value) in (int, float) and 0 <= value < 10**9
        elif key == "error":
            value = value if isinstance(value, str) and ERROR.fullmatch(value) else "other"
            ok = True
        else:
            ok = key == "held" and type(value) is bool
        if ok:
            out[key] = value
    return out if "ts" in out else None


def tail(root: Path):
    """(줄, 버린 줄 수). 새 파일부터 끝부분만 읽는다. 작업 스레드에서 부른다."""
    from chat_worker.protocol import regular
    from chat_worker.worklog import FOLDER, NAME

    try:
        folder = os.open(root / FOLDER, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return [], 0  # 아직 쓰지 않았거나 옛 작업기다
    rows, skipped, left = deque(), 0, TAIL
    try:
        for name in sorted((n for n in os.listdir(folder) if NAME.fullmatch(n)), reverse=True):
            if left <= 0 or len(rows) >= LINES:
                break
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as stream:
                regular(fd)
                start = max(0, os.fstat(fd).st_size - left)
                stream.seek(start)
                data = stream.read(left)
            left -= len(data)
            lines = data.split(b"\n")
            if start:
                del lines[0]  # 잘린 첫 줄
            for line in reversed(lines):
                if not line or len(rows) >= LINES:
                    continue
                try:
                    row = clean(json.loads(line))
                except (ValueError, RecursionError):
                    row = None
                if row is None:
                    skipped += 1
                else:
                    rows.appendleft(row)
    finally:
        os.close(folder)
    return list(rows), skipped
