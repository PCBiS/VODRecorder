"""허브의 알림 접수·발송과 단추 관리.

전송과 형식은 `core.telegram`을 단독 알림기와 함께 쓴다. 이벤트 루프에서는 DB 커밋이나 비밀 파일 읽기를
직접 하지 않고 작업 스레드로 넘긴다. 발송 작업에 오류가 나도 상태 보고와 넘기기는 계속 돈다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import time
from typing import Any, Callable, Mapping

import httpx

from ..core import httpread, link, telegram
from ..core.config import AppConfig, ConfigError
from ..core.link_http import Refused
from .statelink import StateReceiver
from .store import ButtonPressRow, HubStore, NoticeConflict, NoticeRow

log = logging.getLogger("live_recorder.hub.notify")

PRUNE_INTERVAL = 600.0
ERROR_BACKOFF = 2.0
BUTTON_FAST_TIMEOUT = 3.0
BUTTON_RETRY_INTERVAL = 5.0
UNKNOWN_BUTTON_TEXT = "처리할 수 없는 단추입니다"
PENDING_BUTTON_TEXT = "처리 중입니다"
TELEGRAM_ALLOWED_USERS_ENV = "LIVE_RECORDER_TELEGRAM_ALLOWED_USERS"


def telegram_allowed_users() -> frozenset[int] | None:
    """선택적 환경변수 `LIVE_RECORDER_TELEGRAM_ALLOWED_USERS`(쉼표 구분 정수 ID). 미설정이면 None(제한 없음)."""
    raw = os.environ.get(TELEGRAM_ALLOWED_USERS_ENV, "").strip()
    if not raw:
        return None
    allowed: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            allowed.add(int(item))
        except ValueError:
            raise ConfigError(f"{TELEGRAM_ALLOWED_USERS_ENV}는 쉼표로 구분한 정수 사용자 ID 목록이어야 합니다") from None
    if not allowed:
        raise ConfigError(f"{TELEGRAM_ALLOWED_USERS_ENV}는 쉼표로 구분한 정수 사용자 ID 목록이어야 합니다")
    return frozenset(allowed)


def _content_digest(data: Mapping[str, Any]) -> str:
    """동적 시각 칸(`age_ms`·`remaining_ms`·`expires_at`)을 뺀 내용만으로 해시를 만든다."""
    stable = {
        "extension": data.get("extension", ""),
        "event": data.get("event", ""),
        "channel_id": data.get("channel_id", ""),
        "rate": data.get("rate"),
        "title": data["title"],
        "body": data["body"],
        "key": data.get("key", ""),
        "dedupe_seconds": data.get("dedupe_seconds", 0),
        "buttons": data.get("buttons"),
    }
    raw = json.dumps(stable, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class HubNotifier:
    def __init__(
        self,
        cfg: AppConfig,
        store: HubStore,
        receiver: StateReceiver,
        *,
        clock: Callable[[], float] = time.time,
        platform_names: Mapping[str, str] | None = None,
        request_fn: Callable[..., Any] = httpread.aget,
        button_fast_timeout: float = BUTTON_FAST_TIMEOUT,
        button_retry_interval: float = BUTTON_RETRY_INTERVAL,
        button_poll_timeout: int = telegram.POLL_TIMEOUT,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.receiver = receiver
        self.clock = clock
        self._platform_names = dict(platform_names or {})
        self._request_fn = request_fn
        self._button_fast_timeout = button_fast_timeout
        self._button_retry_interval = button_retry_interval
        self._button_poll_timeout = button_poll_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_wake: asyncio.Event | None = None
        self._press_wake: asyncio.Event | None = None
        self._send_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._press_task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None
        self._poll_client: httpx.AsyncClient | None = None
        self._last_prune = 0.0
        self.sent = 0
        self.failed = 0
        self.expired = 0
        self.button_presses = 0
        # 수신처를 바꿀 때마다 번호가 는다. 앞 번호에서 고른 알림은 다시 보내지 않는다
        self._target_watch = telegram.TargetWatch()
        self._epoch = 0
        self._quiet_until = 0.0
        self._register()

    def _register(self) -> None:
        try:
            self.receiver.endpoint.register(link.NOTICE.name, self.accept)
        except link.LinkError:
            pass
        try:
            self.receiver.endpoint.register(link.NOTICE_QUERY.name, self.outcome)
        except link.LinkError:
            pass
        if "button" not in self.receiver.extra_features:
            self.receiver.extra_features.append("button")
        if self.receiver.telegram_ready is None:
            self.receiver.telegram_ready = lambda: telegram.is_configured(self.cfg.telegram_path)

    def _platform_label(self, platform: str) -> str:
        """보고로 받은 이름이 먼저다. 늦게 온 이름과 바뀐 이름도 쓴다. 없으면 만들 때 받은 이름, 그다음 식별자다."""
        name = self.store.platform_name(platform)
        return name if name != platform else self._platform_names.get(platform, platform)

    def _wake_sender(self) -> None:
        loop, wake = self._loop, self._send_wake
        if loop is None or wake is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)

    def _wake_press(self) -> None:
        loop, wake = self._loop, self._press_wake
        if loop is None or wake is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)

    # ---- 제어 입구 처리 함수 (작업 스레드에서 불린다) ----
    def archive(self, text: str) -> str:
        """아카이브 알림에는 제목·단추를 붙이지 않는다. 모든 키가 같은 상한을 쓴다."""
        if not self.store.settings()["notify_enabled"]:
            return "disabled"
        if not telegram.is_configured(self.cfg.telegram_path):
            return "missing_secret"
        now = self.clock()
        result, queued = self.store.accept_notice(
            platform="hub", notice_id=secrets.token_hex(16), digest=hashlib.sha256(text.encode()).hexdigest(),
            extension="archive", event="", channel_id="", rate=((60, 5),), text=text,
            dedupe_key_ext="", dedupe_seconds_ext=0, buttons=[], created_at=now, expires_at=now + telegram.NORMAL_TTL,
            now=now, telegram_ready=True,
        )
        if queued:
            self._wake_sender()
        return "disabled" if result == "off" else result

    def accept(self, platform: str, data: dict[str, Any]) -> dict[str, Any]:
        """`NOTICE` 요청 처리. 서명 머리글의 플랫폼으로 이름공간을 가르고 DB에 저장한 뒤 답한다."""
        notice_id = str(data["notice_id"])
        extension = str(data.get("extension") or "")
        event = str(data.get("event") or "")
        channel_id = str(data.get("channel_id") or "")
        dedupe_seconds_ext = int(data.get("dedupe_seconds") or 0)
        if dedupe_seconds_ext > telegram.EXT_DEDUPE_MAX:
            raise Refused(400, "format")

        raw_rate = data.get("rate")
        if raw_rate is not None:
            try:
                rate = telegram.check_rate([(int(r["seconds"]), int(r["count"])) for r in raw_rate])
            except (ValueError, KeyError, TypeError):
                raise Refused(400, "format") from None
        else:
            rate = telegram.EXT_RATE

        buttons: list[dict[str, str]] = []
        for btn in data.get("buttons") or ():
            val = str(btn["value"])
            if not telegram.BUTTON_DATA.fullmatch(val):
                raise Refused(400, "format")
            buttons.append({"label": str(btn["label"]), "value": val})

        now = self.clock()
        age_s = (int(data["age_ms"]) / 1000.0) if "age_ms" in data else 0.0
        created_at = now - age_s
        if "remaining_ms" in data:
            expires_at = now + (int(data["remaining_ms"]) / 1000.0)
        else:
            expires_at = float(data["expires_at"])
        if expires_at > now:  # 쉬는 시간 때문에 만료되지 않게 남은 쉼만큼 늦춘다
            expires_at += max(0.0, self._quiet_until - now)

        text = telegram.build_hub_text(
            str(data["title"]), str(data["body"]), platform_label=self._platform_label(platform),
        )
        digest = _content_digest(data)
        try:
            tg_ready = telegram.is_configured(self.cfg.telegram_path)
        except Exception:  # noqa: BLE001
            tg_ready = False

        try:
            result, queued = self.store.accept_notice(
                platform=platform,
                notice_id=notice_id,
                digest=digest,
                extension=extension,
                event=event,
                channel_id=channel_id,
                rate=rate,
                text=text,
                dedupe_key_ext=str(data.get("key") or ""),
                dedupe_seconds_ext=dedupe_seconds_ext,
                buttons=buttons,
                created_at=created_at,
                expires_at=expires_at,
                now=now,
                telegram_ready=tg_ready,
            )
        except NoticeConflict:
            raise Refused(409, "conflict") from None

        if queued:
            self._wake_sender()
        return link.NOTICE_ACCEPTED.build(notice_id=notice_id, result=result)

    def outcome(self, platform: str, data: dict[str, Any]) -> dict[str, Any]:
        """`NOTICE_QUERY` 요청 처리. 서명한 플랫폼의 결과만 돌려준다."""
        notice_id = str(data["notice_id"])
        status = self.store.notice_outcome(platform, notice_id)
        return link.NOTICE_OUTCOME.build(notice_id=notice_id, outcome=status)

    # ---- 발송·단추 작업 ----
    def start(self) -> None:
        if self._send_task is not None and not self._send_task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._send_wake = asyncio.Event()
        self._press_wake = asyncio.Event()
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                         follow_redirects=False, cookies=httpread.stateless_cookies())
        self._poll_client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._button_poll_timeout + 10, connect=5.0), follow_redirects=False,
            cookies=httpread.stateless_cookies(),
        )
        self._send_task = asyncio.create_task(self._send_loop(), name="hub-notifier")
        self._poll_task = asyncio.create_task(self._button_poll_loop(), name="hub-button-poll")
        self._press_task = asyncio.create_task(self._button_retry_loop(), name="hub-button-retry")

    async def stop(self) -> None:
        self._loop = None
        tasks = [t for t in (self._send_task, self._poll_task, self._press_task) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._send_task = self._poll_task = self._press_task = None
        for client in (self._client, self._poll_client):
            if client is not None:
                await client.aclose()
        self._client = self._poll_client = None

    def target_saved(self, before: dict[str, str], after: dict[str, str]) -> None:
        """비밀을 저장한 작업 스레드가 저장 앞뒤 값을 넘긴다. 대기 알림을 버리고 쉰다."""
        if not self._target_watch.changed(before, after):
            return
        now = self.clock()
        self._epoch += 1
        self._quiet_until = now + telegram.TARGET_QUIET
        dropped = self.store.drop_pending_notices(now)
        self.failed += dropped
        log.info("알림 수신처가 바뀌어 %d초 쉼(버린 알림 %d건)", telegram.TARGET_QUIET, dropped,
                 extra={"event": "notify_target_changed", "quiet_seconds": telegram.TARGET_QUIET, "count": dropped})
        self._wake_sender()

    async def send_test(self) -> tuple[bool, str]:
        if self._client is not None:
            return await telegram.send_test(
                self._client, telegram_path=self.cfg.telegram_path, api_base=self.cfg.telegram_api_base,
                allow_http=self.cfg.allow_http, notify_label=self.cfg.notify_label, request_fn=self._request_fn,
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                     follow_redirects=False) as client:
            return await telegram.send_test(
                client, telegram_path=self.cfg.telegram_path, api_base=self.cfg.telegram_api_base,
                allow_http=self.cfg.allow_http, notify_label=self.cfg.notify_label, request_fn=self._request_fn,
            )

    def _event_label(self, row: NoticeRow) -> str:
        return f"ext:{row.extension}" if row.extension else (row.event or "notice")

    async def process_one(self) -> bool:
        """보낼 차례가 된 알림 하나를 만료 검사·전송·결과 저장까지 처리한다. 처리했으면 True."""
        now = self.clock()
        if now < self._quiet_until:
            return False
        epoch = self._epoch
        row, _ = await asyncio.to_thread(self.store.next_due_notice, now)
        if row is None:
            return False
        event_label = self._event_label(row)

        # 보내기 직전 만료 검사: 첫 전송 전에는 expires_at, 첫 전송 시작 뒤 재시도는 2분(RETRY_MAX_AGE)
        if row.first_attempt_at is None:
            if now >= row.expires_at:
                await asyncio.to_thread(
                    self.store.mark_notice_expired, row.platform, row.notice_id, row.dedupe_key, row.dedupe_token, now,
                )
                self.expired += 1
                self.failed += 1
                log.warning("알림 전송 실패: 만료", extra={"event": "notify_failed", "notify_event": event_label})
                return True
        elif now - row.first_attempt_at > telegram.RETRY_MAX_AGE:
            await asyncio.to_thread(
                self.store.finish_notice_attempt, row.platform, row.notice_id,
                ok=False, retry=None, retry_after=None, now=now, first_attempt_at=row.first_attempt_at,
                attempt_count=row.attempt_count, uncertain_used=row.uncertain_used,
                dedupe_key=row.dedupe_key, dedupe_token=row.dedupe_token,
            )
            self.failed += 1
            log.warning("알림 전송 실패: 재시도 시간 초과",
                        extra={"event": "notify_failed", "notify_event": event_label})
            return True

        # 늦게(2분 넘게) 처음 보내는 글에는 생긴 시각(KST)을 붙인다
        text = row.text
        if row.first_attempt_at is None and now - row.created_at > telegram.RETRY_MAX_AGE:
            text = telegram.append_late_timestamp(text, row.created_at)

        first_attempt_at = await asyncio.to_thread(
            self.store.begin_notice_attempt, row.platform, row.notice_id, text, now,
        )
        if first_attempt_at is None:  # 고른 뒤 수신처가 바뀌어 버렸다
            return True

        # 단독 알림기와 같은 전송 코드를 쓴다
        result = await self._attempt(text, row.markup)
        done_now = self.clock()

        def finish(retry: str | None) -> tuple[str, int | None]:
            return self.store.finish_notice_attempt(
                row.platform, row.notice_id,
                ok=result.ok, retry=retry, retry_after=result.retry_after,
                now=done_now, first_attempt_at=first_attempt_at,
                attempt_count=row.attempt_count, uncertain_used=row.uncertain_used,
                dedupe_key=row.dedupe_key, dedupe_token=row.dedupe_token,
            )

        status, attempt = await asyncio.to_thread(finish, result.retry)
        if status == "retry" and epoch != self._epoch:  # 이미 보낸 것은 끝내되 다시 시도하지 않는다
            status, attempt = await asyncio.to_thread(finish, None)
        if status == "sent":
            self.sent += 1
        elif status == "retry" and attempt is not None:
            log.info("알림 재시도 (시도 %d): %s", attempt, result.detail,
                     extra={"event": "notify_retry", "notify_event": event_label, "attempt": attempt})
        else:
            self.failed += 1
            log.warning("알림 전송 실패: %s", result.detail,
                        extra={"event": "notify_failed", "notify_event": event_label})
        return True

    async def _attempt(self, text: str, markup: dict[str, Any] | None) -> telegram.SendResult:
        try:
            if self._client is not None:
                return await telegram.send_once(
                    self._client, telegram_path=self.cfg.telegram_path, api_base=self.cfg.telegram_api_base,
                    allow_http=self.cfg.allow_http, notify_label=self.cfg.notify_label, text=text, markup=markup,
                    request_fn=self._request_fn,
                )
            async with httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                         follow_redirects=False) as client:
                return await telegram.send_once(
                    client, telegram_path=self.cfg.telegram_path, api_base=self.cfg.telegram_api_base,
                    allow_http=self.cfg.allow_http, notify_label=self.cfg.notify_label, text=text, markup=markup,
                    request_fn=self._request_fn,
                )
        except Exception as exc:  # noqa: BLE001 - 발송 예외로 루프가 죽지 않게 한다
            return telegram.SendResult(False, f"내부 오류 {type(exc).__name__}", "safe")

    async def _send_loop(self) -> None:
        assert self._send_wake is not None
        try:
            now = self.clock()
            await asyncio.to_thread(self.store.recover_in_flight_notices, now)
            await asyncio.to_thread(self.store.prune_notices, now)
            self._last_prune = now
        except Exception as exc:  # noqa: BLE001
            log.warning("알림 준비 실패: %s", type(exc).__name__, extra={"event": "notify_error"})
        while True:
            try:
                now = self.clock()
                if now - self._last_prune >= PRUNE_INTERVAL:
                    await asyncio.to_thread(self.store.prune_notices, now)
                    self._last_prune = now
                if await self.process_one():
                    continue
                _, next_at = await asyncio.to_thread(self.store.next_due_notice, self.clock())
                self._send_wake.clear()
                if next_at is not None:
                    next_at = max(next_at, self._quiet_until)
                wait = min(PRUNE_INTERVAL, max(0.05, next_at - self.clock())) if next_at is not None else PRUNE_INTERVAL
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._send_wake.wait(), timeout=wait)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 발송 작업이 죽어도 상태 보고와 넘기기는 계속 돈다
                log.warning("알림 준비 실패: %s", type(exc).__name__, extra={"event": "notify_error"})
                await asyncio.sleep(ERROR_BACKOFF)

    # ---- 단추 누름 받기·전달·지연 재시도 ----
    def _should_poll_buttons(self) -> bool:
        for pid in self.receiver.peers:
            shot = self.receiver.snapshot(pid)
            if shot is not None and shot.report.get("button_extensions"):
                return True
        return self.store.count_button_refs() > 0 or self.store.has_pending_presses()

    def _send_press(self, press: ButtonPressRow) -> dict[str, Any]:
        payload = link.BUTTON_PRESS.build(
            press_id=press.press_id, extension=press.extension, value=press.value, pressed_at=press.pressed_at,
        )
        return self.receiver.send(press.platform, link.BUTTON_PATH, payload)

    async def _tg_answer(self, token: str, query_id: str, text: str) -> bool:
        if self._poll_client is not None:
            return await telegram.answer_callback(
                self._poll_client, self.cfg.telegram_api_base, token, query_id, text, request_fn=self._request_fn,
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                     follow_redirects=False) as client:
            return await telegram.answer_callback(
                client, self.cfg.telegram_api_base, token, query_id, text, request_fn=self._request_fn,
            )

    async def _tg_clear_markup(self, token: str, chat_id: str, message_id: int) -> bool:
        if self._poll_client is not None:
            return await telegram.clear_markup(
                self._poll_client, self.cfg.telegram_api_base, token, chat_id, message_id, request_fn=self._request_fn,
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(telegram.SEND_TIMEOUT, connect=5.0),
                                     follow_redirects=False) as client:
            return await telegram.clear_markup(
                client, self.cfg.telegram_api_base, token, chat_id, message_id, request_fn=self._request_fn,
            )

    async def handle_update(self, token: str, chat_id: str, update: Any) -> str:
        """텔레그램 갱신 하나를 처리한다. 저장 뒤 위치를 전진시키며, 3초 넘으면 먼저 처리 중이라 답한다."""
        if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
            return "ignored"
        update_id = int(update["update_id"])
        query = update.get("callback_query")
        if not isinstance(query, dict) or not isinstance(query.get("id"), str):
            await asyncio.to_thread(self.store.advance_telegram_offset, update_id)
            return "non_callback"

        press_id = str(query["id"])
        raw_msg = query.get("message")
        message: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
        raw_chat = message.get("chat")
        chat: dict[str, Any] = raw_chat if isinstance(raw_chat, dict) else {}
        raw_mid = message.get("message_id")
        msg_id: int | None = raw_mid if type(raw_mid) is int else None
        raw_data = query.get("data")
        ref: str = raw_data if isinstance(raw_data, str) else ""

        if str(chat.get("id")) != chat_id:
            await asyncio.to_thread(self.store.advance_telegram_offset, update_id)
            self.button_presses += 1
            log.info("알림 단추 누름: %s", "other_chat", extra={"event": "notify_button", "result": "other_chat"})
            await self._tg_answer(token, press_id, "")
            return "other_chat"

        allowed_users = telegram_allowed_users()
        if allowed_users is not None:
            raw_from = query.get("from")
            sender: dict[str, Any] = raw_from if isinstance(raw_from, dict) else {}
            raw_uid = sender.get("id")
            if type(raw_uid) is not int or raw_uid not in allowed_users:
                await asyncio.to_thread(self.store.advance_telegram_offset, update_id)
                self.button_presses += 1
                log.info("알림 단추 누름: %s", "other_user", extra={"event": "notify_button", "result": "other_user"})
                await self._tg_answer(token, press_id, "")
                return "other_user"

        status, press = await asyncio.to_thread(
            self.store.record_button_press, press_id, update_id, ref, chat_id, msg_id, self.clock(),
        )
        if status == "duplicate":
            return "duplicate"
        if status == "unknown" or press is None:
            self.button_presses += 1
            log.info("알림 단추 누름: %s", "unknown", extra={"event": "notify_button", "result": "unknown"})
            await self._tg_answer(token, press_id, UNKNOWN_BUTTON_TEXT)
            return "unknown"

        self.button_presses += 1
        try:
            reply: dict[str, Any] | None = await asyncio.wait_for(
                asyncio.to_thread(self._send_press, press), timeout=self._button_fast_timeout,
            )
        except Exception:  # noqa: BLE001 - 타임아웃·연결 오류 시 먼저 답하고 뒤에서 재시도한다
            reply = None

        if reply is None or (not reply.get("handled") and reply.get("reason") == "busy"):
            await self._tg_answer(token, press_id, PENDING_BUTTON_TEXT)
            await asyncio.to_thread(
                self.store.mark_press_answered, press_id, next_attempt_at=self.clock() + self._button_retry_interval,
            )
            self._wake_press()
            log.info("알림 단추 누름: %s", "pending",
                     extra={"event": "notify_button", "result": "pending", "platform": press.platform})
            return "pending"

        if reply.get("handled"):
            answer_text = (str(reply.get("answer") or "") or "확인했습니다")[:190]
            await self._tg_answer(token, press_id, answer_text)
            cleared = False
            if press.message_id is not None:
                cleared = await self._tg_clear_markup(token, chat_id, press.message_id)
            await asyncio.to_thread(
                self.store.finish_button_press, press_id, state="handled", answered=True,
                markup_cleared=cleared, answer_text=answer_text, now=self.clock(),
            )
            log.info("알림 단추 누름: %s", "handled",
                     extra={"event": "notify_button", "result": "handled", "platform": press.platform})
            return "handled"

        reason = str(reply.get("reason") or "failed")
        answer_text = (str(reply.get("answer") or "") or UNKNOWN_BUTTON_TEXT)[:190]
        await self._tg_answer(token, press_id, answer_text)
        await asyncio.to_thread(
            self.store.finish_button_press, press_id, state="failed", answered=True,
            markup_cleared=False, answer_text=answer_text, now=self.clock(),
        )
        log.info("알림 단추 누름: %s", reason,
                 extra={"event": "notify_button", "result": reason, "platform": press.platform})
        return "failed"

    async def process_one_press(self) -> bool:
        """지연된 단추 누름 하나를 재시도한다. 상태가 바뀌었으면 True."""
        now = self.clock()
        press, _ = await asyncio.to_thread(self.store.next_due_press, now)
        if press is None:
            return False
        if now >= press.expires_at:
            await asyncio.to_thread(
                self.store.finish_button_press, press.press_id, state="expired", answered=press.answered,
                markup_cleared=False, answer_text="", now=now,
            )
            return True
        try:
            reply = await asyncio.to_thread(self._send_press, press)
        except Exception:  # noqa: BLE001
            await asyncio.to_thread(
                self.store.mark_press_answered, press.press_id,
                next_attempt_at=self.clock() + self._button_retry_interval,
            )
            return False

        if reply.get("handled"):
            cleared = press.markup_cleared
            if press.message_id is not None and not cleared:
                token, _, problem = await asyncio.to_thread(
                    telegram.check_target, self.cfg.telegram_path, self.cfg.telegram_api_base, self.cfg.allow_http,
                )
                if not problem and token:
                    cleared = await self._tg_clear_markup(token, press.chat_id, press.message_id)
            answer_text = (str(reply.get("answer") or "") or "확인했습니다")[:190]
            await asyncio.to_thread(
                self.store.finish_button_press, press.press_id, state="handled", answered=True,
                markup_cleared=cleared, answer_text=answer_text, now=self.clock(),
            )
            return True

        if reply.get("reason") == "busy":
            await asyncio.to_thread(
                self.store.mark_press_answered, press.press_id,
                next_attempt_at=self.clock() + self._button_retry_interval,
            )
            return False

        answer_text = (str(reply.get("answer") or "") or UNKNOWN_BUTTON_TEXT)[:190]
        await asyncio.to_thread(
            self.store.finish_button_press, press.press_id, state="failed", answered=True,
            markup_cleared=False, answer_text=answer_text, now=self.clock(),
        )
        return True

    async def _button_poll_loop(self) -> None:
        state: str | None = None
        while True:
            try:
                should = await asyncio.to_thread(self._should_poll_buttons)
                if not should:
                    await asyncio.sleep(2.0)
                    continue
                token, chat_id, problem = await asyncio.to_thread(
                    telegram.check_target, self.cfg.telegram_path, self.cfg.telegram_api_base, self.cfg.allow_http,
                )
                wait, result = 0.0, "ok"
                if problem or not token or not chat_id:
                    wait, result = float(telegram.POLL_CONFLICT), "unconfigured"
                else:
                    assert self._poll_client is not None
                    offset = await asyncio.to_thread(self.store.telegram_offset)
                    try:
                        resp = await telegram.get_updates(
                            self._poll_client, self.cfg.telegram_api_base, token, offset,
                            timeout=self._button_poll_timeout, request_fn=self._request_fn,
                        )
                        if resp.status_code == 409:
                            wait, result = float(telegram.POLL_CONFLICT), "conflict"
                        elif resp.status_code != 200:
                            wait, result = float(telegram.POLL_RETRY), f"http_{resp.status_code}"
                        else:
                            updates = json.loads(resp.content).get("result") or []
                            for update in updates:
                                await self.handle_update(token, chat_id, update)
                    except Exception as exc:  # noqa: BLE001
                        wait, result = float(telegram.POLL_RETRY), type(exc).__name__
                if result != state:
                    level = logging.INFO if result == "ok" else logging.WARNING
                    log.log(level, "알림 단추 받기: %s", result, extra={"event": "notify_buttons", "result": result})
                    state = result
                if wait:
                    await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 단추 받기 고장이 상태 보고와 넘기기를 멈추지 않게 한다
                log.warning("알림 단추 받기: %s", type(exc).__name__,
                            extra={"event": "notify_buttons", "result": type(exc).__name__})
                await asyncio.sleep(ERROR_BACKOFF)

    async def _button_retry_loop(self) -> None:
        assert self._press_wake is not None
        while True:
            try:
                if await self.process_one_press():
                    continue
                _, next_at = await asyncio.to_thread(self.store.next_due_press, self.clock())
                self._press_wake.clear()
                wait = min(60.0, max(0.05, next_at - self.clock())) if next_at is not None else 60.0
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._press_wake.wait(), timeout=wait)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("알림 준비 실패: %s", type(exc).__name__, extra={"event": "notify_error"})
                await asyncio.sleep(ERROR_BACKOFF)
