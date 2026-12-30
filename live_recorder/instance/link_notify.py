"""허브에 물린 플랫폼의 알림기 `LinkNotifier`.

단독 `Notifier`와 같은 메서드를 가진다. 어느 스레드에서 불러도 기다리지 않으며,
허브 비밀 파일을 열지 않고 메모리 대기열(200칸, 확장 몫 100칸)을 거쳐 허브로 `NOTICE`를 보낸다.
허브의 판단(`off`·`repeat`·`limited`·`full`)과 최종 결과(`sent`·`failed`·`expired`)는
`NOTICE_QUERY`로 확인해 `on_result` 콜백에 넘긴다.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from dataclasses import dataclass
import logging
import secrets
import threading
import time
from typing import Any, Callable

from ..core import link, telegram
from ..core.config import AppConfig, Settings
from ..core.link_http import Refused
from .link_journal import Job

log = logging.getLogger("live_recorder.notify")

DEFAULT_RETRY_INTERVAL = 0.5
MAX_RETRY_INTERVAL = 5.0
DEFAULT_POLL_INTERVAL = 0.5
MAX_TRACKED = 500
_TERMINAL_OUTCOMES = frozenset({"sent", "failed", "expired", "unknown", "off", "repeat", "limited", "full"})
_UNKNOWN_BUTTON_TEXT = "처리할 수 없는 단추입니다"


def recover_button_press(job: Job) -> dict[str, Any]:
    """재기동 시 완료되지 못한 단추 누름은 중복 실행을 막도록 판정 불가로 확정한다."""
    return {"reason": "unknown"}


@dataclass
class _PendingNotice:
    notice_id: str
    extension: str
    event: str
    channel_id: str
    rate: list[dict[str, int]] | None
    title: str
    body: str
    key: str
    dedupe_seconds: int
    buttons: list[dict[str, str]] | None
    created_mono: float
    ttl: float
    on_result: Callable[[str], None] | None = None
    next_try_mono: float = 0.0
    retry_delay: float = 0.0


class LinkNotifier:
    """허브로 알림을 넘기는 플랫폼 쪽 알림기. 단독 `Notifier`와 같은 메서드를 제공한다."""

    def __init__(
        self,
        cfg: AppConfig,
        client: Any,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        buttons_off: bool | None = None,
    ) -> None:
        self.cfg = cfg
        self._client = client
        self._clock = clock
        self._mono = monotonic
        self._retry_interval = retry_interval
        self._poll_interval = poll_interval
        self.buttons_off = bool(getattr(cfg, "attached", False)) if buttons_off is None else buttons_off
        self._lock = threading.Lock()
        self._pending: deque[_PendingNotice] = deque()
        self._tracking: dict[str, _PendingNotice] = {}
        self._buttons: dict[str, Callable[[str], str | None]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._submit_wake: asyncio.Event | None = None
        self._poll_wake: asyncio.Event | None = None
        self._submit_task: asyncio.Task[None] | None = None
        self._outcome_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None  # 허브가 getUpdates를 돌므로 플랫폼은 돌지 않는다
        self.sent = 0
        self.failed = 0
        self.expired = 0
        self.button_presses = 0

    def _hub_notify_off(self) -> bool:
        status = getattr(self._client, "status", None)
        return status is not None and status.notify_enabled is False

    def _wake(self, event: asyncio.Event | None) -> None:
        loop = self._loop
        if loop is None or event is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)

    def _report_result(self, item: _PendingNotice, outcome: str) -> None:
        cb = item.on_result
        if cb is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.run_in_executor(None, self._call_result, cb, outcome)
        except RuntimeError:
            pass

    @staticmethod
    def _call_result(callback: Callable[[str], None], outcome: str) -> None:
        try:
            callback(outcome)
        except Exception as e:  # noqa: BLE001
            log.warning("알림 결과 전달 실패: %s", type(e).__name__, extra={"event": "notify_error"})

    def start(self) -> None:
        if self._submit_task is not None and not self._submit_task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._submit_wake = asyncio.Event()
        self._poll_wake = asyncio.Event()
        self._submit_task = asyncio.create_task(self._submit_loop(), name="link-notifier-submit")
        self._outcome_task = asyncio.create_task(self._outcome_loop(), name="link-notifier-outcome")

    async def stop(self) -> None:
        self._loop = None
        tasks = [t for t in (self._submit_task, self._outcome_task) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._submit_task = None
        self._outcome_task = None
        with self._lock:
            self._pending.clear()
            self._tracking.clear()

    def notify(
        self,
        settings: Settings,
        event: str,
        channel_id: str = "",
        channel: str = "",
        reason: str = "",
        file: str = "",
    ) -> bool:
        """대기열에 넣고 바로 돌아온다. 절대 기다리거나 예외를 내지 않는다."""
        try:
            if self._hub_notify_off():
                return False
            loop = self._loop
            if loop is None or loop.is_closed():
                return False
            title = telegram.EVENTS.get(event, (event, False))[0]
            body = telegram.build_core_body(channel, reason, file)
            ttl = float(telegram.FAILURE_TTL if event in telegram.REQUIRED_EVENTS else telegram.NORMAL_TTL)
            item = _PendingNotice(
                notice_id=secrets.token_urlsafe(18),
                extension="",
                event=str(event),
                channel_id=str(channel_id),
                rate=None,
                title=title,
                body=body,
                key="",
                dedupe_seconds=0,
                buttons=None,
                created_mono=self._mono(),
                ttl=ttl,
            )
            with self._lock:
                if len(self._pending) >= telegram.QUEUE_MAX:
                    log.warning("알림 대기열이 가득 차 버렸다", extra={"event": "notify_dropped", "notify_event": event})
                    return False
                self._pending.append(item)
            self._wake(self._submit_wake)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return False

    def notify_ext(
        self,
        settings: Settings,
        owner: str,
        title: str,
        body: str = "",
        key: str = "",
        dedupe_seconds: int = 0,
        rate: tuple[tuple[int, int], ...] | None = None,
        button: tuple[str, str] | None = None,
        on_result: Callable[[str], None] | None = None,
    ) -> str:
        """확장 알림. 어느 스레드에서 불러도 기다리거나 예외를 내지 않는다."""
        try:
            if self._hub_notify_off():
                return "off"
            if isinstance(dedupe_seconds, bool) or not isinstance(dedupe_seconds, int) \
                    or not 0 <= dedupe_seconds <= telegram.EXT_DEDUPE_MAX:
                return "error"
            checked_rate = telegram.check_rate(rate)
            owner_str = str(owner)
            buttons: list[dict[str, str]] | None = None
            if button is not None:
                label, data = button
                if not isinstance(label, str) or not isinstance(data, str) or not telegram.BUTTON_DATA.fullmatch(data):
                    return "error"
                with self._lock:
                    has_handler = owner_str in self._buttons
                if has_handler:
                    buttons = [{"label": telegram.clean_button_label(label), "value": data}]
            loop = self._loop
            if loop is None or loop.is_closed():
                return "off"
            clean_title = telegram.clean_control(str(title)).strip()[:telegram.EXT_TITLE_MAX]
            clean_body = telegram.clean_control(str(body or "")).strip()[:telegram.EXT_TEXT_MAX]
            item = _PendingNotice(
                notice_id=secrets.token_urlsafe(18),
                extension=owner_str,
                event="",
                channel_id="",
                rate=[{"seconds": w, "count": n} for w, n in checked_rate],
                title=clean_title,
                body=clean_body,
                key=str(key)[:telegram.EXT_KEY_MAX],
                dedupe_seconds=dedupe_seconds,
                buttons=buttons,
                created_mono=self._mono(),
                ttl=float(telegram.NORMAL_TTL),
                on_result=on_result,
            )
            with self._lock:
                if len(self._pending) >= telegram.EXT_QUEUE_SHARE:
                    return "full"
                self._pending.append(item)
            self._wake(self._submit_wake)
            return "queued"
        except Exception as e:  # noqa: BLE001
            log.warning("확장 알림 준비 실패: %s", type(e).__name__, extra={"event": "notify_error"})
            return "error"

    def _expire_pending(self) -> list[_PendingNotice]:
        now = self._mono()
        expired_items: list[_PendingNotice] = []
        with self._lock:
            kept: deque[_PendingNotice] = deque()
            for item in self._pending:
                if now - item.created_mono >= item.ttl:
                    expired_items.append(item)
                else:
                    kept.append(item)
            self._pending = kept
        for item in expired_items:
            self.expired += 1
            self.failed += 1
            ev = f"ext:{item.extension}" if item.extension else (item.event or "notice")
            log.warning("알림 전송 실패: 만료", extra={"event": "notify_failed", "notify_event": ev})
            self._report_result(item, "expired")
        return expired_items

    def _build_payload(self, item: _PendingNotice) -> dict[str, Any] | None:
        now_mono = self._mono()
        elapsed = max(0.0, now_mono - item.created_mono)
        remaining = item.ttl - elapsed
        if remaining <= 0:
            return None
        payload: dict[str, Any] = {
            "notice_id": item.notice_id,
            "title": item.title,
            "body": item.body,
            "age_ms": int(elapsed * 1000),
            "remaining_ms": max(1, int(remaining * 1000)),
            "expires_at": max(1, int(self._clock() + remaining)),
        }
        if item.extension:
            payload["extension"] = item.extension
        if item.event:
            payload["event"] = item.event
        if item.channel_id:
            payload["channel_id"] = item.channel_id
        if item.rate is not None:
            payload["rate"] = item.rate
        if item.key:
            payload["key"] = item.key
        if item.dedupe_seconds:
            payload["dedupe_seconds"] = item.dedupe_seconds
        if item.buttons:
            payload["buttons"] = item.buttons
        return payload

    async def submit_once(self) -> bool:
        """대기열에서 지금 보낼 수 있는 첫 알림을 허브에 접수 시도한다. 다음 항목을 바로 진행해도 되면 True."""
        self._expire_pending()
        now = self._mono()
        with self._lock:
            item = next((cand for cand in self._pending if cand.next_try_mono <= now), None)
            if item is None:
                return False
        payload = self._build_payload(item)
        if payload is None:
            self._expire_pending()
            return True
        try:
            reply = await asyncio.to_thread(self._client.transport.client.send, link.NOTICE_PATH, payload)
        except link.LinkError as exc:
            if exc.reason in ("format", "type", "too_long", "missing", "choice", "range", "unknown"):
                with self._lock:
                    with contextlib.suppress(ValueError):
                        self._pending.remove(item)
                self.failed += 1
                self._report_result(item, "failed")
                return True
            if exc.reason == "http_reply":
                # 허브가 답한 거절은 맨 뒤로 보내 뒤의 알림을 막지 않되, 지수 기다림으로 재시도한다
                retry_now = self._mono()
                delay = item.retry_delay or self._retry_interval
                item.next_try_mono = retry_now + delay
                item.retry_delay = min(MAX_RETRY_INTERVAL, delay * 2)
                with self._lock:
                    with contextlib.suppress(ValueError):
                        self._pending.remove(item)
                        self._pending.append(item)
                    has_ready = any(cand.next_try_mono <= retry_now for cand in self._pending)
                return has_ready
            return False
        except Exception:  # noqa: BLE001
            return False

        with self._lock:
            with contextlib.suppress(ValueError):
                self._pending.remove(item)
        result = str(reply.get("result", "failed"))
        if result == "queued":
            if item.on_result is not None:
                with self._lock:
                    if len(self._tracking) >= MAX_TRACKED:
                        oldest = next(iter(self._tracking))
                        dropped = self._tracking.pop(oldest)
                        self._report_result(dropped, "failed")
                    self._tracking[item.notice_id] = item
                self._wake(self._poll_wake)
        else:
            self._report_result(item, result)
        return True

    async def poll_outcomes_once(self) -> int:
        """접수된 알림의 최종 결과를 `NOTICE_QUERY`로 물어 완료된 건수를 돌려준다."""
        with self._lock:
            items = list(self._tracking.items())
        finished = 0
        now = self._mono()
        for notice_id, item in items:
            if now - item.created_mono > item.ttl + telegram.RETRY_MAX_AGE + 300:
                with self._lock:
                    self._tracking.pop(notice_id, None)
                self.failed += 1
                self._report_result(item, "expired")
                finished += 1
                continue
            try:
                reply = await asyncio.to_thread(
                    self._client.transport.client.send, link.OUTCOME_PATH, {"notice_id": notice_id},
                )
            except Exception:  # noqa: BLE001
                continue
            outcome = str(reply.get("outcome", "pending"))
            if outcome in _TERMINAL_OUTCOMES:
                with self._lock:
                    self._tracking.pop(notice_id, None)
                if outcome == "sent":
                    self.sent += 1
                elif outcome in ("failed", "expired"):
                    self.failed += 1
                self._report_result(item, outcome)
                finished += 1
        return finished

    async def _submit_loop(self) -> None:
        assert self._submit_wake is not None
        backoff = self._retry_interval
        while True:
            try:
                self._expire_pending()
                with self._lock:
                    has_item = bool(self._pending)
                if not has_item:
                    self._submit_wake.clear()
                    with self._lock:
                        if self._pending:
                            continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._submit_wake.wait(), timeout=5.0)
                    continue
                if await self.submit_once():
                    backoff = self._retry_interval
                    continue
                now = self._mono()
                with self._lock:
                    deferred = [cand.next_try_mono - now for cand in self._pending if cand.next_try_mono > now]
                    has_ready = any(cand.next_try_mono <= now for cand in self._pending)
                wait = backoff if has_ready or not deferred else max(0.01, min(deferred))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._submit_wake.wait(), timeout=wait)
                self._submit_wake.clear()
                if has_ready:
                    backoff = min(MAX_RETRY_INTERVAL, backoff * 2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("알림 준비 실패: %s", type(exc).__name__, extra={"event": "notify_error"})
                await asyncio.sleep(self._retry_interval)

    async def _outcome_loop(self) -> None:
        assert self._poll_wake is not None
        while True:
            try:
                with self._lock:
                    has_tracked = bool(self._tracking)
                if not has_tracked:
                    self._poll_wake.clear()
                    with self._lock:
                        if self._tracking:
                            continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._poll_wake.wait(), timeout=5.0)
                    continue
                await self.poll_outcomes_once()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._poll_wake.wait(), timeout=self._poll_interval)
                self._poll_wake.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("알림 결과 전달 실패: %s", type(exc).__name__, extra={"event": "notify_error"})
                await asyncio.sleep(self._poll_interval)

    def configured(self) -> dict[str, bool]:
        status = getattr(self._client, "status", None)
        usable = bool(status is not None and status.notify_enabled)
        return {"bot_token": usable, "chat_id": usable}

    async def send_test(self) -> tuple[bool, str]:
        return False, "허브에 연결된 동안에는 테스트 알림을 허브에서 보내 주십시오"

    def button_owners(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._buttons)

    def set_button_handler(self, owner: str, handler: Callable[[str], str | None] | None) -> None:
        if self.buttons_off and handler is not None:
            return
        with self._lock:
            if handler is None:
                self._buttons.pop(owner, None)
            else:
                self._buttons[owner] = handler

    def attach_button_endpoint(self) -> None:
        """허브가 단추 누름을 전달할 수 있는 web 입구에 `BUTTON_PRESS`를 등록하고 `buttons_off`를 푼다."""
        self.buttons_off = False
        self._client.recoveries[link.BUTTON_PRESS.name] = recover_button_press
        endpoint = self._client.web_endpoint()
        try:
            endpoint.register(link.BUTTON_PRESS.name, self.handle_button_press, requires_journal=True)
        except link.LinkError:
            pass

    def handle_button_press(self, platform: str, data: dict[str, Any]) -> dict[str, Any]:
        """허브가 넘긴 단추 누름을 작업 기록으로 한 번만 실행하고 처음 결과를 돌려준다."""
        press_id = str(data["press_id"])
        extension = str(data["extension"])
        value = str(data["value"])
        journal = getattr(self._client, "journal", None)
        if journal is None:
            raise Refused(501, "unsupported")
        try:
            attempt = journal.begin(link.BUTTON_PRESS.name, press_id, data, {"extension": extension, "value": value})
        except link.LinkError as exc:
            if exc.reason == "conflict":
                return link.BUTTON_RESULT.build(
                    press_id=press_id, handled=False, reason="conflict", answer=_UNKNOWN_BUTTON_TEXT,
                )
            raise
        if attempt.status == "done":
            saved = attempt.job.result or {}
            if saved.get("reason") == "unknown" and "handled" not in saved:
                return link.BUTTON_RESULT.build(press_id=press_id, handled=False, reason="unknown")
            return link.BUTTON_RESULT.build(
                press_id=press_id,
                handled=bool(saved.get("handled", False)),
                reason=str(saved.get("reason", "")),
                answer=str(saved.get("answer", "")),
            )
        if attempt.status == "busy":
            return link.BUTTON_RESULT.build(press_id=press_id, handled=False, reason="busy")

        result: dict[str, Any] = {"handled": False, "reason": "error", "answer": _UNKNOWN_BUTTON_TEXT}
        try:
            with self._lock:
                handler = self._buttons.get(extension)
            if handler is None:
                result = {"handled": False, "reason": "off", "answer": _UNKNOWN_BUTTON_TEXT}
            elif not telegram.BUTTON_DATA.fullmatch(value):
                result = {"handled": False, "reason": "error", "answer": _UNKNOWN_BUTTON_TEXT}
            else:
                try:
                    answer = handler(value)
                    result = {"handled": True, "reason": "", "answer": (answer or "확인했습니다")[:190]}
                except Exception:  # noqa: BLE001 - 확장 예외가 단추 처리를 미완료로 남기지 않게 한다
                    result = {"handled": False, "reason": "error", "answer": _UNKNOWN_BUTTON_TEXT}
        finally:
            journal.complete(attempt.job, result)
        self.button_presses += 1
        return link.BUTTON_RESULT.build(
            press_id=press_id, handled=bool(result["handled"]),
            reason=str(result["reason"]), answer=str(result["answer"]),
        )
