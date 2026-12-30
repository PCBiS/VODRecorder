"""점 폴더 보존 목록 한 벌과 플랫폼 쪽 정리.

역할 없는 실행, `serve`만 도는 플랫폼, 허브에 물린 플랫폼이 같은 고정 보존 목록을 쓰는지와 물린 플랫폼이 격리의
켜고 끄기를 상태 답에서 받는지를 본다. 허브 쪽 정리는 test_hub_dotdirs.py가 본다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from live_recorder import files
from live_recorder.core import store as st
from live_recorder.core.config import AppConfig
from live_recorder.downloads import manager as downloads
from live_recorder.instance import file_change, hub_settings, scope, state_link
from live_recorder.recording.engine import Engine
from live_recorder.recording.maintenance import CORE_DOT_DIRS, MaintenanceRunner
from reencode_worker import protocol as reencode

FIXED = {".trash", ".recorder-quarantine", ".recorder-trash-pending", ".work", ".reencode-staging", ".reencode-inbox"}
OLD = 30 * 86400.0


def make(tmp_path: Path):
    """프로세스 범위(`as_platform`)를 정한 뒤에 부른다. 설정 객체가 그 범위를 읽는다."""
    data, root = tmp_path / "data", tmp_path / "rec"
    data.mkdir()
    root.mkdir()
    cfg = AppConfig(data_dir=data, record_root=root)
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    return cfg, root


def plain_engine(cfg: AppConfig) -> Engine:
    """웹을 붙이지 않은 엔진. `serve`가 띄우는 것과 같은 연결이다(확장 목록을 따로 받지 않는다)."""
    engine = Engine(cfg)
    engine.store = st.Store(cfg.db_path, cfg.record_root, None)
    return engine


def dot(folder: Path, name: str) -> Path:
    target = folder / name
    target.mkdir(parents=True)
    (target / "kept.bin").write_bytes(b"12345")
    return target


def quarantined(folder: Path) -> list[str]:
    q = folder / ".recorder-quarantine"
    return sorted(p.name.split("-", 2)[2] for p in q.iterdir() if not p.name.endswith(".json")) if q.is_dir() else []


@pytest.fixture
def as_platform(monkeypatch):
    def setup(platform: str | None, attached: bool = False):
        monkeypatch.setattr(scope, "_scope", scope.Scope(platform, attached=attached) if platform else None)

    return setup


def test_the_fixed_keep_list_is_one_tuple_matching_the_names_the_code_creates():
    assert set(CORE_DOT_DIRS) == FIXED and len(CORE_DOT_DIRS) == len(FIXED)
    # 이름을 만드는 쪽의 상수와 어긋나면 그 폴더가 격리된다
    assert {files.TRASH_DIR, files.QUARANTINE_DIR, files.PENDING_DIR, downloads.WORK_DIR, reencode.STAGING_NAME,
            file_change.INBOX} == FIXED


@pytest.mark.parametrize("platform", [None, "chzzk"])
def test_serve_and_the_roleless_run_keep_exactly_the_fixed_list(tmp_path, as_platform, platform):
    as_platform(platform)
    cfg, _ = make(tmp_path)
    engine = plain_engine(cfg)
    try:
        engine.run_maintenance_once()
        assert engine._maintenance is not None
        assert set(engine._maintenance.allowlist()) == FIXED
    finally:
        engine.store.close()


def test_a_platform_running_only_serve_leaves_its_reencode_inbox_alone(tmp_path, as_platform):
    as_platform("chzzk")
    cfg, root = make(tmp_path)
    own = root / "chzzk"
    kept = [dot(own, name) for name in sorted(FIXED - {".recorder-quarantine"})]
    dot(own, ".unknown")
    engine = plain_engine(cfg)
    try:
        result = engine.run_maintenance_once()
    finally:
        engine.store.close()
    assert result["quarantined"] == 1 and quarantined(own) == [".unknown"]
    assert all((folder / "kept.bin").read_bytes() == b"12345" for folder in kept)


def test_the_roleless_run_still_scans_the_whole_root_and_purges_as_before(tmp_path, as_platform):
    as_platform(None)
    cfg, root = make(tmp_path)
    engine = plain_engine(cfg)
    try:
        engine.store.add_channel("a" * 32, "시험", output_dir="ch1")
        deep = dot(root / "ch1" / "2026", ".thumbs")
        top = dot(root, ".stray")
        link = root / ".link"
        link.symlink_to(root / "ch1")
        kept = [dot(root, name) for name in (".work", ".reencode-staging", ".trash")]
        (root / ".dotfile").write_bytes(b"x")
        result = engine.run_maintenance_once()
        assert result["quarantined"] == 3 and quarantined(root) == [".link", ".stray", ".thumbs"]
        assert not deep.exists() and not top.exists() and not os.path.lexists(link)
        assert all(folder.is_dir() for folder in kept) and (root / ".dotfile").exists() and (root / "ch1").is_dir()
        meta = json.loads(next((root / ".recorder-quarantine").glob("*-.stray.json")).read_text(encoding="utf-8"))
        assert meta["original_path"] == str(top) and meta["kind"] == "dir" and meta["size"] == 5

        # 기한이 지나면 지우고, 설정을 끄면 격리도 기한 삭제도 하지 않는다
        runner = MaintenanceRunner(cfg, engine.store, ext_dot_dirs=engine.ext_dot_dirs,
                                   clock=lambda: os.path.getmtime(root) + OLD)
        engine.store.set_settings({"dotdir_quarantine_enabled": False})
        dot(root, ".later")
        assert runner.run_once()["purged"] == 0 and len(quarantined(root)) == 3 and (root / ".later").is_dir()
        engine.store.set_settings({"dotdir_quarantine_enabled": True})
        assert runner.run_once()["purged"] == 3
        assert quarantined(root) == [".later"]
    finally:
        engine.store.close()


def status(**over) -> state_link.HubStatus:
    values = dict(features=("state",), others_recording="no", held_paths=None, disk_ok=True, disk_free_bytes=None)
    values.update(over)
    return state_link.HubStatus(**values)


class FakeClient:
    status: state_link.HubStatus | None = None


def test_an_attached_platform_takes_the_switch_from_the_state_reply_and_stays_in_its_folder(tmp_path, as_platform):
    as_platform("chzzk", attached=True)
    cfg, root = make(tmp_path)
    own, other = root / "chzzk", root / "cime"
    engine = plain_engine(cfg)
    client = FakeClient()
    try:
        # 자기 DB에 켜 두었어도 허브의 답이 없으면 쉬고, 답의 값이 꺼짐이어도 쉰다
        engine.store.set_settings({"dotdir_quarantine_enabled": True})
        hub_settings.attach_store_overlay(engine, client)  # type: ignore[arg-type]
        mine, top, theirs = dot(own, ".mine"), dot(root, ".top"), dot(other, ".theirs")
        inbox = dot(own, ".reencode-inbox")
        for answer in (None, status(), status(dotdir_quarantine_enabled=False)):
            client.status = answer
            assert engine.run_maintenance_once()["quarantined"] == 0 and mine.is_dir()
        client.status = status(dotdir_quarantine_enabled=True)
        assert engine.run_maintenance_once()["quarantined"] == 1
        assert quarantined(own) == [".mine"] and quarantined(root) == [] and quarantined(other) == []
        assert top.is_dir() and theirs.is_dir() and inbox.is_dir()
        # 허브가 끄면 자기 격리 폴더의 기한 삭제도 멈춘다
        runner = MaintenanceRunner(cfg, engine.store, ext_dot_dirs=engine.ext_dot_dirs,
                                   clock=lambda: os.path.getmtime(root) + OLD)
        client.status = status(dotdir_quarantine_enabled=False)
        assert runner.run_once()["purged"] == 0 and quarantined(own) == [".mine"]
        client.status = status(dotdir_quarantine_enabled=True)
        assert runner.run_once()["purged"] == 1 and quarantined(own) == []
    finally:
        engine.store.close()
