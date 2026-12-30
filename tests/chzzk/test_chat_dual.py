"""Dual receive: several receive links in one session, fed by a fake websocket `connect`."""
import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from chat_worker import chzzk
from chat_worker.__main__ import Worker, link_count
from chat_worker.archive import Broadcast
from chat_worker.fleet import Fleet
from chat_worker.protocol import Channel

pytest.importorskip("websockets.asyncio.client")

CHANNEL = Channel("a" * 32, "채널")
NOW = datetime(2026, 12, 14, 18, 2, 3, tzinfo=UTC)
SHOW = Broadcast("room", "123", "2026-12-15 03:02:03", "제목", "live", NOW)
T0 = 1797271323000
CONNECT = dict(cmd=10100, bdy=dict(sid="s"))


def msg(n):
    return dict(msgTime=T0 + n * 1000, msg=f"text-{n}", msgTypeCode=1,
                profile=json.dumps(dict(nickname="nick", userIdHash="uid")))


def chat(*numbers):
    return dict(cmd=93101, bdy=[msg(n) for n in numbers])


class Ws:
    """Plays a script: dict -> frame, Exception -> raised by recv, Event -> waited for, callable -> called."""

    def __init__(self, script):
        self.script = list(script)
        self.closed = False
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        while self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
            elif callable(item):
                item()
            else:
                return json.dumps(item)
        await asyncio.sleep(3600)


class Net:
    """Fake `connect`. Connection k (in connect order) plays plans[k]; later ones play `default`."""

    def __init__(self, plans, default=(CONNECT,)):
        self.plans, self.default = list(plans), list(default)
        self.times, self.sockets = [], []

    def __call__(self, url, **kwargs):
        net = self

        class Context:
            async def __aenter__(self):
                net.times.append(time.monotonic())
                index = len(net.sockets)
                self.ws = Ws(net.plans[index] if index < len(net.plans) else net.default)
                net.sockets.append(self.ws)
                return self.ws

            async def __aexit__(self, *exc):
                self.ws.closed = True

        return Context()


def raises(exc):
    def fail():
        raise exc
    return fail


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("CHAT_DIAG", raising=False)
    monkeypatch.delenv("CHAT_LINKS", raising=False)
    (tmp_path / "q").mkdir()
    (tmp_path / "data").mkdir()

    async def lookup(*args):
        return SHOW

    async def token(room):
        return "synthetic-access"

    monkeypatch.setattr(chzzk, "lookup", lookup)
    monkeypatch.setattr(chzzk, "token", token)
    monkeypatch.setattr(chzzk, "endpoint", lambda room: "ws://fake.invalid")

    def make(plans=(), default=(CONNECT,), **attrs):
        net = Net(plans, default)
        monkeypatch.setattr("websockets.asyncio.client.connect", net)
        worker = Worker(tmp_path / "q", tmp_path / "data", CHANNEL)
        worker.show = SHOW
        worker.next_check = float("inf")
        worker.stagger, worker.backoff, worker.poll_interval = 0.05, 0.02, 0.5
        for name, value in attrs.items():
            setattr(worker, name, value)
        return worker, net

    return make


async def until(check, limit=4):
    end = time.monotonic() + limit
    while not check():
        assert time.monotonic() < end, "timeout"
        await asyncio.sleep(0.005)


def diag_lines(tmp_path):
    base = next((tmp_path / "data/.chat-diag").iterdir())
    return [json.loads(x) for f in sorted(base.glob("events-*.jsonl")) for x in f.read_text().splitlines()]


def rows(tmp_path):
    return [json.loads(line) for path in sorted((tmp_path / "data").rglob("*.jsonl"))
            for line in path.read_text().splitlines()]


async def stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


def test_link_count(env, monkeypatch):
    for value, expected in [(None, 2), ("2", 2), ("1", 1), (" 1 ", 1), ("0", 2), ("3", 2), ("x", 2), ("", 2)]:
        link_env = {} if value is None else {"CHAT_LINKS": value}
        assert link_count(link_env) == expected
    assert env()[0].links == 2 and env()[0].stagger == 0.05
    monkeypatch.setenv("CHAT_LINKS", "1")
    assert env()[0].links == 1
    monkeypatch.setenv("CHAT_LINKS", "bogus")
    assert env()[0].links == 2


def test_both_links_deliver_same_messages_stored_once(env, tmp_path):
    worker, net = env([[CONNECT, chat(1, 2, 3)], [CONNECT, chat(2, 3, 4)]])

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(net.sockets) == 2 and worker.count >= 4)
        await asyncio.sleep(0.05)
        await stop(task)

    asyncio.run(go())
    assert worker.count == 4 and sorted(r["message"] for r in rows(tmp_path)) == [f"text-{n}" for n in (1, 2, 3, 4)]


def test_message_only_on_second_link_is_stored(env, tmp_path):
    worker, net = env([[CONNECT, chat(1)], [CONNECT, chat(1, 2)]])

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: worker.count == 2)
        await stop(task)

    asyncio.run(go())
    assert [r["message"] for r in rows(tmp_path)] == ["text-1", "text-2"]


def test_stagger_between_connect_attempts(env):
    worker, net = env(stagger=0.2)

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(net.sockets) == 2)
        await stop(task)

    asyncio.run(go())
    assert net.times[1] - net.times[0] >= 0.18


def test_link_drop_keeps_other_link_no_gap(env, capsys):
    second_up, dropped = asyncio.Event(), []
    worker, net = env([[CONNECT, chat(1), second_up, OSError("drop")],
                       [CONNECT, chat(2), second_up.set, chat(3)],
                       [CONNECT, chat(4)]])

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(net.sockets) == 3 and worker.count == 4)
        assert worker.state == "connected" and worker.live
        dropped.append(net.sockets[0].closed)
        await stop(task)

    asyncio.run(go())
    out = capsys.readouterr().out
    assert "gap_start" not in out and "gap_end" not in out
    assert dropped == [True]
    # the dropped link waited its backoff and also stayed stagger away from the other link's attempt
    assert net.times[2] - net.times[1] >= 0.045


def test_both_links_down_one_gap_then_end(env, capsys):
    drop, up, states = asyncio.Event(), [], []
    first = lambda: up.append(1)
    worker, net = env([[CONNECT, first, drop, OSError("a")], [CONNECT, first, drop, OSError("b")]],
                      default=(CONNECT, chat(9)))
    original = worker.transition
    worker.transition = lambda state: (states.append(state), original(state))[1]

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(up) == 2)
        await asyncio.sleep(0.02)
        drop.set()
        await until(lambda: len(net.sockets) == 4 and worker.count == 1)
        await stop(task)

    asyncio.run(go())
    out = capsys.readouterr().out
    assert out.count("gap_start") == 1 and out.count("gap_end") == 1
    # aggregate state only: no report per link
    assert states == ["connected", "retry", "connected"]


def test_second_link_up_does_not_report_again(env):
    worker, net = env([[CONNECT], [CONNECT]])
    states = []
    original = worker.transition
    worker.transition = lambda state: (states.append(state), original(state))[1]

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(worker.live) == 2)
        await stop(task)

    asyncio.run(go())
    assert states == ["connected"]


def test_backoff_doubles_per_link(env, tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_DIAG", "1")
    from chat_worker import __main__ as main
    monkeypatch.setattr(main, "jitter", lambda seconds: seconds)  # this test checks the doubling; spread is tested apart
    worker, net = env(default=[OSError("down")], stagger=0, backoff=0.04)

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: len(net.sockets) >= 10)
        await stop(task)

    asyncio.run(go())
    lines = diag_lines(tmp_path)
    for link in (0, 1):
        times = [r["ts"] / 1000 for r in lines if r.get("what") == "connect" and r["link"] == link]
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert len(gaps) >= 3 and gaps[0] >= 0.035 and gaps[1] >= 0.075 and gaps[2] >= 0.155


@pytest.mark.parametrize("error", [chzzk.Restricted, chzzk.Throttled])
def test_restricted_on_one_link_stops_all(env, error):
    worker, net = env([[CONNECT], [CONNECT, raises(error())]])

    async def go():
        with pytest.raises(error):
            await asyncio.wait_for(worker.session(), 4)
        assert all(ws.closed for ws in net.sockets) and len(net.sockets) == 2
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    asyncio.run(go())


def signed_in(monkeypatch, uid="me"):
    async def access_for(room, cookies):
        return "synthetic-access", uid
    monkeypatch.setattr(chzzk, "access_for", access_for)


def test_restricted_reaches_run_handling(env, monkeypatch):
    signed_in(monkeypatch)
    worker, net = env([[CONNECT], [CONNECT, dict(cmd=94015, bdy=dict(userId="me", penaltyType="BAN"))]])

    async def go():
        task = asyncio.create_task(worker.run())
        await until(lambda: worker.state == "restricted")
        assert all(ws.closed for ws in net.sockets)
        await stop(task)

    asyncio.run(go())


OTHERS = [dict(cmd=94005, bdy=dict(quitUserIdList=["other"])), dict(cmd=94006, bdy=dict(userId="other")),
          dict(cmd=94015, bdy=dict(userId="other", penaltyType="BAN")),
          dict(cmd=94006, bdy=dict(userId="me")), dict(cmd=94015, bdy=dict(userId="me", penaltyType="MUTE"))]


@pytest.mark.parametrize("signed", [False, True])
def test_penalty_notice_for_someone_else_keeps_session(env, tmp_path, monkeypatch, signed):
    """Notices about another user in the room do not stop either link (anonymous or signed in)."""
    if signed:
        signed_in(monkeypatch)
    worker, net = env([[CONNECT, *OTHERS, chat(1)], [CONNECT, *OTHERS, chat(2)]])

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: worker.count == 2)
        await asyncio.sleep(0.05)
        assert not task.done() and len(net.sockets) == 2 and not any(ws.closed for ws in net.sockets)
        assert worker.state == "connected"
        await stop(task)

    asyncio.run(go())
    assert sorted(r["message"] for r in rows(tmp_path)) == ["text-1", "text-2"]


@pytest.mark.parametrize("notice", [dict(cmd=94015, bdy=dict(userId="me", penaltyType="BAN")),
                                    dict(cmd=94015, bdy=json.dumps(dict(userId="me"))),
                                    dict(cmd=94005, bdy=dict(quitUserIdList=["other", "me"]))])
def test_penalty_notice_for_this_account_is_restricted(env, monkeypatch, notice):
    """A kick or ban naming the signed-in account still ends the session as restricted."""
    signed_in(monkeypatch)
    worker, net = env([[CONNECT], [CONNECT, notice]])

    async def go():
        with pytest.raises(chzzk.Penalized):
            await asyncio.wait_for(worker.session(), 4)
        assert all(ws.closed for ws in net.sockets)

    asyncio.run(go())


def test_penalized():
    ban = dict(userId="me", penaltyType="BAN")
    assert chzzk.penalized(94015, ban, "me") and chzzk.penalized(94015, '{"userId": "me"}', "me")
    assert chzzk.penalized(94005, dict(quitUserIdList=["a", "me"]), "me")
    assert not chzzk.penalized(94015, ban, None) and not chzzk.penalized(94015, ban, "")
    for penalty_type in ("MUTE", "CANCEL", None):
        assert not chzzk.penalized(94015, dict(userId="me", penaltyType=penalty_type), "me")
    assert not chzzk.penalized(94015, dict(userId="other", actorId="me", penaltyType="BAN"), "me")
    assert not chzzk.penalized(94005, dict(quitUserIdList="me"), "me") and not chzzk.penalized(94005, dict(userId="me"), "me")
    assert not chzzk.penalized(94006, dict(userId="me"), "me")
    assert not chzzk.penalized(94015, None, "me") and not chzzk.penalized(94015, ["me"], "me")
    assert not chzzk.penalized(94015, "not json", "me")
    assert issubclass(chzzk.Penalized, chzzk.Restricted)


def test_disk_space_ends_whole_session(env):
    worker, net = env([[CONNECT, chat(1)], [CONNECT]])

    def full(item, recent, link=0):
        raise OSError("space")

    worker.save = full

    async def go():
        with pytest.raises(OSError, match="space"):
            await asyncio.wait_for(worker.session(), 4)
        assert all(ws.closed for ws in net.sockets)

    asyncio.run(go())


def test_room_switch_cancels_both_links(env, monkeypatch):
    from dataclasses import replace
    worker, net = env(stagger=0.02, poll_interval=0.05)
    seen = []

    async def lookup(*args):
        if len(net.sockets) < 2:
            return SHOW
        seen.append(1)
        return replace(SHOW, room="next")

    monkeypatch.setattr(chzzk, "lookup", lookup)

    async def go():
        await asyncio.wait_for(worker.session(), 4)
        assert worker.state == "switching" and worker.show.room == "next"
        assert len(net.sockets) == 2 and all(ws.closed for ws in net.sockets)
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    asyncio.run(go())



def test_recording_chat_uses_updated_title_without_reconnecting(env, tmp_path, monkeypatch):
    async def go():
        polled = asyncio.Event()
        worker, net = env([[CONNECT, chat(1), polled, chat(2)]], links=1, poll_interval=0.05)
        fleet = Fleet(worker.queue, worker.archive.root, Worker)
        fleet.hints[CHANNEL.channel_id] = True
        worker.fleet = fleet
        updated = replace(SHOW, title="바뀐 제목")

        async def lookup(*args):
            return updated

        report = worker.report

        def report_after_poll(state):
            report(state)
            if fleet.shows.get(CHANNEL.channel_id) == updated:
                polled.set()

        monkeypatch.setattr(chzzk, "lookup", lookup)
        monkeypatch.setattr(worker, "report", report_after_poll)
        task = asyncio.create_task(worker.session())
        try:
            await until(lambda: worker.count == 2 or task.done())
            assert not task.done() and len(net.sockets) == 1 and not net.sockets[0].closed
            assert [row["broadcast"]["title"] for row in rows(tmp_path)] == [SHOW.title, updated.title]
        finally:
            await stop(task)

    asyncio.run(go())


def test_single_link_equals_old_behaviour(env):
    worker, net = env([[CONNECT, chat(1), OSError("drop")]], links=1, stagger=0.0)

    async def go():
        with pytest.raises(OSError, match="drop"):
            await asyncio.wait_for(worker.session(), 4)
        await asyncio.sleep(0.1)

    asyncio.run(go())
    assert len(net.sockets) == 1 and worker.count == 1 and net.sockets[0].closed
    assert worker.state == "connected"   # run() makes the retry transition, as before


def test_diag_lines_carry_link(env, tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_DIAG", "1")
    worker, net = env([[CONNECT, chat(1)], [CONNECT, chat(2), OSError("drop")]])

    async def go():
        task = asyncio.create_task(worker.session())
        await until(lambda: worker.count == 2 and any(ws.closed for ws in net.sockets))
        await asyncio.sleep(0.05)
        await stop(task)

    asyncio.run(go())
    lines = diag_lines(tmp_path)
    life = [r for r in lines if r["stage"] == "life"]
    assert {r["link"] for r in life} == {0, 1}
    assert {(r["link"], r["what"]) for r in life} >= {(0, "connect"), (0, "connected"), (1, "connect"),
                                                      (1, "connected"), (1, "error"), (1, "disconnect")}
    recvs = [r for r in lines if r["stage"] == "recv"]
    assert sorted(r["link"] for r in recvs) == [0, 1]
    saves = [r for r in lines if r["stage"] == "save"]
    assert {r["link"] for r in saves} == {0, 1} and len(saves) == 2
    text = json.dumps(lines)
    assert "text-1" not in text and "nick" not in text and "uid" not in text and "synthetic-access" not in text


@pytest.mark.parametrize("same_start", [False, True])
def test_new_broadcast_in_same_room_switches_files(env, tmp_path, monkeypatch, same_start):
    from dataclasses import replace
    from datetime import timedelta

    changed = asyncio.Event()
    worker, net = env([[CONNECT, chat(1), changed, chat(2)]], stagger=0.02, poll_interval=0.05)
    new = replace(SHOW, session="456")
    if not same_start:
        new = replace(new, opened="2026-12-15 03:03:03", start=SHOW.start + timedelta(minutes=1))

    async def lookup(*args):
        return new

    monkeypatch.setattr(chzzk, "lookup", lookup)

    async def go():
        task = asyncio.create_task(worker.run())
        try:
            await until(lambda: worker.count == 1 and worker.show is new, limit=1)
            assert not net.sockets[0].closed  # 같은 방이면 받던 접속을 끊지 않는다
            changed.set()
            await until(lambda: worker.count == 2, limit=1)
            assert not net.sockets[0].closed
        finally:
            await stop(task)
        files = (tmp_path / "data").rglob("*_live.jsonl")
        sessions = [[json.loads(line)["broadcast"]["liveId"] for line in f.read_text().splitlines()] for f in files]
        assert sorted(sessions) == [["123"], ["456"]]

    worker.state = "switching"
    asyncio.run(go())
