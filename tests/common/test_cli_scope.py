"""서버가 아닌 명령이 보는 자료. 역할을 밝히지 않으면 나뉜 자료다."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from live_recorder import cli
from live_recorder.core import assembly
from live_recorder.instance import scope

ROOT = Path(__file__).resolve().parents[2]
CHANNEL = "a" * 32


def run(tmp_path, *args, **env):
    (tmp_path / "rec").mkdir(exist_ok=True)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_RECORDER_") or k in ("LIVE_RECORDER_FFMPEG", "LIVE_RECORDER_FFPROBE")}
    command = [sys.executable, "-m", "live_recorder", "--data-dir", str(tmp_path / "data"), "--record-root", str(tmp_path / "rec"), *args]
    return subprocess.run(command, cwd=ROOT, env=dict(clean, PYTHONPATH=str(ROOT), **env), capture_output=True, text=True,
                          timeout=60, stdin=subprocess.DEVNULL)


def made(tmp_path):
    data = tmp_path / "data"
    return sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()) if data.exists() else []


def test_first_commands_leave_data_the_next_start_accepts(tmp_path):
    """설치 안내의 첫 명령이 뿌리에 옛 꼴의 파일을 만들면 실행기가 뜨지 않는다."""
    from live_recorder import supervisor

    shown = run(tmp_path, "account", "setup-code")
    assert shown.returncode == 0 and "첫 설정 코드" in shown.stdout, shown.stderr
    added = run(tmp_path, "channel", "add", CHANNEL, "--name", "시험", "--platform", "chzzk")
    assert added.returncode == 0, added.stderr
    assert str(tmp_path / "rec" / "chzzk" / "시험") in added.stdout
    assert made(tmp_path)[0].startswith("chzzk/") and "hub/secrets/setup-code" in made(tmp_path)
    assert not [name for name in made(tmp_path) if "/" not in name]
    supervisor.check_legacy(tmp_path / "data")
    supervisor._private(tmp_path / "data" / "chzzk")
    listed = run(tmp_path, "channel", "list", "--platform", "chzzk")
    assert CHANNEL in listed.stdout
    assert CHANNEL not in run(tmp_path, "channel", "list", "--platform", "cime").stdout
    assert json.loads(run(tmp_path, "status", "--platform", "chzzk", "--json").stdout)["channels"][0]["channel_id"] == CHANNEL


@pytest.mark.parametrize("args, choice", [
    (("channel", "list"), "--platform"), (("channel", "add", CHANNEL, "--name", "x"), "--platform"),
    (("status",), "--platform"), (("sessions",), "--platform"), (("cookie", "status"), "--platform"),
    (("start", CHANNEL), "--platform"), (("refinalize", "1"), "--platform"),
    (("settings", "show"), "--hub"), (("settings", "set", "fm_trash=false"), "--hub"), (("diagnostics",), "--hub"),
    (("migrate", "--from", "/nowhere"), "LIVE_RECORDER_ROLE=all"),
])
def test_commands_ask_which_data_before_writing(tmp_path, args, choice):
    refused = run(tmp_path, *args)
    assert refused.returncode == 1 and choice in refused.stderr, refused.stderr
    assert made(tmp_path) == []


def test_hub_and_platform_settings_are_separate(tmp_path):
    assert "fm_trash = True" in run(tmp_path, "settings", "set", "--hub", "fm_trash=true").stdout
    assert "fm_trash = True" in run(tmp_path, "settings", "show", "--hub").stdout
    assert "fm_trash = True" in run(tmp_path, "settings", "show", LIVE_RECORDER_ROLE="hub").stdout
    refused = run(tmp_path, "settings", "set", "--hub", "check_interval=30")
    assert refused.returncode == 1 and "허브의 설정이 아닙니다" in refused.stderr
    refused = run(tmp_path, "settings", "set", "--hub", "notify_enabled=true")
    assert refused.returncode == 1 and "chat_id" in refused.stderr
    assert "check_interval = 30" in run(tmp_path, "settings", "set", "--platform", "cime", "check_interval=30").stdout
    refused = run(tmp_path, "settings", "set", "--platform", "cime", "fm_trash=false")
    assert refused.returncode == 1 and "허브에서" in refused.stderr
    assert made(tmp_path)[0] == "cime/recorder.sqlite3" and "hub/hub.sqlite3" in made(tmp_path)


def test_doctor_and_diagnostics_work_on_split_data(tmp_path):
    assert run(tmp_path, "account", "setup-code").returncode == 0
    checked = run(tmp_path, "doctor", "--port", "0")
    assert "자료 폴더" in checked.stdout and "거부" not in checked.stderr, checked.stderr
    for args in (("--hub",), ("--platform", "chzzk")):
        pack = run(tmp_path, "diagnostics", *args)
        assert pack.returncode == 0 and f"/logs/{args[-1].lstrip('-')}/diagnostics/" in pack.stdout, pack.stdout + pack.stderr


def test_old_data_is_refused_unless_one_process_is_named(tmp_path):
    named = {"LIVE_RECORDER_ROLE": "all"}
    assert run(tmp_path, "channel", "add", CHANNEL, "--name", "시험", **named).returncode == 0
    before = made(tmp_path)
    for args in (("channel", "list", "--platform", "chzzk"), ("account", "setup-code"), ("settings", "show", "--hub")):
        refused = run(tmp_path, *args)
        assert refused.returncode == 1 and "splitmigrate" in refused.stderr and "LIVE_RECORDER_ROLE=all" in refused.stderr
    assert made(tmp_path) == before
    assert CHANNEL in run(tmp_path, "channel", "list", **named).stdout
    refused = run(tmp_path, "channel", "list", "--platform", "chzzk", **named)
    assert refused.returncode == 1 and "한 프로세스" in refused.stderr


@pytest.mark.parametrize("names, hub_ok, platform_ok", [((), True, False), (("cime",), False, True)])
def test_single_role_image_needs_no_choice(tmp_path, monkeypatch, capsys, names, hub_ok, platform_ok):
    """허브나 플랫폼 하나만 든 이미지에서는 그 역할의 자료를 본다."""
    for key in [k for k in os.environ if k.startswith("LIVE_RECORDER_ROLE") or k.startswith("LIVE_RECORDER_PLATFORM")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(assembly, "platforms", lambda: names)
    (tmp_path / "rec").mkdir()
    base = ["--data-dir", str(tmp_path / "data"), "--record-root", str(tmp_path / "rec")]

    def ok(*args):
        monkeypatch.setattr(scope, "_scope", None)
        code = cli.main([*base, *args])
        capsys.readouterr()
        return code == 0

    assert ok("account", "setup-code")
    assert ok("channel", "list") == platform_ok
    assert ok("settings", "show")
    assert ok("settings", "show", "--hub") == hub_ok
    assert not ok("settings", "show", "--platform", "chzzk")
    assert not (tmp_path / "data" / "recorder.sqlite3").exists() and not (tmp_path / "data" / "secrets").exists()


def test_legacy_notice_offers_one_process_only_where_it_can_run(tmp_path, monkeypatch):
    """치지직이 없는 설치본(허브만 든 이미지)에는 뜰 수 없는 한 프로세스 실행을 권하지 않는다."""
    from live_recorder import supervisor
    from live_recorder.core.config import ConfigError

    (tmp_path / "recorder.sqlite3").write_bytes(b"")
    for names, offered in ((("chzzk", "cime"), True), ((), False), (("youtube",), False)):
        monkeypatch.setattr(supervisor.installed, "platforms", lambda names=names: names)
        with pytest.raises(ConfigError) as refused:
            supervisor.check_legacy(tmp_path)
        assert "splitmigrate" in str(refused.value) and ("LIVE_RECORDER_ROLE=all" in str(refused.value)) is offered
