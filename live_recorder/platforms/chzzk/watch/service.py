"""시청 확장 서비스. 1초 루프 한 바퀴는 step()이고 시험은 step()을 직접 부른다.

- 잠금 하나(threading.Lock)를 1초 루프 일과 API 쓰기가 쥔다. 파일·sqlite 일은 확장 전용 실행기(2스레드, 이름 watch)에서 한다.
- 상태 조회·진단·정보는 잠금 없이 스냅숏(self.snap)만 읽는다. 조회 API와 로그 묶음은 읽기 전용 연결을 쓴다.
- 쿠키 원문은 cookie.inbox로 한 번 쓰고 버린다. 저장소·로그·응답·스냅숏 어디에도 남기지 않는다.
- 녹화기 치지직 로그인을 작업기로 자동으로 넘기고, 1순위를 녹화 채널에서 만들고,
  팔로잉 씨앗을 녹화기 쪽에서 받아 followings.json으로 넘긴다. 채널 요약·그림은
"""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from ssalmuk_worker import protocol as P

from live_recorder import PROGRAM_NAME, __version__

from . import alerts as A
from . import config as C
from . import present
from . import recorder as R
from . import store as S
from .extension import WatchError
from .link import QueueLink, older_records, parse_lines, read_channels, read_shot

STALE_SEC = 30          # 작업기 심장박동이 끊겼다고 보는 시간
BOOT_MISMATCH_SEC = 30
STALE_NOTIFY_SEC = 300  # 응답 없음 알림
HELLO_EVERY, STATUS_EVERY, BUSY_EVERY, REC_EVERY, PRUNE_EVERY = 5, 2, 5, 5, 3600
CMD_PENDING_MAX = 16
CMD_NO_ANSWER = 720     # 한 개 120초 + 받아 주는 나이 600초
COOKIE_NOT_TAKEN = 600
COOKIE_RESULT_WAIT = 60
COOKIE_CLEAR_RETRY = 30
HOLD_ERROR_SHOW = 10
CHANNELS_CACHE = 5
LOGIN_EVERY = 5         # 녹화기 자격 파일 stat 주기
GROUP_EVERY = 5         # 녹화 채널 목록 비교 주기(채널 사건이 오면 바로)
FOLLOW_EVERY = 3600     # 팔로잉 받기(성공·실패 모두 다음 시간에 다시, 로그인이 바뀌면 바로)
FOLLOW_TICK = 30
FOLLOW_FILE_EVERY = 10  # followings.json이 지울 때 다시 쓴다
SHOT_COOLDOWN = 30      # 화면 가져오기(shot) 전역 쿨다운
SUMMARY_CACHE = 2       # 채널 요약 캐시
SHOT_PRUNE_EVERY = 3600
NO_LOGIN_TEXT = "녹화기의 치지직 로그인이 없습니다. 쿠키 탭에서 치지직 쿠키를 넣어 주십시오"
LANES = (("events", P.EVENT_NAME, 50, P.EVENT_FILE_MAX), ("balances", P.SEQ_NAME, 20, P.BALANCES_MAX),
         ("daily", P.SEQ_NAME, 5, P.DAILY_MAX))
USER_COMMANDS = ("reload", "restart", "shot", "view", "test")

STATE_TEXT = {
    "no_root": "작업 폴더를 열 수 없습니다",
    "absent": "작업기 소식이 없습니다. 작업기 컨테이너가 꺼져 있거나 아직 시작하지 않았습니다",
    "mismatch": "작업기 규약 판이 맞지 않습니다. 녹화기와 작업기를 같은 판으로 맞춰 주세요",
    "starting": "작업기가 시작하는 중입니다",
    "checking": "작업기 소식을 확인하는 중입니다",
    "broken": "시청 확장을 시작하지 못했습니다. 로그를 확인해 주세요",
}
LANE_TEXT = {"events": "사건", "balances": "잔액", "daily": "일일 요약"}


def _code(e: Exception) -> str:
    return P.text(getattr(e, "code", None) or str(e), 60)


def _epoch(ts: Any) -> float | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=P.KST)).timestamp()


class _Once:
    """같은 코드의 문제는 로그에 한 번만 남긴다."""

    def __init__(self, log) -> None:
        self.log, self.seen = log, set()

    def _emit(self, level: str, message: str, key: str) -> None:
        if key in self.seen:
            return
        self.seen.add(key)
        getattr(self.log, level)(message, extra={"event": "watch_link", "reason": P.text(key, 80)})

    def warning(self, message: str, key: str) -> None:
        self._emit("warning", message, key)

    def error(self, message: str, key: str) -> None:
        self._emit("error", message, key)


class WatchService:
    interval = 1.0  # 1초 루프(시험은 길게 바꾸고 step()을 직접 부른다)

    def __init__(self, ctx, queue_path: str, store: S.WatchStore | None, config: C.WatchConfig, *,
                 clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic) -> None:
        self.ctx, self.log = ctx, ctx.log
        self.queue_path = queue_path
        self.store, self.config = store, config
        self.store_broken = store is None
        self.link = QueueLink(queue_path)
        self.lock = threading.Lock()
        self.pool: ThreadPoolExecutor | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self.clock, self.mono = clock, mono
        self.alerts = A.Alerts(getattr(ctx, "notify", None), clock=lambda: self.clock(), mono=lambda: self.mono())
        self.recording_source: Callable[[], list[dict]] | None = None
        self.log_once = _Once(self.log)
        # 작업기 상태
        self.state, self.code, self.since = "absent", None, self.clock()
        self.checking = False
        self.last_codes: deque = deque(maxlen=8)
        self.hello: dict | None = None
        self.hello_err: str | None = None
        self.hello_at: float | None = None
        self.hello_key: tuple | None = None
        self.status: dict | None = None
        self.status_last: dict | None = None
        self.status_err: str | None = None
        self.status_at: float | None = None
        self.hb = P.Heartbeat(lambda: self.mono())
        self.seq0: int | None = None
        self.first_mono: float | None = None
        self.seen_change = False
        self.boot_mismatch_since: float | None = None
        self.stale_mono: float | None = None
        self.stale_wall: float | None = None
        self.stale_notified = False
        # 설정
        self.cfg_doc: dict | None = None
        self.config_broken = False
        self.config_dirty = False
        # 쉬기
        self.hold_until: int | None = None
        self.hold_source: str | None = None
        self.hold_set_at: float | None = None
        self.hold_seq: int | None = None
        self.hold_err_since: float | None = None
        # busy
        self.busy_seq = 0
        self.busy_at: float | None = None
        self.busy_dirty = True
        self.rec_store: set[str] = set()
        self.rec_events: dict[str, tuple[bool, float]] = {}
        self.rec_lock = threading.Lock()  # rec_events만 지키는 짧은 잠금(녹화 루프 스레드가 self.lock을 기다리지 않게)
        self.rec_at: float | None = None
        self.recording: list[str] = []
        self.live_source: Callable[[], dict[str, tuple[bool, float]]] | None = None
        self.live_hints: dict[str, tuple[bool, int]] = {}
        # 받기
        self.guard = P.SeqGuard()
        self.ignored: dict[str, dict[str, tuple[int, int]]] = {lane: {} for lane, *_ in LANES}
        self.ignored["cmd_done"] = {}
        self.ignore_list = P.IgnoreList()
        self.blocked: dict[str, dict[str, Any]] = {}
        self.dropped = {"bad": 0, "guard": 0, "dup": 0, "old": 0}
        self.unmatched: dict[str, int] = {lane: 0 for lane, *_ in LANES}
        self.prune_at: float | None = None
        self.rows: dict[str, int] = {}
        # 명령
        self.pending: dict[str, dict[str, Any]] = {}
        self.recent: deque = deque(maxlen=10)
        # 쿠키
        self.cookie_written_at: float | None = None
        self.cookie_watching = False
        self.cookie_taken_mono: float | None = None
        self.cookie_base: tuple | None = None  # 받힌 것을 처음 본 때 다시 읽은 status의 (boot, seq)
        self.cookie_result: str | None = None
        self.cookie_note: str | None = None
        # 녹화기 로그인. 값은 두지 않는다: 열쇠(자격 파일 stat)와 저장 시각만
        self.login_key: str | None = None
        self.login_saved: float | None = None
        self.login_at: float | None = None
        self.sent_key: str | None = None    # 마지막으로 작업기에 넘긴 로그인 열쇠(meta cookie_key)
        self.sent_boot: str | None = None   # 그때의 작업기 boot
        self.cleared_boot: str | None = None
        self.clear_retry_at = float("-inf")
        # 1순위
        self.group_rows: list[dict] = []
        self.group_eligible = 0
        self.group_at: float | None = None
        self.group_dirty = True
        self.legacy_logged = False
        # 팔로잉 씨앗
        self.follow_cache = R.FollowCache(ctx.data_dir / "followings.json")
        self.follow: dict | None = None      # {"at", "at_epoch", "key", "list"}
        self.follow_try_at: float | None = None
        self.follow_try_key: str | None = None
        self.follow_result: str | None = None
        self.follow_file_at: float | None = None
        self.follow_written: bytes | None = None
        self.follow_task: asyncio.Task | None = None
        self.follow_fetch = R.fetch_followings  # 시험이 바꿔 넣는다
        # 채널별 그림·요약
        self.shots = R.Shots(ctx.data_dir / "shots")
        self.shot_mono: float | None = None
        self.shot_prune_at: float | None = None
        self.summary_cache: dict[str, tuple[float, dict]] = {}
        # 화면 값
        self.channels_cache: tuple[float, dict | None] | None = None
        self.snap: dict[str, Any] = {}

    # ---- 기록 ----
    # ---- 시작·종료 ----
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="watch")
        try:
            await self.loop.run_in_executor(self.pool, self.startup)
        except BaseException:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = None
            raise
        self.task = self.loop.create_task(self._run())
        self.follow_task = self.loop.create_task(self._follow_run())

    async def _run(self) -> None:
        while True:
            try:
                await self.loop.run_in_executor(self.pool, self.step)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - 한 바퀴의 오류로 루프를 멈추지 않는다
                self.log_once.error("시청 루프 오류", key=f"loop:{type(e).__name__}")
            await asyncio.sleep(self.interval)

    async def stop(self) -> None:
        """루프를 멈추고 닫는다. busy.json에 쉬기 해제(null)를 쓰지 않는다(작업기는 마지막 쉬기를 만료까지 유지한다)."""
        if self.follow_task is not None:
            self.follow_task.cancel()
            try:
                await self.follow_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self.follow_task = None
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self.task = None
        if self.pool is not None:
            pool, self.pool = self.pool, None
            await asyncio.get_running_loop().run_in_executor(None, lambda: pool.shutdown(wait=True, cancel_futures=True))
        with self.lock:
            self.link.close()
            if self.store is not None:
                self.store.close()

    async def call(self, fn: Callable, *args: Any) -> Any:
        """API가 부르는 일(파일·sqlite)을 확장 전용 실행기에서."""
        if self.pool is None or self.loop is None:
            raise WatchError(503, STATE_TEXT["broken"])
        return await self.loop.run_in_executor(self.pool, fn, *args)

    def startup(self) -> None:
        """시작 순서(잠금 안, 한 번). 예외는 그대로 올린다(확장이 broken으로 뜬다)."""
        with self.lock:
            now = self.clock()
            if self.store is not None:
                self.busy_seq = P.integer(self.store.meta("busy_seq", 0), 0, 10**12) or 0
                self.guard = P.SeqGuard(self.store.meta("guard") if isinstance(self.store.meta("guard"), dict) else None)
                self.stale_notified = self.store.meta("stale_notified", 0) == 1
                self.rows = self.store.counts()
                key = self.store.meta("cookie_key")
                self.sent_key = key if isinstance(key, str) and key else None
            self.follow = self.follow_cache.load()
            opened = self.link.open()  # 1
            if opened:
                self.link.cleanup_tmp()  # 2
                self._startup_cookie(now)  # 3
            self._load_rest(now)  # 4
            if opened:
                self._read_status(self.mono())  # 5
                self._read_hello(self.mono())
                self._inherit_rest(now)
            self._init_config()
            self._refresh_login(self.mono(), force=True)
            self._sync_group(self.mono(), force=True)
            self._judge(self.mono())
            if opened and self.state != "mismatch":
                self._sync_config(raise_errors=True)  # 6
                self._refresh_recording(self.mono())
                self._write_busy(raise_errors=True)  # 7
                self._follow_file(self.mono(), force=True)
            self._snapshot()

    def _startup_cookie(self, now: float) -> None:
        if not self.link.cookie_present():
            return
        base = self.store.meta("cookie_written_at") if self.store is not None else None
        if P.num(base, 0, 10**11) is None:
            base = self.link.cookie_mtime()
        if base is None or now - base > COOKIE_NOT_TAKEN:
            self.link.remove_cookie(self.ignore_list)
            self.cookie_result = "not_taken"
            self.cookie_written_at = base
            self.log.info("작업기가 받지 않은 쿠키를 지웠다", extra={"event": "watch_cookie", "result": "not_taken"})
        else:
            self.cookie_written_at, self.cookie_watching = float(base), True

    # ---- 쉬기 ----
    def _load_rest(self, now: float) -> None:
        if self.store is None:
            return
        until, source = self.store.meta("hold_until"), self.store.meta("hold_source")
        self.hold_set_at = P.num(self.store.meta("hold_set_at"), 0, 10**11)
        self.hold_source = source if isinstance(source, str) else None
        if type(until) is int and now < until <= now + P.HOLD_MAX_SEC:
            self.hold_until = until
        elif self.hold_source in ("button", "worker"):
            self.hold_until, self.hold_source = None, "expired"
            self._save_rest()

    def _inherit_rest(self, now: float) -> None:
        """meta에 쉬기 기록이 한 번도 없을 때만(데이터 폴더를 새로 만든 경우) 작업기 상태의 만료 시각을 이어받는다."""
        if self.store is None or self.store.has_meta("hold_source") or self.hold_until is not None:
            return
        busy = (self.status or {}).get("busy") if isinstance((self.status or {}).get("busy"), dict) else {}
        uh = busy.get("user_hold")
        until = uh.get("until_epoch") if isinstance(uh, dict) else None
        if type(until) is int and now < until <= now + P.HOLD_MAX_SEC:
            self.hold_until, self.hold_source, self.hold_set_at = until, "worker", now
            self._save_rest()
            self.log.info("작업기 상태의 쉬기를 이어받았다", extra={"event": "watch_rest", "source": "worker"})

    def _save_rest(self) -> None:
        if self.store is None:
            return
        try:
            self.store.set_meta(hold_until=self.hold_until if self.hold_until is not None else "",
                                hold_source=self.hold_source or "", hold_set_at=self.hold_set_at)
        except sqlite3.Error:
            self.log_once.error("시청 저장소에 쉬기를 적지 못했다", key="store:rest")

    def _hold_active(self, now: float) -> bool:
        return self.hold_until is not None and now < self.hold_until

    def _check_rest_expiry(self, now: float) -> None:
        if self.hold_until is not None and now >= self.hold_until:
            self.hold_until, self.hold_source, self.hold_seq = None, "expired", None
            self._save_rest()
            self.busy_dirty = True
            self.log.info("쉬기가 끝났다", extra={"event": "watch_rest", "result": "expired"})

    def rest(self, hours: Any) -> dict:
        if type(hours) is not int or hours not in (1, 2, 4):
            raise WatchError(400, "쉬기 시간은 1, 2, 4시간 가운데 하나입니다")
        with self.lock:
            if self.state in ("mismatch", "no_root"):
                raise WatchError(409, STATE_TEXT[self.state])
            now = self.clock()
            self.hold_until, self.hold_source, self.hold_set_at, self.hold_seq = int(now) + hours * 3600, "button", now, None
            self.hold_err_since = None
            self._save_rest()
            self._write_busy()
            self.log.info("쉬기를 걸었다", extra={"event": "watch_rest", "result": "set"})
            self._snapshot()
            return {"rest": self.snap["rest"]}

    def rest_clear(self) -> dict:
        with self.lock:
            if self.state in ("mismatch", "no_root"):
                raise WatchError(409, STATE_TEXT[self.state])
            self.hold_until, self.hold_source, self.hold_seq, self.hold_err_since = None, "clear", None, None
            self.hold_set_at = self.clock()
            self._save_rest()
            self._write_busy()
            self.log.info("쉬기를 풀었다", extra={"event": "watch_rest", "result": "clear"})
            self._snapshot()
            return {"rest": None}

    # ---- busy ----
    def note_recording(self, platform: str | None, channel_id: str | None, on: bool) -> None:
        """녹화 시작·종료 사건(루프 스레드에서 call_soon_threadsafe로 온다)."""
        if platform not in (None, "chzzk") or not isinstance(channel_id, str) or not P.HEX32.fullmatch(channel_id):
            return
        with self.rec_lock:
            self.rec_events[channel_id] = (on, self.mono())
        self.busy_dirty = True

    def _refresh_recording(self, m: float) -> None:
        if self.recording_source is not None and (self.rec_at is None or m - self.rec_at >= REC_EVERY):
            try:
                rows = self.recording_source()
                self.rec_store = {r.get("channel_id") for r in rows
                                  if r.get("platform", "chzzk") == "chzzk" and isinstance(r.get("channel_id"), str)
                                  and P.HEX32.fullmatch(r["channel_id"])}
                with self.rec_lock:
                    for cid, (_, at) in list(self.rec_events.items()):
                        if at < m - 1:
                            self.rec_events.pop(cid, None)
            except Exception:  # noqa: BLE001
                self.log_once.warning("녹화 중 채널을 읽지 못했다", key="recording")
            self.rec_at = m
        with self.rec_lock:
            events = dict(self.rec_events)
        on = {c for c, (v, _) in events.items() if v}
        off = {c for c, (v, _) in events.items() if not v}
        rec = sorted(((self.rec_store - off) | on))[:32]
        if rec != self.recording:
            self.recording = rec
            self.busy_dirty = True

    def _live_hint_supported(self) -> bool:
        feats = (self.hello or {}).get("features")
        return isinstance(feats, list) and "live_hint" in feats

    def _collect_live_hints(self, now: float) -> dict[str, tuple[bool, int]]:
        raw: dict[str, tuple[bool, float]] = {}
        if self.live_source is not None:
            try:
                raw = self.live_source() or {}
            except Exception:  # noqa: BLE001
                self.log_once.warning("방송 상태 힌트를 읽지 못했다", key="live_hints")
                raw = {}
        hints: dict[str, tuple[bool, int]] = {}
        for cid in self.recording:
            if len(hints) >= P.LIVE_HINT_MAX:
                break
            if isinstance(cid, str) and P.HEX32.fullmatch(cid):
                hints[cid] = (True, int(now))
        for cid, val in raw.items():
            if len(hints) >= P.LIVE_HINT_MAX:
                break
            if cid in hints or not isinstance(cid, str) or not P.HEX32.fullmatch(cid):
                continue
            if not isinstance(val, (tuple, list)) or len(val) < 2:
                continue
            op, at = val[0], val[1]
            if not P.is_flag(op) or isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
                continue
            at_i = int(at)
            if 0 <= at_i <= 10**11:
                hints[cid] = (op, at_i)
        return hints

    def _refresh_live_hints(self, now: float) -> None:
        if not self._live_hint_supported():
            self.live_hints = {}
            return
        hints = self._collect_live_hints(now)
        prev = self.live_hints
        changed = set(hints) != set(prev) or any(
            hints[c][0] != prev[c][0] or abs(hints[c][1] - prev[c][1]) >= 30 for c in hints
        )
        self.live_hints = hints
        if changed:
            self.busy_dirty = True

    def _write_busy(self, raise_errors: bool = False) -> None:
        if self.state in ("mismatch", "no_root") or self.link.root is None:
            return
        now = self.clock()
        self.busy_seq += 1
        if self.store is not None:
            try:
                self.store.set_meta(busy_seq=self.busy_seq)
            except sqlite3.Error:
                self.log_once.error("시청 저장소에 busy 순번을 적지 못했다", key="store:busy")
        hold = {"until": int(self.hold_until), "reason": "user"} if self._hold_active(now) else None
        doc: dict[str, Any] = {"seq": self.busy_seq, "recording": list(self.recording), "policy": "watch", "user_hold": hold}
        if self._live_hint_supported():
            items = [(cid, {"open": op, "at": at}) for cid, (op, at) in self.live_hints.items()]
            live = dict(items)
            # BUSY_MAX(8 KiB)를 넘지 않도록 뒤에서부터 줄인다(녹화 중 채널이 앞에 온다)
            while live:
                probe = {"version": P.VERSION, **doc, "live": live}
                if len(json.dumps(probe, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= P.BUSY_MAX:
                    break
                items.pop()
                live = dict(items)
            if live:
                doc["live"] = live
        try:
            self.link.write_busy(doc)
        except (OSError, P.ProtocolError) as e:
            if raise_errors:
                raise
            self.log_once.warning("busy.json을 쓰지 못했다", key=f"busy:{type(e).__name__}")
            return
        self.busy_at, self.busy_dirty = self.mono(), False
        if hold is not None and self.hold_seq is None:
            self.hold_seq = self.busy_seq

    # ---- 설정 ----
    def _init_config(self) -> None:
        if self.cfg_doc is not None or self.config_broken:
            return
        state, doc = self.config.load()
        if state == "ok":
            self.cfg_doc, self.config_dirty = doc, True
            if self.config.legacy_dropped and not self.legacy_logged:
                self.legacy_logged = True  # 옛 판의 손으로 넣은 시청 채널: 녹화 채널에서 다시 만든다(이주)
                self.log.info(f"옛 시청 채널 {self.config.legacy_dropped}개를 버리고 녹화 채널로 바꾼다",
                              extra={"event": "watch_config", "result": "migrated"})
                self.group_dirty = True
        elif state == "broken":
            self.config_broken = True
            self.log_once.error("시청 설정 파일을 읽지 못했다. 큐 설정은 쓰지 않는다", key="config:broken")
        elif self.link.root is not None:
            queue = self.link.read_queue_config()
            if queue is not None:  # 데이터 폴더만 잃었다: 큐의 설정을 이어받고 큐는 다시 쓰지 않는다
                self.cfg_doc = C.from_queue(queue)
                self.config.save(self.cfg_doc)
                self.log.info("큐의 설정을 이어받았다", extra={"event": "watch_config", "source": "queue"})
            else:
                self.cfg_doc = C.default_doc()
                self.config.save(self.cfg_doc)
                self.config_dirty = True

    def _status_rev(self) -> int | None:
        cfg = (self.status_last or {}).get("config")
        return P.integer(cfg.get("rev"), 1, 10**12) if isinstance(cfg, dict) else None

    def _sync_config(self, raise_errors: bool = False) -> None:
        if self.config_broken or self.cfg_doc is None or self.state in ("mismatch", "no_root") or self.link.root is None:
            return
        try:
            ours = C.normalize(self.cfg_doc, self.login_key is not None)
        except P.ProtocolError:
            self.config_broken = True
            self.log_once.error("시청 설정이 규약 검사를 통과하지 못해 쓰지 않았다", key="config:invalid")
            return
        if self.link.read_queue_config() == ours:
            self.config_dirty = False
            return
        srev = self._status_rev()
        if srev is not None and self.cfg_doc["rev"] <= srev:  # 데이터 폴더를 잃은 경우: rev가 뒤로 가지 않게
            self.cfg_doc = {**self.cfg_doc, "rev": srev + 1}
            self.config.save(self.cfg_doc)
        try:
            self.link.write_config(C.queue_doc(self.cfg_doc, self.login_key is not None))
        except (OSError, P.ProtocolError) as e:
            if raise_errors:
                raise
            self.log_once.warning("큐에 설정을 쓰지 못했다", key=f"config:{type(e).__name__}")
            self.config_dirty = True
            return
        self.config_dirty = False
        self.log.info("큐에 설정을 썼다", extra={"event": "watch_config", "result": "written"})

    def set_config(self, body: Any) -> dict:
        try:
            q, e = C.parse_input(body)
        except C.ConfigInputError as err:
            raise WatchError(400, str(err)) from None
        with self.lock:
            return self._set_config_locked(q, e)

    def _set_config_locked(self, q: dict, e: dict) -> dict:
        if self.cfg_doc is None:  # 깨진 설정(또는 아직 없음): 깨진 파일을 옮기고 처음 값 위에 얹는다
            base = C.default_doc()
            srev = self._status_rev()
            rev = srev + 1 if srev else 1
        else:
            base, rev = self.cfg_doc, self.cfg_doc["rev"] + 1
        new = {"rev": rev, "queue": {**base["queue"], **q}, "ext": {**base["ext"], **e}}
        try:
            C.normalize(new)
        except P.Reject as err:
            raise WatchError(400, C.reject_text(err.code)) from None
        if self.config_broken:
            self.config.move_bad()
        self.config.save(new)
        self.cfg_doc, self.config_broken, self.config_dirty = new, False, True
        if new["ext"]["exclude_ids"] != base["ext"].get("exclude_ids"):
            self.group_dirty = True
            self._sync_group(self.mono())
            self.summary_cache.clear()
            self._follow_file(self.mono(), force=True)  # 작업기 다리가 같은 값으로 팔로잉을 거른다
        self._sync_config()
        self.log.info("시청 설정을 저장했다", extra={"event": "watch_config", "result": "saved"})
        self._snapshot()
        return self.config_view()

    def config_view(self) -> dict:
        st = self.status_last or {}
        cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
        err = cfg.get("error") if isinstance(cfg.get("error"), str) else None
        doc = self.cfg_doc or C.default_doc()
        listed = {r["id"] for r in self.group_rows}  # 1순위 목록에 보이는 녹화 채널은 2순위에 다시 적지 않는다
        followed = {x["id"] for x in ((self.follow or {}).get("list") or [])}
        follows = [{"id": x["id"], "name": x["name"], "open": x["open"], "collect": x["id"] not in self._exclude()}
                   for x in ((self.follow or {}).get("list") or []) if x["id"] not in listed]
        recording = set(self.recording)
        return {"rev": self.cfg_doc["rev"] if self.cfg_doc else None, "queue": doc["queue"], "ext": doc["ext"],
                "group": [{**r, "recording": r["id"] in recording, "following": r["id"] in followed} for r in self.group_rows],
                "group_max": P.MAX_CHANNELS, "group_eligible": self.group_eligible,
                "follow": {**self._follow_view(), "list": follows, "n": len(follows) if (self.follow or {}).get("list") is not None else None,
                           "in_group": len(followed & listed)},
                "applied_rev": self._status_rev(), "error": P.text(err, 60) if err else None,
                "error_text": present.config_error_text(err), "broken": self.config_broken,
                "broken_text": "설정 파일을 읽지 못했습니다. 다시 저장하면 새로 만듭니다" if self.config_broken else "",
                "notify_enabled": self._core_notify_enabled()}

    def _core_notify_enabled(self) -> bool | None:
        try:
            return bool(self.ctx.core_settings().notify_enabled)
        except Exception:  # noqa: BLE001
            return None

    # ---- 작업기 상태 ----
    def _read_status(self, m: float) -> None:
        self.status_at = m
        try:
            st = self.link.read_status()
            self.status_err = None
        except P.ProtocolError as e:
            st, self.status_err = None, _code(e)
            self.log_once.warning(f"작업기 status.json이 올바르지 않다: {self.status_err}", key=f"status:{self.status_err}")
        prev_boot = (self.status_last or {}).get("boot")
        self.status = st
        if st is None:
            return
        self.status_last = st
        if self.seq0 is None:
            self.seq0, self.first_mono = st["seq"], m
        elif st["seq"] != self.seq0:
            self.seen_change = True
        self.hb.see(st["seq"])
        if st["boot"] != prev_boot:
            self.hello_at = None  # boot가 바뀌면 hello를 곧 다시 읽는다

    def _read_hello(self, m: float) -> None:
        self.hello_at = m
        was_hint = self._live_hint_supported()
        try:
            h = self.link.read_hello()
            self.hello_err = None
        except P.ProtocolError as e:
            h, self.hello_err = None, _code(e)
            self.log_once.warning(f"작업기 hello.json이 올바르지 않다: {self.hello_err}", key=f"hello:{self.hello_err}")
        self.hello = h
        if self._live_hint_supported() != was_hint:
            self.busy_dirty = True
        key = None if h is None else (h.get("version"), h.get("worker"), h.get("boot"))
        if key is not None and key != self.hello_key:
            if self.blocked:  # 첫 hello(앞서 옛 판 hello만 있던 경우 포함)에도 다시 읽는다
                for lane, info in self.blocked.items():  # 판을 맞췄을 수 있다: 막아 둔 파일을 다시 읽는다
                    for name in info["names"]:
                        self.ignored[lane].pop(name, None)
                self.blocked = {}
            self.hello_key = key

    def _judge(self, m: float) -> None:
        checking = False
        if self.link.root is None:
            state, code = "no_root", None
        elif self.hello_err == "version":
            state, code = "mismatch", "version"
        elif self.hello_err:
            state, code = "bad", self.hello_err
        elif self.hello is None:
            state, code = "absent", None
        elif self.status_err:
            state, code = "bad", self.status_err
        elif self.status is None:
            state, code = "starting", None
        elif self.hello["boot"] != self.status["boot"]:
            if self.boot_mismatch_since is None:
                self.boot_mismatch_since = m
            state, code = ("bad", "boot_mismatch") if m - self.boot_mismatch_since > BOOT_MISMATCH_SEC else ("starting", None)
        elif not self.seen_change:
            self.boot_mismatch_since = None
            if self.first_mono is not None and m - self.first_mono > STALE_SEC:
                state, code = "stale", None
            else:
                state, code, checking = "starting", None, True
        elif self.hb.age() > STALE_SEC:
            self.boot_mismatch_since = None
            state, code = "stale", None
        else:
            self.boot_mismatch_since = None
            state, code = "ok", None
        if self.hello is not None and self.status is not None and self.hello["boot"] == self.status["boot"]:
            self.boot_mismatch_since = None
        self.checking = checking
        if (state, code) != (self.state, self.code):
            self.state, self.code, self.since = state, code, self.clock()
            if code:
                self.last_codes.append(code)
            self.log.info(f"작업기 연결 상태: {state}", extra={"event": "watch_link", "status": state,
                                                          "reason": P.text(code, 60) if code else None})

    def _stale_alert(self, m: float, notes: list) -> None:
        if self.state == "stale":
            if self.stale_mono is None:
                self.stale_mono, self.stale_wall = m, self.clock()
            if m - self.stale_mono > STALE_NOTIFY_SEC and not self.stale_notified:
                at = _epoch((self.status_last or {}).get("at"))
                notes.append(("worker_stale", f"작업기가 5분째 응답하지 않습니다. 마지막 소식 {present.hhmm(at) or '없음'}"))
                self._set_stale_notified(True)
        elif self.state == "ok":
            if self.stale_notified:
                began = self.stale_wall if self.stale_wall is not None else self.clock()
                minutes = max(1, round((self.clock() - began) / 60))
                notes.append(("worker_back", f"작업기가 다시 응답합니다(멈춘 시간 {minutes}분)"))
                self._set_stale_notified(False)
            self.stale_mono = self.stale_wall = None

    def _set_stale_notified(self, value: bool) -> None:
        self.stale_notified = value
        if self.store is not None:
            try:
                self.store.set_meta(stale_notified=1 if value else 0)
            except sqlite3.Error:
                pass

    # ---- 한 바퀴 ----
    def step(self) -> None:
        notes: list[tuple[str, str]] = []
        daily: list[dict] = []
        with self.lock:
            self._tick(notes, daily)
            self._snapshot()
        for kind, body in notes:
            result = self.alerts.send(kind, body)
            self.log.info("시청 알림", extra={"event": "watch_notify", "kind": kind, "result": result})
        for row in daily:
            self._send_daily(row)
        if notes or daily:
            with self.lock:
                self._snapshot()

    def _tick(self, notes: list, daily: list) -> None:
        now, m = self.clock(), self.mono()
        if self.link.root is not None and not self.link.alive():
            self.link.close()
        if self.link.root is None and self.link.open():
            self.link.cleanup_tmp()
            self.hello_at = self.status_at = None
        if self.link.root is None:
            self._judge(m)
            return
        if self.status_at is None or m - self.status_at >= STATUS_EVERY:
            self._read_status(m)
        if self.hello_at is None or m - self.hello_at >= HELLO_EVERY:
            self._read_hello(m)
        self._judge(m)
        self._stale_alert(m, notes)
        if self.state == "mismatch":
            return
        self._init_config()
        self._check_rest_expiry(now)
        self._refresh_login(m)  # 로그인·1순위가 바뀌면 같은 바퀴에 큐 설정을 쓴다
        self._sync_group(m)
        if self.config_dirty:
            self._sync_config()
        self._refresh_recording(m)
        self._refresh_live_hints(now)
        if self.busy_dirty or self.busy_at is None or m - self.busy_at >= BUSY_EVERY:
            self._write_busy()
        self._ingest(now, notes, daily)
        self._cmd_done()
        self._cmd_timeouts(m)
        self._cookie_watch(now, m)
        self._login_sync(now, m)
        self._follow_file(m)
        if self.shot_prune_at is None or m - self.shot_prune_at >= SHOT_PRUNE_EVERY:
            self.shot_prune_at = m
            self.shots.prune(self._keep_ids())
        if self.store is not None and (self.prune_at is None or m - self.prune_at >= PRUNE_EVERY):
            self.prune_at = m
            try:
                self.rows = self.store.prune(now)
            except sqlite3.Error:
                self.log_once.error("시청 저장소 정리 실패", key="store:prune")

    # ---- 받기 ----
    def _ingest(self, now: float, notes: list, daily: list) -> None:
        if self.store is None:
            return
        for lane, pattern, cap, limit in LANES:
            if lane in self.blocked and not self._unblock(lane):
                continue
            try:
                with self.link.sub(lane) as fd:
                    self._ingest_lane(fd, lane, pattern, cap, limit, now, notes, daily)
            except P.ProtocolError as e:
                self.log_once.warning(f"작업기 폴더를 건너뜀: {_code(e)}", key=f"lane:{_code(e)}")

    def _unblock(self, lane: str) -> bool:
        info = self.blocked[lane]
        try:
            with self.link.sub(lane) as fd:
                if any(QueueLink.entry_key(fd, n) is not None for n in info["names"]):
                    return False
        except P.ProtocolError:
            return False
        for name in info["names"]:
            self.ignored[lane].pop(name, None)
        del self.blocked[lane]
        return True

    def _ingest_lane(self, fd: int, lane: str, pattern, cap: int, limit: int, now: float, notes: list, daily: list) -> None:
        names, unmatched = QueueLink.list_lane(fd, pattern, cap)
        self.unmatched[lane] = unmatched
        for name in names:
            boot = pattern.fullmatch(name).group(1)
            key = QueueLink.entry_key(fd, name)
            if key is None or self.ignored[lane].get(name) == key:
                continue
            try:
                raw = P.read_bytes(fd, name, limit)
            except P.ProtocolError as e:
                self.ignored[lane][name] = key
                self.log_once.warning(f"작업기 파일을 읽지 못해 남겨 둠: {lane} {_code(e)}", key=f"{lane}:{_code(e)}")
                continue
            if raw is None:
                continue
            version = False
            if lane == "events":
                entries, bad, version = parse_lines(raw, boot)
            else:
                bad = 0
                try:
                    doc = P.parse_json(raw)
                    (P.check_balances if lane == "balances" else P.check_daily)(doc)
                    if doc["boot"] != boot:
                        raise P.Reject("range:boot")
                    entries = [doc]
                except P.ProtocolError as e:
                    if str(e) == "version":
                        entries, version = [], True
                    else:
                        self.dropped["bad"] += 1
                        QueueLink.remove(fd, name, self.ignore_list)
                        continue
            if version:
                # 지금 hello와 다른 boot이고 모두 낮은 판이면 규약 판 올림 전 작업기가 남긴 파일이다. 그 작업기는 다시
                # 오지 않으므로 갈래를 막지 않고 낮은 판 기록은 버린 수로 센 뒤 맞는 판 줄만 받고 파일을 지운다
                cur = (self.hello or {}).get("boot")
                old = older_records(raw, lane == "events") if cur and boot != cur else 0
                if old:
                    self.dropped["old"] += old
                    self.ignored[lane].pop(name, None)
                    self.log_once.warning(f"규약 판 올림 전 작업기 기록을 버림: {lane}", key=f"{lane}:old_version")
                    version = False
            if version:
                # 판 오류가 든 파일은 정상 줄도 받지 않고 파일째 보류하며, 이 갈래는 이 바퀴에서 멈춘다(뒤 파일을 받으면
                # 가드가 앞서 나가 판을 맞춘 뒤 이 파일의 줄을 버린다). 틀린 줄 수는 받을 때 한 번만 센다
                self.ignored[lane][name] = key
                info = self.blocked.setdefault(lane, {"code": "version", "lane": lane, "since": P.iso(now), "names": set()})
                info["names"].add(name)
                self.log_once.warning(f"작업기 기록 판이 맞지 않아 받지 않음: {lane}", key=f"{lane}:version")
                return
            self.dropped["bad"] += bad
            if entries:
                try:
                    res = self.store.ingest(lane, boot, entries, self.guard, now)
                except sqlite3.Error:
                    self.log_once.error("시청 저장소에 넣지 못해 파일을 남겨 둠", key="store:ingest")
                    self.guard = P.SeqGuard(self.store.meta("guard") if isinstance(self.store.meta("guard"), dict) else None)
                    return
                self.dropped["guard"] += res["guard"]
                self.dropped["dup"] += res["dup"]
                for row in res["rows"]:
                    if lane == "events":
                        note = self.alerts.from_event(row, bool((self.hello or {}).get("dev")))
                        if note is not None:
                            notes.append(note)
                    elif lane == "daily":
                        daily.append(row)
            QueueLink.remove(fd, name, self.ignore_list)

    def _send_daily(self, row: dict) -> None:
        doc = self.cfg_doc or C.default_doc()
        day = row["day"]
        if not doc["ext"].get("daily_notify", True) or day < A.yesterday(self.clock()):
            return
        text = self.daily_text(day, row.get("text") or "", row.get("names") or {}, limit=True)
        result = self.alerts.send("daily", text)
        self.log.info("시청 알림", extra={"event": "watch_notify", "kind": "daily", "result": result})
        if result in ("queued", "off") and self.store is not None:
            with self.lock:
                try:
                    self.store.set_notified(day)
                except sqlite3.Error:
                    pass

    def daily_text(self, day: str, text: str, names: dict, limit: bool = False, db: sqlite3.Connection | None = None) -> str:
        """요약 글(limit이면 자르기도). 잠금 밖에서 읽기 전용 연결로 만든다."""
        watched = S.watched_channels(db, day) if db is not None else self._watched(day)
        maps = [names if isinstance(names, dict) else {}, self._channel_names()]
        head = len(f"[{PROGRAM_NAME}] {A.TITLES['daily']}") + 1
        return A.daily_text(day, text, watched, maps, limit=A.DAILY_LIMIT - head if limit else None)

    def _watched(self, day: str) -> list[str]:
        if self.store is None:
            return []
        try:
            return S.watched_channels(self.store.ro(), day)
        except sqlite3.Error:
            return []

    def _channel_names(self) -> dict[str, str]:
        doc = self.channels_doc()
        out: dict[str, str] = {}
        for key in ("group", "follows"):
            for r in (doc or {}).get(key) or []:
                if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("name"), str) and r["name"]:
                    out.setdefault(r["id"], P.text(r["name"], 80))
        for x in (self.follow or {}).get("list") or []:
            if x.get("name"):
                out.setdefault(x["id"], x["name"])
        for c in self.group_rows:
            if c.get("name"):
                out[c["id"]] = c["name"]
        for c in (self.cfg_doc or {}).get("queue", {}).get("channels", []):
            if c.get("name"):
                out[c["id"]] = c["name"]
        return out

    def channels_doc(self) -> dict | None:
        """channels.json(5초 캐시). 잠금을 쥐지 않는다."""
        m = self.mono()
        if self.channels_cache is not None and m - self.channels_cache[0] < CHANNELS_CACHE:
            return self.channels_cache[1]
        try:
            doc = read_channels(self.queue_path)
        except (P.ProtocolError, OSError):
            doc = None
        self.channels_cache = (m, doc if isinstance(doc, dict) else None)
        return self.channels_cache[1]

    # ---- 명령 ----
    def send_cmd(self, name: str, kind: Any = None) -> dict:
        with self.lock:
            if name == "shot":  # 모든 채널·모든 창을 통틀어 30초에 한 번
                left = self.shot_left()
                if left > 0:
                    raise WatchError(429, f"화면 가져오기는 30초에 한 번입니다({left}초 뒤에 다시 누르십시오)",
                                     {"code": "cooldown", "left": left})
            out = self._send_cmd_locked(name, kind)
            if name == "shot" and out.get("id"):
                self.shot_mono = self.mono()
            return out

    def shot_left(self) -> int:
        if self.shot_mono is None:
            return 0
        return max(0, math.ceil(SHOT_COOLDOWN - (self.mono() - self.shot_mono)))

    def _send_cmd_locked(self, name: str, kind: Any = None) -> dict:
        if self.state == "no_root":
            raise WatchError(503, STATE_TEXT["no_root"])
        if self.state != "ok":
            raise WatchError(409, "작업기가 응답하지 않아 명령을 보낼 수 없습니다")
        if name == "test" and not (self.hello or {}).get("dev"):
            raise WatchError(400, "시험 명령은 개발판 작업기에서만 쓸 수 있습니다")
        if name == "view" and any(p["name"] == "view" for p in self.pending.values()):
            return {"id": None, "skipped": "pending"}
        if len(self.pending) >= CMD_PENDING_MAX:
            raise WatchError(429, "기다리는 명령이 너무 많습니다. 잠시 뒤 다시 보내 주세요")
        cid = secrets.token_hex(16)
        now = self.clock()
        doc = {"id": cid, "name": name, "args": {"kind": kind} if name == "test" else {}, "at": int(now)}
        try:
            self.link.write_cmd(cid, doc)
        except (OSError, P.ProtocolError) as e:
            self.log_once.warning("명령 파일을 쓰지 못했다", key=f"cmd:{_code(e)}")
            raise WatchError(409, "명령을 작업기 폴더에 쓰지 못했습니다") from None
        cur = (self.status_last or {}).get("current")
        self.pending[cid] = {"id": cid, "name": name, "at": now, "mono": self.mono(),
                             "ch": cur if isinstance(cur, str) and P.HEX32.fullmatch(cur) else None}
        self.log.info("명령을 보냈다", extra={"event": "watch_cmd", "kind": name})
        self._snapshot()
        return {"id": cid}

    def _cmd_done(self) -> None:
        try:
            with self.link.sub(P.CMD_DONE) as fd:
                names, _ = QueueLink.list_lane(fd, P.CMD_NAME, P.CMD_BATCH)
                for name in names:
                    cid = name[:-5]
                    key = QueueLink.entry_key(fd, name)
                    if key is None or self.ignored["cmd_done"].get(name) == key:
                        continue
                    try:
                        raw = P.read_bytes(fd, name, P.CMD_DONE_MAX)
                    except P.ProtocolError as e:
                        self.ignored["cmd_done"][name] = key
                        self.log_once.warning(f"명령 결과 파일을 읽지 못해 남겨 둠: {_code(e)}", key=f"cmd_done:{_code(e)}")
                        continue
                    if raw is None:
                        continue
                    try:
                        d = P.check_cmd_done(P.parse_json(raw), cid)
                    except P.ProtocolError:
                        self.dropped["bad"] += 1
                        QueueLink.remove(fd, name, self.ignore_list)
                        continue
                    self._record_result(cid, d)
                    QueueLink.remove(fd, name, self.ignore_list)
        except P.ProtocolError as e:
            self.log_once.warning(f"작업기 폴더를 건너뜀: {_code(e)}", key=f"lane:{_code(e)}")

    def _record_result(self, cid: str, d: dict) -> None:
        msg = P.text(d.get("msg", ""), 200)
        p = self.pending.pop(cid, None)
        late = next((r for r in self.recent if r["id"] == cid), None)
        if p is None and late is None:
            return  # 지난 프로세스가 보낸 명령 결과(지우기만 한다)
        entry = late or {"id": cid, "name": p["name"], "name_text": present.CMD_NAME_TEXT.get(p["name"], p["name"]),
                         "sent_at": P.iso(p["at"])}
        entry.update(code=d["code"], code_text=present.cmd_code_text(d["code"]), msg=msg, ok=d["ok"] is True)
        if late is None:
            self.recent.appendleft(entry)
        if p is not None:
            if p["name"] == "shot" and d["ok"] is True:
                self._keep_shot(p.get("ch"))
            elif p["name"] == "cookie_clear" and d["ok"] is not True:
                self._retry_cookie_clear(self.mono())
        self.log.info("명령 결과를 받았다", extra={"event": "watch_cmd", "kind": entry["name"], "result": d["code"]})

    def _keep_shot(self, sent_ch: str | None) -> None:
        """가져온 화면을 그 채널의 마지막 그림으로 둔다(보낼 때의 채널, 없으면 지금 채널)."""
        cur = (self.status_last or {}).get("current")
        ch = sent_ch or (cur if isinstance(cur, str) and P.HEX32.fullmatch(cur) else None)
        if ch is None:
            return
        try:
            body = read_shot(self.queue_path)
            if body is not None and self.shots.save(ch, body):
                self.summary_cache.pop(ch, None)
        except (OSError, P.ProtocolError) as e:
            self.log_once.warning("채널 그림을 보관하지 못했다", key=f"shot:{type(e).__name__}")

    def _cmd_timeouts(self, m: float) -> None:
        for cid, p in list(self.pending.items()):
            if m - p["mono"] > CMD_NO_ANSWER:
                del self.pending[cid]
                if p["name"] == "cookie_clear":
                    self._retry_cookie_clear(m)
                self.recent.appendleft({"id": cid, "name": p["name"], "name_text": present.CMD_NAME_TEXT.get(p["name"], p["name"]),
                                        "sent_at": P.iso(p["at"]), "code": "no_answer",
                                        "code_text": present.cmd_code_text("no_answer"), "msg": "", "ok": False})

    # ---- 녹화기 로그인 ----
    def _retry_cookie_clear(self, m: float) -> None:
        self.cleared_boot = None
        self.clear_retry_at = m + COOKIE_CLEAR_RETRY

    def _refresh_login(self, m: float, force: bool = False) -> None:
        if not force and self.login_at is not None and m - self.login_at < LOGIN_EVERY:
            return
        self.login_at = m
        try:
            key, saved = R.login_state(self.ctx.cfg)
        except Exception as e:  # noqa: BLE001
            self.log_once.warning("녹화기 로그인을 읽지 못했다", key=f"login:{type(e).__name__}")
            key, saved = None, None
        if key != self.login_key:
            was = self.login_key
            self.login_key, self.login_saved = key, saved
            self.config_dirty = True  # 로그인이 없으면 큐의 paused를 켠다
            self.log.info("녹화기 치지직 로그인이 " + ("없어졌다" if key is None else "바뀌었다" if was else "있다"),
                          extra={"event": "watch_cookie", "result": "recorder_none" if key is None else "recorder_changed"})

    def _worker_cookie(self) -> tuple[str | None, bool]:
        st = self.status_last or {}
        ck = st.get("cookie") if isinstance(st.get("cookie"), dict) else {}
        return (st.get("boot") if isinstance(st.get("boot"), str) else None), ck.get("present") is True

    def _login_sync(self, now: float, m: float) -> None:
        """녹화기 로그인을 작업기로 넘긴다(cookie.inbox 규약 그대로). 같은 열쇠는 다시 넘기지 않는다.
        작업기가 새로 떠서(boot가 다름) 쿠키가 없으면 다시 넘긴다. 로그인이 없으면 작업기 쿠키를 지운다."""
        if self.state != "ok" or self.link.root is None:
            return
        boot, present = self._worker_cookie()
        if self.login_key is None:
            if self.cookie_watching and self.link.cookie_present():  # 넘기던 옛 로그인은 작업기가 받기 전에 거둔다
                self.link.remove_cookie(self.ignore_list)
                self.cookie_watching, self.sent_key = False, None
                self.log.info("녹화기 로그인이 없어져 넘기던 쿠키를 거뒀다", extra={"event": "watch_cookie", "result": "withdrawn"})
            if (present and boot != self.cleared_boot and m >= self.clear_retry_at
                    and not any(p["name"] == "cookie_clear" for p in self.pending.values())):
                self.clear_retry_at = m + COOKIE_CLEAR_RETRY
                try:
                    self._send_cmd_locked("cookie_clear", None)
                    self.cleared_boot = boot
                except WatchError:
                    pass
            return
        if self.cookie_watching or self.link.cookie_present():
            return
        if self.login_key == self.sent_key and (present or boot == self.sent_boot):
            return
        self._send_login(now, boot)

    def _send_login(self, now: float, boot: str | None) -> None:
        failure = None
        key = self.login_key
        text = None
        try:
            text = R.cookie_text(self.ctx.cfg)
            self.link.write_cookie({"at": int(now), "text": text})
        except P.ProtocolError:
            failure = "too_large"
        except UnicodeError:  # 예외 객체에 원문이 들어 있으므로 묶지 않는다
            failure = "unreadable"
        except OSError as e:
            failure = f"write:{type(e).__name__}"
        except Exception as e:  # noqa: BLE001 - 자격 읽기 오류(문구는 버린다)
            failure = f"read:{type(e).__name__}"
        finally:
            text = None
        if failure:
            self.log_once.warning("녹화기 로그인을 작업기로 넘기지 못했다", key=f"cookie:{failure}")
            self.sent_key, self.sent_boot = key, boot  # 같은 열쇠로 매초 다시 하지 않는다(열쇠·boot가 바뀌면 다시)
            self.cookie_result = None
            self.cookie_note = "녹화기 로그인을 넘기지 못했습니다"
            return
        self.cleared_boot = None
        self.clear_retry_at = float("-inf")
        self.cookie_written_at, self.cookie_watching = now, True
        self.cookie_taken_mono, self.cookie_result, self.cookie_note, self.cookie_base = None, None, None, None
        self.sent_key, self.sent_boot = key, boot
        if self.store is not None:
            try:
                self.store.set_meta(cookie_written_at=now, cookie_key=key)
            except sqlite3.Error:
                pass
        self.log.info("녹화기 로그인을 작업기로 넘겼다", extra={"event": "watch_cookie", "result": "written"})

    # ---- 1순위: 녹화 채널 ----
    def note_channels_changed(self) -> None:
        """채널 추가·수정·삭제 사건(루프 스레드에서 온다)."""
        self.group_dirty = True

    def _exclude(self) -> set[str]:
        return set(((self.cfg_doc or {}).get("ext") or {}).get("exclude_ids") or [])

    def _sync_group(self, m: float, force: bool = False) -> None:
        if not (force or self.group_dirty or self.group_at is None or m - self.group_at >= GROUP_EVERY):
            return
        self.group_at, self.group_dirty = m, False
        store = getattr(self.ctx, "store", None)
        if store is None:
            return
        try:
            channels = store.list_channels()
        except Exception as e:  # noqa: BLE001
            self.log_once.warning("녹화 채널을 읽지 못했다", key=f"group:{type(e).__name__}")
            return
        used, rows, eligible = R.group(channels, self._exclude())
        self.group_rows, self.group_eligible = rows, eligible
        if self.cfg_doc is None or self.config_broken:
            return
        if used != self.cfg_doc["queue"]["channels"]:
            self.cfg_doc = {**self.cfg_doc, "rev": self.cfg_doc["rev"] + 1, "queue": {**self.cfg_doc["queue"], "channels": used}}
            self.config.save(self.cfg_doc)
            self.config_dirty = True
            self.summary_cache.clear()
            self.log.info(f"녹화 채널로 1순위를 다시 만들었다({len(used)}개)", extra={"event": "watch_config", "result": "group"})
            self._follow_file(m, force=True)  # 2순위 씨앗에서 1순위 채널을 빼므로 함께 바꾼다

    def set_collect(self, cid: Any, on: Any) -> dict:
        """채널 하나의 통나무 모으기(exclude_ids에서 빼고 넣기). 채널 수정 창과 설정 > 시청이 부른다."""
        if not isinstance(cid, str) or not P.HEX32.fullmatch(cid) or not P.is_flag(on):
            raise WatchError(400, "채널 ID와 켬·끔 값을 보내 주세요")
        with self.lock:
            base = self.cfg_doc or C.default_doc()
            ex = set(base["ext"].get("exclude_ids") or [])
            (ex.discard if on else ex.add)(cid)
            if len(ex) > P.EXCLUDE_MAX:
                raise WatchError(400, f"통나무 모으기에서 뺀 채널은 {P.EXCLUDE_MAX}개까지입니다")
            return self._set_config_locked({}, {"exclude_ids": sorted(ex)}) | {"id": cid, "collect": bool(on)}

    # ---- 팔로잉 씨앗 ----
    def _follow_due(self) -> tuple[bool, str | None]:
        with self.lock:
            key = self.login_key
            if key is None or self.state == "mismatch":
                return False, None
            now = self.clock()
            if self.follow_try_key is None and self.follow is not None and self.follow.get("key") == key \
                    and self.follow.get("at_epoch") is not None and now - self.follow["at_epoch"] < FOLLOW_EVERY:
                self.follow_try_key, self.follow_try_at = key, self.follow["at_epoch"]  # 다시 떠도 한 시간을 지킨다
            if key != self.follow_try_key or self.follow_try_at is None or now - self.follow_try_at >= FOLLOW_EVERY:
                self.follow_try_key, self.follow_try_at = key, now
                return True, key
            return False, None

    async def follow_once(self) -> str | None:
        """받을 때가 됐으면 한 번 받는다. 결과 코드(받지 않았으면 None)."""
        due, key = await self.call(self._follow_due)
        if not due:
            return None
        values = await self.call(R.cookie_values, self.ctx.cfg)
        try:
            gate = self.ctx.request_gate(R.PLATFORM) if hasattr(self.ctx, "request_gate") else None
        except Exception:  # noqa: BLE001
            gate = None
        try:
            lst, code = await self.follow_fetch(self.ctx.cfg, values, gate)
        finally:
            values = None
        await self.call(self._follow_store, key, lst, code)
        return code

    def _follow_store(self, key: str, lst: list[dict] | None, code: str) -> None:
        with self.lock:
            self.follow_result = P.text(code, 40)
            if lst is None:
                self.log.warning(f"팔로잉을 받지 못했다({self.follow_result}). 한 시간 뒤 다시 받는다",
                                 extra={"event": "watch_follow", "result": self.follow_result})
                self._snapshot()
                return
            now = self.clock()
            self.follow = {"at": P.iso(now), "at_epoch": now, "key": key, "list": lst}
            try:
                self.follow_cache.save(self.follow)
            except OSError as e:
                self.log_once.warning("받은 팔로잉을 보관하지 못했다", key=f"follow_cache:{type(e).__name__}")
            self.follow_written = None
            self._follow_file(self.mono(), force=True)
            self.summary_cache.clear()
            self.log.info(f"팔로잉 {len(lst)}개를 받았다", extra={"event": "watch_follow", "result": "ok"})
            self._snapshot()

    async def _follow_run(self) -> None:
        if self.interval >= 3600:
            return  # 시험 모드(1초 루프를 멈춘 경우): 시험이 follow_once()를 직접 부른다
        while True:
            try:
                await self.follow_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.log_once.error("팔로잉 받기 오류", key=f"follow:{type(e).__name__}")
            await asyncio.sleep(FOLLOW_TICK)

    def _group_ids(self) -> set[str]:
        """수집 그룹(1순위로 큐에 넣는 녹화 채널)."""
        return {c["id"] for c in ((self.cfg_doc or {}).get("queue") or {}).get("channels", [])}

    def _follow_seed(self) -> list[dict] | None:
        """작업기에 넘기는 2순위 팔로우 목록: 1순위 채널은 뺀다(같은 채널을 두 줄로 보이지 않게)."""
        lst = (self.follow or {}).get("list")
        if lst is None:
            return None
        group = self._group_ids()
        return [x for x in lst if x["id"] not in group]

    def _follow_body(self) -> bytes:
        f = self.follow or {}
        return P.fit_followings(f.get("at"), self._follow_seed(), sorted(self._exclude()))

    def _follow_file(self, m: float, force: bool = False) -> None:
        """followings.json을 쓴다(받은 목록·뺀 채널이 바뀔 때, 지워졌을 때). 같은 본문이면 다시 쓰지 않는다."""
        if self.link.root is None or self.state in ("mismatch", "no_root"):
            return
        if not force and self.follow_written is not None and self.follow_file_at is not None \
                and m - self.follow_file_at < FOLLOW_FILE_EVERY:
            return
        self.follow_file_at = m
        body = self._follow_body()
        if body == self.follow_written and self.link.followings_bytes() == body:
            return
        try:
            self.link.write_followings(body)
        except (OSError, P.ProtocolError) as e:
            self.log_once.warning("followings.json을 쓰지 못했다", key=f"follow_file:{type(e).__name__}")
            return
        self.follow_written = body

    def _keep_ids(self) -> set[str]:
        keep = {c["id"] for c in ((self.cfg_doc or {}).get("queue") or {}).get("channels", [])}
        keep |= {x["id"] for x in ((self.follow or {}).get("list") or [])}
        return keep

    def _cookie_watch(self, now: float, m: float) -> None:
        if self.cookie_written_at is None or (
            not self.cookie_watching and (self.cookie_taken_mono is None or self.cookie_result is not None)
        ):
            return
        if self.cookie_watching and self.link.cookie_present():
            if now - self.cookie_written_at > COOKIE_NOT_TAKEN:
                self.link.remove_cookie(self.ignore_list)
                self.cookie_result, self.cookie_watching = "not_taken", False
                # 같은 작업기(boot)에는 다시 넘기지 않는다. 작업기가 새로 뜨거나 로그인이 바뀌면 다시 넘긴다
                self.log.info("작업기가 받지 않은 쿠키를 지웠다", extra={"event": "watch_cookie", "result": "not_taken"})
            return
        boot, _ = self._worker_cookie()
        if self.login_key != self.sent_key or (self.sent_boot is not None and boot is not None and boot != self.sent_boot):
            self.cookie_watching, self.cookie_taken_mono = False, None
            return
        if self.cookie_taken_mono is None:
            # 작업기는 받은 뒤 처음 쓰는 status부터 결과를 싣는다(받기와 status 쓰기가 한 루프에서 차례로 돈다). 받힌 것을 본
            # 바로 이때 status를 다시 읽어 기준으로 삼고, 그 뒤에 새로 쓴 status(boot·seq가 다름)의 결과만 받는다.
            # 기준 status는 받기 전 것일 수 있다(앞 제출의 결과가 같은 초에 있으면 그것을 이번 결과로 받게 된다)
            self.cookie_taken_mono = m
            self._read_status(m)
            self.cookie_base = self._status_key()
            return
        key = self._status_key()
        if key is not None and key != self.cookie_base:
            cookie = (self.status_last or {}).get("cookie")
            inbox = cookie.get("inbox") if isinstance(cookie, dict) and isinstance(cookie.get("inbox"), dict) else {}
            at = _epoch(inbox.get("at"))
            result = inbox.get("result")
            if at is not None and at >= math.floor(self.cookie_written_at) and isinstance(result, str) and result:
                self.cookie_result, self.cookie_watching, self.cookie_note = P.text(result, 24), False, None
                self.log.info("작업기가 쿠키를 받았다", extra={"event": "watch_cookie", "result": self.cookie_result})
                return
        if m - self.cookie_taken_mono > COOKIE_RESULT_WAIT:
            self.cookie_watching = False
            self.cookie_note = "작업기가 결과를 알리지 않았습니다"

    def _status_key(self) -> tuple | None:
        st = self.status_last
        return None if not st else (st.get("boot"), st.get("seq"))

    # ---- 화면 값(스냅숏) ----
    def _rest_view(self, now: float) -> dict | None:
        if not self._hold_active(now):
            return None
        st = present.status_view(self.status_last) or {}
        uh = (st.get("busy") or {}).get("user_hold")
        return {"until": self.hold_until, "until_text": f"{present.hhmm(self.hold_until)}까지"
                f"({max(0, math.ceil((self.hold_until - now) / 60))}분 남음)",
                "source": self.hold_source, "released": uh.get("released") if uh else None,
                "worker_label": st.get("hold_reason"), "hold_error_text": self._hold_error_text()}

    def _hold_error_text(self) -> str:
        m = self.mono()
        busy = (self.status_last or {}).get("busy")
        busy = busy if isinstance(busy, dict) else {}
        uh = busy.get("user_hold") if isinstance(busy.get("user_hold"), dict) else None
        seen = busy.get("seen_seq")
        cond = (self._hold_active(self.clock()) and self.hold_seq is not None and type(seen) is int and seen >= self.hold_seq
                and (uh is None or uh.get("until_epoch") != self.hold_until))
        if not cond:
            self.hold_err_since = None
            return ""
        if self.hold_err_since is None:
            self.hold_err_since = m
        if m - self.hold_err_since <= HOLD_ERROR_SHOW:
            return ""
        code = busy.get("hold_error")
        return f"작업기가 쉬기 값을 받지 않았습니다({present.hold_error_text(code) or '사유 모름'})"

    def _link_text(self) -> str:
        if self.state == "starting" and self.checking:
            return STATE_TEXT["checking"]
        if self.state == "bad":
            return f"작업기 파일이 올바르지 않습니다({self.code or '모름'})"
        if self.state == "stale":
            age = self.hb.age()
            if age == float("inf") and self.first_mono is not None:
                age = self.mono() - self.first_mono
            return f"작업기가 응답하지 않습니다({int(age) if age != float('inf') else 0}초째)"
        if self.state == "ok":
            phase = (self.status_last or {}).get("phase")
            return present.PHASE_TEXT.get(phase, "동작 중")
        return STATE_TEXT.get(self.state, self.state)

    def _version_warning(self) -> str:
        worker = (self.hello or {}).get("worker")
        if isinstance(worker, str) and worker != __version__:
            return f"작업기 판({P.text(worker, 32)})이 녹화기 판({__version__})과 다릅니다"
        return ""

    def _banners(self, sv: dict | None, warning: str, rest: dict | None) -> list[str]:
        out = []
        if self.state in ("stale", "mismatch", "no_root", "bad"):
            out.append(self._link_text())
        if self.store_broken:
            out.append("시청 저장소를 열 수 없습니다")
        if self.config_broken:
            out.append("설정 파일을 읽지 못했습니다. 설정 > 시청에서 다시 저장하면 새로 만듭니다")
        if self.login_key is None and self.state not in ("mismatch", "no_root"):
            out.append(NO_LOGIN_TEXT)
        if sv:
            if sv["login_block"]:
                out.append("치지직 로그인 갱신이 필요합니다. 녹화기와 같은 로그인이라 성인 방송 녹화에도 영향이 있습니다. "
                           "쿠키 탭에서 치지직 쿠키를 새로 넣어 주십시오")
            if sv["hour"]["selector_broken"]:
                out.append("1시간 보상 버튼을 찾지 못했습니다")
            if sv["sandbox"]["active"] is False:  # None은 Chrome을 아직 띄우지 않은 것
                out.append("작업기 샌드박스가 켜져 있지 않습니다")
            reason = sv["export"]["paused_reason"]
            if reason == "backlog":
                out.append(f"작업기 기록이 밀려 있습니다(파일 {sv['export']['backlog_files'] or 0}개). 비우는 중입니다")
            elif reason:
                out.append(f"작업기 기록 내보내기가 멈췄습니다({reason})")
        for lane in self.blocked:
            out.append(f"작업기 기록 판이 맞지 않아 받지 못하고 있습니다({LANE_TEXT.get(lane, lane)})")
        if warning:
            out.append(warning)
        if rest and rest.get("hold_error_text"):
            out.append(rest["hold_error_text"])
        return out

    def _snapshot(self) -> None:
        now = self.clock()
        sv = present.status_view(self.status_last)
        rest = self._rest_view(now)
        warning = self._version_warning()
        cookie = (sv or {}).get("cookie") or {"present": False, "names": [], "saved_at": None, "expires": None}
        result = self.cookie_result
        inbox = {"pending": self.cookie_watching, "written_at": P.iso(self.cookie_written_at) if self.cookie_written_at else None,
                 "result": result, "result_text": present.cookie_result_text(result) if result else (self.cookie_note or "")}
        pending = [{"id": p["id"], "name": p["name"], "name_text": present.CMD_NAME_TEXT.get(p["name"], p["name"]),
                    "sent_at": P.iso(p["at"])} for p in self.pending.values()]
        hello = present.hello_view(self.hello)
        notify = self.alerts.public()
        self.snap = {
            "link": {"state": self.state, "text": self._link_text(), "code": self.code, "since": P.iso(self.since),
                     "worker_version_warning": warning, "checking": self.checking},
            "worker": hello,
            "dev": bool(hello and hello["dev"]),
            "status": sv,
            "rest": rest,
            "cookie": {"present": cookie.get("present", False), "names": cookie.get("names", []),
                       "saved_at": cookie.get("saved_at"), "expires": cookie.get("expires"), "inbox": inbox},
            "commands": {"pending": pending, "recent": [dict(r) for r in self.recent]},
            "notify": notify,
            "alerts": self._banners(sv, warning, rest),
            "recording_n": len(self.recording),
            "config": {"rev": self.cfg_doc["rev"] if self.cfg_doc else None, "applied_rev": self._status_rev(),
                       "broken": self.config_broken},
            "login": self._login_view(cookie, inbox),
            "group": {"n": len(((self.cfg_doc or {}).get("queue") or {}).get("channels", [])),
                      "eligible": self.group_eligible, "max": P.MAX_CHANNELS},
            "follow": self._follow_view(),
            "shot_left": self.shot_left(),
        }
        self.snap["diag"] = self._diag(now)

    def _login_view(self, cookie: dict, inbox: dict) -> dict:
        """녹화기 로그인 사용 상태(값 없음): 있음·저장 시각·작업기에 넘긴 결과·작업기 쿠키 있음."""
        result = inbox.get("result")
        sent = self.sent_key is not None and self.sent_key == self.login_key
        return {"source": "recorder", "present": self.login_key is not None,
                "saved_at": P.iso(self.login_saved) if self.login_saved else None,
                "sent": sent, "pending": bool(inbox.get("pending")), "result": result,
                "result_text": inbox.get("result_text") or "", "worker_present": bool(cookie.get("present")),
                "text": NO_LOGIN_TEXT if self.login_key is None else
                ("녹화기 치지직 로그인 사용 중" + ("" if sent and cookie.get("present") else "(작업기에 넘기는 중)"))}

    def _follow_view(self) -> dict:
        f = self.follow or {}
        st = (self.status_last or {}).get("followings")
        st = st if isinstance(st, dict) else {}
        seed = self._follow_seed()
        return {"at": f.get("at"), "n": len(seed) if seed is not None else None,
                "result": self.follow_result, "worker_seen_at": P.text(st.get("seen_at"), 32) or None,
                "worker_error": P.text(st.get("error"), 40) or None}

    def _diag(self, now: float) -> dict:
        h = self.hello or {}
        st = self.status_last or {}
        busy = st.get("busy") if isinstance(st.get("busy"), dict) else {}
        uh = busy.get("user_hold") if isinstance(busy.get("user_hold"), dict) else None
        sv = present.status_view(st) or {}
        cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
        cookie = sv.get("cookie") or {}
        return {
            "link": {"state": self.state, "code": self.code, "since": P.iso(self.since), "last_codes": list(self.last_codes)},
            "hello": None if not h else {"worker": P.text(h.get("worker"), 32), "core": P.text(h.get("core"), 32),
                                         "core_sha256": h.get("core_sha256") if isinstance(h.get("core_sha256"), str) else None,
                                         "chrome": P.text(h.get("chrome"), 64) if h.get("chrome") else None,
                                         "dev": h.get("dev") is True, "started_at": P.text(h.get("started_at"), 32),
                                         "account": P.text(h.get("account"), 32)},
            "status": None if not st else {
                "boot": P.text(st.get("boot"), 16), "seq": P.integer(st.get("seq"), 0, 10**12), "at": P.text(st.get("at"), 32),
                "phase": P.text(st.get("phase"), 20), "state": sv.get("state"),
                "config": {"rev": P.integer(cfg.get("rev"), 1, 10**12), "source": P.text(cfg.get("source"), 16) or None,
                           "applied_at": P.text(cfg.get("applied_at"), 32) or None, "error": P.text(cfg.get("error"), 60) or None},
                "busy": {"seen_seq": P.integer(busy.get("seen_seq"), 0, 10**12), "ext_alive": busy.get("ext_alive") is True,
                         "recording_n": len(busy.get("recording") or []) if isinstance(busy.get("recording"), list) else 0,
                         "policy": P.text(busy.get("policy"), 16), "policy_unknown": busy.get("policy_unknown") is True,
                         "user_hold": None if uh is None else {"until": P.integer(uh.get("until_epoch"), 0, 10**11),
                                                               "source": P.text(uh.get("source"), 16),
                                                               "active": uh.get("active") is True,
                                                               "released": uh.get("released") if P.is_flag(uh.get("released")) else None},
                         "hold_error": P.text(busy.get("hold_error"), 16) or None},
                "cookie": {"present": cookie.get("present", False), "names": cookie.get("names", []),
                           "saved_at": cookie.get("saved_at"), "expires": cookie.get("expires"),
                           "inbox": (cookie.get("inbox") or {})},
                "export": sv.get("export"), "errors": sv.get("errors"),
                "cmd_done_dropped": P.integer(st.get("cmd_done_dropped"), 0, 10**9), "sandbox": sv.get("sandbox"),
                "memory_mb": sv.get("memory_mb"), "login_block": sv.get("login_block")},
            "ext": {"state": self.state, "queue": "/watchq" if self.queue_path == "/watchq" else "(설정됨)",
                    "busy_seq": self.busy_seq,
                    "rest": {"until": self.hold_until, "source": self.hold_source, "set_at": self.hold_set_at},
                    "config_rev": self.cfg_doc["rev"] if self.cfg_doc else None, "config_broken": self.config_broken,
                    "store_broken": self.store_broken, "cookie_written_at": P.iso(self.cookie_written_at) if self.cookie_written_at else None,
                    "pending_cmds": len(self.pending), "notify_counts": self.alerts.public(), "dropped": dict(self.dropped),
                    "ingest_blocked": [{"code": v["code"], "lane": v["lane"], "since": v["since"]} for v in self.blocked.values()],
                    "ignored_names": {k: len(v) for k, v in self.ignored.items()}, "unmatched_names": dict(self.unmatched),
                    "rows": dict(self.rows), "guard_boots": len(self.guard.last),
                    "login": {"present": self.login_key is not None, "sent": self.sent_key is not None
                              and self.sent_key == self.login_key, "cleared_boot": self.cleared_boot is not None},
                    "group": {"n": len(((self.cfg_doc or {}).get("queue") or {}).get("channels", [])),
                              "eligible": self.group_eligible, "exclude_n": len(self._exclude())},
                    "follow": self._follow_view()},
        }

    # ---- 조회(잠금 없이) ----
    def state_view(self) -> dict:
        snap = dict(self.snap)
        snap.pop("diag", None)
        return snap

    def shot(self) -> bytes | None:
        try:
            return read_shot(self.queue_path)
        except (P.ProtocolError, OSError):
            return None

    def channel_shot(self, cid: str) -> tuple[bytes, float] | None:
        return self.shots.read(cid)

    def card_info(self, cid: Any) -> dict | None:
        """채널 화면 카드에 붙일 작은 표시(중심부 channel_info 접점). 스냅숏과 메모리 값만 읽는다(잠금 없음)."""
        if not isinstance(cid, str) or not P.HEX32.fullmatch(cid):
            return None
        sv = self.snap.get("status") or {}
        watching = self.snap.get("link", {}).get("state") == "ok" and sv.get("current") == cid and sv.get("watching") is True
        out: dict[str, Any] = {"collect": cid not in self._exclude()}
        if watching:
            out["badge"] = "통나무 모으는 중"
        return out

    def channel_summary(self, cid: str) -> dict:
        """펼친 창이 쓰는 채널 요약(값만, 문구는 present가 만든다). 2초 캐시."""
        m = self.mono()
        hit = self.summary_cache.get(cid)
        if hit is not None and m - hit[0] < SUMMARY_CACHE:
            return {**hit[1], "shot_left": self.shot_left()}
        today = None
        times = None
        day = datetime.fromtimestamp(self.clock(), P.KST).strftime("%Y-%m-%d")
        anchor = present.hour_anchor(self.status_last)
        if self.store is not None:
            try:
                today = S.channel_today(self.store.ro(), cid, day)
                if anchor is not None:
                    times = S.watch_times(self.store.ro(), cid, P.iso(anchor))
            except sqlite3.Error:
                today = None
        snap = self.snap
        out = present.channel_summary(
            cid, now=self.clock(), status=self.status_last, link=snap.get("link", {}).get("state"),
            group=self.group_rows, follow=(self.follow or {}).get("list"), exclude=self._exclude(),
            include_followings=bool(((self.cfg_doc or {}).get("queue") or {}).get("include_followings")),
            recording=set(self.recording), login=self.login_key is not None, rest=snap.get("rest") is not None,
            paused=bool(((self.cfg_doc or {}).get("queue") or {}).get("paused")), today=today,
            shot_at=self.shots.mtime(cid), names=self._channel_names(), slot_times=times)
        if len(self.summary_cache) > 256:
            self.summary_cache.clear()
        self.summary_cache[cid] = (m, out)
        return {**out, "shot_left": self.shot_left()}
