"""텔레그램 알림.

전송은 따로 도는 작업 하나가 대기열에서 꺼내 보낸다. 녹화 감시와 마무리는
`notify()`로 대기열에 넣기만 하고 기다리지 않는다.
확장 알림은 `notify_ext()`로 넣는다. 어느 스레드에서 불러도 되고, 중심부 알림 몫을 남기도록
대기열 절반과 확장별 상한을 둔다.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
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

# 확장 알림
EXT_TEXT_MAX = 3500  # build_text와 같은 상한(텔레그램 한 메시지 4096자 안)
EXT_TITLE_MAX = 80
EXT_KEY_MAX = 120
EXT_DEDUPE_MAX = 86400
EXT_QUEUE_SHARE = QUEUE_MAX // 2  # 대기열이 이만큼 차 있으면 확장 알림은 받지 않는다(중심부 알림 몫)
EXT_RATE: tuple[tuple[int, int], ...] = ((600, 20), (3600, 60))  # (창 초, 건수). 확장 하나가 보낼 수 있는 양
EXT_LAST_MAX = 1000  # 억제 시각 표가 이보다 커지면 오래된 항목을 지운다
_EXT_CTRL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")  # 줄바꿈(\n)만 남긴다


@dataclass
class Message:
    event: str
    text: str
    ext_key: tuple[str, str] | None = None  # 확장 알림의 억제 키(넣지 못하면 억제 시각을 되돌린다)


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
        self._ext_sent: defaultdict[str, deque[float]] = defaultdict(lambda: deque(maxlen=EXT_RATE[-1][1]))
        self._ext_limit_logged: dict[tuple[str, int], bool] = {}  # (확장, 창) → 이번 넘침을 로그로 남겼는지
        self.ext_limited: defaultdict[str, int] = defaultdict(int)  # 확장별 상한을 넘어 버린 수
        self._ext_lock = threading.Lock()

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(SEND_TIMEOUT, connect=5.0), follow_redirects=False)
        self._task = asyncio.create_task(self._run(), name="notifier")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._client:
            await self._client.aclose()
        self._loop = None  # 멈춘 뒤 온 확장 알림은 off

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
            self._last[key] = now
            self._queue.put_nowait(Message(event, build_text(event, channel, reason, file)))
            return True
        except asyncio.QueueFull:
            log.warning("알림 대기열이 가득 차 버렸다", extra={"event": "notify_dropped", "notify_event": event})
            return False
        except Exception as e:  # noqa: BLE001 - 알림 때문에 녹화가 멈추면 안 된다
            log.warning("알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return False

    def notify_ext(self, settings: Settings, owner: str, title: str, body: str = "", key: str = "",
                   dedupe_seconds: int = 0) -> str:
        """확장 알림. 어느 스레드에서 불러도 된다. 기다리거나 예외를 내지 않는다.
        돌려주는 값: queued(넣음·넣기로 함), off(알림 꺼짐·멈춤), repeat(억제 시간 안), full(대기열 절반 넘음·가득),
        limited(확장별 상한 넘음), error."""
        try:
            if not settings.notify_enabled:
                return "off"
            if isinstance(dedupe_seconds, bool) or not isinstance(dedupe_seconds, int) \
                    or not 0 <= dedupe_seconds <= EXT_DEDUPE_MAX:
                return "error"
            loop = self._loop
            if loop is None or loop.is_closed():
                return "off"  # 멈춘 뒤에는 억제 시각을 남기지 않는다(못 보낸 알림이 억제를 걸지 않게)
            if self._queue.qsize() >= EXT_QUEUE_SHARE:
                return "full"  # 중심부 알림 몫을 남긴다. 억제 시각은 남기지 않는다
            owner = str(owner)
            k, now = (owner, str(key)[:EXT_KEY_MAX]), time.monotonic()
            with self._ext_lock:
                if not self._ext_rate_ok(owner, now):
                    self.ext_limited[owner] += 1
                    return "limited"
                if dedupe_seconds:
                    last = self._ext_last.get(k)
                    if last is not None and now - last < dedupe_seconds:
                        return "repeat"
                    self._ext_last[k] = now
                    self._ext_prune(now)
                self._ext_sent[owner].append(now)
            msg = Message(f"ext:{owner}", build_ext_text(title, body), ext_key=k if dedupe_seconds else None)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                return self._put_ext(msg)
            loop.call_soon_threadsafe(self._put_ext, msg)
            return "queued"  # 다른 스레드에서는 가득 참을 여기서 알 수 없다(_put_ext가 로그를 남기고 억제 시각을 되돌린다)
        except Exception as e:  # noqa: BLE001 - 알림 때문에 부른 쪽이 멈추면 안 된다
            log.warning("확장 알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return "error"

    def _ext_rate_ok(self, owner: str, now: float) -> bool:
        """확장별 상한(EXT_RATE). 잠금 아래에서 부른다. 넘으면 창마다 한 번만 로그를 남긴다."""
        sent = self._ext_sent[owner]
        horizon = EXT_RATE[-1][0]
        while sent and now - sent[0] >= horizon:
            sent.popleft()
        ok = True
        for window, limit in EXT_RATE:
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

    def _put_ext(self, msg: Message) -> str:
        try:
            self._queue.put_nowait(msg)
            return "queued"
        except asyncio.QueueFull:
            if msg.ext_key is not None:  # 실제로 넣지 못했으면 억제 시각을 지운다(다음 같은 key가 막히지 않게)
                with self._ext_lock:
                    self._ext_last.pop(msg.ext_key, None)
            log.warning("알림 대기열이 가득 차 버렸다", extra={"event": "notify_dropped", "notify_event": msg.event})
            return "full"

    async def _run(self) -> None:
        while True:
            msg = await self._queue.get()
            ok, detail = await self.send(msg.text)
            if ok:
                self.sent += 1
            else:
                self.failed += 1
                # 주소(토큰 포함)는 찍지 않는다
                log.warning("알림 전송 실패: %s", detail, extra={"event": "notify_failed", "notify_event": msg.event})

    async def send(self, text: str) -> tuple[bool, str]:
        """한 번 보낸다. (성공 여부, 토큰 없는 설명)."""
        secret = await asyncio.to_thread(secretstore.telegram_load, self.cfg.telegram_path)
        token, chat_id = secret.get("bot_token"), secret.get("chat_id")
        if not token or not chat_id:
            return False, "봇 토큰이나 chat_id가 없습니다"
        base = self.cfg.telegram_api_base
        parts = urlsplit(base)
        official = parts.scheme == "https" and parts.hostname == "api.telegram.org"
        local_test = self.cfg.allow_http and parts.hostname in ("127.0.0.1", "localhost")
        if not (official or local_test):
            return False, "허용하지 않는 알림 호스트"
        assert self._client is not None
        try:
            resp = await httpread.aget(self._client, f"{base}/bot{token}/sendMessage", MAX_RESPONSE, method="POST",
                                       json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True})
        except httpx.HTTPError as e:
            return False, f"요청 오류 {type(e).__name__}"  # 예외 문장에는 주소가 들어갈 수 있어 형식 이름만 쓴다
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}"
        return True, "전송함"

    async def send_test(self) -> tuple[bool, str]:
        """이벤트 스위치와 중복 억제를 무시하고 한 번 보낸다."""
        return await self.send(f"[{PROGRAM_NAME}] 테스트 알림\n알림 설정이 동작합니다")

    def configured(self) -> dict[str, bool]:
        secret = secretstore.telegram_load(self.cfg.telegram_path)
        return {"bot_token": bool(secret.get("bot_token")), "chat_id": bool(secret.get("chat_id"))}
