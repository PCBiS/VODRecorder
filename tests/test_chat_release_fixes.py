import asyncio
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from chat_worker import chzzk, diag, fleet as fleet_mod, protocol
from chat_worker.__main__ import Worker
from live_recorder.ext.chzzk_chat import control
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
            result = replace(SHOW, session="98765")
            assert await fleet.lookup(CHANNEL, SHOW) is result
            assert ranks[-2:] == [0, 1] and forced[-2:] == [True, True]
            # 녹화기 쪽 방송 ID가 끝까지 옛 값이면 10분 뒤부터는 10분에 한 번만 묻는다.
            result = replace(SHOW, session="98766")
            before = len(ranks)
            for _ in range(60):
                now += 30
                assert (await fleet.lookup(CHANNEL, result)).session == "98766"
            assert len(ranks) - before <= 22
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
