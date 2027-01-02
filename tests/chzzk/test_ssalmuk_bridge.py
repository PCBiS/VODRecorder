"""다리·내보내기·작업기 단위 시험. 시청 핵심은 vendor/chzzk-log-ssalmuk를 쓴다. Chrome은 쓰지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "vendor" / "chzzk-log-ssalmuk"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chzzk_log_ssalmuk  # noqa: E402
from chzzk_log_ssalmuk import cookies, logsetup  # noqa: E402
from chzzk_log_ssalmuk.config import Config  # noqa: E402
from chzzk_log_ssalmuk.store import KST, Store  # noqa: E402
from chzzk_log_ssalmuk.watcher import Watcher  # noqa: E402
from ssalmuk_fake_ext import FakeExt  # noqa: E402

import ssalmuk_worker  # noqa: E402
from ssalmuk_worker import __main__ as entry  # noqa: E402
from ssalmuk_worker import bridge, export, health, netenv, procs  # noqa: E402
from ssalmuk_worker import protocol as P  # noqa: E402
from ssalmuk_worker import worker as W  # noqa: E402

CH = "0123456789abcdef0123456789abcdef"
CH2 = "fedcba9876543210fedcba9876543210"
FAKE_COOKIE = json.dumps({"NID_AUT": "fakeaut0", "NID_SES": "fakeses0"})
POLICY = ROOT / "ssalmuk_worker" / "chrome-policy.json"


def test_core_is_frozen_version():
    """시청 핵심은 0.6.1이고, 이 시험이 쓰는 핵심·작업기 모듈을 불러와도 playwright가 따라오지 않는다.
    같은 프로세스의 sys.modules는 앞선 다른 시험(브라우저 화면 시험)이 playwright를 불러 두면 거짓 실패하므로
    깨끗한 하위 프로세스에서 같은 import를 해 본다."""
    import subprocess
    assert chzzk_log_ssalmuk.__version__ == "0.6.1"
    code = (
        "import sys\n"
        "import chzzk_log_ssalmuk\n"
        "from chzzk_log_ssalmuk import cookies, logsetup, config, store, watcher\n"
        "import ssalmuk_worker\n"
        "from ssalmuk_worker import __main__, bridge, export, health, netenv, procs, protocol, worker\n"
        "print(chzzk_log_ssalmuk.__version__, 'playwright' in sys.modules, "
        "sorted(m for m in sys.modules if m.split('.')[0] == 'playwright'))\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(CORE), str(ROOT)]), "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.split()[:2] == ["0.6.1", "False"], r.stdout  # 핵심 import에 playwright가 필요 없다


# ---- 도구 ----
class Clock:
    def __init__(self) -> None:
        self.t = time.time()
        self.m = 1000.0

    def wall(self) -> float:
        return self.t

    def mono(self) -> float:
        return self.m

    def step(self, sec: float, wall: bool = True) -> None:
        self.m += sec
        if wall:
            self.t += sec


class FakeWatcher:
    """작업기가 부르는 Watcher 메서드만 가진 가짜. 호출을 기록한다."""
    instances: list["FakeWatcher"] = []

    def __init__(self, data, store, *, notifier, config_writable, daily_summary_loop, follow_show_loop):
        self.data, self.store, self.notifier = data, store, notifier
        self.kw = {"config_writable": config_writable, "daily_summary_loop": daily_summary_loop,
                   "follow_show_loop": follow_show_loop}
        self.cfg = Config.load(data, strict=True)
        self.found_names: dict = {}
        self.follow_names: dict = {}
        self.live_info: dict = {}
        self.follow_known = False
        self.follow_all: set = set()
        self.cur = None
        self.task = None
        self.version = "158.0.0.0"
        self.external_hold = None
        self.holds: list = []
        self.applied: list = []
        self.release = True
        self.commands: list = []
        self.command_result: dict = {"ok": False, "error": bridge.NOT_WATCHING}
        self.views = 0
        self.cookie_changes = 0
        self.started_with_hold = "unset"
        self.state, self.detail = "IDLE", ""
        self.auto_pause = True
        FakeWatcher.instances.append(self)

    def cycle_hold(self):
        """시청 핵심 cycle의 바깥 hold 갈래(close_browser 뒤 set_state)를 흉내 낸다."""
        if self.external_hold:
            self.state, self.detail = "PAUSED", f"바깥 요청으로 멈춤: {self.external_hold}"
        elif self.state == "PAUSED" and not self.cfg.paused:
            self.state, self.detail = "IDLE", ""

    def start(self):
        self.started_with_hold = self.external_hold
        self.task = asyncio.get_running_loop().create_future()

    async def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()

    def set_external_hold(self, reason):
        self.holds.append(reason)
        self.external_hold = reason
        if self.auto_pause:
            self.cycle_hold()

    async def wait_released(self, timeout=60):
        await asyncio.sleep(0)
        return self.release

    def apply_config(self, old, new, log_change=True):
        self.applied.append((old, new))
        self.cfg = new

    async def command(self, name, **kw):
        self.commands.append((name, kw))
        return dict(self.command_result)

    def note_view(self):
        self.views += 1

    def on_cookies_changed(self):
        self.cookie_changes += 1

    def status(self):
        return {"state": "PAUSED" if self.cfg.paused else "IDLE", "detail": "", "since": None, "candidates": [],
                "hold_reason": self.external_hold, "found_names": dict(self.found_names), "info": {},
                "chrome_version": self.version}

    def channels_view(self):
        return {"follow_known": self.follow_known, "group": [{"id": c["id"], "name": c["name"]} for c in self.cfg.channels],
                "follows": [], "current": self.cur, "pin": None}

    def report_scope(self):
        return {c["id"] for c in self.cfg.channels} | self.follow_all


def run(coro):
    return asyncio.run(coro)


def mk(tmp_path: Path, name: str = "w", **kw) -> tuple[W.Worker, Clock]:
    q, d = tmp_path / "q", tmp_path / "data"
    q.mkdir(mode=0o700, exist_ok=True)
    clk = kw.pop("clock", None) or Clock()
    w = W.Worker(q, d, clock=clk.wall, mono=clk.mono, watcher_factory=kw.pop("factory", FakeWatcher),
                 chrome_version=None, **kw)
    return w, clk


def cfg_doc(rev: int = 1, **over) -> dict:
    return {"rev": rev, "account": "main", "channels": [{"id": CH, "name": ""}], **over}


def write_cfg(w: W.Worker, rev: int = 1, **over) -> None:
    P.write_json(w.root_fd, P.CONFIG, cfg_doc(rev, **over), P.CONFIG_MAX)


def events(store: Store, typ: str) -> list[dict]:
    return [e for e in store.events(limit=1000, types=[typ])]


# ---- 설정 변환·CHZZK_CHANNEL ----
def test_b1_to_core_config_fixed_values(monkeypatch):
    monkeypatch.setenv("CHZZK_CHANNEL", CH2)
    clean = P.check_config({"version": P.VERSION, **cfg_doc(1, paused=True, notify_accrual=True)})
    cfg = bridge.to_core_config(clean)
    assert cfg.mode == "headless" and cfg.hold_hour_claim_min == 0
    assert cfg.poll_sec == Config().poll_sec and cfg.idle_check_sec == Config().idle_check_sec
    assert [c["id"] for c in cfg.channels] == [CH] and cfg.paused is True
    empty = bridge.to_core_config(P.check_config({"version": P.VERSION, "rev": 1, "account": "main"}))
    assert empty.channels == []  # 빈 채널이어도 환경변수를 읽지 않는다
    assert not hasattr(cfg, "notify_accrual")  # 다리 전용 키는 시청 핵심으로 넘기지 않는다
    assert cfg.notify_hourly is False and cfg.notify_hour_elsewhere is False
    # 시청 핵심이 자기 설정으로 먼저 거르는 두 종류는 켜면 시청 핵심까지 넘어가야 나온다
    on = bridge.to_core_config(P.check_config({"version": P.VERSION, **cfg_doc(2, notify_hourly=True, notify_hour_elsewhere=True)}))
    assert on.notify_hourly is True and on.notify_hour_elsewhere is True


def test_b1_chzzk_channel_never_read_by_worker(tmp_path, monkeypatch):
    """시청 핵심 Config.load(strict=True)는 config.json이 없거나 {}이면 CHZZK_CHANNEL을 읽는다(Watcher.__init__·read_config).
    작업기는 기동 때 그 변수를 프로세스 환경에서 빼므로 파일이 없거나 비거나 실행 중 지워져도 채널이 생기지 않는다."""
    monkeypatch.setenv("CHZZK_CHANNEL", CH2)
    probe = tmp_path / "probe"
    probe.mkdir()
    assert Config.load(probe, strict=True).channels[0]["id"] == CH2  # 대조: 시청 핵심만으로는 읽힌다

    async def main():
        w, _ = mk(tmp_path)
        w.open()
        assert "CHZZK_CHANNEL" not in os.environ
        store = Store(tmp_path / "x.db")
        real = Watcher(w.data, store, notifier=w.notifier, config_writable=False, daily_summary_loop=False,
                       follow_show_loop=False)
        assert real.cfg.channels == []                       # config.json 없음
        (w.data / "config.json").write_text("{}")
        assert real.read_config().channels == []             # 빈 객체
        write_cfg(w, 1)
        w.check_config()
        assert real.read_config().channels[0]["id"] == CH    # 규약 설정
        (w.data / "config.json").unlink()
        assert real.read_config().channels == []             # 실행 중 지워짐
        w.release()
    run(main())


# ---- 설정 변경 감지 ----
def test_b2_config_change_detection(tmp_path):
    async def main():
        FakeWatcher.instances.clear()
        w, _ = mk(tmp_path)
        w.open()
        assert w.watcher is None and w.phase == "waiting_config"
        write_cfg(w, 1)
        w.check_config()
        fw = w.watcher
        assert fw is not None and fw.kw == {"config_writable": False, "daily_summary_loop": False, "follow_show_loop": True}
        assert w.status_doc()["config"]["rev"] == 1
        write_cfg(w, 1)  # 같은 rev·내용, 새 파일
        w.check_config()
        assert fw.applied == []
        first = w.applied_cfg
        write_cfg(w, 2, paused=True)
        w.check_config()
        assert len(fw.applied) == 1 and fw.applied[0][0] is first and fw.applied[0][1].paused is True
        for _ in range(2):
            P.write_bytes(w.root_fd, P.CONFIG, json.dumps({"version": P.VERSION, "rev": 3, "account": "main",
                                                           "paused": "false"}).encode(), P.CONFIG_MAX)
            w.check_config()
        assert len(fw.applied) == 1 and w.applied["rev"] == 2
        rejected = [e for e in events(w.store, "w_worker") if e["detail"]["what"] == "config_rejected"]
        assert len(rejected) == 1 and rejected[0]["detail"]["code"] == "type:paused"
        assert w.status_doc()["config"]["error"] == "type:paused"
        assert json.loads((w.data / "config.json").read_text())["paused"] is True  # 시청 핵심 config.json은 다리가 쓴다
        w.release()
    run(main())


# ---- 처음 기동 캐시 ----
def test_b3_cached_config(tmp_path):
    async def main():
        w, _ = mk(tmp_path)
        w.open()
        assert w.watcher is None
        write_cfg(w, 4)
        w.check_config()
        w.release()
        os.unlink(tmp_path / "q" / P.CONFIG)
        w2, _ = mk(tmp_path)
        w2.open()
        assert w2.watcher is not None and w2.cfg_source == "cached" and w2.applied["rev"] == 4
        assert w2.status_doc()["config"]["source"] == "cached"
        w2.release()
        (tmp_path / "data" / "state" / "worker-config.json").unlink()
        w3, _ = mk(tmp_path)
        w3.open()
        assert w3.watcher is None
        w3.release()
    run(main())


# ---- QueueNotifier와 선택 알림 거르기 ----
def test_b4_queue_notifier(tmp_path):
    store = Store(tmp_path / "app.db")
    cfg = {"value": None}
    qn = bridge.QueueNotifier(store, lambda: cfg["value"], lambda: CH)
    assert qn.configured() is True
    assert run(qn.send("login", "[chzzk-log-ssalmuk] 로그인이 풀렸습니다")) == {"queue": "ok"}
    assert run(qn.send("weird", "x" * 2000)) == {"queue": "ok"}
    rows = events(store, "w_notify")
    texts = {r["detail"]["kind"]: r["detail"]["text"] for r in rows}
    assert texts["login"] == "로그인이 풀렸습니다" and len(texts["other"]) == 900
    assert rows[0]["detail"]["ch"] == CH
    assert run(qn.send("test", "t")) == {"queue": "ok"} and events(store, "w_notify")[0]["detail"]["kind"] == "other"

    class Broken:
        def add_event(self, *a, **k):
            raise sqlite3.OperationalError("locked")
    bad = bridge.QueueNotifier(Broken(), lambda: None)
    assert run(bad.send("login", "x")) == {"queue": "error"} and bad.public()["errors"] == 1


@pytest.mark.parametrize("kind, flag", [("accrual", "notify_accrual"), ("accrual_ok", "notify_accrual"),
                                        ("hour", "notify_hourly"), ("hour_expired", "notify_hour_lost"),
                                        ("hour_vanished", "notify_hour_lost"), ("hour_elsewhere", "notify_hour_elsewhere")])
def test_b4_optional_notifications_default_off(tmp_path, kind, flag):
    store = Store(tmp_path / "app.db")
    cfg = {"value": P.check_config({"version": P.VERSION, "rev": 1, "account": "main"})}
    qn = bridge.QueueNotifier(store, lambda: cfg["value"])
    assert run(qn.send(kind, "x")) == {"skipped": "filtered"}
    assert events(store, "w_notify") == [] and qn.public()["filtered"] == {kind: 1}
    cfg["value"] = P.check_config({"version": P.VERSION, "rev": 2, "account": "main", flag: True})
    assert run(qn.send(kind, "x")) == {"queue": "ok"}
    assert [r["detail"]["kind"] for r in events(store, "w_notify")] == [kind]


def test_b4_unconditional_core_notifications_are_filtered(tmp_path):
    """시청 핵심은 accrual·accrual_ok·hour_expired·hour_vanished를 설정 조건 없이 보낸다. 실제 Watcher.notify 경로로 확인한다."""
    async def main():
        store = Store(tmp_path / "app.db")
        clean = P.check_config({"version": P.VERSION, "rev": 1, "account": "main"})
        qn = bridge.QueueNotifier(store, lambda: clean)
        real = Watcher(tmp_path, store, notifier=qn, config_writable=False, daily_summary_loop=False, follow_show_loop=False)
        for kind in ("accrual", "accrual_ok", "hour_expired", "hour_vanished", "login", "selector_broken"):
            real.notify(kind, "본문")
        await asyncio.sleep(0.05)
        assert sorted(r["detail"]["kind"] for r in events(store, "w_notify")) == ["login", "selector_broken"]
    run(main())


def test_b4_login_and_recover_always_pass(tmp_path):
    store = Store(tmp_path / "app.db")
    qn = bridge.QueueNotifier(store, lambda: None)  # 설정 대기 중
    for kind in ("login", "recover_failed", "selector_broken"):
        assert run(qn.send(kind, "x")) == {"queue": "ok"}
    assert run(qn.send("accrual", "x")) == {"skipped": "filtered"}


# ---- 내보내기 ----
def dirs_of(q: Path) -> tuple[int, dict]:
    root = P.open_root(q)
    return root, {d: P.ensure_dir(root, d) for d in P.WORKER_DIRS}


def drain(q: Path, ext: FakeExt) -> None:
    ext.collect()


def test_b5_export_rotation_cursor_restart(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    t = [0.0]
    root, dirs = dirs_of(q)
    ex = export.Exporter(store, data, dirs, "a" * 16, mono=lambda: t[0])
    for i in range(70):
        store.add_event("watch", CH, amount=1, balance_after=i, during="x")
    sid = store.open_session(CH)
    store.close_session(sid, "switch")
    store.add_balances({CH: 5})
    assert ex.export_once() == 72
    files = sorted(os.listdir(q / P.EVENTS))
    assert len([f for f in files if f.endswith(".jsonl")]) == 1 and any(f.endswith(".part") for f in files)
    t[0] += 6
    ex.export_once()
    ext = FakeExt(q)
    ext.collect()
    seqs = sorted([e["seq"] for e in ext.events] + [b["seq"] for b in ext.balances])
    assert seqs == list(range(1, 73))
    assert ext.events[-1]["type"] == "session_end" and ext.events[-1]["src"]["id"] == sid
    cur = json.loads((data / "state" / "worker-export.json").read_text())
    assert cur["db"] == ex.db and cur["events_id"] == 70 and cur["sessions_closed_id"] == sid and cur["balances_id"] == 1
    # 재시작(새 boot): 중복 없음
    ex2 = export.Exporter(store, data, dirs, "b" * 16, mono=lambda: t[0])
    assert ex2.export_once() == 0
    # 완성 rename 뒤 커서를 쓰기 전에 죽음 → 같은 src가 다시 나가고 확장이 거른다
    store.add_event("hour", CH, amount=100, balance_after=200)
    ex2.export_once()
    ex2.rotate(force=True)
    (data / "state" / "worker-export.json").write_text(json.dumps(cur | {"db": ex.db}))
    ex3 = export.Exporter(store, data, dirs, "c" * 16, mono=lambda: t[0])
    ex3.export_once()
    ex3.rotate(force=True)
    before = len(ext.events)
    ext.collect()
    assert len(ext.events) == before + 1 and ext.dropped["dup"] >= 1
    # 커서 파일만 지움: db는 app.db 표에서 그대로, 커서 0부터 다시 나간 사건은 모두 걸러진다(session_end 포함)
    (data / "state" / "worker-export.json").unlink()
    ex4 = export.Exporter(store, data, dirs, "d" * 16, mono=lambda: t[0])
    assert ex4.db == ex.db
    ex4.export_once()
    t[0] += 6
    ex4.export_once()
    ex4.rotate(force=True)
    n = len(ext.events)
    ext.collect()
    assert len(ext.events) == n and ext.dropped["dup"] >= 70
    # app.db를 새로 만들면 db 값이 바뀐다
    store2 = Store(tmp_path / "other.db")
    assert export.db_id(store2) != ex.db
    os.close(root)



@pytest.mark.parametrize("failure", ["fsync", "close", "rename", "cursor", "write"])
def test_export_recovers_uncommitted_rows(tmp_path, monkeypatch, failure):
    from live_recorder.platforms.chzzk.watch.store import WatchStore

    queue = tmp_path / "q"
    queue.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(queue)
    ex = export.Exporter(store, data, dirs, "a" * 16, mono=lambda: 0.0)
    receiver = WatchStore(tmp_path / "watch.sqlite3")
    try:
        store.add_event("watch", CH, amount=1)
        assert ex.export_once() == 1
        part = ex.part
        assert part is not None
        closed = []
        real_close, real_write = os.close, os.write

        def close(fd):
            real_close(fd)
            if fd == part["fd"]:
                closed.append(fd)
                if failure == "close":
                    raise OSError("injected close failure")

        def fail(*args, **kwargs):
            raise OSError("injected export failure")

        def write(fd, body):
            if not wrote:
                wrote.append(real_write(fd, body[:10]))
                return wrote[0]
            return fail()

        wrote = []
        with monkeypatch.context() as patch:
            patch.setattr(export.os, "close", close)
            if failure == "cursor":
                patch.setattr(export, "write_private", fail)
            elif failure == "write":
                patch.setattr(export.os, "write", write)
                store.add_event("watch", CH, amount=2)
            elif failure != "close":
                patch.setattr(export.os, failure, fail)
            with pytest.raises(OSError):
                if failure == "write":
                    ex.export_once()
                else:
                    ex.rotate(force=True)
        assert closed == [part["fd"]]
        assert ex.part is None and ex.cursor == ex.committed
        lane = queue / P.EVENTS
        assert not list(lane.glob("*.part"))
        assert len(list(lane.glob("*.jsonl"))) == (1 if failure == "cursor" else 0)

        expected = [1, 2] if failure == "write" else [1]
        assert ex.export_once() == len(expected)
        ex.rotate(force=True)
        guard = P.SeqGuard()
        ids, duplicates = [], 0
        for path in sorted(lane.glob("*.jsonl")):
            rows = [json.loads(line) for line in path.read_bytes().splitlines()]
            result = receiver.ingest("events", ex.boot, rows, guard, 0.0)
            ids.extend(row["src"]["id"] for row in result["rows"])
            duplicates += result["dup"]
        assert ids == expected
        assert duplicates == (1 if failure == "cursor" else 0)
        assert ex.export_once() == 0
    finally:
        receiver.close()
        for fd in dirs.values():
            os.close(fd)
        os.close(root)


def test_b5_max_lines_fit_file(tmp_path):
    line = export.fit_line({"v": 1, "boot": "a" * 16, "seq": 10**12, "src": {"db": "b" * 16, "id": 10**12},
                            "ts": "x" * 32, "type": "notify", "ch": CH, "amount": None, "balance": None,
                            "d": {"kind": "login", "text": "가" * 900, "ch": CH, "pad": "나" * 300}})
    assert len(line) <= P.EVENT_LINE_MAX and len(line) * P.EVENT_FILE_LINES <= P.EVENT_FILE_MAX


def test_b5_cursor_keeps_id_order_when_clock_steps_back(tmp_path):
    """벽시계가 뒤로 뛰어 같은 갈래 안에서 id 순서와 ts 순서가 어긋나도, 갈래 안에서는 id 순서로 내보내고 커서가
    거꾸로 가지 않는다. 상한으로 루프가 중간에 끊겨도 작은 id 행을 잃지 않는다."""
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(q)
    e1 = store.add_event("watch", CH, amount=1, balance_after=1)
    e2 = store.add_event("watch", CH, amount=1, balance_after=2)
    store.add_balances({CH: 2})
    with store.lock:  # e1은 시계가 돌아가기 전(늦은 ts), e2는 뒤로 뛴 뒤(이른 ts), 잔액은 그 사이
        store.db.execute("UPDATE events SET ts=? WHERE id=?", ("2026-12-11T12:00:00+09:00", e1))
        store.db.execute("UPDATE events SET ts=? WHERE id=?", ("2026-12-11T10:00:00+09:00", e2))
        store.db.execute("UPDATE balances SET ts=?", ("2026-12-11T11:00:00+09:00",))
    for i in range(P.BALANCES_FILES_MAX - 1):  # 잔액 파일 하나만 더 들어간다 → 그 뒤 상한으로 끊긴다
        (q / P.BALANCES / f"{'e' * 16}-{i:010d}.json").write_text("{}")
    ex = export.Exporter(store, data, dirs, "a" * 16)
    ex.export_once()
    ex.rotate(force=True)
    assert ex.paused_reason == "backlog" and ex.cursor["events_id"] in (0, e1)
    for f in list((q / P.BALANCES).iterdir()):
        if f.name.startswith("e" * 16):
            f.unlink()
    ex.export_once()
    ex.rotate(force=True)
    ext = FakeExt(q)
    ext.collect()
    got = [e["src"]["id"] for e in ext.events if e["type"] == "watch"]
    assert got == [e1, e2] and ex.cursor["events_id"] == e2 and len(ext.balances) == 1
    cur = json.loads((data / "state" / "worker-export.json").read_text())
    assert cur["events_id"] == e2 and cur["balances_id"] == 1
    os.close(root)


# ---- 상한 ----
def test_b6_backlog_pause_and_resume(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(q)
    for i in range(P.EVENTS_FILES_MAX):
        (q / P.EVENTS / f"{'e' * 16}-{i:010d}.jsonl").write_text("")
    ex = export.Exporter(store, data, dirs, "a" * 16)
    store.add_event("watch", CH, amount=1)
    assert ex.export_once() == 0 and ex.paused_reason == "backlog" and ex.cursor["events_id"] == 0
    assert ex.public()["paused_reason"] == "backlog"
    for f in list((q / P.EVENTS).iterdir())[:10]:
        f.unlink()
    assert ex.export_once() == 1 and ex.paused_reason is None
    os.close(root)


# ---- 사건 대응 ----
def test_b7_type_mapping_and_reduction(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(q)
    core_types = [t for t in P.EVENT_KEEP if t not in ("notify", "daily", "worker", "cookie", "session_end", "test", "mark")]
    for t in core_types:
        store.add_event(t, CH, steps=[1, 2], candidates=[{"a": 1}], foo="x")
    store.add_event("w_notify", CH, kind="login", text="t", ch=CH)
    store.add_event("w_worker", None, what="start")
    store.add_event("w_cookie", None, result="ok")
    for t in ("test", "mark", "daily_summary", "brand_new", "external_hold"):
        store.add_event(t, CH, kind="x")
    store.add_event("selector_broken", CH, fixture="f" * 5000, candidates=["c" * 3000])
    ex = export.Exporter(store, data, dirs, "a" * 16)
    ex.export_once()
    ex.close()
    ext = FakeExt(q)
    ext.collect()
    got = [e["type"] for e in ext.events]
    assert set(got) == set(core_types) | {"notify", "worker", "cookie"}
    assert not {"test", "mark", "daily_summary", "brand_new", "external_hold"} & set(got)
    sb = [e for e in ext.events if e["type"] == "selector_broken"]
    assert all("candidates" not in e["d"] for e in sb)
    big = sb[-1]
    assert len(big["d"]["fixture"]) <= P.D_STR_MAX
    rec = [e for e in ext.events if e["type"] == "recover"][0]
    assert "steps" not in rec["d"]
    acc = [e for e in ext.events if e["type"] == "accrual_suspect"][0]
    assert "foo" not in acc["d"]  # 남길 키만(나머지 단서 뺌)
    # 줄이기 순서: 문자열 100자 → 남길 키만 → truncated
    d = {f"k{i}": "가" * 300 for i in range(20)} | {"during": "x"}
    body = export.fit_line({"v": 1, "boot": "a" * 16, "seq": 1, "src": None, "ts": "t", "type": "watch", "ch": None,
                            "amount": 1, "balance": 1, "d": dict(d)})
    out = json.loads(body)
    assert len(body) <= P.EVENT_LINE_MAX and all(len(v) <= 100 for v in out["d"].values() if isinstance(v, str))
    d2 = {f"k{i}": "가" * 100 for i in range(23)} | {"during": "y"}
    out2 = json.loads(export.fit_line({"v": 1, "boot": "a" * 16, "seq": 1, "src": None, "ts": "t", "type": "watch",
                                       "ch": None, "amount": 1, "balance": 1, "d": dict(d2)}))
    assert out2["d"] == {"during": "y"}
    os.close(root)


def test_b7_dev_exports_test_and_mark(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(q)
    store.add_event("test", CH, kind="pause")
    store.add_event("mark", CH, label="a")
    ex = export.Exporter(store, data, dirs, "a" * 16, dev=True)
    ex.export_once()
    ex.close()
    ext = FakeExt(q)
    ext.collect()
    assert [e["type"] for e in ext.events] == ["test", "mark"]
    os.close(root)


# ---- balances ----
def test_b8_balances_truncation(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    store = Store(data / "app.db")
    root, dirs = dirs_of(q)
    ev = store.add_event("watch", CH, amount=1)
    store.add_balances({f"{i:032x}": i for i in range(2500)})
    ex = export.Exporter(store, data, dirs, "a" * 16)
    ex.export_once()
    ex.close()
    ext = FakeExt(q)
    ext.collect()
    b = ext.balances[0]
    assert len(b["channels"]) == 2000 and b["truncated"] is True and b["count"] == 2500
    assert b["total"] == sum(range(2500)) and min(b["channels"].values()) == 500
    assert b["last_event_src"] == ev
    os.close(root)


# ---- 일일 요약 ----
def insert(store: Store, ts: str, typ: str, ch: str | None, amount: int | None = None, **detail) -> None:
    with store.lock:
        store.db.execute("INSERT INTO events(ts, channel_id, type, amount, detail) VALUES (?,?,?,?,?)",
                         (ts, ch, typ, amount, json.dumps(detail) if detail else None))


class CountingStore:
    def __init__(self, store: Store) -> None:
        self.s, self.calls = store, 0

    def day_summary(self, day, scope=None):
        self.calls += 1
        return self.s.day_summary(day, scope)

    def __getattr__(self, k):
        return getattr(self.s, k)


def test_b9_daily_rules_and_files(tmp_path):
    async def main():
        w, _ = mk(tmp_path)
        w.open()
        write_cfg(w, 1, daily_summary="00:05")
        w.check_config()
        w.watcher.follow_names = {CH: "가나다"}
        counting = CountingStore(w.store)
        w.store = counting
        day0 = datetime(2026, 12, 10, 0, 0, tzinfo=KST)
        insert(counting.s, "2026-12-09T10:00:00+09:00", "watch", CH, 50)
        insert(counting.s, "2026-12-09T11:00:00+09:00", "hour", CH, 300)
        # 처음 띄운 날, 시각 뒤 → skipped
        assert await w.daily_tick(day0.replace(hour=0, minute=10)) == "skipped"
        assert await w.daily_tick(day0.replace(hour=0, minute=11)) is None  # 같은 날 두 번 보지 않음
        # 다음 날 시각 전부터 돌다가 지나감 → crossed
        d1 = day0 + timedelta(days=1)
        assert await w.daily_tick(d1.replace(hour=0, minute=4)) is None
        insert(counting.s, "2026-12-10T09:00:00+09:00", "watch", CH, 70)
        assert await w.daily_tick(d1.replace(hour=0, minute=6)) == "sent"
        assert counting.calls == 1
        assert await w.daily_tick(d1.replace(hour=0, minute=7)) is None
        rows = events(counting.s, "w_daily")
        assert len(rows) == 1 and rows[0]["detail"]["day"] == "2026-12-10" and rows[0]["detail"]["total"] == 70
        # 재시작 경계 (1): w_daily를 적은 뒤 표식을 쓰기 전에 죽음 → 다시 계산하지 않음
        (w.data / "state" / "worker-daily.json").write_text(json.dumps({"sent_for": "2026-12-10"}))
        w.daily_prev = None
        assert await w.daily_tick(d1.replace(hour=0, minute=8)) == "sent"
        assert counting.calls == 1 and len(events(counting.s, "w_daily")) == 1
        # 시각 빈 값이면 하지 않는다
        write_cfg(w, 2, daily_summary="")
        w.check_config()
        assert await w.daily_tick(d1 + timedelta(days=1, minutes=30)) is None
        # 내보내기: daily 파일과 사건 줄의 seq·src가 같다
        w.store = counting.s
        w.exporter.export_once()
        w.exporter.close()
        ext = FakeExt(w.queue)
        ext.collect()
        dl = [e for e in ext.events if e["type"] == "daily"]
        assert len(ext.daily) == 1 and len(dl) == 1
        assert ext.daily[0]["seq"] == dl[0]["seq"] and ext.daily[0]["src"] == dl[0]["src"]
        assert dl[0]["d"] == {"day": "2026-12-10", "file": f"{w.boot}-{dl[0]['seq']:010d}.json", "total": 70}
        assert ext.daily[0]["names"] == {CH: "가나다"} and "요약" in ext.daily[0]["text"]
        # 재시작 경계 (2): daily 파일 완성 뒤 .part 완성 전에 죽음 → 다음 boot에서 같은 src가 다시 나오고 걸러진다
        cur = json.loads((w.data / "state" / "worker-export.json").read_text())
        cur["events_id"] = dl[0]["src"]["id"] - 1
        (w.data / "state" / "worker-export.json").write_text(json.dumps(cur))
        ex2 = export.Exporter(w.store, w.data, w.dirs, "f" * 16)
        ex2.export_once()
        ex2.close()
        before = len(ext.daily)
        ext.collect()
        assert len(ext.daily) == before and ext.dropped["dup"] >= 2
        w.release()
    run(main())


def test_b9_render_matches_core_daily_text(tmp_path):
    store = Store(tmp_path / "app.db")
    insert(store, "2026-12-09T10:00:00+09:00", "watch", CH, 50)
    insert(store, "2026-12-09T11:00:00+09:00", "hour", CH, 300)
    insert(store, "2026-12-09T12:00:00+09:00", "hour_external", CH2, 300)
    insert(store, "2026-12-09T12:30:00+09:00", "accrual_stalled", CH)
    insert(store, "2026-12-09T12:40:00+09:00", "hour_expired", CH)
    with store.lock:
        store.db.execute("INSERT INTO balances(ts,total,channels,data,last_event) VALUES (?,?,?,?,?)",
                         ("2026-12-08T23:59:00+09:00", 10, 1, json.dumps({CH: 10}), 0))
        store.db.execute("INSERT INTO balances(ts,total,channels,data,last_event) VALUES (?,?,?,?,?)",
                         ("2026-12-09T23:59:00+09:00", 999, 2, json.dumps({CH: 360, CH2: 639}), 5))
    real = Watcher(tmp_path, store, notifier=bridge.QueueNotifier(store, lambda: None), config_writable=False,
                   daily_summary_loop=False, follow_show_loop=False)
    real.cfg = Config.from_dict({"channels": [{"id": CH, "name": "가"}]})
    real.follow_names = {CH2: "나"}
    real.follow_all = {CH2}
    s, text, names = bridge.daily_build(store, "2026-12-09", real.report_scope(), bridge.Labels.of(real))
    assert text == real.daily_text("2026-12-09")
    assert names == {CH: "가", CH2: "나"}
    real.follow_known = True
    assert bridge.render_daily_text("2026-12-09", s, bridge.Labels.of(real)) == real.daily_text("2026-12-09")


def test_b9_large_daily_truncated():
    s = {"channels": {f"{i:032x}": {"total": i, "watch": i} for i in range(3000)}, "check": None, "total": 1}
    doc = {"version": P.VERSION, "boot": "a" * 16, "seq": 1, "src": {"db": "b" * 16, "id": 1}, "day": "2026-12-10", "at": "x",
           "scope_count": 1, "summary": s, "names": {f"{i:032x}": "가" * 80 for i in range(3000)}, "text": "t"}
    body = export.fit_daily(doc)
    d = json.loads(body)
    assert len(body) <= P.DAILY_MAX and d["summary"]["truncated"] is True and len(d["summary"]["channels"]) == 200
    assert min(v["total"] for v in d["summary"]["channels"].values()) == 2800


# ---- status 줄이기 ----
def test_b10_reduce_real_watcher_status(tmp_path):
    store = Store(tmp_path / "app.db")
    clean = P.check_config({"version": P.VERSION, "rev": 1, "account": "main",
                            "channels": [{"id": f"{i:032x}", "name": "" if i < 3 else "이름"} for i in range(20)],
                            "include_followings": True})
    real = Watcher(tmp_path, store, notifier=bridge.QueueNotifier(store, lambda: clean), config_writable=False,
                   daily_summary_loop=False, follow_show_loop=False)
    real.cfg = bridge.to_core_config(clean)
    real.follow_ids = [f"{i + 100:032x}" for i in range(50)]
    now = time.time()
    real.live_checked = now
    for cid in [c["id"] for c in real.cfg.channels] + real.follow_ids:
        real.live[cid] = "OPEN"
        real.live_info[cid] = {"name": "가" * 200, "title": "제목" * 200, "viewers": 5, "at": now}
    real.inactive_until[real.follow_ids[0]] = now + 600
    real.found_names = {"0" * 32: "찾음", f"{5:032x}": "이름있음", CH2: "다른"}
    real.info.update(quality={"mode": "144p-rewrite", "pin": {"kept": 144, "n": 3}}, ad=True,
                     login={"ok": True, "at": "2026-12-11T00:00:00+09:00"}, tier=1, multiplier=2)
    st = real.status()
    assert len(st["candidates"]) == 70
    red = bridge.reduce_status(st, clean)
    assert len(red["candidates"]) == 50 and all(len(c["title"]) <= 100 for c in red["candidates"])
    assert red["candidates"][0]["live"] is True and red["candidates"][0]["tier"] == "group"
    iu = [c for c in red["candidates"] if c["id"] == real.follow_ids[0]][0]["inactive_until"]
    assert iu.endswith("+09:00")
    assert red["found_names"] == {"0" * 32: "찾음"}
    assert red["info"]["quality"] == {"mode": "144p-rewrite", "ok": None, "try": None, "picked": None, "height": None,
                                      "error": None}
    assert red["info"]["ad"] is True and red["info"]["login"]["ok"] is True
    assert red["info"]["tier"] == 1 and red["info"]["multiplier"] == 2  # 시청 핵심 tier는 int(parse_tier)
    real.info.update(quality="bad", ad="yes", login=[1], tier="1")
    red2 = bridge.reduce_status(real.status(), clean)
    assert red2["info"]["quality"] is None and red2["info"]["ad"] is None and red2["info"]["login"] is None
    assert red2["info"]["tier"] is None
    doc = {"version": P.VERSION, "boot": "a" * 16, "seq": 1, "at": "x", "phase": "running", **red,
           "config": {}, "busy": {}, "cookie": {}, "export": {}}
    assert len(bridge.fit_status(dict(doc))) <= P.STATUS_MAX


def test_b10_fit_status_order(monkeypatch):
    doc = {"detail": "d", "candidates": [{"title": "t" * 100, "name": "n" * 50} for _ in range(50)],
           "found_names": {f"{i:032x}": "x" * 80 for i in range(20)}}
    full = len(P._dumps(doc))
    monkeypatch.setattr(P, "STATUS_MAX", full - 10)
    out = json.loads(bridge.fit_status(json.loads(json.dumps(doc))))
    assert all(c["title"] is None for c in out["candidates"]) and len(out["candidates"]) == 50
    monkeypatch.setattr(P, "STATUS_MAX", 2000)  # 20행 + found_names 비움이면 든다
    out = json.loads(bridge.fit_status(json.loads(json.dumps(doc))))
    assert len(out["candidates"]) == 20 and out["found_names"] == {} and out["detail"] == "d"
    monkeypatch.setattr(P, "STATUS_MAX", 1000)
    out = json.loads(bridge.fit_status(json.loads(json.dumps(doc))))
    assert out["candidates"] == [] and "status_truncated" in out["detail"] and out["found_names"] == {}


# ---- 판 ----
def test_b12_version_matches_recorder():
    import live_recorder
    assert ssalmuk_worker.__version__ == live_recorder.__version__ and ssalmuk_worker.PROTOCOL == P.VERSION


# ---- cookie.inbox ----
def test_b13_cookie_inbox(tmp_path, monkeypatch):
    async def main():
        logf = tmp_path / "worker.log"
        h = logging.FileHandler(logf, encoding="utf-8")
        h.setFormatter(logsetup.JsonFormatter())
        logging.getLogger().addHandler(h)
        old = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        try:
            w, clk = mk(tmp_path)
            q = w.queue
            # 작업기 정지 중 놓인 임시 파일(확장 쪽 이름)
            for name, age in ((f".cookie.inbox.{'a' * 16}.tmp", 660), (f".cookie.inbox.{'b' * 16}.tmp", 540),
                              (f".config.json.{'c' * 16}.tmp", 0)):
                (q / name).write_text('{"version":2,"at":0,"text":"{}"}')
                os.utime(q / name, (time.time() - age, time.time() - age))
            w.open()
            left = sorted(os.listdir(q))
            assert f".cookie.inbox.{'a' * 16}.tmp" not in left
            assert f".cookie.inbox.{'b' * 16}.tmp" in left and f".config.json.{'c' * 16}.tmp" in left
            ext = FakeExt(q)
            w.write_status()
            assert ext.write_cookie(FAKE_COOKIE)
            w.check_cookie()
            assert not (q / P.COOKIE_INBOX).exists() and w.cookie_inbox["result"] == "ok"
            assert cookies.load(w.data) == {"NID_AUT": "fakeaut0", "NID_SES": "fakeses0"}
            cases = []
            ext.write_cookie(FAKE_COOKIE, at=time.time() - 700)
            w.check_cookie()
            cases.append(w.cookie_inbox["result"])
            ext.write_raw(P.COOKIE_INBOX, b"{broken")
            w.check_cookie()
            cases.append(w.cookie_inbox["result"])
            (tmp_path / "outside").write_text(json.dumps({"version": P.VERSION, "at": time.time(), "text": FAKE_COOKIE}))
            os.symlink(tmp_path / "outside", q / P.COOKIE_INBOX)
            w.check_cookie()
            cases.append(w.cookie_inbox["result"])
            os.link(tmp_path / "outside", q / P.COOKIE_INBOX)
            w.check_cookie()
            cases.append(w.cookie_inbox["result"])
            ext.write_cookie(json.dumps({"NID_AUT": "x"}))
            w.check_cookie()
            cases.append(w.cookie_inbox["result"])
            assert cases == ["expired", "unparsable", "not_regular", "not_regular", "missing_names"]
            # 시청 핵심 parse가 ValueError가 아닌 예외를 내는 원문(깊은 중첩 RecursionError, 큰 정수 OverflowError)과
            # save의 OSError: inbox는 지워지고 결과 코드가 남으며 로그에 traceback이 없다(tick과 같은 _guard 경로)
            big = json.dumps([{"domain": ".naver.com", "name": n, "value": v, "expirationDate": 10**400}
                              for n, v in (("NID_AUT", "fakeaut0"), ("NID_SES", "fakeses0"))])
            extra = []
            for text in ("[" * 200000, big):
                assert ext.write_cookie(text)
                await w._guard("cookie", w.check_cookie)
                extra.append(w.cookie_inbox["result"])
                assert not (q / P.COOKIE_INBOX).exists()

            def broken_save(*a, **k):
                raise OSError(28, "No space left on device")
            monkeypatch.setattr(bridge.cookies, "save", broken_save)
            assert ext.write_cookie(FAKE_COOKIE)
            await w._guard("cookie", w.check_cookie)
            extra.append(w.cookie_inbox["result"])
            monkeypatch.undo()
            assert extra == ["unparsable", "unparsable", "save_failed"] and not (q / P.COOKIE_INBOX).exists()
            got = [e["detail"]["result"] for e in reversed(events(w.store, "w_cookie"))][-3:]
            assert got == ["unparsable", "unparsable", "save_failed"]
            h.flush()
            text_log = logf.read_text(encoding="utf-8")
            assert "Traceback" not in text_log and "tick_error" not in text_log
            assert "No space left" not in text_log
            assert not (q / P.COOKIE_INBOX).exists() and (tmp_path / "outside").exists()
            (q / P.COOKIE_INBOX).mkdir()
            for _ in range(5):
                w.check_cookie()
            assert (q / P.COOKIE_INBOX).is_dir()
            assert len([e for e in events(w.store, "w_cookie") if e["detail"]["result"] == "not_regular"]) == 3
            os.rmdir(q / P.COOKIE_INBOX)
            # 60초 정리: 9분짜리가 10분을 넘기면 지워진다
            os.utime(q / f".cookie.inbox.{'b' * 16}.tmp", (time.time() - 660, time.time() - 660))
            assert w.clean_cookie_tmp() == 1
            w.write_status()
            w.exporter.export_once()
            w.exporter.close()
            w.release()
            blobs = [logf.read_bytes(), (q / P.STATUS).read_bytes(), (w.data / "app.db").read_bytes()]
            for p in (q / P.EVENTS).iterdir():
                blobs.append(p.read_bytes())
            for wal in w.data.glob("app.db*"):
                blobs.append(wal.read_bytes())
            for b in blobs:
                assert b"fakeaut0" not in b and b"fakeses0" not in b
        finally:
            logging.getLogger().removeHandler(h)
            logging.getLogger().setLevel(old)
    run(main())


# ---- 명령 ----
def test_b14_commands(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        ext = FakeExt(w.queue)
        c0 = ext.write_cmd("reload")
        w.scan_cmds()  # Watcher 없음 → busy
        ext.collect()
        assert ext.done[c0]["code"] == "busy"
        write_cfg(w, 1)
        w.check_config()
        fw = w.watcher
        c1 = ext.write_cmd("reload")
        w.scan_cmds()
        await w.cmd_task
        c2 = ext.write_cmd("view")
        c3 = ext.write_cmd("reload", at=clk.wall() - 700)
        c4 = ext.write_cmd("test", {"kind": "pause"})
        w.scan_cmds()
        await w.cmd_task
        fw.command_result = {"ok": True}
        c5 = ext.write_cmd("shot")
        w.scan_cmds()
        await w.cmd_task
        ext.collect()
        assert ext.done[c1]["code"] == "not_watching" and ext.done[c2]["code"] == "done" and fw.views == 1
        assert ext.done[c3]["code"] == "expired" and ext.done[c4]["code"] == "dev_only"
        assert ext.done[c5]["ok"] is False and ext.done[c5]["code"] == "error"
        assert ext.done[c5]["msg"] == "no_shot"
        (w.data / "state" / "live.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 10)
        c6 = ext.write_cmd("shot")
        w.scan_cmds()
        await w.cmd_task
        assert ext.shot().startswith(b"\x89PNG")
        cookies.save(w.data, {"NID_AUT": "a", "NID_SES": "b"}, None, "json-object")
        c7 = ext.write_cmd("cookie_clear")
        w.scan_cmds()
        await w.cmd_task
        ext.collect()
        assert ext.done[c6]["code"] == "done" and ext.done[c7]["code"] == "done"
        assert not cookies.store_path(w.data).exists() and fw.cookie_changes == 1
        # 깨진 파일(이름은 맞음) → 지우고 done 없음. 이름이 안 맞는 항목은 남는다. 이름 맞는 폴더는 무시(로그 한 번)
        cmd = w.queue / P.CMD
        (cmd / ("1" * 32 + ".json")).write_text("{broken")
        (cmd / "x.json").write_text("{}")
        (cmd / ("2" * 32 + ".json")).mkdir()
        P.write_json(w.dirs[P.CMD], "3" * 32 + ".json", {"id": "4" * 32, "name": "reload", "args": {}, "at": clk.wall()},
                     P.CMD_MAX)
        for _ in range(3):
            w.scan_cmds()
        ext.collect()
        assert not (cmd / ("1" * 32 + ".json")).exists() and "1" * 32 not in ext.done
        assert not (cmd / ("3" * 32 + ".json")).exists() and "3" * 32 not in ext.done
        assert (cmd / "x.json").exists() and (cmd / ("2" * 32 + ".json")).is_dir()
        assert w.status_doc()["errors"] == ["not_regular"]
        # 17개 → 16개만 처리(Watcher가 없을 때 busy로 끝나는 경로). 이름 맞는 폴더도 한 자리를 차지하므로 먼저 치운다
        os.rmdir(cmd / ("2" * 32 + ".json"))
        w.watcher = None
        ids = [ext.write_cmd("reload") for _ in range(17)]
        w.scan_cmds()
        ext.collect()
        assert sum(1 for i in ids if i in ext.done) == 16
        w.scan_cmds()
        ext.collect()
        assert all(i in ext.done for i in ids)
        w.watcher = fw
        # cmd-done 64개 상한: 확장이 비우지 않으면 더 쓰지 않는다. 명령은 지우고 status에 버린 수를 센다
        assert not os.listdir(w.queue / P.CMD_DONE)  # collect가 지웠다
        for i in range(P.CMD_DONE_FILES_MAX):
            (w.queue / P.CMD_DONE / f"{i:032x}.json").write_text("{}")
        assert w.status_doc()["cmd_done_dropped"] == 0
        bad = [ext.write_cmd("reload", at=clk.wall() - 700) for _ in range(5)]
        fw.command_result = {"ok": True}
        good = ext.write_cmd("view")
        w.scan_cmds()
        await w.cmd_task
        assert len(os.listdir(w.queue / P.CMD_DONE)) == P.CMD_DONE_FILES_MAX
        assert not [n for n in os.listdir(cmd) if n[:-5] in bad + [good]] and fw.views == 2
        s = w.status_doc()
        assert s["cmd_done_dropped"] == 6 and "cmd_done_full" in s["errors"]
        for n in os.listdir(w.queue / P.CMD_DONE)[:3]:
            os.unlink(w.queue / P.CMD_DONE / n)
        c8 = ext.write_cmd("view")
        w.scan_cmds()
        await w.cmd_task
        assert (w.queue / P.CMD_DONE / f"{c8}.json").exists()
        s = w.status_doc()
        assert s["cmd_done_dropped"] == 6 and "cmd_done_full" not in s["errors"]
        w.release()
    run(main())



@pytest.mark.parametrize("failure", ["oversized", "io", "protocol"])
def test_shot_copy_failure_reports_error_and_releases_command(tmp_path, monkeypatch, failure):
    async def main():
        w, _ = mk(tmp_path)
        w.open()
        try:
            ext = FakeExt(w.queue)
            write_cfg(w, 1)
            w.check_config()
            w.watcher.command_result = {"ok": True}
            old = W.PNG_MAGIC + b"old"
            (w.queue / P.SHOT).write_bytes(old)
            live = w.data / "state" / "live.png"
            live.write_bytes(W.PNG_MAGIC + b"x" * (P.SHOT_MAX if failure == "oversized" else 1))
            write_bytes = P.write_bytes

            def write(fd, name, body, limit):
                if name == P.SHOT:
                    if failure == "io":
                        raise OSError("injected queue write failure")
                    raise P.ProtocolError("injected queue validation failure")
                return write_bytes(fd, name, body, limit)

            with monkeypatch.context() as patch:
                if failure != "oversized":
                    patch.setattr(P, "write_bytes", write)
                cid = ext.write_cmd("shot")
                w.scan_cmds()
                await w.cmd_task
            ext.collect()
            result = ext.done[cid]
            assert result["ok"] is False and result["code"] == "error"
            assert ext.shot() == old and w.cmd_running is None

            live.write_bytes(W.PNG_MAGIC + b"new")
            cid = ext.write_cmd("shot")
            w.scan_cmds()
            await w.cmd_task
            ext.collect()
            assert ext.done[cid]["ok"] is True and ext.shot() == live.read_bytes()
        finally:
            w.release()

    run(main())


def test_b14_dev_test_command(tmp_path):
    async def main():
        w, _ = mk(tmp_path, dev=True)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        w.watcher.command_result = {"ok": True}
        ext = FakeExt(w.queue)
        c = ext.write_cmd("test", {"kind": "mark", "label": "a"})
        w.scan_cmds()
        await w.cmd_task
        ext.collect()
        assert ext.done[c]["code"] == "done" and w.watcher.commands == [("test", {"kind": "mark", "label": "a"})]
        assert "test" in ext.hello()["commands"]
        w.release()
    run(main())


# ---- 쉬기 ----
def hold_events(w):
    return [(e["detail"]["what"], e["detail"].get("why")) for e in reversed(events(w.store, "w_worker"))
            if e["detail"]["what"] in ("hold_on", "hold_off")]


def test_b15_user_hold(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        ext = FakeExt(w.queue, clock=clk.wall)
        # (8) 설정 대기 중에 받은 값 → Watcher를 만들 때 건다
        until = int(clk.wall()) + 3600
        ext.write_busy({"until": until, "reason": "user"})
        w.read_busy()
        assert w.hold["until"] == until and w.watcher is None
        write_cfg(w, 1)
        w.check_config()
        fw = w.watcher
        assert fw.started_with_hold == P.hold_label(until)
        await asyncio.sleep(0.01)
        s = w.status_doc()
        assert s["hold_reason"] == P.hold_label(until) and s["busy"]["user_hold"]["active"] is True
        assert s["busy"]["user_hold"]["released"] is True and s["busy"]["user_hold"]["source"] == "busy"
        # (4) 명시 해제
        ext.write_busy(None)
        w.read_busy()
        assert w.hold is None and fw.external_hold is None
        assert not (w.data / "state" / "worker-hold.json").exists()
        # (1) 1·2·4시간
        for hours in (1, 2, 4):
            u = int(clk.wall()) + hours * 3600
            ext.write_busy({"until": u, "reason": "user"})
            w.read_busy()
            assert fw.external_hold == P.hold_label(u)
        # (6) 줄이기 → 문구가 바뀌어 다시 건다
        u = int(clk.wall()) + 1800
        ext.write_busy({"until": u, "reason": "user"})
        w.read_busy()
        assert fw.holds[-1] == P.hold_label(u)
        # (5) 유지 네 경우
        ext.write_busy({"until": int(clk.wall()) + 5 * 3600, "reason": "user"})
        w.read_busy()
        assert fw.external_hold == P.hold_label(u) and w.status_doc()["busy"]["hold_error"] == "range"
        ext.write_busy({"until": int(clk.wall()) - 5, "reason": "user"})
        w.read_busy()
        assert w.status_doc()["busy"]["hold_error"] == "past"
        ext.write_busy({"until": "2030-01-01T00:00:00", "reason": "user"})
        w.read_busy()
        assert w.status_doc()["busy"]["hold_error"] == "type" and w.hold is not None
        seq = w.hold["seq"]  # hold를 받은 busy.json의 seq
        P.write_json(w.root_fd, P.BUSY, {"seq": seq, "user_hold": None}, P.BUSY_MAX)  # seq 그대로(심장박동 끊김)
        w.read_busy()
        assert w.hold is not None
        ext.write_raw(P.BUSY, b"{broken")
        w.read_busy()
        os.unlink(w.queue / P.BUSY)
        w.read_busy()
        assert w.hold is not None and fw.external_hold == P.hold_label(u)
        # (2) 만료(벽시계)
        clk.step(1801)
        w.check_hold_expiry()
        assert w.hold is None and fw.external_hold is None
        assert not (w.data / "state" / "worker-hold.json").exists()
        # (3) 벽시계를 3시간 뒤로 돌려도 monotonic 기준으로 만료된다
        u = int(clk.wall()) + 600
        ext.write_busy({"until": u, "reason": "user"})
        w.read_busy()
        clk.t -= 3 * 3600
        clk.m += 601
        w.check_hold_expiry()
        assert w.hold is None
        # 같은 busy.json(seq 그대로)을 다시 읽어도 만료된 until을 다시 걸지 않는다(벽시계로는 아직 미래)
        w.read_busy()
        assert w.hold is None and fw.external_hold is None and w.status_doc()["busy"]["hold_error"] == "past"
        clk.t += 3 * 3600
        ev = hold_events(w)
        assert ev[-1] == ("hold_off", "expired") and ("hold_off", "cleared") in ev
        logs = [e for e in ev if e[0] == "hold_on"]
        assert len(logs) == 6  # 대기 중 1 + 1·2·4시간 3 + 줄이기 1 + monotonic 1
        w.release()
    run(main())


def test_b15_restart_cached_and_ext_restart(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        ext = FakeExt(w.queue, clock=clk.wall)
        until = int(clk.wall()) + 3600
        ext.write_busy({"until": until, "reason": "user"})
        w.read_busy()
        assert (w.data / "state" / "worker-hold.json").exists()
        await w.shutdown()
        os.unlink(w.queue / P.BUSY)
        # (7) 재기동: busy 없음 + 만료 전 worker-hold.json → start() 전에 다시 건다
        w2, _ = mk(tmp_path, clock=clk)
        w2.open()
        assert w2.watcher.started_with_hold == P.hold_label(until) and w2.hold["source"] == "cached"
        assert w2.status_doc()["busy"]["user_hold"]["until_epoch"] == until
        # 재기동 직후 첫 busy.json에 user_hold가 없어도 seq가 바뀌기 전에는 풀지 않는다
        ext.write_busy(None)
        w2.read_busy()
        assert w2.hold is not None
        ext.write_busy(None)
        w2.read_busy()
        assert w2.hold is None
        # (10) 확장 재시작: seq가 작아진 busy의 null도 해제. 같은 until을 다시 실으면 hold_on이 다시 남지 않는다
        until = int(clk.wall()) + 7200
        ext.write_busy({"until": until, "reason": "user"}, seq=50)
        w2.read_busy()
        n_on = len([e for e in hold_events(w2) if e[0] == "hold_on"])
        ext.write_busy({"until": until, "reason": "user"}, seq=0)
        w2.read_busy()
        assert len([e for e in hold_events(w2) if e[0] == "hold_on"]) == n_on and w2.hold is not None
        ext.write_busy(None, seq=1)
        w2.read_busy()
        assert w2.hold is None
        await w2.shutdown()
        # 만료 뒤 worker-hold.json은 무시하고 지운다
        export.write_private(w.data / "state" / "worker-hold.json", {"until_epoch": int(clk.wall()) - 10,
                                                                    "accepted_at": clk.wall() - 100})
        w3, _ = mk(tmp_path, clock=clk)
        w3.open()
        assert w3.hold is None and not (w.data / "state" / "worker-hold.json").exists()
        await w3.shutdown()
    run(main())


def test_b15_wait_released_timeout(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        w.watcher.release = False
        ext = FakeExt(w.queue, clock=clk.wall)
        ext.write_busy({"until": int(clk.wall()) + 600, "reason": "user"})
        w.read_busy()
        assert w.status_doc()["busy"]["user_hold"]["released"] is None
        await asyncio.sleep(0.01)
        assert w.status_doc()["busy"]["user_hold"]["released"] is False
        w.release()
    run(main())


def test_b15_released_waits_for_paused_state(tmp_path):
    """시청 핵심 launch가 남은 Chrome을 끄고 2초 쉬는 사이(chrome_busy 0, Chrome 없음) wait_released가 곧바로 True를
    돌려줘도, 시청기 상태가 우리 쉬기 문구의 PAUSED가 되기 전에는 released를 true로 두지 않는다."""
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        fw = w.watcher
        fw.auto_pause = False
        fw.state = "WATCHING"
        ext = FakeExt(w.queue, clock=clk.wall)
        until = int(clk.wall()) + 600
        ext.write_busy({"until": until, "reason": "user"})
        w.read_busy()
        await asyncio.sleep(0.05)
        assert w.status_doc()["busy"]["user_hold"]["released"] is None
        fw.state, fw.detail = "PAUSED", "사용자가 멈춤"  # 다른 사유의 PAUSED(예: 직전 멈춤의 남은 상태)
        await asyncio.sleep(0.7)
        assert w.status_doc()["busy"]["user_hold"]["released"] is None
        fw.cycle_hold()
        for _ in range(40):
            await asyncio.sleep(0.05)
            if w.status_doc()["busy"]["user_hold"]["released"] is not None:
                break
        assert w.status_doc()["busy"]["user_hold"]["released"] is True
        # 늘리기: 문구가 바뀌면 새 문구의 PAUSED를 다시 기다린다
        u2 = until + 1800
        ext.write_busy({"until": u2, "reason": "user"})
        w.read_busy()
        await asyncio.sleep(0.05)
        assert w.status_doc()["busy"]["user_hold"]["released"] is None
        fw.cycle_hold()
        for _ in range(40):
            await asyncio.sleep(0.05)
            if w.status_doc()["busy"]["user_hold"]["released"] is not None:
                break
        assert w.status_doc()["busy"]["user_hold"]["released"] is True
        # 사용자 멈춤(config paused)이 먼저 걸려 있으면 시청 핵심은 그 문구로 PAUSED에 머문다 → 그것도 비킨 것이다
        write_cfg(w, 2, paused=True)
        w.check_config()
        fw.state, fw.detail = "PAUSED", "사용자가 멈춤"
        ext.write_busy({"until": u2 + 600, "reason": "user"})
        w.read_busy()
        for _ in range(40):
            await asyncio.sleep(0.05)
            if w.status_doc()["busy"]["user_hold"]["released"] is not None:
                break
        assert w.status_doc()["busy"]["user_hold"]["released"] is True
        await w.shutdown()
    run(main())


def test_b15_procs_start_before_watcher(tmp_path):
    """6 procs.start(pulseaudio·Xvfb) → 10 Watcher 생성·start. 보관한 설정으로 open() 안에서 Watcher가
    만들어지는 재기동 경로에서도 순서를 지킨다."""
    order = []

    class Procs:
        def start(self):
            order.append("procs")

        def check(self):
            return []

        def stop(self):
            order.append("procs_stop")

    class OrderWatcher(FakeWatcher):
        def start(self):
            order.append("watcher")
            super().start()

    async def main():
        w, clk = mk(tmp_path, factory=OrderWatcher)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        await w.shutdown()
        os.unlink(w.queue / P.CONFIG)  # 녹화기가 내려가 있는 재기동: 보관한 설정(cached)으로 open() 안에서 띄운다
        order.clear()
        w2, _ = mk(tmp_path, clock=clk, factory=OrderWatcher, procs=Procs())
        w2.chrome_version_fn = lambda: "158.0.0.0"
        task = asyncio.get_running_loop().create_task(w2.run())
        for _ in range(50):
            await asyncio.sleep(0.02)
            if "watcher" in order and "procs" in order:
                break
        source = w2.cfg_source
        w2.close()
        await task
        assert order[:2] == ["procs", "watcher"] and order[-1] == "procs_stop" and source == "cached"
    run(main())


def test_b16_ext_heartbeat_stale(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        write_cfg(w, 1)
        w.check_config()
        ext = FakeExt(w.queue, clock=clk.wall)
        assert w.status_doc()["busy"]["ext_alive"] is False  # 처음 보기 전에는 inf
        ext.write_busy()
        w.read_busy()
        assert w.status_doc()["busy"]["ext_alive"] is True
        u = int(clk.wall()) + 90
        ext.write_busy({"until": u, "reason": "user"})
        w.read_busy()
        clk.step(31)
        w.read_busy()
        s = w.status_doc()
        assert s["busy"]["ext_alive"] is False and s["phase"] == "running" and s["hold_reason"] == P.hold_label(u)
        clk.step(60)
        w.read_busy()
        w.check_hold_expiry()
        assert w.hold is None and w.watcher.external_hold is None and w.phase == "running"
        w.release()
    run(main())


# ---- 잠금, 샌드박스 끔, 프록시 환경 ----
def test_b17_lock(tmp_path):
    async def main():
        w, _ = mk(tmp_path)
        w.open()
        w2, _ = mk(tmp_path)
        with pytest.raises(W.WorkerExit) as e:
            w2.open()
        assert e.value.code == 3
        w.release()
        other = tmp_path / "other"
        other.mkdir()
        w3 = W.Worker(other / "q", tmp_path / "data", watcher_factory=FakeWatcher, chrome_version=None)
        (other / "q").mkdir(mode=0o700)
        w4, _ = mk(tmp_path)
        w4.open()
        with pytest.raises(W.WorkerExit) as e:  # 같은 데이터 폴더, 다른 큐
            w3.open()
        assert e.value.code == 3
        w4.release()
    run(main())


def proxy_env(**over):
    env = {"HTTPS_PROXY": "http://ssalmuk-proxy:3128", "https_proxy": "http://ssalmuk-proxy:3128"}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def test_sandbox_hint_matches_this_worker():
    """샌드박스 안내는 이 작업기의 파일 이름·실행 방법을 말한다. 작업기가 거부하는 CHROME_SANDBOX=0은 권하지 않는다."""
    from chzzk_log_ssalmuk import browser
    from ssalmuk_worker import worker as W

    saved = browser.SANDBOX_HINT, browser.SandboxError.__init__.__defaults__
    try:
        W.set_sandbox_hint()
        for text in (browser.SANDBOX_HINT, str(browser.SandboxError()), str(browser.SandboxInactive("x"))):
            assert "chrome-docker.json" in text and "CHROME_SANDBOX=0" not in text
    finally:
        browser.SANDBOX_HINT, browser.SandboxError.__init__.__defaults__ = saved


def test_b18_sandbox_off_refused(capsys):
    for v in ("0", "false", "no", "off", " OFF "):
        assert entry.main([], proxy_env(CHROME_SANDBOX=v), POLICY) == 2
    assert entry.preflight(proxy_env(SSALMUK_ACCOUNT="sub"), POLICY) == (2, "account")
    assert entry.preflight(proxy_env(), POLICY) == (0, "ok")


@pytest.mark.parametrize("env, code", [
    (proxy_env(HTTPS_PROXY=None), "proxy_env:https_missing"),
    (proxy_env(https_proxy="http://other:3128"), "proxy_env:https_mismatch"),
    (proxy_env(HTTPS_PROXY="http://u:p@ssalmuk-proxy:3128", https_proxy="http://u:p@ssalmuk-proxy:3128"),
     "proxy_env:https_form"),
    (proxy_env(HTTPS_PROXY="http://ssalmuk-proxy:3128/x", https_proxy="http://ssalmuk-proxy:3128/x"),
     "proxy_env:https_form"),
    (proxy_env(HTTP_PROXY="http://ssalmuk-proxy:3128"), "proxy_env:http_proxy_set"),
    (proxy_env(http_proxy="http://ssalmuk-proxy:3128"), "proxy_env:http_proxy_set"),
    (proxy_env(ALL_PROXY="http://ssalmuk-proxy:3128"), "proxy_env:all_proxy_set"),
    (proxy_env(all_proxy="socks5://x:1"), "proxy_env:all_proxy_set"),
    (proxy_env(NO_PROXY="127.0.0.1"), "proxy_env:no_proxy_set"),
    (proxy_env(no_proxy="localhost"), "proxy_env:no_proxy_set"),
])
def test_b19_netenv_env(env, code, capsys):
    assert netenv.check(env, POLICY) == (False, code)
    assert entry.main([], env, POLICY) == 2
    err = capsys.readouterr().err
    assert code in err and "ssalmuk-proxy:3128" not in err and "u:p" not in err


def test_b19_netenv_policy(tmp_path):
    assert netenv.check(proxy_env(), POLICY) == (True, "ok")
    assert netenv.check(proxy_env(), tmp_path / "none.json") == (False, "proxy_env:policy_missing")
    p = tmp_path / "p.json"
    for pol, code in (({"ProxySettings": {"ProxyMode": "direct"}}, "proxy_env:policy_mode"),
                      ({"ProxySettings": {"ProxyMode": "fixed_servers", "ProxyServer": "other:3128"}},
                       "proxy_env:policy_server"),
                      ({"ProxySettings": {"ProxyMode": "fixed_servers", "ProxyServer": "ssalmuk-proxy:3129"}},
                       "proxy_env:policy_server")):
        p.write_text(json.dumps(pol))
        assert netenv.check(proxy_env(), p) == (False, code)
    os.unlink(p)
    os.symlink(POLICY, p)
    assert netenv.check(proxy_env(), p) == (False, "proxy_env:policy_missing")  # 링크는 따라가지 않는다


# ---- 정책 파일 꼴 ----
def test_b20_chrome_policy_shape():
    pol = json.loads(POLICY.read_text())
    assert pol["ProxySettings"] == {"ProxyMode": "fixed_servers", "ProxyServer": "ssalmuk-proxy:3128"}
    assert pol["URLBlocklist"] and all(isinstance(x, str) for x in pol["URLBlocklist"])
    assert pol["QuicAllowed"] is False and pol["WebRtcIPHandling"] == "disable_non_proxied_udp"
    assert netenv.policy_summary(POLICY) == {"present": True, "proxy_mode": "fixed_servers",
                                             "blocklist": len(pol["URLBlocklist"]), "quic_allowed": False}


# ---- 그 밖: health, procs, 진입점·점검 모듈 import ----
def test_health(tmp_path):
    q = tmp_path / "q"
    q.mkdir(mode=0o700)
    assert not health.check(str(q))
    root = P.open_root(q)
    P.write_json(root, P.STATUS, {"seq": 1}, P.STATUS_MAX)
    os.close(root)
    assert health.check(str(q))
    assert not health.check(str(q), now=time.time() + 120)
    os.unlink(q / P.STATUS)
    (tmp_path / "s").write_text("{}")
    os.symlink(tmp_path / "s", q / P.STATUS)
    assert not health.check(str(q))


def test_procs_restart_after_10s():
    t = [0.0]
    started = []

    class P1:
        def __init__(self, argv, **kw):
            started.append(argv[0])
            self.pid, self.returncode = 0, None

        def poll(self):
            return self.returncode

    pr = procs.Procs(xvfb=True, mono=lambda: t[0], spawn=P1)
    pr.start()
    assert started == ["pulseaudio", "Xvfb"]
    pr.procs["pulseaudio"].returncode = 1
    assert pr.check() == []
    t[0] = 9
    assert pr.check() == []
    t[0] = 10.5
    assert pr.check() == ["pulseaudio"] and started[-1] == "pulseaudio"
    assert procs.PULSE[-1] == "--load=module-native-protocol-unix socket=/tmp/pulse/native auth-anonymous=1"


def test_entry_modules_import(tmp_path):
    import importlib
    for name in ("ssalmuk_worker.selfcheck", "ssalmuk_worker.__main__", "ssalmuk_worker.health"):
        importlib.import_module(name)
    from ssalmuk_worker import selfcheck
    out = {"sandbox": {"active": True}, "proc": {k: {"CapEff": "0" * 16, "CapBnd": "0000000000040000", "NoNewPrivs": "1",
                                                     "Uid": "1000"} for k in ("self", "chrome", "renderer")},
           "write": {"root": "EROFS", "home": "ok:1000", "data": "ok:1000", "watchq": "ok:1000"},
           "chrome_left": False, "netenv": {"ok": True}}
    assert selfcheck.judge(out) == []
    out["proc"]["renderer"]["CapEff"] = "00000000a80425fb"
    out["write"]["root"] = "writable"
    assert selfcheck.judge(out) == ["capeff:renderer", "root_writable"]
    out["proc"]["renderer"]["CapEff"], out["write"]["root"] = "0" * 16, "EROFS"
    out["proc"]["self"].update(CapBnd="0" * 16, Uid="10001")  # Docker: cap_drop ALL, 녹화기와 같은 사용자
    assert selfcheck.judge(out) == []
    out["proc"]["self"].update(CapBnd="0000000000200000", Uid="0")
    assert selfcheck.judge(out) == ["capbnd", "uid"]
    W.prepare_runtime_dirs(tmp_path)
    assert all(stat.S_IMODE((tmp_path / n).stat().st_mode) == 0o700 for n in ("home", "xdg", "pulse"))
    assert entry.settings({"SSALMUK_MODE": "xvfb"})["mode"] == "headless"
    assert entry.settings({"SSALMUK_MODE": "xvfb", "SSALMUK_DEV": "1"})["mode"] == "xvfb"


# ---- 한 프로세스 왕복: 작업기(가짜 Watcher) ↔ 가짜 확장 ----
def test_inprocess_roundtrip(tmp_path):
    async def main():
        w, clk = mk(tmp_path)
        w.open()
        ext = FakeExt(w.queue, clock=clk.wall)

        async def tick(n=1):
            for _ in range(n):
                clk.step(1)
                await w.tick()
                await asyncio.sleep(0)
            ext.collect()

        await tick()
        h = ext.hello()
        assert h["version"] == P.VERSION and h["boot"] == w.boot and "test" not in h["commands"]
        s0 = ext.status()["seq"]
        await tick(5)
        assert ext.status()["phase"] == "waiting_config" and ext.status()["seq"] > s0
        ext.write_config(1, channels=[{"id": CH, "name": ""}])
        await tick(5)
        assert ext.status()["config"]["rev"] == 1 and ext.status()["phase"] == "running"
        ext.write_raw(P.CONFIG, json.dumps({"version": P.VERSION, "rev": 2, "account": "main", "paused": "false"}).encode())
        await tick(5)
        assert ext.status()["config"]["error"] == "type:paused" and ext.status()["config"]["rev"] == 1
        ext.write_config(2, channels=[{"id": CH, "name": ""}], paused=True)
        await tick(5)
        assert ext.status()["config"]["rev"] == 2 and ext.status()["state"] == "PAUSED"
        c1, c2 = ext.write_cmd("reload"), ext.write_cmd("view")
        await tick(3)
        assert ext.done[c1]["code"] == "not_watching" and ext.done[c2]["code"] == "done"
        assert ext.write_cookie(FAKE_COOKIE)
        await tick(5)
        assert ext.status()["cookie"]["inbox"]["result"] == "ok" and ext.status()["cookie"]["present"] is True
        until = int(clk.wall()) + 60
        ext.write_busy({"until": until, "reason": "user"})
        await tick(5)
        st = ext.status()
        assert st["hold_reason"] == P.hold_label(until) and st["busy"]["user_hold"]["released"] is True
        await tick(60)
        assert ext.status()["hold_reason"] is None and ext.status()["busy"]["user_hold"] is None
        until = int(clk.wall()) + 3600
        ext.write_busy({"until": until, "reason": "user"})
        await tick(6)
        whats = [e["d"]["what"] for e in ext.worker_events()]
        assert {"start", "config_applied", "config_rejected", "hold_on", "hold_off"} <= set(whats)
        assert any(e["type"] == "cookie" and e["d"]["result"] == "ok" for e in ext.events)
        seqs = [e["seq"] for e in ext.events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        boot1, n_events = w.boot, len(ext.events)
        await w.shutdown()
        ext.collect()
        assert ext.worker_events("stop")
        assert not [n for d in (P.EVENTS, P.BALANCES, P.DAILY, P.CMD_DONE) for n in os.listdir(w.queue / d)
                    if n.startswith(".")]
        # 다시 띄움(확장이 없는 재기동: busy 지움)
        os.unlink(w.queue / P.BUSY)
        state = ext.state()
        ext.close()
        (w.data / "state" / "worker-export.json").unlink()  # 커서를 잃어도 옛 사건은 걸러진다
        w2, _ = mk(tmp_path, clock=clk)
        w2.open()
        ext2 = FakeExt(w2.queue, state=state, clock=clk.wall)
        for _ in range(12):
            clk.step(1)
            await w2.tick()
            await asyncio.sleep(0)
        ext2.collect()
        st = ext2.status()
        assert ext2.hello()["boot"] != boot1 and st["config"]["source"] == "queue" and st["config"]["rev"] == 2
        assert st["busy"]["user_hold"]["source"] == "cached" and st["busy"]["user_hold"]["until_epoch"] == until
        assert ext2.dropped["dup"] >= n_events - 1
        assert all(e["boot"] == w2.boot for e in ext2.events)
        ext2.write_busy(None)
        for _ in range(3):
            clk.step(1)
            await w2.tick()
        ext2.write_busy(None)
        for _ in range(3):
            clk.step(1)
            await w2.tick()
        assert w2.hold is None
        await w2.shutdown()
        ext2.close()
    run(main())


# ---- 묶음 재현·Dockerfile 꼴(실제 트리) ----
DF_WORKER = ROOT / "Dockerfile.ssalmuk"
DF_PROXY = ROOT / "Dockerfile.ssalmuk-proxy"
SQUID = ROOT / "ssalmuk_proxy" / "squid.conf"


def _arg(text: str, name: str) -> list[str]:
    import re
    return re.findall(rf"^ARG {name}=(.*)$", text, re.M)


def test_b11_core_source_matches_pinned_hash():
    """Dockerfile.ssalmuk이 빌드 때 보는 폴더 해시·판이 실제 소스와 같다."""
    import hashlib
    df = DF_WORKER.read_text()
    files = sorted((p for p in CORE.rglob("*") if p.is_file() and "__pycache__" not in p.parts),
                   key=lambda p: ("./" + p.relative_to(CORE).as_posix()).encode())
    lines = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(CORE).as_posix()}\n" for p in files)
    assert _arg(df, "SSALMUK_CORE_SHA256") == [hashlib.sha256(lines.encode()).hexdigest()]
    assert _arg(df, "SSALMUK_CORE_VERSION") == [chzzk_log_ssalmuk.__version__]
    names = {p.name for p in files}
    assert {"LICENSE", "requirements-core.lock", "watcher.py"} <= names
    assert not names & {"web.py", "auth.py", "vncproxy.py", "poc.py"}  # 관리 화면·VNC·시험 실행기는 넣지 않는다


def test_b11_dockerfile_shape():
    import re
    df = DF_WORKER.read_text()
    main_df = (ROOT / "Dockerfile").read_text()
    (img,) = _arg(main_df, "PYTHON_IMAGE")
    assert _arg(df, "PYTHON_IMAGE") == [img] and "@sha256:" in img
    installs = [ln for ln in re.split(r"\\\n", df) if "apt-get install" in ln or "pip install" in ln]
    assert installs and not any(re.search(r"x11vnc|novnc|supervisor|fastapi|uvicorn", ln) for ln in installs)
    assert re.search(r"^USER 1000:1000$", df, re.M)
    assert re.findall(r"^ENTRYPOINT (.*)$", df, re.M) == ['["tini", "--", "python", "-m", "ssalmuk_worker"]']
    assert not re.search(r"^CMD ", df, re.M)
    assert "--require-hashes" in df and "pip check" in df
    for mod in ("live_recorder", "reencode_worker", "fastapi", "uvicorn", "chzzk_log_ssalmuk.web"):
        assert f'! PYTHONPATH=/opt/ssalmuk/lib python -c "import {mod}"' in df, mod
    assert "/etc/opt/chrome/policies/managed/ssalmuk.json" in df and "/opt/ssalmuk/chrome-version.txt" in df


# ---- 거름 프록시 설정·이미지 꼴 ----
def _squid_lines() -> list[str]:
    return [ln.strip() for ln in SQUID.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def test_b20_squid_conf_shape():
    lines = _squid_lines()
    text = SQUID.read_text()
    assert "ffff" not in text.lower()
    (blocked,) = [ln.split()[3:] for ln in lines if ln.startswith("acl blocked_dst dst ")]
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10",
                "0.0.0.0/8", "::/96", "fc00::/7", "fe80::/10", "2001::/32"):
        assert net in blocked, net
    assert "::1" not in blocked and "::/128" not in blocked
    assert "max_filedescriptors 4096" in lines and "shutdown_lifetime 2 seconds" in lines
    access = [ln for ln in lines if ln.startswith("http_access ")]
    assert access.index("http_access deny blocked_dst") < access.index("http_access allow clients")
    assert access[-1] == "http_access deny all"
    assert "http_access deny CONNECT !tls_port" in access and "http_access deny !web_ports" in access
    ports = {ln.split()[1]: ln.split()[3:] for ln in lines if ln.startswith("acl ") and ln.split()[2] == "port"}
    assert ports == {"web_ports": ["80", "443"], "tls_port": ["443"]}
    fmt = [ln for ln in lines if ln.startswith("logformat ")]
    assert fmt and not any(code in " ".join(fmt) for code in ("%>ru", "%>rp", "%>h", "%>ha", "%ru"))
    assert "access_log stdio:/dev/stdout logformat=hostonly" in lines and "cache deny all" in lines
    assert not any("#" in ln for ln in lines)  # 줄 끝 주석 없음(squid는 받지 않는다)


def test_b20_proxy_dockerfile_shape():
    import re
    px, wk = DF_PROXY.read_text(), DF_WORKER.read_text()
    assert _arg(px, "PYTHON_IMAGE") == _arg(wk, "PYTHON_IMAGE")
    (user,) = re.findall(r"^USER (.*)$", px, re.M)
    assert user.split(":")[0] not in ("root", "0")
    assert "parse_check.sh /etc/squid/squid.conf" in px
    chk = (ROOT / "ssalmuk_proxy" / "parse_check.sh").read_text()
    assert "is a subnetwork of" in chk and "is ignored" in chk and "HTTP requires the use of Via" in chk
    assert re.search(r"^COPY ssalmuk_proxy/squid.conf /etc/squid/squid.conf$", px, re.M)
    assert not re.search(r"^COPY ssalmuk_proxy/compose", px, re.M) and not re.search(r"^COPY ssalmuk_proxy/? ", px, re.M)


def test_worker_live_hints_roundtrip_and_freshness(tmp_path):
    """작업기가 hello.features=['live_hint']를 쓰고, busy.live를 읽어 신선한 힌트(<=150s)만 Watcher에 넘긴다."""
    async def main():
        w, clk = mk(tmp_path)
        clk.t = 1_800_000_000.0
        w.open()
        w.write_hello()
        hello = P.read_json(w.root_fd, P.HELLO, P.HELLO_MAX)
        assert hello["features"] == ["live_hint"]

        fresh_id, stale_id = "a" * 32, "b" * 32
        P.write_json(w.root_fd, P.BUSY, {
            "seq": 1, "recording": [], "policy": "watch", "user_hold": None,
            "live": {
                fresh_id: {"open": True, "at": int(clk.t) - 60},
                stale_id: {"open": False, "at": int(clk.t) - 151},
                "bad": {"open": True, "at": int(clk.t)},
            },
        }, P.BUSY_MAX)
        w.read_busy()
        assert w.live_hint_for(fresh_id) == {"open": True, "at": int(clk.t) - 60}
        assert w.live_hint_for(stale_id) is None
        doc = w.status_doc()
        assert doc["busy"]["live_hints"] == 1

        write_cfg(w, 1)
        w.check_config()
        assert w.watcher is not None
        assert w.watcher.live_hint is not None
        assert w.watcher.live_hint(fresh_id) == {"open": True, "at": int(clk.t) - 60}
        w.release()
    run(main())
