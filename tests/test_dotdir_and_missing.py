"""점 폴더 격리와 파일 없는 기록 보정 시험."""

from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from live_recorder.core import logs
from live_recorder.core import store as st
from live_recorder.core.config import AppConfig
from live_recorder.core.events import EventBus
from live_recorder.core.extensions import Extension, ExtensionContext, ExtensionHost, known_dot_dirs
from live_recorder.ext.downloads.extension import EXTENSION as DOWNLOADS_EXT
from live_recorder.ext.reencode.extension import EXTENSION as REENCODE_EXT
from live_recorder.recording.engine import Engine, Timings
from live_recorder.recording.maintenance import (
    CORE_DOT_DIRS,
    MAX_SCAN_DEPTH,
    MaintenanceRunner,
    is_allowed_dotdir,
)
from live_recorder.web.access import KEY_OPERATE, KEY_VIEW

from conftest import CHANNEL, Harness, fast_timings
from test_settings_tabs import browser_site, open_page, until
from test_web import PASSWORD, USER, Web

import datetime as _dt

# 기록 화면은 최근 며칠만 보인다. 날짜를 고정하면 며칠 뒤 목록에서 빠져 시험이 깨진다. 어제(한국 시각)로 둔다
RECENT_DAY = (_dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))) - _dt.timedelta(days=1)).strftime("%Y-%m-%d")



def _make_base(tmp_path: Path):
    data = tmp_path / "data"
    root = tmp_path / "rec"
    data.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(data_dir=data, record_root=root)
    store = st.Store(cfg.db_path, root, cfg.telegram_path)
    return cfg, store, root


def _read_logs(cfg: AppConfig) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted(cfg.log_dir.glob("*.log*")))


# ---- Part A: 점 폴더 격리 ----

def test_allowlist_registration_and_wildcard(tmp_path):
    """코어·내장 확장·동적 확장 점 폴더 등록 및 접두(*) 일치 검사."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        assert ".trash" in CORE_DOT_DIRS
        assert ".recorder-quarantine" in CORE_DOT_DIRS
        assert ".work" in DOWNLOADS_EXT.dot_dirs
        assert ".reencode-staging" in REENCODE_EXT.dot_dirs

        known = known_dot_dirs()
        assert ".work" in known
        assert ".reencode-staging" in known

        class CustomExt(Extension):
            name = "custom_dot"
            dot_dirs = (".custom-static",)

            def internal_dot_dirs(self, ctx: ExtensionContext):
                return (".custom-pref-*",)

        ext = CustomExt()
        assert is_allowed_dotdir(".work", known)
        assert is_allowed_dotdir(".reencode-staging", known)
        assert is_allowed_dotdir(".custom-pref-123", ext.internal_dot_dirs(None))  # type: ignore[arg-type]
        assert not is_allowed_dotdir(".synology_eaDir", known)

        # ExtensionHost.allowed_dot_dirs도 등록된 확장의 dot_dirs를 모은다
        ctx = ExtensionContext(name="custom_dot", cfg=cfg, store=store, events=EventBus(),
                               data_dir=cfg.data_dir / "ext" / "custom_dot", log=logging.getLogger("test"))
        host = ExtensionHost(cfg=cfg, events=ctx.events, active=[DOWNLOADS_EXT, REENCODE_EXT, ext],
                             contexts={"custom_dot": ctx})
        allowed = host.allowed_dot_dirs()
        assert ".work" in allowed
        assert ".reencode-staging" in allowed
        assert ".custom-static" in allowed
        assert ".custom-pref-*" in allowed
    finally:
        logs.setup(None, console=False)


def test_quarantine_moves_unknown_dotdir_ignores_files_and_fm_roots(tmp_path):
    """모르는 점 폴더만 같은 루트 격리 폴더로 이동하고 사이드카 JSON을 남기며, 점 파일·허용 점 폴더·외부 fm_roots는 건드리지 않는다."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        store.add_channel(CHANNEL, "시험", output_dir="ch1")
        ch_dir = root / "ch1"
        ch_dir.mkdir(parents=True)

        # 격리 대상
        ea = ch_dir / "@eaDir_no"  # non-dot ignored
        ea.mkdir()
        unknown = ch_dir / ".synology_eaDir"
        (unknown / "nested").mkdir(parents=True)
        (unknown / "nested" / "thumb.jpg").write_bytes(b"12345")

        # 건드리지 말아야 할 항목
        dotfile = ch_dir / ".DS_Store"
        dotfile.write_bytes(b"ds")
        partfile = ch_dir / "video.ts.part"
        partfile.write_bytes(b"part")
        (ch_dir / ".trash").mkdir()
        (ch_dir / ".trash" / "old.ts").write_bytes(b"t")
        (ch_dir / ".work").mkdir()
        (ch_dir / ".reencode-staging").mkdir()

        # fm_roots에만 있는 record_root 밖 폴더는 검사 대상이 아니다
        outside_fm = tmp_path / "outside_fm"
        (outside_fm / ".outside_dot").mkdir(parents=True)
        store.set_settings({"fm_roots": [str(outside_fm)]})

        runner = MaintenanceRunner(cfg, store, ext_dot_dirs=lambda: (".work", ".reencode-staging"))
        res = runner.run_once()
        assert res["quarantined"] == 1
        assert not unknown.exists()
        assert ea.exists()
        assert dotfile.exists()
        assert partfile.exists()
        assert (ch_dir / ".trash" / "old.ts").exists()
        assert (ch_dir / ".work").exists()
        assert (ch_dir / ".reencode-staging").exists()
        assert (outside_fm / ".outside_dot").exists()

        q_dir = root / ".recorder-quarantine"
        assert q_dir.is_dir()
        moved_dirs = [p for p in q_dir.iterdir() if p.is_dir() and p.name.endswith("-.synology_eaDir")]
        assert len(moved_dirs) == 1
        assert (moved_dirs[0] / "nested" / "thumb.jpg").read_bytes() == b"12345"

        meta_file = q_dir / f"{moved_dirs[0].name}.json"
        assert meta_file.is_file()
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["name"] == ".synology_eaDir"
        assert meta["original_path"] == str(unknown)
        assert meta["size"] == 5
        assert meta["kind"] == "dir"
        assert "quarantined_at" in meta

        log_text = _read_logs(cfg)
        assert "dotdir_quarantined" in log_text
    finally:
        logs.setup(None, console=False)


def test_quarantine_depth_limit_symlinks_and_skip_descend_allowlisted(tmp_path):
    """최대 깊이 6 제한, symlink 미추적 및 점 symlink 자체 격리, 허용 점 폴더 하위 스킵을 검증한다."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        # 깊이 6 안쪽 점 폴더는 격리
        d6 = root / "d1" / "d2" / "d3" / "d4" / "d5" / ".depth6_bad"
        d6.mkdir(parents=True)
        # 깊이 7 점 폴더는 건드리지 않음 (MAX_SCAN_DEPTH=6)
        assert MAX_SCAN_DEPTH == 6
        d7_parent = root / "a1" / "a2" / "a3" / "a4" / "a5" / "a6"
        (d7_parent / ".too_deep").mkdir(parents=True)

        # 허용 점 폴더(.trash) 안의 점 폴더는 내려가지 않으므로 유지
        (root / ".trash" / "inner" / ".inside_trash").mkdir(parents=True)

        # 외부 폴더를 가리키는 점 symlink / 일반 symlink
        outside_target = tmp_path / "external_secret"
        (outside_target / ".keep_in_external").mkdir(parents=True)
        (outside_target / "important.txt").write_text("safe", encoding="utf-8")

        dot_link = root / ".link_out"
        dot_link.symlink_to(outside_target)
        plain_link = root / "alias_dir"
        plain_link.symlink_to(outside_target)

        runner = MaintenanceRunner(cfg, store)
        res = runner.run_once()
        assert res["quarantined"] == 2  # .depth6_bad, .link_out

        assert not d6.exists()
        assert (d7_parent / ".too_deep").is_dir()
        assert (root / ".trash" / "inner" / ".inside_trash").is_dir()

        # symlink 자체만 이동되었고 외부 대상은 안전
        assert not dot_link.exists() and not dot_link.is_symlink()
        assert plain_link.is_symlink()
        assert (outside_target / ".keep_in_external").is_dir()
        assert (outside_target / "important.txt").read_text(encoding="utf-8") == "safe"

        q_dir = root / ".recorder-quarantine"
        q_links = [p for p in q_dir.iterdir() if p.is_symlink()]
        assert len(q_links) == 1
        meta = json.loads((q_dir / f"{q_links[0].name}.json").read_text(encoding="utf-8"))
        assert meta["kind"] == "symlink"
    finally:
        logs.setup(None, console=False)


def test_quarantine_7day_purge_and_deduped_failure_no_cross_fs_copy(tmp_path, monkeypatch):
    """7일 지난 격리 항목·사이드카 삭제와 EXDEV 등 실패 시 복사 대체 금지·동일 실패 1회만 로깅."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        now = [1_700_000_000.0]
        runner = MaintenanceRunner(cfg, store, clock=lambda: now[0])

        bad = root / ".stale_dot"
        bad.mkdir()
        (bad / "f.bin").write_bytes(b"abc")
        res1 = runner.run_once()
        assert res1["quarantined"] == 1
        assert res1["purged"] == 0

        q_dir = root / ".recorder-quarantine"
        assert any(p.is_dir() for p in q_dir.iterdir())
        assert any(p.suffix == ".json" for p in q_dir.iterdir())

        # 6일 경과: 아직 유지
        now[0] += 6 * 86400
        assert runner.run_once()["purged"] == 0
        assert any(p.is_dir() for p in q_dir.iterdir())

        # 7일 + 1초 경과: 폴더와 사이드카 JSON 모두 삭제
        now[0] += 86401
        assert runner.run_once()["purged"] == 1
        assert list(q_dir.iterdir()) == []
        assert "dotdir_purged" in _read_logs(cfg)

        # rename이 EXDEV를 내면 복사-삭제로 대체하지 않고 그대로 남기며 동일 오류는 1회만 로깅
        failing = root / ".exdev_dir"
        failing.mkdir()
        (failing / "keep.txt").write_text("stay", encoding="utf-8")

        def fail_rename(src, dst):
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src), str(dst))

        monkeypatch.setattr(os, "rename", fail_rename)
        runner.run_once()
        runner.run_once()
        assert failing.exists() and (failing / "keep.txt").read_text(encoding="utf-8") == "stay"
        lines = [ln for ln in _read_logs(cfg).splitlines() if "dotdir_quarantine_failed" in ln]
        assert len(lines) == 1
    finally:
        logs.setup(None, console=False)


def test_busy_channel_skipped_and_setting_disabled(tmp_path):
    """녹화·마무리 중인 채널 폴더는 건너뛰되 record_root 상위는 스캔하고, 설정 끄면 전체 비활성화된다."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        store.add_channel(CHANNEL, "바쁜채널", output_dir="busy_ch")
        store.set_state(CHANNEL, "recording")
        store.create_session(channel_id=CHANNEL, live_id="L_BUSY", part_path=str(root / "busy_ch" / "open.part"))
        busy_dir = root / "busy_ch"
        (busy_dir / ".during_rec").mkdir(parents=True)
        (root / ".at_root").mkdir()

        engine = Engine(cfg, fast_timings())
        engine.store = store
        res = engine.run_maintenance_once()
        assert res["quarantined"] == 1
        assert (busy_dir / ".during_rec").is_dir()
        assert not (root / ".at_root").exists()

        # 설정 끄기
        store.set_settings({"dotdir_quarantine_enabled": False})
        (root / ".when_disabled").mkdir()
        res_off = engine.run_maintenance_once()
        assert res_off["quarantined"] == 0
        assert (root / ".when_disabled").is_dir()
    finally:
        logs.setup(None, console=False)


# ---- Part B: DB 호환·파일 없는 기록 보정 1~4 + API + WebUI ----

def test_v5_db_compat_migration_preserves_schema_version_5(tmp_path):
    """기존 v5 DB(새 컬럼 없음)를 열면 COMPAT_COLUMNS로 추가하고 user_version은 5로 유지해 롤백 호환성을 지킨다."""
    db_path = tmp_path / "old_v5.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 5;
        CREATE TABLE channels (
            platform TEXT NOT NULL DEFAULT 'chzzk',
            channel_id TEXT NOT NULL,
            name TEXT NOT NULL,
            output_dir TEXT NOT NULL,
            quality TEXT NOT NULL DEFAULT 'best',
            enabled INTEGER NOT NULL DEFAULT 1,
            filename_pattern TEXT,
            remux_enabled INTEGER,
            delete_original INTEGER,
            extra_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            PRIMARY KEY (platform, channel_id)
        );
        CREATE TABLE channel_state (
            platform TEXT NOT NULL DEFAULT 'chzzk',
            channel_id TEXT NOT NULL,
            state TEXT NOT NULL,
            live_id TEXT,
            live_title TEXT,
            session_id INTEGER,
            error TEXT,
            error_count INTEGER NOT NULL DEFAULT 0,
            error_flag INTEGER NOT NULL DEFAULT 0,
            skip_live_id TEXT,
            finalizing INTEGER NOT NULL DEFAULT 0,
            last_check_at TEXT,
            last_check TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (platform, channel_id)
        );
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'chzzk',
            channel_id TEXT NOT NULL,
            live_id TEXT NOT NULL,
            title TEXT,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            end_reason TEXT,
            end_detail TEXT,
            part_path TEXT,
            final_path TEXT,
            bytes INTEGER NOT NULL DEFAULT 0,
            duration_s REAL,
            segment_count INTEGER NOT NULL DEFAULT 0,
            resync_count INTEGER NOT NULL DEFAULT 0,
            finalize_status TEXT NOT NULL DEFAULT 'pending',
            finalize_detail TEXT,
            merged_into_id INTEGER,
            source_kind TEXT NOT NULL DEFAULT 'live',
            session_kind TEXT NOT NULL DEFAULT 'normal',
            remux_code INTEGER,
            extra_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE merges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'chzzk',
            channel_id TEXT NOT NULL,
            live_id TEXT NOT NULL,
            session_ids TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            mode TEXT,
            output_path TEXT,
            fragment_dir TEXT,
            moved_map TEXT,
            verify_status TEXT,
            verify_result TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            ended_at TEXT,
            keep_until TEXT,
            fragments_deleted_at TEXT
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE controls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'chzzk',
            channel_id TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            result TEXT,
            created_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE TABLE secrets_status (name TEXT PRIMARY KEY, present INTEGER NOT NULL, updated_at TEXT NOT NULL);
        """
    )
    conn.commit()
    conn.close()

    assert st.SCHEMA_VERSION == 5
    store = st.Store(db_path, tmp_path / "rec", tmp_path / "tg.json")
    try:
        ver = store._one("PRAGMA user_version")[0]
        assert ver == 5
        s_cols = {r["name"] for r in store._all("PRAGMA table_info(sessions)")}
        m_cols = {r["name"] for r in store._all("PRAGMA table_info(merges)")}
        assert {"file_missing_at", "deleted_in_app_at"} <= s_cols
        assert {"file_missing_at", "deleted_in_app_at"} <= m_cols
    finally:
        store.close()


def test_periodic_missing_check_reappear_and_exclusions(tmp_path):
    """주기 검사로 file_missing_at/file_reappeared를 갱신하고 open/pending/running/skipped/merged는 건너뛴다."""
    cfg, store, root = _make_base(tmp_path)
    logs.setup(cfg.log_dir, console=False)
    try:
        store.add_channel(CHANNEL, "시험", output_dir="ch1")
        ch_dir = root / "ch1"
        ch_dir.mkdir(parents=True)

        ok_file = ch_dir / "ok.mp4"
        ok_file.write_bytes(b"ok")
        missing_file = ch_dir / "gone.mp4"

        s_ok = store.create_session(channel_id=CHANNEL, live_id="L1", title="정상", ended_at=st.now_iso(),
                                    final_path=str(ok_file), finalize_status="done", bytes=2)
        s_miss = store.create_session(channel_id=CHANNEL, live_id="L2", title="유실", ended_at=st.now_iso(),
                                      final_path=str(missing_file), finalize_status="done", bytes=10)
        s_open = store.create_session(channel_id=CHANNEL, live_id="L3", title="진행", part_path=str(ch_dir / "open.part"))
        s_pend = store.create_session(channel_id=CHANNEL, live_id="L4", title="대기", ended_at=st.now_iso(),
                                      final_path=str(ch_dir / "pend.mp4"), finalize_status="pending")
        s_skip = store.create_session(channel_id=CHANNEL, live_id="L5", title="건너뜀", ended_at=st.now_iso(),
                                      final_path=str(ch_dir / "skip.mp4"), finalize_status="skipped")
        s_frag = store.create_session(channel_id=CHANNEL, live_id="L6", title="조각", ended_at=st.now_iso(),
                                      final_path=str(ch_dir / "frag.mp4"), finalize_status="done", bytes=5)
        done_merge_out = ch_dir / "done_merge.mp4"
        done_merge_out.write_bytes(b"merged")
        store.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="L6", session_ids=[s_frag],
                           status="done", output_path=str(done_merge_out), fragment_dir=str(ch_dir / "fragment"))

        runner = MaintenanceRunner(cfg, store)
        r1 = runner.check_missing_records()
        assert r1 == {"marked_missing": 1, "marked_reappeared": 0}
        assert store.get_session(s_ok)["file_missing_at"] is None
        assert store.get_session(s_miss)["file_missing_at"] is not None
        assert store.get_session(s_open)["file_missing_at"] is None
        assert store.get_session(s_pend)["file_missing_at"] is None
        assert store.get_session(s_skip)["file_missing_at"] is None
        assert store.get_session(s_frag)["file_missing_at"] is None

        # 두 번째 검사에는 중복 기록하지 않음
        r2 = runner.check_missing_records()
        assert r2 == {"marked_missing": 0, "marked_reappeared": 0}

        # 파일 복구 시 file_missing_at 해제 + file_reappeared 로그
        missing_file.write_bytes(b"restored")
        r3 = runner.check_missing_records()
        assert r3 == {"marked_missing": 0, "marked_reappeared": 1}
        assert store.get_session(s_miss)["file_missing_at"] is None

        text = _read_logs(cfg)
        assert text.count("file_missing") == 1
        assert "file_reappeared" in text
    finally:
        logs.setup(None, console=False)


def test_filemanager_rename_move_delete_syncs_db_and_ignores_outside(tmp_path, server, tools):
    """파일 관리자 이름변경·이동·삭제가 DB sessions/merges 경로를 동기화하고 record_root 밖은 무시한다."""
    with Web(tmp_path, server, tools) as w:
        w.login()
        outside = tmp_path / "outside_root"
        outside.mkdir()
        w.h.store.add_channel(CHANNEL, "시험", output_dir="ch1")
        ch_dir = w.h.root / "ch1"
        sub = ch_dir / "sub"
        sub.mkdir(parents=True)
        w.call("PATCH", "/api/settings", json={"fm_enabled": True, "fm_trash": False, "fm_roots": [str(outside), str(w.h.root)]})

        f1 = ch_dir / "rec1.mp4"
        f1.write_bytes(b"video1")
        f2 = sub / "rec2.mp4"
        f2.write_bytes(b"video2")
        m_out = sub / "merged.mp4"
        m_out.write_bytes(b"merged")
        outside_file = outside / "other.mp4"
        outside_file.write_bytes(b"other")

        s1 = w.h.store.create_session(channel_id=CHANNEL, live_id="L1", title="1", ended_at=st.now_iso(),
                                      final_path=str(f1), finalize_status="done", bytes=6)
        s2 = w.h.store.create_session(channel_id=CHANNEL, live_id="L2", title="2", ended_at=st.now_iso(),
                                      final_path=str(f2), finalize_status="done", bytes=6)
        s_unrelated = w.h.store.create_session(channel_id=CHANNEL, live_id="L3", title="외부", ended_at=st.now_iso(),
                                               final_path=str(ch_dir / "keep.mp4"), finalize_status="done", bytes=1)
        m1 = w.h.store.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="L2", session_ids=[s2], status="done",
                                    output_path=str(m_out), fragment_dir=str(sub / "fragment"))

        roots = {r["label"]: r["key"] for r in w.client.get("/api/files/roots").json()["roots"]}
        ch_key = roots["채널: 시험"]
        top_key = roots[str(w.h.root)]
        out_key = roots[str(outside)]

        # 1) 파일 이름 변경 -> DB final_path 갱신
        assert w.call("POST", "/api/files/rename", json={"root": ch_key, "path": "rec1.mp4", "new_name": "rec1_renamed.mp4"}).status_code == 200
        assert w.h.store.get_session(s1)["final_path"] == str((ch_dir / "rec1_renamed.mp4").resolve())

        # 2) 폴더 이름 변경 -> 하위 세션·병합 경로 일괄 갱신
        assert w.call("POST", "/api/files/rename", json={"root": ch_key, "path": "sub", "new_name": "sub2"}).status_code == 200
        assert w.h.store.get_session(s2)["final_path"] == str((ch_dir / "sub2" / "rec2.mp4").resolve())
        m1_row = w.h.store.get_merge(m1)
        assert m1_row["output_path"] == str((ch_dir / "sub2" / "merged.mp4").resolve())
        assert m1_row["fragment_dir"] == str((ch_dir / "sub2" / "fragment").resolve())

        # 3) record_root 밖으로 이동 -> deleted_in_app_at 기록
        assert w.call("POST", "/api/files/move",
                      json={"root": ch_key, "paths": ["rec1_renamed.mp4"], "dest_root": out_key, "dest_path": ""}).status_code == 200
        assert w.h.store.get_session(s1)["deleted_in_app_at"] is not None

        # 4) 앱 내 삭제 -> deleted_in_app_at 기록
        assert w.call("POST", "/api/files/delete",
                      json={"root": top_key, "paths": ["ch1/sub2/merged.mp4"], "mode": "permanent"}).status_code == 200
        assert w.h.store.get_merge(m1)["deleted_in_app_at"] is not None

        # 5) record_root 밖 파일 변경 -> DB 영향 없음
        assert w.call("POST", "/api/files/rename", json={"root": out_key, "path": "other.mp4", "new_name": "other2.mp4"}).status_code == 200
        assert w.h.store.get_session(s_unrelated)["deleted_in_app_at"] is None


def test_history_api_file_exists_missing_preview_and_clean_exclusions(tmp_path, server, tools):
    """이력 API의 file_exists, /api/sessions/missing, /api/sessions/clean-missing 제외 규칙 및 API 키 권한 검사."""
    with Web(tmp_path, server, tools) as w:
        w.login()
        w.h.store.add_channel(CHANNEL, "시험", output_dir="ch1")
        ch_dir = w.h.root / "ch1"
        ch_dir.mkdir(parents=True)

        existing = ch_dir / "present.mp4"
        existing.write_bytes(b"ok")
        merge_out = ch_dir / "merged_ok.mp4"
        merge_out.write_bytes(b"merged")

        s_ok = w.h.store.create_session(channel_id=CHANNEL, live_id="L1", title="존재", ended_at=st.now_iso(),
                                        final_path=str(existing), finalize_status="done", bytes=2)
        s_miss = w.h.store.create_session(channel_id=CHANNEL, live_id="L2", title="사라짐", ended_at=st.now_iso(),
                                          final_path=str(ch_dir / "missing.mp4"), finalize_status="done", bytes=10)
        s_open = w.h.store.create_session(channel_id=CHANNEL, live_id="L3", title="진행중",
                                          part_path=str(ch_dir / "open.part"), finalize_status="pending")
        s_pend = w.h.store.create_session(channel_id=CHANNEL, live_id="L4", title="마무리대기", ended_at=st.now_iso(),
                                          final_path=str(ch_dir / "pend.mp4"), finalize_status="pending")
        s_in_active_merge = w.h.store.create_session(channel_id=CHANNEL, live_id="L5", title="활성병합", ended_at=st.now_iso(),
                                                     final_path=str(ch_dir / "act.mp4"), finalize_status="done", bytes=5)
        w.h.store.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="L5", session_ids=[s_in_active_merge],
                               status="running", output_path=str(ch_dir / "act_out.mp4"), fragment_dir=str(ch_dir / "frag5"))

        s_in_done_merge = w.h.store.create_session(channel_id=CHANNEL, live_id="L6", title="완료병합조각", ended_at=st.now_iso(),
                                                   final_path=str(ch_dir / "frag_moved.mp4"), finalize_status="done", bytes=5)
        m_done_ok = w.h.store.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="L6", session_ids=[s_in_done_merge],
                                           status="done", output_path=str(merge_out), fragment_dir=str(ch_dir / "frag6"))
        m_done_miss = w.h.store.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="L7", session_ids=[],
                                             status="done", output_path=str(ch_dir / "no_merge.mp4"), fragment_dir=str(ch_dir / "frag7"))

        sess_rows = {r["id"]: r for r in w.client.get("/api/sessions").json()["sessions"]}
        assert sess_rows[s_ok]["file_exists"] is True
        assert sess_rows[s_miss]["file_exists"] is False

        view_rows = {r["id"]: r for r in w.client.get("/api/view/sessions").json()["sessions"]}
        assert view_rows[s_ok]["file_exists"] is True
        assert view_rows[s_miss]["file_exists"] is False

        merge_rows = {r["id"]: r for r in w.client.get("/api/merges").json()["merges"]}
        assert merge_rows[m_done_ok]["file_exists"] is True
        assert merge_rows[m_done_miss]["file_exists"] is False

        # clean-missing 대상에는 단독 missing 세션(s_miss)과 출력 없는 완료 병합(m_done_miss)만 포함
        prev = w.client.get("/api/sessions/missing").json()
        assert prev == {"sessions": 1, "merges": 1, "total": 2}

        # API 키 권한 검사 (KEY_VIEW vs KEY_OPERATE)
        view_key = w.call("POST", "/api/keys", json={"name": "v", "scope": KEY_VIEW}).json()["value"]
        op_key = w.call("POST", "/api/keys", json={"name": "o", "scope": KEY_OPERATE}).json()["value"]
        w.client.cookies.clear()
        assert w.client.get("/api/sessions/missing", headers={"Authorization": f"Bearer {view_key}"}).status_code == 200
        assert w.client.post("/api/sessions/clean-missing", headers={"Authorization": f"Bearer {view_key}"}).status_code == 403
        r_op = w.client.post("/api/sessions/clean-missing", headers={"Authorization": f"Bearer {op_key}"})
        assert r_op.status_code == 200
        assert r_op.json() == {"deleted": 2, "sessions": 1, "merges": 1}

        assert w.h.store.get_session(s_miss) is None
        assert w.h.store.get_merge(m_done_miss) is None
        assert w.h.store.get_session(s_ok) is not None
        assert w.h.store.get_session(s_open) is not None
        assert w.h.store.get_session(s_pend) is not None
        assert w.h.store.get_session(s_in_active_merge) is not None
        assert w.h.store.get_session(s_in_done_merge) is not None
        assert w.h.store.get_merge(m_done_ok) is not None
        assert "missing_records_cleaned" in _read_logs(w.h.cfg)


def test_history_ui_missing_badge_disabled_merge_and_clean_button(browser_site, tools):
    """이력 화면에서 파일 없음 배지, 비활성 병합 버튼, 일괄 정리 버튼·확인 창 및 일반 설정 토글을 검증한다."""
    store = browser_site["store"]
    root = store.record_root
    store.add_channel(CHANNEL, "시험채널", output_dir="ch1")
    ch_dir = root / "ch1"
    ch_dir.mkdir(parents=True, exist_ok=True)
    ok_file = ch_dir / "keep.mp4"
    subprocess.run(
        [tools[0], "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5", "-t", "1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(ok_file)],
        check=True,
    )

    # 같은 방송에 존재하는 조각 1개 + 파일 없는 조각 1개 -> 비활성 병합 버튼 표시
    store.create_session(channel_id=CHANNEL, live_id="L_MIX", title="혼합방송",
                         started_at=f"{RECENT_DAY}T10:00:00+09:00", ended_at=f"{RECENT_DAY}T10:05:00+09:00",
                         final_path=str(ok_file), finalize_status="done", bytes=ok_file.stat().st_size)
    store.create_session(channel_id=CHANNEL, live_id="L_MIX", title="혼합방송",
                         started_at=f"{RECENT_DAY}T10:05:05+09:00", ended_at=f"{RECENT_DAY}T10:10:00+09:00",
                         final_path=str(ch_dir / "gone1.mp4"), finalize_status="done", bytes=4)
    store.create_session(channel_id=CHANNEL, live_id="L_MISS", title="사라진방송",
                         started_at=f"{RECENT_DAY}T11:00:00+09:00", ended_at=f"{RECENT_DAY}T11:05:00+09:00",
                         final_path=str(ch_dir / "gone2.mp4"), finalize_status="done", bytes=4)

    page = open_page(browser_site, width=1280)
    page.goto(browser_site["url"] + "/#history")
    page.wait_for_selector("#view-history:not([hidden])")
    until(page, "document.querySelectorAll('#session-list .srow').length >= 3")
    until(page, "document.querySelectorAll('.merge-runs-strip .merge-btn').length >= 1")

    missing_tags = page.locator("#session-list .srow.missing .tag.missing")
    assert missing_tags.count() == 2
    assert "파일 없음" in missing_tags.first.inner_text()

    # 파일이 없는 방송 묶음의 병합 버튼은 disabled
    disabled_btns = page.locator(".merge-runs-strip .merge-btn[disabled]")
    assert disabled_btns.count() >= 1

    # 일괄 정리 클릭 -> 페이지 안 확인 줄 표시 후 삭제 완료
    page.click("#history-clean-missing")
    page.wait_for_selector("#view-history .inline-confirm")
    assert "2건" in page.inner_text("#view-history .inline-confirm")
    page.click("#view-history .inline-confirm button.danger")
    until(page, "document.querySelectorAll('#session-list .srow').length === 1")
    assert page.dialogs == []
    assert page.locator("#session-list .srow.missing").count() == 0

    # 일반 설정의 점 폴더 격리 체크박스 저장/유지
    page.goto(browser_site["url"] + "/#settings/general")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    until(page, "document.querySelector('#settings-general-form [name=fm_zip_max_gib]').value !== ''")
    chk = page.locator("#settings-general-form [name=dotdir_quarantine_enabled]")
    assert chk.is_checked() is True
    chk.uncheck()
    page.click("#settings-general-form button[type=submit]")
    page.wait_for_selector("#toast:has-text('설정을 저장')")
    assert store.get_settings().dotdir_quarantine_enabled is False
    assert page.errors == []
