"""플랫폼 프로세스의 후처리 인계 전송."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Callable

from ..core import link
from ..core.link_http import MAX_BODY, LinkClient

if TYPE_CHECKING:
    from ..core.store import Store
    from .state_link import HubStatus, StateClient

log = logging.getLogger("live_recorder.instance.handoff")

DEFAULT_RETRY_INTERVAL = 1.0
MAX_RETRY_INTERVAL = 300.0
RETENTION_SECONDS = 30 * 86400
PRUNE_INTERVAL = 3600.0
IDLE_WAIT = 60.0

RowSignature = tuple[str, str, int, int]


class HandoffSender:
    """저장소에 쌓인 후처리 인계를 오래된 것부터 하나씩 허브로 보낸다."""

    def __init__(
        self,
        client: StateClient,
        *,
        store: Store | None = None,
        http_client: LinkClient | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
        max_retry_interval: float = MAX_RETRY_INTERVAL,
        prune_interval: float = PRUNE_INTERVAL,
    ) -> None:
        self._client = client
        self._store_override = store
        self._platform = client.platform.id
        self._http = http_client or LinkClient(
            self._platform,
            client.config.secret,
            client.config.scheme,
            client.config.host,
            client.config.port,
            link.PLATFORM_TO_HUB,
        )
        self._clock = clock
        self._mono = monotonic
        self._retry_interval = retry_interval
        self._max_retry_interval = max_retry_interval
        self._prune_interval = prune_interval
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._hooked_store: Store | None = None
        self._last_error: str | None = None
        self._last_prune = 0.0
        self._hub_ready = False
        self._need_hub_signal = False
        self._reset_backoff = False
        self._deferred: dict[RowSignature, tuple[float, float]] = {}
        self.sent = 0
        self.rejected = 0

    def _store(self) -> Store | None:
        if self._store_override is not None:
            return self._store_override
        return self._client.engine.store

    def _hub_supports_handoff(self) -> bool:
        status = self._client.status
        return status is not None and "handoff" in status.features

    def _trigger(self) -> None:
        loop = self._loop
        wake = self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)

    def _on_status(self, status: HubStatus) -> None:
        supported = "handoff" in status.features
        if supported and (not self._hub_ready or self._need_hub_signal):
            self._hub_ready = True
            self._need_hub_signal = False
            self._reset_backoff = True
            self._trigger()
        elif not supported:
            self._hub_ready = False

    def _on_state_error(self, _reason: str) -> None:
        self._hub_ready = False

    def _on_new_handoff(self) -> None:
        self._trigger()

    def _log_send_error(self, reason: str) -> None:
        if reason != self._last_error:
            log.warning(
                "허브로 후처리 인계를 보내지 못했습니다: %s",
                reason,
                extra={"event": "handoff_send_failed", "platform": self._platform, "reason": reason},
            )
            self._last_error = reason

    def _defer_row(self, sig: RowSignature) -> None:
        prev_delay = self._deferred.get(sig, (0.0, 0.0))[1]
        row_delay = min(self._max_retry_interval, prev_delay * 2) if prev_delay > 0 else self._retry_interval
        self._deferred[sig] = (self._mono() + row_delay, row_delay)

    def _next_deferred_wait(self) -> float:
        if not self._deferred:
            return IDLE_WAIT
        now = self._mono()
        soonest = min(next_at - now for next_at, _ in self._deferred.values())
        return max(0.01, min(IDLE_WAIT, soonest))

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._hub_ready = self._hub_supports_handoff()
        if self._on_status not in self._client.status_hooks:
            self._client.status_hooks.append(self._on_status)
        if self._on_state_error not in self._client.error_hooks:
            self._client.error_hooks.append(self._on_state_error)
        store = self._store()
        if store is not None:
            if self._on_new_handoff not in store.handoff_hooks:
                store.handoff_hooks.append(self._on_new_handoff)
            self._hooked_store = store
        self._task = asyncio.create_task(self._run(), name="hub-handoff-sender")

    async def stop(self) -> None:
        if self._on_status in self._client.status_hooks:
            self._client.status_hooks.remove(self._on_status)
        if self._on_state_error in self._client.error_hooks:
            self._client.error_hooks.remove(self._on_state_error)
        if self._hooked_store is not None:
            with contextlib.suppress(ValueError):
                self._hooked_store.handoff_hooks.remove(self._on_new_handoff)
            self._hooked_store = None
        if self._stop is not None:
            self._stop.set()
        if self._wake is not None:
            self._wake.set()
        task = self._task
        self._task = None
        self._loop = None
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def prune_if_due(self) -> int:
        store = self._store()
        if store is None:
            return 0
        now_mono = self._mono()
        if self._last_prune != 0.0 and now_mono - self._last_prune < self._prune_interval:
            return 0
        self._last_prune = now_mono
        cutoff = self._clock() - RETENTION_SECONDS
        return await asyncio.to_thread(store.prune_handoffs, older_than=cutoff)

    async def send_once(self) -> str:
        """보낼 수 있는 가장 오래된 줄 하나를 보낸다.

        결과: `idle`(없음·미지원), `waiting`(모든 미전송 줄이 개별 대기 중),
        `sent`(받음·거부로 마감), `deferred_item`(이 줄만 미루고 다음 줄 진행), `retry`(전송 실패로 전체 백오프).
        """
        store = self._store()
        if store is None or not self._hub_supports_handoff():
            return "idle"
        rows = await asyncio.to_thread(store.pending_handoffs, None)
        if not rows:
            self._deferred.clear()
            return "idle"

        active_sigs = {
            (str(r["key"]), str(r["path"]), int(r["size"]), int(r["mtime_ns"]))
            for r in rows
        }
        for stale in [s for s in self._deferred if s not in active_sigs]:
            del self._deferred[stale]

        now_mono = self._mono()
        chosen = None
        chosen_sig: RowSignature | None = None
        for cand in rows:
            sig: RowSignature = (str(cand["key"]), str(cand["path"]), int(cand["size"]), int(cand["mtime_ns"]))
            next_at = self._deferred.get(sig, (0.0, 0.0))[0]
            if next_at <= now_mono:
                chosen = cand
                chosen_sig = sig
                break
        if chosen is None or chosen_sig is None:
            return "waiting"

        key, path, size, mtime_ns = chosen_sig
        payload = {
            "key": key,
            "session": int(chosen["session_id"]),
            "path": path,
            "size": size,
            "mtime_ns": mtime_ns,
            "kind": str(chosen["kind"]),
        }
        try:
            encoded = json.dumps(link.HANDOFF.build(**payload), ensure_ascii=False).encode("utf-8")
            if len(encoded) > MAX_BODY:
                raise link.LinkError("too_long")
        except (link.LinkError, UnicodeEncodeError, ValueError) as exc:
            reason = exc.reason if isinstance(exc, link.LinkError) else "encoding"
            log.warning(
                "허브로 보낼 수 없는 후처리 인계를 거부로 마감합니다: %s (%s)",
                key,
                reason,
                extra={"event": "handoff_rejected", "platform": self._platform, "reason": reason},
            )
            self._deferred.pop(chosen_sig, None)
            await asyncio.to_thread(
                store.mark_handoff_rejected,
                key,
                path=path,
                size=size,
                mtime_ns=mtime_ns,
                now=self._clock(),
            )
            self.rejected += 1
            return "sent"

        try:
            reply = await asyncio.to_thread(self._http.send, link.HANDOFF_PATH, payload)
        except link.LinkError as exc:
            if exc.reason == "transport":
                self._need_hub_signal = True
                self._log_send_error(exc.reason)
                return "retry"
            self._defer_row(chosen_sig)
            self._log_send_error(exc.reason)
            return "deferred_item"
        except Exception:  # noqa: BLE001
            self._need_hub_signal = True
            self._log_send_error("send_failed")
            return "retry"

        if reply.get("key") != key:
            self._defer_row(chosen_sig)
            self._log_send_error("key_mismatch")
            return "deferred_item"

        self._deferred.pop(chosen_sig, None)
        self._last_error = None
        if reply.get("accepted") is True:
            raw_job = reply.get("job")
            job = str(raw_job) if raw_job is not None else None
            await asyncio.to_thread(
                store.mark_handoff_accepted,
                key,
                path=path,
                size=size,
                mtime_ns=mtime_ns,
                job=job,
                now=self._clock(),
            )
            self.sent += 1
            return "sent"

        log.warning(
            "허브가 후처리 인계를 거부했습니다: %s",
            key,
            extra={"event": "handoff_rejected", "platform": self._platform, "reason": "hub_rejected"},
        )
        await asyncio.to_thread(
            store.mark_handoff_rejected,
            key,
            path=path,
            size=size,
            mtime_ns=mtime_ns,
            now=self._clock(),
        )
        self.rejected += 1
        return "sent"

    async def _run(self) -> None:
        assert self._wake is not None and self._stop is not None
        delay = self._retry_interval
        while not self._stop.is_set():
            self._wake.clear()
            if self._reset_backoff:
                delay = self._retry_interval
                self._deferred.clear()
                self._reset_backoff = False
            try:
                await self.prune_if_due()
                outcome = await self.send_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log_send_error(type(exc).__name__)
                outcome = "retry"
            if outcome in ("sent", "deferred_item"):
                delay = self._retry_interval
                continue
            if outcome == "waiting":
                delay = self._retry_interval
                if self._wake.is_set() or self._stop.is_set():
                    continue
                await self._wait(self._next_deferred_wait())
                continue
            if outcome == "idle":
                delay = self._retry_interval
                if self._wake.is_set() or self._stop.is_set():
                    continue
                await self._wait(IDLE_WAIT)
                continue
            wait_for = delay
            delay = min(self._max_retry_interval, delay * 2)
            await self._wait_backoff(wait_for)

    async def _wait_backoff(self, duration: float) -> None:
        assert self._wake is not None and self._stop is not None
        deadline = self._mono() + duration
        while not self._stop.is_set():
            if self._reset_backoff:
                return
            remaining = deadline - self._mono()
            if remaining <= 0:
                return
            self._wake.clear()
            if self._reset_backoff or self._stop.is_set():
                return
            await self._wait(remaining)

    async def _wait(self, timeout: float) -> None:
        assert self._wake is not None and self._stop is not None
        waits = [asyncio.create_task(self._stop.wait()), asyncio.create_task(self._wake.wait())]
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
