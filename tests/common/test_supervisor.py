"""감독자, 실제 허브와 플랫폼 하나의 수명과 자료 경계."""

import contextlib
import http.client
import logging
import os
from pathlib import Path
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

import pytest

from live_recorder import supervisor as sup
from live_recorder.core import store
from live_recorder.core.config import AppConfig, ConfigError
from live_recorder.core.locks import InstanceLock
from live_recorder.splitmigrate import convert
from test_role_locks import child_env, run_cli
from conftest import CHANNEL, probe


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder)


def cfg(root):
    return AppConfig(root / "data", root / "rec")


def wait(check, timeout=35):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(f"기다리던 조건을 만족하지 못했습니다: {check}")


def pid(root, name):
    path = root / "data" / name / "instance.lock"
    if path.exists() and path.stat().st_size:
        return int(path.read_text())


def gone(n):
    try:
        os.kill(n, 0)
    except ProcessLookupError:
        return True
    return False


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def up(number):
    try:
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", number, timeout=1)) as conn:
            conn.request("GET", "/status/hub")
            return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False


DRIVER = """
import sys
from live_recorder import cli
cli.installed.platforms = lambda: ("chzzk",)
sys.exit(cli.main(["web", "--port", sys.argv[1], "--quiet"]))
"""


@contextlib.contextmanager
def launch(root, number, *, driver=DRIVER, **env):
    process = subprocess.Popen([sys.executable, "-c", driver, str(number)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=child_env(LIVE_RECORDER_DATA_DIR=str(root / "data"),
                                             LIVE_RECORDER_RECORD_ROOT=str(root / "rec"), **env))
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=35)


def test_refusal_writes_nothing_even_with_split_data(root, monkeypatch):
    data = cfg(root).data_dir
    monkeypatch.setattr(sup.installed, "platforms", lambda: ())
    with pytest.raises(ConfigError, match="플랫폼"):
        sup.run(cfg(root), "127.0.0.1", 0, True)
    monkeypatch.setattr(sup.installed, "platforms", lambda: ("chzzk",))
    with pytest.raises(ConfigError, match="103"):
        sup.run(cfg(root / ("가" * 35)), "127.0.0.1", 0, True)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        with pytest.raises(ConfigError, match="포트"):
            sup.run(cfg(root), "127.0.0.1", busy.getsockname()[1], True)
    assert not list(root.iterdir())
    (data / "hub").mkdir(parents=True)
    (data / "hub/hub.sqlite3").touch()
    for mark in (*convert._source_db_paths(data), *(data / p for p, *_ in convert.PLATFORM_DATA_PATHS),
                 *(data / "secrets" / p for p in convert.HUB_SECRET_FILES),
                 data / "secrets/chzzk-cookies.json", data / "ext/example/db"):
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
        with pytest.raises(ConfigError, match="splitmigrate convert"):
            sup.run(cfg(root), "127.0.0.1", 0, True)
        assert not (data / "instance.lock").exists()
        mark.unlink()
        if mark.parent != data:
            mark.parent.rmdir()


def test_secret_creation_is_atomic_private_stable_and_distinct(root, monkeypatch):
    folder = root / "first"
    path = folder / "secrets/link-secret"
    with monkeypatch.context() as patch:
        patch.setattr(os, "link", lambda *_: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            sup._secret(folder)
    assert not path.exists()
    first = sup._secret(folder)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert first.same_as(sup._secret(folder))
    assert not first.same_as(sup._secret(root / "second"))
    path.chmod(0o640)
    with pytest.raises(ConfigError):
        sup._secret(folder)
    path.chmod(0o600)
    for length in (1, 4097):
        path.write_text("a" * length)
        with pytest.raises(ConfigError):
            sup._secret(folder)
    path.unlink()
    path.symlink_to(root / "second/secrets/link-secret")
    with pytest.raises(ConfigError):
        sup._secret(folder)
    path.unlink()
    path.mkdir()
    with pytest.raises(ConfigError):
        sup._secret(folder)


@pytest.mark.parametrize("host,client", [("0.0.0.0", "127.0.0.1"), ("::", "[::1]"), ("::1", "[::1]")])
def test_environment_and_locks(root, monkeypatch, host, client):
    names = ("chzzk", "cime")
    for key in ("ADMIN_USER", "ADMIN_PASSWORD", "PROXY_SECRET", "SETUP_CODE", "HOST", "PORT", "API_BASE"):
        monkeypatch.setenv(sup.PREFIX + key, secrets.token_hex(12))
    monkeypatch.setenv("LIVE_RECORDER_ALLOW_HTTP", "1")
    env = sup._environment(cfg(root), names, host, 12345)
    assert all(e.get("LIVE_RECORDER_ALLOW_HTTP") == "1" for e in env.values())
    hub = env["hub"]
    assert hub["LIVE_RECORDER_PORT"] == "12345" and "LIVE_RECORDER_ADMIN_PASSWORD" in hub
    assert "LIVE_RECORDER_API_BASE" not in hub
    for name in names:
        platform = env[name]
        assert not any(sup.PREFIX + k in platform for k in ("HOST", "PORT", "ADMIN_USER", "ADMIN_PASSWORD",
                                                              "SETUP_CODE", "PROXY_SECRET", "HUB_PLATFORMS"))
        assert platform["LIVE_RECORDER_HUB_URL"] == f"http://{client}:12345"
        assert "LIVE_RECORDER_API_BASE" in platform
        assert [v for k, v in platform.items() if "LINK_SECRET" in k] == [
            hub["LIVE_RECORDER_LINK_SECRET_FILE_" + name.upper()]]
        c = AppConfig(root, root, platform=name, attached=True)
        assert c.lock_paths == (root / name / "instance.lock",)
    assert AppConfig(root, root, hub=True).lock_paths == (root / "hub/instance.lock",)
    for key in ("UNKNOWN", "LINK_SECRET_FILE_OTHER"):
        with monkeypatch.context() as patch:
            patch.setenv(sup.PREFIX + key, secrets.token_hex(12))
            with pytest.raises(ConfigError, match=key):
                sup._environment(cfg(root), names, host, 12345)


def test_backoff_ignores_exit_code_and_limits_errors(caplog, monkeypatch):
    monkeypatch.setattr(sup.log, "handlers", [caplog.handler])
    monkeypatch.setattr(sup.log, "propagate", False)
    child = sup.Child("demo", {})
    with caplog.at_level(logging.ERROR, logger=sup.__name__):
        for delay in (1, 2, 4, 8, 16, 32, 60, 60, 60):
            child.failed(60)
            assert child.due == 60 + delay
        assert len(caplog.records) == 2
        child.failed(61)
        assert child.delay == 1 and len(caplog.records) == 3


def test_real_platform_recovers_without_hub_restart_then_pid_bound_request(root):
    number = port()
    folder = root / "data/chzzk"
    with launch(root, number) as parent:
        wait(lambda: up(number) and (folder / "link.sock").is_socket())
        hub, platform = pid(root, "hub"), pid(root, "chzzk")
        assert os.getsid(hub) == hub and os.getsid(platform) == platform
        assert InstanceLock.held(root / "data/instance.lock")
        for env in (child_env(LIVE_RECORDER_PORT=str(number)),
                    child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="chzzk",
                              LIVE_RECORDER_LINK_SOCKET=str(folder / "link.sock"),
                              LIVE_RECORDER_HUB_URL=f"http://127.0.0.1:{number}")):
            assert subprocess.run([sys.executable, "-m", "live_recorder.healthcheck"], env=env, timeout=10).returncode == 0
        assert run_cli(root, "serve", "--role", "all").returncode != 0
        os.kill(platform, signal.SIGKILL)
        wait(lambda: pid(root, "chzzk") != platform and (folder / "link.sock").is_socket() and gone(platform))
        second = wait(lambda: pid(root, "chzzk"))
        assert run_cli(root, "restart", "--platform", "chzzk").returncode == 0
        wait(lambda: gone(second) and pid(root, "chzzk") not in (None, second))
        assert parent.poll() is None and pid(root, "hub") == hub and up(number)
    assert parent.returncode == 0 and gone(hub)


def test_real_all_blocks_supervisor(root):
    env = child_env(LIVE_RECORDER_DATA_DIR=str(root / "data"), LIVE_RECORDER_RECORD_ROOT=str(root / "rec"))
    single = subprocess.Popen([sys.executable, "-m", "live_recorder", "serve", "--role", "all", "--quiet"],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait(lambda: pid(root, ""))
        with launch(root, port()) as parent:
            assert parent.wait(timeout=10) != 0
        assert single.poll() is None and not (root / "data/chzzk").exists()
    finally:
        single.terminate()
        single.wait(timeout=30)


def test_converted_recording_survives_hub_death_and_finishes_on_parent_eof(root, server, tools):
    old = root / "old"
    old.mkdir()
    rec = root / "rec"
    rec.mkdir()
    db = store.Store(old / "recorder.sqlite3", rec)
    db.add_channel(CHANNEL, "시험채널", "chzzk/시험")
    db.set_settings({"rewind_seconds": 30})
    db.close()
    data = root / "data"
    convert.convert_data_dir(old, data)
    server.go_live(initial=60, rate=4, title="정리 시험")
    number = port()
    with launch(root, number, LIVE_RECORDER_FFMPEG=tools[0], LIVE_RECORDER_FFPROBE=tools[1],
                LIVE_RECORDER_API_BASE=server.base + "/api", LIVE_RECORDER_ALLOWED_HOSTS="127.0.0.1",
                LIVE_RECORDER_ALLOW_HTTP="1") as parent:
        wait(lambda: up(number) and (data / "chzzk/link.sock").is_socket())
        platform = pid(root, "chzzk")
        db = store.Store(data / "chzzk/recorder.sqlite3", rec)
        try:
            session = wait(lambda: next((s for s in db.open_sessions() if s["part_path"] and
                                         Path(s["part_path"]).exists() and Path(s["part_path"]).stat().st_size > 200000), None))
            assert run_cli(root, "restart", "--platform", "chzzk").returncode == 1
            assert not (data / "chzzk/restart.request").exists()
            for _ in range(2):
                hub = pid(root, "hub")
                os.kill(hub, signal.SIGKILL)
                wait(lambda: gone(hub) and up(number))
                assert pid(root, "chzzk") == platform and db.open_sessions()[0]["id"] == session["id"]
            hub = pid(root, "hub")
            parent.kill()
            parent.wait(timeout=5)
            wait(lambda: all(gone(n) for n in (platform, hub, session["pid"])))
            row = db.get_session(session["id"])
            assert row["ended_at"] and row["end_reason"] == "server_shutdown"
            assert any(s["codec_type"] == "video" for s in probe(tools, Path(row["part_path"]))["streams"])
        finally:
            db.close()


def test_restart_refuses_unknown_and_rechecks_recording(root):
    data = root / "data"
    folder = data / "chzzk"
    request = folder / "restart.request"
    outer, inner = InstanceLock(data / "instance.lock"), InstanceLock(folder / "instance.lock")
    outer.acquire()
    inner.acquire()
    try:
        assert run_cli(root, "restart", "--platform", "chzzk", "--force").returncode == 1
        outer.path.write_text(str(os.getppid()))
        assert run_cli(root, "restart", "--platform", "chzzk").returncode == 1
        assert not request.exists()
        assert run_cli(root, "restart", "--platform", "chzzk", "--force").returncode == 0
        from unittest.mock import Mock
        child = sup.Child("chzzk", {}, process=Mock(pid=os.getpid()))
        child.request(folder, 1)
        child.process.terminate.assert_called_once()
        assert not request.exists() and child.restarting
        db = store.Store(folder / "recorder.sqlite3", root / "rec")
        try:
            assert run_cli(root, "restart", "--platform", "chzzk").returncode == 0
            db.set_state(CHANNEL, store.RECORDING)
            child = sup.Child("chzzk", {}, process=Mock(pid=os.getpid()))
            child.request(folder, 1)
            child.process.terminate.assert_not_called()
            assert not request.exists()
        finally:
            db.close()
    finally:
        inner.release()
        outer.release()
