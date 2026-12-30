"""P2 묶음 3: 플랫폼 역할의 저장 폴더 상한, 다운로드 기본 폴더, 옛 다운로드 폴더 읽기 전용 찾기,
점 폴더 격리 범위, 파일 관리자·상태 보고 뿌리를 확인한다."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def child_env(**values):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))), **values)
    return env


def run_child(mode: str, tmp_path: Path, *extra: str):
    return subprocess.run(
        [sys.executable, str(__file__), mode, str(tmp_path), *extra],
        cwd=ROOT, env=child_env(), capture_output=True, text=True, timeout=90,
    )


def dir_snapshot(root: Path) -> dict[str, tuple[str, int, str]]:
    """파일·폴더 목록과 해시·mtime(ns) 스냅샷."""
    out: dict[str, tuple[str, int, str]] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = os.lstat(p)
        if stat.S_ISDIR(st.st_mode):
            out[rel] = ("dir", st.st_mtime_ns, "")
        elif stat.S_ISREG(st.st_mode):
            out[rel] = ("file", st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        else:
            out[rel] = ("other", st.st_mtime_ns, "")
    return out


def _chmod_tree(root: Path, dir_mode: int, file_mode: int) -> None:
    if not root.exists():
        return
    for p in sorted(root.rglob("*"), reverse=True):
        if p.is_symlink():
            continue
        os.chmod(p, dir_mode if p.is_dir() else file_mode)
    os.chmod(root, dir_mode)


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_platform_output_dir_bounds_and_invalid_db_channel(tmp_path, pid):
    """상한 밖 거부, 기본 다운로드 폴더, 기존 DB의 상한 밖 채널, 파일 관리자·상태 보고."""
    result = run_child("bounds", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_legacy_download_dir_is_read_only_and_new_dir_wins(tmp_path, pid):
    """옛 폴더 읽기 전용 찾기(새 폴더 우선), _download_root 규칙, 읽기 전용 권한 불변."""
    result = run_child("legacy", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_dotdir_quarantine_is_scoped_to_platform_folder(tmp_path, pid):
    """점 폴더 격리·7일 삭제가 자기 플랫폼 폴더 안에서만 일어난다."""
    result = run_child("dotdir", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


def test_roleless_all_mode_is_unchanged(tmp_path):
    """원칙: 역할 없는 실행(all)은 상한·다운로드 기본 폴더·점 폴더 격리·파일 관리자가 그대로다."""
    result = run_child("all", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_extension_settings_route_enforces_read_only_and_check(tmp_path, pid):
    """후속 2-1. PATCH /api/extensions/{name}/settings도 read_only·settings_check·settings_applied를 거친다."""
    result = run_child("ext_settings", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


def test_all_mode_ignores_legacy_dir_and_rejects_symlinked_job_root(tmp_path):
    """후속 2-2. all 역할에서는 legacy_root가 항상 None이고 _download_root 심볼릭 링크를 거부한다."""
    result = run_child("all_legacy_symlink", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
@pytest.mark.parametrize("target_kind", ["other", "root"])
def test_platform_dir_symlink_inside_record_root_is_blocked(tmp_path, pid, target_kind):
    """후속 2-3. <녹화 루트>/<플랫폼>이 루트 안의 다른 폴더나 루트 자체를 가리키는 링크면 차단한다."""
    result = run_child("plat_symlink", tmp_path, pid, target_kind)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_out_of_bounds_sessions_and_merges_are_untouched(tmp_path, pid):
    """후속 2-4. 플랫폼 역할은 상한 밖 세션·합치기의 파일과 DB 값을 건드리지 않고 수동 조작을 거부한다."""
    result = run_child("oob_media", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


def test_out_of_bounds_sessions_and_merges_all_mode_still_works(tmp_path):
    """후속 2-4 짝. all 역할은 같은 자료에서 기존처럼 복구·조각 정리를 수행한다."""
    result = run_child("oob_media_all", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_same_name_collision_between_new_and_legacy(tmp_path, pid):
    """새 폴더 범위 작업은 옛 폴더로 넘어가지 않고, 새 파일 저장은 옛 폴더 이름과 겹치지 않게 피한다."""
    result = run_child("same_name", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_legacy_overlap_with_other_platforms_and_reserved_dirs(tmp_path, pid):
    """옛 폴더 찾기는 다른 플랫폼 폴더와 자료·로그 예약 폴더 아래로 내려가지 않고, 그 안의 옛 폴더는 쓰지 않는다."""
    result = run_child("legacy_overlap", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("pid", ["chzzk", "cime"])
def test_legacy_inside_own_platform_folder_dotdir_quarantine(tmp_path, pid):
    """옛 폴더가 자기 플랫폼 폴더 안이면 찾기는 되지만 점 폴더 격리의 대상이 된다."""
    result = run_child("legacy_own_dotdir", tmp_path, pid)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("role_pid", ["all", "chzzk", "cime"])
def test_cli_channel_add_rejects_reserved_dirs(tmp_path, role_pid):
    """CLI channel add·set도 웹과 같이 자료·로그·(플랫폼 역할의) hub 아래 저장 폴더를 거부한다."""
    result = run_child("cli_reserved", tmp_path, role_pid)
    assert result.returncode == 0, result.stdout + result.stderr


def _sample_channel_id(pid: str) -> str:
    return "0123456789abcdef0123456789abcdef" if pid == "chzzk" else "1234567"


def _sample_video_url(pid: str, num: str) -> tuple[str, str]:
    if pid == "chzzk":
        return f"https://chzzk.naver.com/video/{num}", num
    return f"https://ci.me/@chan/video/{num}", f"cime:vod:{num}"


def _make_legacy_job(m, ident: str, url: str, filename: str, download_root: str) -> None:
    payload = {
        "id": ident,
        "kind": "video",
        "platform": "chzzk",
        "url": url,
        "title": "옛 완료 영상",
        "quality": "1080p",
        "status": "completed",
        "stage": "completed",
        "filename": filename,
        "can_download": True,
        "created_at": "2026-12-20T00:00:00+00:00",
        "updated_at": "2026-12-20T00:00:00+00:00",
        "completed_at": "2026-12-20T00:00:00+00:00",
        "attempt": 1,
        "_download_root": download_root,
    }
    with m.db:
        m.store.save("job", "admin", payload)


def _child_bounds(tmp_path: Path, pid: str) -> None:
    from fastapi.testclient import TestClient

    from live_recorder.core import extensions, link, logs, secretstore
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads import extension as dl_ext
    from live_recorder.instance import scope, state_link
    from live_recorder.platforms import registry
    from live_recorder.recording.engine import Engine, Timings
    from live_recorder.web import create_app

    scope.initialize(pid)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    own_dir = rec / pid
    other = "youtube" if pid != "youtube" else "cime"
    other_dir = rec / other
    legacy_dir = rec / "replay"
    old_ch_dir = rec / "old_outside_channel"
    extra_dir = tmp_path / "extra_fm_root"
    for p in (data, own_dir, other_dir, legacy_dir, old_ch_dir, extra_dir, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    # 탈출 심볼릭 링크(<플랫폼>/escape -> ../<other>)
    (own_dir / "escape").symlink_to(other_dir)
    # 상한 밖 옛 채널의 .part 파일 (recover가 건드리면 안 된다)
    orphan_part = old_ch_dir / "orphan.mp4.part"
    orphan_part.write_bytes(b"keep-me")

    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    secretstore.create_account(cfg.account_path, "admin", "test-pass-12345")
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)

    # 1. resolve_output_dir 상한 검사
    assert st.resolve_output_dir(rec, f"{pid}/sub") == own_dir / "sub"
    assert st.resolve_output_dir(rec, f"{pid}/downloads") == own_dir / "downloads"
    for bad in (".", other, f"{other}/sub", "replay", f"{pid}/escape", f"{pid}/../{other}", str(data / "hub")):
        try:
            st.resolve_output_dir(rec, bad)
        except st.ValidationError as e:
            if bad == str(data / "hub") or bad == f"{pid}/../{other}":
                assert str(e)
            else:
                assert f"{pid}/" in str(e), (bad, str(e))
        else:
            raise AssertionError(f"허용되면 안 되는 경로: {bad}")

    # <플랫폼> 폴더 자체가 심볼릭 링크인 경우도 거부한다
    symlink_root = tmp_path / "symrec"
    symlink_root.mkdir()
    (symlink_root / pid).symlink_to(other_dir)
    try:
        st.resolve_output_dir(symlink_root, f"{pid}/sub")
    except st.ValidationError:
        pass
    else:
        raise AssertionError("플랫폼 폴더가 심볼릭 링크이면 거부해야 한다")

    # 2. 읽기 전용 예외(scoped=False)는 녹화 루트 안이라면 플랫폼 폴더 밖도 허용
    assert st.resolve_output_dir(rec, "replay", scoped=False) == legacy_dir
    for bad in ("../outside", "/etc", str(data / "hub")):
        try:
            st.resolve_output_dir(rec, bad, scoped=False)
        except st.ValidationError:
            pass
        else:
            raise AssertionError(f"scoped=False에서도 거부해야 함: {bad}")

    # 3. DB에 상한 밖 옛 채널이 미리 들어 있어도 서버가 뜨고 자료를 보존하며 녹화를 시작하지 않는다
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    old_cid = "old-channel-11111111111111111111" if pid == "chzzk" else "old-cime-chan"
    with store.tx() as db:
        db.execute(
            "INSERT INTO channels (platform, channel_id, name, output_dir, quality, extension, auto_record, created_at, video_codec)"
            " VALUES (?, ?, ?, ?, 'best', '.mp4', 1, '2026-12-20T00:00:00+00:00', 'h264')",
            (pid, old_cid, "옛 채널", str(old_ch_dir)),
        )
    if pid == "cime":
        store.set_extra({st.PLATFORMS_ENABLED_KEY: ["cime"]})
    store.set_extra({extensions.ENABLED_KEY: ["downloads"]})
    inside_dir = own_dir / "fm_inside"
    inside_dir.mkdir()
    store.set_settings({"fm_enabled": True, "fm_roots": [str(extra_dir), str(tmp_path / "rec"), str(inside_dir)]})
    # 다운로드 기본 폴더 확인
    assert dl_ext.default_dir() == f"{pid}/downloads"
    assert extensions.get_setting(store, "downloads", "replay_dir") == f"{pid}/downloads"
    assert extensions.get_setting(store, "downloads", "replay_legacy_dir") == ""
    store.close()

    timings = Timings(idle_poll=0.05, control_poll=0.05, maintenance_interval=60.0)
    app = create_app(cfg, timings=timings)
    with TestClient(app) as client:
        assert client.post("/api/login", json={"username": "admin", "password": "test-pass-12345"}).status_code == 200
        client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]

        # 시작 직후 워커가 상한 밖 채널의 상태를 기록하고 로그를 남기는지 기다린다
        deadline = time.monotonic() + 5.0
        state = None
        while time.monotonic() < deadline:
            state = app.state.engine.store.get_state(old_cid, pid)
            if state.get("error_flag") == 1:
                break
            time.sleep(0.05)
        assert state is not None
        assert state["state"] == st.STOPPED, state
        assert state["error_flag"] == 1, state
        assert f"{pid}/" in (state.get("error") or ""), state
        # DB의 output_dir 자료는 바꾸지 않았다
        assert app.state.engine.store.get_channel(old_cid, pid).output_dir == str(old_ch_dir)
        # 기동 복구도 상한 밖 폴더의 .part를 건드리지 않았다
        assert orphan_part.read_bytes() == b"keep-me"

        # 채널 화면에 알릴 수: 상한 밖 채널, 파일이 밖에 있어 닫지 못한 녹화 기록
        assert client.get("/api/channels").json()["outside"] == {"channels": 1, "sessions": 0}
        with app.state.engine.store.tx() as db:
            for part in (old_ch_dir / "left.mp4.part", own_dir / "in.mp4.part"):
                db.execute("INSERT INTO sessions (platform, channel_id, started_at, part_path)"
                           " VALUES (?, ?, '2026-12-20T00:00:00+00:00', ?)", (pid, old_cid, str(part)))
        assert client.get("/api/channels").json()["outside"] == {"channels": 1, "sessions": 1}
        with app.state.engine.store.tx() as db:
            db.execute("DELETE FROM sessions")

        # manual_start도 거부한다
        res = asyncio.run(app.state.engine.manual_start(old_cid, pid))
        assert f"{pid}/" in res, res

        # 로그에 output_dir_outside 기록
        log_text = (cfg.instance_log_dir / cfg.log_filename).read_text(encoding="utf-8")
        assert "output_dir_outside" in log_text

        # 새 채널 추가·수정 시 상한 밖 거부
        valid_cid = _sample_channel_id(pid)
        if pid == "chzzk":
            r = client.post("/api/channels", json={"channel_id": valid_cid, "name": "정상채널", "output_dir": f"{other}/bad"})
            assert r.status_code == 400 and f"{pid}/" in r.json()["error"], r.text
            r = client.post("/api/channels", json={"channel_id": valid_cid, "name": "정상채널", "output_dir": ""})
            assert r.status_code == 201, r.text
        else:
            with pytest.raises(st.ValidationError, match=f"{pid}/"):
                app.state.engine.store.add_channel(valid_cid, "정상채널", output_dir=f"{other}/bad", platform=pid)
            app.state.engine.store.add_channel(valid_cid, "정상채널", output_dir="", platform=pid)
        ch_saved = app.state.engine.store.get_channel(valid_cid, pid)
        assert ch_saved is not None and ch_saved.output_dir == str(own_dir / "정상채널"), ch_saved
        r = client.patch(f"/api/channels/{valid_cid}", json={"output_dir": "replay"})
        assert r.status_code == 400 and f"{pid}/" in r.json()["error"], r.text

        # 다운로드 설정 기본값과 상한 밖 거부, replay_legacy_dir 읽기 전용 거부
        r = client.get("/api/settings")
        assert r.status_code == 200
        s = r.json()["settings"]
        assert s["replay_dir"] == f"{pid}/downloads", s
        assert s["replay_legacy_dir"] == "", s
        r = client.patch("/api/settings", json={"replay_dir": "replay"})
        assert r.status_code == 400 and f"{pid}/" in r.json()["error"], r.text
        r = client.patch("/api/settings", json={"replay_legacy_dir": "replay"})
        assert r.status_code == 400 and "읽기 전용" in r.json()["error"], r.text

        # 파일 관리자: 기본 뿌리 = <플랫폼 폴더>, 설정한 뿌리는 자기 플랫폼 폴더 안인 것만, 상한 밖 옛 채널 제외
        roots = client.get("/api/files/roots").json()["roots"]
        sources = {item["source"] for item in roots}
        labels = {item["label"] for item in roots}
        assert "platform" in sources, roots
        assert f"플랫폼: {pid}" in labels, roots
        assert [item["label"] for item in roots if item["source"] == "setting"] == [str(inside_dir)], roots
        assert "채널: 옛 채널" not in labels, roots
        assert not labels & {str(extra_dir), str(tmp_path / "rec"), str(other_dir)}, roots
        # 설정 저장: 자기 플랫폼 폴더 밖(녹화 루트 전체, 다른 플랫폼 폴더, 녹화 루트 밖)은 거부, 안은 받는다
        for bad in (tmp_path / "rec", other_dir, extra_dir):
            r = client.patch("/api/settings", json={"fm_roots": [str(bad)]})
            assert r.status_code == 400 and "허용 루트" in r.json()["error"], r.text
        r = client.patch("/api/settings", json={"fm_roots": [str(inside_dir)]})
        assert r.status_code == 200, r.text

        # 상태 보고(roots): 자기 플랫폼 폴더·정상 채널·다운로드 폴더만 포함, 옛 채널 제외
        sc = state_link.StateClient(
            state_link.LinkConfig(
                scheme="http", host="127.0.0.1", port=9,
                secret=link.Secret(b"x" * 32), interval=5.0,
            ),
            app.state.engine,
            registry.find(pid),
            app.state.extensions,
        )
        rep = sc.report()
        assert str(own_dir) in rep["roots"], rep["roots"]
        assert str(old_ch_dir) not in rep["roots"], rep["roots"]
        assert str(own_dir / "정상채널") in rep["roots"], rep["roots"]

        # handle_file_change는 플랫폼 폴더 밖 변경을 무시한다
        with app.state.engine.store.tx() as db:
            db.execute(
                "INSERT INTO sessions (platform, channel_id, started_at, ended_at, output_path, finalize_status)"
                " VALUES (?, ?, '2026-12-20T00:00:00+00:00', '2026-12-20T01:00:00+00:00', ?, 'done')",
                (pid, old_cid, str(old_ch_dir / "old.mp4")),
            )
        changed = app.state.engine.store.handle_file_change("delete", str(old_ch_dir / "old.mp4"))
        assert changed == {"sessions": 0, "merges": 0}, changed

    logs.setup(None, console=False)


def _child_legacy(tmp_path: Path, pid: str) -> None:
    from live_recorder.core import extensions
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.manager import ReplayError, ReplayManager
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope

    scope.initialize(pid)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    own_dir = rec / pid
    new_dl = own_dir / "downloads"
    legacy_dl = rec / "replay"
    legacy_sub = legacy_dl / "sub"
    other_dl = rec / ("youtube" if pid != "youtube" else "cime") / "downloads"
    for p in (data, new_dl, legacy_sub, other_dl, log_dir):
        p.mkdir(parents=True, exist_ok=True)

    # 파일 배치
    (new_dl / "only_new.mp4").write_bytes(b"NEW-ONLY")
    (new_dl / "both.mp4").write_bytes(b"FROM-NEW")
    (legacy_dl / "both.mp4").write_bytes(b"FROM-LEGACY")
    (legacy_dl / "only_legacy.mp4").write_bytes(b"LEGACY-ONLY")
    (legacy_sub / "in_sub.mp4").write_bytes(b"LEGACY-SUB")
    (other_dl / "other.mp4").write_bytes(b"OTHER-PLAT")

    # 옛 폴더를 읽기 전용으로 잠그고 스냅샷
    _chmod_tree(legacy_dl, 0o500, 0o400)
    try:
        before = dir_snapshot(legacy_dl)
        cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
        cfg.instance_dir.mkdir(parents=True, exist_ok=True)
        store = st.Store(cfg.db_path, rec, cfg.telegram_path)
        store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): "replay"})

        def get_settings():
            from types import SimpleNamespace
            vals = {k: extensions.get_setting(store, "downloads", k) for k in extensions.find("downloads").settings}
            return SimpleNamespace(**vals, finalize_low_priority=True)

        svc = ReplayService(cfg, get_settings)
        assert svc.root_for(get_settings()) == new_dl
        assert svc.legacy_root_for(get_settings()) == legacy_dl

        # 1. replay_legacy_dir 설정 시 새 폴더 우선 + 옛 폴더 읽기 전용 찾기
        m = svc._open(get_settings())
        try:
            url1, key1 = _sample_video_url(pid, "101")
            url2, key2 = _sample_video_url(pid, "102")
            url3, key3 = _sample_video_url(pid, "103")
            url4, key4 = _sample_video_url(pid, "104")
            url5, key5 = _sample_video_url(pid, "105")
            url6, key6 = _sample_video_url(pid, "106")
            with m.db:
                m.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key1, "1080p", "new", "only_new.mp4", "2026-12-20T00:00:00+00:00"),
                )
                m.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key2, "1080p", "legacy", "only_legacy.mp4", "2026-12-20T00:00:00+00:00"),
                )
                m.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key3, "1080p", "both", "both.mp4", "2026-12-20T00:00:00+00:00"),
                )
                m.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key4, "1080p", "absent", "absent.mp4", "2026-12-20T00:00:00+00:00"),
                )
            assert m.video_states([key1, key2, key3, key4]) == {
                key1: "downloaded", key2: "downloaded", key3: "downloaded", key4: "missing",
            }

            _make_legacy_job(m, "a" * 32, url1, "only_new.mp4", str(new_dl))
            _make_legacy_job(m, "b" * 32, url2, "only_legacy.mp4", str(new_dl))
            _make_legacy_job(m, "c" * 32, url3, "both.mp4", str(legacy_dl))
            _make_legacy_job(m, "d" * 32, url4, "in_sub.mp4", str(legacy_sub))
            _make_legacy_job(m, "e" * 32, url5, "other.mp4", str(other_dl))
            _make_legacy_job(m, "f" * 32, url6, "only_legacy.mp4", str(legacy_dl))

            assert m.resolve_file("admin", "a" * 32).read_bytes() == b"NEW-ONLY"
            # 새 폴더 범위 안의 작업은 파일이 없어도 옛 폴더로 넘어가지 않는다
            with pytest.raises(ReplayError):
                m.resolve_file("admin", "b" * 32)
            # 새 폴더와 옛 폴더에 모두 있으면 새 폴더가 우선이다
            assert m.resolve_file("admin", "c" * 32).read_bytes() == b"FROM-NEW"
            # 옛 작업의 _download_root가 legacy_root 하위면 찾는다
            assert m.resolve_file("admin", "d" * 32).read_bytes() == b"LEGACY-SUB"
            # 다른 플랫폼 폴더의 _download_root는 거부한다
            with pytest.raises(ReplayError):
                m.resolve_file("admin", "e" * 32)
            # get_job도 can_download=True로 유지된다
            assert m.get_job("admin", "f" * 32)["can_download"] is True

            # 쓰기 경로들(_publish, work_root, 실패 작업 remove)을 밟아도 옛 폴더는 바뀌지 않는다
            src_tmp = m.work_root / "src.mp4"
            src_tmp.write_bytes(b"PUBLISHED-IN-NEW")
            published = m._publish("0" * 32, src_tmp, "new_pub.mp4")
            assert published.parent == new_dl
            assert m.work_root.parent == new_dl
            with m.db:
                m.store.save("job", "admin", {
                    "id": "1" * 32, "kind": "video", "platform": pid, "url": url4,
                    "title": "failed", "quality": "1080p", "status": "failed", "stage": "failed",
                    "filename": "only_legacy.mp4", "can_download": False,
                    "created_at": "2026-12-20T00:00:00+00:00", "updated_at": "2026-12-20T00:00:00+00:00",
                    "_download_root": str(legacy_dl),
                })
            m.remove("admin", "1" * 32)
            # check_change도 옛 폴더에 쓰지 않는다
            svc.manager = m
            asyncio.run(svc.check_change({"replay_dir": f"{pid}/downloads"}))
            assert dir_snapshot(legacy_dl) == before
        finally:
            m.db.close()

        # 2. replay_legacy_dir가 비면 옛 폴더 파일을 찾지 않는다
        store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): ""})
        m2 = ReplayManager(data / "m2", new_dl, 0, download_base=own_dir, legacy_root=None, legacy_base=rec)
        try:
            with m2.db:
                m2.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key2, "1080p", "legacy", "only_legacy.mp4", "2026-12-20T00:00:00+00:00"),
                )
            assert m2.video_states([key2]) == {key2: "missing"}
            _make_legacy_job(m2, "2" * 32, url2, "only_legacy.mp4", str(legacy_dl))
            with pytest.raises(ReplayError):
                m2.resolve_file("admin", "2" * 32)
        finally:
            m2.db.close()

        # 3. 없는 옛 폴더도 조용히 "파일 없음"으로 다룬다
        m3 = ReplayManager(data / "m3", new_dl, 0, download_base=own_dir, legacy_root=rec / "missing_legacy", legacy_base=rec)
        try:
            with m3.db:
                m3.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key2, "1080p", "legacy", "only_legacy.mp4", "2026-12-20T00:00:00+00:00"),
                )
            assert m3.video_states([key2]) == {key2: "missing"}
        finally:
            m3.db.close()

        # 최종 스냅샷: 옛 폴더의 파일 목록·해시·mtime이 완전히 그대로다
        assert dir_snapshot(legacy_dl) == before
        store.close()
    finally:
        _chmod_tree(legacy_dl, 0o755, 0o644)


def _child_dotdir(tmp_path: Path, pid: str) -> None:
    from live_recorder.core import logs
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.instance import scope
    from live_recorder.recording.maintenance import MaintenanceRunner

    scope.initialize(pid)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    own_dir = rec / pid
    other = "youtube" if pid != "youtube" else "cime"
    other_dir = rec / other
    legacy_dir = rec / "replay"
    old_ch_dir = rec / "old_ch"
    for p in (data, own_dir, other_dir, legacy_dir, old_ch_dir, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    # 상한 밖 옛 채널 등록
    old_cid = "old-dot-111111111111111111111111" if pid == "chzzk" else "old-dot-cime"
    with store.tx() as db:
        db.execute(
            "INSERT INTO channels (platform, channel_id, name, output_dir, quality, extension, auto_record, created_at, video_codec)"
            " VALUES (?, ?, ?, ?, 'best', '.mp4', 0, '2026-12-20T00:00:00+00:00', 'h264')",
            (pid, old_cid, "옛 채널", str(old_ch_dir)),
        )

    # 자기 폴더 안의 모르는 점 폴더 vs 허용 점 폴더
    (own_dir / ".unknown-own").mkdir()
    (own_dir / ".unknown-own" / "a.txt").write_bytes(b"1")
    (own_dir / "downloads" / ".work").mkdir(parents=True)
    # 녹화 루트 바로 아래·다른 플랫폼·옛 다운로드·상한 밖 옛 채널
    (rec / ".unknown-root").mkdir()
    (other_dir / ".unknown-other").mkdir()
    (legacy_dir / ".unknown-legacy").mkdir()
    (old_ch_dir / ".unknown-old-ch").mkdir()
    # 루트 격리 폴더의 낡은 항목도 지우지 않아야 한다
    old_root_q = rec / ".recorder-quarantine" / "20200101-000000-.stale"
    old_root_q.mkdir(parents=True)

    now = [1_700_000_000.0]
    runner = MaintenanceRunner(
        cfg, store, ext_dot_dirs=lambda: (".work",), quarantine_max_age=7 * 86400.0, clock=lambda: now[0],
    )
    res = runner.run_once()
    assert res["quarantined"] == 1 and res["purged"] == 0, res
    assert not (own_dir / ".unknown-own").exists()
    assert (own_dir / ".recorder-quarantine").is_dir()
    assert (own_dir / "downloads" / ".work").is_dir()
    # 밖의 점 폴더와 루트 격리 항목은 그대로
    assert (rec / ".unknown-root").is_dir()
    assert (other_dir / ".unknown-other").is_dir()
    assert (legacy_dir / ".unknown-legacy").is_dir()
    assert (old_ch_dir / ".unknown-old-ch").is_dir()
    assert old_root_q.is_dir()

    # 8일 뒤 purge도 자기 플랫폼 격리 폴더 안에서만
    now[0] += 8 * 86400.0
    res2 = runner.run_once()
    assert res2["purged"] == 1, res2
    assert old_root_q.is_dir()

    store.close()

    # <플랫폼 폴더> 자체가 심볼릭 링크이면 건너뛴다
    sym_rec = tmp_path / "sym_rec"
    sym_target = tmp_path / "sym_target"
    sym_rec.mkdir()
    (sym_target / ".unknown-sym").mkdir(parents=True)
    (sym_rec / pid).symlink_to(sym_target)
    cfg_sym = AppConfig(data_dir=data, record_root=sym_rec, log_dir_override=log_dir)
    store_sym = st.Store(cfg_sym.db_path, sym_rec, cfg_sym.telegram_path)
    runner_sym = MaintenanceRunner(cfg_sym, store_sym)
    assert runner_sym.run_once()["quarantined"] == 0
    assert (sym_target / ".unknown-sym").is_dir()
    store_sym.close()
    logs.setup(None, console=False)


def _child_all(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from live_recorder.core import extensions, link, logs, secretstore
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads import extension as dl_ext
    from live_recorder.instance import scope
    from live_recorder.recording.maintenance import MaintenanceRunner
    from live_recorder.web import create_app

    scope.initialize(None)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    for p in (data, rec, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    secretstore.create_account(cfg.account_path, "admin", "test-pass-12345")
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=None)

    assert st.resolve_output_dir(rec, ".") == rec.resolve()
    assert st.resolve_output_dir(rec, "replay") == rec.resolve() / "replay"
    assert st.resolve_output_dir(rec, "cime/sub") == rec.resolve() / "cime" / "sub"
    assert dl_ext.default_dir() == "replay"

    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_extra({extensions.ENABLED_KEY: ["downloads"]})
    store.set_settings({"fm_enabled": True, "fm_roots": [str(rec)]})
    assert extensions.get_setting(store, "downloads", "replay_dir") == "replay"

    (rec / ".unknown-root").mkdir()
    runner = MaintenanceRunner(cfg, store)
    assert runner.run_once()["quarantined"] == 1
    assert (rec / ".recorder-quarantine").is_dir()
    store.close()

    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/login", json={"username": "admin", "password": "test-pass-12345"}).status_code == 200
        roots = client.get("/api/files/roots").json()["roots"]
        assert "platform" not in {r["source"] for r in roots}
        # 역할 없는 실행은 설정한 뿌리를 좁히지 않는다(녹화 루트 전체도 그대로)
        assert [r["label"] for r in roots if r["source"] == "setting"] == [str(rec)], roots
        (rec / "cime").mkdir(exist_ok=True)
        client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]
        r = client.patch("/api/settings", json={"fm_roots": [str(rec), str(rec / "cime")]})
        assert r.status_code == 200, r.text
        assert client.get("/api/settings").json()["settings"]["replay_dir"] == "replay"
        assert set(client.get("/api/channels").json()) == {"channels", "disk", "gates"}
    logs.setup(None, console=False)


def _child_ext_settings(tmp_path: Path, pid: str) -> None:
    from fastapi.testclient import TestClient

    from live_recorder.core import extensions, logs, secretstore
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.instance import scope
    from live_recorder.web import create_app

    scope.initialize(pid)
    other = "youtube" if pid != "youtube" else "cime"
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    for p in (data, rec / pid, rec / other, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    secretstore.create_account(cfg.account_path, "admin", "test-pass-12345")
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)

    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_extra({extensions.ENABLED_KEY: ["downloads"]})
    store.close()

    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/login", json={"username": "admin", "password": "test-pass-12345"}).status_code == 200
        client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]

        r = client.patch("/api/extensions/downloads/settings", json={"replay_legacy_dir": "replay"})
        assert r.status_code == 400 and "읽기 전용" in r.json()["error"], r.text
        r = client.patch("/api/extensions/downloads/settings", json={"replay_dir": f"{other}/downloads"})
        assert r.status_code == 400 and f"{pid}/" in r.json()["error"], r.text
        r = client.patch("/api/extensions/downloads/settings", json={"replay_dir": f"{pid}/dl2"})
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["replay_dir"] == f"{pid}/dl2"
        dl_ext = client.app.state.extensions.ctx(extensions.find("downloads"))
        assert dl_ext.service.root_for(
            extensions.find("downloads") and type("S", (), {"replay_dir": f"{pid}/dl2"})()
        ) == rec / pid / "dl2"
        # settings_applied로 서비스가 새 폴더로 다시 열렸다
        assert dl_ext.service.manager.root == rec / pid / "dl2"
    logs.setup(None, console=False)


def _child_all_legacy_symlink(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from live_recorder.core import extensions
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.manager import ReplayError, ReplayManager
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope

    scope.initialize(None)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    new_dl, legacy_dl, real_sub = rec / "replay", rec / "old_replay", rec / "real_sub"
    for p in (data, new_dl, legacy_dl, real_sub, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    (legacy_dl / "only_legacy.mp4").write_bytes(b"LEGACY-ALL")
    (real_sub / "sym.mp4").write_bytes(b"SYMLINK-TARGET")
    sym_dir = rec / "sym_link"
    sym_dir.symlink_to(real_sub)

    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): "old_replay"})

    def get_settings():
        vals = {k: extensions.get_setting(store, "downloads", k) for k in extensions.find("downloads").settings}
        return SimpleNamespace(**vals, finalize_low_priority=True)

    svc = ReplayService(cfg, get_settings)
    assert svc.legacy_root_for(get_settings()) is None
    m = ReplayManager(data / "m", new_dl, 0, download_base=rec, legacy_root=legacy_dl, legacy_base=rec)
    try:
        assert m.legacy_root is None
        with m.db:
            m.db.execute(
                "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                ("chzzk", "901", "1080p", "old", "only_legacy.mp4", "2026-12-20T00:00:00+00:00"),
            )
        assert m.video_states(["901"]) == {"901": "missing"}
        _make_legacy_job(m, "a" * 32, "https://chzzk.naver.com/video/901", "only_legacy.mp4", str(new_dl))
        with pytest.raises(ReplayError):
            m.resolve_file("admin", "a" * 32)
        # download_base 안을 가리키는 심볼릭 링크 _download_root도 404로 거부한다
        _make_legacy_job(m, "b" * 32, "https://chzzk.naver.com/video/902", "sym.mp4", str(sym_dir))
        with pytest.raises(ReplayError):
            m.resolve_file("admin", "b" * 32)
        # 정상 실제 폴더는 찾는다
        _make_legacy_job(m, "c" * 32, "https://chzzk.naver.com/video/903", "sym.mp4", str(real_sub))
        assert m.resolve_file("admin", "c" * 32).read_bytes() == b"SYMLINK-TARGET"
    finally:
        m.db.close()
        store.close()


def _child_plat_symlink(tmp_path: Path, pid: str, target_kind: str) -> None:
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from live_recorder.core import extensions, link, logs, secretstore
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope, state_link
    from live_recorder.platforms import registry
    from live_recorder.web import create_app

    scope.initialize(pid)
    other = "youtube" if pid != "youtube" else "cime"
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    for p in (data, rec / other, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    target = rec / other if target_kind == "other" else rec
    (rec / pid).symlink_to(target)

    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    secretstore.create_account(cfg.account_path, "admin", "test-pass-12345")
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)

    # resolve_output_dir와 output_root 모두 거부해야 한다
    for value in (pid, f"{pid}/sub", f"{other}/sub", "."):
        with pytest.raises(st.ValidationError):
            st.resolve_output_dir(rec, value)
    with pytest.raises(st.ValidationError):
        st.output_root(rec)

    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_extra({extensions.ENABLED_KEY: ["downloads"]})
    store.set_settings({"fm_enabled": True})
    cid = "sym-ch-1111111111111111111111111" if pid == "chzzk" else "1234567"
    with store.tx() as db:
        db.execute(
            "INSERT INTO channels (platform, channel_id, name, output_dir, quality, extension, auto_record, created_at, video_codec)"
            " VALUES (?, ?, ?, ?, 'best', '.mp4', 0, '2026-12-20T00:00:00+00:00', 'h264')",
            (pid, cid, "링크채널", str(target / "old.mp4")),
        )
        db.execute(
            "INSERT INTO sessions (platform, channel_id, started_at, ended_at, output_path, finalize_status)"
            " VALUES (?, ?, '2026-12-20T00:00:00+00:00', '2026-12-20T01:00:00+00:00', ?, 'done')",
            (pid, cid, str(target / "old.mp4")),
        )
    # handle_file_change는 링크 대상 폴더의 변경을 무시한다
    assert store.handle_file_change("delete", str(target / "old.mp4")) == {"sessions": 0, "merges": 0}
    store.close()

    # 다운로드 서비스도 링크 대상에 열지 않는다
    def get_settings():
        return SimpleNamespace(replay_dir=f"{pid}/downloads", replay_legacy_dir="", replay_min_free_bytes=0,
                               finalize_low_priority=True, replay_preallocate=False)

    svc = ReplayService(cfg, get_settings)
    with pytest.raises(st.ValidationError):
        svc._open(get_settings())

    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/login", json={"username": "admin", "password": "test-pass-12345"}).status_code == 200
        roots = client.get("/api/files/roots").json()["roots"]
        assert "platform" not in {r["source"] for r in roots}, roots
        sc = state_link.StateClient(
            state_link.LinkConfig(
                scheme="http", host="127.0.0.1", port=9,
                secret=link.Secret(b"x" * 32), interval=5.0,
            ),
            client.app.state.engine,
            registry.find(pid),
            client.app.state.extensions,
        )
        rep = sc.report()
        assert str(rec / pid) not in rep["roots"], rep["roots"]
    logs.setup(None, console=False)


def _setup_oob_fixture(tmp_path: Path, pid: str):
    from live_recorder.core import logs
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig

    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    old_dir = rec / "old" / "ch_old"
    frag_bundle = old_dir / "fragment" / "bundle_done"
    frag_unrec = old_dir / "fragment" / "bundle_unrec"
    for p in (data, rec / pid, frag_bundle, frag_unrec, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_settings({"merge_auto": True, "merge_fragment_auto_delete": True, "merge_fragment_delete_days": 1})
    cid = "oob-ch-1111111111111111111111111" if pid == "chzzk" else "7654321"
    with store.tx() as db:
        db.execute(
            "INSERT INTO channels (platform, channel_id, name, output_dir, quality, extension, auto_record, created_at, video_codec)"
            " VALUES (?, ?, ?, ?, 'best', '.mp4', 0, '2026-12-01T00:00:00+00:00', 'h264')",
            (pid, cid, "옛상한밖", str(old_dir)),
        )
    # 1) 0바이트 .part 열린 세션
    open_part = old_dir / "open_zero.mp4.part"
    open_part.write_bytes(b"")
    s_open = store.create_session(
        platform=pid, channel_id=cid, live_id="L_OPEN", title="열림",
        part_path=str(open_part), final_path=str(old_dir / "open_zero.mp4"),
    )
    # 2) 마무리 대기 세션 (.part 있음)
    pend_part = old_dir / "pend.mp4.part"
    pend_part.write_bytes(b"pending-part-bytes")
    s_pend = store.create_session(
        platform=pid, channel_id=cid, live_id="L_PEND", title="대기",
        ended_at="2026-12-20T01:00:00+00:00", part_path=str(pend_part), final_path=str(old_dir / "pend.mp4"),
        finalize_status="pending", bytes=len(b"pending-part-bytes"),
    )
    # 3) 재시도 대상 세션 (마무리 실패, .raw.mp4)
    raw_file = old_dir / "fail.raw.mp4"
    raw_file.write_bytes(b"raw-bytes")
    s_retry = store.create_session(
        platform=pid, channel_id=cid, live_id="L_RETRY", title="실패",
        ended_at="2026-12-20T02:00:00+00:00", final_path=str(old_dir / "fail.mp4"),
        output_path=str(raw_file), finalize_status="failed", finalize_retries=0, bytes=len(b"raw-bytes"),
    )
    # 4~5) 합치기 queued 대상 완료 세션 2개
    m1_p1 = old_dir / "m1_1.mp4"
    m1_p2 = old_dir / "m1_2.mp4"
    m1_p1.write_bytes(b"mp4-part-1")
    m1_p2.write_bytes(b"mp4-part-2")
    s_m1 = store.create_session(
        platform=pid, channel_id=cid, live_id="L_M", title="합1",
        started_at="2026-12-10T00:00:00+00:00", ended_at="2026-12-10T01:00:00+00:00",
        final_path=str(m1_p1), output_path=str(m1_p1), finalize_status="done", bytes=len(b"mp4-part-1"),
    )
    s_m2 = store.create_session(
        platform=pid, channel_id=cid, live_id="L_M", title="합2",
        started_at="2026-12-10T01:00:05+00:00", ended_at="2026-12-10T02:00:00+00:00",
        final_path=str(m1_p2), output_path=str(m1_p2), finalize_status="done", bytes=len(b"mp4-part-2"),
    )
    m_queued = store.create_merge(
        platform=pid, channel_id=cid, live_id="L_M", session_ids=[s_m1, s_m2],
        output_path=str(m1_p1), fragment_dir=str(old_dir / "fragment" / "bundle_q"), status="queued",
    )
    # 6) done 합치기와 낡은 fragment/<묶음>
    done_out = old_dir / "done_merged.mp4"
    done_out.write_bytes(b"merged-done-data")
    (frag_bundle / "f1.mp4").write_bytes(b"frag-data-1")
    (frag_unrec / "u1.mp4").write_bytes(b"unrec-frag-1")
    m_done = store.create_merge(
        platform=pid, channel_id=cid, live_id="L_DONE", session_ids=[],
        output_path=str(done_out), fragment_dir=str(frag_bundle), status="done",
    )
    store.update_merge(
        m_done, ended_at="2026-12-01T00:00:00+00:00",
        verify_result=json.dumps({"passed": True}),
    )
    return cfg, store, old_dir, cid, {
        "open": s_open, "pend": s_pend, "retry": s_retry, "m1": s_m1, "m2": s_m2,
        "m_queued": m_queued, "m_done": m_done,
    }


def _db_snapshot(store) -> tuple[list[tuple], list[tuple]]:
    sess = [
        (r["id"], r["ended_at"], r["part_path"], r["final_path"], r["output_path"],
         r["finalize_status"], r["finalize_retries"], r["file_missing_at"], r["deleted_in_app_at"])
        for r in store._all("SELECT * FROM sessions ORDER BY id")
    ]
    merges = [
        (r["id"], r["status"], r["output_path"], r["fragment_dir"], r["fragments_deleted_at"], r["file_missing_at"])
        for r in store._all("SELECT * FROM merges ORDER BY id")
    ]
    return sess, merges


def _child_oob_media(tmp_path: Path, pid: str) -> None:
    import argparse
    from datetime import datetime, timezone

    from live_recorder import cli
    from live_recorder.core import logs
    from live_recorder.instance import scope
    from live_recorder.recording.engine import Engine, Timings
    from live_recorder.recording.maintenance import MaintenanceRunner
    from live_recorder.recording.merge import MergeError

    scope.initialize(pid)
    cfg, store, old_dir, cid, ids = _setup_oob_fixture(tmp_path, pid)
    before_files = dir_snapshot(old_dir)
    before_db = _db_snapshot(store)
    store.close()

    eng = Engine(cfg, Timings(idle_poll=0.1, control_poll=0.1, maintenance_interval=60.0))

    async def run():
        await eng.start()
        try:
            await eng.wait_finalizers()
            assert eng.merger._pick_next_ready() is None
            eng.merger._maybe_auto_enqueue(now=datetime(2026, 12, 25, tzinfo=timezone.utc))
            with pytest.raises(MergeError, match="플랫폼의 폴더"):  # 다른 까닭(겹친 요청 등)의 거부와 가른다
                eng.merger.enqueue(pid, cid, "L_M", session_ids=[ids["m1"], ids["m2"]])
            ref = await eng.refinalize(ids["retry"])
            assert f"{pid}/" in ref, ref
            with pytest.raises(MergeError):
                eng.merger.delete_fragments(scope="merged", ids=[ids["m_done"]])
            deleted, _ = eng.merger.delete_fragments(scope="all", delete_all=True)
            assert deleted == 0
            assert eng.merger.run_auto_delete_fragments(now=datetime(2026, 12, 25, tzinfo=timezone.utc)) == 0
            mr = MaintenanceRunner(cfg, eng.store).check_missing_records()
            assert mr == {"marked_missing": 0, "marked_reappeared": 0}, mr
        finally:
            await eng.stop()

    asyncio.run(run())

    # CLI refinalize도 거부하고 파일·DB를 바꾸지 않는다
    args = argparse.Namespace(session_id=ids["retry"])
    assert cli.cmd_refinalize(cfg, args) == 1

    # 파일 스냅샷과 DB 상태·경로가 모두 그대로다
    from live_recorder.core import store as st
    chk = st.Store(cfg.db_path, cfg.record_root, cfg.telegram_path)
    try:
        assert _db_snapshot(chk) == before_db
    finally:
        chk.close()
    assert dir_snapshot(old_dir) == before_files
    log_text = (cfg.instance_log_dir / cfg.log_filename).read_text(encoding="utf-8")
    assert "output_dir_outside" in log_text
    logs.setup(None, console=False)


def _child_oob_media_all(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from live_recorder.core import logs
    from live_recorder.instance import scope
    from live_recorder.recording.engine import Engine, Timings

    scope.initialize(None)
    cfg, store, old_dir, _cid, ids = _setup_oob_fixture(tmp_path, "chzzk")
    open_part = old_dir / "open_zero.mp4.part"
    frag_bundle = old_dir / "fragment" / "bundle_done"
    store.close()

    eng = Engine(cfg, Timings(idle_poll=0.1, control_poll=0.1, maintenance_interval=60.0))

    async def run():
        await eng.start()
        try:
            await eng.wait_finalizers()
            # all 역할은 0바이트 열린 세션 .part를 정리한다
            assert not open_part.exists()
            s_open = eng.store.get_session(ids["open"])
            assert s_open["finalize_status"] == "skipped"
            # all 역할은 낡은 done 합치기의 fragment 묶음을 자동 삭제한다(기동 직후 루프가 먼저 지웠을 수도 있다)
            if frag_bundle.exists():
                deleted = eng.merger.run_auto_delete_fragments(now=datetime(2026, 12, 25, tzinfo=timezone.utc))
                assert deleted == 1
            assert not frag_bundle.exists()
            assert eng.store.get_merge(ids["m_done"])["fragments_deleted_at"] is not None
        finally:
            await eng.stop()

    asyncio.run(run())
    logs.setup(None, console=False)


def _child_same_name(tmp_path: Path, pid: str) -> None:
    from types import SimpleNamespace

    from live_recorder.core import extensions
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.manager import ReplayError, ReplayManager
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope

    scope.initialize(pid)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    own_dir = rec / pid
    new_dl = own_dir / "downloads"
    old_sub = own_dir / "old_sub"
    legacy_dl = rec / "replay"
    for p in (data, new_dl, old_sub, legacy_dl, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    (legacy_dl / "same.mp4").write_bytes(b"FROM-LEGACY")
    (legacy_dl / "only_legacy.mp4").write_bytes(b"LEGACY-ONLY")
    (new_dl / "present_both.mp4").write_bytes(b"FROM-NEW")
    (legacy_dl / "present_both.mp4").write_bytes(b"FROM-LEGACY-BOTH")
    sym_dir = own_dir / "sym_dl"
    sym_dir.symlink_to(new_dl)

    _chmod_tree(legacy_dl, 0o500, 0o400)
    try:
        before = dir_snapshot(legacy_dl)
        cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
        cfg.instance_dir.mkdir(parents=True, exist_ok=True)
        store = st.Store(cfg.db_path, rec, cfg.telegram_path)
        store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): "replay"})

        def get_settings():
            vals = {k: extensions.get_setting(store, "downloads", k) for k in extensions.find("downloads").settings}
            return SimpleNamespace(**vals, finalize_low_priority=True)

        svc = ReplayService(cfg, get_settings)
        m = svc._open(get_settings())
        try:
            url1, _ = _sample_video_url(pid, "201")
            url2, _ = _sample_video_url(pid, "202")
            url3, _ = _sample_video_url(pid, "203")
            url4, _ = _sample_video_url(pid, "204")
            url5, _ = _sample_video_url(pid, "205")
            _make_legacy_job(m, "a" * 32, url1, "same.mp4", str(new_dl))
            _make_legacy_job(m, "b" * 32, url2, "same.mp4", str(old_sub))
            _make_legacy_job(m, "c" * 32, url3, "same.mp4", str(sym_dir))
            _make_legacy_job(m, "d" * 32, url4, "only_legacy.mp4", str(legacy_dl))
            _make_legacy_job(m, "e" * 32, url5, "present_both.mp4", str(new_dl))

            # (가) 새 폴더 범위 안 작업은 파일이 지워졌어도 옛 폴더로 넘어가지 않는다
            with pytest.raises(ReplayError):
                m.resolve_file("admin", "a" * 32)
            with pytest.raises(ReplayError):
                m.resolve_file("admin", "b" * 32)
            # 심볼릭 링크 _download_root도 옛 폴더로 넘어가지 않는다
            with pytest.raises(ReplayError):
                m.resolve_file("admin", "c" * 32)
            # 옛 폴더 작업은 옛 파일을 그대로 찾고, 새 폴더에 있는 새 작업은 새 파일을 찾는다
            assert m.resolve_file("admin", "d" * 32).read_bytes() == b"LEGACY-ONLY"
            assert m.resolve_file("admin", "e" * 32).read_bytes() == b"FROM-NEW"

            # (나) 새 파일 저장 시 옛 폴더에 이미 있는 이름도 피한다
            src1 = m.work_root / "pub1.mp4"
            src1.write_bytes(b"NEW-PUB-1")
            pub1 = m._publish("1" * 32, src1, "same.mp4")
            assert pub1.parent == new_dl and pub1.name == "same (1).mp4", pub1
            assert dir_snapshot(legacy_dl) == before
        finally:
            m.store.close()

        # 없는 옛 폴더·읽을 수 없는 옛 폴더는 조용히 건너뛴다
        m_miss = ReplayManager(data / "miss", new_dl, 0, download_base=own_dir, legacy_root=rec / "nope", legacy_base=rec)
        try:
            src2 = m_miss.work_root / "pub2.mp4"
            src2.write_bytes(b"NEW-PUB-2")
            pub2 = m_miss._publish("2" * 32, src2, "fresh.mp4")
            assert pub2.name == "fresh.mp4"
        finally:
            m_miss.store.close()

        if os.geteuid() != 0:
            unreadable = rec / "unreadable"
            unreadable.mkdir()
            (unreadable / "blocked.mp4").write_bytes(b"NO-READ")
            os.chmod(unreadable, 0o000)
            try:
                m_unr = ReplayManager(data / "unr", new_dl, 0, download_base=own_dir, legacy_root=unreadable, legacy_base=rec)
                try:
                    src3 = m_unr.work_root / "pub3.mp4"
                    src3.write_bytes(b"NEW-PUB-3")
                    pub3 = m_unr._publish("3" * 32, src3, "blocked.mp4")
                    assert pub3.name == "blocked.mp4"
                finally:
                    m_unr.store.close()
            finally:
                os.chmod(unreadable, 0o755)
        store.close()
    finally:
        _chmod_tree(legacy_dl, 0o755, 0o644)


def _child_legacy_overlap(tmp_path: Path, pid: str) -> None:
    from types import SimpleNamespace

    from live_recorder.core import extensions
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.manager import ReplayError, ReplayManager
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope

    scope.initialize(pid)
    other = "youtube" if pid != "youtube" else "cime"
    rec = tmp_path / "rec"
    data = rec / "data"
    log_dir = rec / "logs"
    own_dir = rec / pid
    new_dl = own_dir / "downloads"
    other_dir = rec / other
    hub_dir = data / "hub"
    for p in (new_dl, other_dir / "downloads", hub_dir, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    (other_dir / "secret.mp4").write_bytes(b"OTHER-SECRET")
    (other_dir / "only_bad.mp4").write_bytes(b"ONLY-OTHER")
    (data / "only_bad.mp4").write_bytes(b"ONLY-DATA")
    (hub_dir / "only_bad.mp4").write_bytes(b"ONLY-HUB")
    (log_dir / "only_bad.mp4").write_bytes(b"ONLY-LOG")
    (data / "secret_data.mp4").write_bytes(b"DATA-SECRET")
    (hub_dir / "secret_hub.mp4").write_bytes(b"HUB-SECRET")
    (log_dir / "secret_log.mp4").write_bytes(b"LOG-SECRET")
    (rec / "root_legacy.mp4").write_bytes(b"ROOT-LEGACY")

    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    st.reserve_dirs(cfg.data_dir, cfg.log_dir)
    st.reserve_tree(cfg.data_dir / "hub")
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)

    def get_settings():
        vals = {k: extensions.get_setting(store, "downloads", k) for k in extensions.find("downloads").settings}
        return SimpleNamespace(**vals, finalize_low_priority=True)

    # 1. 옛 폴더가 녹화 루트 자체(.)일 때: 다른 플랫폼·자료·로그·hub 아래로 내려가지 않는다
    store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): "."})
    svc = ReplayService(cfg, get_settings)
    assert svc.legacy_root_for(get_settings()) == rec.resolve()
    m = svc._open(get_settings())
    try:
        url1, key1 = _sample_video_url(pid, "301")
        url2, _ = _sample_video_url(pid, "302")
        url3, _ = _sample_video_url(pid, "303")
        url4, _ = _sample_video_url(pid, "304")
        url5, _ = _sample_video_url(pid, "305")
        _make_legacy_job(m, "a" * 32, url1, "root_legacy.mp4", str(rec))
        _make_legacy_job(m, "b" * 32, url2, "secret.mp4", str(other_dir))
        _make_legacy_job(m, "c" * 32, url3, "secret_data.mp4", str(data))
        _make_legacy_job(m, "d" * 32, url4, "secret_hub.mp4", str(hub_dir))
        _make_legacy_job(m, "e" * 32, url5, "secret_log.mp4", str(log_dir))

        assert m.resolve_file("admin", "a" * 32).read_bytes() == b"ROOT-LEGACY"
        for bad_id in ("b" * 32, "c" * 32, "d" * 32, "e" * 32):
            with pytest.raises(ReplayError):
                m.resolve_file("admin", bad_id)

        with m.db:
            m.db.execute(
                "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                (pid, key1, "1080p", "root", "root_legacy.mp4", "2026-12-20T00:00:00+00:00"),
            )
        assert m.video_states([key1]) == {key1: "downloaded"}

        src1 = m.work_root / "p1.mp4"
        src1.write_bytes(b"PUB-1")
        assert m._publish("1" * 32, src1, "root_legacy.mp4").name == "root_legacy (1).mp4"
        # 다른 플랫폼 폴더 안의 secret.mp4는 보지 않으므로 피하지 않는다
        src2 = m.work_root / "p2.mp4"
        src2.write_bytes(b"PUB-2")
        assert m._publish("2" * 32, src2, "secret.mp4").name == "secret.mp4"
    finally:
        m.store.close()

    # 2. 옛 폴더 자체가 다른 플랫폼·자료·hub·로그 폴더 안이면 옛 폴더를 쓰지 않는다
    for idx, bad_rel in enumerate((other, f"{other}/downloads", "data", "data/hub", "logs")):
        store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): bad_rel})
        assert svc.legacy_root_for(get_settings()) is None, bad_rel
        m_bad = svc._open(get_settings())
        try:
            assert m_bad.legacy_root is None, bad_rel
            key_bad = f"bad{idx}"
            with m_bad.db:
                m_bad.db.execute(
                    "INSERT INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)",
                    (pid, key_bad, "1080p", "bad", "only_bad.mp4", "2026-12-20T00:00:00+00:00"),
                )
            assert m_bad.video_states([key_bad]) == {key_bad: "missing"}
            _make_legacy_job(m_bad, "f" * 32, url2, "only_bad.mp4", str(other_dir))
            with pytest.raises(ReplayError):
                m_bad.resolve_file("admin", "f" * 32)
        finally:
            m_bad.store.close()

    # 직접 ReplayManager에 제외 목록을 넘겨도 같은 규칙이 적용된다
    m_direct = ReplayManager(
        data / "direct", new_dl, 0, download_base=own_dir,
        legacy_root=other_dir, legacy_base=rec, legacy_excluded=svc.legacy_excluded_for(),
    )
    try:
        assert m_direct.legacy_root is None
    finally:
        m_direct.store.close()
    store.close()


def _child_legacy_own_dotdir(tmp_path: Path, pid: str) -> None:
    from types import SimpleNamespace

    from live_recorder.core import extensions, logs
    from live_recorder.core import store as st
    from live_recorder.core.config import AppConfig
    from live_recorder.downloads.service import ReplayService
    from live_recorder.instance import scope
    from live_recorder.recording.maintenance import MaintenanceRunner

    scope.initialize(pid)
    data, rec, log_dir = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    own_dir = rec / pid
    old_replay = own_dir / "old-replay"
    unknown_dot = old_replay / ".unknown-in-legacy"
    for p in (data, own_dir / "downloads", unknown_dot, log_dir):
        p.mkdir(parents=True, exist_ok=True)
    (old_replay / "old.mp4").write_bytes(b"OWN-LEGACY")
    (unknown_dot / "x.txt").write_bytes(b"1")

    cfg = AppConfig(data_dir=data, record_root=rec, log_dir_override=log_dir)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    logs.setup(cfg.instance_log_dir, console=False, filename=cfg.log_filename, platform=pid)
    store = st.Store(cfg.db_path, rec, cfg.telegram_path)
    store.set_extra({extensions.setting_key("downloads", "replay_legacy_dir"): f"{pid}/old-replay"})

    def get_settings():
        vals = {k: extensions.get_setting(store, "downloads", k) for k in extensions.find("downloads").settings}
        return SimpleNamespace(**vals, finalize_low_priority=True)

    svc = ReplayService(cfg, get_settings)
    assert svc.legacy_root_for(get_settings()) == old_replay.resolve()
    m = svc._open(get_settings())
    try:
        url1, _ = _sample_video_url(pid, "401")
        _make_legacy_job(m, "a" * 32, url1, "old.mp4", str(old_replay))
        assert m.resolve_file("admin", "a" * 32).read_bytes() == b"OWN-LEGACY"
    finally:
        m.store.close()

    runner = MaintenanceRunner(cfg, store, ext_dot_dirs=lambda: (".work",), quarantine_max_age=7 * 86400.0)
    res = runner.run_once()
    assert res["quarantined"] == 1, res
    assert not unknown_dot.exists()
    assert (own_dir / ".recorder-quarantine").is_dir()
    store.close()
    logs.setup(None, console=False)


def _child_cli_reserved(tmp_path: Path, role_pid: str) -> None:
    rec = tmp_path / "rec"
    if role_pid == "all":
        data = rec / "data"
        log_dir = rec / "logs"
        hub_dir = data / "hub"
        cid = _sample_channel_id("chzzk")
        env = child_env(LIVE_RECORDER_ROLE="all")
        bad_dirs = (str(data / "sub"), str(hub_dir), str(hub_dir / "sub"), str(log_dir), str(log_dir / "sub"))
        good_dir = "chzzk/ok"
    else:
        data = rec / role_pid / "data"
        log_dir = rec / role_pid / "logs"
        hub_dir = data / "hub"
        cid = _sample_channel_id(role_pid)
        env = child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM=role_pid)
        bad_dirs = (
            f"{role_pid}/data/sub",
            f"{role_pid}/data/hub",
            f"{role_pid}/data/hub/sub",
            f"{role_pid}/logs",
            f"{role_pid}/logs/sub",
        )
        good_dir = f"{role_pid}/ok"
    for p in (hub_dir, log_dir, rec / good_dir):
        p.mkdir(parents=True, exist_ok=True)

    base = [sys.executable, "-m", "live_recorder", "--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(log_dir)]
    for bad in bad_dirs:
        proc = subprocess.run(
            [*base, "channel", "add", cid, "--name", "차단채널", "--dir", bad],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 1, (role_pid, bad, proc.returncode, proc.stdout, proc.stderr)
        assert "자료 폴더나 로그 폴더" in proc.stderr, (role_pid, bad, proc.stderr)

    # 정상 폴더 추가 뒤 set으로 예약 폴더 변경도 거부
    ok_proc = subprocess.run(
        [*base, "channel", "add", cid, "--name", "정상채널", "--dir", good_dir],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    for bad in bad_dirs:
        set_proc = subprocess.run(
            [*base, "channel", "set", cid, "--dir", bad],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        assert set_proc.returncode == 1, (role_pid, bad, set_proc.returncode, set_proc.stdout, set_proc.stderr)
        assert "자료 폴더나 로그 폴더" in set_proc.stderr, (role_pid, bad, set_proc.stderr)


if __name__ == "__main__":
    mode, base, *rest = sys.argv[1:]
    target = Path(base)
    if mode == "bounds":
        _child_bounds(target, rest[0])
    elif mode == "legacy":
        _child_legacy(target, rest[0])
    elif mode == "dotdir":
        _child_dotdir(target, rest[0])
    elif mode == "all":
        _child_all(target)
    elif mode == "ext_settings":
        _child_ext_settings(target, rest[0])
    elif mode == "all_legacy_symlink":
        _child_all_legacy_symlink(target)
    elif mode == "plat_symlink":
        _child_plat_symlink(target, rest[0], rest[1])
    elif mode == "oob_media":
        _child_oob_media(target, rest[0])
    elif mode == "oob_media_all":
        _child_oob_media_all(target)
    elif mode == "same_name":
        _child_same_name(target, rest[0])
    elif mode == "legacy_overlap":
        _child_legacy_overlap(target, rest[0])
    elif mode == "legacy_own_dotdir":
        _child_legacy_own_dotdir(target, rest[0])
    elif mode == "cli_reserved":
        _child_cli_reserved(target, rest[0])
    else:
        raise SystemExit(f"unknown mode: {mode}")
