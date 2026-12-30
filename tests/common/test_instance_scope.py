"""P2 묶음 1은 역할을 정하기 전에 플랫폼을 불러오지 않은 새 프로세스에서 확인한다."""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
BUILTINS = ("chzzk", "youtube", "cime")
CHANNELS = {"youtube": "UC" + "A" * 22, "cime": "12345", "fakeplat": "fp000001"}
FOREIGN_TABLES = ("channels", "sessions", "channel_state", "merges", "control")


def child_env(**values):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))), **values)
    return env


def run_child(args, env):
    return subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)


@pytest.mark.parametrize("pid, by_env", [("youtube", False), ("cime", True), ("fakeplat", False)])
def test_platform_web_starts_with_only_its_own_modules_and_routes(tmp_path, pid, by_env):
    """CLI, ASGI 시작·종료, 채널과 플랫폼 API, 동의·도구 점검."""
    env = child_env()
    if by_env:
        env.update(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM=pid)
    result = run_child([str(__file__), "web", str(tmp_path), pid], env)
    assert result.returncode == 0, result.stderr


def test_foreign_recording_rows_are_skipped_and_preserved(tmp_path):
    """다른 플랫폼의 작업자·기록·잠금은 없고 원본 행과 파일은 보존한다."""
    result = run_child([str(__file__), "mixed", str(tmp_path), "fakeplat"], child_env())
    assert result.returncode == 0, result.stderr


def test_platform_serve_starts_and_keeps_its_scope(tmp_path):
    """웹 없는 serve도 범위를 확정하고 실제 엔진 시작 경로에 닿는다."""
    result = run_child([str(__file__), "serve", str(tmp_path), "chzzk"], child_env())
    assert result.returncode == 0, result.stderr


def test_cli_uses_its_platform_for_omitted_arguments(tmp_path):
    """각 CLI 명령의 새 프로세스가 환경변수의 범위를 공유한다."""
    env = child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM="cime")
    command = ["-m", "live_recorder", "--data-dir", str(tmp_path / "data"), "--record-root", str(tmp_path / "rec")]
    cid = CHANNELS["cime"]
    added = run_child(command + ["channel", "add", cid, "--name", "local", "--no-auto"], env)
    assert added.returncode == 0, added.stderr
    edited = run_child(command + ["channel", "set", cid, "--name", "edited"], env)
    assert edited.returncode == 0, edited.stderr
    status = run_child(command + ["status", "--json"], env)
    assert status.returncode == 0, status.stderr
    assert [(c["platform"], c["name"]) for c in json.loads(status.stdout)["channels"]] == [("cime", "edited")]
    cookie = run_child(command + ["cookie", "status"], env)
    assert cookie.returncode == 0 and "mauth-authorization-code" in cookie.stdout
    # 설정·계정 명령도 같은 범위를 받는다: 자기 폴더와 hub/secrets만 쓰고 옛 자리에는 아무것도 만들지 않는다
    shown = run_child(command + ["settings", "show"], env)
    assert shown.returncode == 0, shown.stderr
    account = run_child(command + ["account", "status"], env)
    assert account.returncode == 0, account.stderr
    data = tmp_path / "data"
    assert (data / "cime" / "recorder.sqlite3").is_file()
    assert not (data / "recorder.sqlite3").exists() and not (data / "secrets").exists() and not (data / "replay").exists()
    rejected = run_child(command + ["cookie", "status", "--platform", "youtube"], env)
    assert rejected.returncode == 1 and "cime" in rejected.stderr
    rejected = run_child(command + ["channel", "add", cid, "--name", "other", "--platform", "youtube"], env)
    assert rejected.returncode == 1 and "cime" in rejected.stderr


def assert_only_platform(pid):
    from live_recorder.core import extensions, installed
    from live_recorder.platforms import registry

    own_extensions = {name for name, (_, _, owner) in registry.EXTENSIONS.items() if owner == pid}
    allowed = set(extensions.COMMON) | own_extensions
    assert registry.get(None).id == pid
    assert [p.id for p in registry.all_platforms()] == [pid] and installed.platforms() == (pid,)
    assert set(installed.extensions()) == {e.name for e in extensions.known()} == allowed
    for other in set(BUILTINS) - {pid}:
        assert registry.find(other) is None
        prefix = f"live_recorder.platforms.{other}"
        assert not [name for name in sys.modules if name == prefix or name.startswith(prefix + ".")]


def seed_mixed_db(cfg, pid):
    """채널 ID가 겹칠 때도 platform 열로 가르는지 본다. 외부 모듈·자료가 필요 없다."""
    from live_recorder.core import store as st

    cid = CHANNELS[pid]
    store = st.Store(cfg.db_path, cfg.record_root)
    store.set_extra({"ext:enabled": ["downloads", "youtube_video", "cime_media"],
                     st.PLATFORMS_ENABLED_KEY: ["youtube", "cime"], st.PLATFORMS_DISABLED_KEY: ["chzzk"]})
    stamp = st.now_iso()
    store.set_settings({"dotdir_quarantine_enabled": True})
    (cfg.record_root / ".other-platform-work").mkdir()
    (cfg.record_root / pid).mkdir()  # 자기 플랫폼의 파일은 상한(<녹화 루트>/<플랫폼>) 안에 둔다
    own_part = cfg.record_root / pid / "own.part"
    own_part.write_bytes(b"")
    own_session = store.create_session(platform=pid, channel_id=cid, title="own", live_id="1", part_path=str(own_part))
    part = cfg.record_root / "other.part"
    part.write_bytes(b"")
    for other in ("youtube", "cime"):
        with store.tx() as db:
            db.execute(
                "INSERT INTO channels(platform, channel_id, name, output_dir, quality, extension, auto_record, created_at)"
                " VALUES (?, ?, ?, ?, 'best', '.mp4', 0, ?)", (other, cid, "other", str(cfg.record_root), stamp),
            )
        opened = store.create_session(platform=other, channel_id=cid, title="other-open", live_id="2",
                                      part_path=str(part), final_path=str(part.with_suffix(".mp4")))
        ended = store.create_session(platform=other, channel_id=cid, title="other-ended", live_id="2",
                                     ended_at=stamp, finalize_status="pending")
        store.set_state(cid, st.RECORDING, other, session_id=opened)
        store.create_merge(platform=other, channel_id=cid, live_id="2", session_ids=[opened, ended],
                           status="running", output_path=str(part.with_suffix(".merged.mp4")),
                           fragment_dir=str(cfg.record_root / ".fragments"))
        store.push_control(cid, "remove", other)
    store.close()
    return own_session, part, own_part


def foreign_snapshot(cfg, pid):
    with sqlite3.connect(cfg.db_path) as db:
        return {table: db.execute(f"SELECT * FROM {table} WHERE platform != ? ORDER BY rowid", (pid,)).fetchall()
                for table in FOREIGN_TABLES}


def exercise_web(client, engine, pid, password, patch, mixed):
    from live_recorder.core import extensions, naming
    from live_recorder.platforms import credentials, registry

    assert client.get("/status").json() == {"status": "ok", "channels": []}
    assert client.post("/api/login", json={"username": "admin", "password": password}).status_code == 200
    client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]
    info = client.get("/api/platforms").json()
    assert info["default"] == pid and [p["id"] for p in info["platforms"]] == [pid]
    platform = registry.get(None)
    assert credentials.path(engine.cfg) == engine.cfg.data_dir / pid / "secrets" / "cookies.json"
    assert credentials.names() == platform.credential_spec.names
    tokens = client.get("/api/settings/filename-tokens", params={"date_format": naming.DEFAULT_DATE_SHAPE,
                                                               "time_format": naming.DEFAULT_TIME_SHAPE}).json()["tokens"]
    assert {t["token"]: t["example"] for t in tokens}["platform"] == pid
    assert {e.name for e in extensions.usable(engine.cfg)} <= set(extensions.builtin_modules())
    cid = CHANNELS[pid]
    body = {"channel_id": "@testchannel" if pid == "cime" else cid, "name": "local", "auto_record": False}
    if platform.opt_in:
        assert not info["platforms"][0]["enabled"] and info["platforms"][0]["notice"]["lines"]
        enable = f"/api/platforms/{pid}/enable"
        assert client.post("/api/channels", json=body).status_code == 409
        assert client.post(enable, json={"agree": False}).status_code == 422
        if pid == "youtube":
            from live_recorder.platforms.youtube import vendor

            patch.setattr(vendor, "self_check", lambda *a, **k: (False, "deno가 없습니다"))
            response = client.post(enable, json={"agree": True})
            assert response.status_code == 409 and "자체 점검에 실패" in response.text and "deno" in response.text
            patch.setattr(vendor, "self_check", lambda *a, **k: (True, ""))
        if pid == "cime":
            from live_recorder.platforms.cime.platform import CimeClient

            async def lookup(self, value, credentials):
                assert value == "@testchannel"
                return cid, "local"

            patch.setattr(CimeClient, "lookup_channel", lookup)
        assert client.post(enable, json={"agree": True}).status_code == 200

    response = client.post("/api/channels", json=body)
    assert response.status_code == 201, response.text
    assert response.json() == {"platform": pid, "channel_id": cid}
    assert client.patch(f"/api/channels/{cid}", json={"name": "renamed"}).status_code == 200
    rows = client.get("/api/channels").json()["channels"]
    assert [(c["platform"], c["channel_id"], c["name"]) for c in rows] == [(pid, cid, "renamed")]
    assert set(engine.workers) == {(pid, cid)} and engine.worker(cid) is not None
    assert set(platform.credential_spec.names) <= client.get("/api/cookies").json().keys()

    for method, path, data in (
        ("POST", "/api/channels", {**body, "platform": "chzzk"}),
        ("PATCH", f"/api/channels/{cid}?platform=chzzk", {"name": "wrong"}),
        ("POST", f"/api/channels/{cid}/start?platform=chzzk", None),
        ("GET", "/api/cookies?platform=chzzk", None),
        ("PUT", "/api/cookies?platform=chzzk", {}),
        ("POST", "/api/platforms/chzzk/enable", {"agree": True}),
        ("POST", "/api/platforms/chzzk/disable", None),
        ("POST", "/api/merges/check", {"platform": "chzzk", "channel_id": cid, "live_id": "1"}),
    ):
        response = client.request(method, path, json=data)
        assert response.status_code == 400 and pid in response.json()["error"], (method, path, response.text)

    if platform.opt_in:
        assert client.post(f"/api/platforms/{pid}/disable").status_code == 200
        assert not client.get("/api/platforms").json()["platforms"][0]["enabled"]
    if mixed:
        own_session, part, own_part = mixed
        assert client.get("/api/merges").json()["merges"] == []
        result = client.get("/api/sessions?limit=1").json()
        assert [s["id"] for s in result["sessions"]] == [own_session]
        assert [s["title"] for s in client.get("/api/sessions").json()["sessions"]] == ["own"]
        assert len(client.get("/api/view/sessions").json()["sessions"]) == 1
        assert engine.locked_paths() == [] and engine._busy_channel_dirs() == set()
        assert not own_part.exists() and part.exists()
        assert (engine.cfg.record_root / ".other-platform-work").is_dir()
        assert client.get("/api/sessions/missing").json()["total"] == 0
        assert client.post("/api/sessions/clean-missing").json()["deleted"] == 0
        assert client.put("/api/extensions", json={"enabled": ["downloads"]}).status_code == 200
        assert extensions.enabled_names(engine.store) == ["downloads", "youtube_video", "cime_media"]


def run_web(base, pid, mixed):
    import uvicorn
    from fastapi.testclient import TestClient

    from live_recorder import cli
    from live_recorder.core.config import AppConfig
    from live_recorder.instance import scope
    from live_recorder.platforms import registry

    assert not any(f"live_recorder.platforms.{p}" in sys.modules for p in BUILTINS)
    cfg = AppConfig.from_env(str(base / "data"), str(base / "rec"), str(base / "logs"))
    seed_cfg = AppConfig(**{**cfg.__dict__, "platform": pid})
    seed_cfg.record_root.mkdir()
    fixture = seed_mixed_db(seed_cfg, pid) if mixed else None
    before = foreign_snapshot(seed_cfg, pid) if mixed else None
    password = secrets.token_urlsafe(24)
    with pytest.MonkeyPatch.context() as patch:
        if pid == "fakeplat":
            patch.setitem(registry.BUILTIN, pid, "fake_platform")
        patch.setenv("LIVE_RECORDER_ADMIN_USER", "admin")
        patch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", password)

        def run(server):
            app = server.config.app
            assert scope.platform() == pid
            with pytest.raises(RuntimeError):
                scope.initialize(None)
            with pytest.raises(RuntimeError):
                scope.initialize("other")
            with TestClient(app) as client:
                assert_only_platform(pid)
                if mixed:
                    assert [e.name for e in app.state.extensions.active] == ["downloads"]
                exercise_web(client, app.state.engine, pid, password, patch, fixture)
            assert_only_platform(pid)

        patch.setattr(uvicorn.Server, "run", run)
        argv = ["--data-dir", str(cfg.data_dir), "--record-root", str(cfg.record_root),
                "--log-dir", str(cfg.log_dir), "web", "--quiet"]
        if "LIVE_RECORDER_ROLE" not in os.environ:
            argv += ["--role", "platform", "--platform", pid]
        assert cli.main(argv) == 0
    if mixed:
        assert foreign_snapshot(seed_cfg, pid) == before
        log = [json.loads(line) for line in (seed_cfg.instance_log_dir / seed_cfg.log_filename).read_text().splitlines()]
        [skipped] = [r for r in log if r.get("event") == "platform_rows_skipped"]
        assert skipped["platform_counts"] == {"cime": {"channels": 1, "sessions": 2},
                                              "youtube": {"channels": 1, "sessions": 2}}


def run_serve(base, pid):
    from live_recorder import cli
    from live_recorder.instance import scope
    from live_recorder.recording.engine import Engine

    async def serve(engine):
        assert scope.platform() == pid
        await engine.start()
        try:
            assert engine.started
            assert_only_platform(pid)
        finally:
            await engine.stop()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Engine, "serve", serve)
        assert cli.main(["--data-dir", str(base / "data"), "--record-root", str(base / "rec"), "serve",
                         "--quiet", "--role", "platform", "--platform", pid]) == 0


if __name__ == "__main__":
    mode, path, pid = sys.argv[1:]
    if mode == "serve":
        run_serve(Path(path), pid)
    else:
        run_web(Path(path), pid, mixed=mode == "mixed")
