"""Many channels on one worker: lookup failures keep sockets, paced tokens, lookup priority, fewer detail calls."""
import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from chat_worker import chzzk, fleet as fleet_mod
from chat_worker.fleet import Fleet
from chat_worker.protocol import Channel

from test_chat_worker import CHANNEL, MSG, SHOW


def serve_chat(handler):
    pytest.importorskip("websockets.asyncio.server")
    from websockets.asyncio.server import serve
    return serve(handler, "127.0.0.1", 0)


@pytest.mark.parametrize("error,name,reason", [(lambda: OSError("lookup timed out"), "OSError", None),
                                               (lambda: ValueError("missing room"), "ValueError", "missing room"),
                                               (lambda: chzzk.Restricted(), "Restricted", "restricted")])
def test_failed_poll_keeps_live_links(tmp_path, monkeypatch, capsys, error, name, reason):
    """Failing polls, even past STALE_LIMIT, must not drop a socket that still receives.
    Links that stay down end the session STALE_LIMIT after the last drop."""
    from chat_worker import __main__ as main
    connects = []

    async def exercise():
        worker = main.Worker(tmp_path, tmp_path, CHANNEL)
        worker.show = SHOW
        worker.links = 2
        worker.stagger, worker.backoff = 0, 0.1  # polls always fall into the gap before the links are back
        worker.poll_interval = 0.02
        worker.next_check = float("inf")
        polls = []
        kicks, refuse = [asyncio.Event()], asyncio.Event()

        def kick():  # drops the open sockets, not the ones that connect after it
            kicks.append(asyncio.Event())
            kicks[-2].set()

        async def handler(ws):
            if refuse.is_set():
                return await ws.close(1011)
            connects.append(1)
            gate = kicks[-1]
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=10100, bdy=dict(sid="session"))))
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=93101, bdy=[MSG])))
            await gate.wait()
            await ws.close(1011)

        async def lookup(channel, previous):
            if worker.live or polls:
                polls.append(1)
                raise error()
            return previous

        async def token(room):
            return "fake"

        async with serve_chat(handler) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "lookup", lookup)
            monkeypatch.setattr(chzzk, "token", token)
            monkeypatch.setattr(main, "STALE_LIMIT", 0.5)
            session = asyncio.create_task(worker.session())
            try:
                await asyncio.sleep(1.2)
                assert not session.done() and worker.live and len(polls) >= 3
                assert worker.state == "connected" and len(connects) == 2
                # Both sockets drop at once, long after the polls began to fail: they reconnect without a lookup.
                kick()
                before = len(polls)
                async with asyncio.timeout(2):
                    while not session.done() and not (len(connects) == 4 and len(worker.live) == 2):
                        await asyncio.sleep(0.005)
                assert not session.done() and len(polls) > before
            finally:
                refuse.set()
                kick()  # else a failed assertion waits for the server to close
            with pytest.raises(type(error())):
                await asyncio.wait_for(session, 5)

    asyncio.run(exercise())
    out = capsys.readouterr().out
    first = next(json.loads(line) for line in out.splitlines() if '"lookup_failed"' in line)
    assert first["error"] == name and first["reason"] == reason


def test_link_end_interrupts_waiting_poll(tmp_path, monkeypatch):
    """A link that ends while the poll waits in the shared queue ends the session at once."""
    from chat_worker.__main__ import Worker

    async def exercise():
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.show = SHOW
        worker.links = 1
        worker.poll_interval = 0.01
        worker.next_check = float("inf")
        waiting = asyncio.Event()

        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=10100, bdy=dict(sid="session"))))
            await ws.recv()
            await waiting.wait()
            await ws.send(json.dumps(dict(cmd=94015, bdy=dict(userId="me", penaltyType="BAN"))))
            await ws.wait_closed()

        async def lookup(channel, previous):
            waiting.set()
            await asyncio.Event().wait()

        async def token(room):
            return "fake"

        async def access_for(room, cookies):
            return "fake", "me"

        monkeypatch.setattr(chzzk, "access_for", access_for)

        async with serve_chat(handler) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "lookup", lookup)
            monkeypatch.setattr(chzzk, "token", token)
            with pytest.raises(chzzk.Restricted):
                await asyncio.wait_for(worker.session(), 2)

    asyncio.run(exercise())


def test_restricted_poll_still_ends_session(tmp_path, monkeypatch):
    from chat_worker.__main__ import Worker

    async def exercise():
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.show = SHOW
        worker.links = 1
        worker.poll_interval = 0.01
        worker.next_check = float("inf")

        async def handler(ws):
            await ws.recv()
            await ws.wait_closed()

        async def lookup(channel, previous):
            raise chzzk.Restricted

        async def token(room):
            return "fake"

        async with serve_chat(handler) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "lookup", lookup)
            monkeypatch.setattr(chzzk, "token", token)
            with pytest.raises(chzzk.Restricted):
                await asyncio.wait_for(worker.session(), 2)

    asyncio.run(exercise())


def adult_answers(monkeypatch):
    """What the public API really answers for an adult broadcast: code 200, and a room only with a login."""
    asked = []

    def fetch(url, cookie=None):
        asked.append(cookie is not None)
        return dict(status="OPEN", adult=True, chatChannelId="room" if cookie else None,
                    liveId=123, openDate=SHOW.opened, liveTitle=SHOW.title)

    monkeypatch.setattr(chzzk, "fetch", fetch)
    return asked


def test_adult_room_is_restricted(monkeypatch):
    adult_answers(monkeypatch)
    with pytest.raises(chzzk.Restricted):
        asyncio.run(chzzk.lookup(CHANNEL, None))
    # A missing room without the adult flag stays an ordinary failure.
    monkeypatch.setattr(chzzk, "fetch", lambda url: dict(status="OPEN", adult=False, chatChannelId=None))
    with pytest.raises(ValueError, match="missing room"):
        asyncio.run(chzzk.lookup(CHANNEL, None))


def test_adult_room_is_asked_again_with_cookies(tmp_path, monkeypatch):
    asked = adult_answers(monkeypatch)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        with pytest.raises(chzzk.Restricted):
            await fleet.lookup(CHANNEL, None)
        assert asked == [False]
        fleet.next = 0
        fleet.cookies = dict(NID_AUT="a", NID_SES="b")
        assert (await fleet.lookup(CHANNEL, None)).room == "room"
        assert asked[1] is False and all(asked[2:])

    asyncio.run(exercise())


def test_reason_never_quotes_a_response():
    assert chzzk.reason(ValueError("missing room")) == "missing room"
    assert chzzk.reason(chzzk.Penalized()) == "restricted"
    assert chzzk.reason(ValueError("Expecting value: secret")) is None
    assert chzzk.reason(OSError("missing room")) is None


def test_jitter_range():
    from chat_worker.__main__ import jitter
    values = [jitter(10) for _ in range(200)]
    assert all(5 <= v <= 15 for v in values) and max(values) - min(values) > 2


def test_tokens_are_spaced_and_held_while_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(fleet_mod, "TOKEN_GAP", 0.05)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        stamps = []

        async def take():
            await fleet.admit()
            stamps.append(time.monotonic())

        await asyncio.gather(*(take() for _ in range(4)))
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        assert min(gaps) >= 0.045
        fleet.blocked = time.monotonic() + 0.2
        begin = time.monotonic()
        await fleet.admit()
        assert time.monotonic() - begin >= 0.19

    asyncio.run(exercise())


def test_block_holds_new_connections(tmp_path):
    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        fleet.block()
        assert fleet.blocked - time.monotonic() > 250
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(fleet.admit(), 0.05)

    asyncio.run(exercise())


def test_stamp_after_gate_keeps_link_stagger(tmp_path):
    """Waiting at the fleet gate must not squeeze the two links of one channel together."""
    from chat_worker.__main__ import Worker

    async def exercise():
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.stagger = 0.1
        released = []

        class Gate:
            async def admit(self):
                await asyncio.sleep(0.15 if not released else 0)
                released.append(time.monotonic())

        worker.fleet = Gate()
        await asyncio.gather(worker.pause(0), worker.pause(1))
        assert abs(worker.attempts[0] - worker.attempts[1]) >= 0.099
        assert min(worker.attempts.values()) >= released[0] - 0.001

    asyncio.run(exercise())


def test_lookup_priority(tmp_path, monkeypatch):
    """First lookups, recovery and hint changes go ahead of routine polls; equal ranks keep their order."""
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.03)
    order = []

    async def lookup(channel, previous, cookies=None):
        order.append(channel.channel_id)
        return previous or SHOW

    monkeypatch.setattr(chzzk, "lookup", lookup)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        ids = {name: name * 32 for name in "abcde"}
        ch = {name: Channel(cid, name) for name, cid in ids.items()}
        fleet.hints = {ids["e"]: True}
        first = asyncio.create_task(fleet.lookup(ch["a"], SHOW))
        await asyncio.sleep(0)
        rest = [asyncio.create_task(fleet.lookup(ch["b"], SHOW)),
                asyncio.create_task(fleet.lookup(ch["c"], SHOW))]
        await asyncio.sleep(0)
        rest.append(asyncio.create_task(fleet.lookup(ch["d"], SHOW, urgent=True)))
        rest.append(asyncio.create_task(fleet.lookup(ch["e"], replace(SHOW, kind="off"))))
        await asyncio.gather(first, *rest)
        assert order == [ids[x] for x in "adebc"]
        # A hint that matches the last state is still answered without a lookup.
        assert await fleet.lookup(ch["e"], SHOW) == SHOW and len(order) == 5

    asyncio.run(exercise())


def test_cancelled_waiter_does_not_stall_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.03)
    gate = asyncio.Event()

    async def lookup(channel, previous, cookies=None):
        if channel.name == "slow":
            await gate.wait()
        return SHOW

    monkeypatch.setattr(chzzk, "lookup", lookup)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        holder = asyncio.create_task(fleet.lookup(Channel("a" * 32, "slow"), None))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(fleet.lookup(Channel("b" * 32, "x"), None))
        await asyncio.sleep(0.01)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        holder.cancel()  # cancelled while holding the turn: the turn must be given back
        await asyncio.gather(holder, return_exceptions=True)
        assert not fleet.busy
        assert await asyncio.wait_for(fleet.lookup(Channel("c" * 32, "x"), None), 1) == SHOW
        await fleet.close()

    asyncio.run(exercise())


def test_crashed_channel_task_is_made_again(tmp_path, capsys):
    made = []

    class Fake:
        def __init__(self, queue, root, channel):
            self.archive = SimpleNamespace(channel=channel)
            self.state, self.count, self.last, self.gap, self.show = "starting", 0, None, None, None
            made.append(self)

        async def run(self):
            if len(made) == 1:
                raise RuntimeError("boom")
            self.state = "connected"
            await asyncio.Event().wait()

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, Fake)
        cid = "a" * 32
        cfg = dict(limit=5, channels=[dict(id=cid, name="x", source="manual", enabled=True, keep=True)])
        await fleet.reconcile(cfg, "idle")
        await asyncio.sleep(0.01)
        await fleet.reconcile(cfg, "idle")
        assert made[0].state == "error" and fleet.restarts[cid][1] is not None
        count, due = fleet.restarts[cid]
        assert 25 <= due - time.monotonic() <= 31
        fleet.restarts[cid] = (count, time.monotonic() - 1)
        await fleet.reconcile(cfg, "idle")
        assert len(made) == 2 and fleet.jobs[cid][0] is made[1]
        await asyncio.sleep(0.01)
        await fleet.reconcile(cfg, "idle")
        assert cid not in fleet.restarts
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["channels"][cid]["state"] == "connected"
        events = json.loads((tmp_path / "events.json").read_text())["events"]
        assert [e["state"] for e in events] == ["restarted"]
        await fleet.close()

    asyncio.run(exercise())
    out = capsys.readouterr().out
    assert '"event": "channel_crash"' in out and '"error": "RuntimeError"' in out and "boom" not in out


def test_detail_skipped_for_same_broadcast(monkeypatch):
    """live-status carries no liveId; the same room, state and openDate mean the same broadcast."""
    calls = []
    state = dict(status="OPEN", chatChannelId="room", openDate=SHOW.opened, liveTitle=SHOW.title)

    def fetch(url, cookie=None):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("live-status"):
            return dict(state)
        return dict(status=state["status"], liveId=123, openDate=state.get("openDate", "2026-12-16 20:00:00"),
                    liveTitle=state["liveTitle"])

    monkeypatch.setattr(chzzk, "fetch", fetch)
    first = asyncio.run(chzzk.lookup(CHANNEL, None))
    assert calls == ["live-status", "live-detail"] and first.session == "123"
    calls.clear()
    assert asyncio.run(chzzk.lookup(CHANNEL, first)) is first and calls == ["live-status"]
    state["liveTitle"] = "새 제목"
    titled = asyncio.run(chzzk.lookup(CHANNEL, first))
    assert titled.title == "새 제목" and titled.session == first.session and titled.start == first.start
    calls.clear()
    state["status"] = "CLOSE"
    off = asyncio.run(chzzk.lookup(CHANNEL, titled))
    assert off.kind == "off" and calls == ["live-status", "live-detail"]
    calls.clear()
    assert asyncio.run(chzzk.lookup(CHANNEL, off)) is off and calls == ["live-status"]
    calls.clear()
    state.update(status="OPEN", openDate="2026-12-16 20:00:00")
    again = asyncio.run(chzzk.lookup(CHANNEL, off))
    assert again.kind == "live" and calls == ["live-status", "live-detail"]
    calls.clear()
    del state["openDate"]
    asyncio.run(chzzk.lookup(CHANNEL, again))
    assert calls == ["live-status", "live-detail"]


def test_gap_from_config_and_status(tmp_path, monkeypatch):
    """The lookup spacing comes from config.json (5~600 s, default 15) and status.json shows the queue."""
    from chat_worker import protocol

    async def lookup(channel, previous, cookies=None):
        return SHOW

    monkeypatch.setattr(chzzk, "lookup", lookup)
    base = dict(version=1, channels=[], delete=False, limit=5)
    assert protocol.validate(base) and protocol.validate(base | dict(gap=5))
    for bad in (4, 601, "5", True, 5.5):
        with pytest.raises(ValueError):
            protocol.validate(base | dict(gap=bad))

    class Idle:
        def __init__(self, queue, root, channel):
            self.archive = SimpleNamespace(channel=channel)
            self.state, self.count, self.last, self.gap, self.show = "connected", 0, None, None, None

        async def run(self):
            await asyncio.Event().wait()

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, Idle)
        cid = "a" * 32
        cfg = dict(limit=5, gap=5, channels=[dict(id=cid, name="x", source="manual", enabled=True, keep=True)])
        await fleet.reconcile(cfg, "idle")
        assert fleet.spacing == 5
        await fleet.lookup(Channel(cid, "x"), None)
        assert 4.5 <= fleet.next - time.monotonic() <= 5
        await fleet.reconcile(cfg, "idle")
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["lookup"] == dict(gap=5, queued=0, blocked=0, oldest=0, oldestDetect=0, oldestLive=0)
        assert abs(status["channels"][cid]["checked"] - time.time()) <= 2
        await fleet.reconcile({k: v for k, v in cfg.items() if k != "gap"}, "idle")
        assert fleet.spacing == fleet_mod.LOOKUP_GAP == 15
        fleet.block()
        await fleet.reconcile(cfg, "idle")
        assert json.loads((tmp_path / "status.json").read_text())["lookup"]["blocked"] >= 299
        await fleet.close()

    asyncio.run(exercise())


def test_off_air_channels_hold_no_sockets(tmp_path, monkeypatch):
    """Not kept: connect only while live, keep TAIL seconds after it ends, then back to checks only.
    Kept (recorder channels): connected off air too. Checks for idle channels each take their own queue place."""
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.01)
    monkeypatch.setattr(fleet_mod, "PROBE_EVERY", 0)
    monkeypatch.setattr(fleet_mod, "TAIL", 0.2)
    live = {}
    seen = []

    async def lookup(channel, previous, cookies=None):
        seen.append((channel.channel_id, previous))
        return replace(SHOW, kind="live" if live.get(channel.channel_id) else "off")

    monkeypatch.setattr(chzzk, "lookup", lookup)

    class Idle:
        def __init__(self, queue, root, channel):
            self.archive = SimpleNamespace(channel=channel)
            self.state, self.count, self.last, self.gap, self.show = "starting", 0, None, None, None

        async def run(self):
            await asyncio.Event().wait()

    async def settle(fleet, cfg):
        await fleet.reconcile(cfg, "idle")
        await asyncio.gather(*fleet.probes.values(), return_exceptions=True)
        await fleet.reconcile(cfg, "idle")

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, Idle)
        ids = [c * 32 for c in "abcd"]
        rows = [dict(id=cid, name=cid[0], source="manual", enabled=True) for cid in ids]
        rows[0]["keep"] = True
        cfg = dict(limit=10, channels=rows)
        await settle(fleet, cfg)
        assert list(fleet.jobs) == [ids[0]]
        assert {cid for cid, _ in seen} >= set(ids[1:])  # every idle channel got its own check
        live[ids[1]] = True
        seen.clear()
        await settle(fleet, cfg)
        assert sorted(fleet.jobs) == ids[:2]
        worker = fleet.jobs[ids[1]][0]
        assert worker.state == "switching" and worker.show.kind == "live"  # the probe result is reused
        assert all(prev is not None for cid, prev in seen if cid in ids[2:])  # known channels ask with the last result
        live[ids[1]] = False
        fleet.known[ids[1]] = False  # what the connected worker's own poll would record
        await settle(fleet, cfg)
        assert ids[1] in fleet.jobs  # ended, still inside the tail
        await asyncio.sleep(0.25)
        await settle(fleet, cfg)
        assert list(fleet.jobs) == [ids[0]]
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["idle"] == ids[1:] and status["waiting"] == []
        await fleet.close()
        assert not fleet.probes

    asyncio.run(exercise())


def test_recorder_channels_are_kept(monkeypatch):
    from live_recorder.platforms.chzzk.chat import control
    a, b, c = "a" * 32, "b" * 32, "c" * 32
    settings = dict(recording=True, excluded=[], channels=[dict(id=b, name="b", source="manual", enabled=True),
                                                          dict(id=c, name="c", source="manual", enabled=True)])
    recorder = [SimpleNamespace(channel_id=a, name="a", platform="chzzk"), SimpleNamespace(channel_id=b, name="b", platform="chzzk")]
    rows = {r["id"]: r for r in control.channels(settings, recorder, {}, [])}
    assert rows[a]["source"] == "recording" and fleet_mod.kept(rows[a])
    # Following recorder channels turned off (as on the dev recorder): a recorder channel added by hand is kept too.
    rows = {r["id"]: r for r in control.channels(dict(settings, recording=False), recorder, {}, [])}
    assert a not in rows and rows[b]["source"] == "manual"
    assert rows[b]["keep"] is True and fleet_mod.kept(rows[b])
    assert "keep" not in rows[c] and not fleet_mod.kept(rows[c])
    from chat_worker import protocol
    with pytest.raises(ValueError):
        protocol.validate(dict(version=1, limit=5, delete=False, channels=[dict(rows[c], keep="yes")]))
