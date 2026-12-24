"""시청 확장의 설정 파일(데이터 폴더 config.json).

모양: {"rev": int, "queue": {규약 키 전부}, "ext": {"daily_notify": bool, "exclude_ids": [채널 ID]}}. 검증은 규약
check_config로 한다. 큐(/watchq)에 쓰는 문서는 {"version": P.VERSION, "rev", "account": "main", **queue}이고 쓰기는 서비스가 한다.

queue.channels는 사용자가 넣지 않는다. 서비스가 녹화 채널(치지직·자동 녹화 켬, 녹화기 순서)에서
exclude_ids를 빼고 만든다. 옛 파일의 손으로 넣은 채널은 읽을 때 버린다(이주). 녹화기 로그인이 없으면 큐에는
paused를 켜서 쓴다(사용자 값 queue.paused는 그대로 둔다).
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

from ssalmuk_worker import protocol as P

EXT_DEFAULTS: dict[str, Any] = {"daily_notify": True, "exclude_ids": []}
QUEUE_KEYS = tuple(P.CONFIG_DEFAULTS)
CHANNEL_NAME_MAX = 80

# 설정 칸 이름(오류 문구와 거절 코드 표시에 쓴다)
KEY_LABELS = {
    "channels": "시청 채널", "include_followings": "팔로우한 채널도 후보에 넣기", "preempt": "옮기기",
    "active_hours": "시청 시간대", "quality": "화질", "volume": "음량", "claim_others": "1시간 보상 외 다른 보상도 받기",
    "notify_hourly": "1시간 보상 받음 알림", "notify_hour_elsewhere": "다른 기기에서 받으세요 알림",
    "notify_accrual": "적립 정지·재개 알림", "notify_hour_lost": "보상 만료·사라짐 알림", "daily_summary": "일일 요약 시각",
    "pin": "고정 채널", "paused": "시청 멈춤", "daily_notify": "일일 요약 알림 보내기", "rev": "판", "account": "계정",
    "exclude_ids": "통나무 모으기에서 뺀 채널", "pin_switch": "고정 채널이 켜지면",
}


class ConfigInputError(ValueError):
    """API 입력이 틀렸다. 문구는 화면에 그대로 보인다(입력 값은 넣지 않는다)."""


def default_ext() -> dict[str, Any]:
    return {"daily_notify": True, "exclude_ids": []}


def default_doc() -> dict[str, Any]:
    queue = dict(P.CONFIG_DEFAULTS)
    queue["channels"] = []
    queue["include_followings"] = True  # 팔로우한 채널도 후보(처음 값)
    return {"rev": 1, "queue": queue, "ext": default_ext()}


def queue_doc(doc: dict[str, Any], login: bool = True) -> dict[str, Any]:
    """큐에 쓸 문서(version은 write_json이 넣는다). 녹화기 로그인이 없으면 paused를 켠다."""
    queue = dict(doc["queue"])
    if not login:
        queue["paused"] = True
    for key in P.CONFIG_OMIT_DEFAULT:  # 기본값이면 빼서 이 키를 모르는 작업기도 받게 한다
        if queue.get(key, P.CONFIG_DEFAULTS[key]) == P.CONFIG_DEFAULTS[key]:
            queue.pop(key, None)
    return {"rev": doc["rev"], "account": P.ACCOUNT, **queue}


def normalize(doc: dict[str, Any], login: bool = True) -> dict[str, Any]:
    """규약 검사를 통과한 정본(rev·account 포함). 틀리면 P.Reject."""
    return P.check_config({"version": P.VERSION, **queue_doc(doc, login)})


def from_queue(clean: dict[str, Any]) -> dict[str, Any]:
    """규약 정본(check_config 결과)을 데이터 폴더 문서로. 채널은 서비스가 녹화 채널에서 다시 만든다."""
    return {"rev": clean["rev"], "queue": {k: clean[k] for k in QUEUE_KEYS}, "ext": default_ext()}


def check_exclude(value: Any) -> list[str]:
    """빼는 채널 목록(32자 채널 ID, EXCLUDE_MAX개까지, 중복 없이 정렬). 틀리면 ConfigInputError."""
    label = KEY_LABELS["exclude_ids"]
    if not isinstance(value, list):
        raise ConfigInputError(f"{label}: 목록이 아닙니다")
    out = sorted({_hex32(v, label) for v in value})
    if len(out) > P.EXCLUDE_MAX:
        raise ConfigInputError(f"{label}: {P.EXCLUDE_MAX}개까지 넣을 수 있습니다")
    return out


def validate_doc(doc: Any) -> dict[str, Any]:
    """데이터 폴더 문서 검사. 틀리면 ValueError. 옛 판의 손으로 넣은 채널은 버리고(이주) 빈 목록으로 둔다."""
    if not isinstance(doc, dict) or set(doc) != {"rev", "queue", "ext"}:
        raise ValueError("shape")
    if not isinstance(doc["queue"], dict) or not isinstance(doc["ext"], dict):
        raise ValueError("shape")
    ext = doc["ext"]
    if set(ext) - set(EXT_DEFAULTS) or not P.is_flag(ext.get("daily_notify", True)):
        raise ValueError("ext")
    exclude = check_exclude(ext.get("exclude_ids", []))
    if set(doc["queue"]) - set(QUEUE_KEYS):
        raise ValueError("queue")
    clean = normalize(doc)  # 형·범위(Reject는 ValueError의 하위 형)
    queue = {k: clean[k] for k in QUEUE_KEYS}
    if "exclude_ids" not in ext:  # 옛 파일: 손으로 넣은 시청 채널은 버린다(녹화 채널에서 다시 만든다)
        queue["channels"] = []
    return {"rev": clean["rev"], "queue": queue,
            "ext": {"daily_notify": ext.get("daily_notify", True), "exclude_ids": exclude}}


def legacy_channels(doc: Any) -> int:
    """옛 판(exclude_ids 없음) 파일에 손으로 넣은 채널 수(이주 기록용). 아니면 0."""
    try:
        if "exclude_ids" in doc["ext"]:
            return 0
        chans = doc["queue"].get("channels")
        return len(chans) if isinstance(chans, list) else 0
    except (TypeError, KeyError, AttributeError):
        return 0


class WatchConfig:
    """데이터 폴더의 config.json. 읽기·쓰기만 한다(잠금은 서비스가 쥔다)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.legacy_dropped = 0  # 마지막으로 읽은 파일에서 버린 옛 시청 채널 수

    def load(self) -> tuple[str, dict[str, Any] | None]:
        """("ok", 문서) | ("missing", None) | ("broken", None)."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "broken", None
        try:
            raw = P.read_fd(fd, P.CONFIG_MAX)
        except (P.ProtocolError, OSError):
            return "broken", None
        finally:
            os.close(fd)
        try:
            data = json.loads(raw.decode("utf-8"))
            clean = validate_doc(data)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return "broken", None
        self.legacy_dropped = legacy_channels(data)
        return "ok", clean

    def save(self, doc: dict[str, Any]) -> None:
        body = json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
        folder = self.path.parent
        tmp = folder / f".{self.path.name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            try:
                view = memoryview(body)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def move_bad(self) -> None:
        """읽지 못한 파일을 config.json.bad로 옮긴다(있으면 덮는다). 사용자가 다시 저장할 때만."""
        bad = self.path.with_name(self.path.name + ".bad")
        try:
            os.replace(self.path, bad)
        except FileNotFoundError:
            return
        try:
            os.chmod(bad, 0o600, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass


# ---- API 입력(엄격) ----
def _hex32(value: Any, label: str) -> str:
    if not isinstance(value, str) or not P.HEX32.fullmatch(value.lower()):
        raise ConfigInputError(f"{label}: 32자 채널 ID가 아닙니다")
    return value.lower()


def parse_input(body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """PUT /api/watch/config 본문 → (queue 바꿈, ext 바꿈). 형이 틀리면 ConfigInputError."""
    if not isinstance(body, dict) or set(body) - {"queue", "ext"}:
        raise ConfigInputError("본문은 queue와 ext만 받습니다")
    queue = body.get("queue", {})
    ext = body.get("ext", {})
    if not isinstance(queue, dict) or not isinstance(ext, dict):
        raise ConfigInputError("queue와 ext는 객체여야 합니다")
    out_q: dict[str, Any] = {}
    for key, value in queue.items():
        if key not in QUEUE_KEYS:
            raise ConfigInputError(f"{P.text(key, 32)}: 모르는 설정입니다")
        label = KEY_LABELS.get(key, key)
        if key in P.CONFIG_FLAGS:
            if not P.is_flag(value):
                raise ConfigInputError(f"{label}: 켬·끔 값이 아닙니다")
        elif key == "channels":
            raise ConfigInputError("시청 채널: 녹화 채널에서 자동으로 만듭니다. 채널마다 통나무 모으기를 켜고 끄십시오")
        elif key == "pin":
            if not isinstance(value, str):
                raise ConfigInputError(f"{label}: 형식이 틀립니다")
            value = _hex32(value, label) if value else ""
        elif key == "volume":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or P.num(value, 0.0, 1.0) is None:
                raise ConfigInputError(f"{label}: 0에서 1 사이의 수여야 합니다")
            value = float(value)
        elif not isinstance(value, str):
            raise ConfigInputError(f"{label}: 형식이 틀립니다")
        out_q[key] = value
    out_e: dict[str, Any] = {}
    for key, value in ext.items():
        if key not in EXT_DEFAULTS:
            raise ConfigInputError(f"{P.text(key, 32)}: 모르는 설정입니다")
        if key == "exclude_ids":
            out_e[key] = check_exclude(value)
            continue
        if not P.is_flag(value):
            raise ConfigInputError(f"{KEY_LABELS.get(key, key)}: 켬·끔 값이 아닙니다")
        out_e[key] = value
    return out_q, out_e


REJECT_TEXT = {"type": "형식이 틀립니다", "range": "범위를 벗어났습니다", "unknown": "모르는 키입니다", "missing": "빠졌습니다"}


def reject_text(code: str) -> str:
    """규약 거절 코드(type:<키> 등)를 설정 칸 이름과 문구로."""
    head, _, key = str(code).partition(":")
    if head in REJECT_TEXT:
        return f"{KEY_LABELS.get(key, P.text(key, 40))}: {REJECT_TEXT[head]}"
    if head == "file":
        return f"작업기가 설정 파일을 읽지 못했습니다({P.text(key, 40)})"
    return P.text(code, 60)
