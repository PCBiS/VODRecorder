"""텔레그램 알림 공용 규칙과 전송.

단독 알림기(`notify.py`)와 허브 알림기(`hub/notify.py`)가 같은 전송·형식·상한 검사를 함께 쓴다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Literal
from urllib.parse import urlsplit

import httpx

from .. import PROGRAM_NAME
from . import httpread, naming, secretstore

MAX_RESPONSE = 64 * 1024  # 텔레그램 응답 상한

# 이벤트 → (표시 이름, 필수 여부). 설정 키는 `notify_<이벤트>`다.
EVENTS: dict[str, tuple[str, bool]] = {
    "start_failed": ("녹화 시작 실패", True),
    "abnormal_end": ("비정상 종료", True),
    "timemachine_fallback": ("타임머신 실패, 일반 수신 전환", True),
    "codec_changed": ("녹화 중 영상 코덱 바뀜", True),
    "finalize_failed": ("마무리 실패", True),
    "disk_low": ("디스크 부족으로 녹화 거부", True),
    "cookie_expired": ("쿠키 만료", True),
    "record_start": ("녹화 시작", False),
    "record_end": ("녹화 종료", False),
    "user_stop": ("사용자 중지", False),
    "finalize_done": ("마무리 완료", False),
    "merge_done": ("합치기 완료", False),
    "merge_failed": ("합치기 실패", True),
}
REQUIRED_EVENTS: frozenset[str] = frozenset(name for name, (_, req) in EVENTS.items() if req)

QUEUE_MAX = 200
SEND_TIMEOUT = 10.0
RETRY_DELAYS: tuple[int, ...] = (2, 5, 15, 30)
RETRY_MAX_AGE = 120
FAILURE_TTL = 3600
NORMAL_TTL = 120
TARGET_QUIET = 60  # 수신처를 바꾼 뒤 새 알림을 쉬는 초

EXT_TEXT_MAX = 3500  # 텔레그램 한 메시지 4096자 안
EXT_TITLE_MAX = 80
EXT_KEY_MAX = 120
EXT_DEDUPE_MAX = 86400
EXT_QUEUE_SHARE = QUEUE_MAX // 2  # 대기열이 이만큼 차 있으면 확장 알림은 받지 않는다(중심부 알림 몫)
EXT_RATE: tuple[tuple[int, int], ...] = ((600, 20), (3600, 60))
EXT_LAST_MAX = 1000
EXT_RATE_MAX: tuple[tuple[int, int], ...] = ((600, 120), (3600, 600))

BUTTON_DATA = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
BUTTON_LABEL_MAX = 20
POLL_TIMEOUT = 25
POLL_RETRY = 10
POLL_CONFLICT = 60
_EXT_CTRL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")

TargetFn = Callable[[], tuple[str | None, str | None, str | None]]


@dataclass(frozen=True)
class SendResult:
    ok: bool
    detail: str
    retry: Literal["safe", "uncertain"] | None = None
    retry_after: int | None = None


class TargetWatch:
    """수신처(봇 토큰·chat_id)가 실제로 바뀌었는지 가른다. 지운 값은 기억해 두고 다음 값과 견준다.
    처음 설정하는 것은 바꾼 것이 아니다."""

    def __init__(self) -> None:
        self._seen: dict[str, str] = {}

    def changed(self, before: dict[str, str], after: dict[str, str]) -> bool:
        changed = False
        for key in ("bot_token", "chat_id"):
            old, new = before.get(key) or self._seen.get(key), after.get(key)
            if old or new:
                self._seen[key] = new or old or ""
            changed = changed or bool(old and new and old != new)
        return changed


def clean_control(text: str) -> str:
    return _EXT_CTRL.sub("", text)


def clean_button_label(label: str) -> str:
    return _EXT_CTRL.sub("", str(label)).strip()[:BUTTON_LABEL_MAX] or "확인"


def build_core_body(channel: str = "", reason: str = "", file: str = "") -> str:
    lines: list[str] = []
    if channel:
        lines.append(f"채널: {channel}")
    if reason:
        lines.append(f"사유: {reason}")
    if file:
        lines.append(f"파일: {file}")
    return "\n".join(lines)[:EXT_TEXT_MAX]


def build_text(event: str, channel: str = "", reason: str = "", file: str = "") -> str:
    """이벤트 이름, 채널 이름, 사유, 파일 이름만 넣는다."""
    lines = [f"[{PROGRAM_NAME}] {EVENTS.get(event, (event, False))[0]}"]
    body = build_core_body(channel, reason, file)
    if body:
        lines.append(body)
    return "\n".join(lines)[:EXT_TEXT_MAX]


def build_ext_text(title: str, body: str) -> str:
    """첫 줄은 [프로그램 이름] 제목, 그다음 본문. 넘치면 끝을 자르고 …를 붙인다."""
    head = f"[{PROGRAM_NAME}] {_EXT_CTRL.sub('', str(title)).strip()[:EXT_TITLE_MAX]}"
    body_text = _EXT_CTRL.sub("", str(body or "")).strip()
    text = f"{head}\n{body_text}" if body_text else head
    return text if len(text) <= EXT_TEXT_MAX else text[:EXT_TEXT_MAX - 1] + "…"


def build_hub_text(title: str, body: str, *, platform_label: str = "") -> str:
    """허브에서 플랫폼 표시 이름을 붙여 텔레그램 본문을 만든다."""
    clean_title = _EXT_CTRL.sub("", str(title)).strip()[:300]
    clean_body = _EXT_CTRL.sub("", str(body or "")).strip()
    label = _EXT_CTRL.sub("", str(platform_label)).strip()[:40]
    head = f"[{PROGRAM_NAME}] [{label}] {clean_title}" if label else f"[{PROGRAM_NAME}] {clean_title}"
    text = f"{head}\n{clean_body}" if clean_body else head
    return text if len(text) <= EXT_TEXT_MAX else text[:EXT_TEXT_MAX - 1] + "…"


def append_late_timestamp(text: str, created_epoch: float) -> str:
    """2분 넘게 늦게 처음 보내는 글에 생긴 시각(KST)을 붙인다."""
    stamp = datetime.fromtimestamp(created_epoch, naming.KST).strftime("%Y-%m-%d %H:%M:%S")
    suffix = f"\n발생 시각: {stamp} KST"
    if len(text) + len(suffix) <= EXT_TEXT_MAX:
        return text + suffix
    keep = max(0, EXT_TEXT_MAX - len(suffix) - 1)
    return text[:keep] + "…" + suffix


def apply_notify_label(text: str, notify_label: str) -> str:
    head = f"[{PROGRAM_NAME}]"
    if notify_label and text.startswith(head):
        return f"[{PROGRAM_NAME} · {notify_label}]" + text[len(head):]
    return text


def check_rate(rate: Iterable[tuple[int, int]] | None) -> tuple[tuple[int, int], ...]:
    """확장이 정한 상한. 없으면 기본(EXT_RATE). 창은 기본과 같은 것만, 건수는 기본 이상 최대 이하."""
    if rate is None:
        return EXT_RATE
    checked = tuple((int(w), int(n)) for w, n in rate)
    limits = dict(EXT_RATE_MAX)
    if [w for w, _ in checked] != [w for w, _ in EXT_RATE] or not all(
            dict(EXT_RATE)[w] <= n <= limits[w] for w, n in checked):
        raise ValueError("rate")
    return checked


def check_target(telegram_path: Path, api_base: str, allow_http: bool) -> tuple[str | None, str | None, str | None]:
    """(토큰, chat_id, 문제). 허용한 알림 호스트가 아니면 문제를 돌려준다."""
    secret = secretstore.telegram_load(telegram_path)
    token, chat_id = secret.get("bot_token"), secret.get("chat_id")
    if not token or not chat_id:
        return None, None, "봇 토큰이나 chat_id가 없습니다"
    parts = urlsplit(api_base)
    official = parts.scheme == "https" and parts.hostname == "api.telegram.org"
    local_test = allow_http and parts.hostname in ("127.0.0.1", "localhost")
    if not (official or local_test):
        return None, None, "허용하지 않는 알림 호스트입니다"
    return str(token), str(chat_id), None


def configured(telegram_path: Path) -> dict[str, bool]:
    secret = secretstore.telegram_load(telegram_path)
    return {"bot_token": bool(secret.get("bot_token")), "chat_id": bool(secret.get("chat_id"))}


def is_configured(telegram_path: Path) -> bool:
    info = configured(telegram_path)
    return info["bot_token"] and info["chat_id"]


async def send_once(client: httpx.AsyncClient, *, telegram_path: Path, api_base: str, allow_http: bool,
                    notify_label: str, text: str, markup: dict[str, Any] | None = None,
                    target_fn: TargetFn | None = None,
                    request_fn: Callable[..., Any] = httpread.aget) -> SendResult:
    """텔레그램 sendMessage 한 번. 비밀 파일 읽기는 작업 스레드에서 한다."""
    reader = target_fn or (lambda: check_target(telegram_path, api_base, allow_http))
    token, chat_id, problem = await asyncio.to_thread(reader)
    if problem or not token or not chat_id:
        return SendResult(False, problem or "봇 토큰이나 chat_id가 없습니다")
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": apply_notify_label(text, notify_label),
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    try:
        resp = await request_fn(client, f"{api_base}/bot{token}/sendMessage", MAX_RESPONSE, method="POST", json=payload)
    except httpx.HTTPError as e:
        retry: Literal["safe", "uncertain"] = (
            "safe" if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) else "uncertain"
        )
        return SendResult(False, f"요청 오류 {type(e).__name__}", retry)
    status = resp.status_code
    if status == 200:
        return SendResult(True, "전송했습니다")
    detail = f"HTTP {status}"
    if status == 429:
        try:
            seconds = resp.json()["parameters"]["retry_after"]
        except (ValueError, KeyError, TypeError):
            seconds = None
        wait = min(seconds, 60) if type(seconds) is int and seconds >= 0 else None
        return SendResult(False, detail, "safe", wait)
    return SendResult(False, detail, "safe" if 500 <= status < 600 else None)


async def send_test(client: httpx.AsyncClient, *, telegram_path: Path, api_base: str, allow_http: bool,
                    notify_label: str, target_fn: TargetFn | None = None,
                    request_fn: Callable[..., Any] = httpread.aget) -> tuple[bool, str]:
    """이벤트 스위치와 중복 억제를 무시하고 한 번 보낸다."""
    result = await send_once(
        client, telegram_path=telegram_path, api_base=api_base, allow_http=allow_http, notify_label=notify_label,
        text=f"[{PROGRAM_NAME}] 테스트 알림\n알림 설정이 동작합니다", target_fn=target_fn, request_fn=request_fn,
    )
    return result.ok, result.detail


async def get_updates(client: httpx.AsyncClient, api_base: str, token: str, offset: int | None,
                      timeout: int = POLL_TIMEOUT, request_fn: Callable[..., Any] = httpread.aget) -> httpx.Response:
    body: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["callback_query"], "limit": 20}
    if offset is not None:
        body["offset"] = offset
    return await request_fn(client, f"{api_base}/bot{token}/getUpdates", MAX_RESPONSE, method="POST", json=body)


async def answer_callback(client: httpx.AsyncClient, api_base: str, token: str, query_id: str, text: str,
                          request_fn: Callable[..., Any] = httpread.aget) -> bool:
    try:
        resp = await request_fn(client, f"{api_base}/bot{token}/answerCallbackQuery", MAX_RESPONSE, method="POST",
                                json={"callback_query_id": query_id, "text": text})
        return bool(resp.status_code == 200)
    except httpx.HTTPError:
        return False


async def clear_markup(client: httpx.AsyncClient, api_base: str, token: str, chat_id: str, message_id: int,
                       request_fn: Callable[..., Any] = httpread.aget) -> bool:
    try:
        resp = await request_fn(client, f"{api_base}/bot{token}/editMessageReplyMarkup", MAX_RESPONSE, method="POST",
                                json={"chat_id": chat_id, "message_id": message_id,
                                      "reply_markup": {"inline_keyboard": []}})
        return bool(resp.status_code == 200)
    except httpx.HTTPError:
        return False
