"""녹화 코어: 채널 감시, 수신기 실행, 재접속, 종료 처리.

채널마다 작업자(ChannelWorker) 하나가 돈다. 상태는 다섯 가지다.
"""

from __future__ import annotations

import asyncio
import fcntl
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from ..core import childenv
from ..core import extensions
from ..core import gate as gate_mod
from ..core import naming
from ..core.pathguard import guard
from ..instance.peers import Alone
from ..core import codec as codec_mod
from ..core import quality
from ..core import store as st
from ..core.config import AppConfig, Settings
from ..core.events import EventBus
from ..core.locks import AlreadyRunning, InstanceLock, InstanceLocks, StartupError  # noqa: F401  (옛 자리의 이름을 그대로 내보낸다)
from ..instance import scope, state_link
from ..platforms import credentials, registry
from ..platforms.base import (ApiError, BroadcastChanged, clean_text, ChannelLookupNeeded, ChannelParseError, LiveInfo, Platform,
                              PlatformClient, TimeMachineUnavailable, Verdict, stream_allowed)
from .finalize import REMUX_SUFFIX, Finalizer, _safe_log, retry_source, session_output_problem
from .maintenance import DEFAULT_MAINTENANCE_INTERVAL, DEFAULT_QUARANTINE_AGE_SECONDS, MaintenanceRunner
from .merge import Merger
from .pastwork import PastWork
from ..core.naming import AUDIO_PART_SUFFIX, KST, PART_SUFFIX, audio_part
from ..notify import Notifier
from .receiver import EXIT_UNSUPPORTED

log = logging.getLogger("live_recorder.engine")
rlog = logging.getLogger("live_recorder.receiver")



def _obj_particle(word: str) -> str:
    """목적격 조사(을/를). 마지막 글자가 한글이고 받침이 있으면 '을', 아니면 '를'."""
    ch = word[-1:] if word else ""
    if "가" <= ch <= "힣":
        return "을" if (ord(ch) - 0xAC00) % 28 else "를"
    return "를"

@dataclass
class Timings:
    """시간 상수. 시험에서 줄여 쓴다."""

    backoff_steps: tuple[float, ...] = (5.0, 15.0, 60.0)  # 그 뒤는 확인 주기
    max_same_failures: int = 5  # 넘으면 오류 표시
    stop_grace: float = 10.0  # 종료 신호 뒤 기다리는 시간
    post_end_suppress: float = 60.0
    unknown_recheck_interval: float = 10.0  # 판정 불가면 주기를 다 기다리지 않고 다시 본다
    unknown_recheck_max: int = 3
    meta_retry_interval: float = 1.0
    meta_retry_max: int = 5
    control_poll: float = 1.0
    idle_poll: float = 1.0
    monitor_poll: float = 1.0
    progress_save: float = 2.0  # 갑자기 꺼졌을 때 이어받을 지점이 이만큼까지 묵을 수 있다(그만큼 겹친다)
    shutdown_deadline: float = 25.0
    # 수신기에 넘기는 값
    segment_timeout: float = 15.0
    segment_attempts: int = 12
    stream_timeout: float = 60.0
    refresh_attempts: int = 3
    refresh_delay: float = 3.0
    reload_interval: float | None = None
    cookie_check_interval: float = 24 * 3600.0  # 하루 한 번
    cookie_check_min_gap: float = 600.0  # 성인 방송 실패로 인한 확인은 10분에 한 번까지
    # 시험용. 설정 검증의 하한(확인 주기 10초, 정체 5초)보다 짧게 돌릴 때만 쓴다
    check_interval_override: float | None = None
    stall_override: float | None = None
    endlist_wait_override: float | None = None  # 설정값 대신 쓸 대기(초)
    # 플랫폼이 확인을 막으면(봇 확인 요구, HTTP 429) 그 채널의 확인을 이만큼 늦춘다(마지막 값이 상한)
    throttle_steps: tuple[float, ...] = (300.0, 600.0, 1200.0)
    # 시험용. 플랫폼의 최소 확인 간격 대신 쓸 값. None이면 플랫폼 값을 따른다
    min_interval_override: float | None = None
    # 시험용. 채널 사이 간격 대신 쓸 값과 앞줄 간격의 하한(원래 1초)
    gate_interval_override: float | None = None
    gate_front_floor: float = 1.0
    endlist_grace: float = 300.0  # 5분. 종료 표시 뒤 이 시간이 지나도 같은 방송이 빈 채로 열리면 시작 실패로 센다
    merge_poll: float = 2.0  # 합치기 상태·일시정지 확인 주기
    merge_settle_seconds: float = 600.0  # 방송 끝난 뒤 자동 합치기까지 기다리는 시간
    live_look_interval: float = 300.0  # 녹화하는 동안 썸네일·연령 제한을 다시 묻는 간격
    maintenance_interval: float = DEFAULT_MAINTENANCE_INTERVAL  # 점 폴더 격리·파일 없는 기록 점검 주기
    quarantine_max_age_seconds: float = DEFAULT_QUARANTINE_AGE_SECONDS  # 격리 보관 기한(7일)


def jitter_factor(channel_id: str) -> float:
    """채널마다 고정된 ±15% 어긋남."""
    return 1.0 + ((zlib.crc32(channel_id.encode()) % 3001) / 10000.0 - 0.15)



# ---- 로그에 받은 스트림을 밝힌다 ----
_SOURCE_TEXT = {"timemachine": "타임머신", "live": "일반"}


_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_SNAP_FIELDS = ("bytes", "media_seconds", "first_media_time", "last_media_time", "last_seq", "first_seq")
_COUNT_FIELDS = ("segments", "audio_segments", "gaps", "refreshes",
                 "segment_token_400", "segment_4xx", "segment_5xx", "segment_gone", "init_dropped")


def _code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE_RE.fullmatch(value) else None


def _nonneg_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def _short(value: Any, limit: int = 100) -> str:
    return value[:limit] if isinstance(value, str) else ""


def track_text(track: quality.Track | None, wanted: str, prefer: str, source: str) -> str:
    """녹화 시작 줄의 괄호 안: `고른 화질 1080p60 HEVC 8.0Mbps · 설정 1080p, 코덱 H.264 우선 · 타임머신 수신`."""
    if track is None:
        picked = "고른 화질 없음(재생목록에서 고름)"
    else:
        picked = f"고른 화질 {track.height}p" if track.height else f"고른 화질 {track.track_id}"
        if track.fps:
            picked += str(int(round(track.fps)))
        picked += " " + (codec_mod.label(track.codec) if track.codec else "코덱 모름")
        if track.bitrate:
            picked += f" {track.bitrate / 1_000_000:.1f}Mbps"
    pref = "코덱 상관없음" if prefer == codec_mod.ANY else f"코덱 {codec_mod.label(prefer)} 우선"
    return f"{picked} · 설정 {wanted}, {pref} · {_SOURCE_TEXT.get(source, source)} 수신"


def stream_fields(ev: dict[str, Any]) -> dict[str, Any]:
    """수신기 `start` 이벤트에서 로그 필드로 옮길 값. 수신기가 낸 값이라도 모양을 다시 본다."""
    offered = ev.get("offered")
    return {
        "codec": _short(ev.get("codec"), 20) or None,
        "codecs": _short(ev.get("codecs")) or None,
        "width": int(w) if (w := _num(ev.get("width"))) else None,
        "height": int(h) if (h := _num(ev.get("height"))) else None,
        "frame_rate": _num(ev.get("frame_rate")),
        "bandwidth": int(b) if (b := _num(ev.get("bandwidth"))) else None,
        "separate_audio": bool(ev.get("separate_audio")),
        "start_seq": ev.get("start_seq") if isinstance(ev.get("start_seq"), int) and not isinstance(ev.get("start_seq"), bool) else None,
        "offered": [_short(x, 60) for x in offered[:20] if isinstance(x, str)] if isinstance(offered, list) else None,
    }


def stream_text(ev: dict[str, Any], source: str) -> str:
    """`HEVC 1920x1080 60fps 8.0Mbps (hvc1.1.6.L153.90,mp4a.40.2) · 타임머신 수신 · 변형 4개 가운데`."""
    f = stream_fields(ev)
    parts = [codec_mod.label(f["codec"])]
    if f["width"] and f["height"]:
        parts.append(f"{f['width']}x{f['height']}")
    elif f["height"]:
        parts.append(f"{f['height']}p")
    if f["frame_rate"]:
        parts.append(f"{f['frame_rate']:g}fps")
    if f["bandwidth"]:
        parts.append(f"{f['bandwidth'] / 1_000_000:.1f}Mbps")
    text = " ".join(parts)
    if f["codecs"]:
        text += f" ({f['codecs']})"
    text += f" · {_SOURCE_TEXT.get(source, source)} 수신"
    if f["separate_audio"]:
        text += " · 음성 따로 받음"
    if f["offered"]:
        text += f" · 변형 {len(f['offered'])}개 가운데"
    return text


@dataclass
class RecResult:
    kind: str  # recheck | ended | disconnected | start_failed | stalled | user_stop | shutdown
    got_data: bool = False
    last_media_time: str | None = None
    session_id: int | None = None
    detail: str = ""
    file: str = ""
    seconds: float = 0.0
    exit_code: int | None = None
    codec: str = ""  # 이 파일에 받은 영상 코덱
    next_codec: str = ""  # 코덱이 바뀌어 끝났을 때 새 코덱
    last_seq: int | None = None


class ChannelWorker:
    def __init__(self, engine: "Engine", platform_id: str, channel_id: str):
        self.engine = engine
        self.platform_id = platform_id  # 채널은 (플랫폼, 채널 ID)로 식별한다
        self.platform: Platform = registry.get(platform_id)
        self.channel_id = channel_id
        self.wake = asyncio.Event()
        self.manual_once = False
        self.stop_requested = False
        self.remove_requested = False
        self.recording = False
        self.in_broadcast = False
        self.task: asyncio.Task | None = None
        # 마지막으로 본 방송의 썸네일 주소와 성인 여부(화면용. 녹화 판단에는 쓰지 않는다)
        self.live_image: str | None = None
        self.live_adult = False
        # 종료 표시로 끝난 방송: 방송 ID(live_id) → (처음 종료 표시를 본 시각(monotonic), (마지막 조각 시각, 번호)).
        # 메모리에만 둔다. 서버를 다시 띄우면 잊는다(그때는 시작 실패로 센다)
        self.endlist_seen: dict[str, tuple[float, tuple[str | None, int | None]]] = {}
        self.gate_flagged = False  # 이 채널 상태에 창구 멈춤을 보였다
        self.credential_problem: str | None = None  # 지금 알린 자격 문제("needed" | "rejected")
        self.no_stream_streak = 0  # 재생 주소를 주지 않은 판정 불가 연속 횟수
        self.no_stream: str | None = None  # 지금 알린 재생 주소 없음 문장
        self.disk_low = False  # 이 채널 상태에 디스크 부족을 보였다(원인이 풀릴 때 지운다)
        self._output_dir_problem: str | None = None
        self._output_dir_logged: tuple[str, str] | None = None
        self._not_recorded_logged: tuple[str, str] | None = None  # (live_id, reason)
        self.last_live: tuple[bool, float] | None = None  # 마지막 확정 확인 결과 (방송 중 여부, epoch 시각)
        self.last_live_id: str | None = None

    # ---- 도우미 ----
    @property
    def store(self) -> st.Store:
        return self.engine.store

    async def db(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def set_state(self, state: str | None = None, **fields: Any) -> None:
        await self.db(self.store.set_state, self.channel_id, state, platform=self.platform_id, **fields)

    async def check_live(self, rank: int = gate_mod.FRONT):
        """방송 확인. 플랫폼 접점으로 부르되 그 플랫폼의 요청 창구를 거친다.
        감시 확인은 WATCH, 다시 붙기·지금 확인·이어지는 재확인은 FRONT."""
        gate = self.engine.gate_for(self.platform_id)
        creds = await self.engine.load_credentials(self.platform_id)
        async with gate.slot(rank) as ticket:
            result = await self.engine.client_for(self.platform_id).check_live(self.channel_id, creds)
            if result.throttled:
                ticket.blocked()  # 플랫폼 창구 전체를 멈춘다
        return result

    def halted(self) -> bool:
        return self.engine.stopping or self.remove_requested

    async def sleep(self, seconds: float) -> None:
        """깨우면 일찍 돌아오는 잠."""
        if seconds <= 0 or self.halted():
            return
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def sleep_watching(self, seconds: float, auto_was: bool) -> None:
        """확인 주기 동안 자되, 자동 녹화 설정이 바뀌거나 조작이 오면 바로 깬다."""
        deadline = time.monotonic() + seconds
        while not self.halted():
            left = deadline - time.monotonic()
            if left <= 0 or self.manual_once:
                return
            await self.sleep(min(left, self.engine.t.idle_poll))
            if self.wake.is_set():
                return
            ch = await self.db(self.store.get_channel, self.channel_id, self.platform_id)
            if ch is None or ch.auto_record != auto_was:
                return

    def interval(self, settings: Settings) -> float:
        """그 플랫폼의 스캔 주기와 `감시 중인 채널 수 × 채널 사이 간격` 가운데 큰 값(바퀴가 겹치지 않는다).
        채널별 어긋남(±15%)은 창구가 대신하므로 없다. 플랫폼의 최소 확인 간격은 강제하지 않는다."""
        scan = self.engine.t.check_interval_override or self.engine.gate_values(self.platform_id)["scan"]
        return max(scan, self.engine.cycle_of(self.platform_id))

    async def note_gate(self, result, settings: Settings) -> None:
        """플랫폼 창구가 멈춰 있으면 이 채널의 상태에도 보인다. 풀리면 되돌린다."""
        gate = self.engine.gate_for(self.platform_id)
        if gate.paused():
            msg = await self.engine.pause_message(self.platform_id, getattr(result, "detail", "") if result else "")
            await self.set_state(st.BACKOFF, error=msg, error_flag=0)
            self.gate_flagged = True
        elif self.gate_flagged:
            self.gate_flagged = False
            await self.set_state(None, error=None, error_flag=0)

    async def clear_error(self, settings: Settings | None = None) -> None:
        """채널의 오류 표시는 지금 상태다. 정상 확인(방송 없음)이나 녹화 시작(첫 데이터) 때 앞선 실패의 표시를 지운다.
        지난 실패는 세션 기록과 로그에 남는다. 지금도 유효한 문제(창구 멈춤, 자격 문제, 디스크 부족)가 있으면 지우지 않는다.
        올라올 때 저장소에 남아 있던 낡은 표시도 여기서 지워진다(메모리의 표시 상태와 무관하게 저장값을 본다)."""
        if (self.gate_flagged or self.credential_problem is not None or self.no_stream is not None
                or self._output_dir_problem is not None or self.engine.gate_for(self.platform_id).paused()):
            return
        if self.disk_low:
            if settings is None:
                return
            ch = await self.db(self.store.get_channel, self.channel_id, self.platform_id)
            free = await asyncio.to_thread(self.engine.disk_free, Path(ch.output_dir)) if ch is not None else 0
            if free < settings.min_free_bytes:
                return
            self.disk_low = False
        state = await self.db(self.store.get_state, self.channel_id, self.platform_id)
        if state.get("error") or state.get("error_count") or state.get("error_flag"):
            await self.set_state(None, error=None, error_count=0, error_flag=0)

    async def note_credential_problem(self, result, settings: Settings, name: str) -> bool:
        """로그인이 필요한 방송이면 녹화 실패로 세지 않고 채널 상태에 보이고 한 번 알린다."""
        problem = result.credential_problem
        if problem is None:
            if self.credential_problem is not None:
                self.credential_problem = None
                await self.set_state(None, error=None, error_flag=0)
            return False
        msg = "쿠키가 필요합니다" if problem == "needed" else "쿠키가 만료됐거나 권한이 없습니다"
        await self.set_state(st.WATCHING, error=msg, error_flag=1)
        if self.credential_problem != problem:
            self.credential_problem = problem
            log.warning("로그인이 필요한 방송: %s", problem,
                        extra={"event": "credential_needed", "channel_id": self.channel_id, "platform": self.platform_id,
                               "reason": problem})
            self.notify(settings, "start_failed" if problem == "needed" else "cookie_expired", name, msg)
        return True

    async def note_no_stream(self, result, settings: Settings, name: str) -> None:
        """방송은 하는데 재생 주소를 주지 않는 판정 불가가 이어지면 상태에 보이고 한 번 알린다."""
        if result.verdict in (Verdict.LIVE, Verdict.OFFLINE):
            self.no_stream_streak = 0
            if self.no_stream is not None:
                self.no_stream = None
                await self.set_state(None, error=None, error_flag=0)
            return
        msg = result.no_stream
        if not msg:
            return
        self.no_stream_streak += 1
        if self.no_stream_streak <= self.engine.t.unknown_recheck_max:
            return
        await self.set_state(st.WATCHING, error=msg, error_flag=1)
        if self.no_stream != msg:
            self.no_stream = msg
            self.notify(settings, "start_failed", name, msg)

    def backoff(self, fails: int, settings: Settings) -> float:
        steps = self.engine.t.backoff_steps
        if fails <= len(steps):
            return steps[max(0, fails - 1)]
        return self.interval(settings)

    def notify(self, settings: Settings, event: str, name: str, reason: str = "", file: str = "") -> None:
        """대기열에 넣기만 한다."""
        self.engine.notifier.notify(settings, event, self.channel_id, name, reason, file)

    async def note_failure(self, fails: int, message: str, settings: Settings | None = None, name: str = "", *,
                           live_id: str | None = None, session_id: int | None = None) -> None:
        flag = 1 if fails >= self.engine.t.max_same_failures else 0
        await self.set_state(st.BACKOFF, error=message, error_count=fails, error_flag=flag)
        if settings is not None and fails == self.engine.t.max_same_failures:
            self.notify(settings, "abnormal_end", name, f"연속 실패 {fails}회: {message}")
        _safe_log(log, logging.WARNING, "실패 %d회: %s", fails, message,
                  extra={"event": "failure", "channel_id": self.channel_id, "platform": self.platform_id,
                         "live_id": live_id or None, "session_id": session_id, "fails": fails, "error_flag": flag})

    async def _check_output_dir(self, ch: st.Channel) -> bool:
        """플랫폼 역할에서 DB에 이미 든 저장 폴더가 상한 밖이면 녹화하지 않고 까닭을 알린다(자료는 바꾸지 않는다)."""
        if scope.platform() is None:
            return True
        problem = st.output_dir_problem(self.engine.cfg.record_root, ch.output_dir)
        if problem is None:
            if self._output_dir_problem is not None:
                self._output_dir_problem = None
                self._output_dir_logged = None
                await self.set_state(None, error=None, error_flag=0)
            return True
        msg = f"녹화를 시작할 수 없습니다: {problem}"
        self._output_dir_problem = msg
        self.manual_once = False
        self.last_live = None
        await self.set_state(st.STOPPED, session_id=None, error=msg, error_flag=1)
        key = (ch.output_dir, problem)
        if self._output_dir_logged != key:
            self._output_dir_logged = key
            log.warning("채널 저장 폴더가 허용 범위 밖이라 녹화를 시작하지 않는다: %s (%s)", ch.name, problem,
                        extra={"event": "output_dir_outside", "channel_id": self.channel_id, "platform": self.platform_id})
        return False

    def set_live_thumbnail(self, info: LiveInfo) -> None:
        self.live_image, self.live_adult = info.image_url or None, info.adult

    async def follow_live_look(self, info: LiveInfo) -> None:
        """녹화하는 동안 가끔 방송 정보를 다시 물어 썸네일과 연령 제한을 맞춘다. 화면용이며 녹화 판단에는 쓰지 않는다.
        감시 확인 뒤에 서고(EXTRA), 답을 받지 못했거나 다른 방송이면 앞의 값을 둔다."""
        title, adult = info.title, info.adult
        while True:
            await asyncio.sleep(self.engine.t.live_look_interval)  # self.sleep은 녹화 쪽을 깨우는 신호를 먹는다
            try:
                res = await self.check_live(gate_mod.EXTRA)
            except Exception as e:  # noqa: BLE001 - 화면용 조회가 녹화를 흔들지 않는다
                log.debug("녹화 중 방송 정보 조회 실패: %s", type(e).__name__)
                continue
            if res.verdict is not Verdict.LIVE or not res.info or res.info.live_id != info.live_id:
                continue
            self.set_live_thumbnail(res.info)
            changed = []
            if res.info.adult != adult:
                adult = res.info.adult
                changed.append("adult_on" if adult else "adult_off")
            if res.info.title and res.info.title != title:
                title = res.info.title
                changed.append("title")
            for reason in changed:  # 제목은 적지 않고 바뀐 사실만 남긴다
                log.info("녹화 중 방송 정보가 바뀌었다: %s", reason,
                         extra={"event": "live_info_changed", "reason": reason, "channel_id": self.channel_id,
                                "platform": self.platform_id, "live_id": info.live_id})

    # ---- 감시 루프 ----
    async def run(self) -> None:
        fails = 0
        unknown_streak = 0
        recheck = False
        while not self.halted():
            try:
                ch = await self.db(self.store.get_channel, self.channel_id, self.platform_id)
                if ch is None:
                    return
                settings = await self.db(self.store.get_settings)
                if (not self.engine.link_allows_recording()
                        or not await asyncio.to_thread(self.engine.platform_on, self.platform_id)):
                    # 꺼진 플랫폼의 채널은 감시하지 않는다(채널은 남는다). 다시 켜면 이어서 감시한다
                    self.manual_once = False
                    self.last_live = None
                    await self.set_state(st.STOPPED, session_id=None)
                    await self.sleep(self.engine.t.idle_poll)
                    continue
                if not await self._check_output_dir(ch):
                    await self.sleep(self.engine.t.idle_poll)
                    continue
                if not ch.auto_record and not self.manual_once:
                    self.last_live = None
                    await self.set_state(st.STOPPED, session_id=None)
                    await self.sleep(self.engine.t.idle_poll)  # 다시 켜면 곧 알아챈다
                    continue
                manual, self.manual_once = self.manual_once, False
                await self.set_state(st.WATCHING, session_id=None)
                gate = self.engine.gate_for(self.platform_id)
                if gate.paused():
                    await self.note_gate(None, settings)  # 멈춘 동안 기다린다는 것을 보인다
                    if not manual and gate.pause_left() > 0:
                        # 창구 안에서 기다리지 않고 여기서 기다린다("지금 확인"·설정 변경에 바로 깬다)
                        self.manual_once = manual
                        await self.sleep_watching(gate.pause_left(), ch.auto_record)
                        continue
                # "지금 확인"과 판정 불가 뒤 빠른 재확인은 앞줄, 나머지는 감시 줄
                rechecked, recheck = recheck, False
                rank = gate_mod.FRONT if manual or unknown_streak or rechecked else gate_mod.WATCH
                result = await self.check_live(rank)
                self.last_live_id = result.info.live_id if result.verdict is Verdict.LIVE and result.info else None
                if result.verdict is Verdict.LIVE:
                    self.last_live = (True, time.time())
                elif result.verdict is Verdict.OFFLINE:
                    self.last_live = (False, time.time())
                else:
                    self.last_live = None
                await self.set_state(None, last_check_at=st.now_iso(),
                                     last_check=f"{result.verdict.value} {result.detail}".strip())
                await self.note_gate(result, settings)
                blocked = await self.note_credential_problem(result, settings, ch.name)
                await self.note_no_stream(result, settings, ch.name)
                if result.verdict is Verdict.LIVE and result.info:
                    self.set_live_thumbnail(result.info)
                elif result.verdict is Verdict.OFFLINE:
                    self.live_image, self.live_adult = None, False
                    if not blocked and not result.throttled:
                        await self.clear_error(settings)  # 방송 없음으로 정상 확인됐다
                if result.verdict is Verdict.LIVE and result.info:
                    info = result.info
                    state = await self.db(self.store.get_state, self.channel_id, self.platform_id)
                    skip = state.get("skip_live_id")
                    if skip and skip != info.live_id:
                        await self.set_state(None, skip_live_id=None)  # 새 방송이다
                        skip = None
                    suppressed = self.engine.suppress.get(info.live_id, 0) > time.monotonic()
                    if self.engine.link_allows_recording() and (manual or (not skip and not suppressed)):
                        self.stop_requested = False
                        self.in_broadcast = True
                        look = asyncio.create_task(self.follow_live_look(info), name="live-look")
                        try:
                            await self.record_broadcast(ch, info, manual=manual, rechecked=rechecked)
                        except BroadcastChanged:
                            # 이전 방송의 이어받기 상태를 버리고 요청 창구에서 한 번만 다시 확인한다.
                            if self.stop_requested:  # 그 사이 중지를 눌렀으면 이 방송은 건너뛴다
                                await self.set_state(st.WATCHING, skip_live_id=info.live_id, session_id=None)
                                continue
                            self.manual_once = manual or self.manual_once
                            recheck = True
                            continue
                        finally:
                            self.in_broadcast = False
                            self.recording = False
                            look.cancel()  # 끝난 방송의 늦은 답이 다음 값을 덮지 않는다
                        fails = 0
                        if self.halted():
                            break
                        await self.sleep(min(1.0, self.engine.t.idle_poll))
                        continue
                    why = "link" if not self.engine.link_allows_recording() else ("user_stop" if skip else "suppressed")
                    key = (info.live_id, why)
                    if self._not_recorded_logged != key:
                        self._not_recorded_logged = key
                        _safe_log(log, logging.INFO, "방송 중이지만 녹화하지 않음: %s", why,
                                  extra={"event": "live_not_recorded", "channel_id": self.channel_id,
                                         "platform": self.platform_id, "live_id": info.live_id or None, "reason": why})
                fails = 0
                wait = self.interval(settings)
                if result.throttled:
                    unknown_streak = 0  # 창구가 멈췄다. 멈춤이 풀리면 창구가 하나씩 찔러 본다
                elif blocked:
                    unknown_streak = 0  # 다시 봐도 같은 답이다. 확인 주기대로 본다
                elif result.verdict is Verdict.UNKNOWN and unknown_streak < self.engine.t.unknown_recheck_max:
                    unknown_streak += 1
                    wait = min(wait, self.engine.t.unknown_recheck_interval)
                else:
                    unknown_streak = 0
                await self.sleep_watching(wait, ch.auto_record)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - 감시가 죽지 않는다
                fails += 1
                self.last_live = None
                log.exception("채널 감시 중 예외", extra={"event": "worker_exception", "channel_id": self.channel_id, "platform": self.platform_id})
                try:
                    settings = await self.db(self.store.get_settings)
                    await self.note_failure(fails, f"예외: {type(e).__name__}: {e}")
                    await self.sleep(self.backoff(fails, settings))
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(self.engine.t.backoff_steps[0])

    async def stabilize(self, info: LiveInfo) -> LiveInfo:
        """값이 다 채워지고 재생 정보의 방송 ID(live_id)가 맞을 때까지 짧게 다시 본다."""
        if info.complete():
            return info
        prev = info
        for _ in range(self.engine.t.meta_retry_max):
            await self.sleep(self.engine.t.meta_retry_interval)
            if self.halted():
                break
            res = await self.check_live()
            if res.verdict is not Verdict.LIVE or not res.info or res.info.live_id != info.live_id:
                continue
            cur = res.info
            self.set_live_thumbnail(cur)
            if cur.complete():
                return cur  # 빈 값은 몇 번 같아도 확정하지 않는다
            prev = cur
        return prev

    async def record_broadcast(self, ch: st.Channel, info: LiveInfo, *, manual: bool, rechecked: bool = False) -> None:
        """방송 하나를 끝날 때까지 녹화한다. 끊기면 새 파일로 잇는다."""
        fails = 0
        first_file = True
        resume_after: str | None = None
        resume_seq: int | None = None
        skip_fill = False
        resume_exact = False  # 코덱이 바뀌어 나눈 다음 파일은 앞 파일의 마지막 조각 바로 뒤부터 받는다
        prev_codec = ""  # 이 방송에서 앞 파일에 받은 코덱
        announced = ""  # 이미 알린 새 코덱(같은 전환을 두 번 알리지 않는다)
        live_id = info.live_id
        for other in [k for k in self.endlist_seen if k != live_id]:
            del self.endlist_seen[other]  # 방송 ID(live_id)가 바뀌면 잊는다
        restart_resume = False
        confirmed = False  # 재생 ID가 다른 것을 이 방송에서 한 번 더 확인했다
        if live_id in self.endlist_seen:
            # 종료 표시 뒤 같은 방송을 다시 연다: 되감기 없이 마지막 조각 뒤부터
            first_file, (resume_after, resume_seq) = False, self.endlist_seen[live_id][1]
        else:
            # 서버가 꺼졌다 다시 떴는데 같은 방송이 이어지고 있다: 되감기 대신 앞 파일의 마지막 조각 뒤부터 받는다
            last = await self.db(self.store.last_session, self.channel_id, self.platform_id)
            if (last and last.get("live_id") == live_id and last.get("end_reason") == st.END_SHUTDOWN
                    and last.get("last_media_time") and (last.get("bytes") or 0) > 0):
                first_file, resume_after, restart_resume = False, last["last_media_time"], True
                resume_seq = last.get("last_seq")
                prev_codec = last.get("video_codec") or ""
                log.info("서버가 다시 뜬 뒤 같은 방송을 앞 파일에 이어 받는다",
                         extra={"event": "restart_resume", "channel_id": self.channel_id, "platform": self.platform_id,
                                "session_id": last["id"], "live_id": live_id})
        while not self.halted():
            ch_now = await self.db(self.store.get_channel, self.channel_id, self.platform_id)
            if ch_now is None:
                return
            ch = ch_now  # 설정은 시도할 때마다 다시 읽는다
            settings = await self.db(self.store.get_settings)

            if not await self._check_output_dir(ch):
                return
            # 여유 공간이 모자라면 새 녹화를 시작하지 않는다
            folder = Path(ch.output_dir)
            await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
            free = await asyncio.to_thread(self.engine.disk_free, folder)
            if free < settings.min_free_bytes:
                msg = f"디스크 여유 부족: {free // 1024**2} MiB < {settings.min_free_bytes // 1024**2} MiB"
                reclaimable = await asyncio.to_thread(self.engine.merger.reclaimable_bytes) if self.engine.merger else 0
                if reclaimable > 0:
                    gb = reclaimable / 1024**3
                    gb_text = f"{gb:.1f}" if gb >= 1.0 else f"{gb:.2f}"
                    msg += f" (정리할 수 있는 조각 {gb_text} GB)"
                self.disk_low = True
                await self.set_state(st.BACKOFF, error=msg, error_flag=1, live_id=live_id, live_title=info.title)
                log.error(msg, extra={"event": "disk_low", "channel_id": self.channel_id, "platform": self.platform_id})
                self.notify(settings, "disk_low", ch.name, msg)
                await self.sleep(self.interval(settings))
                res = await self.check_live()
                if res.verdict is Verdict.OFFLINE or (res.info and res.info.live_id != live_id):
                    return
                if res.info:
                    info = res.info
                    if res.verdict is Verdict.LIVE:
                        self.set_live_thumbnail(info)
                continue
            self.disk_low = False  # 여유 공간이 돌아왔다(표시는 녹화가 시작될 때 지운다)

            if not (confirmed and info.playback_live_id and info.playback_live_id != info.live_id):
                info = await self.stabilize(info)
            if self.stop_requested:
                await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                return
            if self.halted():
                return
            result = await self.record_once(
                ch, info, settings,
                rewind=settings.rewind_seconds if first_file else 0,
                resume_after=None if first_file else resume_after, resume_seq=resume_seq,
                after_endlist=self.within_endlist_grace(live_id),
                resume_exact=resume_exact, prev_codec=prev_codec, announced_codec=announced,
                restart_resume=restart_resume, rechecked=rechecked, skip_fill=skip_fill,
            )
            if result.kind == "recheck":
                # 같은 방송이면 실패 횟수와 첫 파일의 되감기 상태를 이어 간다.
                res = await self.check_live(gate_mod.FRONT)
                if self.stop_requested:
                    await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                    return
                if res.verdict is Verdict.OFFLINE:
                    return
                confirmed = rechecked = True
                if res.verdict is Verdict.LIVE and res.info:  # 판정 불가면 앞에서 본 방송으로 녹화한다
                    if res.info.live_id != live_id:
                        raise BroadcastChanged()
                    info = res.info
                    self.set_live_thumbnail(info)
                continue
            skip_fill = resume_seq is not None and not result.got_data
            if result.got_data:
                rechecked = confirmed = False  # 받지 못한 동안에는 같은 어긋남으로 다시 빠져나가지 않아야 연속 실패를 이어 센다
            resume_exact = restart_resume = False
            if result.got_data and result.codec:
                prev_codec = result.codec
            announced = ""
            if result.kind == "shutdown":
                return
            if result.kind == "endlist_again":
                # 실패로 세지 않고 알리지 않는다. 같은 방송 ID(live_id)는 유예로 넘긴다
                self.engine.suppress[live_id] = time.monotonic() + self.engine.t.post_end_suppress
                await self.set_state(st.WATCHING, session_id=None)
                return
            if result.kind == "user_stop":
                # 자동 녹화 설정은 그대로 두고, 같은 방송만 건너뛴다
                await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                return
            if result.got_data:
                first_file = False
                resume_after = result.last_media_time or resume_after
                resume_seq = result.last_seq if result.last_media_time else None
                fails = 0
                await self.clear_error(settings)  # 앞선 실패의 문구까지 지운다(전에는 횟수·표시만 지웠다)
            if not result.got_data:
                resume_seq = None  # 자료 없이 끝난 다음 회차는 시각으로 잇는다
                fails += 1  # 시작 실패, 또는 한 조각도 못 받고 정체로 끝남
            else:
                self.endlist_seen.pop(live_id, None)  # 조각을 받았으면 잊는다
            if result.kind == "ended" and result.detail == "codec_changed":
                # 방송은 이어지고 있다. 상태를 다시 묻지 않고 곧바로 새 파일로 잇는다
                text = (f"녹화 중 영상 코덱이 바뀌었습니다({codec_mod.label(result.codec)} → {codec_mod.label(result.next_codec)})."
                        " 새 파일로 이어서 녹화합니다")
                log.warning("녹화 중 영상 코덱이 바뀌었다 %s → %s", result.codec or "?", result.next_codec or "?",
                            extra={"event": "codec_changed", "channel_id": self.channel_id, "platform": self.platform_id,
                                   "session_id": result.session_id})
                self.notify(settings, "codec_changed", ch.name, text, result.file)
                announced = result.next_codec
                if result.session_id:
                    await self.db(self.store.update_session, result.session_id, note=text)
                if self.stop_requested:
                    await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                    return
                resume_exact = True
                continue
            if result.kind == "ended" and result.detail == "endlist":
                self.endlist_seen[live_id] = (time.monotonic(), (resume_after, resume_seq))
                # 종료 표시로 끝났으면 상태를 곧바로 다시 보지 않고 기다린다. 중지·종료에는 바로 깬다
                override = self.engine.t.endlist_wait_override
                wait = override if override is not None else float(settings.endlist_wait_seconds)
                if wait > 0:
                    await self.set_state(st.WATCHING, session_id=None)
                    await self.sleep(wait)
                    if self.halted():
                        return
                    if self.stop_requested:
                        await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                        return

            # 수신기가 끝나면 방송 상태를 다시 본다
            res = await self.check_live()
            if res.verdict is Verdict.OFFLINE or (res.verdict is Verdict.LIVE and res.info and res.info.live_id != live_id):
                if result.kind == "disconnected" and result.session_id:
                    await self.db(self.store.update_session, result.session_id, end_reason=st.END_BROADCAST)
                if result.kind in ("ended", "disconnected"):
                    self.notify(settings, "record_end", ch.name, f"녹화 시간 {_hms(result.seconds)}", result.file)
                self.engine.suppress[live_id] = time.monotonic() + self.engine.t.post_end_suppress
                await self.set_state(st.WATCHING, session_id=None)
                return
            if result.kind == "ended":
                self.notify(settings, "record_end", ch.name, f"녹화 시간 {_hms(result.seconds)}", result.file)
            elif result.kind == "disconnected":
                if result.exit_code == EXIT_UNSUPPORTED:
                    self.notify(settings, "abnormal_end", ch.name, f"지원하지 않는 스트림 형식 ({result.detail})", result.file)
                elif result.session_id:
                    # 끊겼다가 다시 연결하는 것은 알리지 않고 세션 기록에만 남긴다.
                    # 다시 연결하지 못하면 시작 실패·연속 실패 알림이 따로 간다.
                    await self.db(self.store.update_session, result.session_id, note="방송 중 끊김. 새 파일로 다시 연결")
            if res.verdict is Verdict.LIVE and res.info:
                info = res.info
                self.set_live_thumbnail(info)
            elif result.got_data:
                fails += 1  # 판정 불가. 조금 기다렸다가 다시 시도한다
            if self.stop_requested:
                await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                return
            if fails:
                await self.note_failure(fails, result.detail or f"방송 상태 판정 불가({res.detail})", settings, ch.name,
                                        live_id=live_id, session_id=result.session_id)
                await self.sleep(self.backoff(fails, settings))
                if self.stop_requested:
                    await self.set_state(st.WATCHING, skip_live_id=live_id, session_id=None)
                    return

    def within_endlist_grace(self, live_id: str) -> bool:
        """이 방송이 종료 표시로 끝난 뒤 정한 시간(5분) 안인가."""
        seen = self.endlist_seen.get(live_id)
        return seen is not None and time.monotonic() - seen[0] < self.engine.t.endlist_grace

    # ---- 녹화 한 번 ----
    async def record_once(self, ch: st.Channel, info: LiveInfo, settings: Settings, *, rewind: int,
                          resume_after: str | None, after_endlist: bool = False, resume_exact: bool = False,
                          prev_codec: str = "", announced_codec: str = "", restart_resume: bool = False,
                          rechecked: bool = False, resume_seq: int | None = None, skip_fill: bool = False) -> RecResult:
        eng = self.engine
        folder = Path(ch.output_dir)
        now = datetime.now(KST)

        def filename(q_label: str, fps: str, at: datetime | None = None) -> str:
            # at을 주면 그 시각에 시작한 것으로 이름을 짓는다(지난 부분의 파일은 방송 시작 시각을 쓴다)
            return naming.render(
                settings.filename_pattern,
                title=info.title or ch.name,  # 끝내 비면 채널 이름
                channel_name=ch.name, quality=q_label, frame_rate=fps, extension=ch.extension,
                broadcast_start=info.started_at or at or now, recording_start=at or now, now=at or now,
                date_shape=settings.filename_date_format, time_shape=settings.filename_time_format,
                platform=self.platform_id,
            )

        async def reserve_path(name: str) -> Path:
            try:
                return await asyncio.to_thread(naming.unique_path, folder, name, reservation=reservation)
            except Exception as exc:
                log.warning("파일 자리 확보 실패로 녹화를 계속합니다 (%s)", type(exc).__name__)
                return await asyncio.to_thread(naming.unique_path, folder, name)

        async with guard.reserve() as reservation:
            track = quality.select(info.tracks, ch.quality, ch.video_codec)
            q_label, fps = quality.label(track, ch.quality)
            name = filename(q_label, fps)
            final = await reserve_path(name)
            cookie_values = await eng.load_credentials(self.platform_id)
            client = eng.client_for(self.platform_id)
            note: str | None = None
            # 타임머신은 플랫폼이 지원하고 설정이 켜져 있을 때만. 받지 못하면 일반 수신으로 바꾼다
            use_tm = settings.timemachine_enabled and self.platform.features.timemachine
            try:
                pb = await client.playback(self.channel_id, info, cookie_values, timemachine=use_tm)
            except (TimeMachineUnavailable, BroadcastChanged) as e:
                if isinstance(e, BroadcastChanged) and not rechecked:
                    raise
                note = f"타임머신 실패({e}). 일반 수신으로 전환"
                pb = await client.playback(self.channel_id, info, cookie_values, timemachine=False)
            mismatch = (pb.source == "live" and info.live_id and info.playback_live_id
                        and info.playback_live_id != info.live_id)
            if mismatch and not rechecked:
                return RecResult("recheck")
            if note:
                log.warning(note, extra={"event": "timemachine_fallback", "channel_id": self.channel_id, "platform": self.platform_id})
                self.notify(settings, "timemachine_fallback", ch.name, note)
            if mismatch:
                log.warning("방송 ID와 재생 ID가 달라 일반 수신으로 녹화를 계속합니다",
                            extra={"event": "playback_id_mismatch", "channel_id": self.channel_id, "platform": self.platform_id})
                note = (note + ". " if note else "") + "방송 ID와 재생 ID가 다릅니다"
            master, source, refresh = pb.master_url or None, pb.source, pb.refresh
            if pb.tracks is not None:  # 재조회로 목록이 바뀌면 화질과 파일명도 그 목록에 맞춘다
                track = quality.select(pb.tracks, ch.quality, ch.video_codec)
                q_label, fps = quality.label(track, ch.quality)
                new_name = filename(q_label, fps)
                if new_name != name:
                    final = await reserve_path(new_name)
            part = Path(str(final) + PART_SUFFIX)
            audio = audio_part(part)  # 음성을 따로 받는 방송만 쓴다
            base_fields = dict(platform=self.platform_id, channel_id=self.channel_id, live_id=info.live_id, title=info.title or ch.name,
                               source=source, note=note, quality_label=f"{q_label}{fps}",
                               time_machine_active=None if info.time_machine_active is None else int(info.time_machine_active))
            allowed = self.platform.allowed_hosts(eng.cfg)
            usable = bool(master) and await asyncio.to_thread(stream_allowed, master, allowed, eng.cfg.allow_http)
            if not usable:
                detail = ((info.no_stream or "재생 정보가 없습니다") + (" (성인 방송이면 쿠키가 필요합니다)" if info.adult else "") if not master
                          else "재생 주소를 받을 수 없습니다(https가 아니거나 공인 주소가 아니거나 이름을 찾지 못함)")
                sid = await self.db(self.store.create_session, **base_fields, ended_at=st.now_iso(), end_reason=st.END_ERROR,
                                    end_detail="start_failed: " + detail, finalize_status="skipped")
                _safe_log(log, logging.WARNING, "녹화 끝 %s: %s", "start_failed", detail,
                          extra={"event": "record_end", "channel_id": self.channel_id, "platform": self.platform_id,
                                 "session_id": sid, "live_id": info.live_id or None, "kind": "start_failed",
                                 "bytes": 0, "end_reason": st.END_ERROR,
                                 "reason": "no_playback" if not master else "bad_url", "exit_reported": False})
                self.notify(settings, "start_failed", ch.name, detail)
                if info.adult and not master:
                    eng.request_cookie_check("adult_start_failed", self.platform_id)
                return RecResult("start_failed", session_id=sid, detail=detail)

            job = {
                "output": str(part),
                "audio_output": str(audio),
                "master_url": master,
                "mode": source,
                # 플랫폼이 일반 재생목록의 창으로 되감기를 밝히면 일반 수신에도 같은 규칙을 쓴다
                "rewind_seconds": rewind if source == "timemachine" or self.platform.features.live_rewind else 0,
                "start_after": resume_after if (source == "timemachine" or self.platform.features.live_rewind
                                                or self.platform.features.live_resume or resume_exact) else None,
                "want_height": track.height if track else None,
                "want_codec": track.codec if track else "",  # 수신기가 CODECS로 같은 코덱의 변형을 고른다
                "codec_prefer": ch.video_codec,
                "refresh": refresh,
                "refresh_first": bool(self.platform.features.fresh_master),  # 열 때도 새 주소를 받는다
                "platform_module": registry.module_name(self.platform),  # 수신기가 주소 갱신·머리글을 이 모듈에서 얻는다
                "cookies": cookie_values,
                "allowed_hosts": list(allowed),
                "allow_http": eng.cfg.allow_http,
                "segment_timeout": eng.t.segment_timeout,
                "segment_attempts": eng.t.segment_attempts,
                "stream_timeout": eng.t.stream_timeout,
                # 플랫폼이 밝힌 주소 수명이 더 짧으면 그 안에 새로 받는다
                "refresh_after": min(settings.url_refresh_seconds, self.platform.url_refresh_max or settings.url_refresh_seconds),
                "refresh_attempts": eng.t.refresh_attempts,
                "refresh_delay": eng.t.refresh_delay,
                "reload_interval": eng.t.reload_interval,
            }
            if self.platform.features.past_segments and settings.past_fill_seconds and not skip_fill:
                job["past_fill_seconds"] = settings.past_fill_seconds
                if job["start_after"] and resume_seq is not None:
                    job["last_seq"] = resume_seq
            env = childenv.child_env(str(Path(__file__).resolve().parent.parent))  # 필요한 변수만 넘긴다
            try:
                # 별도 프로세스 그룹. 인자에는 아무 비밀도 없다.
                proc = await asyncio.create_subprocess_exec(
                    *eng.cfg.receiver_cmd,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    start_new_session=True, env=env,
                )
            except OSError as e:
                detail = f"수신 도구를 실행할 수 없습니다: {e.strerror or type(e).__name__}"
                sid = await self.db(self.store.create_session, **base_fields, ended_at=st.now_iso(), end_reason=st.END_ERROR,
                                    end_detail="start_failed: " + detail, finalize_status="skipped")
                _safe_log(log, logging.WARNING, "녹화 끝 %s: %s", "start_failed",
                          f"수신 도구를 실행할 수 없습니다: {type(e).__name__}",
                          extra={"event": "record_end", "channel_id": self.channel_id, "platform": self.platform_id,
                                 "session_id": sid, "live_id": info.live_id or None, "kind": "start_failed",
                                 "bytes": 0, "end_reason": st.END_ERROR, "reason": "spawn_failed",
                                 "exit_reported": False})
                self.notify(settings, "start_failed", ch.name, detail)
                return RecResult("start_failed", session_id=sid, detail=detail)

            # 뜨자마자 시작 시각과 파일 경로를 기록한다
            sid = await self.db(self.store.create_session, **base_fields, pid=proc.pid, part_path=str(part),
                                final_path=str(final))
            reservation.handoff()
        # 설정이 꺼져 있고 받는 일도 없으면 None이고 작업은 예전과 같다
        watch = eng.past.watch(self, ch, info, settings, master, refresh, lambda at: filename(q_label, fps, at))
        if watch and watch.report:
            job["report_source"] = True
        self.recording = True
        await self.set_state(st.RECORDING, live_id=info.live_id, live_title=info.title, session_id=sid)
        _safe_log(log, logging.INFO, "녹화 시작 %s (%s)", final.name, track_text(track, ch.quality, ch.video_codec, source),
                  keep_none=("track_height", "track_fps", "track_codec", "track_bitrate"),
                  extra={"event": "record_start", "channel_id": self.channel_id, "platform": self.platform_id,
                         "session_id": sid, "live_id": info.live_id or None, "source": source, "pid": proc.pid,
                         "rewind": job["rewind_seconds"],
                         # 플랫폼이 알려 준 화질 목록에서 고른 것과 채널 설정
                         "quality_wanted": ch.quality, "codec_prefer": ch.video_codec,
                         "track_height": track.height if track else None, "track_fps": track.fps if track else None,
                         "track_codec": (track.codec or None) if track else None,
                         "track_bitrate": track.bitrate if track else None})
        self.notify(settings, "record_start", ch.name, f"수신 {'타임머신' if source == 'timemachine' else '일반'}", final.name)
        eng.events.emit("record_started", self.platform_id, self.channel_id, session_id=sid, live_id=info.live_id,
                        source=source, path=str(part))
        try:
            assert proc.stdin
            proc.stdin.write(json.dumps(job).encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

        last: dict[str, Any] = {}
        stats: dict[str, int] = {}
        exit_event: dict[str, Any] = {}
        refreshes = {"n": 0}
        saved_at = 0.0

        async def read_events() -> None:
            nonlocal saved_at
            assert proc.stdout
            async for raw in proc.stdout:
                try:
                    ev = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(ev, dict):
                    continue
                kind = ev.get("event")
                if watch:
                    await watch.event(sid, ev)
                if kind in ("progress", "exit", "refresh"):
                    last.update({k: ev[k] for k in _SNAP_FIELDS if k in ev})
                    for k in _COUNT_FIELDS:
                        if (n := _nonneg_int(ev.get(k))) is not None:
                            stats[k] = n
                if kind == "start":
                    last["first_media_time"] = ev.get("first_media_time")
                    got = str(ev.get("codec") or "")
                    sf = stream_fields(ev)
                    _safe_log(log, logging.INFO, "받는 스트림 %s", stream_text(ev, source),
                              keep_none=("codec", "codecs", "width", "height", "frame_rate", "bandwidth",
                                         "start_seq", "offered"),
                              extra={
                                  "event": "stream_selected", "channel_id": self.channel_id,
                                  "platform": self.platform_id, "session_id": sid, "codec": sf["codec"],
                                  "codecs": sf["codecs"], "width": sf["width"], "height": sf["height"],
                                  "frame_rate": sf["frame_rate"], "bandwidth": sf["bandwidth"],
                                  "separate_audio": sf["separate_audio"], "start_seq": sf["start_seq"],
                                  "offered": sf["offered"]})
                    codec_fields: dict[str, Any] = {}
                    if got:  # 실제로 받은 코덱을 기록한다. H.264가 아니면 화질 표시에도 적는다
                        last["codec"] = got
                        codec_fields["video_codec"] = got
                        if got != codec_mod.H264:
                            codec_fields["quality_label"] = f"{q_label}{fps} {codec_mod.label(got)}"
                        if prev_codec and got != prev_codec:
                            # 같은 방송의 앞 파일과 코덱이 다르다. 어떤 까닭으로 새 파일이 됐든(끊김·정체 포함) 남기고 알린다
                            change = f"{codec_mod.label(prev_codec)} → {codec_mod.label(got)}"
                            codec_fields["note"] = f"앞 파일에서 이어짐. 영상 코덱이 바뀌었습니다({change})"
                            if got != announced_codec:
                                log.warning("녹화 중 영상 코덱이 바뀌었다 %s → %s", prev_codec, got,
                                            extra={"event": "codec_changed", "channel_id": self.channel_id,
                                                   "platform": self.platform_id, "session_id": sid})
                                self.notify(settings, "codec_changed", ch.name,
                                            f"녹화 중 영상 코덱이 바뀌었습니다({change}). 새 파일로 이어서 녹화합니다", final.name)
                        want = track.codec if track else ""
                        if want and got != want:
                            log.warning("정한 코덱(%s)과 다른 코덱(%s)을 받는다", want, got,
                                        extra={"event": "codec_differs", "channel_id": self.channel_id,
                                               "platform": self.platform_id, "session_id": sid})
                    if (resume_exact or restart_resume) and resume_after and ev.get("first_media_time"):
                        # 앞 파일의 끝과 이 파일의 처음 사이. 일반 수신은 재생목록이 짧고(치지직은 6~30초),
                        # 타임머신도 최근 1시간만 담으므로 그보다 오래 꺼져 있었으면 그만큼 빈다
                        try:
                            hole = (datetime.fromisoformat(ev["first_media_time"])
                                    - datetime.fromisoformat(resume_after)).total_seconds()
                        except (TypeError, ValueError):
                            hole = 0.0
                        lead = "서버가 다시 뜬 뒤 앞 파일에 이어 받음" if restart_resume else "앞 파일에서 이어짐"
                        note_now = codec_fields.get("note") or lead
                        if restart_resume and not note_now.startswith(lead):
                            note_now = lead + ". " + note_now.removeprefix("앞 파일에서 이어짐. ")
                        if hole > 0.5:
                            note_now += f". 앞 파일과 {hole:.1f}초가 비었습니다"
                            log.warning("나눈 파일 사이가 %.1f초 비었다", hole,
                                        extra={"event": "restart_resume_gap" if restart_resume else "codec_change_gap",
                                               "channel_id": self.channel_id, "platform": self.platform_id, "session_id": sid})
                        elif hole < -0.5:
                            note_now += f". 앞 파일과 {-hole:.1f}초가 겹칩니다"
                        if restart_resume or hole > 0.5:
                            codec_fields["note"] = note_now
                    await self.db(self.store.update_session, sid, first_media_time=ev.get("first_media_time"), **codec_fields)
                    await self.clear_error(settings)  # 녹화가 시작됐다(첫 데이터)
                elif kind == "exit":
                    exit_event.update(ev)
                elif kind == "refresh":
                    refreshes["n"] += 1  # 주소 갱신 횟수
                    await self.db(self.store.update_session, sid, url_refreshes=refreshes["n"])
                    r_reason = _code(ev.get("reason"))
                    r_ok = ev.get("ok") if isinstance(ev.get("ok"), bool) else None
                    r_error_type = _code(ev.get("error_type"))
                    r_error_code = _code(ev.get("error"))
                    r_kept = ev.get("kept") if isinstance(ev.get("kept"), bool) else None
                    _safe_log(log, logging.INFO, "재생 주소 갱신 %s ok=%s",
                              r_reason or "?", r_ok if r_ok is not None else "?",
                              extra={"event": "url_refresh", "channel_id": self.channel_id,
                                     "platform": self.platform_id, "session_id": sid, "reason": r_reason,
                                     "ok": r_ok, "error_type": r_error_type, "error_code": r_error_code,
                                     "kept": r_kept})
                elif kind == "segment_token_400":
                    t_kind = ev.get("track") if ev.get("track") in ("video", "audio") else None
                    t_init = ev.get("init") if isinstance(ev.get("init"), bool) else None
                    _safe_log(log, logging.INFO, "조각 토큰 400 첫 발생 (%s, init=%s)",
                              t_kind or "?", t_init if t_init is not None else "?",
                              extra={"event": "segment_token_400", "channel_id": self.channel_id,
                                     "platform": self.platform_id, "session_id": sid, "track": t_kind, "init": t_init})
                elif kind == "gap":
                    missing_n = _nonneg_int(ev.get("missing"))
                    _safe_log(log, logging.WARNING, "조각 누락 %s개", missing_n if missing_n is not None else "?",
                              extra={"event": "segment_gap", "channel_id": self.channel_id,
                                     "platform": self.platform_id, "session_id": sid})
                if kind == "progress" and time.monotonic() - saved_at > eng.t.progress_save:
                    saved_at = time.monotonic()
                    await self.db(self.store.update_session, sid, media_seconds=last.get("media_seconds"),
                                  last_media_time=last.get("last_media_time"), last_seq=last.get("last_seq"),
                                  first_seq=last.get("first_seq"), bytes=last.get("bytes"))

        async def read_stderr() -> None:
            assert proc.stderr
            async for raw in proc.stderr:
                try:
                    rlog.info(raw.decode("utf-8", "replace").rstrip()[:500],
                              extra={"channel_id": self.channel_id, "platform": self.platform_id, "session_id": sid})
                except Exception:  # noqa: BLE001
                    pass

        readers = [asyncio.create_task(read_events()), asyncio.create_task(read_stderr())]
        waiter = asyncio.create_task(proc.wait())
        reason: str | None = None
        stalled_track: str | None = None
        stall_limit = eng.t.stall_override or float(settings.stall_seconds)
        last_size = -1
        last_growth = time.monotonic()
        audio_size = -1
        audio_growth: float | None = None  # 음성 원본이 생긴 뒤에만 잰다
        try:
            while True:
                done, _ = await asyncio.wait({waiter}, timeout=eng.t.monitor_poll)
                if done:
                    break
                size = await asyncio.to_thread(_size, part)
                if size > last_size:
                    last_size, last_growth = size, time.monotonic()
                a_size = await asyncio.to_thread(_size, audio)
                if a_size > 0 and a_size > audio_size:
                    audio_size, audio_growth = a_size, time.monotonic()
                v_stalled = time.monotonic() - last_growth > stall_limit
                a_stalled = audio_growth is not None and time.monotonic() - audio_growth > stall_limit
                if eng.stopping:
                    reason = "shutdown"
                elif self.stop_requested or self.remove_requested:
                    reason = "user_stop"
                elif v_stalled or a_stalled:
                    reason = "stalled"  # 한쪽만 멈춰도 녹화 전체가 멈춘 것
                    stalled_track = "both" if (v_stalled and a_stalled) else ("video" if v_stalled else "audio")
                if reason:
                    await self._terminate(proc, waiter)
                    break
        except asyncio.CancelledError:
            await asyncio.shield(self._terminate(proc, waiter))
            reason = "shutdown"
        rc = proc.returncode
        try:
            await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 3)
        except asyncio.TimeoutError:
            for r in readers:
                r.cancel()
        self.recording = False

        size = await asyncio.to_thread(_size, part)
        got_data = size > 0
        size += await asyncio.to_thread(_size, audio)
        tool_reason = exit_event.get("reason")
        if reason == "shutdown":
            kind, end_reason, detail = "shutdown", st.END_SHUTDOWN, "서버 종료"
        elif reason == "user_stop":
            kind, end_reason, detail = "user_stop", st.END_USER, "채널 삭제" if self.remove_requested else "사용자 중지"
        elif reason == "stalled":
            kind, end_reason, detail = "stalled", st.END_STALL, f"{stall_limit:g}초 동안 파일이 늘지 않았습니다"
        elif not got_data and after_endlist and rc == 0 and tool_reason == "endlist":
            # 종료 표시로 끝난 직후 같은 방송을 다시 열었는데 조각 없이 또 종료 표시다. 방송 종료로 본다
            kind, end_reason, detail = "endlist_again", st.END_BROADCAST, "종료 표시 직후 다시 열었지만 조각이 없습니다"
        elif not got_data:
            # 데이터 없이 끝났으면 "녹화 종료"가 아니라 "시작 실패"다
            kind, end_reason = "start_failed", st.END_ERROR
            detail = f"start_failed: 데이터 없이 종료 rc={rc}" + (f" ({tool_reason})" if tool_reason else "")
        elif rc == 0:
            kind, end_reason, detail = "ended", st.END_BROADCAST, tool_reason or "수신 도구 정상 종료"
        else:
            kind, end_reason = "disconnected", st.END_ERROR
            detail = f"수신 도구 종료 rc={rc}" + (f" ({tool_reason})" if tool_reason else "")
        if watch:
            watch.ended(kind)

        fields: dict[str, Any] = dict(
            ended_at=st.now_iso(), end_reason=end_reason, end_detail=detail, exit_code=rc, bytes=size,
            media_seconds=last.get("media_seconds"), last_media_time=last.get("last_media_time"),
            last_seq=last.get("last_seq"), first_seq=last.get("first_seq"),
            clean_exit=int(bool(exit_event) and exit_event.get("code") == 0 and rc == 0),
        )
        if last.get("first_media_time"):
            fields["first_media_time"] = last["first_media_time"]
        if got_data:
            fields["finalize_status"] = "pending"
        else:
            fields["finalize_status"] = "skipped"
            fields["part_path"] = None
            await asyncio.to_thread(_unlink, part)
            await asyncio.to_thread(_unlink, audio)
        if kind == "endlist_again":
            # 오류 세션으로 남기지 않는다. 받은 것이 없으므로 세션 기록을 지우고 로그만 남긴다
            await self.db(self.store.delete_session, sid)
            log.info("방송 종료로 본다: %s", detail, extra={"event": "endlist_again", "channel_id": self.channel_id, "platform": self.platform_id,
                                                         "live_id": info.live_id})
            return RecResult(kind, False, None, None, detail, final.name, 0.0, rc)
        await self.db(self.store.update_session, sid, **fields)
        safe_tool_reason = _code(tool_reason)
        end_why = safe_tool_reason if reason is None else reason
        if end_why is None and kind == "start_failed":
            end_why = "no_data"
        if kind == "start_failed":
            log_detail = f"start_failed: 데이터 없이 종료 rc={rc}" + (f" ({safe_tool_reason})" if safe_tool_reason else "")
        elif kind == "ended":
            log_detail = safe_tool_reason or "수신 도구 정상 종료"
        elif kind == "disconnected":
            log_detail = f"수신 도구 종료 rc={rc}" + (f" ({safe_tool_reason})" if safe_tool_reason else "")
        else:
            log_detail = detail
        _safe_log(log, logging.INFO if kind in ("ended", "user_stop", "shutdown") else logging.WARNING,
                  "녹화 끝 %s: %s", kind, log_detail,
                  extra={"event": "record_end", "channel_id": self.channel_id, "platform": self.platform_id,
                         "session_id": sid, "live_id": info.live_id or None, "kind": kind, "exit_code": rc,
                         "bytes": size, "end_reason": end_reason, "reason": end_why,
                         "stalled_track": stalled_track, "exit_reported": bool(exit_event),
                         "segments": stats.get("segments"), "audio_segments": stats.get("audio_segments"),
                         "gaps": stats.get("gaps"), "refreshes": stats.get("refreshes"),
                         "segment_token_400": stats.get("segment_token_400"),
                         "segment_4xx": stats.get("segment_4xx"), "segment_5xx": stats.get("segment_5xx"),
                         "segment_gone": stats.get("segment_gone"), "init_dropped": stats.get("init_dropped")})
        eng.events.emit("record_ended", self.platform_id, self.channel_id, session_id=sid, kind=kind,
                        end_reason=end_reason, bytes=size)
        if kind == "start_failed":
            why = "지원하지 않는 스트림 형식" if rc == EXIT_UNSUPPORTED else detail
            self.notify(settings, "start_failed", ch.name, why, final.name)
        elif kind == "stalled":
            self.notify(settings, "abnormal_end", ch.name, detail, final.name)
        elif kind == "user_stop":
            self.notify(settings, "user_stop", ch.name, detail, final.name if got_data else "")
        if got_data and not eng.stopping:
            eng.schedule_finalize(sid)  # 감시를 막지 않는다
        return RecResult(kind, got_data, last.get("last_media_time"), sid, detail, final.name,
                         float(last.get("media_seconds") or 0.0), rc,
                         codec=str(exit_event.get("codec") or last.get("codec") or ""),
                         last_seq=last.get("last_seq"), next_codec=str(exit_event.get("next_codec") or ""))

    async def _terminate(self, proc: asyncio.subprocess.Process, waiter: asyncio.Task) -> None:
        """프로세스 그룹에 종료 신호를 보내고, 안 끝나면 강제 종료한다."""
        _killpg(proc.pid, signal.SIGTERM)
        done, _ = await asyncio.wait({waiter}, timeout=self.engine.t.stop_grace)
        if not done:
            _killpg(proc.pid, signal.SIGKILL)
            await asyncio.wait({waiter}, timeout=5)


def session_seconds(s: dict[str, Any]) -> float | None:
    """세션의 길이. 받은 길이(수신기 보고)가 있으면 그것, 없으면 시작~끝 시각."""
    if s.get("media_seconds"):
        return float(s["media_seconds"])
    # 지난 부분은 받은 시각이 아니라 담고 있는 방송 시각으로 잰다
    a, b = ("first_media_time", "last_media_time") if s.get("source") == st.SOURCE_PAST else ("started_at", "ended_at")
    if s.get(a) and s.get(b):
        try:
            return max(0.0, (datetime.fromisoformat(s[b]) - datetime.fromisoformat(s[a])).total_seconds())
        except ValueError:
            return None
    return None


def _hms(seconds: float) -> str:
    total = int(seconds or 0)
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _is_receiver(pid: int, receiver_cmd: tuple[str, ...]) -> bool:
    """그 프로세스가 우리 수신기 명령인가. 리눅스는 /proc, 그 밖(macOS)은 ps로 본다."""
    mine = [c.encode() for c in receiver_cmd]
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        return cmdline[: len(mine)] == mine
    except OSError:
        if Path("/proc/self").exists():
            return False  # /proc가 있는데 없는 프로세스
    import subprocess

    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().startswith(b" ".join(mine))


START_SLACK = 120.0  # 세션 기록 시각과 프로세스 시작 시각의 허용 차(초)


def _process_start(pid: int) -> float | None:
    """프로세스가 시작한 시각(유닉스 시각). 알 수 없으면 None. 리눅스는 /proc, 그 밖은 ps."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
        fields = stat_line[stat_line.rindex(")") + 2:].split()
        ticks = int(fields[19])  # starttime(부팅 뒤 클록 틱)
        btime = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        if Path("/proc/self").exists():
            return None
    import subprocess

    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, timeout=5, check=False,
                             env={"LC_ALL": "C", "PATH": os.environ.get("PATH", "/bin:/usr/bin")}).stdout.decode().strip()
        return datetime.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y").timestamp() if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _same_run(pid: int, started_at: str | None, later: bool = False) -> bool:
    """PID 재사용 구분: 그 프로세스가 세션을 기록한 무렵에 시작했는가. 어느 한쪽을 모르면 True(명령 비교만 한다).
    later면 그 시각 뒤에 시작한 프로세스도 맞다(지난 부분 수신기는 같은 일에서 여러 번 다시 뜬다)."""
    if not started_at:
        return True
    began = _process_start(pid)
    if began is None:
        return True
    try:
        recorded = datetime.fromisoformat(started_at).timestamp()
    except ValueError:
        return True
    return began >= recorded - START_SLACK if later else abs(recorded - began) <= START_SLACK


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


class Engine:
    def __init__(self, cfg: AppConfig, timings: Timings | None = None,
                 disk_free: Callable[[Path], int] | None = None):
        self.cfg = cfg
        self.t = timings or Timings()
        self.disk_free = disk_free or _disk_free
        self.stopping = False
        self.link_allows_recording: Callable[[], bool] = lambda: True
        self.peers = Alone()  # 허브에 물리면 상태 보고가 바꿔 넣는다
        self.platform_selection_lock = asyncio.Lock()
        self.suppress: dict[str, float] = {}
        self.workers: dict[tuple[str, str], ChannelWorker] = {}  # (플랫폼, 채널 ID) → 작업자
        self._absent_platforms: set[str] = set()  # 이 설치본에 없는 플랫폼(채널이 남아 있어 로그를 남긴 것)
        self.store: st.Store = None  # type: ignore[assignment]
        self.clients: dict[str, PlatformClient] = {}  # 플랫폼별 API 클라이언트(처음 쓸 때 만든다)
        self.gates: dict[str, gate_mod.Gate] = {}  # 플랫폼별 요청 창구
        self._gate_values: dict[str, dict[str, float]] = {}
        self._cycle_logged: dict[str, Any] = {}
        self._gate_notified: set[str] = set()
        self.finalizer: Finalizer = None  # type: ignore[assignment]
        self.merger: Merger = None  # type: ignore[assignment]
        self.ext_lock_targets: Callable[[], list[Path]] = lambda: []
        self.ext_dot_dirs: Callable[[], Iterable[str]] = extensions.known_dot_dirs
        self.ext_active: Callable[[], list[Any]] | None = None
        self.notifier = Notifier(cfg)
        self.events = EventBus()  # 확장이 듣는 사건. 듣는 쪽은 별도 스레드에서 돈다
        # 저장소를 연 뒤, 감시를 시작하고 server_started를 알리기 전에 부르는 일(웹 서버가 켜진 확장의 저장소를 열고 사건 듣기를 건다)
        self.store_ready: list[Callable[[st.Store], None]] = []
        self._lock = InstanceLocks(cfg.lock_paths)
        self._finalize_tasks: set[asyncio.Task] = set()
        self._control_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._cookie_task: asyncio.Task | None = None
        self._cookie_wake = asyncio.Event()
        self._cookie_reasons: list[tuple[str, str]] = []
        self._maintenance: MaintenanceRunner | None = None
        self._maintenance_task: asyncio.Task | None = None
        self._maintenance_wake = asyncio.Event()
        self.past = PastWork(self)  # 지난 부분 받기
        self.last_cookie_checks: dict[str, dict[str, Any]] = {}  # 플랫폼별 마지막 자격 확인
        self.started = False

    @property
    def last_cookie_check(self) -> dict[str, Any] | None:
        """기본 플랫폼의 마지막 자격 확인."""
        return self.last_cookie_checks.get(registry.default_id())

    def client_for(self, platform_id: str) -> PlatformClient:
        client = self.clients.get(platform_id)
        if client is None:
            client = self.clients[platform_id] = registry.get(platform_id).client(self.cfg)
        return client

    async def load_credentials(self, platform_id: str | None = None) -> dict[str, str]:
        """자격(쿠키)은 쓸 때마다 플랫폼별 파일에서 읽는다. 바꾸면 다음 주기부터 반영된다."""
        return await asyncio.to_thread(credentials.load, self.cfg, platform_id)

    # ---- 기동 ----
    async def check_tools(self) -> None:
        """ffmpeg, ffprobe, 수신 도구가 없으면 기동을 멈춘다."""
        for label, exe in (("ffmpeg", self.cfg.ffmpeg), ("ffprobe", self.cfg.ffprobe)):
            if shutil.which(exe) is None:
                raise StartupError(f"{label}를 찾을 수 없습니다: {exe}")
            try:
                proc = await asyncio.create_subprocess_exec(
                    exe, "-version", stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                out, _ = await asyncio.wait_for(proc.communicate(), 15)
            except (OSError, asyncio.TimeoutError) as e:
                raise StartupError(f"{label}를 실행할 수 없습니다: {type(e).__name__}") from None
            if proc.returncode != 0:
                raise StartupError(f"{label} -version 실패 rc={proc.returncode}")
            log.info("%s: %s", label, out.decode("utf-8", "replace").splitlines()[0][:120] if out else "?",
                     extra={"event": "tool_version"})
        enabled = await asyncio.to_thread(self.store.enabled_platforms) if self.store else []
        disabled = await asyncio.to_thread(self.store.disabled_platforms) if self.store else []
        for platform in registry.all_platforms():
            if not platform.tool_names or not self._platform_on(platform, enabled, disabled):
                continue  # 꺼진 플랫폼의 도구는 고르지도 점검하지도 않는다
            await asyncio.to_thread(platform.startup, self.cfg)  # 쓸 도구 판을 시작할 때 한 번 고른다
            for label, text in platform.tool_versions().items():  # 플랫폼이 쓰는 도구의 판 + 출처
                log.info("%s: %s", label, text, extra={"event": "tool_version"})
        cmd = self.cfg.receiver_cmd
        if not cmd or shutil.which(cmd[0]) is None:
            raise StartupError(f"수신 도구를 찾을 수 없습니다: {cmd[0] if cmd else ''}")
        if cmd[0] == sys.executable and "live_recorder.recording.receiver" in cmd:
            if importlib.util.find_spec("live_recorder.recording.receiver") is None or importlib.util.find_spec("httpx") is None:
                raise StartupError("수신 도구 모듈(live_recorder.recording.receiver, httpx)을 불러올 수 없습니다")

    async def start(self) -> None:
        self.cfg.instance_dir.mkdir(parents=True, exist_ok=True)
        if not self.cfg.record_root.is_dir():
            raise StartupError(f"녹화 루트가 없습니다: {self.cfg.record_root}")
        self._lock.acquire()
        try:
            self.store = st.Store(self.cfg.db_path, self.cfg.record_root, self.cfg.telegram_path)  # 깨졌으면 여기서 멈춘다
            await self.check_tools()
            if own := scope.platform():
                counts = await asyncio.to_thread(self.store.foreign_platform_counts, own)
                if counts:
                    log.warning("다른 플랫폼의 녹화 DB 행을 건너뛴다: %s", json.dumps(counts, ensure_ascii=False),
                                extra={"event": "platform_rows_skipped", "platform_counts": counts})
            self.notifier.start()
            self.finalizer = Finalizer(self.cfg, self.store, self.notifier, events=self.events)
            self.merger = Merger(
                self.cfg, self.store, self.notifier,
                disk_free=self.disk_free,
                locked_paths=self.locked_paths,
                ext_lock_targets=lambda: self.ext_lock_targets(),
                poll_interval=self.t.merge_poll,
                settle_seconds=self.t.merge_settle_seconds,
                others_recording=lambda: self.peers.others_recording(),
            )
            self.events.start()
            for hook in self.store_ready:
                await asyncio.to_thread(hook, self.store)
            await self.recover()
        except BaseException:
            await self.notifier.stop()
            await asyncio.to_thread(self.events.stop, 1.0)
            self._lock.release()
            raise
        await asyncio.to_thread(guard.track, self.locked_paths, True)
        for ch in await asyncio.to_thread(self.store.list_channels):
            self._spawn_worker(ch.platform, ch.channel_id)  # 자동 녹화가 켜진 채널은 곧 감시를 시작한다
        self._maintenance = MaintenanceRunner(
            self.cfg,
            self.store,
            ext_dot_dirs=lambda: self.ext_dot_dirs(),
            busy_dirs_provider=self._busy_channel_dirs,
            quarantine_max_age=self.t.quarantine_max_age_seconds,
        )
        self._control_task = asyncio.create_task(self._control_loop())
        self._cookie_task = asyncio.create_task(self._cookie_loop())
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        self.merger.start()
        self.past.start()
        self.started = True
        log.info("기동 완료. 채널 %d개", len(self.workers), extra={"event": "started"})
        self.events.emit("server_started", channels=len(self.workers))

    def _spawn_worker(self, platform_id: str, channel_id: str) -> ChannelWorker | None:
        if (own := scope.platform()) is not None and platform_id != own:
            return None
        if registry.find(platform_id) is None:
            # 플랫폼을 뺀 설치본에 그 플랫폼의 채널이 남아 있다. 감시하지 않고 둔다(자료는 그대로)
            if platform_id not in self._absent_platforms:
                self._absent_platforms.add(platform_id)
                log.warning("이 설치본에 없는 플랫폼의 채널은 감시하지 않는다: %s", platform_id,
                            extra={"event": "platform_missing", "platform": platform_id})
            return None
        worker = ChannelWorker(self, platform_id, channel_id)
        worker.task = asyncio.create_task(worker.run(), name=f"worker-{platform_id}-{channel_id[:8]}")
        self.workers[(platform_id, channel_id)] = worker
        return worker

    def worker(self, channel_id: str, platform_id: str | None = None) -> "ChannelWorker | None":
        """채널 ID로 작업자를 찾는다. 플랫폼을 적지 않으면 그 ID를 가진 채널(기본 플랫폼 먼저)."""
        if scope.platform() is not None:
            platform_id = scope.select(platform_id, registry.DEFAULT)
        if platform_id:
            return self.workers.get((platform_id, channel_id))
        found = [w for (pid, cid), w in self.workers.items() if cid == channel_id]
        found.sort(key=lambda w: w.platform_id != registry.DEFAULT)
        return found[0] if found else None

    async def recover(self) -> None:
        """지난 실행이 닫지 못한 세션과 남은 `.part`를 마무리한다."""
        store = self.store
        await asyncio.to_thread(store.reset_runtime_state)
        await self.past.recover()  # 아래의 `.part` 검사와 마무리 예약보다 먼저 한다
        for s in await asyncio.to_thread(store.open_sessions):
            if (problem := session_output_problem(self.cfg.record_root, s)) is not None:
                log.warning("열린 세션 파일이 허용 범위 밖이라 기동 복구에서 건너뛴다 session=%s (%s)", s["id"], problem,
                            extra={"event": "output_dir_outside", "session_id": s["id"], "platform": s.get("platform")})
                continue
            await asyncio.to_thread(self._reap_receiver, s.get("pid"), s.get("started_at"))
            part = Path(s["part_path"]) if s.get("part_path") else None
            size = _size(part) if part else 0
            fields: dict[str, Any] = dict(ended_at=st.now_iso(), end_reason=st.END_SHUTDOWN,
                                          end_detail="지난 실행이 닫지 못한 세션", bytes=size, clean_exit=0)
            if size > 0:
                fields["finalize_status"] = "pending"
            else:
                fields["finalize_status"] = "skipped"
                fields["part_path"] = None
                if part:
                    _unlink(part)
                    _unlink(audio_part(part))
            await asyncio.to_thread(store.update_session, s["id"], **fields)
            log.warning("닫히지 않은 세션을 정리했다", extra={"event": "recover_session", "session_id": s["id"], "bytes": size})

        channels = await asyncio.to_thread(store.list_channels)
        known = await asyncio.to_thread(store.known_part_paths)
        known_finals = await asyncio.to_thread(store.known_final_paths)
        settings = await asyncio.to_thread(store.get_settings)
        for ch in channels:
            if scope.platform() is not None and st.output_dir_problem(self.cfg.record_root, ch.output_dir) is not None:
                log.warning("채널 저장 폴더가 허용 범위 밖이라 기동 복구에서 건너뛴다: %s", ch.name,
                            extra={"event": "output_dir_outside", "channel_id": ch.channel_id, "platform": ch.platform})
                continue
            folder = Path(ch.output_dir)
            if not folder.is_dir():
                continue
            for p in sorted(folder.glob("*" + PART_SUFFIX)):
                if p.name.endswith(REMUX_SUFFIX) and str(p)[: -len(REMUX_SUFFIX)] in known_finals:
                    _unlink(p)  # 기록이 있는 변환 임시 파일은 원본에서 다시 만든다
                elif p.name.endswith(AUDIO_PART_SUFFIX) and (
                        str(p)[: -len(AUDIO_PART_SUFFIX)] + PART_SUFFIX in known
                        or str(p)[: -len(AUDIO_PART_SUFFIX)] in known_finals):
                    continue  # 기록이 있는 녹화의 음성 원본. 마무리가 영상과 함께 처리한다
                elif str(p) not in known:
                    # 저장소에 세션 기록이 없는 .part는 이 도구가 쓴 파일이라는 근거가 없다.
                    # 변환하거나 지우지 않고 그대로 두며, 로그와 알림만 남긴다
                    log.warning("기록 없는 .part를 찾았다. 손대지 않았다: %s", p.name,
                                extra={"event": "recover_orphan", "channel_id": ch.channel_id, "platform": ch.platform})
                    self.notifier.notify(settings, "finalize_failed", ch.channel_id, ch.name,
                                         "기록 없는 임시 파일을 찾았습니다. 변환·삭제하지 않고 그대로 두었습니다", p.name)
        for s in await asyncio.to_thread(store.unfinalized_sessions):
            if (problem := session_output_problem(self.cfg.record_root, s)) is not None:
                log.warning("마무리 대기 세션 파일이 허용 범위 밖이라 건너뛴다 session=%s (%s)", s["id"], problem,
                            extra={"event": "output_dir_outside", "session_id": s["id"], "platform": s.get("platform")})
                continue
            self.schedule_finalize(s["id"])
        # 마무리 실패로 남은 원본이 그대로 있으면 한 번 다시 마무리한다. 다시 실패하면 더 시도하지 않는다
        for s in await asyncio.to_thread(store.retryable_sessions):
            if (problem := session_output_problem(self.cfg.record_root, s)) is not None:
                log.warning("재마무리 대상 세션 파일이 허용 범위 밖이라 건너뛴다 session=%s (%s)", s["id"], problem,
                            extra={"event": "output_dir_outside", "session_id": s["id"], "platform": s.get("platform")})
                continue
            if await asyncio.to_thread(retry_source, s) is not None:
                log.info("마무리 실패로 남은 원본을 다시 마무리한다", extra={"event": "refinalize", "session_id": s["id"]})
                self.schedule_finalize(s["id"], retry=True)
        if self.merger:
            await asyncio.to_thread(self.merger.recover)

    def _reap_receiver(self, pid: int | None, started_at: str | None = None, *, later: bool = False) -> None:
        """지난 실행의 수신기가 아직 살아 있으면 끝낸다. 다른 프로세스는 건드리지 않는다
        (명령이 같고, 세션을 기록한 무렵에 시작한 프로세스일 때만)."""
        if not pid:
            return
        if not _is_receiver(pid, self.cfg.receiver_cmd) or not _same_run(pid, started_at, later):
            return
        _killpg(pid, signal.SIGTERM)
        for _ in range(50):
            if not _alive(pid):
                return
            time.sleep(0.1)
        _killpg(pid, signal.SIGKILL)

    def schedule_finalize(self, session_id: int, *, retry: bool = False) -> asyncio.Task:
        task = asyncio.create_task(self.finalizer.finalize_session(session_id, retry=retry), name=f"finalize-{session_id}")
        self._finalize_tasks.add(task)
        task.add_done_callback(lambda done, sid=session_id: self._finalize_done(done, sid))
        return task

    def _finalize_done(self, task: asyncio.Task, session_id: int | None = None) -> None:
        self._finalize_tasks.discard(task)
        if not task.cancelled() and task.exception():
            exc = task.exception()
            channel_id = platform_id = None
            if session_id is None and task.get_name().startswith("finalize-"):
                try:
                    session_id = int(task.get_name().split("-", 1)[1])
                except ValueError:
                    session_id = None
            if session_id is not None and self.store is not None:
                try:
                    s = self.store.get_session(session_id)
                    if s:
                        channel_id, platform_id = s.get("channel_id"), s.get("platform")
                except Exception:  # noqa: BLE001
                    pass
            _safe_log(log, logging.ERROR, "마무리 작업 예외: %s", type(exc).__name__,
                      extra={"event": "finalize_exception", "session_id": session_id,
                             "channel_id": channel_id, "platform": platform_id})

    async def wait_finalizers(self) -> None:
        while self._finalize_tasks:
            await asyncio.gather(*list(self._finalize_tasks), return_exceptions=True)

    # ---- 조회와 채널 관리 (웹 API가 직접 부른다) ----
    def thumbnail(self, channel_id: str, shown: str, platform_id: str | None = None) -> tuple[str | None, bool]:
        """방송 중일 때만 썸네일 주소를 준다. 성인 방송은 주소를 주지 않는다(화면은 아이콘과 '연령 제한')."""
        worker = self.worker(channel_id, platform_id)
        if worker is None or shown not in (st.RECORDING, st.WATCHING, st.FINALIZING):
            return None, False
        if worker.live_adult:
            return None, True
        if not worker.live_image:
            return None, False
        return worker.platform.thumbnail_url(worker.live_image), False

    def _views(self) -> list[dict[str, Any]]:
        now = datetime.now().astimezone()
        enabled = self.store.enabled_platforms()
        disabled = self.store.disabled_platforms()
        rows = []
        for ch in self.store.list_channels():
            state = self.store.get_state(ch.channel_id, ch.platform)
            session = self.store.get_session(state["session_id"]) if state.get("session_id") else None
            shown = self.store.display_state(state)
            thumb, adult = self.thumbnail(ch.channel_id, shown, ch.platform)
            platform = registry.find(ch.platform)
            off = platform is None or not self._platform_on(platform, enabled, disabled)  # 없는 플랫폼도 꺼진 것으로 보인다
            last = self.store.last_recorded_session(ch.channel_id, ch.platform)
            last_parts = self.store.sessions_of_live(ch.channel_id, last["live_id"], ch.platform) if last and last.get("live_id") else []
            last_parts = [p for p in last_parts if p.get("ended_at") and p.get("bytes")] or ([last] if last else [])
            elapsed = None
            if session and shown == st.RECORDING:
                elapsed = max(0, int((now - datetime.fromisoformat(session["started_at"])).total_seconds()))
            try:
                folder = str(Path(ch.output_dir).relative_to(self.cfg.record_root)) or "."
            except ValueError:
                folder = ch.output_dir
            rows.append({
                "channel_id": ch.channel_id, "platform": ch.platform, "name": ch.name,
                # 지원하지 않는 선택 기능의 표시는 화면이 감춘다
                "platform_name": platform.name if platform else ch.platform,
                "timemachine": bool(platform and platform.features.timemachine), "output_dir": folder, "quality": ch.quality,
                # 꺼진 플랫폼의 채널: 화면이 "…가 꺼져 있습니다"를 보인다
                "platform_off": off,
                "platform_note": ((platform.opt_in_notice(self.cfg).get("off_label") if platform else "이 설치본에 없는 플랫폼입니다")
                                  if off else None),
                "extension": ch.extension, "auto_record": ch.auto_record, "video_codec": ch.video_codec,
                "state": shown, "state_label": st.STATE_LABELS.get(shown, shown),
                "live_title": state.get("live_title") if session else None,
                "file": Path(session["final_path"]).name if session and session.get("final_path") else None,
                "elapsed": elapsed, "source": session["source"] if session else None,
                # 받고 있는 지난 부분
                "past": self.past_state(ch.platform, ch.channel_id) if ch.platform in self.past.active else None,
                "error": state.get("error"), "error_flag": bool(state.get("error_flag")),
                "last_check_at": state.get("last_check_at"),
                # 카드 정보
                "error_count": int(state.get("error_count") or 0),
                "quality_label": session.get("quality_label") if session and shown == st.RECORDING else None,
                "bytes": session.get("bytes") if session and shown == st.RECORDING else None,
                "file_started_at": (session.get("first_media_time") or session["started_at"]) if session else None,
                "thumb_url": thumb, "adult": adult,
                # 마지막 녹화: 같은 방송(방송 ID)에서 나뉜 파일은 합친다
                "last_started_at": min((p.get("first_media_time") or p["started_at"]) for p in last_parts) if last_parts else None,
                "last_seconds": sum(session_seconds(p) or 0.0 for p in last_parts) if last_parts else None,
            })
        return rows

    async def channel_views(self) -> list[dict[str, Any]]:
        """채널 목록과 화면에 보일 상태."""
        return await asyncio.to_thread(self._views)

    # ---- 플랫폼 요청 창구 ----
    def gate_values(self, platform_id: str) -> dict[str, float]:
        values = self._gate_values.get(platform_id)
        if values is None:
            values = self._gate_values[platform_id] = (self.store.gate_settings(platform_id) if self.store
                                                      else {"scan": gate_mod.DEFAULT_SCAN, "gap": gate_mod.DEFAULT_GAP})
        return values

    def set_gate_values(self, platform_id: str, scan: float | None = None, gap: float | None = None) -> dict[str, float]:
        """저장하면 다음 바퀴부터 적용한다."""
        values = self.store.set_gate_settings(platform_id, scan, gap)
        self._gate_values[platform_id] = values
        self._note_cycle(platform_id)
        return values

    def gap_of(self, platform_id: str) -> float:
        if self.t.gate_interval_override is not None:
            return self.t.gate_interval_override
        return self.gate_values(platform_id)["gap"]

    def gate_for(self, platform_id: str) -> gate_mod.Gate:
        gate = self.gates.get(platform_id)
        if gate is None:
            gate = self.gates[platform_id] = gate_mod.Gate(
                platform_id, lambda pid=platform_id: self.gap_of(pid), steps=self.t.throttle_steps,
                front_floor=self.t.gate_front_floor, on_pause=self._gate_paused, on_resume=self._gate_resumed)
        return gate

    def watched_count(self, platform_id: str) -> int:
        """감시 중인 채널 수(자동 녹화가 켜진 그 플랫폼의 채널)."""
        if self.store is None:
            return 0
        return sum(1 for ch in self.store.list_channels() if ch.platform == platform_id and ch.auto_record)

    def cycle_of(self, platform_id: str) -> float:
        """한 바퀴 시간(감시 중인 채널 수 × 채널 사이 간격)."""
        return gate_mod.cycle_seconds(self.watched_count(platform_id), self.gap_of(platform_id))

    def gate_info(self, platform_id: str) -> dict[str, Any]:
        """화면·진단용: 스캔 주기, 채널 사이 간격, 채널 수, 한 바퀴 시간, 늘어났는지, 멈춤 상태, 경고."""
        values = self.gate_values(platform_id)
        channels = self.watched_count(platform_id)
        cycle = gate_mod.cycle_seconds(channels, values["gap"])
        gate = self.gates.get(platform_id)
        info = {"scan": values["scan"], "gap": values["gap"], "channels": channels, "cycle": cycle,
                "extended": cycle > values["scan"], "warnings": gate_mod.warnings(values["scan"], values["gap"]),
                "paused": bool(gate and gate.paused()), "pause_left": gate.pause_left() if gate else 0.0}
        info["note"] = (f"채널 {channels}개를 간격 {values['gap']:g}초로 확인해 한 바퀴에 약 {cycle:g}초가 걸립니다"
                        if info["extended"] else None)
        return info

    def _note_cycle(self, platform_id: str) -> None:
        """주기가 늘어났으면(또는 바뀌었으면) 한 번 남긴다."""
        info = self.gate_info(platform_id)
        key = (info["channels"], info["gap"], info["scan"]) if info["extended"] else None
        if self._cycle_logged.get(platform_id) == key:
            return
        self._cycle_logged[platform_id] = key
        if key is not None:
            log.info("한 바퀴가 스캔 주기보다 길어 주기를 늘렸다: 채널 %d개, 간격 %g초, 한 바퀴 %g초", info["channels"],
                     info["gap"], info["cycle"], extra={"event": "gate_cycle_extended", "platform": platform_id,
                                                        "channels": info["channels"], "interval": info["gap"],
                                                        "cycle": info["cycle"]})

    async def pause_message(self, platform_id: str, detail: str = "") -> str:
        gate = self.gate_for(platform_id)
        minutes = (gate.status()["pause_seconds"] or 0) / 60
        msg = f"플랫폼이 확인을 막아 이 플랫폼의 확인을 {minutes:g}분 멈췄습니다. 그 뒤에 다시 확인합니다"
        if detail:
            msg += f"({detail})"
        platform = registry.find(platform_id)
        if gate.at_cap >= 3 and platform and platform.credential_spec.names and not await self.load_credentials(platform_id):
            msg += ". 쿠키를 넣으면 풀릴 수 있습니다"  # 쿠키 없이 상한에서 세 번 이어 막혔다
        return msg

    def _gate_paused(self, status: dict) -> None:
        pid = status["platform"]
        info = self.gate_info(pid)
        log.warning("요청 창구를 멈춘다 %g초", status["pause_seconds"],
                    extra={"event": "gate_paused", "platform": pid, "channels": info["channels"], "interval": info["gap"],
                           "cycle": info["cycle"]})
        for (wpid, _), w in self.workers.items():
            if wpid == pid:
                w.wake.set()
        if pid not in self._gate_notified:
            self._gate_notified.add(pid)  # 알림은 플랫폼당 한 번
            try:
                settings = self.store.get_settings()
                platform = registry.find(pid)
                self.notifier.notify(settings, "abnormal_end", "", platform.name if platform else pid,
                                     f"플랫폼이 확인을 막아 {status['pause_seconds'] / 60:g}분 동안 이 플랫폼의 확인을 멈췄습니다. "
                                     "그 뒤에 채널 하나로 먼저 다시 확인합니다")
            except Exception:  # noqa: BLE001 - 알림 실패가 창구를 막지 않는다
                pass

    def _gate_resumed(self, status: dict) -> None:
        pid = status["platform"]
        self._gate_notified.discard(pid)
        info = self.gate_info(pid)
        log.info("요청 창구를 다시 연다", extra={"event": "gate_resumed", "platform": pid, "channels": info["channels"],
                                            "interval": info["gap"], "cycle": info["cycle"]})
        for (wpid, _), w in self.workers.items():
            if wpid == pid:
                w.wake.set()

    # ---- 켜고 끄는 플랫폼 ----
    @staticmethod
    def _platform_on(platform: Platform, enabled: list[str], disabled: list[str] = ()) -> bool:
        if platform.opt_in:
            return platform.id in enabled and not platform.enable_blocked()
        if getattr(platform, "opt_out", False):
            return platform.id not in disabled and not platform.enable_blocked()
        return True

    def platform_on(self, platform_id: str | None) -> bool:
        """그 플랫폼을 지금 쓸 수 있는가(동기, 저장소를 읽는다)."""
        platform = registry.find(platform_id)
        if platform is None:
            return False
        if platform.opt_in:
            return self._platform_on(platform, self.store.enabled_platforms())
        if getattr(platform, "opt_out", False):
            return self._platform_on(platform, (), self.store.disabled_platforms())
        return True

    def live_states(self, platform_id: str) -> dict[str, tuple[bool, int]]:
        """실제로 확인한 그 플랫폼 채널(자동 녹화 켜짐·플랫폼 켜짐)의 마지막 상태와 epoch 시각."""
        return {cid: (open_, at) for cid, (open_, at, _) in self.live_states_with_ids(platform_id).items()}

    def live_states_with_ids(self, platform_id: str) -> dict[str, tuple[bool, int, str | None]]:
        """마지막 확인 상태에 방송 ID를 함께 싣는다."""
        if self.store is None or not self.platform_on(platform_id):
            return {}
        auto_ids = {ch.channel_id for ch in self.store.list_channels() if ch.platform == platform_id and ch.auto_record}
        now = int(time.time())
        out = {}
        for (pid, cid), w in list(self.workers.items()):
            if pid != platform_id or cid not in auto_ids:
                continue
            if w.recording or w.in_broadcast:
                out[cid] = (True, now, w.last_live_id)
            elif w.last_live is not None:
                is_open, at = w.last_live
                out[cid] = (bool(is_open), int(at), w.last_live_id if is_open else None)
        return out

    async def enable_platform(self, platform_id: str) -> None:
        """켜야 쓰는 플랫폼은 자체 점검을 통과해야 켜지고, 기본 켜짐 플랫폼은 바로 켜진다."""
        platform = registry.get(scope.select(platform_id, registry.DEFAULT))
        if not platform.opt_in and not getattr(platform, "opt_out", False):
            raise ValueError("켜고 끌 수 있는 플랫폼이 아닙니다")
        why = platform.enable_blocked()
        if why:
            raise PermissionError(why)
        if platform.opt_in:
            try:
                await asyncio.to_thread(platform.prepare_enable, self.cfg)
            except ValueError as e:
                log.warning("플랫폼 켜기 실패: %s", e, extra={"event": "platform_enable_failed", "platform": platform.id})
                raise
            await asyncio.to_thread(self.store.set_platform_enabled, platform.id, True)
        else:
            await asyncio.to_thread(self.store.set_platform_disabled, platform.id, False)
        self.clients.pop(platform.id, None)  # 고른 도구 판으로 새로 만든다
        log.info("플랫폼을 켰다", extra={"event": "platform_enabled", "platform": platform.id})
        for label, text in platform.tool_versions().items():
            log.info("%s: %s", label, text, extra={"event": "tool_version"})
        self._wake_platform(platform.id)

    def disable_block_reason(self, platform_id: str, open_sessions: list[dict[str, Any]] | None = None) -> str | None:
        """플랫폼을 지금 끌 수 없는 까닭을 돌려준다. 끌 수 있으면 None."""
        platform = registry.find(platform_id)
        if platform is None or (not platform.opt_in and not getattr(platform, "opt_out", False)):
            return None
        busy = [w for (pid, _), w in self.workers.items() if pid == platform.id and (w.recording or w.in_broadcast)]
        sessions = open_sessions if open_sessions is not None else (self.store.open_sessions() if self.store else [])
        open_sess = [s for s in sessions
                     if scope.legacy_platform(s, registry.DEFAULT, empty_is_default=False) == platform.id]
        if busy or open_sess:
            return f"녹화 중인 {platform.name} 채널이 있어 끌 수 없습니다. 녹화를 멈춘 뒤 다시 해 주십시오"
        if getattr(platform, "opt_out", False) and self.ext_active is not None:
            using = [e.title or e.name for e in self.ext_active() if platform.id in getattr(e, "requires_platforms", ())]
            if using:
                names = "·".join(using)
                return (
                    f"{names} 확장이 {platform.name}{_obj_particle(platform.name)} 쓰고 있어 끌 수 없습니다. "
                    f"{platform.name} 탭에서 {names} 확장을 끄고 서버를 다시 시작하면 끌 수 있습니다"
                )
        return None

    async def disable_platform(self, platform_id: str) -> None:
        """녹화 중이거나 방송 중으로 본 채널, 또는 그 플랫폼을 필요로 하는 확장이 켜져 있으면 끌 수 없다."""
        platform = registry.get(scope.select(platform_id, registry.DEFAULT))
        if not platform.opt_in and not getattr(platform, "opt_out", False):
            raise ValueError("켜고 끌 수 있는 플랫폼이 아닙니다")
        open_sess = await asyncio.to_thread(self.store.open_sessions)
        blocked = self.disable_block_reason(platform.id, open_sess)
        if blocked:
            raise ValueError(blocked)
        if platform.opt_in:
            await asyncio.to_thread(self.store.set_platform_enabled, platform.id, False)
        else:
            await asyncio.to_thread(self.store.set_platform_disabled, platform.id, True)
        log.info("플랫폼을 껐다", extra={"event": "platform_disabled", "platform": platform.id})
        self._wake_platform(platform.id)

    def _wake_platform(self, platform_id: str) -> None:
        for (pid, _), w in self.workers.items():
            if pid == platform_id:
                w.wake.set()

    async def resolve_channel(self, platform_id: str | None, text: str) -> tuple[str, str | None]:
        """채널 칸의 글(주소·ID·`@이름`)을 (채널 ID, 조회로 안 이름)으로. 못 찾으면 store.ValidationError."""
        platform = registry.get(scope.select(platform_id, registry.DEFAULT))
        try:
            return platform.parse_channel(text), None
        except ChannelLookupNeeded as need:
            client = self.client_for(platform.id)
            try:
                async with self.gate_for(platform.id).slot(gate_mod.FRONT):  # 채널 추가 때의 조회는 앞줄
                    cid, name = await client.lookup_channel(need.query, await self.load_credentials(platform.id))
            except ChannelParseError as e:
                raise st.ValidationError(str(e)) from None
            except ApiError as e:
                log.warning("채널 조회 실패: %s", e, extra={"event": "channel_lookup_failed", "platform": platform.id})
                raise st.ValidationError("채널을 조회하지 못했습니다. 잠시 뒤 다시 해 주십시오") from None
            if not platform.valid_channel_id(cid):
                raise st.ValidationError(platform.channel_id_error)
            log.info("채널 조회 %s", cid, extra={"event": "channel_lookup", "platform": platform.id, "channel_id": cid})
            return cid, clean_text(name)
        except ChannelParseError as e:
            raise st.ValidationError(str(e)) from None

    async def add_channel(self, **fields: Any) -> st.Channel:
        ch = await asyncio.to_thread(lambda: self.store.add_channel(**fields))
        if (ch.platform, ch.channel_id) not in self.workers:
            self._spawn_worker(ch.platform, ch.channel_id)
        self._note_cycle(ch.platform)
        self.events.emit("channel_added", ch.platform, ch.channel_id, name=ch.name, output_dir=ch.output_dir,
                         quality=ch.quality, extension=ch.extension, auto_record=ch.auto_record, video_codec=ch.video_codec)
        return ch

    async def update_channel(self, channel_id: str, platform_id: str | None = None, **changes: Any) -> st.Channel:
        ch = await asyncio.to_thread(lambda: self.store.update_channel(channel_id, platform=platform_id, **changes))
        worker = self.worker(ch.channel_id, ch.platform)
        if worker:
            worker.wake.set()  # 다음 확인부터 반영된다
        self.events.emit("channel_updated", ch.platform, ch.channel_id, changes=dict(changes))
        return ch

    # ---- 조작 ----
    async def manual_start(self, channel_id: str, platform_id: str | None = None) -> str:
        """지금 확인(방송 중이면 녹화를 시작한다)."""
        worker = self.worker(channel_id, platform_id)
        if worker is None:
            return "없는 채널"
        if worker.recording or worker.in_broadcast:
            return "이미 녹화 중"  # 아무것도 바꾸지 않는다
        if (not self.link_allows_recording()
                or not await asyncio.to_thread(self.platform_on, worker.platform_id)):
            return "플랫폼이 꺼져 있음"
        if scope.platform() is not None:
            ch = await asyncio.to_thread(self.store.get_channel, channel_id, worker.platform_id)
            if ch is not None and (problem := st.output_dir_problem(self.cfg.record_root, ch.output_dir)) is not None:
                return f"저장 폴더 오류: {problem}"
        worker.manual_once = True
        worker.wake.set()
        return "확인 요청함"

    async def manual_stop(self, channel_id: str, platform_id: str | None = None) -> str:
        """녹화 중지(같은 방송은 건너뛴다)."""
        worker = self.worker(channel_id, platform_id)
        if worker is None:
            return "없는 채널"
        if not (worker.recording or worker.in_broadcast):
            return "녹화 중이 아님"
        worker.stop_requested = True
        worker.wake.set()
        await self.past.stop(worker.platform_id, worker.channel_id)  # 지난 부분도 그만 받는다
        return "중지 요청함"

    async def stop_past(self, platform_id: str, channel_id: str) -> str:
        """방송이 끝난 뒤에도 받고 있는 지난 부분을 그만 받는다. 받은 것은 붙여서 남긴다."""
        return "그만 받기 요청함" if await self.past.stop(platform_id, channel_id) else "받는 중이 아님"

    def past_state(self, platform_id: str, channel_id: str) -> dict[str, Any] | None:
        """이 채널에서 받고 있는 지난 부분: status, reason, done_seconds, total_seconds, live_id. 끝났거나 없으면 None."""
        return self.past.state(platform_id, channel_id)

    async def remove_channel(self, channel_id: str, platform_id: str | None = None) -> str:
        """진행 중인 녹화를 먼저 중지·마무리한다."""
        worker = self.worker(channel_id, platform_id)
        if worker is not None:
            platform_id = worker.platform_id
            self.workers.pop((worker.platform_id, worker.channel_id), None)
            worker.remove_requested = True
            worker.wake.set()
            if worker.task:
                await asyncio.gather(worker.task, return_exceptions=True)
        found = await asyncio.to_thread(self.store.get_channel, channel_id, platform_id)
        if found is not None:
            await self.past.remove(found.platform, found.channel_id)  # 받던 지난 부분은 붙이지 않고 지운다
        await asyncio.to_thread(self.store.delete_channel, channel_id, platform_id)
        if found is not None:
            self.events.emit("channel_removed", found.platform, found.channel_id, result="삭제함")
        return "삭제함"

    async def refinalize(self, session_id: int) -> str:
        """CLI가 세션 번호로 요청한다. 횟수와 상관없이 한 번 다시 마무리한다(끝나기를 기다리지 않는다)."""
        session = await asyncio.to_thread(self.store.get_session, session_id)
        if session is None:
            return "없는 세션"
        if (problem := session_output_problem(self.cfg.record_root, session)) is not None:
            return f"저장 폴더 오류: {problem}"
        if await asyncio.to_thread(retry_source, session) is None:
            return "다시 마무리할 원본이 없습니다(마무리 실패 기록과 .raw 원본이 있어야 합니다)"
        self.schedule_finalize(session_id, retry=True)
        return "다시 마무리를 시작했습니다. 결과는 sessions 명령으로 확인하십시오"

    # ---- 파일 관리자 잠금 ----
    def locked_paths(self, except_session: int | None = None) -> list[str]:
        """녹화 중인 파일과 마무리할(하고 있는) 파일. 아직 없는 최종 파일은 그 폴더를 잠그는 데 쓴다."""
        from .finalize import REMUX_SUFFIX, raw_audio_paths

        out: list[str] = []
        for s in self.store.open_sessions() + self.store.unfinalized_sessions():
            if except_session is not None and s.get("id") == except_session:
                continue
            for key in ("part_path", "final_path"):
                if s.get(key):
                    out.append(s[key])
            if s.get("part_path"):
                out.append(str(audio_part(s["part_path"])))
            if s.get("finalize_status") == "running" and s.get("output_path"):
                out.append(s["output_path"])  # 다시 마무리 중인 `.raw.*` 원본
                out.extend(str(p) for p in raw_audio_paths(Path(s["output_path"])))
            if s.get("final_path"):
                final = Path(s["final_path"])
                out.extend(str(p) for p in raw_audio_paths(final.with_suffix(".raw.ts")))
                out.append(s["final_path"] + REMUX_SUFFIX)
        if self.merger:
            out.extend(self.merger.locked_paths())
        out.extend(self.past.locked())
        return out

    # ---- 쿠키 확인 ----
    def request_cookie_check(self, reason: str, platform_id: str | None = None) -> None:
        """성인 방송 시작 실패처럼 엔진 안에서 확인을 요청한다. 실제 확인은 따로 도는 작업이 한다."""
        pid = scope.select(platform_id, registry.DEFAULT)
        if registry.get(pid).credential_spec.checkable:
            self._cookie_reasons.append((reason, pid))
        self._cookie_wake.set()

    async def check_cookies(self, reason: str, platform_id: str | None = None) -> str:
        """확인하고 결과를 남긴다. 만료면 알린다. '확인 실패'는 알리지 않는다."""
        pid = scope.select(platform_id, registry.DEFAULT)
        values = await self.load_credentials(pid)
        result = await self.client_for(pid).check_credentials(values)
        self.last_cookie_checks[pid] = {"result": result, "reason": reason, "at": time.time()}
        log.info("쿠키 확인 %s (%s)", result, reason,
                 extra={"event": "cookie_check", "result": result, "reason": reason, "platform": pid})
        if result == "expired":
            settings = await asyncio.to_thread(self.store.get_settings)
            self.notifier.notify(settings, "cookie_expired", "", "", f"{registry.get(pid).name} 쿠키가 만료됐습니다")
        return result

    def _checkable(self) -> list[str]:
        return [p.id for p in registry.all_platforms() if p.credential_spec.checkable]

    async def _cookie_loop(self) -> None:
        """하루 한 번(쿠키가 있을 때만), 그리고 요청이 올 때 확인한다. 성인 방송 실패가 잇따라도 10분에 한 번만."""
        last_daily = time.monotonic()
        last_requested = -1e9
        while not self.stopping:
            try:
                await asyncio.wait_for(self._cookie_wake.wait(), timeout=min(self.t.cookie_check_interval, 3600))
            except asyncio.TimeoutError:
                pass
            self._cookie_wake.clear()
            if self.stopping:
                return
            try:
                now = time.monotonic()
                if self._cookie_reasons:
                    reason, pid = self._cookie_reasons[-1]
                    self._cookie_reasons.clear()
                    if (now - last_requested >= self.t.cookie_check_min_gap
                            and await asyncio.to_thread(self.platform_on, pid) and await self.load_credentials(pid)):
                        last_requested = now
                        await self.check_cookies(reason, pid)
                elif now - last_daily >= self.t.cookie_check_interval:
                    last_daily = now
                    for pid in self._checkable():
                        if await asyncio.to_thread(self.platform_on, pid) and await self.load_credentials(pid):
                            await self.check_cookies("daily", pid)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("쿠키 확인 중 예외", extra={"event": "cookie_check_exception"})

    def _busy_channel_dirs(self) -> set[str]:
        """녹화 중이거나 열린 세션·마무리 대기 세션이 있는 채널의 출력 폴더(실제 경로)."""
        if self.store is None:
            return set()
        busy_keys = {k for k, w in self.workers.items() if w.recording or w.in_broadcast}
        for s in self.store.open_sessions() + self.store.unfinalized_sessions():
            pid = scope.legacy_platform(s, registry.DEFAULT)
            if pid is not None and (scope.platform() is None or pid == scope.platform()):
                busy_keys.add((pid, s["channel_id"]))
        busy = self.past.busy_dirs()  # 지난 부분을 받는 폴더
        if not busy_keys:
            return busy
        return busy | {
            os.path.realpath(ch.output_dir)
            for ch in self.store.list_channels()
            if (ch.platform, ch.channel_id) in busy_keys
        }

    def run_maintenance_once(self) -> dict[str, int]:
        """점 폴더 격리·7일 삭제와 파일 없는 기록 보정을 한 회차 실행한다."""
        if self._maintenance is None:
            if self.store is None:
                return {}
            self._maintenance = MaintenanceRunner(
                self.cfg,
                self.store,
                ext_dot_dirs=lambda: self.ext_dot_dirs(),
                busy_dirs_provider=self._busy_channel_dirs,
                quarantine_max_age=self.t.quarantine_max_age_seconds,
            )
        return self._maintenance.run_once()

    async def _maintenance_loop(self) -> None:
        first_run = True
        while not self.stopping:
            if not first_run:
                try:
                    await asyncio.wait_for(self._maintenance_wake.wait(), timeout=max(0.05, float(self.t.maintenance_interval)))
                except asyncio.TimeoutError:
                    pass
                self._maintenance_wake.clear()
                if self.stopping:
                    return
            first_run = False
            try:
                await asyncio.to_thread(self.run_maintenance_once)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("점 폴더·기록 점검 중 예외", extra={"event": "maintenance_exception"})

    async def _control_loop(self) -> None:
        while not self.stopping:
            try:
                rows = await asyncio.to_thread(self.store.pending_controls)
                # CLI가 다른 프로세스에서 추가한 채널을 알아챈다. 추가하자마자 넣은 조작도 받도록 조작을 읽은 뒤, 처리하기 전에 한다
                for ch in await asyncio.to_thread(self.store.list_channels):
                    if (ch.platform, ch.channel_id) not in self.workers:
                        self._spawn_worker(ch.platform, ch.channel_id)
                for row in rows:
                    action, cid, pid = row["action"], row["channel_id"], row["platform"]
                    if action == "start":
                        result = await self.manual_start(cid, pid)
                    elif action == "stop":
                        result = await self.manual_stop(cid, pid)
                    elif action == "remove":
                        result = await self.remove_channel(cid, pid)
                    elif action.startswith("refinalize:"):
                        result = await self.refinalize(int(action.split(":", 1)[1]))
                    else:
                        result = "모르는 조작"
                    await asyncio.to_thread(self.store.finish_control, row["id"], result)
                    log.info("조작 %s: %s", action, result, extra={"event": "control", "channel_id": cid, "platform": pid})
                for key, worker in list(self.workers.items()):
                    if worker.task and worker.task.done():
                        self.workers.pop(key, None)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("조작 처리 중 예외", extra={"event": "control_exception"})
            await asyncio.sleep(self.t.control_poll)

    # ---- 종료 ----
    def request_stop(self) -> None:
        self._stop_event.set()

    async def stop(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        log.info("종료 시작", extra={"event": "stopping"})
        self.events.emit("server_stopping")
        if self._control_task:
            self._control_task.cancel()
        if self._cookie_task:
            self._cookie_task.cancel()
        if self._maintenance_task:
            self._maintenance_task.cancel()
        for worker in self.workers.values():
            worker.wake.set()
        tasks = [w.task for w in self.workers.values() if w.task]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self.t.shutdown_deadline)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=self.t.stop_grace + 6)
        await self.past.close()  # 지난 부분 수신기도 같은 유예 안에 끝났다
        # 마무리 중인 변환은 끊는다. 원본 `.part`가 남아 다음 기동에 처리된다
        if self.merger:
            await self.merger.stop()
        if self.finalizer:
            self.finalizer.kill_all()
        if self._finalize_tasks:
            _, pending = await asyncio.wait(list(self._finalize_tasks), timeout=10)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=5)
        if self._control_task:
            await asyncio.gather(self._control_task, return_exceptions=True)
        if self._cookie_task:
            await asyncio.gather(self._cookie_task, return_exceptions=True)
        if self._maintenance_task:
            await asyncio.gather(self._maintenance_task, return_exceptions=True)
        for client in self.clients.values():
            await client.aclose()
        await self.notifier.stop()
        await asyncio.to_thread(self.events.stop)  # 남은 사건을 전한다(듣는 쪽이 붙잡으면 기다리지 않는다)
        if self.store:
            await asyncio.to_thread(guard.track, self.locked_paths, False)
            await asyncio.to_thread(self.store.reset_runtime_state)
            self.store.close()
        self._lock.release()
        log.info("종료 완료", extra={"event": "stopped"})

    async def serve(self) -> None:
        # 종료 신호는 기동하기 전부터 받는다. 기동하는 중에 온 신호는 기동을 마친 뒤 바로 정리하고 끝낸다
        # (처리기를 기동 뒤에 달면 그 사이에 온 신호가 정리 없이 프로세스를 죽인다)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.request_stop)
        own = scope.platform()
        client = state_link.StateClient.from_env(self, registry.find(own) if own else None)
        await self.start()
        try:
            async with state_link.reporting(client):
                await self._stop_event.wait()
        finally:
            await self.stop()
