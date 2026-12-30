"""`vod-recorder doctor`가 실행기로 뜰 때 필요한 것을 보는지."""

import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from live_recorder import doctor, supervisor
from live_recorder.core import installed
from live_recorder.core.config import AppConfig
from live_recorder.core.locks import InstanceLock
from live_recorder.platforms import registry
from test_role_locks import run_cli

PLATFORMS = ("chzzk", "youtube", "cime")


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as folder:  # 소켓 경로가 103바이트를 넘지 않게 짧은 폴더를 쓴다
        yield Path(folder)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run(root, tools, *, port=None, **env):
    env.setdefault("LIVE_RECORDER_FFMPEG", tools[0])
    env.setdefault("LIVE_RECORDER_FFPROBE", tools[1])
    return run_cli(root, "doctor", "--port", str(port or free_port()), **env)


def snapshot(folder: Path):
    """이름, 종류·권한, 내용. 점검 앞뒤가 같아야 한다."""
    return {str(p.relative_to(folder)): (stat.filemode(p.lstat().st_mode), p.read_bytes() if p.is_file() else None)
            for p in folder.rglob("*")}


def test_fresh_install_lists_every_instance_and_creates_nothing(root, tools):
    result = run(root, tools)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[정상] 설치된 플랫폼: chzzk, youtube, cime" in result.stdout
    for who in ("허브", *PLATFORMS):
        assert f"[정상] 자료 폴더({who}): {root / 'data' / ('hub' if who == '허브' else who)} " in result.stdout
        assert f"[정상] 로그 폴더({who}): " in result.stdout
    for name in PLATFORMS:
        assert f"[정상] 녹화 폴더({name}): {root / 'rec' / name} " in result.stdout
    assert "녹화 폴더(허브)" not in result.stdout and "[정상] 포트: " in result.stdout
    assert not list(root.iterdir())


def test_legacy_data_long_socket_path_and_unknown_environment(root, tools):
    result = run(root, tools, LIVE_RECORDER_TYPO="1")
    assert result.returncode == 1 and "[필요] 환경변수: " in result.stdout and "LIVE_RECORDER_TYPO" in result.stdout
    long = root / ("x" * 100)
    result = run(long, tools)
    assert result.returncode == 1 and all(f"[필요] 접점 경로({name}): " in result.stdout for name in PLATFORMS)
    assert not list(root.iterdir())
    (root / "data").mkdir()
    (root / "data" / "recorder.sqlite3").touch()
    before = snapshot(root)
    result = run(root, tools)
    assert result.returncode == 1 and "[필요] 옛 자료: " in result.stdout and "splitmigrate convert" in result.stdout
    assert snapshot(root) == before


def test_instance_folders_and_secrets_are_checked_without_changes(root, tools):
    data = root / "data"
    data.mkdir()
    supervisor._secret(data / "chzzk")
    (data / "youtube").mkdir(mode=0o700)
    (root / "rec").mkdir()
    (root / "rec" / "cime").write_bytes(b"not a folder")
    before = snapshot(root)
    result = run(root, tools)
    assert result.returncode == 1 and "[필요] 녹화 폴더(cime): " in result.stdout
    assert "접점 비밀(" not in result.stdout and "권한(" not in result.stdout
    assert snapshot(root) == before
    (root / "rec" / "cime").unlink()
    (data / "chzzk" / "secrets" / "link-secret").chmod(0o640)
    (data / "youtube").chmod(0o755)
    before = snapshot(root)
    result = run(root, tools)
    assert result.returncode == 1 and "[필요] 접점 비밀(chzzk): " in result.stdout
    assert "[필요] 자료 폴더 권한(youtube): " in result.stdout
    assert snapshot(root) == before


def test_busy_port_is_a_problem_only_without_a_running_hub(root, tools):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        result = run(root, tools, port=port)
        assert result.returncode == 1 and "[필요] 포트: " in result.stdout
        assert not list(root.iterdir())
        lock = InstanceLock(root / "data" / "hub" / "instance.lock")
        lock.acquire()
        try:
            result = run(root, tools, port=port)
        finally:
            lock.release()
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"[정상] 포트: 127.0.0.1:{port}은(는) 실행 중인 서버가 쓰고 있습니다" in result.stdout
    result = run(root, tools, port=70000)
    assert result.returncode == 1 and "[필요] 포트: " in result.stdout and "Traceback" not in result.stderr


@pytest.mark.parametrize("role", [{"LIVE_RECORDER_ROLE": "all"}, {"LIVE_RECORDER_ROLE": "hub"},
                                  {"LIVE_RECORDER_ROLE": "platform", "LIVE_RECORDER_PLATFORM": "chzzk"}])
def test_named_role_is_checked_as_before(root, tools, role):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        result = run(root, tools, port=busy.getsockname()[1], **role)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[선택] 포트: " in result.stdout
    assert "설치된 플랫폼" not in result.stdout and "폴더(" not in result.stdout


def test_missing_platforms_are_reported_and_their_tools_skipped(root, monkeypatch):
    monkeypatch.setattr(installed, "platforms", lambda: ())
    (first, *_) = doctor.check_launcher(AppConfig(root / "data", root / "rec"), "127.0.0.1", 0)
    assert (first.name, first.ok, first.required) == ("설치된 플랫폼", False, True)
    monkeypatch.setattr(registry, "_registered", {})
    monkeypatch.setattr(registry, "_missing", {"youtube"})
    assert not [c.name for c in doctor.check_platform_tools() if "유튜브" in c.name or "youtube" in c.name]
    assert os.listdir(root) == []
