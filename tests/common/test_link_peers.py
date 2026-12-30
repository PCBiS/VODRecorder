"""함께 도는 다른 플랫폼의 녹화와 저장 공간.

플랫폼이 아는 것(HubPeers), 허브의 답, 실제 소켓의 보고 왕복, 합치기와 녹화 시작에 미치는 영향을 본다.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import threading
from types import SimpleNamespace

import pytest

from live_recorder.core import link, secretstore
from live_recorder.core import store as st
from live_recorder.downloads import admission
from live_recorder.hub import statelink
from live_recorder.instance import state_link
from live_recorder.instance.peers import Alone, HubPeers
from live_recorder.recording import merge as merge_mod

from conftest import Harness
from test_hub_statelink import (NOW, Bench, attach, connect, engine, hub, make_report,  # noqa: F401 (준비물)
                                signed, started)

MIB = 1024**2
FLOOR = 500 * MIB


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def answer(others="no", **over):
    return {"others_recording": others, **over}


def make(count=None, sync=None):
    clock, nudges, syncs = Clock(), [], []

    async def ok():
        syncs.append(peers.reserved())
        return True

    peers = HubPeers(sync or ok, lambda: nudges.append(peers.reserved()), count, clock)
    return SimpleNamespace(peers=peers, clock=clock, nudges=nudges, syncs=syncs)


# ---- 플랫폼이 아는 것 ----

def test_yes_is_held_for_a_minute_and_only_a_plain_no_ends_it():
    p = make()
    assert not p.peers.others_recording()
    p.peers.accept(answer("unknown"))
    assert not p.peers.others_recording()  # 모르기만 하면 자기 플랫폼만 본다
    p.peers.accept(answer("yes"))
    p.clock.now += 59
    p.peers.accept(answer("unknown"))  # 허브가 다시 떠 아직 모른다
    assert p.peers.others_recording()
    p.clock.now += 2  # 모른다는 답은 시간을 늘리지 않는다
    assert not p.peers.others_recording()
    p.peers.accept(answer("yes"))
    p.clock.now += 59  # 허브가 답하지 않는다
    assert p.peers.others_recording()
    p.peers.accept(answer("no"))
    assert not p.peers.others_recording()


def test_free_space_for_a_new_download_subtracts_or_shares():
    p = make(count=3)
    measured = FLOOR + 100
    assert p.peers.free_to_start(measured, FLOOR) == FLOOR + 33 and p.peers.connections(8) == 2
    p.peers.accept(answer(others_reserved_bytes=70, platform_count=4))
    assert p.peers.free_to_start(measured, FLOOR) == FLOOR + 30 and p.peers.connections(8) == 8
    assert p.peers.free_to_start(50, FLOOR) == 0
    p.clock.now += 30
    assert p.peers.connected()
    p.clock.now += 0.1  # 30초를 넘겼다: 알린 양은 더 믿지 않고 플랫폼 수로 나눈다
    assert not p.peers.connected()
    assert p.peers.free_to_start(measured, FLOOR) == FLOOR + 25 and p.peers.connections(8) == 2
    assert p.peers.free_to_start(FLOOR - 7, FLOOR) == FLOOR - 7 and p.peers.connections(1) == 1
    assert make().peers.free_to_start(measured, FLOOR) == FLOOR + 50  # 수를 받은 적이 없으면 둘로 본다


def test_alone_changes_nothing():
    alone = Alone()
    assert not alone.coordinated and not alone.others_recording() and alone.reserved() == 0
    assert alone.free_to_start(123, FLOOR) == 123 and alone.connections(16) == 16


def test_an_announcement_stands_only_with_an_answer():
    p = make()
    assert asyncio.run(p.peers.announce("a", 70)) is False  # 이어진 적이 없으면 보내지도 않는다
    assert p.syncs == [] and p.peers.reserved() == 0
    p.peers.accept(answer())
    assert asyncio.run(p.peers.announce("a", 70)) is True
    assert p.syncs == [70] and p.peers.reserved() == 70  # 보고할 때 이미 적혀 있다
    p.peers.hold("a", 30)
    assert p.peers.reserved() == 30 and p.nudges == []
    p.peers.hold("b", 5, tell=True)
    p.peers.drop("a")
    p.peers.drop("a")  # 바뀐 것이 없으면 다시 알리지 않는다
    assert p.peers.reserved() == 5 and p.nudges == [35, 5]

    async def lost():
        return False

    q = make(sync=lost)
    q.peers.accept(answer())
    assert asyncio.run(q.peers.announce("a", 70)) is False and q.peers.reserved() == 0


def test_a_cancelled_announcement_leaves_nothing():
    async def forever():
        await asyncio.Event().wait()

    p = make(sync=forever)
    p.peers.accept(answer())

    async def run():
        task = asyncio.create_task(p.peers.announce("a", 70))
        await asyncio.sleep(0)
        assert p.peers.reserved() == 70
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert p.peers.reserved() == 0


# ---- 허브의 답 ----

@pytest.fixture
def trio(tmp_path):
    b = Bench(tmp_path, "chzzk", "cime", "youtube")
    yield b
    b.store.close()


def ask(b, seq, **over):
    return b.send("chzzk", generation=link.new_boot(seq * 10**9 + NOW * 10**9), seq=seq, **over)[0]


@pytest.mark.parametrize("selected, reported, silent, expected", [
    # (고른 상태, 마지막 보고의 수(None이면 칸 없음, "never"면 보고한 적 없음), 응답 끊김, 답)
    (None, "never", True, "no"),
    (True, 0, False, "no"),
    (True, 2, False, "yes"),
    (True, None, False, "unknown"),
    (True, 0, True, "unknown"),
    (True, 2, True, "unknown"),
    (False, 0, False, "no"),
    (False, 1, False, "yes"),  # 꺼진 플랫폼도 마무리가 남았으면 녹화 중으로 본다
    (False, None, False, "unknown"),
    (False, 0, True, "no"),
    (False, 1, True, "unknown"),
    (False, None, True, "unknown"),
])
def test_others_recording_table(trio, selected, reported, silent, expected):
    if selected is not None:
        trio.send("cime", activity_count=0)  # 한 번은 보고한 플랫폼만 고를 수 있다
        trio.store.choose("cime", selected)
    if reported != "never":
        trio.send("cime", seq=2, **({} if reported is None else {"activity_count": reported}))
    if silent:
        trio.mono += statelink.STALE_AFTER + 1
    assert ask(trio, 1)["others_recording"] == expected


@pytest.mark.parametrize("steps, expected", [
    # 보고: (번호, 켜짐) / 허브에서 고르기: True·False
    ([(0, False), True, (0, False), False], "unknown"),       # 켜라는 답을 보낸 뒤 껐고, 그 뒤 보고가 없다
    ([(0, False), True, (1, True), False], "unknown"),        # 켜진 채 끊겼다
    ([(0, False), True, (1, True), False, (1, True)], "unknown"),  # 끄기를 미루는 중에 끊겼다
    ([(0, False), True, (1, True), False, (2, False)], "no"),      # 끄기를 적용했다고 알렸다
    ([(0, False), True, False], "no"),                        # 켜라는 답을 받은 적이 없다
])
def test_an_undelivered_off_is_unknown_when_the_platform_goes_silent(tmp_path, steps, expected):
    b = Bench(tmp_path, "chzzk", "cime")
    seq = 0
    for step in steps:
        if isinstance(step, bool):
            b.store.choose("cime", step)
            continue
        seq += 1
        number, on = step
        b.send("cime", seq=seq, activity_count=0, applied_selection=number, selected=on,
               **({"applied_selected": on} if number else {}))
    b.mono += statelink.STALE_AFTER + 1
    assert b.receiver.recording_states()["cime"] == expected
    assert b.receiver.activity()["unknown"] == ([] if expected == "no" else ["cime"])
    assert b.send("chzzk")[0]["others_recording"] == expected
    b.store.close()
    again = Bench(tmp_path, "chzzk", "cime")  # 허브만 다시 떠도 같다
    try:
        assert again.receiver.recording_states()["cime"] == expected
    finally:
        again.store.close()


@pytest.mark.parametrize("last", [
    dict(selected=False, applied_selected=True),  # 끄고 저장만 실패했다. 다시 뜨면 켜진다
    dict(selected=True),                          # 적용한 선택을 알리지 않는 상대
])
def test_a_platform_that_may_still_be_on_is_unknown_when_silent(tmp_path, last):
    b = Bench(tmp_path, "chzzk", "cime")
    try:
        b.send("cime", activity_count=0)
        b.store.choose("cime", False)
        b.send("cime", seq=2, activity_count=0, applied_selection=1, **last)
        b.mono += statelink.STALE_AFTER + 1
        assert b.receiver.recording_states()["cime"] == "unknown"
    finally:
        b.store.close()


def test_yes_beats_unknown_and_own_activity_is_not_counted(trio):
    trio.send("cime")  # 수를 보내지 않는 옛 판
    assert ask(trio, 1, activity_count=5)["others_recording"] == "unknown"
    trio.send("youtube", activity_count=1)
    assert ask(trio, 2)["others_recording"] == "yes"


def test_another_link_version_is_unknown_even_with_a_count(trio):
    trio.send("cime", activity_count=0)
    assert ask(trio, 1)["others_recording"] == "no"
    trio.raw(*signed(trio.peers["cime"], make_report("cime", seq=2, link_version=2, activity_count=0), version=2))
    assert trio.receiver.snapshot("cime").version_ok is False
    assert ask(trio, 2)["others_recording"] == "unknown"


def test_the_last_idle_report_survives_a_hub_restart_and_is_written_only_on_change(tmp_path):
    b = Bench(tmp_path, "chzzk", "cime")
    b.store.choose("cime", False)
    writes = []
    b.store._db.set_trace_callback(lambda sql: writes.append(sql) if "busy:" in sql and "INSERT" in sql.upper() else None)
    for seq, count in enumerate((1, 1, 0, 0, 0), 1):
        b.send("cime", seq=seq, activity_count=count)
    assert len(writes) == 2 and b.store.busy("cime") is False
    b.store.close()
    again = Bench(tmp_path, "chzzk", "cime")
    try:
        assert again.send("chzzk")[0]["others_recording"] == "no"
    finally:
        again.store.close()


def test_reservations_are_summed_per_storage_and_expire(trio, tmp_path, monkeypatch):
    root = tmp_path / "rec"
    for name in ("chzzk", "cime", "youtube"):
        (root / name).mkdir(parents=True)
    trio.receiver.record_root = root
    free = os.statvfs(root)
    trio.send("cime", reserved_bytes=30)
    trio.send("youtube", reserved_bytes=12)
    reply = ask(trio, 1, reserved_bytes=1000)  # 자기 몫은 세지 않는다
    assert (reply["others_reserved_bytes"], reply["platform_count"], reply["disk_ok"]) == (42, 3, True)
    assert 0 < reply["disk_free_bytes"] <= free.f_blocks * free.f_frsize
    trio.send("cime", seq=2, reserved_bytes=2**62)
    assert ask(trio, 2)["disk_ok"] is False
    trio.send("cime", seq=3, reserved_bytes=30)

    real = trio.receiver._device
    monkeypatch.setattr(trio.receiver, "_device", lambda p: -1 if p == "youtube" else real(p))
    assert ask(trio, 3)["others_reserved_bytes"] == 30  # 다른 저장소의 몫은 뺀다
    monkeypatch.setattr(trio.receiver, "_device", lambda p: None if p == "youtube" else real(p))
    assert ask(trio, 4)["others_reserved_bytes"] == 42  # 잴 수 없으면 같은 저장소로 본다

    trio.mono += statelink.RESERVE_KEPT
    assert ask(trio, 5)["others_reserved_bytes"] == 42  # 응답이 끊겨도 3분은 센다
    trio.mono += 0.1
    assert ask(trio, 6)["others_reserved_bytes"] == 0


def test_a_late_report_still_gets_the_current_reservations(bench2):
    bench2.send("chzzk", seq=5)
    bench2.send("cime", reserved_bytes=30)
    assert bench2.send("chzzk", seq=4)[0]["others_reserved_bytes"] == 30


@pytest.fixture
def bench2(tmp_path):
    b = Bench(tmp_path)
    yield b
    b.store.close()


def test_without_a_record_root_the_measured_values_are_left_out(bench2):
    reply = bench2.send("chzzk")[0]
    assert "disk_free_bytes" not in reply and reply["disk_ok"] is True


# ---- 함께 시작하는 두 플랫폼 ----

@pytest.mark.parametrize("order", [("chzzk", "cime"), ("cime", "chzzk")])
def test_two_platforms_starting_together_never_take_more_than_the_free_space(bench2, order):
    """둘 다 같은 여유를 보고 알린 뒤에야 답을 받는다. 나중에 처리된 쪽은 먼저 알린 양을 뺀다."""
    disk = {"free": FLOOR + 100 * MIB}
    want = 70 * MIB
    seqs = {"chzzk": 1, "cime": 1}

    async def run():
        both = asyncio.Barrier(2)
        gates = {name: asyncio.Event() for name in order}
        gates[order[0]].set()
        peers = {}

        def side(name):
            async def sync():
                await both.wait()  # 둘 다 자기 양을 적었다
                await gates[name].wait()
                seqs[name] += 1
                reply = bench2.send(name, seq=seqs[name], reserved_bytes=peers[name].reserved())[0]
                peers[name].accept(reply)
                gates[order[1]].set()
                return True

            peers[name] = HubPeers(sync, lambda: None)
            peers[name].accept(bench2.send(name)[0])

        for name in order:
            side(name)

        async def start(name):
            budget = peers[name].free_to_start(disk["free"], FLOOR) - FLOOR
            assert budget == 100 * MIB
            assert await peers[name].announce(name, budget)
            await both.wait()  # 두 답이 모두 온 뒤에 잡는다
            budget = max(0, peers[name].free_to_start(disk["free"], FLOOR) - FLOOR)
            if want <= budget:
                disk["free"] -= want
                return True
            return False

        return await asyncio.gather(*(start(name) for name in order))

    assert asyncio.run(run()) == [True, False]
    assert disk["free"] >= FLOOR


# ---- 실제 소켓의 보고 왕복 ----

def test_an_announcement_is_carried_by_a_fresh_report(engine, hub, attach, monkeypatch):  # noqa: F811
    attach("chzzk")
    monkeypatch.setenv(state_link.INTERVAL_ENV, "60")
    hub.start()
    client = connect(engine, "chzzk")
    assert engine.peers is client.peers and client.peers.coordinated

    async def run():
        async with started(engine):
            assert await client.sync() is False  # 보고가 돌지 않으면 기다리지 않는다
            async with state_link.reporting(client):
                async with asyncio.timeout(20):
                    while not client.peers.connected():
                        await asyncio.sleep(0.01)
                    before = client.seq
                    assert await client.peers.announce("job", 77)  # 주기는 60초다
                    assert client.seq > before and hub.receiver.snapshot("chzzk").report["reserved_bytes"] == 77
                    client.peers.drop("job")
                    while hub.receiver.snapshot("chzzk").report["reserved_bytes"]:
                        await asyncio.sleep(0.01)
                    await asyncio.to_thread(hub.stop)
                    assert await client.peers.announce("job", 77) is False  # 답을 잃었다
                    assert client.peers.reserved() == 0
            assert await client.sync() is False

    asyncio.run(run())


def test_a_report_already_on_its_way_does_not_answer_a_later_announcement(engine, hub, attach):  # noqa: F811
    attach("chzzk")
    client = connect(engine, "chzzk")
    sent = []

    async def run():
        release = threading.Event()

        def exchange(report):
            sent.append(report["reserved_bytes"])
            if len(sent) == 2:
                release.wait(10)
            reply = {"selection": 0, "selected": False, **answer()}
            return reply, None

        client.transport.exchange = exchange
        async with started(engine), asyncio.timeout(20):
            await client.tick()
            client._running = True
            slow = asyncio.create_task(client.tick())
            while len(sent) < 2:
                await asyncio.sleep(0.01)
            asking = asyncio.create_task(client.peers.announce("job", 9))
            await asyncio.sleep(0)
            release.set()
            await slow
            await asyncio.sleep(0)
            assert not asking.done()  # 그 보고에는 알린 양이 없었다
            await client.tick()
            assert await asking and sent == [0, 0, 9]

    asyncio.run(run())


def test_shutting_down_answers_whoever_is_waiting(engine, hub, attach, monkeypatch):  # noqa: F811
    attach("chzzk")
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine), asyncio.timeout(20):
            async with state_link.reporting(client):
                pass
            client._running = True
            asking = asyncio.create_task(client.sync())
            await asyncio.sleep(0)
            stop = asyncio.Event()
            stop.set()
            monkeypatch.setattr(client, "_run", lambda _: asyncio.sleep(0))
            async with state_link.reporting(client):
                pass
            assert await asking is False

    asyncio.run(run())


def test_the_platform_count_is_kept_for_a_start_without_the_hub(engine, hub, attach):  # noqa: F811
    attach("cime")
    attach("chzzk")
    hub.start()
    path = engine.cfg.instance_dir / "link.json"
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine):
            await client.tick()
            assert secretstore.read_json(path) == {"platforms": 2}  # 고른 적이 없어도 수는 적는다
            hub.store.choose("chzzk", True)
            await client.tick()
            assert secretstore.read_json(path) == {"selection": 1, "selected": True, "platforms": 2}

    asyncio.run(run())
    attach("chzzk")
    again = connect(engine, "chzzk")
    assert (again.applied_selection, again.selected, again.peers.count) == (1, True, 2)
    assert not again.peers.connected()

    path.write_text("{", encoding="utf-8")  # 읽지 못한 선택 파일은 수를 적으려고 덮어쓰지 않는다
    attach("chzzk")
    broken = connect(engine, "chzzk")
    assert broken.peers.count is None

    async def report_once():
        async with started(engine):
            reply = {"selection": 0, "selected": False, "platform_count": 2, **answer()}
            broken.transport.exchange = lambda report: (reply, None)
            await broken.tick()

    asyncio.run(report_once())
    assert path.read_text(encoding="utf-8") == "{"


def test_the_report_counts_recording_and_unfinished_work(engine, hub, attach):  # noqa: F811
    attach("chzzk")
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine):
            store = engine.store
            assert client.report()["activity_count"] == 0
            store.create_session(channel_id="a" * 32, live_id="now", started_at=st.now_iso())
            assert client.report()["activity_count"] == 1  # 녹화 중
            done = store.create_session(channel_id="b" * 32, live_id="old", started_at=st.now_iso())
            store.update_session(done, ended_at=st.now_iso(), finalize_status="pending")
            assert len(store.unfinalized_sessions()) == 1
            assert client.report()["activity_count"] == 2  # 다른 채널의 마무리도 남았다
            busy = SimpleNamespace(recording=False, in_broadcast=True)
            engine.workers[("chzzk", "c" * 32)] = engine.workers[("chzzk", "d" * 32)] = busy
            try:
                assert client.report()["activity_count"] == 3  # 세션을 만들기 전의 방송도 센다
            finally:
                engine.workers.clear()

    asyncio.run(run())


def test_a_failed_exchange_keeps_what_was_known(engine, hub, attach):  # noqa: F811
    attach("chzzk")
    client = connect(engine, "chzzk")
    client.peers.accept(answer("yes"))

    async def run():
        async with started(engine):
            with pytest.raises(link.LinkError):
                await client.tick()

    asyncio.run(run())
    assert client.peers.others_recording()


# ---- 적용: 다운로드 입장, 합치기, 녹화 ----

def test_admission_names_the_other_platform_only_when_it_is_the_only_cause():
    settings = SimpleNamespace(replay_paused=False, replay_window_enabled=False, replay_window_end_action="finish",
                               replay_window_rules=[], replay_pause_while_recording=True)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def look(**activity):
        s = admission.evaluate(settings, now, {"recording": 0, "finalizing": 0, **activity})
        return s["open"], s["reason"], s["others_recording"], s["reason_label"]

    assert look(others=False) == (True, None, False, None)
    assert look(others=True) == (False, "recording", True, admission.OTHERS_LABEL)
    assert look(others=True, recording=1) == (False, "recording", False, admission.REASON_LABELS["recording"])
    settings.replay_pause_while_recording = False
    assert look(others=True)[0] is True


@pytest.mark.parametrize("mode, reason", [("global", "다른 플랫폼이 녹화 중이라 일시정지"), ("channel", ""), ("none", "")])
def test_merging_waits_for_other_platforms_only_in_the_global_mode(tmp_path, server, tools, mode, reason):
    h = Harness(tmp_path, server, tools)
    h.store.set_settings({"merge_pause_mode": mode})
    row = {"platform": "chzzk", "channel_id": "a" * 32}
    busy = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, others_recording=lambda: True)
    assert busy._recording_busy_reason(row) == reason
    assert merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)._recording_busy_reason(row) == ""


def test_recording_starts_on_the_measured_space_whatever_others_announced(harness, server):
    harness.add_channel()
    peers = make().peers
    peers.accept(answer("yes", others_reserved_bytes=2**60))
    assert peers.free_to_start(100 * 1024**3, FLOOR) == 0

    async def scenario():
        async with harness:
            harness.engine.peers = peers
            assert harness.engine.merger._recording_busy_reason() == "다른 플랫폼이 녹화 중이라 일시정지"  # 엔진이 이어 준다
            broadcast = server.go_live()
            await harness.until(harness.recording, what="녹화 시작")
            broadcast.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
