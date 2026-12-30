"""유닉스 소켓에서 제어와 넘기기를 실제로 왕복한다."""

import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from live_recorder.core import link, link_http
from live_recorder.core.config import ConfigError
from live_recorder.hub import peers
from live_recorder.web import shell
from test_hub_forward import Hub, Platform
from test_link_http import press


@pytest.fixture
def path():
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder) / "안쪽 접점.sock"


def read(path):
    return peers.read_peers({peers.ENV_PLATFORMS: f"chzzk=unix:{path}",
                             peers.SECRET_PREFIX + "CHZZK": secrets.token_urlsafe(36)})


def test_socket_boundary(path, monkeypatch):
    monkeypatch.setenv("LIVE_RECORDER_LINK_SOCKET", str(path))
    with pytest.raises(ConfigError):
        shell.server_config(object(), "localhost", 0)
    for bad in ("relative", path.parent / ("가" * 35), path.parent / "missing" / "sock"):
        with pytest.raises(ConfigError):
            read(bad)
    path.parent.chmod(0o750)
    with pytest.raises(ConfigError):
        read(path)
    with pytest.raises(ConfigError):
        shell.server_config(object(), "localhost", 0, attached=True)


def test_unix_control_unsent_and_range_stream(path, tmp_path, monkeypatch):
    mapping = read(path)
    peer = mapping["chzzk"]
    client = link_http.LinkClient(peer.platform, peer.secret, peer.scheme, peer.host, peer.port, link.HUB_TO_PLATFORM)
    for stale in (False, True):
        if stale:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
        with pytest.raises(link.LinkError) as caught:
            client.send(link.BUTTON_PATH, press())
        assert caught.value.unsent
    endpoint = link_http.LinkEndpoint(link.HUB_TO_PLATFORM, {"chzzk": peer.secret})
    endpoint.register("button_press", lambda name, data: dict(press_id=data["press_id"], handled=True))
    from live_recorder.web.hubgate import HubGate
    platform = Platform("chzzk", secrets.token_urlsafe(36))
    app = HubGate(platform.asgi, secret=peer.secret, platform="chzzk", limit=1024, endpoint=endpoint,
                  clock=lambda: time.time() - 1)
    monkeypatch.setenv("LIVE_RECORDER_LINK_SOCKET", str(path))
    config = shell.server_config(app, "127.0.0.1", 0, attached=True)
    monkeypatch.delenv("LIVE_RECORDER_LINK_SOCKET")
    config.lifespan = "off"
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        assert client.send(link.BUTTON_PATH, press())["handled"]
        hub = Hub(tmp_path, mapping).start()
        try:
            hub.login()
            hub.report("chzzk")
            hub.store.choose("chzzk", True)
            part = hub.get("/p/chzzk/range", [("Range", "bytes=500-599")])
            assert part.status == 206 and part.one("content-range") == "bytes 500-599/1000"
            assert len(part.body) == 100
            assert len(hub.get("/p/chzzk/big?mb=2").body) == 2 * 1024 * 1024
        finally:
            hub.stop()
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.mark.parametrize("listening", [False, True])
def test_platform_takes_lock_before_uvicorn_touches_socket(path, listening):
    from live_recorder.core.locks import InstanceLock
    from test_role_locks import run_cli

    root = path.parent
    folder = root / "data" / "chzzk"
    folder.mkdir(parents=True, mode=0o700)
    path = folder / "link.sock"
    lock = InstanceLock(folder / "instance.lock")
    lock.acquire()
    try:
        with socket.socket(socket.AF_UNIX) as old:
            if listening:
                old.bind(str(path))
                old.listen()
                inode = path.stat().st_ino
            result = run_cli(root, "web", "--quiet", "--role", "platform", "--platform", "chzzk",
                             LIVE_RECORDER_LINK_SOCKET=str(path), LIVE_RECORDER_HUB_URL="http://127.0.0.1:9",
                             LIVE_RECORDER_LINK_SECRET=secrets.token_urlsafe(36))
            assert result.returncode != 0 and InstanceLock.held(lock.path)
            assert not (folder / "recorder.sqlite3").exists()
            if listening:
                assert path.stat().st_ino == inode
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.connect(str(path))
            else:
                assert not path.exists()
            assert "이미 실행 중" in result.stderr
    finally:
        lock.release()
