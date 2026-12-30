import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from chat_worker import __main__ as worker_main
from chat_worker import fleet as fleet_mod
from chat_worker import chzzk, protocol
from live_recorder.platforms.chzzk.chat import control


class Log:
    def __init__(self):
        self.rows = []

    def warning(self, msg, extra=None):
        self.rows.append(("warning", msg, extra))

    def info(self, msg, extra=None):
        self.rows.append(("info", msg, extra))


@pytest.fixture
def queue(tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    return q


def write_status(queue, **kw):
    data = dict(version=1, state="running", channels={})
    data.update(kw)
    (queue / "status.json").write_text(json.dumps(data))


def test_safe_status_problems(queue):
    s = control.safe_status(queue)
    assert (s["problem"], s["online"], s["age"]) == ("missing", False, None)
    (queue / "status.json").write_text("{broken")
    assert control.safe_status(queue)["problem"] == "invalid"
    (queue / "status.json").write_text(json.dumps(dict(state="running")))
    assert control.safe_status(queue)["problem"] == "schema"
    write_status(queue)
    s = control.safe_status(queue)
    assert (s["problem"], s["age"], s["online"]) == ("no_at", None, False)
    write_status(queue, at=int(time.time()) - 400)
    s = control.safe_status(queue)
    assert s["problem"] == "stale" and s["age"] in (400, 401) and not s["online"]
    write_status(queue, at=int(time.time()) + 60)
    assert control.safe_status(queue)["problem"] == "future"
    write_status(queue, at=int(time.time()))
    s = control.safe_status(queue)
    assert s["problem"] is None and s["online"] and s["age"] in (0, 1)
    assert {"online", "channels", "waiting", "storage", "events"} <= set(s)


def test_safe_status_os_error(queue):
    (queue / "status.json").mkdir()
    problem = control.safe_status(queue)["problem"]
    assert problem.startswith("os:") or problem == "invalid"
    (queue / "status.json").rmdir()
    (queue / "real").write_text("{}")
    os.symlink(queue / "real", queue / "status.json")
    assert control.safe_status(queue)["problem"].startswith("os:")


def make_control(tmp_path, queue, monkeypatch, log, notes):
    monkeypatch.setenv("CHAT_WORKER_QUEUE", str(queue))
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()

    def notify(*args, **kw):
        notes.append(kw.get("key"))
        return "queued"
    ctx = SimpleNamespace(cfg=SimpleNamespace(data_dir=tmp_path), data_dir=settings_dir,
                          store=SimpleNamespace(list_channels=lambda: []), live_states=lambda _: {},
                          notify=notify, log=log)
    manager = control.Control(ctx)
    manager.load()
    return manager


def test_sync_offline_and_online_log(tmp_path, queue, monkeypatch):
    log, notes = Log(), []
    manager = make_control(tmp_path, queue, monkeypatch, log, notes)
    manager.started = time.time() - 300
    write_status(queue, at=int(time.time()) - 400)
    asyncio.run(manager.sync())
    assert notes == ["offline"]
    assert len(log.rows) == 1
    level, msg, extra = log.rows[0]
    assert level == "warning" and msg == "채팅 수집기 응답 없음 판정"
    assert extra["event"] == "chat_worker_offline" and extra["status_problem"] == "stale"
    assert extra["status_age"] in (400, 401) and extra["notify_result"] == "queued" and extra["worker_state"] == "running"
    asyncio.run(manager.sync())
    assert len(log.rows) == 1 and notes == ["offline"]
    write_status(queue, at=int(time.time()))
    asyncio.run(manager.sync())
    assert len(log.rows) == 2
    level, _, extra = log.rows[1]
    assert level == "info" and extra["event"] == "chat_worker_online" and extra["offline_seconds"] >= 0


def test_sync_offline_odd_worker_state(tmp_path, queue, monkeypatch):
    log, notes = Log(), []
    manager = make_control(tmp_path, queue, monkeypatch, log, notes)
    manager.started = time.time() - 300
    (queue / "status.json").write_text(json.dumps(dict(version=1, state=["x"], at=int(time.time()) - 400)))
    asyncio.run(manager.sync())
    assert notes == ["offline"] and log.rows[0][2]["worker_state"] is None


@pytest.mark.parametrize(("extra", "key"), [
    ({"reason": "penalized"}, "penalized"),
    ({"reason": "login"}, "restricted"),
    ({}, "restricted"),
    ({"reason": ["penalized"]}, "restricted"),
])
def test_restriction_alert_reason(tmp_path, queue, monkeypatch, extra, key):
    manager = make_control(tmp_path, queue, monkeypatch, None, [])
    notes = []
    manager.ctx.notify = lambda message, **kw: notes.append((kw["key"], message))
    cid = "a" * 32
    row = dict(state="restricted", **extra)
    now = int(time.time())
    write_status(queue, at=now, channels={cid: row})
    (queue / "events.json").write_text(json.dumps(dict(version=1, events=[dict(id=cid, at=now, **row)])))
    s = control.safe_status(queue)
    reason = extra.get("reason")
    expected = row if reason in ("penalized", "login") else {"state": "restricted"}
    assert s["channels"][cid] == expected
    assert s["events"] == [dict(id=cid, at=now, **expected)]
    asyncio.run(manager.sync())
    expected_message = ("이 계정이 이 채팅방에서 제재되었습니다. 약 5분 뒤 다시 시도합니다"
                        if key == "penalized" else "연령 제한 채널의 치지직 로그인을 확인해 주세요")
    assert notes == [(key, expected_message)]


@pytest.mark.parametrize(("restriction", "reason"), [(chzzk.Penalized, "penalized"), (chzzk.Restricted, "login")])
def test_worker_publishes_restriction_reason(queue, tmp_path, monkeypatch, restriction, reason):
    # 세션 예외를 직접 전달해 웹소켓 없이 상태 파일 발행을 시험한다.
    monkeypatch.setitem(sys.modules, "websockets.exceptions", SimpleNamespace(WebSocketException=type("WebSocketException", (Exception,), {})))
    channel = protocol.Channel("a" * 32, "채널")
    worker = worker_main.Worker(queue, tmp_path, channel)
    worker.next_check = float("inf")

    async def failed_lookup(**kwargs):
        raise restriction

    monkeypatch.setattr(worker, "lookup", failed_lookup)

    async def exercise():
        fleet = fleet_mod.Fleet(queue, tmp_path, worker_main.Worker)
        worker.fleet = fleet
        task = asyncio.create_task(worker.run())
        fleet.jobs[channel.channel_id] = (worker, task)
        cfg = dict(limit=1, channels=[dict(id=channel.channel_id, name=channel.name, source="recording", enabled=True)])
        try:
            await asyncio.sleep(0)
            await fleet.reconcile(cfg, "idle")
            assert protocol.read_json(queue, "status.json")["channels"][channel.channel_id]["reason"] == reason
            assert protocol.read_json(queue, "events.json")["events"][-1]["reason"] == reason
        finally:
            await fleet.close()

    asyncio.run(exercise())


def test_sync_without_logger(tmp_path, queue, monkeypatch):
    notes = []
    manager = make_control(tmp_path, queue, monkeypatch, None, notes)
    del manager.ctx.log
    manager.started = time.time() - 300
    asyncio.run(manager.sync())
    assert notes == ["offline"]


def run_collect(monkeypatch, queue, tmp_path, ticks):
    stop = asyncio.Event()
    it = iter(ticks)

    async def reconcile(self, *args):
        stop.set()
    monkeypatch.setattr(fleet_mod.Fleet, "reconcile", reconcile)
    asyncio.run(worker_main.collect(queue, tmp_path / "root", stop, clock=lambda: next(it)))


def test_slow_cycle(monkeypatch, queue, tmp_path, capsys):
    run_collect(monkeypatch, queue, tmp_path, [0.0, 11.9, 12.3])
    row = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert row["event"] == "slow_cycle" and row["seconds"] == 12.3 and row["reconcile"] == 11.9 and row["at"]


def test_fast_cycle_is_silent(monkeypatch, queue, tmp_path, capsys):
    run_collect(monkeypatch, queue, tmp_path, [0.0, 0.1, 1.1])
    assert "slow_cycle" not in capsys.readouterr().out


def test_loop_stall(capsys):
    stop = asyncio.Event()
    ticks = iter([0.0, 7.0, 7.0, 7.0])

    def clock():
        value = next(ticks)
        return value

    async def run():
        task = asyncio.create_task(worker_main.watchdog(stop, clock=clock))
        await asyncio.sleep(1.3)
        stop.set()
        await asyncio.wait_for(task, 3)
    asyncio.run(run())
    row = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert row["event"] == "loop_stall" and row["seconds"] == 6.0


def test_watchdog_stops_and_stays_quiet(capsys):
    stop = asyncio.Event()

    async def run():
        task = asyncio.create_task(worker_main.watchdog(stop))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 1)
    asyncio.run(run())
    assert capsys.readouterr().out == ""
