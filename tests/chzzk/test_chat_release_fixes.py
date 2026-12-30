import asyncio
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from chat_worker import __main__ as worker_main, chzzk, diag, fleet as fleet_mod, protocol
from chat_worker.__main__ import Worker
from live_recorder.platforms.chzzk.chat import control
from test_chat_worker import CHANNEL, SHOW


def config(**row):
    return dict(version=1, limit=1, delete=False, channels=[
        dict(id=CHANNEL.channel_id, name=CHANNEL.name, source="recording", enabled=True, open=True) | row])


class Idle(Worker):
    async def run(self):
        await asyncio.Event().wait()


@pytest.mark.parametrize("live_id", [None, SHOW.session])
def test_live_hint_recheck(tmp_path, monkeypatch, live_id):
    now = 1000
    ranks, forced = [], []
    result = SHOW

    async def turn(rank, deadline, cid):
        ranks.append(rank)

    async def lookup(channel, previous, cookies=None, *, force_detail=False):
        forced.append(force_detail)
        if isinstance(result, Exception):
            raise result
        return result

    async def run():
        nonlocal now, result
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        monkeypatch.setattr(fleet, "turn", turn)
        monkeypatch.setattr(chzzk, "lookup", lookup)
        monkeypatch.setattr(fleet_mod, "time", type("Clock", (), dict(monotonic=lambda: now, time=time.time)))
        cfg = config(**({"live_id": live_id} if live_id is not None else {}))
        try:
            await fleet.reconcile(cfg, "idle")
            fleet.jobs[CHANNEL.channel_id][0].live.add(0)
            assert await fleet.lookup(CHANNEL, None, urgent=True) is SHOW
            for elapsed in range(30, 1801, 30):
                now = 1000 + elapsed
                result = replace(SHOW, kind="off") if elapsed == 600 else SHOW
                assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert ranks == [0, 1, 1, 1]
            now += 600
            result = OSError("failed")
            with pytest.raises(OSError):
                await fleet.lookup(CHANNEL, SHOW)
            with pytest.raises(OSError):
                await fleet.lookup(CHANNEL, SHOW)
            assert fleet.succeeded[CHANNEL.channel_id] == 2800
            cfg["channels"][0]["live_id"] = "98765"
            await fleet.reconcile(cfg, "idle")
            result = SHOW
            await fleet.lookup(CHANNEL, SHOW)
            now += 60
            result = replace(SHOW, session="98765")
            assert await fleet.lookup(CHANNEL, SHOW) is result
            assert ranks[-2:] == [0, 1] and forced[-2:] == [True, True]
            # 녹화기 쪽 방송 ID가 끝까지 옛 값이면 60초 간격 세 번 뒤 10분에 한 번만 묻는다.
            result = replace(SHOW, session="98766")
            before = len(ranks)
            for _ in range(60):
                now += 30
                assert (await fleet.lookup(CHANNEL, result)).session == "98766"
            assert len(ranks) - before == 4
        finally:
            await fleet.close()

    asyncio.run(run())


@pytest.mark.parametrize("fresh", [False, True])
def test_fresh_probe_uses_success_time(tmp_path, fresh):
    async def run():
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        cid = CHANNEL.channel_id
        success = time.monotonic()
        fleet.checked[cid] = success
        fleet.shows[cid] = SHOW
        fleet.succeeded = {cid: success - (0 if fresh else 90)}
        try:
            await fleet.reconcile(config(), "idle")
            assert fleet.jobs[cid][0].show is (SHOW if fresh else None)
        finally:
            await fleet.close()

    asyncio.run(run())


def test_diag_closed_after_discard_and_at_shutdown(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_DIAG", "1")

    async def run():
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        baseline = len(list(Path("/proc/self/fd").iterdir()))
        for index in range(4):
            await fleet.reconcile(config(name=f"채널 {index}"), "idle")
        worker = fleet.jobs[CHANNEL.channel_id][0]
        await fleet.close()
        worker.diag.event("late")
        assert len(list(Path("/proc/self/fd").iterdir())) == baseline
        assert not (tmp_path / "counters.json").exists()

    asyncio.run(run())


def test_diag_expires_at_midnight(tmp_path, monkeypatch):
    now = 1798070400.0
    monkeypatch.setattr(diag, "time", type("Clock", (), dict(time=lambda: now, gmtime=time.gmtime, strftime=time.strftime)))
    out = diag.Diag(tmp_path, CHANNEL.channel_id)
    try:
        out.event("before")
        folder = tmp_path / ".chat-diag" / CHANNEL.channel_id
        old, keep = (folder / f"events-202612{day}.jsonl" for day in (16, 17))
        for path, age in ((old, 7), (keep, 6)):
            path.touch()
            modified = now - age * 86400
            os.utime(path, (modified, modified))
        now += 86400
        out.event("after")
        assert not old.exists() and keep.exists()
    finally:
        out.close()


def test_bad_cookie_generation_keeps_anonymous_worker(tmp_path, capsys):
    async def run():
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        cfg = config()
        try:
            await fleet.reconcile(cfg, "idle")
            job = fleet.jobs[CHANNEL.channel_id]
            cfg["generation"] = "bad"
            for _ in range(2):
                protocol.publish(tmp_path, "cookie.inbox", generation="bad", values={"NID_AUT": "fake;invalid"})
                await fleet.reconcile(cfg, "idle")
                assert fleet.jobs[CHANNEL.channel_id] == job
                assert not (tmp_path / "cookie.inbox").exists()
                assert protocol.read_json(tmp_path, "status.json")["generation"] is None
            cfg["generation"] = "good"
            protocol.publish(tmp_path, "cookie.inbox", generation="good", values={"NID_AUT": "fake", "NID_SES": "fake"})
            await fleet.reconcile(cfg, "idle")
            assert fleet.generation == "good" and fleet.jobs[CHANNEL.channel_id] == job
        finally:
            await fleet.close()

    asyncio.run(run())
    log = capsys.readouterr().out
    assert len(log.splitlines()) == 1 and "fake" not in log


def test_status_write_failures_are_independent(tmp_path, monkeypatch, capsys):
    publish = protocol.publish
    fail = set()

    def flaky(queue, filename, **fields):
        if filename in fail:
            raise OSError("simulated")
        publish(queue, filename, **fields)

    monkeypatch.setattr(protocol, "publish", flaky)

    async def run():
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        cfg = config()
        try:
            await fleet.reconcile(cfg, "idle")
            job = fleet.jobs[CHANNEL.channel_id]
            old_status = (tmp_path / "status.json").read_bytes()
            fail.update(("status.json", "deleted.json"))
            protocol.publish(tmp_path, "delete.json", path="ignored")
            for _ in range(2):
                fleet.event(CHANNEL, "connected")
                await fleet.reconcile(cfg, "idle")
            assert (tmp_path / "status.json").read_bytes() == old_status
            assert len(protocol.read_json(tmp_path, "events.json")["events"]) == 2
            fail.clear()
            await fleet.reconcile(cfg, "idle")
            fail.add("events.json")
            await fleet.reconcile(cfg, "idle")
            fail.clear()
            await fleet.reconcile(cfg, "idle")
            assert fleet.jobs[CHANNEL.channel_id] == job
        finally:
            await fleet.close()

    asyncio.run(run())
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sum(row.get("file") == "status.json" for row in rows) == 2
    assert sum(row.get("file") == "events.json" for row in rows) == 2


def test_recorder_publishes_optional_live_id(tmp_path):
    from types import SimpleNamespace

    recording = SimpleNamespace(platform="chzzk", channel_id=CHANNEL.channel_id, name=CHANNEL.name)
    now = time.time()
    cid = CHANNEL.channel_id
    settings = control.initial()
    for hint, expected in [((True, now, "123"), "123"), ((True, now), None), ((False, now, "123"), None)]:
        rows = control.channels(settings, [recording], {cid: hint}, [])
        protocol.atomic(tmp_path / "config.json", config() | {"channels": rows})
        row = protocol.read_config(tmp_path)["channels"][0]
        assert row.get("live_id") == expected
        assert ("live_id" in row) is (expected is not None)


class StepStop:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.done = False

    def is_set(self):
        return self.done

    async def wait(self):
        step = next(self.steps, None)
        if step is None:
            self.done = True
            return
        step()




def test_invalid_config_never_loads_unseen_generation(tmp_path, monkeypatch):
    queue, root = tmp_path / "q", tmp_path / "chat"
    queue.mkdir()
    root.mkdir()
    now_box = [1000.0]
    captured = {}
    orig_reconcile = fleet_mod.Fleet.reconcile

    async def spy_reconcile(self, cfg, state):
        captured["fleet"] = self
        await orig_reconcile(self, cfg, state)

    monkeypatch.setattr(fleet_mod.Fleet, "reconcile", spy_reconcile)
    monkeypatch.setattr(worker_main, "Worker", Idle)
    protocol.atomic(queue / "config.json", config() | dict(generation="g1"))

    def step1():
        assert captured["fleet"].cookies is None
        (queue / "config.json").write_text("{broken")
        protocol.publish(queue, "cookie.inbox", generation="g1", values={"NID_AUT": "a", "NID_SES": "b"})
        now_box[0] = 1005.0

    def step2():
        assert list(captured["fleet"].jobs) == [CHANNEL.channel_id]
        assert captured["fleet"].cookies is None and captured["fleet"].generation is None
        assert protocol.read_json(queue, "status.json")["state"] == "invalid_config"

    asyncio.run(worker_main.collect(queue, root, StepStop([step1, step2]), clock=lambda: now_box[0]))


def test_missing_config_and_disabled_single_stop_immediately(tmp_path, monkeypatch):
    queue, root = tmp_path / "q", tmp_path / "chat"
    queue.mkdir()
    root.mkdir()
    now_box = [1000.0]
    captured = {}
    orig_reconcile = fleet_mod.Fleet.reconcile

    async def spy_reconcile(self, cfg, state):
        captured["fleet"] = self
        await orig_reconcile(self, cfg, state)

    async def wait_lookup(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(chzzk, "lookup", wait_lookup)
    monkeypatch.setattr(fleet_mod.Fleet, "reconcile", spy_reconcile)
    monkeypatch.setattr(worker_main, "Worker", Idle)
    protocol.atomic(queue / "config.json", config())

    def step1():
        assert list(captured["fleet"].jobs) == [CHANNEL.channel_id]
        (queue / "config.json").unlink()
        now_box[0] = 1005.0

    def step2():
        assert captured["fleet"].jobs == {}
        assert protocol.read_json(queue, "status.json")["state"] == "idle"
        protocol.atomic(queue / "config.json", config(enabled=True))
        now_box[0] = 1010.0

    def step3():
        assert list(captured["fleet"].jobs) == [CHANNEL.channel_id]
        protocol.atomic(queue / "config.json", config(enabled=False))
        now_box[0] = 1015.0

    def step4():
        assert captured["fleet"].jobs == {}
        assert protocol.read_json(queue, "status.json")["state"] == "idle"
        protocol.atomic(queue / "config.json", dict(version=1, channelId=CHANNEL.channel_id, name=CHANNEL.name, enabled=True))
        now_box[0] = 1020.0

    def step5():
        assert CHANNEL.channel_id in captured["fleet"].probes
        protocol.atomic(queue / "config.json", dict(version=1, channelId=CHANNEL.channel_id, name=CHANNEL.name, enabled=False))
        now_box[0] = 1025.0

    def step6():
        assert captured["fleet"].jobs == {} and captured["fleet"].probes == {}
        assert protocol.read_json(queue, "status.json")["state"] == "idle"

    asyncio.run(worker_main.collect(queue, root, StepStop([step1, step2, step3, step4, step5, step6]), clock=lambda: now_box[0]))


def test_fresh_start_invalid_config_stays_closed(tmp_path, monkeypatch):
    queue, root = tmp_path / "q", tmp_path / "chat"
    queue.mkdir()
    root.mkdir()
    (queue / "config.json").write_text("{broken")
    captured = {}
    orig_reconcile = fleet_mod.Fleet.reconcile

    async def spy_reconcile(self, cfg, state):
        captured["fleet"] = self
        await orig_reconcile(self, cfg, state)

    monkeypatch.setattr(fleet_mod.Fleet, "reconcile", spy_reconcile)
    monkeypatch.setattr(worker_main, "Worker", Idle)

    def step1():
        assert captured["fleet"].jobs == {}
        assert protocol.read_json(queue, "status.json")["state"] == "invalid_config"

    asyncio.run(worker_main.collect(queue, root, StepStop([step1]), clock=lambda: 1000.0))


def test_reconcile_transient_error_holds_for_300s(tmp_path, monkeypatch):
    queue, root = tmp_path / "q", tmp_path / "chat"
    queue.mkdir()
    root.mkdir()
    now_box = [1000.0]
    fail = [None]
    saved = {}
    orig_reconcile = fleet_mod.Fleet.reconcile

    async def flaky_reconcile(self, cfg, state):
        saved["fleet"] = self
        if fail[0] is not None:
            raise fail[0]
        await orig_reconcile(self, cfg, state)

    monkeypatch.setattr(fleet_mod.Fleet, "reconcile", flaky_reconcile)
    monkeypatch.setattr(worker_main, "Worker", Idle)
    protocol.atomic(queue / "config.json", config())

    def step1():
        saved["at"] = protocol.read_json(queue, "status.json")["at"]
        assert list(saved["fleet"].jobs) == [CHANNEL.channel_id]
        fail[0] = OSError("transient")
        now_box[0] = 1100.0

    def step2():
        status = protocol.read_json(queue, "status.json")
        assert list(saved["fleet"].jobs) == [CHANNEL.channel_id]
        assert status["state"] == "invalid_config" and status["at"] == saved["at"]
        assert CHANNEL.channel_id in status["channels"]
        fail[0] = None
        now_box[0] = 1101.0

    def step3():
        assert protocol.read_json(queue, "status.json")["state"] == "running"
        fail[0] = ValueError("boom")
        now_box[0] = 1500.0

    def step4():
        assert list(saved["fleet"].jobs) == [CHANNEL.channel_id]
        now_box[0] = 1799.0

    def step5():
        assert list(saved["fleet"].jobs) == [CHANNEL.channel_id]
        now_box[0] = 1800.0

    def step6():
        assert saved["fleet"].jobs == {}
        assert protocol.read_json(queue, "status.json")["state"] == "invalid_config"

    asyncio.run(worker_main.collect(queue, root, StepStop([step1, step2, step3, step4, step5, step6]), clock=lambda: now_box[0]))


def test_disconnected_channel_rechecks_room_every_60s_at_rank_1(tmp_path, monkeypatch):
    now = 1000
    ranks = []
    result = SHOW

    async def turn(rank, deadline, cid):
        ranks.append(rank)

    async def lookup(channel, previous, cookies=None, *, force_detail=False):
        return result

    async def run():
        nonlocal now, result
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        monkeypatch.setattr(fleet, "turn", turn)
        monkeypatch.setattr(chzzk, "lookup", lookup)
        monkeypatch.setattr(fleet_mod, "time", type("Clock", (), dict(monotonic=lambda: now, time=time.time)))
        try:
            await fleet.reconcile(config(), "idle")
            assert not fleet.jobs[CHANNEL.channel_id][0].live
            assert await fleet.lookup(CHANNEL, None, urgent=True) is SHOW
            now = 1030
            assert await fleet.lookup(CHANNEL, SHOW, urgent=True) is SHOW
            assert ranks == [0]
            now = 1060
            assert await fleet.lookup(CHANNEL, SHOW, urgent=True) is SHOW
            assert ranks == [0, 1]
            now = 1090
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert ranks == [0, 1]
            # 힌트가 방송 중이면 방이 다른 off 답도 기존 규칙대로 버린다.
            now = 1120
            result = replace(SHOW, kind="off", room="new-off-room")
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert ranks == [0, 1, 1]
            now = 1180
            result = replace(SHOW, room="new-room")
            got = await fleet.lookup(CHANNEL, SHOW)
            assert got.room == "new-room" and ranks == [0, 1, 1, 1]
        finally:
            await fleet.close()

    asyncio.run(run())


def test_forty_disconnected_channels_keep_spacing_and_block(tmp_path, monkeypatch):
    now = 1000.0
    started = []
    ranks = []
    cids = [f"{i:032x}" for i in range(40)]

    async def lookup(channel, previous, cookies=None, *, force_detail=False):
        started.append((channel.channel_id, now))
        if len(started) == 5:
            raise chzzk.Throttled
        return previous

    async def run():
        nonlocal now
        loop = asyncio.get_running_loop()
        orig_call_later = loop.call_later

        def fast_call_later(delay, cb, *args):
            nonlocal now
            if cb == fleet.wake:
                now += max(0.0, delay)
                return loop.call_soon(cb, *args)
            return orig_call_later(delay, cb, *args)

        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        orig_turn = fleet.turn

        async def spy_turn(rank, deadline=0.0, cid=None):
            ranks.append(rank)
            await orig_turn(rank, deadline, cid)

        monkeypatch.setattr(fleet, "turn", spy_turn)
        monkeypatch.setattr(loop, "call_later", fast_call_later)
        monkeypatch.setattr(chzzk, "lookup", lookup)
        monkeypatch.setattr(fleet_mod, "time", type("Clock", (), dict(monotonic=lambda: now, time=time.time)))
        rows = [dict(id=cid, name=f"c{i}", source="recording", enabled=True, open=True) for i, cid in enumerate(cids)]
        cfg = dict(version=1, limit=40, delete=False, gap=15, channels=rows)
        try:
            await fleet.reconcile(cfg, "idle")
            for cid in cids:
                fleet.checked[cid] = now
                fleet.succeeded[cid] = now
            now += 60
            results = await asyncio.gather(
                *(fleet.lookup(protocol.Channel(cid, f"c{i}"), SHOW) for i, cid in enumerate(cids)),
                return_exceptions=True,
            )
            assert sum(isinstance(r, chzzk.Throttled) for r in results) == 1
            assert len(started) == 40 and ranks == [1] * 40
            gaps = [b[1] - a[1] for a, b in zip(started, started[1:])]
            assert gaps[4] >= 300
            assert all(gap >= 15 for i, gap in enumerate(gaps) if i != 4)
        finally:
            await fleet.close()

    asyncio.run(run())


def test_control_refresh_writes_hints_at_every_60s(tmp_path, monkeypatch):
    from types import SimpleNamespace

    queue = tmp_path / "q"
    queue.mkdir()
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    monkeypatch.setenv("CHAT_WORKER_QUEUE", str(queue))
    now = 1000.0
    hints = {}
    writes = []
    real_atomic = protocol.atomic

    def spy_atomic(path, value, limit=protocol.MAX_CONFIG):
        if path.name == "config.json":
            writes.append(value)
        real_atomic(path, value, limit)

    monkeypatch.setattr(protocol, "atomic", spy_atomic)
    monkeypatch.setattr(control, "time", type("Clock", (), dict(time=lambda: now)))
    ch = SimpleNamespace(platform="chzzk", channel_id=CHANNEL.channel_id, name=CHANNEL.name)
    ctx = SimpleNamespace(cfg=SimpleNamespace(data_dir=tmp_path), data_dir=settings_dir,
                          store=SimpleNamespace(list_channels=lambda: [ch]),
                          live_states=lambda _: hints)
    manager = control.Control(ctx)
    manager.load()
    manager.refresh()
    assert len(writes) == 1 and writes[-1]["hints_at"] == 1000
    for ts in (1005.0, 1059.0):
        now = ts
        manager.refresh()
    assert len(writes) == 1
    now = 1060.0
    manager.refresh()
    assert len(writes) == 2 and writes[-1]["hints_at"] == 1060
    now = 1065.0
    hints[CHANNEL.channel_id] = (True, now, "555")
    manager.refresh()
    assert len(writes) == 3 and writes[-1]["hints_at"] == 1065 and writes[-1]["channels"][0]["live_id"] == "555"
    now = 1050.0
    manager.refresh()
    assert len(writes) == 4 and writes[-1]["hints_at"] == 1050


def test_stale_or_future_hints_at_drops_only_hints_before_ranking(tmp_path, monkeypatch):
    now = 2000.0
    monkeypatch.setattr(fleet_mod, "time", type("Clock", (), dict(monotonic=time.monotonic, time=lambda: now)))
    other = "b" * 32
    base = dict(version=1, limit=1, delete=False, channels=[
        dict(id=CHANNEL.channel_id, name="rec", source="recording", enabled=True, open=False),
        dict(id=other, name="fol", source="follow", enabled=True, open=True, live_id="123"),
    ])
    assert protocol.validate(base)
    assert protocol.validate(base | dict(hints_at=2000))
    for bad in ("2000", True, 2000.5, None):
        with pytest.raises(ValueError):
            protocol.validate(base | dict(hints_at=bad))

    async def wait_lookup(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(chzzk, "lookup", wait_lookup)

    async def run():
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        cfg = config(live_id="123")
        cfg["channels"].append(dict(id=other, name="fol", source="follow", enabled=True, open=True))
        try:
            # 힌트 시각이 없는 옛 녹화기 설정은 지금처럼 믿는다.
            await fleet.reconcile(cfg, "idle")
            assert fleet.hints == {CHANNEL.channel_id: True} and fleet.live_ids == {CHANNEL.channel_id: "123"}
            # 경계값: 300초 전·60초 후는 유지, 301초 전·61초 후는 open·live_id만 버린다.
            for hints_at, fresh in ((1700, True), (2060, True), (1699, False), (2061, False)):
                await fleet.reconcile(base | dict(hints_at=hints_at), "idle")
                if fresh:
                    assert list(fleet.jobs) == [other]
                    assert fleet.hints == {CHANNEL.channel_id: False}
                else:
                    assert list(fleet.jobs) == [CHANNEL.channel_id]
                    assert fleet.hints == {} and fleet.live_ids == {}
            await fleet.reconcile(cfg | dict(hints_at=1699), "idle")
            assert fleet.hints == {} and fleet.live_ids == {}
            assert list(fleet.jobs) == [CHANNEL.channel_id]
        finally:
            await fleet.close()

    asyncio.run(run())




def test_live_id_mismatch_detail_schedule(tmp_path, monkeypatch):
    now = 1000
    calls = []
    result = SHOW

    async def turn(rank, deadline, cid):
        calls.append(("turn", now, rank))

    async def lookup(channel, previous, cookies=None, *, force_detail=False):
        calls.append(("lookup", now, force_detail))
        if isinstance(result, Exception):
            raise result
        return result

    async def run():
        nonlocal now, result
        fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
        monkeypatch.setattr(fleet, "turn", turn)
        monkeypatch.setattr(chzzk, "lookup", lookup)
        monkeypatch.setattr(fleet_mod, "time", type("Clock", (), dict(monotonic=lambda: now, time=time.time)))
        cfg = config(live_id="98765")
        try:
            await fleet.reconcile(cfg, "idle")
            fleet.jobs[CHANNEL.channel_id][0].live.add(0)
            fleet.succeeded[CHANNEL.channel_id] = 900
            fleet.checked[CHANNEL.channel_id] = 900
            # 즉시 1회(순위 0, force_detail=True)
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls == [("turn", 1000, 0), ("lookup", 1000, True)]
            # 사이 확인: 성공 뒤에는 10분 규칙대로 생략
            for ts in (1030, 1059):
                now = ts
                assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert len(calls) == 2
            # 60초 뒤 2회(순위 1, 실패도 1회로 셈)
            now = 1060
            result = OSError("failed")
            with pytest.raises(OSError):
                await fleet.lookup(CHANNEL, SHOW)
            assert calls[-2:] == [("turn", 1060, 1), ("lookup", 1060, True)]
            # 실패 뒤 60초 사이 확인: force_detail 없이 기존 규칙대로 재시도, 횟수를 쓰지 않음
            result = SHOW
            now = 1090
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 1090, 1), ("lookup", 1090, False)]
            # 1120에 3회, 1180에 4회(60초 간격 세 번 완료)
            now = 1120
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 1120, 1), ("lookup", 1120, True)]
            now = 1150
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert len(calls) == 8
            now = 1180
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 1180, 1), ("lookup", 1180, True)]
            # 이후 10분 동안은 강제 상세 조회 없음, 1780·2380에 10분 간격으로 다시 조회
            for ts in (1240, 1480, 1779):
                now = ts
                assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert len(calls) == 10
            # 끊긴 상태면 사이의 확인은 60초 간격 일반 조회(force_detail=False)
            fleet.jobs[CHANNEL.channel_id][0].live.clear()
            now = 1240
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 1240, 1), ("lookup", 1240, False)]
            fleet.jobs[CHANNEL.channel_id][0].live.add(0)
            for ts in (1780, 2380):
                now = ts
                assert await fleet.lookup(CHANNEL, SHOW) is SHOW
                assert calls[-2:] == [("turn", ts, 1), ("lookup", ts, True)]
            # 힌트 live_id가 바뀌면 처음부터 다시(순위 0)
            cfg["channels"][0]["live_id"] = "99999"
            await fleet.reconcile(cfg, "idle")
            now = 2400
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 2400, 0), ("lookup", 2400, True)]
            now = 2460
            assert await fleet.lookup(CHANNEL, SHOW) is SHOW
            assert calls[-2:] == [("turn", 2460, 1), ("lookup", 2460, True)]
        finally:
            await fleet.close()

    asyncio.run(run())
