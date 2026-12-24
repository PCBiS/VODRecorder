"""Lookup queue by deadline ((2)): rank 0 in order, routine checks by last check + target age,
a waiting poll moved up when its sockets drop."""
import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

from chat_worker import chzzk, fleet as fleet_mod
from chat_worker.fleet import Fleet
from chat_worker.protocol import Channel

import pytest

from test_chat_worker import CHANNEL, SHOW

OFF = replace(SHOW, kind="off")


def ids(names):
    return {n: n * 32 for n in names}


class Idle:
    def __init__(self, queue, root, channel):
        self.archive = SimpleNamespace(channel=channel)
        self.state, self.count, self.last, self.gap, self.show = "connected", 0, None, None, None

    async def run(self):
        await asyncio.Event().wait()


def recorder(monkeypatch, gate=None, order=None):
    async def lookup(channel, previous, cookies=None):
        if gate and channel.name == "slow":
            await gate.wait()
        if order is not None:
            order.append(channel.channel_id)
        return previous or OFF
    monkeypatch.setattr(chzzk, "lookup", lookup)


@pytest.mark.parametrize("first_fails", [False, True])
def test_hint_mismatch_only_hurries_once_per_change(tmp_path, monkeypatch, first_fails):
    ranks = []
    fail = first_fails

    async def turn(rank, deadline, cid):
        ranks.append(rank)

    async def lookup(channel, previous):
        nonlocal fail
        if fail:
            fail = False
            raise OSError("lookup failed")
        return OFF

    monkeypatch.setattr(chzzk, "lookup", lookup)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, Idle)
        monkeypatch.setattr(fleet, "turn", turn)
        row = dict(id=CHANNEL.channel_id, name=CHANNEL.name, source="recording", enabled=True, open=True)
        cfg = dict(limit=1, channels=[row])
        await fleet.reconcile(cfg, "idle")
        if first_fails:
            with pytest.raises(OSError, match="lookup failed"):
                await fleet.lookup(CHANNEL, OFF)
        else:
            assert await fleet.lookup(CHANNEL, OFF) is OFF
        await fleet.reconcile(cfg, "idle")  # Same hint in the next config read.
        assert await fleet.lookup(CHANNEL, OFF) is OFF
        assert await fleet.lookup(CHANNEL, OFF, urgent=True) is OFF
        row["open"] = False
        await fleet.reconcile(cfg, "idle")
        assert await fleet.lookup(CHANNEL, OFF) is OFF
        row["open"] = True
        await fleet.reconcile(cfg, "idle")
        assert await fleet.lookup(CHANNEL, OFF) is OFF
        assert await fleet.lookup(CHANNEL, OFF) is OFF
        await fleet.close()
        assert ranks == [0, 1, 0, 0, 1]

    asyncio.run(exercise())


def test_routine_checks_go_by_deadline(tmp_path, monkeypatch):
    """A live check that queued first waits behind a later start check that is due sooner; rank 0 stays in order."""
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.01)
    gate, order = asyncio.Event(), []
    recorder(monkeypatch, gate, order)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        c = ids("dlxyz")
        now = time.monotonic()
        fleet.checked.update({c["d"]: now - 90, c["l"]: now - 100})
        holder = asyncio.create_task(fleet.lookup(Channel("s" * 32, "slow"), None))
        await asyncio.sleep(0)
        tasks = [asyncio.create_task(fleet.lookup(Channel(c["l"], "l"), SHOW, kind="live"))]  # due now + 200
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(fleet.lookup(Channel(c["d"], "d"), OFF, kind="detect")))  # due now + 30
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(fleet.lookup(Channel(c["x"], "x"), None, urgent=True)))
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(fleet.lookup(Channel(c["y"], "y"), None, urgent=True)))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(holder, *tasks)
        assert order[1:] == [c[n] for n in "xydl"]
        await fleet.close()

    asyncio.run(exercise())










def test_hurry_moves_a_waiting_poll_up(tmp_path, monkeypatch):
    """A live poll queued for a late deadline goes ahead of a sooner routine check once its sockets drop."""
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.01)
    gate, order = asyncio.Event(), []
    recorder(monkeypatch, gate, order)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        c = ids("lo")
        now = time.monotonic()
        fleet.checked.update({c["l"]: now - 10, c["o"]: now - 100})
        holder = asyncio.create_task(fleet.lookup(Channel("s" * 32, "slow"), None))
        await asyncio.sleep(0)
        live = asyncio.create_task(fleet.lookup(Channel(c["l"], "l"), SHOW, kind="live"))  # due now + 290
        other = asyncio.create_task(fleet.lookup(Channel(c["o"], "o"), OFF))  # due now + 20
        await asyncio.sleep(0)
        fleet.hurry(c["l"], "live")  # not earlier: nothing moves
        assert sum(1 for e in fleet.waiters if not e[-1].done()) == 2
        fleet.hurry(c["l"], "detect")  # due now + 110: earlier, still after o
        fleet.checked[c["l"]] = now - 200
        fleet.hurry(c["l"], "detect")  # due now - 80: ahead of o
        assert sum(1 for e in fleet.waiters if not e[-1].done()) == 2
        gate.set()
        await asyncio.gather(holder, live, other)
        assert order[1:] == [c["l"], c["o"]] and not fleet.pending
        await fleet.close()

    asyncio.run(exercise())


def test_status_with_waiters_and_kinds(tmp_path, monkeypatch):
    """reconcile works while checks wait in the queue, and status.json shows the oldest check of each kind."""
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.01)
    gate = asyncio.Event()
    recorder(monkeypatch, gate)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, Idle)
        c = ids("kn")
        now = time.monotonic()
        fleet.checked.update({c["n"]: now - 50})
        fleet.known[c["k"]] = True
        rows = [dict(id=c["k"], name="k", source="manual", enabled=True, keep=True),
                dict(id=c["n"], name="n", source="manual", enabled=True)]
        holder = asyncio.create_task(fleet.lookup(Channel("s" * 32, "slow"), None))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(fleet.lookup(Channel("w" * 32, "w"), None))
        await asyncio.sleep(0)
        fleet.checked[c["k"]] = now - 20
        await fleet.reconcile(dict(limit=1, gap=5, channels=rows), "idle")
        lookup = json.loads((tmp_path / "status.json").read_text())["lookup"]
        assert lookup["queued"] >= 1
        assert (lookup["oldestLive"], lookup["oldestDetect"]) == (20, 50)
        assert lookup["oldest"] == 50
        gate.set()
        await asyncio.gather(holder, waiter)
        await fleet.close()

    asyncio.run(exercise())


def test_worker_kind(tmp_path):
    from chat_worker.__main__ import Worker
    worker = Worker(tmp_path, tmp_path, Channel("a" * 32, "a"))
    assert worker.kind() == "detect"  # nothing known yet
    worker.show = SHOW
    assert worker.kind() == "detect"  # live, but no socket is up
    worker.live.add(0)
    assert worker.kind() == "live"
    worker.stale = time.monotonic()
    assert worker.kind() == "detect"  # the last poll failed
    worker.stale = None
    worker.show = OFF
    assert worker.kind() == "detect"  # a kept channel off air: its poll is a start check


def test_dropped_links_move_the_waiting_poll_up(tmp_path, monkeypatch):
    """Both links of a live session drop while its poll waits in the queue: the poll is moved up (Fleet.hurry)."""
    pytest.importorskip("websockets.asyncio.server")
    from websockets.asyncio.server import serve
    from chat_worker.__main__ import Worker
    monkeypatch.setattr(fleet_mod, "LOOKUP_GAP", 0.01)
    monkeypatch.setattr(fleet_mod, "TOKEN_GAP", 0)
    gate = asyncio.Event()
    recorder(monkeypatch, gate)

    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        cid = CHANNEL.channel_id
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.fleet, worker.show, worker.links = fleet, SHOW, 2
        worker.poll_interval, worker.stagger, worker.backoff = 0.3, 0, 5  # both links up before the poll
        worker.next_check = float("inf")
        fleet.checked[cid] = time.monotonic() - 10
        drop, sockets = asyncio.Event(), []

        async def handler(ws):
            sockets.append(ws)
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=10100, bdy=dict(sid="session"))))
            await ws.recv()
            await drop.wait()
            await ws.close(1011)

        async def token(room):
            return "fake"

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "token", token)
            holder = asyncio.create_task(fleet.lookup(Channel("s" * 32, "slow"), None))
            await asyncio.sleep(0)
            session = asyncio.create_task(worker.session())
            for _ in range(200):
                if cid in fleet.pending and len(worker.live) == 2:
                    break
                await asyncio.sleep(0.01)
            queued = fleet.pending[cid][1]
            assert worker.kind() == "live" and queued > time.monotonic() + 250
            drop.set()
            for _ in range(200):
                if not worker.live and fleet.pending[cid][1] < queued:
                    break
                await asyncio.sleep(0.01)
            assert fleet.pending[cid][1] <= time.monotonic() + 111
            session.cancel()
            gate.set()
            await asyncio.gather(session, holder, return_exceptions=True)
            await fleet.close()

    asyncio.run(exercise())
