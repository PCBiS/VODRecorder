import asyncio
import json
import os
from datetime import UTC, datetime

import pytest

from chat_worker.archive import Archive, Broadcast
from chat_worker.protocol import Channel, LIMIT, publish, read_config

CHANNEL = Channel("a" * 32, "../테스트 채널")
NOW = datetime(2026, 12, 14, 18, 2, 3, tzinfo=UTC)
SHOW = Broadcast("room", "123", "2026-12-15 03:02:03", "제목", "live", NOW)
MSG = dict(msgTime=1797271323000, msg="hello", msgTypeCode=1,
           profile=json.dumps(dict(nickname="닉", userIdHash="user")))
CONFIG = dict(version=1, channelId=CHANNEL.channel_id, name=CHANNEL.name, enabled=True)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"enabled": 1}, {"name": " "},
    {"channelId": "../escape"}, {"extra": 1}, {"name": "a" * LIMIT},
])
def test_reject_config(tmp_path, change):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG | change))
    with pytest.raises(ValueError):
        read_config(tmp_path)


def test_queue(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(CONFIG))
    assert read_config(tmp_path) == CHANNEL
    path.write_text(json.dumps(CONFIG | {"enabled": False}))
    assert read_config(tmp_path) is None
    (tmp_path / "status.json").symlink_to(path)
    publish(tmp_path, "status.json", state="idle")
    assert json.loads((tmp_path / "status.json").read_text()) == {"state": "idle", "version": 1}
    assert read_config(tmp_path) is None
    path.unlink()
    path.symlink_to(tmp_path / "status.json")
    with pytest.raises(OSError):
        read_config(tmp_path)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(ValueError):
        read_config(tmp_path)


@pytest.mark.parametrize("code,event", [(1, "chat"), (10, "donation"), (11, "subscription"),
                                        (12, "subscription"), (30, "system")])
def test_archive(tmp_path, code, event):
    archive = Archive(tmp_path, CHANNEL)
    raw = MSG | dict(msgTypeCode=code, msgStatusType="HIDDEN", extras='{"amount":1}')
    assert archive.write(SHOW, raw, True, NOW)
    assert not archive.write(SHOW, raw, False, NOW)
    path = tmp_path / "테스트_채널/261215_03h02m03s_테스트_채널_live.jsonl"
    row = json.loads(path.read_text())
    assert "hello" not in path.read_text()
    assert row["event"] == event and row["hidden"] and row["recent"]
    assert row["extras"]["amount"] == 1 and row["user"]["id"] == "user"
    assert row["recordedAt"] == "2026-12-14T18:02:03.000Z"
    assert row["broadcast"]["sessionId"] == "123"
    path.with_suffix(".jsonl.gz").touch()
    with pytest.raises(ValueError):
        archive.write(SHOW, MSG, False, NOW)


def test_subscription_gifts_at_the_same_time(tmp_path):
    def gift(number, receiver):
        extras = dict(giftId=number, giftTierName="1티어", giftType="SUBSCRIPTION_GIFT_RECEIVER",
                      receiverUserIdHash=receiver, receiverNickname="받는 사람")
        return MSG | dict(msgTypeCode=12, msg="", extras=json.dumps(extras))

    archive = Archive(tmp_path, CHANNEL)
    gifts = [gift("g1", "a"), gift("g1", "b"), gift("g2", "b")]
    assert all(archive.write(SHOW, raw, False, NOW) for raw in gifts)
    assert not any(archive.write(SHOW, raw, True, NOW) for raw in gifts)  # 다른 접속이나 최근 채팅으로 다시 온 것
    path = tmp_path / "테스트_채널/261215_03h02m03s_테스트_채널_live.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["event"] for row in rows] == ["subscription"] * 3
    assert [row["extras"]["receiverUserIdHash"] for row in rows] == ["a", "b", "b"]
    again = Archive(tmp_path, CHANNEL)  # 다시 시작해 원본에서 읽은 뒤에도 같은 것으로 본다
    assert not any(again.write(SHOW, raw, True, NOW) for raw in gifts)


def test_archive_directory_link(tmp_path):
    archive = Archive(tmp_path, CHANNEL)
    (tmp_path / archive.name).symlink_to(tmp_path)
    with pytest.raises(OSError):
        archive.write(SHOW, MSG, False, NOW)


def test_lookup_and_auth(monkeypatch):
    from chat_worker import chzzk
    state = {"status": "OPEN", "chatChannelId": "room"}
    calls = []

    def fetch(url):
        calls.append(url)
        if "access-token" in url:
            return {"accessToken": "fake"}
        return state | dict(liveId=123, openDate=SHOW.opened, liveTitle=SHOW.title)

    monkeypatch.setattr(chzzk, "fetch", fetch)
    assert asyncio.run(chzzk.lookup(CHANNEL, None)) == SHOW
    assert asyncio.run(chzzk.token("room")) == "fake"
    assert calls[-1].endswith("?channelId=room&chatType=STREAMING")
    assert chzzk.endpoint("room") == f"wss://kr-ss{sum(map(ord, 'room')) % 9 + 1}.chat.naver.com/chat"
    state["status"] = "CLOSE"
    off = asyncio.run(chzzk.lookup(CHANNEL, SHOW))
    assert off.session == SHOW.session and off.kind == "off"
    assert asyncio.run(chzzk.lookup(CHANNEL, off)) == off
    state["chatChannelId"] = "room&other=1"
    with pytest.raises(ValueError):
        asyncio.run(chzzk.lookup(CHANNEL, off))


def test_websocket_reconnect(tmp_path, monkeypatch, capsys):
    pytest.importorskip("websockets.asyncio.server")
    from websockets.asyncio.server import serve
    from chat_worker import chzzk
    from chat_worker.__main__ import Worker

    async def exercise():
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.delay = 0.01
        worker.next_check = float("inf")
        complete = asyncio.Event()
        received = []

        async def handler(ws):
            received.append(json.loads(await ws.recv()))
            await ws.send(json.dumps(dict(cmd=10100, bdy=dict(sid="session"))))
            received.append(json.loads(await ws.recv()))
            await ws.send('{"cmd":0}')
            received.append(json.loads(await ws.recv()))
            await ws.send(json.dumps(dict(cmd=15101, bdy=dict(messageList=[MSG]))))
            await ws.send(json.dumps(dict(cmd=93101, bdy=[None, MSG])))
            if len(received) > 3:
                await ws.send(json.dumps(dict(cmd=93102, bdy=[MSG | dict(msgTypeCode=10)])))
                while worker.count < 2:
                    await asyncio.sleep(0.005)
                    if ws.close_code is not None:
                        return
                complete.set()
                await ws.wait_closed()

        async def lookup(*args):
            return SHOW

        async def token(room):
            return "synthetic-access"

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "lookup", lookup)
            monkeypatch.setattr(chzzk, "token", token)
            task = asyncio.create_task(worker.run())
            try:
                await asyncio.wait_for(complete.wait(), 4)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert [item["cmd"] for item in received] == [100, 5101, 10000] * 2
        assert received[0]["bdy"]["auth"] == "READ" and received[0]["bdy"]["uid"] is None
        assert received[1]["bdy"]["recentMessageCount"] == 50

    asyncio.run(exercise())
    log = capsys.readouterr()
    assert "gap_start" in log.out and "gap_end" in log.out
    assert "synthetic-access" not in log.out + log.err + (tmp_path / "status.json").read_text()
    rows = next(tmp_path.rglob("*.jsonl")).read_text().splitlines()
    assert [json.loads(row)["event"] for row in rows] == ["chat", "donation"]


def test_disk_pause_resume(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from chat_worker.__main__ import Worker

    worker = Worker(tmp_path, tmp_path, CHANNEL)
    for free, expected in [(10, True), (9, False), (11, False), (12, True)]:
        monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=free * 1024**3))
        worker.next_check = 0
        assert worker.space() is expected


def test_live_to_off(tmp_path, monkeypatch):
    pytest.importorskip("websockets.asyncio.server")
    from dataclasses import replace
    from websockets.asyncio.server import serve
    from chat_worker import chzzk
    from chat_worker.__main__ import Worker

    async def exercise():
        worker = Worker(tmp_path, tmp_path, CHANNEL)
        worker.show = SHOW
        worker.poll_interval = 0.02
        worker.next_check = float("inf")
        switched = asyncio.Event()

        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=10100, bdy=dict(sid="session"))))
            await ws.recv()
            await ws.send(json.dumps(dict(cmd=93101, bdy=[MSG])))
            await switched.wait()
            await ws.send(json.dumps(dict(cmd=93101, bdy=[MSG | dict(msg="off")])))
            await ws.wait_closed()

        async def lookup(channel, previous):
            if worker.count == 0:
                return SHOW
            if worker.count == 1:
                switched.set()
                return replace(SHOW, kind="off")
            return replace(SHOW, room="next")

        async def token(room):
            return "fake"

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(chzzk, "endpoint", lambda room: f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(chzzk, "lookup", lookup)
            monkeypatch.setattr(chzzk, "token", token)
            await asyncio.wait_for(worker.session(), 4)
            assert worker.state == "switching" and worker.show.room == "next"

    asyncio.run(exercise())
    for kind, message in [("live", "hello"), ("off", "off")]:
        path = next(tmp_path.rglob(f"*_{kind}.jsonl"))
        row = json.loads(path.read_text())
        assert row["broadcast"]["kind"] == kind and row["message"] == message


@pytest.mark.parametrize("code,error", [(429, "Throttled"), (42601, "Restricted")])
def test_access_denied(monkeypatch, code, error):
    from io import BytesIO
    from types import SimpleNamespace
    from chat_worker import chzzk

    def fake_open(url, timeout):
        return BytesIO(json.dumps({"code": code}).encode())

    monkeypatch.setattr(chzzk, "build_opener", lambda *args: SimpleNamespace(open=fake_open))
    with pytest.raises(getattr(chzzk, error)):
        chzzk.fetch("https://example.invalid")


def test_api_client_identifies_itself(monkeypatch):
    from urllib.request import HTTPSHandler
    from chat_worker import chzzk

    class Checked(Exception):
        pass

    def respond(self, request):
        assert request.get_header("User-agent").startswith("VODRecorder-Chat/")
        assert request.get_header("Accept") == "application/json"
        assert not request.has_header("Cookie")
        raise Checked

    monkeypatch.setattr(HTTPSHandler, "https_open", respond)
    with pytest.raises(Checked):
        chzzk.fetch("https://example.invalid/live-status")
