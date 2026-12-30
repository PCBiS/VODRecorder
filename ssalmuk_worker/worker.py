"""시청 작업기 본체. 한 이벤트 루프에서 1초 tick으로 제어 파일을 읽고 상태·사건을 낸다.

수명: 기동(폴더·잠금·시작 정리·store·hello) → 설정 대기 → Watcher 시작 → tick → 종료(Chrome 닫기 → 자식 종료).
설정은 확장이 쓰는 /watchq/config.json이 정본이다. 시청 핵심 config.json은 다리가 쓰고 Watcher는 쓰지 않는다
(config_writable=False). 고정·멈춤도 이 경로로만 들어온다. 쉬기(user_hold)는 busy.json으로 받아 외부 hold로 건다.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import secrets
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import chzzk_log_ssalmuk
from chzzk_log_ssalmuk import browser, cookies
from chzzk_log_ssalmuk.store import Store
from chzzk_log_ssalmuk.watcher import FOLLOW_MAX, Watcher, kill_chrome

from . import __version__, bridge
from . import protocol as P
from .export import Exporter, read_private, write_private

log = logging.getLogger("ssalmuk_worker")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
EXT_STALE_SEC = 30
STOP_CMD_WAIT = 5
STOP_WATCHER = 70
STOP_RELEASE = 10
STOP_EXPORT = 5
RELEASE_WAIT = 360
RELEASE_POLL = 0.5
# 시청 핵심 cycle이 바깥 hold를 보고 Chrome을 닫은 뒤 남기는 상태 문구(core watcher.py 0.6.1 cycle의 external_hold 갈래)
HOLD_DETAIL = "바깥 요청으로 멈춤: "
USER_PAUSED_DETAIL = "사용자가 멈춤"
# 시작 정리: 작업기가 쓰는 이름만(확장 쪽 임시 이름은 건드리지 않는다)
ROOT_TMP = re.compile(r"\.(hello\.json|status\.json|channels\.json|shot\.png)\.[0-9a-f]{16}\.tmp\Z")
SUB_TMP = re.compile(r"\..+\.[0-9a-f]{16}\.tmp\Z")
PART = re.compile(r"\.[0-9a-f]{16}-\d{10}\.part\Z")
COOKIE_TMP = re.compile(r"\.cookie\.inbox\..+\.tmp\Z")


class WorkerExit(Exception):
    """기동 거부. code: 2 설정 오류, 3 잠금 실패."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


# 시청 핵심 소스의 안내는 단독 실행 기준(파일 이름·UID·끄는 방법)이라 이 작업기에 맞는 것으로 바꾼다
SANDBOX_HINT = ("Chrome 샌드박스를 켤 수 없습니다. 작업기 컨테이너 설정을 확인하세요. Docker는 seccomp/chrome-docker.json "
                "프로필을 주어야 하고, Podman은 seccomp를 지정하지 않고 cap_drop에서 SYS_CHROOT 하나만 남겨야 합니다. "
                "호스트가 비특권 user namespace를 막아도 켤 수 없습니다")


def set_sandbox_hint() -> None:
    browser.SANDBOX_HINT = SANDBOX_HINT
    browser.SandboxError.__init__.__defaults__ = (SANDBOX_HINT,)


def prepare_runtime_dirs(tmp: Path = Path("/tmp")) -> None:
    """HOME(/tmp/home)·XDG(/tmp/xdg)·pulse 소켓 폴더(/tmp/pulse)를 만든다. 읽기 전용 루트의 tmpfs는 빈 채로 시작한다."""
    for name in ("home", "xdg", "pulse"):
        p = tmp / name
        p.mkdir(mode=0o700, exist_ok=True)
        if p.stat().st_uid == os.getuid():
            os.chmod(p, 0o700)


def scrub_channel_env() -> bool:
    """옛 환경변수 CHZZK_CHANNEL을 이 프로세스 환경에서 뺀다. 시청 핵심 Config.load(strict=True)는 config.json이 없거나
    빈 객체면 이 변수를 첫 채널로 읽는다(Watcher.__init__·read_config가 순환마다 부른다). 작업기의 채널은 규약
    config.json으로만 정한다. 있던 경우 True(값은 쓰지 않는다)."""
    return os.environ.pop("CHZZK_CHANNEL", None) is not None


def _now_iso(t: float) -> str:
    return datetime.fromtimestamp(t, P.KST).isoformat(timespec="seconds")


class Worker:
    def __init__(self, queue: Path, data: Path, *, dev: bool = False, mode: str = "headless",
                 core_sha256: str | None = None, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic, watcher_factory: Callable[..., Any] | None = None,
                 procs: Any = None, chrome_version: Callable[[], str | None] | None = browser.chrome_version) -> None:
        self.queue, self.data = Path(queue), Path(data)
        self.state_dir = self.data / "state"
        self.dev, self.mode = dev, mode
        self.core_sha256 = core_sha256 if core_sha256 and P.HEX64.fullmatch(core_sha256) else None
        self.clock, self.mono = clock, mono
        self.watcher_factory = watcher_factory or Watcher
        self.procs = procs
        self.chrome_version_fn = chrome_version
        self.chrome: str | None = None
        self.boot = secrets.token_hex(8)
        self.started_at = _now_iso(clock())
        self.phase = "waiting_config"
        self.status_seq = 0
        self.root_fd: int | None = None
        self.dirs: dict[str, int] = {}
        self.dir_errors: set[str] = set()
        self.lock_fds: list[int] = []
        self.store: Any = None
        self.exporter: Exporter | None = None
        self.notifier: bridge.QueueNotifier | None = None
        self.watcher: Any = None
        self.applied: dict | None = None
        self.applied_cfg: Any = None
        self.cfg_source: str | None = None
        self.cfg_applied_at: str | None = None
        self.cfg_error: str | None = None
        self.cfg_sig: tuple | None = None
        self.cfg_seen = False
        self.busy_hb = P.Heartbeat(mono)
        self.busy: dict = {"seen_seq": None, "recording": [], "policy": "watch", "policy_unknown": False}
        self.live_hints: dict[str, dict[str, Any]] = {}
        self.hold: dict | None = None
        self.hold_error: str | None = None
        self.hold_logged: set[str] = set()
        self.hold_task: asyncio.Task | None = None
        self.expired_until: int | None = None
        self.ignore = P.IgnoreList()
        self.not_regular = False
        self.cookie_inbox: dict = {"at": None, "result": None}
        self.cmd_task: asyncio.Task | None = None
        self.cmd_running: tuple[str, str] | None = None
        self.cmd_done_dropped = 0
        self.cmd_done_full = False
        self.stopping = False
        self.stop_event: asyncio.Event | None = None
        self.exit_code = 0
        self.last_run: dict[str, float] = {}
        self.daily_prev: datetime | None = None
        self.channels_key: bytes | None = None
        self.hello_key: tuple | None = None
        # 팔로잉 씨앗(규약 판 2): 녹화기 확장이 쓰는 followings.json
        self.follow_seed: bridge.FollowSeed | None = None
        self.follow_sig: tuple | None = None
        self.follow_info: dict = {"seen_at": None, "at": None, "n": None, "exclude_n": 0, "error": None}

    # ---- 기동 ----
    def open(self) -> None:
        os.umask(0o077)
        scrub_channel_env()
        for sub in ("secrets", "state", "logs"):
            (self.data / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.data / "secrets", 0o700)
        try:
            self.root_fd = P.open_root(self.queue)
        except P.ProtocolError as e:
            raise WorkerExit(2, str(e)) from None
        for d in P.WORKER_DIRS:
            try:
                self.dirs[d] = P.ensure_dir(self.root_fd, d)
            except (P.ProtocolError, OSError):
                self.dir_errors.add(f"dir_not_safe:{d}")
                log.error(f"큐 하위 폴더가 안전하지 않아 그 갈래를 멈춤: {d}", extra={"event": "dir_not_safe"})
        self._lock()
        self._startup_cleanup()
        # 자식 프로세스(pulseaudio·Xvfb)를 Watcher보다 먼저 띄운다. 보관한 설정이 있으면 아래에서
        # Watcher가 바로 시작되므로 open() 안에서 띄운다
        if self.procs is not None:
            self.procs.start()
        try:
            self._open_rest()
        except BaseException:
            if self.procs is not None:
                self.procs.stop()
            raise

    def _open_rest(self) -> None:
        self.store = Store(self.data / "app.db")
        if all(d in self.dirs for d in (P.EVENTS, P.BALANCES, P.DAILY)):
            self.exporter = Exporter(self.store, self.data, self.dirs, self.boot, dev=self.dev, mono=self.mono)
        self.notifier = bridge.QueueNotifier(self.store, lambda: self.applied,
                                             lambda: getattr(self.watcher, "cur", None), dev=self.dev, clock=self.clock)
        self._load_cached_hold()
        self.write_hello()
        self.read_busy()
        self.check_config()
        if self.applied is None:
            self._use_cached_config()

    def _lock(self) -> None:
        for dir_fd, where in ((None, self.data), (self.root_fd, self.queue)):
            path = P.LOCK if dir_fd is not None else str(self.data / P.LOCK)
            try:
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600,
                             **({"dir_fd": dir_fd} if dir_fd is not None else {}))
            except OSError:
                raise WorkerExit(3, f"lock_open:{where}") from None
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                os.close(fd)
                raise WorkerExit(3, f"lock_not_regular:{where}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise WorkerExit(3, f"lock_busy:{where}") from None
            self.lock_fds.append(fd)

    def _unlink_matching(self, dir_fd: int, pattern: re.Pattern, older: float | None = None) -> int:
        n = 0
        now = self.clock()
        for name in os.listdir(dir_fd):
            if not pattern.fullmatch(name):
                continue
            st = P.lstat(dir_fd, name)
            if st is None or stat.S_ISDIR(st.st_mode):
                continue
            if older is not None and now - st.st_mtime < older:
                continue
            try:
                os.unlink(name, dir_fd=dir_fd)
                n += 1
            except FileNotFoundError:
                pass
        return n

    def _startup_cleanup(self) -> None:
        self._unlink_matching(self.root_fd, ROOT_TMP)
        for d in (P.BALANCES, P.DAILY, P.CMD_DONE):
            if d in self.dirs:
                self._unlink_matching(self.dirs[d], SUB_TMP)
        if P.EVENTS in self.dirs:
            self._unlink_matching(self.dirs[P.EVENTS], PART)
        self.clean_cookie_tmp()

    def clean_cookie_tmp(self) -> int:
        """확장이 쓰다 남긴 .cookie.inbox.*.tmp 가운데 mtime이 10분 지난 것(비밀값이 공유 폴더에 남지 않게)."""
        return self._unlink_matching(self.root_fd, COOKIE_TMP, older=P.COOKIE_MAX_AGE)

    # ---- hello·status ----
    def write_hello(self) -> None:
        key = (self.chrome,)
        if key == self.hello_key:
            return
        events = [t for t in P.EVENT_TYPES if self.dev or t not in ("test", "mark")]
        P.write_json(self.root_fd, P.HELLO, {
            "boot": self.boot, "worker": __version__, "core": P.text(chzzk_log_ssalmuk.__version__, 32),
            "core_sha256": self.core_sha256, "chrome": self.chrome, "account": P.ACCOUNT, "dev": self.dev,
            "started_at": self.started_at, "features": list(P.FEATURES),
            "commands": [c for c in P.COMMANDS if self.dev or c not in P.DEV_ONLY], "events": events}, P.HELLO_MAX)
        self.hello_key = key

    def _watcher_alive(self) -> bool:
        w = self.watcher
        return w is None or (w.task is not None and not w.task.done())

    def status_doc(self) -> dict:
        now = self.clock()
        if self._watcher_alive() or self.status_seq == 0:
            self.status_seq += 1
        core = bridge.reduce_status(self.watcher.status(), self.applied) if self.watcher is not None else {
            "state": "", "detail": "", "since": None, "candidates": [], "hold_reason": None, "config_error": None,
            "found_names": {}}
        h = self.hold
        user_hold = None if h is None else {
            "until": _now_iso(h["until"]), "until_epoch": h["until"], "reason": "user", "source": h["source"],
            "active": self.watcher is not None, "released": h["released"]}
        ck = cookies.status(self.data)
        cookie = {"present": bool(ck.get("present")), "names": [n for n in ck.get("names", []) if n in cookies.NAMES][:4],
                  "saved_at": ck.get("saved_at") if isinstance(ck.get("saved_at"), str) else None,
                  "expires": ck.get("expires") if P.num(ck.get("expires"), 0, 10**11) is not None else None,
                  "source": P.text(ck.get("source"), 24) if isinstance(ck.get("source"), str) else None,
                  "inbox": dict(self.cookie_inbox)}
        errors = sorted(self.dir_errors | ({"not_regular"} if self.not_regular else set())
                        | ({"cmd_done_full"} if self.cmd_done_full else set()))
        return {
            "version": P.VERSION, "boot": self.boot, "seq": self.status_seq, "at": _now_iso(now), "phase": self.phase,
            **core,
            "config_error": core.get("config_error") or self.cfg_error,
            "config": {"rev": self.applied["rev"] if self.applied else None, "source": self.cfg_source,
                       "applied_at": self.cfg_applied_at, "error": self.cfg_error},
            "busy": {"seen_seq": self.busy["seen_seq"], "ext_alive": self.busy_hb.age() <= EXT_STALE_SEC,
                     "recording": list(self.busy["recording"]), "policy": self.busy["policy"],
                     "policy_unknown": self.busy["policy_unknown"],
                     "live_hints": self._fresh_live_hints_count(now),
                     "user_hold": user_hold, "hold_error": self.hold_error},
            "cookie": cookie,
            "export": self.exporter.public() if self.exporter else {"events_id": None, "balances_id": None,
                                                                    "backlog_files": 0, "paused_reason": "dir_not_safe"},
            "errors": errors[:8],
            "cmd_done_dropped": self.cmd_done_dropped,
            "followings": {**self.follow_info,
                           "known": bool(getattr(self.watcher, "follow_known", False)),
                           "list_at": P.text(getattr(self.watcher, "follow_list_at", None), 32)
                           if isinstance(getattr(self.watcher, "follow_list_at", None), str) else None},
        }

    def write_status(self) -> None:
        P.write_bytes(self.root_fd, P.STATUS, bridge.fit_status(self.status_doc()), P.STATUS_MAX)

    def write_channels(self) -> None:
        if self.watcher is None:
            return
        view = self.watcher.channels_view()
        key = bridge.reduce_channels(view, self.boot, "")
        if key == self.channels_key:
            return
        P.write_bytes(self.root_fd, P.CHANNELS, bridge.reduce_channels(view, self.boot, _now_iso(self.clock())),
                      P.CHANNELS_MAX)
        self.channels_key = key

    def event(self, what: str, **detail: Any) -> None:
        """작업기 상태 사건(store w_worker). 내보내기가 같은 커서로 낸다."""
        try:
            self.store.add_event("w_worker", None, what=what, **detail)
        except Exception as e:  # noqa: BLE001
            log.warning(f"작업기 사건을 적지 못함: {type(e).__name__}", extra={"event": "worker_event_error"})

    # ---- 설정 ----
    def check_config(self) -> None:
        st = P.lstat(self.root_fd, P.CONFIG)
        if st is None:
            if self.cfg_sig is not None:
                log.warning("config.json이 사라짐. 마지막 설정으로 계속", extra={"event": "config_missing"})
            self.cfg_sig = None
            return
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        if sig == self.cfg_sig:
            return
        self.cfg_sig = sig
        try:
            d = P.read_json(self.root_fd, P.CONFIG, P.CONFIG_MAX)
            if d is None:
                return
            clean = P.check_config(d)
        except P.Reject as e:
            return self._reject(e.code)
        except P.ProtocolError as e:
            return self._reject(f"file:{e}")
        try:
            self.apply(clean, "queue")
        except Exception:
            self.cfg_sig = None  # 다음 tick에 다시 시도
            raise

    def _reject(self, code: str) -> None:
        code = P.text(code, 60)
        if code != self.cfg_error:
            log.warning(f"config.json 거절: {code}", extra={"event": "config_rejected"})
            self.event("config_rejected", code=code)
        self.cfg_error = code

    def _use_cached_config(self) -> None:
        d = read_private(self.state_dir / "worker-config.json")
        if not d:
            return
        try:
            clean = P.check_config({"version": P.VERSION, **{k: v for k, v in d.items() if k != "version"}})
        except P.ProtocolError:
            log.warning("보관한 설정이 규약에 맞지 않아 쓰지 않음", extra={"event": "config_cache_bad"})
            return
        self.apply(clean, "cached")

    def apply(self, clean: dict, source: str) -> bool:
        if self.applied is not None and clean == self.applied:
            if source == "queue":
                self.cfg_source = "queue"
                self.cfg_error = None
            return False
        new = bridge.to_core_config(clean, self.mode)
        new.save(self.data)
        first = self.watcher is None
        old = self.applied_cfg
        self.applied, self.applied_cfg = clean, new
        if first:
            self._start_watcher()
        else:
            self.watcher.apply_config(old, new)
        write_private(self.state_dir / "worker-config.json", clean)
        self.cfg_source, self.cfg_applied_at = source, _now_iso(self.clock())
        if source == "queue":
            self.cfg_error = None
        self.event("config_applied", rev=clean["rev"])
        log.info(f"설정 반영 rev {clean['rev']} ({source})", extra={"event": "config_applied"})
        return True

    def _start_watcher(self) -> None:
        w = self.watcher_factory(self.data, self.store, notifier=self.notifier, config_writable=False,
                                 daily_summary_loop=False, follow_show_loop=True)
        w.live_hint = self.live_hint_for
        self.watcher = w
        if callable(getattr(w, "set_followings", None)):
            # 첫 판단 전에 녹화기가 받은 팔로잉을 넣는다(1순위가 0개여도 팔로잉으로 시작한다)
            self.follow_seed = bridge.FollowSeed(w, FOLLOW_MAX)
            self.follow_sig = None
            try:
                self.check_followings()
            except Exception as e:  # noqa: BLE001 - 씨앗이 없어도 시작은 한다
                log.warning(f"팔로잉 씨앗을 넣지 못함: {type(e).__name__}", extra={"event": "followings_seed_error"})
        if self.hold is not None:
            w.set_external_hold(P.hold_label(self.hold["until"]))
        w.start()
        self.phase = "running"
        if self.hold is not None:
            self._start_release_wait()
        self.event("start")

    # ---- 팔로잉 씨앗(규약 판 2) ----
    def check_followings(self) -> None:
        """followings.json이 바뀌었으면(ino·mtime·크기) 읽어 Watcher에 넣는다. 틀린 파일은 코드만 남기고 지난 값을 둔다."""
        if self.follow_seed is None or self.root_fd is None:
            return
        st = P.lstat(self.root_fd, P.FOLLOWINGS)
        sig = None if st is None else (st.st_ino, st.st_mtime_ns, st.st_size)
        if sig == self.follow_sig:
            return
        self.follow_sig = sig
        if sig is None:
            return
        try:
            doc = bridge.read_followings(self.root_fd)
        except P.ProtocolError as e:
            code = P.text(getattr(e, "code", None) or str(e), 40)
            if code != self.follow_info.get("error"):
                log.warning(f"followings.json 거절: {code}", extra={"event": "followings_rejected"})
            self.follow_info["error"] = code
            return
        if doc is None:
            return
        seeded = self.follow_seed.apply(doc)
        self.follow_info = {"seen_at": _now_iso(self.clock()), "at": doc["at"] if seeded else self.follow_info.get("at"),
                            "n": len(doc["list"]) if seeded else self.follow_info.get("n"),
                            "exclude_n": len(doc["exclude"]), "error": None}
        log.info(f"팔로잉 씨앗 반영: {'목록 ' + str(len(doc['list'])) + '개' if seeded else '목록 없음'}, 뺌 {len(doc['exclude'])}개",
                 extra={"event": "followings_seed"})

    # ---- busy·쉬기 ----
    def read_busy(self) -> None:
        try:
            d = P.read_json(self.root_fd, P.BUSY, P.BUSY_MAX)
            if d is None:
                return
            b = P.check_busy(d)
        except P.ProtocolError:
            return  # 깨짐·판 다름·링크: 마지막 유효 값을 유지한다
        self.busy_hb.see(b["seq"])
        self.busy.update(seen_seq=b["seq"], recording=b["recording"], policy=b["policy"],
                         policy_unknown=b["policy_unknown"])
        self.live_hints = b["live"]
        self.on_user_hold(b)

    def live_hint_for(self, cid: str) -> dict[str, Any] | None:
        h = self.live_hints.get(cid)
        if not h:
            return None
        age = self.clock() - h["at"]
        if -P.FUTURE_SKEW <= age <= P.LIVE_HINT_MAX_AGE:
            return {"open": h["open"], "at": h["at"]}
        return None

    def _fresh_live_hints_count(self, now: float | None = None) -> int:
        cur = self.clock() if now is None else now
        return sum(1 for h in self.live_hints.values() if -P.FUTURE_SKEW <= (cur - h["at"]) <= P.LIVE_HINT_MAX_AGE)

    def _hold_ignored(self, code: str) -> None:
        self.hold_error = code
        if code not in self.hold_logged:
            self.hold_logged.add(code)
            log.warning(f"쉬기 값을 받지 않음: {code}", extra={"event": "hold_ignored"})

    def on_user_hold(self, b: dict) -> None:
        if b["hold"] == "invalid":
            return self._hold_ignored(b["hold_error"])
        if b["hold"] == "valid":
            err = P.judge_hold(b["until"], self.clock())
            if not err and b["until"] == self.expired_until:
                err = "past"  # 작업기가 이미 만료로 푼 값(벽시계가 뒤로 뛰어 아직 미래로 보여도 다시 걸지 않는다)
            if err:
                return self._hold_ignored(err)
            if self.hold is not None and self.hold["until"] == b["until"]:
                self.hold["seq"] = b["seq"]
                self.hold["source"] = "busy"
                return
            return self._hold_on(b["until"], b["seq"])
        if self.hold is None:
            return
        if self.hold["seq"] is None:  # 다시 뜬 뒤 처음 읽은 busy: 기준 seq만 잡는다
            self.hold["seq"] = b["seq"]
            return
        if b["seq"] != self.hold["seq"]:
            self._hold_off("cleared")

    def _hold_on(self, until: int, seq: int) -> None:
        now = self.clock()
        self.hold = {"until": until, "wall": now, "mono": self.mono(), "seq": seq, "source": "busy", "released": None}
        write_private(self.state_dir / "worker-hold.json", {"until_epoch": until, "accepted_at": now})
        if self.watcher is not None:
            self.watcher.set_external_hold(P.hold_label(until))
            self._start_release_wait()
        self.event("hold_on", until=_now_iso(until))
        log.info(P.hold_label(until), extra={"event": "hold_on"})

    def _hold_off(self, why: str) -> None:
        self.hold = None
        if self.hold_task is not None:
            self.hold_task.cancel()
            self.hold_task = None
        (self.state_dir / "worker-hold.json").unlink(missing_ok=True)
        if self.watcher is not None:
            self.watcher.set_external_hold(None)
        self.event("hold_off", why=why)
        log.info(f"쉬기 풀림({why})", extra={"event": "hold_off"})

    def _load_cached_hold(self) -> None:
        path = self.state_dir / "worker-hold.json"
        d = read_private(path)
        if d is None:
            path.unlink(missing_ok=True)
            return
        until, at = d.get("until_epoch"), d.get("accepted_at")
        now = self.clock()
        if (type(until) is int and P.num(at, 0, 10**11) is not None
                and now < min(until, at + P.HOLD_MAX_SEC) and until <= at + P.HOLD_MAX_SEC):
            self.hold = {"until": until, "wall": float(at), "mono": None, "seq": None, "source": "cached",
                         "released": None}
            log.info("보관한 쉬기를 다시 걸 준비", extra={"event": "hold_cached"})
        else:
            path.unlink(missing_ok=True)

    def check_hold_expiry(self) -> None:
        h = self.hold
        if h is None:
            return
        now = self.clock()
        if h["mono"] is not None:
            expired = now >= h["until"] or self.mono() - h["mono"] >= h["until"] - h["wall"]
        else:
            expired = now >= min(h["until"], h["wall"] + P.HOLD_MAX_SEC)
        if expired:
            self.expired_until = h["until"]
            self._hold_off("expired")

    def _hold_settled(self, until: int) -> bool:
        """시청기가 쉬기를 보고 Chrome을 닫은 뒤의 상태인가. 시청 핵심 launch는 남은 Chrome을 끄고 2초 쉬는 동안
        chrome_busy가 0이라 wait_released가 곧바로 참을 낼 수 있다(그 뒤 Chrome을 띄운다). 그래서 cycle이 hold
        갈래에 닿아 PAUSED로 바꾼 것까지 본다. 사용자 멈춤(config paused)은 cycle에서 hold보다 먼저 걸리고 그때도
        Chrome을 닫으므로 그 문구도 받는다."""
        w = self.watcher
        if getattr(w, "state", None) != "PAUSED":
            return False
        detail = getattr(w, "detail", None)
        if detail == HOLD_DETAIL + P.hold_label(until):
            return True
        return detail == USER_PAUSED_DETAIL and bool((self.applied or {}).get("paused"))

    def _start_release_wait(self) -> None:
        if self.hold_task is not None:
            self.hold_task.cancel()
        self.hold["released"] = None
        hold = self.hold

        async def wait() -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + RELEASE_WAIT
            ok = False
            try:
                while True:
                    left = deadline - loop.time()
                    if left <= 0:
                        ok = False
                        break
                    ok = await self.watcher.wait_released(timeout=left)
                    if not ok or self._hold_settled(hold["until"]):
                        break
                    await asyncio.sleep(RELEASE_POLL)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                ok = False
            if self.hold is hold:
                hold["released"] = bool(ok)
        self.hold_task = asyncio.get_running_loop().create_task(wait()) if _loop_running() else None

    # ---- 명령 ----
    def scan_cmds(self) -> None:
        if self.stopping or P.CMD not in self.dirs:
            return
        fd = self.dirs[P.CMD]
        names, _ = P.list_names(fd, P.CMD_NAME, P.CMD_BATCH)
        busy = self.cmd_task is not None and not self.cmd_task.done()
        now = self.clock()
        for name in names:
            st = P.lstat(fd, name)
            if st is None:
                continue
            if stat.S_ISDIR(st.st_mode):
                if self.ignore.first(f"cmd/{name}", st):
                    self.not_regular = True
                    log.warning("명령 이름 자리에 폴더가 있어 무시함", extra={"event": "cmd_not_regular"})
                continue
            cid = name[:-5]
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                self._unlink(fd, name)
                continue
            try:
                d = P.read_json(fd, name, P.CMD_MAX)
                if d is None:
                    continue
                cmd, code = P.check_cmd(d, cid, now, self.dev)
            except P.ProtocolError:
                self._unlink(fd, name)
                continue
            if code is None and self.watcher is None:
                code = "busy"
            if code is not None:
                self._unlink(fd, name)
                self.write_done(cid, cmd["name"], False, code)
                continue
            if busy:
                continue  # 한 번에 하나. 다음 tick에서 본다
            self._unlink(fd, name)
            busy = True
            self.cmd_running = (cid, cmd["name"])
            self.cmd_task = asyncio.get_running_loop().create_task(self._run_cmd(cid, cmd))

    @staticmethod
    def _unlink(fd: int, name: str) -> None:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass

    async def _run_cmd(self, cid: str, cmd: dict) -> None:
        try:
            try:
                ok, code, msg = await bridge.run_cmd(self.watcher, cmd["name"], cmd["args"], self.data)
                if ok and cmd["name"] == "shot":
                    msg = self.copy_shot()
                    if msg:
                        ok, code = False, "error"
            except Exception as exc:  # 예외 문구에 들어 있을 수 있는 원문은 보내지 않는다.
                ok, code, msg = False, "error", type(exc).__name__
            self.write_done(cid, cmd["name"], ok, code, msg)
        finally:
            self.cmd_running = None

    def copy_shot(self) -> str:
        try:
            fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return "no_shot"
        try:
            body = P.read_bytes(fd, "live.png", P.SHOT_MAX)
        except P.ProtocolError:
            return "no_shot"
        finally:
            os.close(fd)
        if not body or not body.startswith(PNG_MAGIC):
            return "no_shot"
        P.write_bytes(self.root_fd, P.SHOT, body, P.SHOT_MAX)
        return ""

    def write_done(self, cid: str, name: str | None, ok: bool, code: str, msg: str = "") -> None:
        """cmd-done/<id>.json을 쓴다. 폴더에 결과 파일이 64개 이상이면(확장이 비우지 않음) 쓰지 않고 버린 수만 센다.
        명령 파일은 이미 지웠으므로 공유 폴더 파일 수는 늘지 않는다."""
        if P.CMD_DONE not in self.dirs:
            return
        n, _ = P.count_names(self.dirs[P.CMD_DONE], P.CMD_NAME)
        if n >= P.CMD_DONE_FILES_MAX:
            self.cmd_done_dropped += 1
            if not self.cmd_done_full:
                log.warning("cmd-done이 상한에 닿아 명령 결과를 버림", extra={"event": "cmd_done_full"})
            self.cmd_done_full = True
            return
        self.cmd_done_full = False
        P.write_json(self.dirs[P.CMD_DONE], f"{cid}.json",
                     {"id": cid, "name": name, "ok": ok, "code": code, "msg": P.text(msg, 200),
                      "at": _now_iso(self.clock())}, P.CMD_DONE_MAX)

    def clean_cmd_done(self) -> int:
        if P.CMD_DONE not in self.dirs:
            return 0
        fd, n, now = self.dirs[P.CMD_DONE], 0, self.clock()
        for name in os.listdir(fd):
            st = P.regular_file(fd, name) if P.CMD_NAME.fullmatch(name) else None
            if st is not None and st.st_uid == os.getuid() and now - st.st_mtime > P.CMD_DONE_KEEP:
                self._unlink(fd, name)
                n += 1
        return n

    # ---- 쿠키 ----
    def check_cookie(self) -> None:
        r = bridge.accept_cookie(self.root_fd, self.data, self.clock(), self.ignore)
        if r is None:
            return
        code, fresh = r
        self.cookie_inbox = {"at": _now_iso(self.clock()), "result": code}
        if code == "not_regular" and not fresh:
            return
        if code == "not_regular":
            self.not_regular = True
        self.store.add_event("w_cookie", None, result=code)
        log.info(f"쿠키 받기: {code}", extra={"event": "cookie_inbox"})
        if code == "ok" and self.watcher is not None:
            self.watcher.on_cookies_changed()

    # ---- 일일 요약 ----
    def _daily_exists(self, day: str) -> bool:
        with self.store.lock:
            return self.store.db.execute("SELECT id FROM events WHERE type='w_daily' AND json_extract(detail,'$.day')=? "
                                         "LIMIT 1", (day,)).fetchone() is not None

    async def daily_tick(self, now: datetime) -> str | None:
        """시청 핵심 daily_tick의 시각 규칙(crossed·missed·skipped)을 옮겼다. 표식은 state/worker-daily.json."""
        prev, result = self.daily_prev, None
        cfg = self.applied
        if cfg and cfg["daily_summary"] and self.watcher is not None:
            result = await self._daily(now, prev, cfg["daily_summary"])
        self.daily_prev = now
        return result

    async def _daily(self, now: datetime, prev: datetime | None, hhmm: str) -> str | None:
        hh, mm = map(int, hhmm.split(":"))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now < at:
            return None
        mark_path = self.state_dir / "worker-daily.json"
        mark = read_private(mark_path) or {}
        done = mark.get("sent_for")
        today = now.strftime("%Y-%m-%d")
        if done == today:
            return None
        yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        crossed = prev is not None and prev < at
        missed = prev is None and done == yday
        if not (crossed or missed):
            write_private(mark_path, {"sent_for": today, "day": yday, "at": now.isoformat(timespec="seconds"),
                                      "skipped": "set_after_time"})
            log.info("일일 요약: 시각이 지난 뒤 켜졌거나 처음 띄운 날이라 오늘은 보내지 않음", extra={"event": "daily_skip"})
            return "skipped"
        if not await asyncio.to_thread(self._daily_exists, yday):
            scope = set(self.watcher.report_scope() or set())
            labels = bridge.Labels.of(self.watcher)
            summary, text, names = await asyncio.to_thread(bridge.daily_build, self.store, yday, scope, labels)
            await asyncio.to_thread(self.store.add_event, "w_daily", None, day=yday, total=summary.get("total"),
                                    scope_count=len(scope), summary=summary, names=names, text=text)
        write_private(mark_path, {"sent_for": today, "day": yday, "at": now.isoformat(timespec="seconds")})
        return "sent"

    # ---- tick ----
    def _due(self, name: str, period: float) -> bool:
        now = self.mono()
        last = self.last_run.get(name)
        if last is not None and now - last < period:
            return False
        self.last_run[name] = now
        return True

    async def _guard(self, name: str, fn: Callable, *args: Any) -> None:
        try:
            r = fn(*args)
            if asyncio.iscoroutine(r):
                await r
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(f"tick 오류: {name}", extra={"event": "tick_error", "fields": {"part": name}})

    async def tick(self) -> None:
        g = self._guard
        if self._due("config", 1):
            await g("config", self.check_config)
        if self._due("busy", 2):
            await g("busy", self.read_busy)
        await g("hold", self.check_hold_expiry)
        if self._due("cmd", 1):
            await g("cmd", self.scan_cmds)
        if self._due("cookie", 1):
            await g("cookie", self.check_cookie)
        if self._due("followings", 5):
            await g("followings", self.check_followings)
        if self.exporter is not None and self._due("export", 2):
            await g("export", asyncio.to_thread, self.exporter.export_once)
        if self._due("status", 5):
            await g("status", self.write_status)
        if self._due("channels", 30):
            await g("channels", self.write_channels)
        if self._due("daily", 30):
            await g("daily", self.daily_tick, datetime.fromtimestamp(self.clock(), P.KST))
        if self.procs is not None and self._due("procs", 5):
            await g("procs", self._check_procs)
        if self._due("cleanup", 60):
            await g("cleanup", self.clean_cmd_done)
            await g("cookie_tmp", self.clean_cookie_tmp)
        if self.watcher is not None and self.watcher.task is not None and self.watcher.task.done():
            exc = None if self.watcher.task.cancelled() else self.watcher.task.exception()
            log.error(f"시청 루프가 끝남: {type(exc).__name__ if exc else '취소'}", extra={"event": "watcher_died"})
            self.phase = "error"
            self.exit_code = 1
            self.close()

    def _check_procs(self) -> None:
        for name in self.procs.check():
            self.event("proc_restart", name=name)

    # ---- 실행·종료 ----
    def close(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()

    async def run(self) -> int:
        self.stop_event = asyncio.Event()
        self.open()
        if self.chrome_version_fn is not None:
            self.chrome = await asyncio.to_thread(self.chrome_version_fn)
            self.write_hello()
        try:
            while not self.stop_event.is_set():
                await self.tick()
                try:
                    await asyncio.wait_for(self.stop_event.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.shutdown()
        return self.exit_code

    async def shutdown(self) -> None:
        if self.phase != "error":
            self.phase = "stopping"
        self.stopping = True
        await self._guard("status", self.write_status)
        if self.cmd_task is not None and not self.cmd_task.done():
            done, _ = await asyncio.wait({self.cmd_task}, timeout=STOP_CMD_WAIT)
            if not done:
                self.cmd_task.cancel()
                if self.cmd_running:
                    await self._guard("cmd_done", self.write_done, self.cmd_running[0], self.cmd_running[1], False,
                                      "timeout")
        if self.hold_task is not None:
            self.hold_task.cancel()
        if self.watcher is not None:
            try:
                await asyncio.wait_for(self.watcher.stop(), STOP_WATCHER)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                log.exception("시청기 정지 오류", extra={"event": "stop_error"})
            ok = False
            try:
                ok = await self.watcher.wait_released(timeout=STOP_RELEASE)
            except Exception:  # noqa: BLE001
                pass
            if not ok:
                killed = await asyncio.to_thread(kill_chrome)
                log.error(f"Chrome이 닫히지 않아 강제로 끔({killed})", extra={"event": "stop_timeout"})
                self.event("stop_timeout")
        if self.store is not None:
            self.event("stop")
        if self.exporter is not None:
            try:
                await asyncio.wait_for(asyncio.to_thread(self.exporter.export_once), STOP_EXPORT)
            except Exception:  # noqa: BLE001
                log.exception("마지막 내보내기 오류", extra={"event": "export_error"})
            await self._guard("export_close", self.exporter.close)
        if self.procs is not None:
            await asyncio.to_thread(self.procs.stop)
        self.release()

    def release(self) -> None:
        for fd in self.lock_fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        self.lock_fds = []
        for fd in list(self.dirs.values()) + ([self.root_fd] if self.root_fd is not None else []):
            try:
                os.close(fd)
            except OSError:
                pass
        self.dirs, self.root_fd = {}, None


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False
