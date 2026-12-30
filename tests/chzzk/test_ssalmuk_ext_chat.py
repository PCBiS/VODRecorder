"""One recorder login supplies both workers, including restricted broadcast lookup."""
import asyncio
from types import SimpleNamespace

from chat_worker import chzzk, protocol
from chat_worker.fleet import Fleet
from live_recorder.platforms.chzzk.chat import control
from live_recorder.platforms.chzzk.watch.recorder import cookie_values
from live_recorder.platforms import credentials
from live_recorder.platforms.chzzk.api import api_headers
from test_chat_integration import A, chat_dirs


def test_single_login(chat_dirs, tmp_path, monkeypatch):
    queue, root = chat_dirs
    cfg = SimpleNamespace(data_dir=tmp_path)
    ctx = SimpleNamespace(cfg=cfg, data_dir=tmp_path, store=SimpleNamespace(list_channels=lambda: []),
                          live_states=lambda _: {})
    manager = control.Control(ctx)
    manager.load()
    fleet = Fleet(queue, root, None)
    calls = []

    async def follows(*args):
        return []

    def restricted(url, cookie=None):
        calls.append(cookie)
        if cookie is None:
            raise chzzk.Restricted
        if url.endswith("live-status"):
            return dict(status="OPEN", chatChannelId="room")
        if url.endswith("live-detail"):
            return dict(status="OPEN", liveId=123, openDate="2026-01-01 01:00:00")
        if "access-token" in url:
            return dict(accessToken="test-only")
        assert url.endswith("getUserStatus")
        return dict(userIdHash="test-user")

    monkeypatch.setattr(control, "following", follows)
    monkeypatch.setattr(chzzk, "fetch", restricted)

    async def exercise():
        await fleet.reconcile(None, "idle")
        values = {k: "synthetic-" + k for k in credentials.names("chzzk")}
        credentials.save(cfg, "chzzk", values)
        await manager.sync()
        await fleet.reconcile(protocol.read_config(queue), "idle")
        assert cookie_values(cfg) == fleet.cookies == values
        recording = api_headers(credentials.load(cfg, "chzzk"))["Cookie"]
        show = await fleet.lookup(protocol.Channel(A, "test"), None)
        assert await chzzk.access_for(show.room, fleet.cookies) == ("test-only", "test-user")
        assert calls[0] is None and calls[3] is None
        assert all(set(c.split("; ")) == set(recording.split("; ")) for c in calls if c)
        credentials.clear(cfg, "chzzk")
        await manager.sync()
        await fleet.reconcile(protocol.read_config(queue), "idle")
        assert fleet.cookies is None and not cookie_values(cfg)
        assert "Cookie" not in api_headers(credentials.load(cfg, "chzzk"))

    asyncio.run(exercise())
