"""P3-1 묶음 1: 역할별 자료 자리와 역할 잠금.

허브와 허브에 물린 플랫폼은 자기 역할 폴더의 잠금만 쥔다(컨테이너는 자기 자료 폴더만 붙인다).
옛 방식(역할 없는 실행)과 나뉜 방식이 한 뿌리에서 섞이는 것은 자료 꼴 검사로 막는다.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from live_recorder.core import roles
from live_recorder.core.config import AppConfig
from live_recorder.recording.engine import AlreadyRunning, InstanceLock, InstanceLocks

ROOT = Path(__file__).resolve().parents[2]


def cfg(tmp_path, **role):
    return AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", **{"platform": None, "hub": False,
                                                                                  "attached": False, **role})


def hub(tmp_path):
    return cfg(tmp_path, hub=True)


def attached(tmp_path, pid):
    return cfg(tmp_path, platform=pid, attached=True)


def alone(tmp_path, pid):
    return cfg(tmp_path, platform=pid)


def child_env(**values):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))), **values)
    return env


def run_cli(tmp_path, *args, **env):
    command = [sys.executable, "-m", "live_recorder", "--data-dir", str(tmp_path / "data"), "--record-root",
               str(tmp_path / "rec"), *args]
    return subprocess.run(command, cwd=ROOT, env=child_env(**env), capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


class held:
    def __init__(self, config):
        self.locks = InstanceLocks(config.lock_paths)

    def __enter__(self):
        self.locks.acquire()
        return self.locks

    def __exit__(self, *exc):
        self.locks.release()


# ---- 역할별 자리 ----

def test_hub_role_keeps_everything_under_its_own_folder(tmp_path):
    c = cfg(tmp_path, hub=True)
    data = tmp_path / "data"
    assert c.instance_dir == data / "hub"
    assert c.hub_db_path == data / "hub" / "hub.sqlite3"
    assert c.hub_secrets_dir == c.secrets_dir == data / "hub" / "secrets"
    assert c.account_path == data / "hub" / "secrets" / "account.json"
    assert c.api_keys_path.parent == c.setup_code_path.parent == data / "hub" / "secrets"
    assert c.hub_extensions_dir == data / "hub" / "ext"
    assert c.instance_log_dir == data / "logs" / "hub" and c.log_filename == "hub.log"
    assert c.lock_path == data / "hub" / "instance.lock"


def test_role_less_run_keeps_its_old_places(tmp_path):
    c = cfg(tmp_path)
    data = tmp_path / "data"
    assert (c.instance_dir, c.hub_secrets_dir, c.instance_log_dir, c.log_filename) == (
        data, data / "secrets", data / "logs", "live-recorder.log")
    assert c.lock_path == data / "instance.lock" and c.lock_paths == (data / "instance.lock",)


def test_each_role_holds_the_locks_of_what_it_owns(tmp_path):
    data = tmp_path / "data"
    assert hub(tmp_path).lock_paths == (data / "hub" / "instance.lock",)
    assert attached(tmp_path, "chzzk").lock_paths == (data / "chzzk" / "instance.lock",)
    # 허브에 물리지 않은 플랫폼은 허브 몫(계정·알림 비밀·후처리)까지 자기가 쥐므로 뿌리와 허브의 잠금도 쥔다
    assert alone(tmp_path, "chzzk").lock_paths == (
        data / "instance.lock", data / "hub" / "instance.lock", data / "chzzk" / "instance.lock")
    # 명령줄이 "실행 중인가"를 볼 때는 어느 쪽이든 자기 역할의 잠금을 본다
    assert alone(tmp_path, "chzzk").lock_path == attached(tmp_path, "chzzk").lock_path == data / "chzzk" / "instance.lock"


def test_attachment_is_decided_by_the_environment_of_a_platform_role():
    platform, hub_role, single = roles.Role(roles.PLATFORM, "chzzk"), roles.Role(roles.HUB), roles.Role(roles.ALL)
    for name in (roles.ENV_HUB_URL, roles.ENV_LINK_SECRET, roles.ENV_LINK_SECRET_FILE):
        assert roles.hub_attached(platform, {name: "x"}) is True          # 하나라도 주었으면 물린 것이다
        assert roles.hub_attached(platform, {name: "  "}) is False         # 빈 값은 주지 않은 것이다
        assert roles.hub_attached(hub_role, {name: "x"}) is False
        assert roles.hub_attached(single, {name: "x"}) is False
    assert roles.hub_attached(platform, {}) is False


# ---- 잠금 조합 ----

def test_hub_and_attached_platforms_run_together(tmp_path):
    with held(hub(tmp_path)), held(attached(tmp_path, "chzzk")), held(attached(tmp_path, "youtube")):
        for c in (hub(tmp_path), attached(tmp_path, "chzzk"), attached(tmp_path, "youtube")):
            assert InstanceLock.held(c.lock_path)
            with pytest.raises(AlreadyRunning):     # 같은 역할은 둘이 뜨지 못한다
                InstanceLocks(c.lock_paths).acquire()
        # 뿌리 잠금은 아무도 쥐지 않는다(자기 폴더만 붙인 컨테이너에는 보이지도 않는다)
        assert not (tmp_path / "data" / "instance.lock").exists()


def test_a_stopped_platform_is_not_seen_as_running_while_the_others_run(tmp_path):
    with held(hub(tmp_path)), held(attached(tmp_path, "youtube")):
        assert InstanceLock.held(attached(tmp_path, "chzzk").lock_path) is False
        with held(attached(tmp_path, "chzzk")):
            assert InstanceLock.held(attached(tmp_path, "chzzk").lock_path) is True
        assert InstanceLock.held(attached(tmp_path, "chzzk").lock_path) is False


@pytest.mark.parametrize("first, second", [
    ("alone:chzzk", "hub"),               # 혼자 뜬 플랫폼이 허브 몫을 쥐고 있다
    ("hub", "alone:chzzk"),
    ("alone:chzzk", "attached:chzzk"),    # 같은 플랫폼
    ("attached:chzzk", "alone:chzzk"),
    ("alone:chzzk", "alone:youtube"),     # P2의 규칙: 혼자 뜨는 방식은 한 뿌리에 하나
    ("all", "alone:chzzk"),
    ("alone:chzzk", "all"),
])
def test_combinations_that_must_not_run_together(tmp_path, first, second):
    def make(name):
        kind, _, pid = name.partition(":")
        return {"all": cfg, "hub": hub}[kind](tmp_path) if not pid else {"alone": alone, "attached": attached}[kind](tmp_path, pid)

    with held(make(first)):
        with pytest.raises(AlreadyRunning):
            InstanceLocks(make(second).lock_paths).acquire()
    with held(make(second)):                # 실패한 쪽은 먼저 쥔 잠금을 남기지 않는다
        pass


def test_a_failed_start_releases_the_locks_it_already_took(tmp_path):
    """혼자 뜨는 플랫폼은 뿌리 → 허브 → 자기 순서로 쥔다. 허브에서 막히면 뿌리 잠금을 남기지 않는다."""
    with held(hub(tmp_path)):
        with pytest.raises(AlreadyRunning):
            InstanceLocks(alone(tmp_path, "chzzk").lock_paths).acquire()
        assert InstanceLock.held(tmp_path / "data" / "instance.lock") is False
        with held(cfg(tmp_path)):           # 뿌리 잠금을 다른 프로세스가 쥘 수 있다
            pass
    with held(attached(tmp_path, "chzzk")):
        with pytest.raises(AlreadyRunning):
            InstanceLocks(alone(tmp_path, "chzzk").lock_paths).acquire()
        assert InstanceLock.held(tmp_path / "data" / "instance.lock") is False
        assert InstanceLock.held(tmp_path / "data" / "hub" / "instance.lock") is False


@pytest.mark.parametrize("make", [hub, lambda p: attached(p, "chzzk")])
def test_split_roles_touch_nothing_at_the_root(tmp_path, make):
    """컨테이너는 자기 자료 폴더만 붙인다: 자료 뿌리에는 쓸 수 없고 뿌리의 잠금 파일은 만들 수 없다."""
    c = make(tmp_path)
    c.instance_dir.mkdir(parents=True)
    readonly = os.geteuid() != 0   # root는 읽기 전용 폴더에도 쓰므로, 그때는 뿌리에 생긴 것이 없는지만 본다
    if readonly:
        os.chmod(c.data_dir, 0o555)
    try:
        with held(c):
            assert InstanceLock.held(c.lock_path)
        assert sorted(p.name for p in c.data_dir.iterdir()) == [c.instance_dir.name]
    finally:
        if readonly:
            os.chmod(c.data_dir, 0o755)


def test_a_lock_that_cannot_be_made_is_a_startup_failure_that_leaves_nothing_held(tmp_path):
    """허브에 물리지 않은 플랫폼을 자기 폴더만 붙여 띄우면 뿌리·허브의 잠금을 만들 수 없다. 오류 추적이 아니라 기동 실패로 끝낸다."""
    from live_recorder.recording.engine import StartupError

    c = alone(tmp_path, "chzzk")
    c.data_dir.mkdir()
    (c.data_dir / "hub").write_text("폴더 자리에 파일")       # 허브 폴더를 만들 수 없게 한다(root로 도는 시험에서도 실패한다)
    with pytest.raises(StartupError) as e:
        InstanceLocks(c.lock_paths).acquire()
    assert not isinstance(e.value, AlreadyRunning) and "잠금 파일" in str(e.value)
    assert InstanceLock.held(c.data_dir / "instance.lock") is False   # 먼저 쥔 뿌리 잠금은 풀었다


# ---- 옛 방식과 나뉜 방식이 섞이지 않게: 자료 꼴 검사 ----

def test_legacy_data_at_the_root_is_seen_by_split_roles(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for c in (hub(tmp_path), attached(tmp_path, "chzzk"), alone(tmp_path, "chzzk")):
        assert c.has_legacy_data() is False
    (data / "recorder.sqlite3").write_bytes(b"legacy")
    for c in (hub(tmp_path), attached(tmp_path, "chzzk"), alone(tmp_path, "chzzk")):
        assert c.has_legacy_data() is True
    assert cfg(tmp_path).has_legacy_data() is False     # 역할 없는 실행에는 자기 자료다


@pytest.mark.parametrize("made", ["hub/hub.sqlite3", "chzzk/recorder.sqlite3", "youtube/recorder.sqlite3"])
def test_role_less_run_refuses_a_root_that_holds_split_data(tmp_path, made):
    path = tmp_path / "data" / made
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    (tmp_path / "rec").mkdir()
    result = run_cli(tmp_path, "channel", "list", LIVE_RECORDER_ROLE="all")
    assert result.returncode == 1, result.stderr
    assert "역할" in result.stderr and "--role" in result.stderr
    assert not (tmp_path / "data" / "recorder.sqlite3").exists()   # 뿌리에 옛 꼴의 DB를 새로 만들지 않는다


def test_role_less_run_is_not_stopped_by_unrelated_folders(tmp_path):
    """뿌리 아래의 다른 폴더(사람이 둔 사본 등)에 같은 이름의 파일이 있어도 나뉜 자료로 보지 않는다."""
    for made in ("backup-1201/recorder.sqlite3", "hub/notes.txt", "chzzk/other.sqlite3"):
        path = tmp_path / "data" / made
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    (tmp_path / "rec").mkdir()
    result = run_cli(tmp_path, "channel", "list", LIVE_RECORDER_ROLE="all")
    assert result.returncode == 0, result.stderr


def test_hub_role_refuses_legacy_data_and_commands_it_does_not_have(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "rec").mkdir()
    listed = run_cli(tmp_path, "channel", "list", LIVE_RECORDER_ROLE="hub")
    assert listed.returncode == 1 and "허브" in listed.stderr
    assert not (tmp_path / "data" / "recorder.sqlite3").exists() and not (tmp_path / "data" / "hub" / "recorder.sqlite3").exists()
    status = run_cli(tmp_path, "account", "status", LIVE_RECORDER_ROLE="hub")
    assert status.returncode == 0, status.stderr
    (tmp_path / "data" / "recorder.sqlite3").write_bytes(b"legacy")
    refused = run_cli(tmp_path, "account", "status", LIVE_RECORDER_ROLE="hub")
    assert refused.returncode == 1 and "옛 자리" in refused.stderr


def test_hub_account_commands_write_under_the_hub_folder(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "rec").mkdir()
    shown = run_cli(tmp_path, "account", "setup-code", LIVE_RECORDER_ROLE="hub")
    assert shown.returncode == 0, shown.stderr
    assert (tmp_path / "data" / "hub" / "secrets" / "setup-code").exists()
    assert not (tmp_path / "data" / "secrets").exists()


# ---- 실제 기동: 명령줄이 "허브에 물림"을 읽어 잠금을 고른다 ----

def test_an_attached_platform_server_starts_beside_a_held_root_lock_and_takes_only_its_own(tmp_path):
    import secrets
    import signal
    import time

    data, rec = tmp_path / "data", tmp_path / "rec"
    data.mkdir()
    rec.mkdir()
    other = InstanceLock(data / "instance.lock")    # 뿌리 잠금을 다른 프로세스가 쥐고 있어도
    other.acquire()
    command = [sys.executable, "-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "serve", "--quiet",
               "--role", "platform", "--platform", "chzzk"]
    env = child_env(LIVE_RECORDER_HUB_URL="http://127.0.0.1:9", LIVE_RECORDER_LINK_SECRET=secrets.token_urlsafe(36))
    proc = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        own = data / "chzzk" / "instance.lock"
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and proc.poll() is None and not InstanceLock.held(own):
            time.sleep(0.1)
        assert proc.poll() is None and InstanceLock.held(own), proc.communicate(timeout=5)[1] if proc.poll() is not None else "잠금 없음"
        assert not (data / "hub").exists()           # 허브의 잠금과 폴더는 건드리지 않는다
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
        other.release()
    assert proc.returncode == 0, err
    assert InstanceLock.held(own) is False


@pytest.mark.parametrize("command", ["serve", "web"])
def test_an_attached_platform_with_half_its_link_settings_fails_to_start(tmp_path, command):
    """허브 주소만 주고 비밀을 빼면 혼자 뜨는 방식으로 풀리지 않고 기동 실패로 끝난다."""
    (tmp_path / "data").mkdir()
    (tmp_path / "rec").mkdir()
    extra = ["--quiet", "--role", "platform", "--platform", "chzzk"] + (["--port", "0"] if command == "web" else [])
    result = run_cli(tmp_path, command, *extra, LIVE_RECORDER_HUB_URL="http://127.0.0.1:9")
    assert result.returncode == 2, (result.returncode, result.stderr)
    assert "기동 실패" in result.stderr and "LIVE_RECORDER_LINK_SECRET" in result.stderr
    assert "Traceback" not in result.stderr
    assert not InstanceLock.held(tmp_path / "data" / "chzzk" / "instance.lock")


def test_startup_checks_look_only_at_the_folders_a_role_writes(tmp_path):
    """자기 폴더만 붙인 컨테이너에서는 자료·로그·녹화 뿌리를 쓸 수 없다. 기동 점검은 그 역할이 쓰는 폴더만 본다."""
    from live_recorder import doctor

    def places(c):
        return [check.detail.split(" — ")[0] for check in doctor.check_storage(c)]

    data, rec = tmp_path / "data", tmp_path / "rec"
    assert places(cfg(tmp_path)) == [str(data), str(data / "logs"), str(rec)]
    assert places(attached(tmp_path, "chzzk")) == [str(data / "chzzk"), str(data / "logs" / "chzzk"), str(rec / "chzzk")]
    assert places(alone(tmp_path, "cime")) == [str(data / "cime"), str(data / "logs" / "cime"), str(rec / "cime")]
    assert places(hub(tmp_path)) == [str(data / "hub"), str(data / "logs" / "hub")]
