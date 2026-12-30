"""허브와 플랫폼 인스턴스 사이의 접점 형식.

허브(웹 입구·텔레그램·파일 관리자 화면·디스크 판단·후처리 대기열)와 플랫폼 인스턴스(그 플랫폼의 감시·녹화·다운로드)가
주고받는 것을 이 한 파일에 적는다. 표준 라이브러리만 쓰고 제품의 다른 모듈을 import하지 않는다(양쪽이 같은 파일을 읽는다).

- 판 번호와 기능 목록: `LINK_VERSION`, `FEATURES`, `check_peer`.
- 메시지 형식: `Message`와 아래의 메시지 정의. 읽을 때는 `Message.read`, 보낼 때는 `Message.build`.
- 요청 서명: `Secret`, `sign`, `verify`, `OnceGuard`.
- 넘김 서명(허브가 화면·API 요청을 플랫폼으로 넘길 때): `IDENTITY`, `pack_identity`, `sign_forward`, `verify_forward`,
  `ForwardGuard`.

여기에는 형식과 순수 함수만 둔다. 전송(HTTP·유닉스 소켓), 재시도, 저장은 허브와 인스턴스 쪽 코드의 일이다.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
import threading
from typing import Any, Iterable, NoReturn

# 접점 판 번호. 메시지의 뜻이 바뀌거나 필수 필드가 늘면 올린다. 선택 필드를 더하는 것은 올리지 않는다
LINK_VERSION = 1

# 기능 이름. 양쪽이 내놓은 것의 교집합만 쓴다
FORWARD = "forward"  # 허브가 화면·API 요청을 넘긴다
FEATURES: tuple[str, ...] = ("state", "file_change", "notify", "button", "handoff", "summary", "logs", "archive", FORWARD)

HUB_TO_PLATFORM = "hub>platform"
PLATFORM_TO_HUB = "platform>hub"
DIRECTIONS = (HUB_TO_PLATFORM, PLATFORM_TO_HUB)

# 한 메시지 안의 상한. 넘으면 거부한다(자르지 않는다)
MAX_TEXT = 4096
MAX_ITEMS = 2000


class LinkError(ValueError):
    """접점 형식·판·서명이 맞지 않는다. `reason`은 기계가 읽는 까닭, `field`는 걸린 필드 이름이다.

    글에는 필드 이름과 까닭만 싣는다. 받은 값, 비밀, 서명 값은 싣지 않는다.
    """

    def __init__(self, reason: str, field: str = "", detail: str = "", *, unsent: bool = False) -> None:
        self.unsent = unsent  # 요청을 보내기 전에 멈췄다고 확신할 때만 참이다.
        self.reason = reason
        self.field = field
        text = reason if not field else f"{reason}: {field}"
        super().__init__(text if not detail else f"{text} ({detail})")


# --- 메시지 형식 --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    """메시지의 필드 하나. kind: str·int·bool·strs(문자열 목록)·enum·object(객체)·items(객체 목록, `of`의 형식을 따른다)."""

    name: str
    kind: str
    required: bool = True
    choices: tuple[str, ...] = ()
    of: "Message | None" = None
    limit: int = MAX_TEXT  # str은 글자 수, strs·items는 항목 수
    minimum: int = 0       # int의 아래 끝
    drop_invalid: bool = False  # 값이 틀려도 메시지는 받고 이 칸만 버린다(선택 필드에만 쓴다)


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise LinkError("type", field, "str")
    if len(value) > limit:
        raise LinkError("too_long", field)
    return value


@dataclass(frozen=True)
class Message:
    """메시지 하나의 형식. 방향은 보내는 쪽 기준이다."""

    name: str
    direction: str
    fields: tuple[Field, ...]
    feature: str = ""  # 이 메시지가 속한 기능. 비면 판 맞춤 전에도 주고받는다

    def read(self, data: Any, _path: str = "") -> dict[str, Any]:
        """받은 JSON 객체를 검사해 아는 필드만 담은 dict로 돌려준다. 모르는 필드는 무시한다."""
        if not isinstance(data, dict):
            raise LinkError("type", _path or self.name, "object")
        out: dict[str, Any] = {}
        for f in self.fields:
            where = f"{_path}{f.name}"
            if f.name not in data or data[f.name] is None:
                if f.required:
                    raise LinkError("missing", where)
                continue
            try:
                out[f.name] = _read_value(f, data[f.name], where)
            except LinkError:
                if not f.drop_invalid:
                    raise
        return out

    def build(self, **values: Any) -> dict[str, Any]:
        """보낼 dict를 만든다. 형식에 없는 이름을 주면 거부한다(오타가 조용히 빠지지 않게). 값 검사는 read와 같다."""
        known = {f.name for f in self.fields}
        extra = sorted(set(values) - known)
        if extra:
            raise LinkError("unknown", extra[0])
        return self.read(values)


def _read_value(f: Field, value: Any, where: str) -> Any:
    if f.kind == "str":
        return _text(value, where, f.limit)
    if f.kind == "enum":
        text = _text(value, where, MAX_TEXT)
        if text not in f.choices:
            raise LinkError("choice", where)
        return text
    if f.kind == "bool":
        if value is not True and value is not False:  # 0·1을 받지 않는다
            raise LinkError("type", where, "bool")
        return value
    if f.kind == "int":
        if type(value) is not int:  # bool은 int의 하위형이라 따로 막는다
            raise LinkError("type", where, "int")
        if value < f.minimum:
            raise LinkError("range", where)
        return value
    if f.kind == "object":
        assert f.of is not None, f.name
        return f.of.read(value, where + ".")
    if f.kind in ("strs", "items"):
        if not isinstance(value, list):
            raise LinkError("type", where, "list")
        limit = min(f.limit, MAX_ITEMS)
        if len(value) > limit:
            raise LinkError("too_many", where)
        if f.kind == "strs":
            return [_text(item, f"{where}[{i}]", MAX_TEXT) for i, item in enumerate(value)]
        assert f.of is not None, f.name
        return [f.of.read(item, f"{where}[{i}].") for i, item in enumerate(value)]
    raise AssertionError(f"모르는 필드 종류: {f.kind}")  # 이 파일의 정의 오류


def _m(name: str, direction: str, feature: str, *fields: Field) -> Message:
    return Message(name=name, direction=direction, fields=tuple(fields), feature=feature)


# 상태 보고(주기 하나로 묶음). 플랫폼 인스턴스가 보내고 허브가 STATE_REPLY로 답한다
STATE_REPORT = _m(
    "state_report", PLATFORM_TO_HUB, "",
    Field("link_version", "int", minimum=1),
    Field("features", "strs", limit=64),
    Field("platform", "str", limit=32),
    Field("generation", "str", limit=64),          # 인스턴스가 뜰 때마다 바뀌는 값. 다시 떴는지 허브가 안다
    Field("seq", "int"),                           # 한 세대 안에서 늘어나는 순번
    Field("applied_selection", "int"),             # 인스턴스가 적용한 선택 변경 번호(허브의 플랫폼 고르기)
    Field("selected", "bool"),                     # 인스턴스가 지금 일하는 중인지(선택됨을 적용했는지)
    Field("recording", "int"),                     # 녹화 중인 채널 수
    Field("live", "int"),                          # 방송 중으로 본 채널 수
    Field("unfinished", "int"),                    # 마무리가 끝나지 않은 세션 수
    Field("activity_count", "int", required=False),  # 녹화·방송 세션·미마무리로 판단한 수
    Field("extensions", "strs", limit=64),         # 설치된 확장 이름
    Field("enabled_extensions", "strs", limit=64),
    Field("tools", "strs", limit=64, required=False),
    Field("roots", "strs", limit=64),              # 자기 폴더(확장이 내놓은 파일 폴더 포함)
    Field("dot_dirs", "strs", limit=64),           # 보존할 내부 점 폴더 이름
    Field("busy_paths", "strs", required=False),   # 쓰는 중인 경로. 화면 표시에만 쓴다(허락의 근거로 쓰지 않는다)
    Field("busy_paths_truncated", "bool", required=False),
    Field("truncated_fields", "strs", limit=16, required=False),
    Field("dot_dirs_complete", "bool", required=False),
    Field("button_extensions", "strs", limit=64, required=False),  # 단추 누름을 받는 확장
    Field("reserved_bytes", "int", required=False),                # 다운로드가 미리 잡은 디스크 양
    Field("key_extras", "strs", limit=16, required=False),         # 이 인스턴스의 경로가 쓰는 덧붙은 키 권한 이름
    Field("opt_in", "bool", required=False),                       # 고지에 동의해야 켤 수 있는 플랫폼인가(허브가 동의를 지킨다)
    # 적용 번호와 함께 저장해 둔 선택. selected는 "지금 일하는 중"이라 도구가 잠깐 없어도 거짓이 된다.
    # 허브는 기록이 없는 플랫폼의 선택을 이 값으로만 잇는다
    Field("applied_selected", "bool", required=False),
    # 표시 이름. 틀린 이름 때문에 보고 전체를 거부하지 않는다. 글자의 종류는 허브가 더 본다
    Field("name", "str", required=False, limit=40, drop_invalid=True),
)

STATE_REPLY = _m(
    "state_reply", HUB_TO_PLATFORM, "",
    Field("link_version", "int", minimum=1),
    Field("features", "strs", limit=64),
    Field("selected", "bool"),                     # 허브에 적힌 희망 상태
    Field("selection", "int"),                     # 그 변경 번호
    Field("others_recording", "enum", choices=("yes", "no", "unknown")),  # 다른 플랫폼의 녹화 여부
    Field("held_paths", "strs", required=False),   # 후처리가 잡고 있는 파일
    Field("disk_ok", "bool"),                      # 허브의 디스크 판단(최소 여유를 지키는지)
    Field("disk_free_bytes", "int", required=False),
    Field("others_reserved_bytes", "int", required=False),
    Field("platform_count", "int", minimum=1, required=False),
    Field("notify_enabled", "bool", required=False),
    Field("dotdir_quarantine_enabled", "bool", required=False),
    Field("fm_enabled", "bool", required=False),
    Field("fm_roots", "strs", required=False),
    Field("fm_readonly", "bool", required=False),
    Field("fm_show_hidden", "bool", required=False),
    Field("fm_trash", "bool", required=False),
    Field("fm_zip_max_gib", "int", required=False),
)

# 파일 변경 실행. 허브가 허락한 변경을 주인 인스턴스가 자기 잠금 안에서 실행한다
FILE_STAMP = _m(
    "file_stamp", HUB_TO_PLATFORM, "file_change",
    Field("dev", "int"), Field("ino", "int"), Field("size", "int"), Field("mtime_ns", "int", minimum=-(2**63)),
)

FILE_CHANGE = _m(
    "file_change", HUB_TO_PLATFORM, "file_change",
    Field("request_id", "str", limit=64),
    Field("op", "enum", choices=("delete", "rename", "move", "mkdir", "reserve", "release", "publish", "replace")),
    Field("path", "str"),                          # 녹화 루트 기준 상대 경로
    Field("dest", "str", required=False),          # rename·move의 새 경로
    Field("inbox", "str", required=False),         # 인수 폴더 안 검증한 결과
    Field("expected", "object", of=FILE_STAMP, required=False),
    Field("result_expected", "object", of=FILE_STAMP, required=False),
    Field("reservation_id", "str", limit=96, required=False),
    Field("delete_mode", "enum", choices=("trash", "permanent"), required=False),
    Field("actor", "enum", choices=("user", "archive", "reencode")),
)

FILE_CHANGE_RESULT = _m(
    "file_change_result", PLATFORM_TO_HUB, "file_change",
    Field("request_id", "str", limit=64),
    Field("ok", "bool"),
    # in_use: 쓰는 중, not_owner: 이 인스턴스의 폴더가 아님, not_found, exists: 대상이 이미 있음, refused: 그 밖의 거부, error
    Field("reason", "enum", choices=("", "in_use", "not_owner", "not_found", "exists", "refused", "error",
                                     "busy", "changed", "conflict", "unknown", "cross_device", "permission", "mount")),
    Field("dest", "str", required=False),
    Field("detail", "str", required=False, limit=300),
)

# 알림. 플랫폼(확장)이 보내 달라고 하고, 허브가 접수 결과를 답하며, 최종 결과는 번호로 다시 받아 간다
# 확장의 원래 값을 누름에도 그대로 돌려준다. 텔레그램에 보낼 참조는 허브가 따로 만든다.
BUTTON_VALUE = Field("value", "str", limit=40)

NOTICE_BUTTON = _m(
    "notice_button", PLATFORM_TO_HUB, "notify",
    Field("label", "str", limit=64),
    BUTTON_VALUE,
)

NOTICE_RATE = _m(
    "notice_rate", PLATFORM_TO_HUB, "notify",
    Field("seconds", "int", minimum=1), Field("count", "int", minimum=1),
)

NOTICE = _m(
    "notice", PLATFORM_TO_HUB, "notify",
    Field("notice_id", "str", limit=96),           # 알림마다 만든 난수. 같은 번호는 한 번만 접수한다
    Field("extension", "str", limit=64, required=False),
    Field("event", "str", limit=64, required=False),
    Field("channel_id", "str", required=False),
    Field("rate", "items", of=NOTICE_RATE, limit=2, required=False),
    Field("remaining_ms", "int", required=False),
    Field("age_ms", "int", required=False),        # 사건이 난 뒤 지난 시간. 두 쪽의 시각 차이에 기대지 않는다
    Field("title", "str", limit=300),
    Field("body", "str"),
    Field("key", "str", limit=200, required=False),            # 억제 키
    Field("dedupe_seconds", "int", required=False),
    Field("expires_at", "int", minimum=1),         # 이 시각(초)이 지나면 보내지 않는다
    Field("buttons", "items", of=NOTICE_BUTTON, limit=8, required=False),
)

NOTICE_ACCEPTED = _m(
    "notice_accepted", HUB_TO_PLATFORM, "notify",
    Field("notice_id", "str", limit=96),
    Field("result", "enum", choices=("queued", "off", "repeat", "full", "limited")),
)

NOTICE_QUERY = _m(
    "notice_query", PLATFORM_TO_HUB, "notify",
    Field("notice_id", "str", limit=96),
)

NOTICE_OUTCOME = _m(
    "notice_outcome", HUB_TO_PLATFORM, "notify",
    Field("notice_id", "str", limit=96),
    Field("outcome", "enum", choices=("pending", "sent", "failed", "expired", "unknown", "off", "repeat", "limited", "full")),
)

# 단추 누름 전달. 받는 쪽은 같은 누름을 두 번 받아도 결과가 같아야 한다
BUTTON_PRESS = _m(
    "button_press", HUB_TO_PLATFORM, "button",
    Field("press_id", "str", limit=96),
    Field("extension", "str", limit=64),
    BUTTON_VALUE,
    Field("pressed_at", "int", minimum=1),
)

BUTTON_RESULT = _m(
    "button_result", PLATFORM_TO_HUB, "button",
    Field("press_id", "str", limit=96),
    Field("handled", "bool"),
    Field("reason", "enum", choices=("", "busy", "conflict", "unknown", "off", "expired", "error"), required=False),
    Field("answer", "str", limit=200, required=False),         # 누른 사람에게 보일 짧은 글
)

# 후처리 인계. 마무리 성공과 같은 트랜잭션에서 저장한 항목을 넘긴다
HANDOFF = _m(
    "handoff", PLATFORM_TO_HUB, "handoff",
    Field("key", "str", limit=160),                # 플랫폼·세션·결과 판으로 만든 고유 키
    Field("session", "int"),
    Field("path", "str"),                          # 녹화 루트 기준 상대 경로
    Field("size", "int"),
    Field("mtime_ns", "int", minimum=-(2**63)),
    Field("kind", "str", limit=32),                # 결과의 종류(녹화·합치기 등)
)

HANDOFF_REPLY = _m(
    "handoff_reply", HUB_TO_PLATFORM, "handoff",
    Field("key", "str", limit=160),
    Field("accepted", "bool"),
    Field("job", "str", limit=96, required=False),  # 만들어진(또는 이미 있던) 후처리 작업 번호
)

# 아카이브 후보는 한 플랫폼씩 쪽을 나누어 읽는다
ARCHIVE_QUERY = _m(
    "archive_query", HUB_TO_PLATFORM, "archive",
    Field("cursor", "str", required=False), Field("limit", "int", minimum=1),
)

ARCHIVE_ITEM = _m(
    "archive_item", PLATFORM_TO_HUB, "archive",
    Field("path", "str"), Field("channel", "str"), Field("folder", "str"), Field("kind", "str"), Field("date", "str"),
    Field("stamp", "object", of=FILE_STAMP), Field("locked", "bool"),
)

ARCHIVE_PAGE = _m(
    "archive_page", PLATFORM_TO_HUB, "archive",
    Field("items", "items", of=ARCHIVE_ITEM), Field("cursor", "str", required=False),
    Field("recording", "enum", choices=("yes", "no", "unknown")),
)

# 넘긴 요청의 신원. 허브가 확인한 것을 머리글 하나(`HEADER_IDENTITY`)에 실어 서명에 묶는다.
# 본문으로 주고받는 메시지가 아니므로 MESSAGES에는 넣지 않는다
IDENTITY = _m(
    "forward_identity", HUB_TO_PLATFORM, FORWARD,
    Field("auth", "enum", choices=("session", "key", "view")),  # 로그인한 세션, 접근 키, 계정 없는 보기 전용
    Field("prefix", "str", limit=40),              # 바깥 주소의 접두(`/p/<플랫폼>`). 화면 문서가 자기 주소를 만들 때 쓴다
    Field("client", "str", limit=64),              # 허브가 본 요청자 주소(로그·제한용)
    Field("key_id", "str", limit=64, required=False),
    Field("key_name", "str", limit=64, required=False),
    Field("key_prefix", "str", limit=32, required=False),
    Field("key_scope", "enum", choices=("view", "operate"), required=False),
    Field("key_extras", "strs", limit=16, required=False),     # 그 키에 준 덧붙은 권한 이름
    Field("wait_read_ms", "int", required=False),  # 그 키의 읽기 한도가 풀릴 때까지 남은 시간. 0이면 여유가 있다
    Field("wait_write_ms", "int", required=False),
)

MESSAGES: tuple[Message, ...] = (
    STATE_REPORT, STATE_REPLY, FILE_CHANGE, FILE_CHANGE_RESULT, NOTICE, NOTICE_ACCEPTED, NOTICE_QUERY, NOTICE_OUTCOME,
    BUTTON_PRESS, BUTTON_RESULT, HANDOFF, HANDOFF_REPLY, ARCHIVE_QUERY, ARCHIVE_PAGE,
)


@dataclass(frozen=True)
class Route:
    request: Message
    reply: Message

    @property
    def direction(self) -> str:
        return self.request.direction

    @property
    def feature(self) -> str:
        return self.request.feature or "state"


STATE_PATH = "/internal/link/state"
FILE_PATH = "/internal/link/file-change"
BUTTON_PATH = "/internal/link/button"
NOTICE_PATH = "/internal/link/notice"
OUTCOME_PATH = "/internal/link/notice-outcome"
HANDOFF_PATH = "/internal/link/handoff"
ARCHIVE_PATH = "/internal/link/archive"
ROUTES = {
    STATE_PATH: Route(STATE_REPORT, STATE_REPLY),
    FILE_PATH: Route(FILE_CHANGE, FILE_CHANGE_RESULT),
    BUTTON_PATH: Route(BUTTON_PRESS, BUTTON_RESULT),
    NOTICE_PATH: Route(NOTICE, NOTICE_ACCEPTED),
    OUTCOME_PATH: Route(NOTICE_QUERY, NOTICE_OUTCOME),
    HANDOFF_PATH: Route(HANDOFF, HANDOFF_REPLY),
    ARCHIVE_PATH: Route(ARCHIVE_QUERY, ARCHIVE_PAGE),
}


# --- 판 맞춤 ------------------------------------------------------------------------------------------------------------


def check_peer(their_version: Any, their_features: Any, mine: tuple[str, ...] = FEATURES) -> tuple[str, ...]:
    """상대의 판이 나와 같으면 함께 쓸 기능 목록(내 순서)을 돌려준다. 다르면 LinkError("link_version")이다.

    판이 다를 때 거부하는 것은 관리·변경 요청이다. 녹화를 멈출지는 이 함수가 정하지 않는다.
    """
    if type(their_version) is not int:
        raise LinkError("type", "link_version", "int")
    if their_version != LINK_VERSION:
        raise LinkError("link_version", detail=f"이쪽 {LINK_VERSION}, 상대 {their_version}")
    if not isinstance(their_features, (list, tuple)) or not all(isinstance(x, str) for x in their_features):
        raise LinkError("type", "features", "list")
    theirs = set(their_features)
    return tuple(name for name in mine if name in theirs)


# --- 요청 서명 ----------------------------------------------------------------------------------------------------------

MIN_SECRET_BYTES = 32
SKEW_SECONDS = 60
MAX_REMEMBERED = 20000
SIGNATURE_PREFIX = "v1="

# 요청에 싣는 머리글 이름
HEADER_VERSION = "X-VR-Link-Version"
HEADER_PLATFORM = "X-VR-Link-Platform"
HEADER_TIME = "X-VR-Link-Time"
HEADER_REQUEST = "X-VR-Link-Request"
HEADER_SIGNATURE = "X-VR-Link-Signature"

_PLATFORM = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
_METHOD = re.compile(r"[A-Z]{3,10}\Z")


class Secret:
    """플랫폼 하나의 접점 비밀. 값이 repr·str·오류에 드러나지 않게 감싼다."""

    __slots__ = ("_key",)

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_SECRET_BYTES:
            raise LinkError("secret", detail=f"{MIN_SECRET_BYTES}바이트 이상이어야 합니다")
        self._key = bytes(key)

    @classmethod
    def from_text(cls, text: str) -> "Secret":
        if not isinstance(text, str):
            raise LinkError("secret", detail="문자열이 아닙니다")
        return cls(text.strip().encode("utf-8"))

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pickle로 값이 새지 않게 한다
        raise TypeError("Secret은 직렬화하지 않습니다")

    def _mac(self, message: bytes) -> bytes:
        return hmac.new(self._key, message, hashlib.sha256).digest()

    def same_as(self, other: "Secret") -> bool:
        """두 비밀이 같은 값인가(상수 시간 비교). 플랫폼마다 다른 비밀을 쓰는지 허브가 확인할 때 쓴다."""
        return hmac.compare_digest(self._key, other._key)


def _canonical(version: int, direction: str, platform: str, method: str, path: str, ts: int, request_id: str,
               body: bytes, reply: bool) -> bytes:
    if type(version) is not int or version < 1:
        raise LinkError("type", "link_version", "int")
    if direction not in DIRECTIONS:
        raise LinkError("direction")
    if not isinstance(platform, str) or not _PLATFORM.match(platform):
        raise LinkError("platform")
    if not isinstance(method, str) or not _METHOD.match(method):
        raise LinkError("method")
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 2048 or any(c in path for c in "\r\n\0"):
        raise LinkError("path")
    if type(ts) is not int or ts <= 0:
        raise LinkError("time")
    if not isinstance(request_id, str) or not _REQUEST_ID.match(request_id):
        raise LinkError("request_id")
    if not isinstance(body, (bytes, bytearray)):
        raise LinkError("body")
    lines = ("vr-link", str(version), "reply" if reply else "request", direction, platform, method, path, str(ts), request_id,
             hashlib.sha256(bytes(body)).hexdigest())
    return "\n".join(lines).encode("utf-8")


def sign(secret: Secret, *, direction: str, platform: str, method: str, path: str, ts: int, request_id: str,
         body: bytes = b"", version: int = LINK_VERSION, reply: bool = False) -> str:
    """제어 요청 또는 답(reply=True)의 서명 값. path에는 질의 문자열까지 넣는다. method는 대문자다.

    version은 요청이 머리글(`HEADER_VERSION`)로 밝히는 보낸 쪽의 판이다. 보낼 때는 주지 않는다(자기 판).
    """
    data = _canonical(version, direction, platform, method, path, ts, request_id, body, reply)
    return SIGNATURE_PREFIX + secret._mac(data).hex()


class OnceGuard:
    """받은 요청 번호를 허용 시간 동안 기억해 같은 요청을 다시 받지 않는다. 받는 쪽 프로세스마다 하나 둔다."""

    def __init__(self, window: int = SKEW_SECONDS, capacity: int = MAX_REMEMBERED) -> None:
        self.window = window
        self.capacity = capacity
        self._seen: dict[tuple[str, str, str], int] = {}
        self._lock = threading.Lock()

    def claim(self, direction: str, platform: str, request_id: str, ts: int, now: int) -> bool:
        """처음 보는 요청이면 기억하고 True. 이미 본 것이거나 기억할 자리가 없으면 False(받지 않는 쪽으로 실패한다)."""
        key = (direction, platform, request_id)
        with self._lock:
            # 시각 허용 범위가 ±window이므로 요청 시각에서 window가 지난 번호는 다시 와도 시각 검사에 걸린다
            expired = [k for k, t in self._seen.items() if t + self.window < now - self.window]
            for k in expired:
                del self._seen[k]
            if key in self._seen or len(self._seen) >= self.capacity:
                return False
            self._seen[key] = ts
            return True


def verify(secret: Secret, signature: Any, *, direction: str, platform: str, method: str, path: str, ts: Any,
           request_id: str, body: bytes = b"", version: Any, now: int, guard: OnceGuard, reply: bool = False) -> None:
    """서명·시각·재사용을 검사한다. 맞지 않으면 LinkError다(까닭: signature·time·reused와 형식 오류).

    version에는 요청이 머리글로 밝힌 판을 그대로 준다. 서명은 그 판으로 검사하고, 판이 이쪽과 같은지는 여기서 보지 않는다:
    판이 다른 상대의 요청도 진짜인지는 가려야 "판이 맞지 않는다"고 답할 수 있고, 상태 보고는 판이 달라도 받는다.
    판 비교는 서명을 통과한 뒤 `check_peer`가 한다.
    검사 순서: 형식 → 서명(상수 시간 비교) → 시각 → 재사용. 서명이 맞지 않은 요청은 번호를 기억하지 않는다.
    """
    if type(ts) is not int:
        raise LinkError("time")
    expected = sign(secret, direction=direction, platform=platform, method=method, path=path, ts=ts,
                    request_id=request_id, body=body, version=version, reply=reply)
    if not isinstance(signature, str) or not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
        raise LinkError("signature")
    if abs(now - ts) > SKEW_SECONDS:
        raise LinkError("time")
    if not guard.claim(direction, platform, request_id, ts, now):
        raise LinkError("reused")


# --- 넘김 서명 -----------------------------------------------------------------------------------------------
# 허브가 바깥 요청을 플랫폼으로 넘길 때 쓴다. 제어 접점의 서명과 재료의 첫 줄이 달라 서로 바꿔 쓸 수 없다.
# 재사용은 요청 번호를 기억하는 대신 허브의 기동 번호와 늘어나는 순번으로 막는다: 받는 쪽이 기억하는 양이
# 요청 수와 무관해, 로그인 없이 닿는 요청을 아무리 보내도 자리가 차지 않는다.

HEADER_IDENTITY = "X-VR-Link-Identity"
HEADER_BOOT = "X-VR-Link-Boot"
HEADER_SEQ = "X-VR-Link-Seq"   # 순번은 허브가 플랫폼마다 따로 센다(한 줄로 세면 다른 플랫폼의 요청이 창을 민다)
# 플랫폼이 넘겨받은 요청의 답에 싣는 머리글(허브만 읽고 바깥으로는 전하지 않는다)
HEADER_REFUSED = "X-VR-Link-Refused"  # 서명·시각·순번 때문에 받지 않았다(값은 까닭). 허브는 502로 바꾼다
HEADER_CHARGE = "X-VR-Link-Charge"    # 접근 키 요청을 실행했다: 허브가 차감할 한도의 종류(read·write)
HEADER_ROUTE = "X-VR-Link-Route"      # 접근 키 요청의 경로 꼴(값을 가린 것). 허브의 감사 기록에 쓴다

FORWARD_WINDOW = 65536   # 가장 큰 순번에서 이만큼 뒤까지 늦게 온 요청을 받는다
MAX_IDENTITY = 4096      # 신원 머리글 값의 글자 수 상한
MAX_SEQ = 2 ** 63 - 1

_BOOT = re.compile(r"([0-9]{10,20})\.[0-9a-f]{16,32}\Z")
_IDENTITY_TEXT = re.compile(r"[A-Za-z0-9_-]+\Z")
_PREFIX = re.compile(r"/p/[a-z][a-z0-9_]{0,31}\Z")


def new_boot(now_ns: int) -> str:
    """허브가 뜰 때 한 번 만드는 기동 번호: 시작 시각(나노초)과 난수. 시각이 큰 쪽이 더 새 기동이다."""
    return f"{now_ns}.{secrets.token_hex(8)}"


def boot_start(boot: Any) -> int | None:
    """기동 번호나 상태 보고 세대의 시작 시각(나노초). 꼴이 맞지 않으면 None이다."""
    match = _BOOT.match(boot) if isinstance(boot, str) else None
    return int(match.group(1)) if match is not None else None


def pack_identity(data: dict[str, Any]) -> str:
    """신원을 머리글 값 하나로 만든다(URL용 base64로 싼 JSON, 패딩 없음). 같은 내용은 같은 글이 된다."""
    clean = _identity(data)
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    text = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if len(text) > MAX_IDENTITY:
        raise LinkError("too_long", "identity")
    return text


def unpack_identity(text: Any) -> dict[str, Any]:
    """머리글 값에서 신원을 읽는다. 서명 검사를 통과한 값에만 쓴다. 맞지 않으면 LinkError다."""
    if not isinstance(text, str) or not 0 < len(text) <= MAX_IDENTITY or not _IDENTITY_TEXT.match(text):
        raise LinkError("identity")
    try:
        data = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError):
        raise LinkError("identity") from None
    return _identity(data)


_KEY_REQUIRED = ("key_id", "key_name", "key_prefix", "key_scope")
_KEY_ONLY = (*_KEY_REQUIRED, "key_extras", "wait_read_ms", "wait_write_ms")


def _identity(data: Any) -> dict[str, Any]:
    clean = IDENTITY.read(data)
    if not _PREFIX.match(clean["prefix"]):
        raise LinkError("format", "prefix")
    # 접근 키의 신원에는 키를 가리키는 값이 모두 있어야 하고(받는 쪽이 이름으로 기록하고 권한으로 판정한다),
    # 세션·보기 전용의 신원에는 키 필드가 없어야 한다(인증 수단과 권한이 어긋난 신원을 만들지 못하게)
    if clean["auth"] == "key":
        for name in _KEY_REQUIRED:
            if not clean.get(name):
                raise LinkError("missing", name)
    else:
        for name in _KEY_ONLY:
            if name in clean:
                raise LinkError("unexpected", name)
    return clean


# 넘기는 요청에서 바깥 요청의 것을 그대로 전하는 머리글(소문자). 허브는 이것만 보내고 값은 서명에 묶인다.
# 이 순서가 서명 대상의 꼴이다
FORWARD_HEADERS = ("accept", "accept-language", "accept-encoding", "content-type", "if-none-match", "if-modified-since",
                   "range", "if-range")


def _forward_headers(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """허용 머리글 값의 해시. 목록의 순서로 이름마다 한 줄이고, 없음(`-`)과 빈 값(길이 0)이 다르다.
    값은 길이를 앞에 적어 경계가 흔들리지 않는다. 같은 이름이 둘이면 LinkError다."""
    found: dict[str, bytes] = {}
    for raw_name, value in headers:
        name = bytes(raw_name).decode("latin-1").lower()
        if name in FORWARD_HEADERS:
            if name in found:
                raise LinkError("headers")
            found[name] = bytes(value)
    digest = hashlib.sha256()
    for name in FORWARD_HEADERS:
        kept = found.get(name)
        digest.update(name.encode("ascii") + (b":-" if kept is None else b":%d:%s" % (len(kept), kept)) + b"\n")
    return digest.hexdigest()


def _forward_canonical(version: int, platform: str, method: str, target: bytes, ts: int, boot: str, seq: int,
                       identity: str, body: bytes, headers: Iterable[tuple[bytes, bytes]]) -> bytes:
    if type(version) is not int or version < 1:
        raise LinkError("type", "link_version", "int")
    if not isinstance(platform, str) or not _PLATFORM.match(platform):
        raise LinkError("platform")
    if not isinstance(method, str) or not _METHOD.match(method):
        raise LinkError("method")
    # target은 플랫폼으로 실제 보낸 경로와 질의 문자열의 바이트다. 해시로 묶으므로 길이 한도가 없다
    if (not isinstance(target, (bytes, bytearray)) or not target.startswith(b"/")
            or any(c <= 0x20 or c == 0x7F for c in target)):
        raise LinkError("target")
    if type(ts) is not int or ts <= 0:
        raise LinkError("time")
    if not isinstance(boot, str) or not _BOOT.match(boot):
        raise LinkError("boot")
    if type(seq) is not int or not 1 <= seq <= MAX_SEQ:
        raise LinkError("seq")
    if not isinstance(identity, str) or not 0 < len(identity) <= MAX_IDENTITY or not _IDENTITY_TEXT.match(identity):
        raise LinkError("identity")
    if not isinstance(body, (bytes, bytearray)):
        raise LinkError("body")
    lines = ("vr-forward", str(version), platform, method, hashlib.sha256(bytes(target)).hexdigest(), str(ts), boot,
             str(seq), hashlib.sha256(identity.encode("ascii")).hexdigest(), hashlib.sha256(bytes(body)).hexdigest(),
             _forward_headers(headers))
    return "\n".join(lines).encode("utf-8")


def sign_forward(secret: Secret, *, platform: str, method: str, target: bytes, ts: int, boot: str, seq: int,
                 identity: str, headers: Iterable[tuple[bytes, bytes]], body: bytes = b"",
                 version: int = LINK_VERSION) -> str:
    """넘기는 요청 하나의 서명 값. target은 플랫폼으로 실제 보내는 경로와 질의 문자열(바이트), identity는 머리글 값 그대로다.
    headers는 실제로 보내는(받은) 요청의 머리글 전부를 준다. 그 가운데 `FORWARD_HEADERS`의 것만 묶는다."""
    return SIGNATURE_PREFIX + secret._mac(
        _forward_canonical(version, platform, method, target, ts, boot, seq, identity, body, headers)).hex()


def accept_from(started: float) -> int:
    """받는 프로세스가 뜬 시각(초)에서 재사용 거부의 `not_before`를 정한다. 서명의 시각은 초 단위라 뜬 초에 서명된 것은
    뜨기 전 것인지 가릴 수 없다. 그래서 다음 초부터 받는다(뜬 뒤 1초까지는 올바른 요청도 거부한다)."""
    return int(started) + 1


class ForwardGuard:
    """넘긴 요청을 한 번만 받는다. 받는 쪽(플랫폼) 프로세스에 하나 둔다.

    허브의 기동 번호 하나와, 그 안에서 가장 큰 순번·최근 `window`개의 받음 표시만 기억한다.
    `not_before`보다 앞서 서명된 요청은 받지 않는다(다시 뜨며 잃은 기억의 틈을 막는다). 뜬 시각에서 `accept_from`으로 정한다.
    """

    def __init__(self, not_before: int, window: int = FORWARD_WINDOW) -> None:
        self.not_before = not_before
        self.window = window
        self._mask = (1 << window) - 1
        self._boot: str | None = None
        self._start = 0
        self._max = 0
        self._bits = 0       # 비트 i = 순번 (가장 큰 순번 - i)를 받았다
        self._last_ts = 0
        self._lock = threading.Lock()

    def claim(self, boot: str, seq: int, ts: int, now: int) -> str | None:
        """받아도 되면 기억하고 None. 아니면 까닭: `reused`(받았거나 창보다 오래된 순번), `boot`(옛 기동 번호)."""
        match = _BOOT.match(boot) if isinstance(boot, str) else None
        if match is None:  # 서명 검사를 통과한 값만 오므로 여기 닿지 않는다. 닿더라도 받지 않는 쪽으로 끝낸다
            return "boot"
        start = int(match.group(1))
        with self._lock:
            if boot != self._boot:
                # 더 새 기동이면 갈아탄다. 시각이 더 이른 기동은 지금 기동의 마지막 요청이 시각 검사에 걸릴 만큼
                # 지난 뒤에만 받는다(허브 호스트의 시계가 뒤로 간 채 다시 뜬 경우. 그때는 옛 요청을 다시 보내도 시각에 걸린다)
                if self._boot is not None and start <= self._start and self._last_ts + 2 * SKEW_SECONDS >= now:
                    return "boot"
                self._boot, self._start, self._max, self._bits, self._last_ts = boot, start, 0, 0, 0
            if seq > self._max:
                ahead = seq - self._max
                # 창보다 멀리 건너뛰면 앞의 표시는 모두 창 밖이다(받는 쪽이 다시 뜬 뒤의 첫 요청은 허브가 그동안 센 만큼 건너뛴다)
                self._bits = 1 if ahead >= self.window else ((self._bits << ahead) | 1) & self._mask
                self._max = seq
            else:
                behind = self._max - seq
                if behind >= self.window or self._bits >> behind & 1:
                    return "reused"
                self._bits |= 1 << behind
            self._last_ts = max(self._last_ts, ts)
            return None


def verify_forward(secret: Secret, signature: Any, *, platform: str, method: str, target: bytes, ts: Any, boot: Any,
                   seq: Any, identity: Any, headers: Iterable[tuple[bytes, bytes]], body: bytes = b"", version: Any,
                   now: int, guard: ForwardGuard) -> None:
    """넘긴 요청의 서명·시각·재사용을 검사한다. 맞지 않으면 LinkError다(까닭: signature·time·reused·boot와 형식 오류).

    검사 순서: 형식 → 서명(상수 시간 비교) → 시각 → 재사용. 서명이나 시각이 맞지 않은 요청은 아무것도 기억하지 않는다.
    신원은 통과한 뒤에 `unpack_identity`로 읽는다.
    """
    if type(ts) is not int:
        raise LinkError("time")
    expected = sign_forward(secret, platform=platform, method=method, target=target, ts=ts, boot=boot, seq=seq,
                            identity=identity, headers=headers, body=body, version=version)
    if not isinstance(signature, str) or not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
        raise LinkError("signature")
    if abs(now - ts) > SKEW_SECONDS or ts < guard.not_before:
        raise LinkError("time")
    reason = guard.claim(boot, seq, ts, now)
    if reason is not None:
        raise LinkError(reason)
