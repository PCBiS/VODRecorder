"""P2 묶음 2: 플랫폼 역할의 자료·로그 자리, 옛 자리 거부, 로그 읽기 격리를 새 프로세스에서 확인한다."""

import io
import json
import os
import re
import secrets
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
LEGACY_SENTINEL = "LEGACY_ROOT_LOG_SENTINEL_12345"
PLATFORM_SENTINEL = "PLATFORM_ONLY_LOG_SENTINEL_67890"


def child_env(**values):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))), **values)
    return env


def run_child(args, env):
    return subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def tree_snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else b"<dir>"
        for p in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_platform_paths_logs_and_readers_are_isolated(tmp_path, pid):
    """플랫폼 역할은 자기 폴더와 hub/secrets만 쓰고 자기 로그만 읽는다."""
    result = run_child([str(__file__), "platform", str(tmp_path), pid], child_env())
    assert result.returncode == 0, result.stderr


def test_platform_default_log_dir_uses_data_logs_subdir(tmp_path):
    """자료 폴더만 주고 로그 폴더를 주지 않으면 <자료>/logs/<플랫폼>/<플랫폼>.log다."""
    result = run_child([str(__file__), "default_logs", str(tmp_path), "cime"], child_env())
    assert result.returncode == 0, result.stderr


def test_platform_setup_code_uses_hub_secrets(tmp_path):
    """계정이 없는 플랫폼 프로세스의 첫 설정 코드는 <자료>/hub/secrets/setup-code에 생긴다."""
    result = run_child([str(__file__), "setup_code", str(tmp_path), "cime"], child_env())
    assert result.returncode == 0, result.stderr


def test_platform_refuses_when_legacy_db_exists_without_touching_disk(tmp_path):
    """새 자리 DB는 없고 옛 자리 DB가 있으면 거부하고 어떤 파일·폴더도 만들거나 바꾸지 않는다."""
    data = tmp_path / "data"
    rec = tmp_path / "rec"
    logs = tmp_path / "logs"
    data.mkdir()
    rec.mkdir()
    logs.mkdir()
    (data / "recorder.sqlite3").write_bytes(b"legacy-db-placeholder")
    before_data = tree_snapshot(data)
    before_logs = tree_snapshot(logs)
    before_rec = tree_snapshot(rec)

    commands = [
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "web", "--quiet", "--role", "platform", "--platform", "cime"], child_env()),
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "serve", "--quiet", "--role", "platform", "--platform", "chzzk"], child_env()),
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "channel", "list"], child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="cime")),
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "cookie", "status"], child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="cime")),
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "status"], child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="cime")),
        (["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
          "diagnostics"], child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="cime")),
    ]
    for argv, env in commands:
        res = run_child(argv, env)
        assert res.returncode == 1, (argv, res.returncode, res.stderr)
        assert "옛 자리의 자료" in res.stderr, (argv, res.stderr)

    assert tree_snapshot(data) == before_data
    assert tree_snapshot(logs) == before_logs
    assert tree_snapshot(rec) == before_rec


def test_platform_starts_when_both_new_and_legacy_db_exist(tmp_path):
    """새 자리 DB가 이미 있으면 옛 자리 DB가 남아 있어도 새 자리로 시작한다."""
    result = run_child([str(__file__), "both_dbs", str(tmp_path), "cime"], child_env())
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("second_args", [
    ["serve", "--quiet", "--role", "platform", "--platform", "chzzk"],
    ["serve", "--quiet", "--role", "all"],
])
def test_instance_lock_blocks_second_process_on_same_data_root(tmp_path, second_args):
    """보완 1. 같은 자료 뿌리에서 다른 플랫폼 둘 또는 all+platform이 함께 뜨지 못한다."""
    from live_recorder.core.config import AppConfig
    from live_recorder.recording.engine import InstanceLock

    data = tmp_path / "data"
    rec = tmp_path / "rec"
    logs = tmp_path / "logs"
    data.mkdir()
    rec.mkdir()
    logs.mkdir()
    # 첫 프로세스(cime)가 자료 뿌리의 instance.lock을 쥔 상태를 만든다
    lock = InstanceLock(data / "instance.lock")
    lock.acquire()
    try:
        cime_cfg = AppConfig.from_env(str(data), str(rec), str(logs))
        assert cime_cfg.lock_path == data / "instance.lock"
        assert InstanceLock.held(cime_cfg.lock_path)

        res = run_child(
            ["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
             *second_args],
            child_env(),
        )
        assert res.returncode == 2, (second_args, res.returncode, res.stderr)
        assert "이미 실행 중인 인스턴스가 있습니다" in res.stderr, res.stderr
        assert not (data / "chzzk" / "instance.lock").exists()

        status = run_child(
            ["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
             "status", "--json"],
            child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="chzzk"),
        )
        assert status.returncode == 0, status.stderr
        # 명령줄은 자기 역할의 잠금을 본다: 뿌리를 쥔 것은 다른 프로세스이고 치지직 인스턴스는 돌고 있지 않다
        assert json.loads(status.stdout)["server_running"] is False
        own = InstanceLock(data / "chzzk" / "instance.lock")
        own.acquire()
        try:
            status = run_child(
                ["-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
                 "status", "--json"],
                child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="chzzk"),
            )
            assert status.returncode == 0, status.stderr
            assert json.loads(status.stdout)["server_running"] is True
        finally:
            own.release()
    finally:
        lock.release()


def test_unscoped_all_role_keeps_legacy_paths_and_log_format(tmp_path):
    """원칙: 역할 없는 실행(all)은 기존 경로·로그 파일 이름·로그 줄을 그대로 쓴다."""
    result = run_child([str(__file__), "all", str(tmp_path), "chzzk"], child_env())
    assert result.returncode == 0, result.stderr


def test_platform_youtube_vendor_root_uses_instance_dir(tmp_path):
    """유튜브 교체 도구는 <자료>/youtube/vendor/yt-dlp에 둔다."""
    code = (
        "from pathlib import Path; "
        "from live_recorder.instance import scope; "
        "from live_recorder.core.config import AppConfig; "
        "from live_recorder.platforms.youtube import vendor; "
        "scope.initialize('youtube'); "
        f"cfg = AppConfig.from_env({str(tmp_path / 'data')!r}, {str(tmp_path / 'rec')!r}); "
        f"assert vendor.root(cfg) == Path({str(tmp_path / 'data' / 'youtube' / 'vendor' / 'yt-dlp')!r})"
    )
    res = run_child(["-c", code], child_env())
    assert res.returncode == 0, res.stderr


def test_json_formatter_platform_field_rules():
    """platform 필드는 기본값으로 넣고, 줄에 이미 있으면 그 값을 유지한다."""
    import logging

    from live_recorder.core import logs

    fmt = logs.JsonFormatter(platform="cime")
    plain = logging.LogRecord("live_recorder.test", logging.INFO, __file__, 1, "일반", (), None)
    assert json.loads(fmt.format(plain))["platform"] == "cime"

    preset = logging.LogRecord("live_recorder.test", logging.INFO, __file__, 2, "지정", (), None)
    preset.platform = "other"
    assert json.loads(fmt.format(preset))["platform"] == "other"

    unscoped = logs.JsonFormatter()
    assert "platform" not in json.loads(unscoped.format(plain))


def _write_decoy_log(path: Path, event: str, msg: str, *, platform: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": "2026-12-25T00:00:00.000+00:00", "level": "ERROR", "logger": "live_recorder.engine",
           "event": event, "msg": msg, "tmpl": msg}
    if platform is not None:
        row["platform"] = platform
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")


def _seed_enabled(db_path: Path, record_root: Path, enabled: list[str]) -> None:
    from live_recorder.core import store as st

    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = st.Store(db_path, record_root)
    store.set_extra({"ext:enabled": enabled})
    store.close()


def _assert_no_legacy_paths(data: Path, logs: Path, pid: str) -> None:
    for p in (
        data / "recorder.sqlite3",
        data / "replay",
        data / "secrets",
        data / "ext",
        data / "cime-channels.json",
        data / "vendor",
    ):
        assert not p.exists(), f"옛 자리가 생겼다: {p}"
    assert (data / pid / "instance.lock").exists()  # 역할 잠금은 역할 폴더에 있다
    assert not (data / pid / "ext" / "reencode").exists()
    assert not (logs / "diagnostics").exists()


def _run_platform(base: Path, pid: str, *, with_log_dir: bool, with_legacy_db: bool, setup_code_only: bool) -> None:
    import uvicorn
    from fastapi.testclient import TestClient

    from live_recorder import cli, diagnostics, logexport
    from live_recorder.core import secretstore, store as st
    from reencode_worker.protocol import DIRS, STAGING_NAME

    data = base / "data"
    rec = base / "rec"
    logs = base / "logs" if with_log_dir else data / "logs"
    queue_dir = base / "reencode-queue"
    rec.mkdir(parents=True)
    (rec / STAGING_NAME).mkdir()
    queue_dir.mkdir()
    inst = data / pid
    hub_secrets = data / "hub" / "secrets"
    hub_ext = data / "hub" / "ext"

    if not setup_code_only:
        _seed_enabled(inst / "recorder.sqlite3", rec, ["downloads", "reencode"])
    if with_legacy_db:
        data.mkdir(parents=True, exist_ok=True)
        (data / "recorder.sqlite3").write_bytes(b"legacy-untouched")

    # 뿌리에 옛 로그를 미끼로 둔다(플랫폼 프로세스가 읽지 않아야 한다)
    if with_log_dir and not setup_code_only:
        _write_decoy_log(logs / "live-recorder.log", "legacy_root_event", LEGACY_SENTINEL)

    password = secrets.token_urlsafe(24)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("REENCODE_WORKER_QUEUE", str(queue_dir))
        patch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
        if not setup_code_only:
            patch.setenv("LIVE_RECORDER_ADMIN_USER", "admin")
            patch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", password)

        def run(server):
            app = server.config.app
            cfg = app.state.engine.cfg
            assert cfg.platform == pid
            assert cfg.db_path == inst / "recorder.sqlite3"
            assert cfg.lock_path == inst / "instance.lock"
            # 허브에 물리지 않은 플랫폼은 뿌리와 허브의 잠금도 쥔다
            assert cfg.lock_paths == (data / "instance.lock", data / "hub" / "instance.lock", inst / "instance.lock")
            from live_recorder.downloads import store as dl_store

            assert dl_store.location(cfg) == (inst, "downloads.sqlite3", "downloads.lock")
            assert cfg.extensions_dir == inst / "ext"
            assert cfg.hub_extensions_dir == hub_ext
            assert cfg.account_path == hub_secrets / "account.json"
            assert cfg.setup_code_path == hub_secrets / "setup-code"
            assert cfg.api_keys_path == hub_secrets / "api-keys.json"
            assert cfg.telegram_path == hub_secrets / "telegram.json"
            assert cfg.log_dir == logs
            assert cfg.instance_log_dir == logs / pid
            assert cfg.log_filename == f"{pid}.log"

            # 저장 폴더 검사는 뿌리(data_dir, log_dir) 기준이다
            with pytest.raises(st.ValidationError):
                st.resolve_output_dir(rec, str(data))
            with pytest.raises(st.ValidationError):
                st.resolve_output_dir(rec, str(logs))

            with TestClient(app) as client:
                if setup_code_only:
                    assert (hub_secrets / "setup-code").is_file()
                    assert not (data / "secrets").exists()
                    return

                assert client.post("/api/login", json={"username": "admin", "password": password}).status_code == 200
                client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]

                # opt-in 플랫폼은 먼저 켠다
                if pid == "cime":
                    assert client.post(f"/api/platforms/{pid}/enable", json={"agree": True}).status_code == 200

                # 쿠키 저장 -> <자료>/<플랫폼>/secrets/cookies.json
                cookie_key = "NID_AUT" if pid == "chzzk" else "mauth-authorization-code"
                resp = client.put("/api/cookies", json={cookie_key: "dummy-cookie-value-123"})
                assert resp.status_code == 200, resp.text
                # 텔레그램 저장 -> <자료>/hub/secrets/telegram.json
                secretstore.telegram_save(cfg.telegram_path, "123456:DUMMY-BOT-TOKEN-abcdef", "-10012345")
                # 접근 키 생성 -> <자료>/hub/secrets/api-keys.json
                assert client.post("/api/keys", json={"name": "testkey", "scope": "view"}).status_code == 201

                if pid == "cime":
                    from live_recorder.platforms.cime import platform as cime_mod

                    client_obj = cime_mod.CimeClient(cfg)
                    client_obj.handles.set("12345", "testhandle")
                    assert (inst / "cime-channels.json").is_file()
                    assert not (data / "cime-channels.json").exists()

                # 자기 로그 파일에 식별 줄 추가
                log_path = logs / pid / f"{pid}.log"
                assert log_path.is_file()
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "ts": "2026-12-25T01:00:00.000+00:00", "level": "INFO",
                        "logger": "live_recorder.engine", "event": "platform_marker",
                        "msg": PLATFORM_SENTINEL, "platform": pid,
                    }, ensure_ascii=False) + "\n")

                # 로그 보기 격리
                view = client.get("/api/logs?limit=200").json()
                view_blob = json.dumps(view, ensure_ascii=False)
                assert PLATFORM_SENTINEL in view_blob
                assert LEGACY_SENTINEL not in view_blob

                # 로그 내려받기 격리 + 파일 이름 + manifest
                exp = client.post("/api/logs/export", json={"range": "all"})
                assert exp.status_code == 200, exp.text
                disp = exp.headers["content-disposition"]
                assert re.fullmatch(rf'attachment; filename="vodrecorder-logs-{pid}-\d{{8}}-\d{{6}}\.zip"', disp), disp
                with zipfile.ZipFile(io.BytesIO(exp.content)) as z:
                    names = set(z.namelist())
                    assert f"logs/{pid}.jsonl" in names and logexport.LOG_FILE not in names
                    exported = z.read(f"logs/{pid}.jsonl").decode("utf-8")
                    assert PLATFORM_SENTINEL in exported and LEGACY_SENTINEL not in exported
                    manifest = json.loads(z.read("manifest.json"))
                    not_inc = "\n".join(manifest["not_included"])
                    assert "secrets/cookies.json" in not_inc
                    assert "hub/secrets/account.json" in not_inc
                    assert "downloads.sqlite3" in not_inc

                # 진단 묶음 격리
                pack = diagnostics.create(cfg, "start")
                assert pack.parent == logs / pid / "diagnostics"
                with zipfile.ZipFile(pack) as z:
                    summary = json.loads(z.read("log_summary.json"))
                    events = {p["event"] for p in summary["problems"]}
                    assert "legacy_root_event" not in events

        patch.setattr(uvicorn.Server, "run", run)
        argv = ["--data-dir", str(data), "--record-root", str(rec)]
        if with_log_dir:
            argv += ["--log-dir", str(logs)]
        argv += ["web", "--quiet", "--role", "platform", "--platform", pid]
        assert cli.main(argv) == 0

    if setup_code_only:
        assert (hub_secrets / "setup-code").is_file()
        assert not (data / "secrets").exists()
        return

    # 새 자리 파일 모두 확인
    for p in (
        data / "instance.lock",
        inst / "recorder.sqlite3",
        inst / "downloads.sqlite3",
        inst / "downloads.lock",
        inst / "secrets" / "cookies.json",
        inst / "ext" / "downloads",
        hub_ext / "reencode",
        hub_secrets / "account.json",
        hub_secrets / "telegram.json",
        hub_secrets / "api-keys.json",
        logs / pid / f"{pid}.log",
    ):
        assert p.exists(), f"새 자리에 없다: {p}"
    assert all((queue_dir / d).is_dir() for d in DIRS)

    if with_legacy_db:
        assert (data / "recorder.sqlite3").read_bytes() == b"legacy-untouched"
    else:
        _assert_no_legacy_paths(data, logs, pid)

    # 모든 로그 줄에 platform 필드가 자기 플랫폼 ID로 들어 있는지 확인
    lines = (logs / pid / f"{pid}.log").read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        row = json.loads(line)
        assert row.get("platform") == pid, row

    # youtube vendor.root 경로도 확인(별도 프로세스에서는 youtube 모듈 import 안 하므로 config 기준으로만 검사하지 않는다)
    if with_log_dir:
        assert (logs / "live-recorder.log").read_text(encoding="utf-8").find(LEGACY_SENTINEL) >= 0


def _run_all(base: Path) -> None:
    import uvicorn
    from fastapi.testclient import TestClient

    from live_recorder import cli, diagnostics, logexport
    from live_recorder.core import secretstore
    from reencode_worker.protocol import DIRS, STAGING_NAME

    data = base / "data"
    rec = base / "rec"
    logs = base / "logs"
    queue_dir = base / "reencode-queue"
    rec.mkdir(parents=True)
    (rec / STAGING_NAME).mkdir()
    queue_dir.mkdir()
    _seed_enabled(data / "recorder.sqlite3", rec, ["downloads", "reencode"])
    _write_decoy_log(logs / "cime" / "cime.log", "other_platform_event", LEGACY_SENTINEL, platform="cime")

    password = secrets.token_urlsafe(24)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("REENCODE_WORKER_QUEUE", str(queue_dir))
        patch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
        patch.setenv("LIVE_RECORDER_ADMIN_USER", "admin")
        patch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", password)

        def run(server):
            app = server.config.app
            cfg = app.state.engine.cfg
            assert cfg.platform is None
            with TestClient(app) as client:
                assert client.post("/api/login", json={"username": "admin", "password": password}).status_code == 200
                client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]
                assert client.put("/api/cookies", json={"NID_AUT": "dummy-all-value-123"}).status_code == 200
                secretstore.telegram_save(cfg.telegram_path, "123456:DUMMY-BOT-TOKEN-abcdef", "-10012345")
                assert client.post("/api/keys", json={"name": "allkey", "scope": "view"}).status_code == 201

                view = client.get("/api/logs?limit=200").json()
                assert LEGACY_SENTINEL not in json.dumps(view, ensure_ascii=False)

                exp = client.post("/api/logs/export", json={"range": "all"})
                assert exp.status_code == 200
                disp = exp.headers["content-disposition"]
                assert re.fullmatch(r'attachment; filename="vodrecorder-logs-\d{8}-\d{6}\.zip"', disp), disp
                with zipfile.ZipFile(io.BytesIO(exp.content)) as z:
                    assert logexport.LOG_FILE in z.namelist()
                    assert LEGACY_SENTINEL not in z.read(logexport.LOG_FILE).decode("utf-8")

                pack = diagnostics.create(cfg, "start")
                assert pack.parent == logs / "diagnostics"

        patch.setattr(uvicorn.Server, "run", run)
        assert cli.main(["--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
                         "web", "--quiet", "--role", "all"]) == 0

    for p in (
        data / "recorder.sqlite3",
        data / "replay" / "replay.sqlite3",
        data / "replay" / "manager.lock",
        data / "instance.lock",
        data / "ext" / "downloads",
        data / "ext" / "reencode",
        data / "secrets" / "account.json",
        data / "secrets" / "chzzk-cookies.json",
        data / "secrets" / "telegram.json",
        data / "secrets" / "api-keys.json",
        logs / "live-recorder.log",
    ):
        assert p.exists(), f"기존 자리에 없다: {p}"
    for p in (data / "chzzk", data / "hub"):
        assert not p.exists(), f"역할 없는 실행에서 새 자리가 생겼다: {p}"
    rows = [json.loads(line) for line in (logs / "live-recorder.log").read_text(encoding="utf-8").splitlines()]
    assert any("platform" not in r for r in rows)


if __name__ == "__main__":
    mode, path, pid = sys.argv[1:]
    base = Path(path)
    if mode == "platform":
        _run_platform(base, pid, with_log_dir=True, with_legacy_db=False, setup_code_only=False)
    elif mode == "default_logs":
        _run_platform(base, pid, with_log_dir=False, with_legacy_db=False, setup_code_only=False)
    elif mode == "setup_code":
        _run_platform(base, pid, with_log_dir=True, with_legacy_db=False, setup_code_only=True)
    elif mode == "both_dbs":
        _run_platform(base, pid, with_log_dir=True, with_legacy_db=True, setup_code_only=False)
    elif mode == "all":
        _run_all(base)
