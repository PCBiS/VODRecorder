"""플랫폼 프로세스의 선택·상태 보고 접점."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable
from urllib.parse import urlsplit

from ..core import installed, link, roles, secretstore
from ..core import store as st
from ..core.config import ConfigError
from ..core.link_http import MAX_BODY, LinkClient, LinkEndpoint
from ..recording.maintenance import CORE_DOT_DIRS
from . import handoff, hub_settings, link_notify, scope
from .peers import HubPeers
from .link_journal import LinkJournal, Recovery

if TYPE_CHECKING:
    from ..core.extensions import ExtensionHost
    from ..platforms.base import Platform
    from ..recording.engine import Engine

log = logging.getLogger("live_recorder.instance.state_link")

STATE_PATH = link.STATE_PATH
FEATURES = ("state",)
HUB_FEATURES = ("state", "handoff")
MAX_NUMBER = 2**63 - 1
DEFAULT_INTERVAL = 5.0
MAX_BACKOFF = 15.0

URL_ENV = roles.ENV_HUB_URL
SECRET_ENV = roles.ENV_LINK_SECRET
SECRET_FILE_ENV = roles.ENV_LINK_SECRET_FILE
INTERVAL_ENV = "LIVE_RECORDER_LINK_INTERVAL"


@dataclass(frozen=True)
class LinkConfig:
    scheme: str
    host: str
    port: int | None
    secret: link.Secret
    interval: float


def _read_config(platform: str | None) -> LinkConfig | None:
    # 역할과 관계없이 자식 환경과 진단에서 빠지게 먼저 꺼낸다.
    raw = os.environ.pop(SECRET_ENV, "")
    filename = os.environ.pop(SECRET_FILE_ENV, "")
    url = os.environ.get(URL_ENV, "")
    if not platform or not (url.strip() or raw.strip() or filename.strip()):
        return None  # 혼자 뜨는 방식: 플랫폼 역할이 아니거나 접점 값을 하나도 주지 않았다
    # 하나라도 주었으면 허브에 물린 플랫폼이다. 값이 모자라거나 틀리면 뜨지 않는다:
    # 혼자 뜨는 방식으로 풀리면 허브의 서명 없이 닿는 요청을 자기 로그인으로 받게 된다
    try:
        if not url or not (raw or filename) or (filename and raw):
            raise ValueError
        if filename:
            with Path(filename).open("rb") as file:
                data = file.read(4097)
            if len(data) > 4096:
                raise ValueError
            raw = data.decode("utf-8")
        if len(raw) > 4096 or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or not re.fullmatch(r"[a-zA-Z0-9.:%_-]+", parts.hostname)
                or parts.path not in ("", "/") or "?" in url or "#" in url):
            raise ValueError
        port = parts.port
        if port == 0:
            raise ValueError
        interval = float(os.environ.get(INTERVAL_ENV, str(DEFAULT_INTERVAL)))
        if not math.isfinite(interval) or not 0.1 <= interval <= 60:
            raise ValueError
        return LinkConfig(parts.scheme, parts.hostname, port, link.Secret.from_text(raw), interval)
    except (OSError, ValueError):
        log.error("허브 접점 설정을 읽을 수 없습니다", extra={"event": "link_config_invalid"})
        raise ConfigError(
            "허브 접점 설정이 모자라거나 잘못됐습니다. 허브에 물린 플랫폼은 "
            f"{URL_ENV}와 {SECRET_ENV}(또는 {SECRET_FILE_ENV} 가운데 하나만)가 모두 맞아야 뜹니다. "
            "허브 없이 혼자 띄우려면 이 값들을 모두 빼십시오") from None


@dataclass(frozen=True)
class HubStatus:
    features: tuple[str, ...]
    others_recording: str
    held_paths: tuple[str, ...] | None
    disk_ok: bool
    disk_free_bytes: int | None
    notify_enabled: bool | None = None
    dotdir_quarantine_enabled: bool | None = None
    fm_enabled: bool | None = None
    fm_roots: tuple[str, ...] | None = None
    fm_readonly: bool | None = None
    fm_show_hidden: bool | None = None
    fm_trash: bool | None = None
    fm_zip_max_gib: int | None = None


class StateTransport:
    def __init__(self, config: LinkConfig, platform: str) -> None:
        self.client = LinkClient(platform, config.secret, config.scheme, config.host, config.port, link.PLATFORM_TO_HUB)

    def exchange(self, report: dict[str, Any]) -> tuple[dict[str, Any], HubStatus]:
        reply = self.client.send(STATE_PATH, report)
        version = reply["link_version"]
        features = link.check_peer(version, reply["features"], HUB_FEATURES)
        if "state" not in features:
            raise link.LinkError("feature")
        disk_free = reply.get("disk_free_bytes")
        if reply["selection"] > MAX_NUMBER or (disk_free is not None and disk_free > MAX_NUMBER):
            raise link.LinkError("range")
        held = reply.get("held_paths")
        fm_roots = reply.get("fm_roots")
        return reply, HubStatus(
            features, reply["others_recording"], tuple(held) if held is not None else None,
            reply["disk_ok"], disk_free,
            notify_enabled=reply.get("notify_enabled"),
            dotdir_quarantine_enabled=reply.get("dotdir_quarantine_enabled"),
            fm_enabled=reply.get("fm_enabled"),
            fm_roots=tuple(fm_roots) if fm_roots is not None else None,
            fm_readonly=reply.get("fm_readonly"),
            fm_show_hidden=reply.get("fm_show_hidden"),
            fm_trash=reply.get("fm_trash"),
            fm_zip_max_gib=reply.get("fm_zip_max_gib"),
        )


def _bounded_report(**values: Any) -> dict[str, Any]:
    """점 폴더는 전부 또는 없음이다. 표시 목록은 항목 수와 실제 JSON 바이트 한도를 모두 지킨다."""
    fields = {field.name: field for field in link.STATE_REPORT.fields}
    # 목록 이외의 필드와 잘림 표시를 위한 자리. 긴 경로가 많은 busy_paths는 마지막에 채운다.
    remaining = MAX_BODY - 4096
    truncated = []
    values["dot_dirs_complete"] = True
    for name in ("dot_dirs", "extensions", "enabled_extensions", "tools", "button_extensions", "roots", "busy_paths"):
        items = values[name]
        kept: list[str] = []
        budget = remaining
        for item in items:
            if len(kept) >= min(fields[name].limit, link.MAX_ITEMS) or len(item) > link.MAX_TEXT:
                break
            try:
                size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
            except UnicodeEncodeError:
                break
            if size > budget:
                break
            budget -= size
            kept.append(item)
        if len(kept) != len(items):
            if name == "dot_dirs":
                values[name] = []
                values["dot_dirs_complete"] = False
                continue
            truncated.append(name)
        remaining = budget
        values[name] = kept
    return link.STATE_REPORT.build(**values, truncated_fields=truncated, busy_paths_truncated="busy_paths" in truncated)


class StateClient:
    def __init__(self, config: LinkConfig, engine: Engine, platform: Platform,
                 extensions: ExtensionHost | None) -> None:
        self.config = config
        self.engine = engine
        self.platform = platform
        self.extensions = extensions
        self.transport = StateTransport(config, platform.id)
        self.generation = link.new_boot(time.time_ns())
        self.seq = 0
        self._endpoint: LinkEndpoint | None = None
        self.journal: LinkJournal | None = None
        self.recoveries: dict[str, Recovery] = {}
        self.restorers: list[Callable[[Path], None]] = []  # 복구보다 먼저 끝난 줄을 읽는다. 실패하면 기록을 못 쓰는 것으로 본다
        self.status: HubStatus | None = None
        self.status_hooks: list[Callable[[HubStatus], None]] = []
        self.error_hooks: list[Callable[[str], None]] = []
        self._changing = False
        self._selection_error: str | None = None
        self._state_path = engine.cfg.instance_dir / "link.json"  # 플랫폼 역할에서만 돈다: <자료>/<플랫폼>/link.json
        self._saved_count: int | None = None
        self._readable = True  # 읽지 못한 상태 파일은 새 선택을 받을 때까지 그대로 둔다
        self.applied_selection, self.selected = self._restore()
        self._kick = asyncio.Event()  # 다음 주기를 기다리지 않고 보고한다
        self._waiters: list[asyncio.Future[bool]] = []
        self._running = False
        self.peers = engine.peers = HubPeers(self.sync, self._kick.set, self._saved_count)
        engine.link_allows_recording = self.allows_recording
        hub_settings.attach_store_overlay(engine, self)
        self.handoff = handoff.HandoffSender(self)
        if not getattr(engine, "started", False):
            engine.notifier = link_notify.LinkNotifier(engine.cfg, self)  # type: ignore[assignment]

    @classmethod
    def from_env(cls, engine: Engine, platform: Platform | None,
                 extensions: ExtensionHost | None = None) -> StateClient | None:
        config = _read_config(scope.platform())
        # 잠금과 관문은 프로세스의 범위(명령줄이 같은 환경변수로 정한다)를 보고, 접점은 여기서 읽은 값을 쓴다.
        # 둘이 어긋난 채로는 뜨지 않는다(한쪽만 "허브에 물림"이면 관문이 엉뚱한 방식으로 열린다)
        if (config is not None) != scope.attached():
            raise ConfigError("허브 접점 설정과 이 프로세스의 범위가 맞지 않습니다. "
                              f"{URL_ENV}와 {SECRET_ENV}는 기동할 때의 환경변수로만 줍니다")
        return cls(config, engine, platform, extensions) if config is not None and platform is not None else None

    def web_endpoint(self) -> LinkEndpoint:
        """관문을 붙이는 web에서만 부른다. serve에는 제어 입구가 없다."""
        if self._endpoint is None:
            self._endpoint = LinkEndpoint(link.HUB_TO_PLATFORM, {self.platform.id: self.config.secret},
                                          journal_ready=lambda: self.journal is not None)
        return self._endpoint

    @property
    def features(self) -> tuple[str, ...]:
        if self._endpoint is None:
            return FEATURES
        return (*FEATURES, link.FORWARD, *self._endpoint.features)

    def _restore(self) -> tuple[int, bool]:
        try:
            saved = secretstore.read_json(self._state_path)
            if not saved:
                return 0, False
            count = saved.get("platforms")
            if type(count) is int and count >= 1:
                self._saved_count = count
            number, selected = saved.get("selection"), saved.get("selected")
            if number is None and selected is None and self._saved_count is not None:
                return 0, False  # 아직 고른 적이 없고 플랫폼 수만 적어 두었다
            if type(number) is int and 0 < number <= MAX_NUMBER and type(selected) is bool:
                return number, selected
        except (OSError, ValueError):
            pass
        self._readable = False
        log.warning("저장한 허브 선택을 읽을 수 없습니다", extra={"event": "link_selection_read_failed"})
        return 0, False

    def allows_recording(self) -> bool:
        return self.selected and not self._changing

    async def _save(self, number: int, selected: bool) -> None:
        saved: dict[str, Any] = {"selection": number, "selected": selected} if number > 0 else {}
        if self.peers.count is not None:
            saved["platforms"] = self.peers.count
        await asyncio.to_thread(secretstore.write_json, self._state_path, saved)
        self._saved_count, self._readable = self.peers.count, True

    async def sync(self) -> bool:
        """지금 상태를 실은 보고를 새로 보내고 답을 받았으면 참이다. 답을 받지 못했거나 보고가 돌지 않으면 거짓이다.

        보고와 선택 적용은 보고 작업만 한다. 부른 쪽(다운로드)이 선택 적용을 떠안으면 자기가 멈추기를 기다리게 된다.
        """
        if not self._running:
            return False
        waiter: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        self._kick.set()
        return await waiter

    def _answer(self, waiters: list[asyncio.Future[bool]], ok: bool) -> None:
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(ok)

    def _reported_selected(self) -> bool:
        return self.selected and self.engine.platform_on(self.platform.id)

    def report(self) -> dict[str, Any]:
        engine, platform_id = self.engine, self.platform.id
        host = self.extensions
        selected = self._reported_selected()
        workers = {cid: w for (pid, cid), w in engine.workers.items() if pid == platform_id}
        live = {cid for cid, (is_live, _) in engine.live_states(platform_id).items() if is_live}
        live.update(cid for cid, w in workers.items() if w.in_broadcast or w.recording)
        roots: set[str] = set()
        try:
            roots.add(str(st.output_root(engine.cfg.record_root)))
        except st.ValidationError:
            pass
        roots.update(
            ch.output_dir
            for ch in engine.store.list_channels()
            if ch.platform == platform_id and st.output_dir_problem(engine.cfg.record_root, ch.output_dir) is None
        )
        busy = set(engine.locked_paths())
        enabled: list[str] = []
        if host is not None:
            roots.update(path for path, _, _ in host.file_roots())
            busy.update(str(path) for path in host.lock_targets())
            enabled = [ext.name for ext in host.active]
        unfinished = len(engine.store.unfinalized_sessions())
        # 다운로드의 "녹화 중 멈춤"과 같은 기준이다: 녹화·방송 세션 안인 채널, 열린 세션, 남은 마무리
        active = max(sum(w.recording or w.in_broadcast for w in workers.values()), len(engine.store.open_sessions()))
        tools = ["ffmpeg", "ffprobe", "receiver"]  # 엔진 기동 점검을 통과한 뒤에만 보낸다
        if engine.platform_on(platform_id):
            tools.extend(self.platform.tool_names)
        return _bounded_report(
            link_version=link.LINK_VERSION, features=list(self.features), platform=platform_id,
            generation=self.generation, seq=self.seq, applied_selection=self.applied_selection, selected=selected,
            recording=sum(w.recording for w in workers.values()), live=len(live),
            unfinished=unfinished, activity_count=active + unfinished, reserved_bytes=self.peers.reserved(),
            key_extras=sorted(host.key_extras()) if host else [],
            extensions=sorted(set(installed.extensions()) | set(enabled)), enabled_extensions=sorted(enabled),
            tools=sorted(set(tools)), roots=sorted(roots), dot_dirs=sorted(set(CORE_DOT_DIRS) | set(engine.ext_dot_dirs())),
            busy_paths=sorted(busy), button_extensions=sorted(set(enabled) & set(engine.notifier.button_owners())),
            opt_in=bool(self.platform.opt_in), name=self.platform.name,
            # 허브에 기록이 없으면(허브 DB를 잃었거나 옮겨 온 자료) 허브가 이 값으로 선택을 잇는다
            applied_selected=self.selected if self.applied_selection > 0 else None,
        )

    def _defer(self, reason: str) -> None:
        if reason != self._selection_error:
            log.warning("허브 선택 적용을 미룹니다: %s", reason,
                        extra={"event": "link_selection_pending", "reason": reason})
        self._selection_error = reason

    async def _apply(self, reply: dict[str, Any]) -> None:
        number, desired = reply["selection"], reply["selected"]
        if number <= self.applied_selection:
            return
        async with self.engine.platform_selection_lock:
            platform_id = self.platform.id
            before = self._reported_selected()
            # 켜야 쓰는 플랫폼의 고지 동의는 허브가 지킨다: 허브는 동의 기록이 있을 때만 켜짐을 보낸다
            self._changing = not desired  # 열린 세션 검사부터 DB 반영까지 새 방송 진입을 막는다
            try:
                if desired:
                    if not self.engine.platform_on(platform_id):
                        await self.engine.enable_platform(platform_id)
                else:
                    await self.engine.disable_platform(platform_id)
                await self._save(number, desired)
                self.applied_selection, self.selected = number, desired
                self._selection_error = None
            except (PermissionError, ValueError):
                self._defer("enable_refused" if desired else "disable_refused")
            except OSError:
                self._defer("selection_io")
            finally:
                self._changing = False
                self.engine._wake_platform(platform_id)
                # 끄고 저장만 실패해도 보고할 값은 달라진다. 같은 상태로 재시도할 때는 주기를 지킨다.
                if before != self._reported_selected():
                    self._kick.set()

    async def tick(self) -> None:
        waiters, self._waiters = self._waiters, []  # 이 보고보다 먼저 부른 것만 이 답으로 끝낸다
        answered = False
        try:
            self.seq += 1
            reply, status = await asyncio.to_thread(self.transport.exchange, self.report())
            self.status = status
            self.peers.accept(reply)
            answered = True
        finally:
            self._answer(waiters, answered)
        for hook in self.status_hooks:
            hook(status)
        await self._apply(reply)
        if self._readable and self.peers.count != self._saved_count:
            with contextlib.suppress(OSError):  # 못 적으면 다음 보고 때 다시 적는다
                await self._save(self.applied_selection, self.selected)

    async def _run(self, stop: asyncio.Event) -> None:
        delay = self.config.interval
        last_error: str | None = None
        while not stop.is_set():
            self._kick.clear()
            try:
                await self.tick()
                delay = self.config.interval
                last_error = None
            except Exception as exc:  # 통신·보고 오류로 엔진을 멈추지 않고 받은 값이나 예외 문장은 기록하지 않는다
                reason = exc.reason if isinstance(exc, link.LinkError) else "exchange_failed"
                for hook in tuple(self.error_hooks):
                    hook(reason)
                if reason != last_error:
                    log.warning("허브 상태 보고를 마치지 못했습니다: %s", reason,
                                extra={"event": "link_exchange_failed", "reason": reason})
                    last_error = reason
                delay = min(MAX_BACKOFF, delay * 2)
            await self._pause(stop, delay)

    async def _pause(self, stop: asyncio.Event, delay: float) -> None:
        """다음 주기, 종료, 바로 보내라는 부름 가운데 먼저 온 것까지 기다린다."""
        waits = [asyncio.ensure_future(event.wait()) for event in (stop, self._kick)]
        try:
            await asyncio.wait(waits, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()


@contextlib.asynccontextmanager
async def reporting(client: StateClient | None) -> AsyncIterator[None]:
    if client is None:
        yield
        return
    # 엔진이 인스턴스 잠금을 쥔 뒤, 첫 보고와 웹 입구를 열기 전에 이전 세대의 작업을 판정한다.
    journal = None
    try:
        try:
            journal = LinkJournal(client.engine.cfg.instance_dir, client.generation)
            for restore in client.restorers:
                await asyncio.to_thread(restore, client.engine.cfg.instance_dir)
            await asyncio.to_thread(journal.recover, client.recoveries)
        except Exception as exc:
            log.error("제어 작업 기록을 사용할 수 없습니다: %s", type(exc).__name__,
                      extra={"event": "link_journal_unavailable", "reason": type(exc).__name__})
        else:
            client.journal = journal
        stop = asyncio.Event()
        client._running = True
        client.handoff.start()
        task = asyncio.create_task(client._run(stop), name="hub-state-link")
        try:
            yield
        finally:
            client._running = False
            stop.set()
            await client.handoff.stop()
            await task
            client._answer(client._waiters, False)
    finally:
        client.journal = None
        if journal is not None:
            journal.close()
