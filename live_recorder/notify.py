"""텔레그램 알림.

전송은 따로 도는 작업 하나가 대기열에서 꺼내 보낸다. 녹화 감시와 마무리는
`notify()`로 대기열에 넣기만 하고 기다리지 않는다.
확장 알림은 `notify_ext()`로 넣는다. 어느 스레드에서 불러도 되고, 중심부 알림 몫을 남기도록
대기열 절반과 확장별 상한을 둔다. 확장은 자기 상한을 기본보다 높게 정할 수 있다.
확장 알림에는 단추 하나를 붙일 수 있다. 단추를 받겠다고 한 확장이 있을 때만 `getUpdates`로 누름을 받는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Callable, Literal
from urllib.parse import urlsplit

import httpx

from .core import httpread

MAX_RESPONSE = 64 * 1024  # 텔레그램 응답 상한

from . import PROGRAM_NAME
from .core import secretstore
from .core.config import AppConfig, Settings

log = logging.getLogger("live_recorder.notify")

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
QUEUE_MAX = 200
SEND_TIMEOUT = 10.0
RETRY_DELAYS = (2, 5, 15, 30)
RETRY_MAX_AGE = 120

# 확장 알림
EXT_TEXT_MAX = 3500  # build_text와 같은 상한(텔레그램 한 메시지 4096자 안)
EXT_TITLE_MAX = 80
EXT_KEY_MAX = 120
EXT_DEDUPE_MAX = 86400
EXT_QUEUE_SHARE = QUEUE_MAX // 2  # 대기열이 이만큼 차 있으면 확장 알림은 받지 않는다(중심부 알림 몫)
EXT_RATE: tuple[tuple[int, int], ...] = ((600, 20), (3600, 60))  # (창 초, 건수). 확장 하나가 보낼 수 있는 양
EXT_LAST_MAX = 1000  # 억제 시각 표가 이보다 커지면 오래된 항목을 지운다
EXT_RATE_MAX = ((600, 120), (3600, 600))  # 확장이 정할 수 있는 상한의 최대(창마다)
# 확장 알림 단추
BUTTON_DATA = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")  # 확장이 주는 값. callback_data는 "확장|값"이고 64바이트 안이다
BUTTON_LABEL_MAX = 20
POLL_TIMEOUT = 25  # getUpdates 긴 폴링(초)
POLL_RETRY = 10  # 오류 뒤 다시 묻기까지(초)
POLL_CONFLICT = 60  # 다른 곳이 같은 봇의 갱신을 받고 있을 때(409) 다시 묻기까지(초)
_EXT_CTRL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")  # 줄바꿈(\n)만 남긴다


@dataclass
class Message:
    event: str
    text: str
    ext_key: tuple[str, str] | None = None  # 확장 알림의 억제 키(넣지 못하면 억제 시각을 되돌린다)
    markup: dict | None = None  # 단추(inline_keyboard)
    queued_at: float = field(default_factory=lambda: time.monotonic())
    core_key: tuple[str, str] | None = None
    on_result: Callable[[bool], None] | None = None


@dataclass(frozen=True)
class SendResult:
    ok: bool
    detail: str
    retry: Literal["safe", "uncertain"] | None = None
    retry_after: int | None = None


def build_text(event: str, channel: str = "", reason: str = "", file: str = "") -> str:
    """이벤트 이름, 채널 이름, 사유, 파일 이름만 넣는다."""
    lines = [f"[{PROGRAM_NAME}] {EVENTS.get(event, (event, False))[0]}"]
    if channel:
        lines.append(f"채널: {channel}")
    if reason:
        lines.append(f"사유: {reason}")
    if file:
        lines.append(f"파일: {file}")
    return "\n".join(lines)[:3500]


def build_ext_text(title: str, body: str) -> str:
    """첫 줄은 [프로그램 이름] 제목, 그다음 본문. 넘치면 끝을 자르고 …를 붙인다."""
    head = f"[{PROGRAM_NAME}] {_EXT_CTRL.sub('', str(title)).strip()[:EXT_TITLE_MAX]}"
    body = _EXT_CTRL.sub("", str(body or "")).strip()
    text = f"{head}\n{body}" if body else head
    return text if len(text) <= EXT_TEXT_MAX else text[:EXT_TEXT_MAX - 1] + "…"


def check_rate(rate) -> tuple[tuple[int, int], ...]:
    """확장이 정한 상한. 없으면 기본(EXT_RATE). 창은 기본과 같은 것만, 건수는 기본 이상 최대 이하."""
    if rate is None:
        return EXT_RATE
    rate = tuple((int(w), int(n)) for w, n in rate)
    limits = dict(EXT_RATE_MAX)
    if [w for w, _ in rate] != [w for w, _ in EXT_RATE] or not all(
            dict(EXT_RATE)[w] <= n <= limits[w] for w, n in rate):
        raise ValueError("rate")
    return rate


class Notifier:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self._queue: asyncio.Queue[Message] = asyncio.Queue(QUEUE_MAX)
        self._last: dict[tuple[str, str], float] = {}
        self._task: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None
        self.sent = 0
        self.failed = 0
        # 확장 알림 상태. 여러 스레드에서 오므로 잠금 아래에서만 바꾼다
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ext_last: dict[tuple[str, str], float] = {}
        self._ext_sent: defaultdict[str, deque[float]] = defaultdict(lambda: deque(maxlen=EXT_RATE_MAX[-1][1]))
        self._ext_limit_logged: dict[tuple[str, int], bool] = {}  # (확장, 창) → 이번 넘침을 로그로 남겼는지
        self.ext_limited: defaultdict[str, int] = defaultdict(int)  # 확장별 상한을 넘어 버린 수
        self._ext_lock = threading.Lock()
        # 단추 누름을 받을 확장 → 처리 함수(값 → 답할 글). 하나라도 있으면 getUpdates를 돈다
        self._buttons: dict[str, Callable[[str], str | None]] = {}
        self._poll_task: asyncio.Task | None = None
        self._poll_client: httpx.AsyncClient | None = None
        self.button_presses = 0

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(SEND_TIMEOUT, connect=5.0), follow_redirects=False)
        self._task = asyncio.create_task(self._run(), name="notifier")
        self._ensure_poll()

    async def stop(self) -> None:
        self._loop = None  # 멈추는 동안 넘겨받은 확장 알림도 버린다
        tasks = [t for t in (self._task, self._poll_task) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        while not self._queue.empty():
            self._clear_dedupe(self._queue.get_nowait())
        self._poll_task = None
        for client in (self._client, self._poll_client):
            if client:
                await client.aclose()
        self._poll_client = None

    def notify(self, settings: Settings, event: str, channel_id: str = "", channel: str = "", reason: str = "",
               file: str = "") -> bool:
        """대기열에 넣고 바로 돌아온다. 절대 기다리거나 예외를 내지 않는다."""
        try:
            if not settings.notify_enabled or not getattr(settings, f"notify_{event}", False):
                return False
            now = time.monotonic()
            window = settings.notify_dedupe_seconds
            key = (event, channel_id)
            if window > 0 and key in self._last and now - self._last[key] < window:
                return False
            self._queue.put_nowait(Message(event, build_text(event, channel, reason, file),
                                          queued_at=now, core_key=key))
            self._last[key] = now
            return True
        except asyncio.QueueFull:
            log.warning("알림 대기열이 가득 차 버렸다", extra={"event": "notify_dropped", "notify_event": event})
            return False
        except Exception as e:  # noqa: BLE001 - 알림 때문에 녹화가 멈추면 안 된다
            log.warning("알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return False

    def notify_ext(self, settings: Settings, owner: str, title: str, body: str = "", key: str = "",
                   dedupe_seconds: int = 0, rate: tuple[tuple[int, int], ...] | None = None,
                   button: tuple[str, str] | None = None,
                   on_result: Callable[[bool], None] | None = None) -> str:
        """확장 알림. 어느 스레드에서 불러도 된다. 기다리거나 예외를 내지 않는다.
        돌려주는 값: queued(넣음·넣기로 함), off(알림 꺼짐·멈춤), repeat(억제 시간 안), full(대기열 절반 넘음·가득),
        limited(확장별 상한 넘음), error. queued의 최종 결과만 작업 스레드에서 on_result로 넘긴다."""
        try:
            if not settings.notify_enabled:
                return "off"
            if isinstance(dedupe_seconds, bool) or not isinstance(dedupe_seconds, int) \
                    or not 0 <= dedupe_seconds <= EXT_DEDUPE_MAX:
                return "error"
            rate = check_rate(rate)
            markup = None
            if button is not None:
                label, data = button
                if not isinstance(label, str) or not isinstance(data, str) or not BUTTON_DATA.fullmatch(data):
                    return "error"
                if str(owner) in self._buttons:  # 누름을 받는 확장만 단추를 붙인다(받지 않으면 글만 보낸다)
                    label = _EXT_CTRL.sub("", label).strip()[:BUTTON_LABEL_MAX] or "확인"
                    markup = {"inline_keyboard": [[{"text": label, "callback_data": f"{owner}|{data}"}]]}
            loop = self._loop
            if loop is None or loop.is_closed():
                return "off"  # 멈춘 뒤에는 억제 시각을 남기지 않는다(못 보낸 알림이 억제를 걸지 않게)
            if self._queue.qsize() >= EXT_QUEUE_SHARE:
                return "full"  # 중심부 알림 몫을 남긴다. 억제 시각은 남기지 않는다
            owner = str(owner)
            text = build_ext_text(title, body)
            k, now = (owner, str(key)[:EXT_KEY_MAX]), time.monotonic()
            with self._ext_lock:
                if not self._ext_rate_ok(owner, now, rate):
                    self.ext_limited[owner] += 1
                    return "limited"
                if dedupe_seconds:
                    last = self._ext_last.get(k)
                    if last is not None and now - last < dedupe_seconds:
                        return "repeat"
                    self._ext_last[k] = now
                    self._ext_prune(now)
                self._ext_sent[owner].append(now)
            msg = Message(f"ext:{owner}", text, ext_key=k if dedupe_seconds else None, markup=markup,
                          queued_at=now, on_result=on_result)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                return self._put_ext(msg)
            try:
                loop.call_soon_threadsafe(self._put_ext, msg, loop)
            except RuntimeError:
                self._clear_dedupe(msg)
                return "off"
            return "queued"  # 다른 스레드에서는 가득 참을 여기서 알 수 없다(_put_ext가 로그를 남기고 억제 시각을 되돌린다)
        except Exception as e:  # noqa: BLE001 - 알림 때문에 부른 쪽이 멈추면 안 된다
            log.warning("확장 알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return "error"

    def _ext_rate_ok(self, owner: str, now: float, rate: tuple[tuple[int, int], ...] = EXT_RATE) -> bool:
        """확장별 상한(EXT_RATE, 확장이 정했으면 그 값). 잠금 아래에서 부른다. 넘으면 창마다 한 번만 로그를 남긴다."""
        sent = self._ext_sent[owner]
        horizon = max(w for w, _ in rate)
        while sent and now - sent[0] >= horizon:
            sent.popleft()
        ok = True
        for window, limit in rate:
            count = sum(1 for t in sent if now - t < window)
            if count >= limit:
                ok = False
                if not self._ext_limit_logged.get((owner, window)):
                    self._ext_limit_logged[(owner, window)] = True
                    log.warning("확장 알림 상한을 넘어 버렸다: %d초에 %d건", window, limit,
                                extra={"event": "notify_limited", "notify_event": f"ext:{owner}"})
            else:
                self._ext_limit_logged[(owner, window)] = False
        return ok

    def _ext_prune(self, now: float) -> None:
        """억제 시각 표가 커지면 억제 시간 상한보다 오래된 항목을 지운다. 잠금 아래에서 부른다."""
        if len(self._ext_last) <= EXT_LAST_MAX:
            return
        for k in [k for k, t in self._ext_last.items() if now - t >= EXT_DEDUPE_MAX]:
            del self._ext_last[k]

    def _clear_dedupe(self, msg: Message) -> None:
        if msg.ext_key is not None:
            with self._ext_lock:
                if self._ext_last.get(msg.ext_key) == msg.queued_at:
                    del self._ext_last[msg.ext_key]
        if msg.core_key is not None and self._last.get(msg.core_key) == msg.queued_at:
            del self._last[msg.core_key]

    def _put_ext(self, msg: Message, scheduled_loop: asyncio.AbstractEventLoop | None = None) -> str:
        if scheduled_loop is not None and scheduled_loop is not self._loop:
            self._clear_dedupe(msg)
            return "off"
        try:
            self._queue.put_nowait(msg)
            return "queued"
        except asyncio.QueueFull:
            self._clear_dedupe(msg)
            log.warning("알림 대기열이 가득 차 버렸다", extra={"event": "notify_dropped", "notify_event": msg.event})
            if scheduled_loop is not None:
                self._report_result(msg, False)
            return "full"

    def _report_result(self, msg: Message, ok: bool) -> None:
        if msg.on_result is not None:
            asyncio.get_running_loop().run_in_executor(None, self._call_result, msg.on_result, ok)

    @staticmethod
    def _call_result(callback: Callable[[bool], None], ok: bool) -> None:
        try:
            callback(ok)
        except Exception as e:  # noqa: BLE001
            log.warning("알림 결과 전달 실패: %s", type(e).__name__, extra={"event": "notify_error"})

    async def _run(self) -> None:
        while True:
            msg = await self._queue.get()
            result = await self._attempt(msg.text, msg.markup)
            retried_uncertain = False
            for attempt, delay in enumerate(RETRY_DELAYS, 1):
                if result.retry is None or (result.retry == "uncertain" and retried_uncertain):
                    break
                wait = delay if result.retry_after is None else result.retry_after
                if time.monotonic() - msg.queued_at + wait > RETRY_MAX_AGE:
                    break
                log.info("알림 재시도 (시도 %d): %s", attempt, result.detail,
                         extra={"event": "notify_retry", "notify_event": msg.event, "attempt": attempt})
                retried_uncertain |= result.retry == "uncertain"
                await asyncio.sleep(wait)
                if time.monotonic() - msg.queued_at > RETRY_MAX_AGE:
                    break
                result = await self._attempt(msg.text, msg.markup)
            if result.ok:
                self.sent += 1
            else:
                self.failed += 1
                self._clear_dedupe(msg)
                # 주소(토큰 포함)는 찍지 않는다
                log.warning("알림 전송 실패: %s", result.detail,
                            extra={"event": "notify_failed", "notify_event": msg.event})
            self._report_result(msg, result.ok)

    def _target(self) -> tuple[str | None, str | None, str | None]:
        """(토큰, chat_id, 문제). 허용한 알림 호스트가 아니면 문제를 돌려준다."""
        secret = secretstore.telegram_load(self.cfg.telegram_path)
        token, chat_id = secret.get("bot_token"), secret.get("chat_id")
        if not token or not chat_id:
            return None, None, "봇 토큰이나 chat_id가 없습니다"
        parts = urlsplit(self.cfg.telegram_api_base)
        official = parts.scheme == "https" and parts.hostname == "api.telegram.org"
        local_test = self.cfg.allow_http and parts.hostname in ("127.0.0.1", "localhost")
        if not (official or local_test):
            return None, None, "허용하지 않는 알림 호스트"
        return token, str(chat_id), None

    async def send(self, text: str, markup: dict | None = None) -> tuple[bool, str]:
        """한 번 보낸다. (성공 여부, 토큰 없는 설명)."""
        result = await self._send_once(text, markup)
        return result.ok, result.detail

    async def _attempt(self, text: str, markup: dict | None) -> SendResult:
        """대기열 작업의 전송. 비밀 파일을 읽지 못하는 등 뜻밖의 오류도 실패로 돌려 작업이 끝나지 않게 한다."""
        try:
            return await self._send_once(text, markup)
        except Exception as e:  # noqa: BLE001 - 작업이 끝나면 다시 시작할 때까지 모든 알림이 멈춘다
            return SendResult(False, f"내부 오류 {type(e).__name__}", "safe")

    async def _send_once(self, text: str, markup: dict | None) -> SendResult:
        token, chat_id, problem = await asyncio.to_thread(self._target)
        if problem:
            return SendResult(False, problem)
        base = self.cfg.telegram_api_base
        assert self._client is not None
        head = f"[{PROGRAM_NAME}]"
        if self.cfg.notify_label and text.startswith(head):
            text = f"[{PROGRAM_NAME} · {self.cfg.notify_label}]" + text[len(head):]
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if markup:
            payload["reply_markup"] = markup
        try:
            resp = await httpread.aget(self._client, f"{base}/bot{token}/sendMessage", MAX_RESPONSE, method="POST",
                                       json=payload)
        except httpx.HTTPError as e:
            retry = "safe" if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) else "uncertain"
            # 예외 문장에는 주소가 들어갈 수 있어 형식 이름만 쓴다
            return SendResult(False, f"요청 오류 {type(e).__name__}", retry)
        status = resp.status_code
        if status == 200:
            return SendResult(True, "전송함")
        detail = f"HTTP {status}"
        if status == 429:
            try:
                seconds = resp.json()["parameters"]["retry_after"]
            except (ValueError, KeyError, TypeError):
                seconds = None
            wait = min(seconds, 60) if type(seconds) is int and seconds >= 0 else None
            return SendResult(False, detail, "safe", wait)
        return SendResult(False, detail, "safe" if 500 <= status < 600 else None)

    async def send_test(self) -> tuple[bool, str]:
        """이벤트 스위치와 중복 억제를 무시하고 한 번 보낸다."""
        return await self.send(f"[{PROGRAM_NAME}] 테스트 알림\n알림 설정이 동작합니다")

    # ---- 단추 누름 받기 ----
    def set_button_handler(self, owner: str, handler: Callable[[str], str | None] | None) -> None:
        """확장이 단추 누름을 받기 시작하거나(처리 함수) 그만둔다(None). 누름은 처리 함수에 값만 넘기고, 돌려준 글로 답한다.
        처리 함수는 작업 스레드에서 불린다. 받는 확장이 하나도 없으면 getUpdates를 돌지 않는다."""
        if handler is None:
            self._buttons.pop(owner, None)
        else:
            self._buttons[owner] = handler
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._ensure_poll()
        else:
            loop.call_soon_threadsafe(self._ensure_poll)

    def _ensure_poll(self) -> None:
        if self._buttons and (self._poll_task is None or self._poll_task.done()):
            self._poll_task = asyncio.create_task(self._poll(), name="notifier-buttons")

    async def _poll(self) -> None:
        if self._poll_client is None:
            self._poll_client = httpx.AsyncClient(timeout=httpx.Timeout(POLL_TIMEOUT + 10, connect=5.0),
                                                  follow_redirects=False)
        offset = None
        state = None  # 마지막으로 로그에 남긴 상태(바뀔 때만 남긴다)
        while self._buttons:
            try:
                token, chat_id, problem = await asyncio.to_thread(self._target)
            except Exception:  # noqa: BLE001 - 비밀 파일이 깨졌어도 다시 묻는다
                token, chat_id, problem = None, None, "secret"
            wait, result = 0, "ok"
            if problem:
                wait, result = POLL_CONFLICT, "unconfigured"
            else:
                body = {"timeout": POLL_TIMEOUT, "allowed_updates": ["callback_query"], "limit": 20}
                if offset is not None:
                    body["offset"] = offset
                try:
                    resp = await httpread.aget(self._poll_client, f"{self.cfg.telegram_api_base}/bot{token}/getUpdates",
                                               MAX_RESPONSE, method="POST", json=body)
                    if resp.status_code == 409:
                        wait, result = POLL_CONFLICT, "conflict"  # 다른 곳이 같은 봇의 갱신을 받고 있다(웹훅 포함)
                    elif resp.status_code != 200:
                        wait, result = POLL_RETRY, f"http_{resp.status_code}"
                    else:
                        for update in json.loads(resp.content).get("result") or []:
                            if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                                offset = update["update_id"] + 1
                                await self._press(token, chat_id, update.get("callback_query"))
                except Exception as e:  # noqa: BLE001 - 받기 고장이 알림 보내기를 멈추지 않게 한다
                    wait, result = POLL_RETRY, type(e).__name__  # 예외 문장에는 주소(토큰)가 들 수 있다
            if result != state:
                level = logging.INFO if result == "ok" else logging.WARNING
                log.log(level, "알림 단추 받기: %s", result, extra={"event": "notify_buttons", "result": result})
                state = result
            if wait:
                await asyncio.sleep(wait)

    async def _press(self, token: str, chat_id: str, query) -> None:
        """누름 하나. 설정한 chat_id의 대화에서 온 것만 받는다. 답하기·단추 지우기 실패는 넘어간다."""
        if not isinstance(query, dict) or not isinstance(query.get("id"), str):
            return
        message = query.get("message") if isinstance(query.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        data = query.get("data") if isinstance(query.get("data"), str) else ""
        owner, _, value = data.partition("|")
        handler = self._buttons.get(owner)
        text = "처리할 수 없는 단추입니다"
        ok = False
        if str(chat.get("id")) != chat_id:
            text, result = "", "other_chat"
        elif handler is None or not BUTTON_DATA.fullmatch(value):
            result = "unknown"
        else:
            try:
                answer = await asyncio.to_thread(handler, value)
                text, ok, result = (answer or "확인했습니다")[:190], True, "handled"
            except Exception as e:  # noqa: BLE001 - 확장 오류가 알림을 멈추지 않게 한다
                result = "handler_" + type(e).__name__
        self.button_presses += 1
        log.info("알림 단추 누름: %s", result, extra={"event": "notify_button", "result": result,
                                                    "notify_event": f"ext:{owner}" if owner in self._buttons else None})
        base = f"{self.cfg.telegram_api_base}/bot{token}"
        assert self._poll_client is not None
        try:
            await httpread.aget(self._poll_client, base + "/answerCallbackQuery", MAX_RESPONSE, method="POST",
                                json={"callback_query_id": query["id"], "text": text})
            if ok and isinstance(message.get("message_id"), int):
                await httpread.aget(self._poll_client, base + "/editMessageReplyMarkup", MAX_RESPONSE, method="POST",
                                    json={"chat_id": chat_id, "message_id": message["message_id"],
                                          "reply_markup": {"inline_keyboard": []}})
        except httpx.HTTPError:
            pass

    def configured(self) -> dict[str, bool]:
        secret = secretstore.telegram_load(self.cfg.telegram_path)
        return {"bot_token": bool(secret.get("bot_token")), "chat_id": bool(secret.get("chat_id"))}
