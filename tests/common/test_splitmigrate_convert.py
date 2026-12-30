"""splitmigrate.convert 변환·대조 및 CLI 시험."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder.core import secretstore, store as rec_store
from live_recorder.downloads import catalog as dl_catalog
from live_recorder.downloads import extension as dl_ext
from live_recorder.downloads import manager as dl_mgr
from live_recorder.downloads import store as dl_store
from live_recorder.hub import postproc as hub_postproc
from live_recorder.platforms import registry
from live_recorder.instance import scope, state_link
from live_recorder.postproc import client as postproc_client
from live_recorder.splitmigrate import (
    EXIT_FAIL,
    EXIT_OK,
    EXIT_STOP,
    convert,
    convert_data_dir,
    preview_all,
    verify_data_dir,
)
from live_recorder.splitmigrate.convert import EXIT_USAGE, OLD_SCHEMA_HINT, main
from live_recorder.splitmigrate.settings import EXTENSION_OWNERS
from reencode_worker import protocol as worker_protocol

ROOT = Path(__file__).resolve().parents[2]

SENTINEL_URL = "https://www.youtube.com/watch?v=SECRETVID99"
SENTINEL_TITLE = "비밀영상제목_CONV_CHECK"
SENTINEL_FILENAME = "비밀파일명_CONV_CHECK.mp4"
SENTINEL_COOKIE = "SECRET_COOKIE_CONV_TOKEN"
SENTINEL_CHANNEL = "비밀채널명_CONV_CHECK"
SENTINEL_ACCOUNT = "SECRET_ACCOUNT_HASH_CONV"
SENTINEL_TELEGRAM = "SECRET_TELEGRAM_BOT_TOKEN_999"
SENTINEL_API_KEY = "SECRET_API_KEY_HASH_CONV"
SENTINEL_SETUP = "SECRET_SETUP_CODE_CONV"
SENTINEL_UNKNOWN_FILE = "SECRET_MYSTERY_FILE_CONV.dat"
SENTINEL_UNKNOWN_EXT = "mystery_ext_conv"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int]]:
    snap: dict[str, tuple[str, int]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            snap[rel] = (f"link:{os.readlink(p)}", st.st_mtime_ns)
        elif stat.S_ISREG(st.st_mode):
            snap[rel] = (_sha256(p), st.st_mtime_ns)
        else:
            snap[rel] = ("dir", st.st_mtime_ns)
    return snap


def _child_env(**values: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=str(ROOT), **values)
    return env


def _build_full_source(src: Path, *, include_replay_dir: bool = True) -> None:
    """세 플랫폼이 섞인 옛 자료 폴더 사본을 만든다."""
    (src / "replay").mkdir(parents=True)
    (src / "secrets").mkdir()
    (src / "logs").mkdir()
    (src / "ext" / "chzzk_chat").mkdir(parents=True)
    (src / "ext" / "reencode").mkdir(parents=True)
    (src / "ext" / "downloads").mkdir(parents=True)  # 빈 공용 확장 폴더
    (src / "ext" / SENTINEL_UNKNOWN_EXT).mkdir(parents=True)
    (src / "vendor" / "yt-dlp").mkdir(parents=True)

    # 녹화 DB (5판)
    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.executescript(rec_store.SCHEMA)
    rdb.execute("INSERT INTO meta(key, value) VALUES('schema_version', '5')")
    rdb.execute("INSERT INTO meta(key, value) VALUES('installed_at', '2026-01-01T00:00:00.000+00:00')")
    rdb.executemany(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        [
            ("chzzk", "a" * 32, SENTINEL_CHANNEL, "/rec/chzzk/ch1", "best", ".mp4", 1, "2026-01-01T00:00:00.000+00:00"),
            ("youtube", "UC1234567890abcdefghij", "yt-ch", "/rec/youtube/yt1", "best", ".mp4", 1, "2026-01-01T00:00:00.000+00:00"),
            ("cime", "9001", "cime-ch", "/rec/cime/cm1", "best", ".mp4", 1, "2026-01-01T00:00:00.000+00:00"),
        ],
    )
    rdb.executemany(
        "INSERT INTO channel_state(platform,channel_id,state,session_id,updated_at) VALUES(?,?,?,?,?)",
        [
            ("chzzk", "a" * 32, "watching", 10, "2026-12-24T00:00:00.000+00:00"),
            ("youtube", "UC1234567890abcdefghij", "watching", 20, "2026-12-24T00:00:00.000+00:00"),
            ("cime", "9001", "stopped", 30, "2026-12-24T00:00:00.000+00:00"),
        ],
    )
    # 번호(id) 보존 확인용 건너뛴 ID
    rdb.executemany(
        "INSERT INTO sessions(id,platform,channel_id,live_id,title,started_at,ended_at,finalize_status,final_path)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (10, "chzzk", "a" * 32, "L10", SENTINEL_TITLE, "2026-12-20T00:00:00.000+00:00", "2026-12-20T01:00:00.000+00:00", "done", SENTINEL_FILENAME),
            (20, "youtube", "UC1234567890abcdefghij", "L20", "yt-title", "2026-12-21T00:00:00.000+00:00", "2026-12-21T01:00:00.000+00:00", "done", "/rec/youtube/y.mp4"),
            (30, "cime", "9001", "L30", "cm-title", "2026-12-22T00:00:00.000+00:00", "2026-12-22T01:00:00.000+00:00", "done", "/rec/cime/c.mp4"),
        ],
    )
    rdb.executemany(
        "INSERT INTO control(id,platform,channel_id,action,created_at,done_at,result) VALUES(?,?,?,?,?,?,?)",
        [
            (5, "chzzk", "a" * 32, "start", "2026-12-20T00:00:00.000+00:00", "2026-12-20T00:00:01.000+00:00", "ok"),
            (8, "cime", "9001", "stop", "2026-12-22T00:00:00.000+00:00", "2026-12-22T00:00:01.000+00:00", "ok"),
        ],
    )
    rdb.execute(
        "INSERT INTO merges(id,platform,channel_id,live_id,session_ids,output_path,fragment_dir,status,created_at,ended_at)"
        " VALUES(4,'chzzk',?,'L10','[10]',?,'/frag','done','2026-12-20T02:00:00.000+00:00','2026-12-20T02:05:00.000+00:00')",
        ("a" * 32, SENTINEL_FILENAME),
    )
    rdb.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='sessions'")
    settings_rows = [
        ("notify_enabled", json.dumps(True)),
        ("trusted_proxies", json.dumps(["127.0.0.1/32"])),
        ("filename_pattern", json.dumps("[{date}] {title}")),
        ("display_date_format", json.dumps("YYYY.MM.DD")),
        ("check_interval", json.dumps(45)),
        ("platform:gate", json.dumps({"chzzk": {"scan": 30, "gap": 10}, "youtube": {"gap": 20}})),
        ("platform:enabled", json.dumps(["youtube", "cime"])),
        ("platform:disabled", json.dumps([])),
        ("ext:enabled", json.dumps(["downloads", "youtube_video", "replay", "reencode", SENTINEL_UNKNOWN_EXT])),
        (
            "ext:downloads:replay_window_rules",
            json.dumps([
                {"days": [0], "start": "00:00", "end": "06:00"},
                {"days": [1], "start": "01:00", "end": "05:00", "target": f"chzzk:{SENTINEL_CHANNEL}"},
                {"days": [2], "start": "02:00", "end": "04:00", "target": "youtube:yt1"},
                {"days": [3], "start": "03:00", "end": "04:00"},
                {"days": [4], "start": "04:00", "end": "05:00", "target": "cime:9001"},
            ]),
        ),
        ("ext:youtube_video:youtube_video_codec", json.dumps("vp9")),
        # 옛 이름 설정: 현재 키가 없으므로 먼저 옮겨져야 한다
        ("replay_paused", json.dumps(True)),
    ]
    if include_replay_dir:
        settings_rows.append(("replay_dir", json.dumps("custom_old_replay")))
    rdb.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", settings_rows)
    rdb.commit()
    rdb.close()

    # 다운로드 DB (2판)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    ddb.executescript(
        "".join(f"CREATE TABLE {name}({cols});" for name, cols in dl_store.TABLES.items())
        + """
        CREATE TABLE requests(
            owner TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL, ids TEXT NOT NULL,
            PRIMARY KEY(owner, key));
        CREATE TABLE logs(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
            at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS records_queue ON records(kind,status);
        CREATE INDEX IF NOT EXISTS catalog_videos_month ON catalog_videos(platform,channel,month,publish_date);
        """
    )
    ddb.executemany(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES(?,?,?,?,?,?)",
        [
            ("11111", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-20T00:00:00+00:00", "chzzk"),
            ("clip:CLIP1", "720p", "clip-t", "clip.mp4", "2026-12-20T01:00:00+00:00", "chzzk"),
            # 겹침 쌍: 옛 기본값 줄 + 실제 플랫폼 줄
            ("youtube:SECRETVID99", "1080p", "old-title", "old.mp4", "2026-12-21T00:00:00+00:00", "chzzk"),
            ("youtube:SECRETVID99", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-21T01:00:00+00:00", "youtube"),
            # 옛 칸(기본값만 있는 단일 줄)
            ("cime:vod:77", "1080p", "cime-vod", "cime.mp4", "2026-12-22T00:00:00+00:00", "chzzk"),
            ("cime:clip:88", "clip", "cime-clip", "cime-clip.mp4", "2026-12-22T01:00:00+00:00", "cime"),
        ],
    )
    jobs = [
        ("j1", "completed", "chzzk", {"id": "j1", "kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/11111", "title": SENTINEL_TITLE, "filename": SENTINEL_FILENAME}),
        ("j2", "failed", "chzzk", {"id": "j2", "kind": "youtube", "platform": "youtube", "url": SENTINEL_URL, "title": SENTINEL_TITLE, "filename": None}),
        ("j3", "cancelled", "chzzk", {"id": "j3", "kind": "cime_vod", "platform": "cime", "url": "https://ci.me/@h/vods/77", "title": "cm-t", "filename": None}),
    ]
    for jid, status, plat, payload in jobs:
        ddb.execute(
            "INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)",
            (jid, "job", "admin", status, json.dumps(payload), plat),
        )
    mixed_analysis = {
        "id": "a1",
        "_urls": [
            "https://chzzk.naver.com/video/11111",
            SENTINEL_URL,
            "https://ci.me/clips/88",
        ],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/11111", "title": SENTINEL_TITLE},
            {"kind": "youtube", "platform": "youtube", "url": SENTINEL_URL, "title": "yt-item"},
            {"kind": "cime_clip", "platform": "cime", "url": "https://ci.me/clips/88", "title": "cm-item"},
        ],
        "_auto": {
            "quality": "best",
            "titles": ["t-chzzk", "t-youtube", "t-cime"],
            "targets": ["chzzk:a", "youtube:y", "cime:9001"],
        },
        "status": "completed",
    }
    single_analysis_stale = {
        "id": "a2",
        "_urls": [SENTINEL_URL],
        "items": [],
        "status": "failed",
    }
    mixed_with_empty = {
        "id": "a3",
        "_urls": ["https://chzzk.naver.com/video/22222", "https://ci.me/@h/vods/99"],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/22222"},
            {"kind": "", "platform": "", "url": "", "error_code": "invalid_url"},
        ],
        "status": "failed",
    }
    ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('a1','analysis','admin','completed',?,'')", (json.dumps(mixed_analysis),))
    ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('a2','analysis','admin','failed',?,'')", (json.dumps(single_analysis_stale),))
    ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('a3','analysis','admin','failed',?,'')", (json.dumps(mixed_with_empty),))

    mixed_req_body = {
        "analysis_id": "a1",
        "items": [
            {"url": "https://chzzk.naver.com/video/11111", "quality": "1080p", "section": None},
            {"url": SENTINEL_URL, "quality": "1080p", "section": None},
            {"url": "https://ci.me/@h/vods/77", "quality": "1080p", "section": None},
        ],
    }
    ddb.execute(
        "INSERT INTO requests(owner,key,body,ids) VALUES('admin','reqkey01',?,?)",
        (dl_store.canonical(mixed_req_body), dl_store.canonical(["j1", "j2", "j3"])),
    )
    ddb.executemany(
        "INSERT INTO logs(seq,job,at,level,message) VALUES(?,?,?,?,?)",
        [
            (1, "j1", "2026-12-20T00:00:00+00:00", "info", SENTINEL_TITLE),
            (2, "j2", "2026-12-21T00:00:00+00:00", "error", SENTINEL_COOKIE),
            (5, "j3", "2026-12-22T00:00:00+00:00", "info", "cime log"),
            (7, "orphan-job", "2026-12-23T00:00:00+00:00", "info", SENTINEL_FILENAME),
        ],
    )
    ddb.execute("INSERT INTO catalog_videos(channel,video,title,video_type,adult,platform) VALUES('c1','1',?,'VOD',0,'chzzk')", (SENTINEL_TITLE,))
    ddb.execute("INSERT INTO catalog_channels(channel,status,mode,platform) VALUES('c1','done','full','chzzk')")
    ddb.execute("INSERT INTO replay_channels(channel,name,added_at,platform) VALUES('9001',?,'2026','cime')", (SENTINEL_CHANNEL,))
    ddb.execute("INSERT INTO replay_channels_removed(channel,removed_at,platform) VALUES('c2','2026','youtube')")
    ddb.execute("PRAGMA user_version=2")
    ddb.commit()
    ddb.close()

    # 파일들
    (src / "secrets" / "chzzk-cookies.json").write_text(json.dumps({"NID_AUT": SENTINEL_COOKIE}), encoding="utf-8")
    (src / "secrets" / "youtube-cookies.json").write_text(json.dumps({"cookie": SENTINEL_COOKIE + "_YT"}), encoding="utf-8")
    (src / "secrets" / "cime-cookies.json").write_text(json.dumps({"cookie": SENTINEL_COOKIE + "_CM"}), encoding="utf-8")
    (src / "secrets" / "account.json").write_text(json.dumps({"hash": SENTINEL_ACCOUNT}), encoding="utf-8")
    (src / "secrets" / "setup-code").write_text(SENTINEL_SETUP, encoding="utf-8")
    (src / "secrets" / "api-keys.json").write_text(json.dumps([SENTINEL_API_KEY]), encoding="utf-8")
    (src / "secrets" / "telegram.json").write_text(json.dumps({"token": SENTINEL_TELEGRAM}), encoding="utf-8")
    (src / "cime-channels.json").write_text(json.dumps({"9001": "@demo"}), encoding="utf-8")
    (src / "vendor" / "yt-dlp" / "current.json").write_text(json.dumps({"version": "2026.10.26"}), encoding="utf-8")
    (src / "ext" / "chzzk_chat" / "channels.json").write_text(json.dumps([]), encoding="utf-8")
    (src / "ext" / "reencode" / "state.json").write_text(json.dumps({}), encoding="utf-8")
    (src / "ext" / SENTINEL_UNKNOWN_EXT / "data.txt").write_text("ext-keep", encoding="utf-8")
    (src / SENTINEL_UNKNOWN_FILE).write_text("unknown-keep", encoding="utf-8")
    (src / "instance.lock").write_bytes(b"")
    (src / "replay" / "manager.lock").write_bytes(b"")
    (src / "logs" / "live-recorder.log").write_text("old log\n", encoding="utf-8")


def test_convert_module_does_not_import_platform_packages():
    src = Path(convert.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=convert.__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("live_recorder.platforms"), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("live_recorder.platforms"), mod
            if node.level > 0:
                assert "platforms" not in mod.split("."), mod


def test_convert_constants_match_app_definitions():
    # 기본 켜짐 규칙 대조
    for pid, default_on in convert.PLATFORM_DEFAULT_ENABLED.items():
        plat = registry.get(pid)
        assert default_on == (not plat.opt_in), pid
    assert set(convert.PLATFORM_DEFAULT_ENABLED) == set(registry.BUILTIN)

    # 옛 다운로드 폴더 기본값 대조
    assert scope.platform() is None  # 역할 없는 실행의 기본값과 견준다
    assert convert.LEGACY_REPLAY_DIR_DEFAULT == dl_ext.SETTINGS["replay_dir"].default()

    # 다운로드 저장소의 자리와 표 정의 대조(이전 도구는 확장을 부르지 않고 값을 고정해 둔다)
    for name in ("STATE_DIR", "DB_NAME", "LOCK_NAME", "INSTANCE_DB_NAME", "TABLES"):
        assert getattr(convert.dl_layout, name) == getattr(dl_store, name), name
    assert dl_store.SCHEMA_VERSION == 2

    # 진행 중 상태 대조: 작업은 TERMINAL이 아닌 상태(ACTIVE)만 멈추고 interrupted는 끝난 상태라 옮긴다
    assert set(convert.UNFINISHED_JOB_STATUSES) == set(dl_mgr.ACTIVE)
    assert set(convert.UNFINISHED_JOB_STATUSES).isdisjoint(dl_mgr.TERMINAL)
    assert "interrupted" in dl_mgr.TERMINAL
    assert convert.ACTIVE_CATALOG_STATUSES == dl_catalog.ACTIVE
    assert convert.MERGE_ACTIVE_STATUSES == rec_store.Store.MERGE_ACTIVE_STATUSES

    # 옛 후처리 작업 목록: 끝난 상태와 자리(허브가 넘겨받는 확장 폴더)
    assert set(convert.POSTPROC_DONE_STATES) == set(postproc_client.DONE)
    assert set(convert.POSTPROC_DONE_STATES).isdisjoint(postproc_client.ACTIVE)
    assert convert.POSTPROC_JOBS_REL == f"ext/{hub_postproc.NAME}/jobs.json"
    assert EXTENSION_OWNERS[hub_postproc.NAME] == "hub"


def test_convert_and_verify_full_three_platforms(tmp_path, capsys):
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src, include_replay_dir=True)
    before = _tree_snapshot(src)

    rc = main(["convert", "--source", str(src), "--out", str(out), "--json"])
    json_out = capsys.readouterr().out
    assert rc == EXIT_OK
    manifest = json.loads(json_out)
    assert manifest["target_platforms"] == ["chzzk", "youtube", "cime"]
    assert manifest["transforms"]["merged_download_pairs"] == 1
    assert manifest["transforms"]["split_analysis_rows"] == 2  # a1, a3
    assert manifest["transforms"]["split_request_rows"] == 1
    assert manifest["transforms"]["orphan_log_rows"] == 1
    assert manifest["transforms"]["orphan_log_jobs"] == 1
    assert manifest["transforms"]["legacy_keys_mapped"] == ["replay_dir", "replay_paused"]
    assert "notify_enabled" in manifest["settings_routing"]["hub_keys_for_p3"]
    assert "trusted_proxies" in manifest["settings_routing"]["hub_keys_for_p3"]

    # 사람용 출력에도 민감 값이 없어야 한다
    out2 = tmp_path / "out2"
    rc_text = main(["convert", "--source", str(src), "--out", str(out2)])
    text_out = capsys.readouterr().out
    assert rc_text == EXIT_OK

    # 대조 통과
    rc_verify = main(["verify", "--source", str(src), "--out", str(out), "--json"])
    verify_out = capsys.readouterr().out
    assert rc_verify == EXIT_OK
    assert json.loads(verify_out)["ok"] is True

    # 다시 돌린 결과의 기록(created_at 제외)이 같다
    m1 = json.loads((out / "splitmigrate.json").read_text(encoding="utf-8"))
    m2 = json.loads((out2 / "splitmigrate.json").read_text(encoding="utf-8"))
    m1.pop("created_at")
    m2.pop("created_at")
    assert m1 == m2
    assert verify_data_dir(src, out2)["ok"] is True

    # 원본 불변(파일 목록·해시·수정 시각)
    assert _tree_snapshot(src) == before

    # 보초 값이 기록·표준 출력 어디에도 없어야 한다
    manifest_text = (out / "splitmigrate.json").read_text(encoding="utf-8")
    for text in (json_out, text_out, verify_out, manifest_text):
        for secret in (
            SENTINEL_URL,
            SENTINEL_TITLE,
            SENTINEL_FILENAME,
            SENTINEL_COOKIE,
            SENTINEL_CHANNEL,
            SENTINEL_ACCOUNT,
            SENTINEL_TELEGRAM,
            SENTINEL_API_KEY,
            SENTINEL_SETUP,
            SENTINEL_UNKNOWN_FILE,
        ):
            assert secret not in text, secret

    # 권한(폴더 0700, 파일 0600)
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for p in out.rglob("*"):
        mode = stat.S_IMODE(p.lstat().st_mode)
        if p.is_dir():
            assert mode == 0o700, p
        else:
            assert mode == 0o600, p

    # 로그·잠금 파일은 옮기지 않는다
    assert not (out / "logs").exists()
    assert not (out / "instance.lock").exists()
    assert not (out / "replay").exists()

    # 파일 자리 확인
    assert (out / "chzzk" / "secrets" / "cookies.json").is_file()
    assert (out / "youtube" / "secrets" / "cookies.json").is_file()
    assert (out / "cime" / "secrets" / "cookies.json").is_file()
    assert (out / "hub" / "secrets" / "account.json").is_file()
    assert (out / "hub" / "secrets" / "setup-code").is_file()
    assert (out / "hub" / "secrets" / "api-keys.json").is_file()
    assert (out / "hub" / "secrets" / "telegram.json").is_file()
    assert (out / "cime" / "cime-channels.json").is_file()
    assert (out / "youtube" / "vendor" / "yt-dlp" / "current.json").is_file()
    assert (out / "chzzk" / "ext" / "chzzk_chat" / "channels.json").is_file()
    assert (out / "hub" / "ext" / "reencode" / "state.json").is_file()
    assert (out / "hub" / "unclaimed" / "ext" / SENTINEL_UNKNOWN_EXT / "data.txt").is_file()
    assert (out / "hub" / "unclaimed" / SENTINEL_UNKNOWN_FILE).is_file()
    unclaimed_json = json.loads((out / "hub" / "unclaimed.json").read_text(encoding="utf-8"))
    assert unclaimed_json["unknown_extensions"] == [SENTINEL_UNKNOWN_EXT]

    # 설정 분배 내용 확인
    def load_settings(plat: str) -> dict[str, object]:
        db = sqlite3.connect(out / plat / "recorder.sqlite3")
        try:
            return {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM settings")}
        finally:
            db.close()

    cs, ys, ms = load_settings("chzzk"), load_settings("youtube"), load_settings("cime")
    assert cs["ext:downloads:replay_legacy_dir"] == "custom_old_replay"
    assert ys["ext:downloads:replay_legacy_dir"] == "custom_old_replay"
    assert ms["ext:downloads:replay_legacy_dir"] == "custom_old_replay"
    assert "ext:downloads:replay_dir" not in cs
    assert cs["ext:downloads:replay_paused"] is True  # 옛 이름에서 옮겨짐
    assert cs["platform:gate"] == {"chzzk": {"scan": 30, "gap": 10}}  # 기존 scan 유지
    assert ys["platform:gate"] == {"youtube": {"scan": 45, "gap": 20}}  # check_interval 채움
    assert ms["platform:gate"] == {"cime": {"scan": 45}}  # check_interval 채움
    assert cs["ext:enabled"] == ["downloads", "replay", "reencode"]
    assert ys["ext:enabled"] == ["downloads", "youtube_video", "reencode"]
    assert ms["ext:enabled"] == ["downloads", "reencode"]
    assert ys["ext:youtube_video:youtube_video_codec"] == "vp9"
    assert "ext:youtube_video:youtube_video_codec" not in cs
    assert cs["platform:enabled"] == [] and cs["platform:disabled"] == []
    assert ys["platform:enabled"] == ["youtube"] and ms["platform:enabled"] == ["cime"]
    # 시간대 규칙 순서 보존
    assert [r.get("target") for r in cs["ext:downloads:replay_window_rules"]] == [None, f"chzzk:{SENTINEL_CHANNEL}", None]
    assert [r.get("target") for r in ys["ext:downloads:replay_window_rules"]] == [None, "youtube:yt1", None]
    assert [r.get("target") for r in ms["ext:downloads:replay_window_rules"]] == [None, None, "cime:9001"]

    # 섞인 분석·요청 분할 및 ID 보존 확인
    y_dl = sqlite3.connect(out / "youtube" / "downloads.sqlite3")
    try:
        a1 = json.loads(y_dl.execute("SELECT payload FROM records WHERE id='a1'").fetchone()[0])
        assert a1["_urls"] == [SENTINEL_URL]
        assert [i["platform"] for i in a1["items"]] == ["youtube"]
        assert a1["_auto"] == {"quality": "best", "titles": ["t-youtube"], "targets": ["youtube:y"]}
        req_body, req_ids = y_dl.execute("SELECT body, ids FROM requests WHERE key='reqkey01'").fetchone()
        assert json.loads(req_ids) == ["j2"]
        assert [i["url"] for i in json.loads(req_body)["items"]] == [SENTINEL_URL]
        # 겹친 받은 기록 합침: 실제 플랫폼 줄의 값
        dl_row = y_dl.execute(
            "SELECT title, filename, platform FROM downloads WHERE video='youtube:SECRETVID99'"
        ).fetchone()
        assert dl_row == (SENTINEL_TITLE, SENTINEL_FILENAME, "youtube")
        assert y_dl.execute("SELECT seq, job FROM logs").fetchall() == [(2, "j2")]
    finally:
        y_dl.close()

    m_dl = sqlite3.connect(out / "cime" / "downloads.sqlite3")
    try:
        a3 = json.loads(m_dl.execute("SELECT payload FROM records WHERE id='a3'").fetchone()[0])
        assert a3["_urls"] == ["https://ci.me/@h/vods/99"]
        assert len(a3["items"]) == 1 and a3["items"][0]["error_code"] == "invalid_url"
    finally:
        m_dl.close()


def test_convert_writes_platform_selection(tmp_path):
    """자료가 남은 기본 켜짐·직접 켬·꺼짐 플랫폼의 선택을 복원한다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("UPDATE settings SET value = ? WHERE key = 'platform:enabled'", ('["youtube"]',))

    manifest = convert_data_dir(src, out)
    out2 = tmp_path / "out2"
    convert_data_dir(src, out2)
    expected = {"chzzk": True, "youtube": True, "cime": False}
    for platform, selected in expected.items():
        path = out / platform / "link.json"
        assert path.is_file()
        assert secretstore.read_json(path) == {"selection": 1, "selected": selected}
        client = object.__new__(state_link.StateClient)
        client._state_path = path
        assert client._restore() == (1, selected)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_bytes() == (out2 / platform / "link.json").read_bytes()
    assert manifest["platform_selection"] == expected
    assert verify_data_dir(src, out)["ok"] is True


@pytest.mark.parametrize("stored", [{}, {"session_minutes": 0}, {
    "trusted_proxies": ["192.0.2.0/24"], "session_minutes": 180, "login_limit_enabled": False,
}])
def test_convert_writes_only_stored_hub_seed_settings(tmp_path, stored):
    """씨앗은 저장한 허브 설정만 담고 플랫폼 DB 복제를 유지한다."""
    seed = {"display_date_format": "YYYY.MM.DD", **stored}   # 원본에 저장돼 있는 화면 모양도 허브로 간다
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("DELETE FROM settings WHERE key IN ('trusted_proxies', 'notify_enabled')")
        db.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", [
            (key, json.dumps(value)) for key, value in stored.items()
        ])

    manifest = convert_data_dir(src, out)
    path = out / "hub" / "settings-seed.json"
    assert path.is_file()
    assert secretstore.read_json(path) == {"settings": seed}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    out2 = tmp_path / "out2"
    convert_data_dir(src, out2)
    assert path.read_bytes() == (out2 / "hub" / "settings-seed.json").read_bytes()
    assert manifest["hub_settings_seed_keys"] == sorted(seed)
    assert "192.0.2.0/24" not in (out / "splitmigrate.json").read_text(encoding="utf-8")
    for platform in manifest["target_platforms"]:
        with sqlite3.connect(out / platform / "recorder.sqlite3") as db:
            copied = {key: json.loads(value) for key, value in db.execute("SELECT key, value FROM settings")}
        assert {key: copied[key] for key in seed} == seed
    assert verify_data_dir(src, out)["ok"] is True


def test_convert_and_verify_keep_env_disabled_platforms_off(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("UPDATE settings SET value = ? WHERE key = 'platform:enabled'", ('["youtube","cime"]',))

    paths = ["--source", str(src), "--out", str(out)]
    off = ["--disable-platform", "youtube", "--disable-platform", "cime"]
    assert main(["convert", *paths, *off]) == EXIT_OK
    manifest = secretstore.read_json(out / "splitmigrate.json")
    assert manifest["platform_selection"] == {"chzzk": True, "youtube": False, "cime": False}
    for platform in ("youtube", "cime"):
        assert (out / platform / "recorder.sqlite3").is_file()
        assert secretstore.read_json(out / platform / "link.json") == {"selection": 1, "selected": False}
    assert main(["verify", *paths]) == EXIT_STOP
    assert main(["verify", *paths, *off]) == EXIT_OK
    (out / "youtube" / "link.json").write_text('{"selection": 1, "selected": true}', encoding="utf-8")
    assert main(["verify", *paths, *off]) == EXIT_STOP


@pytest.mark.parametrize(("legacy_scan", "wanted_scan"), [(9, 60), (10, 10), (3600, 3600), (3601, 60)])
def test_convert_fills_missing_scan_with_same_value_as_old_app(tmp_path, legacy_scan, wanted_scan):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("UPDATE settings SET value = ? WHERE key = 'check_interval'", (json.dumps(legacy_scan),))
    convert_data_dir(src, out)

    for platform, expected in (("chzzk", 30), ("youtube", wanted_scan), ("cime", wanted_scan)):
        with sqlite3.connect(out / platform / "recorder.sqlite3") as db:
            raw = db.execute("SELECT value FROM settings WHERE key = 'platform:gate'").fetchone()[0]
        assert json.loads(raw)[platform]["scan"] == expected
    assert verify_data_dir(src, out)["ok"] is True


def test_a_default_platform_that_was_turned_off_stays_off_after_conversion(tmp_path):
    """끌 수 있는 기본 플랫폼(치지직)을 꺼 둔 설치: 자료가 있어 옮기되 선택 표시는 꺼짐이다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('platform:disabled', ?)", ('["chzzk"]',))
    manifest = convert_data_dir(src, out)
    assert "chzzk" in manifest["target_platforms"] and manifest["platform_selection"]["chzzk"] is False
    assert secretstore.read_json(out / "chzzk" / "link.json") == {"selection": 1, "selected": False}
    assert verify_data_dir(src, out)["ok"] is True


def test_the_hub_takes_the_converted_seed_on_its_first_start(tmp_path):
    """변환 도구가 쓴 씨앗을 허브 DB가 그대로 읽는다(쓰는 쪽과 읽는 쪽의 형식이 맞는다)."""
    from live_recorder.hub.store import SEED_IMPORTED, SEED_NAME, SETTING_DEFAULTS, HubStore

    stored = {"trusted_proxies": ["192.0.2.0/24"], "session_minutes": 0, "login_limit_enabled": False,
              "notify_enabled": True, "fm_enabled": True, "dotdir_quarantine_enabled": False}
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("DELETE FROM settings WHERE key IN ('trusted_proxies', 'notify_enabled')")
        db.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", [(k, json.dumps(v)) for k, v in stored.items()])
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True
    assert (out / "hub" / SEED_NAME).is_file()
    hub = HubStore(out / "hub" / "hub.sqlite3")
    try:
        assert hub.import_seed(out / "hub" / SEED_NAME) == SEED_IMPORTED
        assert hub.settings() == {**SETTING_DEFAULTS, "display_date_format": "YYYY.MM.DD", **stored}
    finally:
        hub.close()


@pytest.mark.parametrize(("relative_path", "replacement"), [
    ("chzzk/link.json", None),
    ("chzzk/link.json", '{"selection":1,"selected":false}'),
    ("chzzk/link.json", '{"selection":true,"selected":true}'),
    ("hub/settings-seed.json", None),
    ("hub/settings-seed.json", '{"settings":{}}'),
    ("hub/settings-seed.json", '{"settings":'),
])
def test_verify_checks_generated_seed_contents(tmp_path, relative_path, replacement):
    """두 산출물이 빠지거나 값·형식이 달라지면 대조가 실패한다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)
    path = out / relative_path
    assert path.is_file()
    if replacement is None:
        path.unlink()
    else:
        path.write_text(replacement, encoding="utf-8")

    report = verify_data_dir(src, out)
    assert report["ok"] is False
    assert any(relative_path in message for message in report["mismatches"])


@pytest.mark.parametrize(("key", "raw"), [
    ("trusted_proxies", '"192.0.2.0/24"'),
    ("trusted_proxies", '[1]'),
    ("trusted_proxies", '["not-a-network"]'),
    ("session_minutes", 'true'),
    ("session_minutes", '1.0'),
    ("session_minutes", '-1'),
    ("login_limit_enabled", '1'),
    ("login_limit_enabled", '{'),
])
def test_convert_stops_for_invalid_hub_seed_settings(tmp_path, capsys, key, raw):
    """로그인 설정 형식 오류를 값 없이 알리고 출력 폴더를 만들지 않는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    with sqlite3.connect(src / "recorder.sqlite3") as db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, raw))

    assert main(["convert", "--source", str(src), "--out", str(out)]) == EXIT_STOP
    message = capsys.readouterr().out
    assert f"설정 {key}" in message
    assert "192.0.2.0/24" not in message
    assert "not-a-network" not in message
    assert not out.exists()


def test_default_replay_legacy_dir_when_absent(tmp_path):
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src, include_replay_dir=False)
    manifest = convert_data_dir(src, out)
    assert manifest["settings_routing"]["replay_legacy_dir_defaulted"] is True
    db = sqlite3.connect(out / "chzzk" / "recorder.sqlite3")
    try:
        val = json.loads(db.execute("SELECT value FROM settings WHERE key='ext:downloads:replay_legacy_dir'").fetchone()[0])
    finally:
        db.close()
    assert val == "replay"
    assert verify_data_dir(src, out)["ok"] is True


@pytest.mark.parametrize(
    "stop_kind",
    [
        "preview_unknown_key",
        "pending_control",
        "job_queued",
        "job_running",
        "job_finalizing",
        "job_cancelling",
        "job_paused",
        "analysis_running",
        "catalog_running",
        "open_session",
        "finalizing_session",
        "active_merge",
        "symlink",
    ],
)
def test_convert_stop_conditions_create_nothing(tmp_path, capsys, stop_kind):
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)

    rdb = sqlite3.connect(src / "recorder.sqlite3")
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    if stop_kind == "preview_unknown_key":
        rdb.execute("INSERT INTO settings(key, value) VALUES('unknown_key_x', '1')")
    elif stop_kind == "pending_control":
        rdb.execute("INSERT INTO control(platform,channel_id,action,created_at) VALUES('chzzk',?,'start','2026')", ("a" * 32,))
    elif stop_kind.startswith("job_"):
        status = stop_kind.removeprefix("job_")
        payload = {"id": "jstop", "kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/9"}
        ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('jstop','job','admin',?,?,'chzzk')", (status, json.dumps(payload)))
    elif stop_kind == "analysis_running":
        payload = {"id": "astop", "_urls": ["https://chzzk.naver.com/video/9"], "items": []}
        ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('astop','analysis','admin','running',?,'')", (json.dumps(payload),))
    elif stop_kind == "catalog_running":
        ddb.execute("INSERT INTO catalog_channels(channel,status,mode,platform) VALUES('crun','running','full','chzzk')")
    elif stop_kind == "open_session":
        rdb.execute("INSERT INTO sessions(platform,channel_id,started_at) VALUES('chzzk',?,'2026')", ("a" * 32,))
    elif stop_kind == "finalizing_session":
        rdb.execute("INSERT INTO sessions(platform,channel_id,started_at,ended_at,finalize_status) VALUES('chzzk',?,'2026','2026','pending')", ("a" * 32,))
    elif stop_kind == "active_merge":
        rdb.execute(
            "INSERT INTO merges(platform,channel_id,live_id,session_ids,output_path,fragment_dir,status,created_at)"
            " VALUES('chzzk',?,'L9','[10]','/o','/f','running','2026')",
            ("a" * 32,),
        )
    elif stop_kind == "symlink":
        (src / "secrets" / "link.txt").symlink_to("/etc/passwd")
    rdb.commit()
    ddb.commit()
    rdb.close()
    ddb.close()

    rc = main(["convert", "--source", str(src), "--out", str(out), "--json"])
    captured = capsys.readouterr()
    assert rc == EXIT_STOP, (stop_kind, rc, captured.err)
    assert json.loads(captured.out)["stop"] is True
    assert not out.exists()


def test_convert_usage_errors(tmp_path, capsys):
    src = tmp_path / "src"
    _build_full_source(src)

    # 비어 있지 않은 출력 폴더
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "keep.txt").write_text("x", encoding="utf-8")
    assert main(["convert", "--source", str(src), "--out", str(nonempty)]) == EXIT_USAGE
    assert (nonempty / "keep.txt").read_text(encoding="utf-8") == "x"

    # 원본과 같거나 안에 있는 출력 폴더
    assert main(["convert", "--source", str(src), "--out", str(src)]) == EXIT_USAGE
    assert main(["convert", "--source", str(src), "--out", str(src / "sub")]) == EXIT_USAGE
    assert main(["convert", "--source", str(src), "--out", str(tmp_path)]) == EXIT_USAGE

    # 정리되지 않은 -wal
    (src / "recorder.sqlite3-wal").write_bytes(b"unsettled")
    assert main(["convert", "--source", str(src), "--out", str(tmp_path / "out-wal")]) == EXIT_USAGE
    capsys.readouterr()


def test_convert_cleans_up_on_mid_flight_failure(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)

    def boom(_path: Path, _data: bytes) -> None:
        raise RuntimeError("injected-disk-error")

    monkeypatch.setattr(convert, "_write_private_bytes", boom)
    rc = main(["convert", "--source", str(src), "--out", str(out)])
    capsys.readouterr()
    assert rc == EXIT_FAIL
    assert not out.exists()
    assert not list(tmp_path.glob(".splitmigrate-tmp-*"))


def test_verify_detects_tampering(tmp_path):
    src = tmp_path / "src"
    _build_full_source(src)

    # 1. 줄 하나 지우기
    out1 = tmp_path / "out1"
    convert_data_dir(src, out1)
    db = sqlite3.connect(out1 / "chzzk" / "downloads.sqlite3")
    db.execute("DELETE FROM downloads WHERE video='11111'")
    db.commit()
    db.close()
    res = verify_data_dir(src, out1)
    assert res["ok"] is False and res["checks"]["downloads_rows"] is False

    # 2. 값 하나 바꾸기
    out2 = tmp_path / "out2"
    convert_data_dir(src, out2)
    db = sqlite3.connect(out2 / "youtube" / "recorder.sqlite3")
    db.execute("UPDATE channels SET name='TAMPERED' WHERE platform='youtube'")
    db.commit()
    db.close()
    res = verify_data_dir(src, out2)
    assert res["ok"] is False and res["checks"]["recorder_rows"] is False

    # 3. 설정 키 하나 빼기
    out3 = tmp_path / "out3"
    convert_data_dir(src, out3)
    db = sqlite3.connect(out3 / "cime" / "recorder.sqlite3")
    db.execute("DELETE FROM settings WHERE key='notify_enabled'")
    db.commit()
    db.close()
    res = verify_data_dir(src, out3)
    assert res["ok"] is False and res["checks"]["settings"] is False

    # 4. 복사한 파일 한 바이트 바꾸기
    out4 = tmp_path / "out4"
    convert_data_dir(src, out4)
    target_file = out4 / "hub" / "secrets" / "account.json"
    data = bytearray(target_file.read_bytes())
    data[0] ^= 0x01
    target_file.write_bytes(bytes(data))
    res = verify_data_dir(src, out4)
    assert res["ok"] is False and res["checks"]["files"] is False


def test_old_schema_stopped_then_converted_after_app_upgrade(tmp_path, capsys):
    src = tmp_path / "src"
    out = tmp_path / "out"
    (src / "replay").mkdir(parents=True)
    (src / "secrets").mkdir()

    # 옛 녹화 DB(3판, platform 칸 없음)
    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.executescript(
        """
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version', '3');
        INSERT INTO meta VALUES('installed_at', '2025-01-01T00:00:00.000+00:00');
        CREATE TABLE channels(
            channel_id TEXT PRIMARY KEY, name TEXT NOT NULL, output_dir TEXT NOT NULL,
            quality TEXT NOT NULL, extension TEXT NOT NULL, auto_record INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        INSERT INTO channels VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','old-ch','/rec/old','best','.mp4',1,'2025-01-01T00:00:00.000+00:00');
        CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE channel_state(
            channel_id TEXT PRIMARY KEY, state TEXT NOT NULL, live_id TEXT, live_title TEXT,
            session_id INTEGER, error TEXT, error_count INTEGER NOT NULL DEFAULT 0, error_flag INTEGER NOT NULL DEFAULT 0,
            skip_live_id TEXT, finalizing INTEGER NOT NULL DEFAULT 0, last_check_at TEXT, last_check TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, live_id TEXT, title TEXT,
            source TEXT, note TEXT, time_machine_active INTEGER, pid INTEGER, started_at TEXT NOT NULL,
            ended_at TEXT, end_reason TEXT, end_detail TEXT, exit_code INTEGER, part_path TEXT, final_path TEXT,
            bytes INTEGER, media_seconds REAL, first_media_time TEXT, last_media_time TEXT, clean_exit INTEGER NOT NULL DEFAULT 0,
            finalize_status TEXT, finalize_detail TEXT, output_path TEXT, quality_label TEXT, url_refreshes INTEGER,
            finalize_retries INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE control(
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, action TEXT NOT NULL,
            created_at TEXT NOT NULL, done_at TEXT, result TEXT
        );
        """
    )
    rdb.commit()
    rdb.close()

    # 옛 다운로드 DB(1판, platform 칸 없음)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    ddb.executescript(
        """
        CREATE TABLE downloads(video TEXT, quality TEXT, title TEXT, filename TEXT, completed_at TEXT);
        INSERT INTO downloads VALUES('99999','1080p','old-vod','old.mp4','2025-01-01T00:00:00+00:00');
        PRAGMA user_version=1;
        """
    )
    ddb.commit()
    ddb.close()

    rc = main(["convert", "--source", str(src), "--out", str(out), "--json"])
    captured = capsys.readouterr()
    assert rc == EXIT_STOP
    assert any(OLD_SCHEMA_HINT in r for r in json.loads(captured.out)["stop_reasons"])
    assert not out.exists()

    # 앱의 저장소 코드로 열어 형식을 올린다(역할 없는 실행)
    up_rec = rec_store.Store(src / "recorder.sqlite3", tmp_path / "rec")
    up_rec.close()
    up_dl = dl_store.Store(src / "replay")
    up_dl.close()

    # 백업 파일(.schema*.bak)은 보관 폴더로 가고 변환·대조는 통과한다
    manifest = convert_data_dir(src, out)
    assert manifest["target_platforms"] == ["chzzk"]
    assert not (out / "youtube").exists()
    assert not (out / "cime").exists()
    assert verify_data_dir(src, out)["ok"] is True


def test_converted_dir_opens_with_real_platform_role_process(tmp_path):
    src = tmp_path / "src"
    out = tmp_path / "out"
    rec_root = tmp_path / "rec"
    logs_root = tmp_path / "logs"
    rec_root.mkdir()
    logs_root.mkdir()
    _build_full_source(src)
    convert_data_dir(src, out)

    expected = {
        "chzzk": ("a" * 32, 10),
        "youtube": ("UC1234567890abcdefghij", 20),
        "cime": ("9001", 30),
    }
    for plat, (cid, sess_id) in expected.items():
        env = _child_env(LIVE_RECORDER_ROLE="platform", LIVE_RECORDER_PLATFORM=plat)
        st_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "live_recorder",
                "--data-dir",
                str(out),
                "--record-root",
                str(rec_root),
                "--log-dir",
                str(logs_root),
                "status",
                "--json",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert st_proc.returncode == 0, (plat, st_proc.stderr)
        status = json.loads(st_proc.stdout)
        channels = status["channels"]
        assert [c["channel_id"] for c in channels] == [cid], (plat, channels)
        assert all(c["platform"] == plat for c in channels)

        # 세션 번호 보존과 설정이 플랫폼 DB에서 그대로 읽히는지 확인
        db = sqlite3.connect(out / plat / "recorder.sqlite3")
        try:
            assert db.execute("SELECT id FROM sessions").fetchall() == [(sess_id,)]
            assert json.loads(db.execute("SELECT value FROM settings WHERE key='notify_enabled'").fetchone()[0]) is True
        finally:
            db.close()


def test_chzzk_only_production_shaped_scale(tmp_path):
    src = tmp_path / "src"
    out = tmp_path / "out"
    (src / "replay").mkdir(parents=True)
    (src / "secrets").mkdir()

    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.executescript(rec_store.SCHEMA)
    rdb.execute("INSERT INTO meta(key, value) VALUES('schema_version', '5')")
    rdb.execute("INSERT INTO meta(key, value) VALUES('installed_at', '2026-01-01T00:00:00.000+00:00')")
    rdb.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('chzzk',?,'main-ch','/rec/chzzk/main','best','.mp4',1,'2026-01-01T00:00:00.000+00:00')",
        ("b" * 32,),
    )
    rdb.executemany(
        "INSERT INTO settings(key, value) VALUES(?, ?)",
        [
            ("notify_enabled", "true"),
            ("ext:enabled", json.dumps(["downloads", "replay", "youtube_video"])),
            ("ext:downloads:replay_window_rules", json.dumps([{"days": [0], "start": "00:00", "end": "06:00"}, {"days": [1], "start": "01:00", "end": "02:00", "target": "youtube:yt9"}])),
            ("platform:gate", json.dumps({"chzzk": {"scan": 60, "gap": 15}, "youtube": {"scan": 120, "gap": 30}})),
        ],
    )
    rdb.commit()
    rdb.close()

    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    ddb.executescript(
        "".join(f"CREATE TABLE {name}({cols});" for name, cols in dl_store.TABLES.items())
        + """
        CREATE TABLE requests(
            owner TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL, ids TEXT NOT NULL,
            PRIMARY KEY(owner, key));
        CREATE TABLE logs(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
            at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS records_queue ON records(kind,status);
        CREATE INDEX IF NOT EXISTS catalog_videos_month ON catalog_videos(platform,channel,month,publish_date);
        """
    )
    ddb.executemany(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES(?,?,?,?,?,?)",
        [(str(10000 + i), "1080p", f"t-{i}", f"f-{i}.mp4", "2026-12-01T00:00:00+00:00", "chzzk") for i in range(254)],
    )
    ddb.executemany(
        "INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)",
        [
            (
                f"an{i:04d}",
                "analysis",
                "admin",
                "completed",
                json.dumps({"id": f"an{i:04d}", "_urls": [f"https://chzzk.naver.com/video/{10000 + i}"], "items": [{"kind": "video", "platform": "chzzk", "url": f"https://chzzk.naver.com/video/{10000 + i}"}]}),
                "",
            )
            for i in range(26)
        ],
    )
    ddb.executemany(
        "INSERT INTO catalog_videos(channel,video,title,video_type,adult,platform) VALUES(?,?,?,?,?,?)",
        [("c1", str(20000 + i), f"cv-{i}", "VOD", 0, "chzzk") for i in range(989)],
    )
    ddb.execute("PRAGMA user_version=2")
    ddb.commit()
    ddb.close()

    # 비대상 플랫폼 파일은 hub/unclaimed로 보관되어야 한다
    (src / "secrets" / "chzzk-cookies.json").write_text("{}", encoding="utf-8")
    (src / "secrets" / "youtube-cookies.json").write_text("{}", encoding="utf-8")
    (src / "secrets" / "account.json").write_text("{}", encoding="utf-8")

    manifest = convert_data_dir(src, out)
    assert manifest["target_platforms"] == ["chzzk"]
    assert not (out / "youtube").exists()
    assert not (out / "cime").exists()
    assert manifest["downloads_rows"]["downloads"] == {"chzzk": 254}
    assert manifest["downloads_rows"]["records_analysis"] == {"chzzk": 26}
    assert manifest["downloads_rows"]["catalog_videos"] == {"chzzk": 989}
    assert (out / "hub" / "unclaimed" / "secrets" / "youtube-cookies.json").is_file()
    unclaimed = json.loads((out / "hub" / "unclaimed.json").read_text(encoding="utf-8"))
    assert unclaimed["nontarget_extensions"] == ["youtube_video"]
    assert "platform:gate" in unclaimed["settings"]
    assert "ext:downloads:replay_window_rules" in unclaimed["settings"]
    assert verify_data_dir(src, out)["ok"] is True


def test_interrupted_job_is_migrated_not_stopped(tmp_path):
    """interrupted 작업은 TERMINAL 상태이므로 멈추지 않고 failed·cancelled와 같이 옮긴다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    payload = {"id": "jint", "kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/555"}
    ddb.execute(
        "INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('jint','job','admin','interrupted',?,'chzzk')",
        (json.dumps(payload),),
    )
    ddb.commit()
    ddb.close()

    manifest = convert_data_dir(src, out)
    assert manifest["downloads_db_present"] is True
    assert verify_data_dir(src, out)["ok"] is True
    out_dl = sqlite3.connect(out / "chzzk" / "downloads.sqlite3")
    try:
        row = out_dl.execute("SELECT status, platform FROM records WHERE id='jint'").fetchone()
    finally:
        out_dl.close()
    assert row == ("interrupted", "chzzk")


@pytest.mark.parametrize("replay_dir_exists", [False, True])
def test_missing_downloads_db_preview_convert_verify(tmp_path, capsys, replay_dir_exists):
    """다운로드 DB가 없는 옛 자료 폴더(폴더째 없음 / 폴더만 있음)도 미리 보기·변환·대조가 통과한다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    (src / "secrets").mkdir()
    if replay_dir_exists:
        (src / "replay").mkdir()
        (src / "replay" / "manager.lock").write_bytes(b"")

    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.executescript(rec_store.SCHEMA)
    rdb.execute("INSERT INTO meta(key, value) VALUES('schema_version', '5')")
    rdb.execute("INSERT INTO meta(key, value) VALUES('installed_at', '2026-01-01T00:00:00.000+00:00')")
    rdb.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('chzzk',?,'only-rec','/rec/chzzk/only','best','.mp4',1,'2026-01-01T00:00:00.000+00:00')",
        ("c" * 32,),
    )
    rdb.execute("INSERT INTO settings(key, value) VALUES('notify_enabled', 'true')")
    rdb.commit()
    rdb.close()
    (src / "secrets" / "chzzk-cookies.json").write_text("{}", encoding="utf-8")
    (src / "secrets" / "account.json").write_text("{}", encoding="utf-8")
    before = _tree_snapshot(src)

    # 1. preview --downloads-db 생략
    rc_prev = main(["preview", "--recorder-db", str(src / "recorder.sqlite3")])
    prev_text = capsys.readouterr().out
    assert rc_prev == EXIT_OK
    assert "다운로드 DB 없음" in prev_text

    rc_prev_json = main(["preview", "--recorder-db", str(src / "recorder.sqlite3"), "--json"])
    prev_json = json.loads(capsys.readouterr().out)
    assert rc_prev_json == EXIT_OK
    assert prev_json["stop"] is False
    assert prev_json["downloads"]["present"] is False

    # 2. convert (글·기록에 "다운로드 DB 없음", 플랫폼 폴더에 downloads.sqlite3 미생성)
    rc_conv = main(["convert", "--source", str(src), "--out", str(out)])
    conv_text = capsys.readouterr().out
    assert rc_conv == EXIT_OK
    assert "다운로드 DB 없음" in conv_text
    assert (out / "chzzk" / "recorder.sqlite3").is_file()
    assert not (out / "chzzk" / "downloads.sqlite3").exists()
    manifest = json.loads((out / "splitmigrate.json").read_text(encoding="utf-8"))
    assert manifest["downloads_db_present"] is False
    assert manifest["source_hashes"]["downloads_db"] is None
    assert manifest["schema_versions"]["downloads"] is None
    assert manifest["downloads_rows"] == {}

    # 3. verify 통과
    rc_ver = main(["verify", "--source", str(src), "--out", str(out)])
    ver_text = capsys.readouterr().out
    assert rc_ver == EXIT_OK
    assert "다운로드 DB 없음" in ver_text
    assert _tree_snapshot(src) == before

    # 4. 출력에 엉뚱한 downloads.sqlite3가 있으면 대조가 잡는다
    (out / "chzzk" / "downloads.sqlite3").write_bytes(b"unexpected")
    res = verify_data_dir(src, out)
    assert res["ok"] is False and res["checks"]["downloads_rows"] is False


def test_missing_recorder_db_is_still_usage_error(tmp_path, capsys):
    src = tmp_path / "src"
    src.mkdir()
    rc = main(["convert", "--source", str(src), "--out", str(tmp_path / "out")])
    capsys.readouterr()
    assert rc == EXIT_USAGE
    assert not (tmp_path / "out").exists()


def test_request_with_pruned_job_id_splits_and_counts_gone_ids(tmp_path):
    """ids 일부가 정리돼 한 플랫폼만 남아도 body.items의 다른 플랫폼 항목을 나누고, 단일 요청의 사라진 ID도 빼고 센다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    # chzzk 작업이 정리된 뒤 youtube 작업 번호만 남았지만 body.items에는 chzzk와 youtube가 모두 있음
    pruned_body = {
        "analysis_id": "a1",
        "items": [
            {"url": "https://chzzk.naver.com/video/77777", "quality": "1080p", "section": None},
            {"url": SENTINEL_URL, "quality": "1080p", "section": None},
        ],
    }
    ddb.execute(
        "INSERT INTO requests(owner,key,body,ids) VALUES('admin','reqpruned01',?,?)",
        (dl_store.canonical(pruned_body), dl_store.canonical(["j2"])),
    )
    # 단일 플랫폼(chzzk) 요청에 이미 사라진 작업 번호가 섞여 있음
    single_body = {
        "analysis_id": "a1",
        "items": [{"url": "https://chzzk.naver.com/video/11111", "quality": "1080p", "section": None}],
    }
    ddb.execute(
        "INSERT INTO requests(owner,key,body,ids) VALUES('admin','reqgone001',?,?)",
        (dl_store.canonical(single_body), dl_store.canonical(["j1", "gone-chzzk-job"])),
    )
    ddb.commit()
    ddb.close()

    manifest = convert_data_dir(src, out)
    assert manifest["transforms"]["split_request_rows"] == 2  # reqkey01 + reqpruned01
    assert manifest["transforms"]["dropped_gone_request_ids"] == 1
    assert verify_data_dir(src, out)["ok"] is True

    cdb = sqlite3.connect(out / "chzzk" / "downloads.sqlite3")
    try:
        c_body, c_ids = cdb.execute("SELECT body, ids FROM requests WHERE key='reqpruned01'").fetchone()
        assert json.loads(c_ids) == []
        assert [i["url"] for i in json.loads(c_body)["items"]] == ["https://chzzk.naver.com/video/77777"]
        _, g_ids = cdb.execute("SELECT body, ids FROM requests WHERE key='reqgone001'").fetchone()
        assert json.loads(g_ids) == ["j1"]
    finally:
        cdb.close()

    ydb = sqlite3.connect(out / "youtube" / "downloads.sqlite3")
    try:
        y_body, y_ids = ydb.execute("SELECT body, ids FROM requests WHERE key='reqpruned01'").fetchone()
        assert json.loads(y_ids) == ["j2"]
        assert [i["url"] for i in json.loads(y_body)["items"]] == [SENTINEL_URL]
    finally:
        ydb.close()


def test_request_with_unknown_body_item_stops(tmp_path):
    """섞인 요청의 body.items에 주인을 모르는 항목이 있으면 버리지 않고 멈춘다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    bad_body = {
        "analysis_id": "a1",
        "items": [
            {"url": "https://chzzk.naver.com/video/11111", "quality": "1080p", "section": None},
            {"url": SENTINEL_URL, "quality": "1080p", "section": None},
            {"url": "https://example.org/unknown-video", "quality": "1080p", "section": None},
        ],
    }
    ddb.execute(
        "INSERT INTO requests(owner,key,body,ids) VALUES('admin','reqbad0001',?,?)",
        (dl_store.canonical(bad_body), dl_store.canonical(["j1", "j2"])),
    )
    ddb.commit()
    ddb.close()

    rc = main(["convert", "--source", str(src), "--out", str(out), "--json"])
    assert rc == EXIT_STOP
    assert not out.exists()


def test_analysis_with_extra_url_in_urls_splits_without_dropping(tmp_path):
    """items가 정상이어도 _urls에만 남은 다른 플랫폼 주소와 _auto 항목을 잃지 않고 나눈다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    extra_analysis = {
        "id": "a4",
        "_urls": [
            "https://chzzk.naver.com/video/33333",
            SENTINEL_URL,
            "https://ci.me/@demo/vods/444",
        ],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/33333"},
            {"kind": "youtube", "platform": "youtube", "url": SENTINEL_URL},
        ],
        "_auto": {
            "quality": "best",
            "titles": ["t-chzzk-4", "t-yt-4", "t-cime-4"],
            "targets": ["chzzk:a", "youtube:y", "cime:9001"],
        },
        "status": "failed",
    }
    ddb.execute(
        "INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('a4','analysis','admin','failed',?,'')",
        (json.dumps(extra_analysis),),
    )
    ddb.commit()
    ddb.close()

    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True
    mdb = sqlite3.connect(out / "cime" / "downloads.sqlite3")
    try:
        a4 = json.loads(mdb.execute("SELECT payload FROM records WHERE id='a4'").fetchone()[0])
    finally:
        mdb.close()
    assert a4["_urls"] == ["https://ci.me/@demo/vods/444"]
    assert a4["items"] == []
    assert a4["_auto"] == {"quality": "best", "titles": ["t-cime-4"], "targets": ["cime:9001"]}


@pytest.mark.parametrize(
    "bad_rules",
    [
        [{"days": [0], "start": "00:00", "end": "01:00", "target": "soop:123"}],
        [{"days": [0], "start": "00:00", "end": "01:00", "target": "no_colon"}],
        ["not-a-dict"],
    ],
)
def test_legacy_replay_window_rules_invalid_stops(tmp_path, bad_rules):
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.execute("DELETE FROM settings WHERE key='ext:downloads:replay_window_rules'")
    rdb.execute("INSERT INTO settings(key, value) VALUES('replay_window_rules', ?)", (json.dumps(bad_rules),))
    rdb.commit()
    rdb.close()

    rc = main(["convert", "--source", str(src), "--out", str(out), "--json"])
    assert rc == EXIT_STOP
    assert not out.exists()


@pytest.mark.parametrize("enabled_flag", [True, False])
def test_legacy_replay_enabled_matches_app_upgrade_legacy_settings(tmp_path, enabled_flag):
    """ext:enabled 없이 replay_enabled만 있는 DB의 변환 결과가 앱 upgrade_legacy_settings와 같다."""
    from live_recorder.core import extensions

    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.execute("DELETE FROM settings WHERE key='ext:enabled'")
    rdb.execute("INSERT INTO settings(key, value) VALUES('replay_enabled', ?)", (json.dumps(enabled_flag),))
    rdb.commit()
    rdb.close()

    # 앱 함수 결과
    app_db = sqlite3.connect(":memory:")
    app_db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    app_db.execute("INSERT INTO settings(key, value) VALUES('replay_enabled', ?)", (json.dumps(enabled_flag),))
    extensions.upgrade_legacy_settings(app_db, 4)
    app_enabled = json.loads(app_db.execute("SELECT value FROM settings WHERE key='ext:enabled'").fetchone()[0])
    app_db.close()

    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True

    # 플랫폼 DB들의 ext:enabled 합집합(원래 순서)이 앱 결과와 같다
    seen: list[str] = []
    for plat in ("chzzk", "youtube", "cime"):
        pdb = sqlite3.connect(out / plat / "recorder.sqlite3")
        try:
            vals = json.loads(pdb.execute("SELECT value FROM settings WHERE key='ext:enabled'").fetchone()[0])
        finally:
            pdb.close()
        for name in vals:
            if name not in seen:
                seen.append(name)
    assert seen == app_enabled


def test_verify_catches_logs_sqlite_sequence_mismatch(tmp_path):
    """다운로드 DB logs의 sqlite_sequence가 원본보다 작아지면 verify가 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)

    db = sqlite3.connect(out / "chzzk" / "downloads.sqlite3")
    db.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='logs'")
    db.commit()
    db.close()

    res = verify_data_dir(src, out)
    assert res["ok"] is False
    assert res["checks"]["downloads_rows"] is False


def test_verify_independent_catches_monkeypatched_plan_errors(tmp_path, monkeypatch):
    """_plan_*을 일부러 틀리게 해도 독립 보존·주인 검사가 누락·오배치·낱개 누락을 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)

    orig_plan_dl = convert._plan_downloads
    orig_plan_rec = convert._plan_recorder

    # 1. _plan_downloads가 downloads 한 줄을 조용히 뺀 것처럼 속임
    def drop_one_download(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        plan.per_platform["chzzk"]["downloads"].pop(0)
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", drop_one_download)
    res1 = verify_data_dir(src, out)
    assert res1["ok"] is False and res1["checks"]["downloads_rows"] is False

    # 2. _plan_downloads가 한 줄을 다른 플랫폼에 잘못 넣은 것처럼 속임
    def misroute_one_download(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        moved = plan.per_platform["chzzk"]["downloads"].pop(0)
        plan.per_platform["youtube"]["downloads"].append(moved)
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", misroute_one_download)
    res2 = verify_data_dir(src, out)
    assert res2["ok"] is False and res2["checks"]["downloads_rows"] is False

    # 3. _plan_downloads가 섞인 분석의 _urls 낱개 하나를 뺀 것처럼 속임
    def drop_one_url(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        rec_cols = plan.table_columns["records"]
        id_i, payload_i = rec_cols.index("id"), rec_cols.index("payload")
        new_recs = []
        for row in plan.per_platform["youtube"]["records"]:
            if row[id_i] == "a1":
                payload = json.loads(row[payload_i])
                payload["_urls"] = []
                lst = list(row)
                lst[payload_i] = json.dumps(payload)
                row = tuple(lst)
            new_recs.append(row)
        plan.per_platform["youtube"]["records"] = new_recs
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", drop_one_url)
    res3 = verify_data_dir(src, out)
    assert res3["ok"] is False and res3["checks"]["downloads_rows"] is False

    # 4. _plan_recorder가 채널 한 줄을 뺀 것처럼 속임
    monkeypatch.setattr(convert, "_plan_downloads", orig_plan_dl)

    def drop_one_channel(rec_db, targets):
        plan = orig_plan_rec(rec_db, targets)
        plan.per_platform["chzzk"]["channels"].pop(0)
        return plan

    monkeypatch.setattr(convert, "_plan_recorder", drop_one_channel)
    res4 = verify_data_dir(src, out)
    assert res4["ok"] is False and res4["checks"]["recorder_rows"] is False

    # 5. 실제 출력에서 _plan_* 없이도 독립 검사로 분석 낱개 누락을 잡음(변환 시점에 뺀 상황 흉내)
    monkeypatch.setattr(convert, "_plan_recorder", orig_plan_rec)
    out_tampered = tmp_path / "out_tampered"
    convert_data_dir(src, out_tampered)
    # _plan_downloads가 원본에 맞게 잘못된 기대값을 내는 상황을 시뮬레이션: 출력 DB와 plan 둘 다에서 1줄 삭제
    tdb = sqlite3.connect(out_tampered / "chzzk" / "downloads.sqlite3")
    tdb.execute("DELETE FROM downloads WHERE video='11111'")
    tdb.commit()
    tdb.close()

    def same_buggy_plan(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        vid_i = plan.table_columns["downloads"].index("video")
        plan.per_platform["chzzk"]["downloads"] = [
            r for r in plan.per_platform["chzzk"]["downloads"] if r[vid_i] != "11111"
        ]
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", same_buggy_plan)
    res5 = verify_data_dir(src, out_tampered)
    assert res5["ok"] is False and res5["checks"]["downloads_rows"] is False


def test_verify_independent_catches_buggy_plan_matching_bad_output(tmp_path, monkeypatch):
    """변환 결과와 _plan_downloads가 똑같이 틀려도(분석 _urls 낱개 누락·요청 body.items 누락·작업 오배치) 독립 검사가 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)
    orig_plan_dl = convert._plan_downloads

    # 1. 분석 _urls 낱개 하나를 출력과 plan 둘 다에서 제거
    out_url = tmp_path / "out_url"
    convert_data_dir(src, out_url)
    udb = sqlite3.connect(out_url / "youtube" / "downloads.sqlite3")
    a1 = json.loads(udb.execute("SELECT payload FROM records WHERE id='a1'").fetchone()[0])
    a1["_urls"] = []
    udb.execute("UPDATE records SET payload=? WHERE id='a1'", (convert._canonical(a1),))
    udb.commit()
    udb.close()

    def buggy_url_plan(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        rec_cols = plan.table_columns["records"]
        id_i, payload_i = rec_cols.index("id"), rec_cols.index("payload")
        new_recs = []
        for row in plan.per_platform["youtube"]["records"]:
            if row[id_i] == "a1":
                payload = json.loads(row[payload_i])
                payload["_urls"] = []
                lst = list(row)
                lst[payload_i] = convert._canonical(payload)
                row = tuple(lst)
            new_recs.append(row)
        plan.per_platform["youtube"]["records"] = new_recs
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", buggy_url_plan)
    res_url = verify_data_dir(src, out_url)
    assert res_url["ok"] is False and res_url["checks"]["downloads_rows"] is False

    # 2. 요청 body.items 낱개 하나를 출력과 plan 둘 다에서 제거
    out_req = tmp_path / "out_req"
    convert_data_dir(src, out_req)
    rdb = sqlite3.connect(out_req / "chzzk" / "downloads.sqlite3")
    rb = json.loads(rdb.execute("SELECT body FROM requests WHERE key='reqkey01'").fetchone()[0])
    rb["items"] = []
    rdb.execute("UPDATE requests SET body=? WHERE key='reqkey01'", (convert._canonical(rb),))
    rdb.commit()
    rdb.close()

    def buggy_req_plan(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        req_cols = plan.table_columns["requests"]
        key_i, body_i = req_cols.index("key"), req_cols.index("body")
        new_reqs = []
        for row in plan.per_platform["chzzk"]["requests"]:
            if row[key_i] == "reqkey01":
                body = json.loads(row[body_i])
                body["items"] = []
                lst = list(row)
                lst[body_i] = convert._canonical(body)
                row = tuple(lst)
            new_reqs.append(row)
        plan.per_platform["chzzk"]["requests"] = new_reqs
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", buggy_req_plan)
    res_req = verify_data_dir(src, out_req)
    assert res_req["ok"] is False and res_req["checks"]["downloads_rows"] is False

    # 3. 작업 줄을 출력과 plan 둘 다에서 다른 플랫폼 DB에 넣음
    out_mis = tmp_path / "out_mis"
    convert_data_dir(src, out_mis)
    src_j1 = sqlite3.connect(out_mis / "chzzk" / "downloads.sqlite3").execute(
        "SELECT id,kind,owner,status,payload,platform FROM records WHERE id='j1'"
    ).fetchone()
    c_del = sqlite3.connect(out_mis / "chzzk" / "downloads.sqlite3")
    c_del.execute("DELETE FROM records WHERE id='j1'")
    c_del.commit()
    c_del.close()
    y_ins = sqlite3.connect(out_mis / "youtube" / "downloads.sqlite3")
    y_ins.execute(
        "INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)",
        (src_j1[0], src_j1[1], src_j1[2], src_j1[3], src_j1[4], "youtube"),
    )
    y_ins.commit()
    y_ins.close()

    def buggy_mis_plan(dl_db, targets):
        plan = orig_plan_dl(dl_db, targets)
        rec_cols = plan.table_columns["records"]
        id_i, plat_i = rec_cols.index("id"), rec_cols.index("platform")
        moved = None
        kept = []
        for row in plan.per_platform["chzzk"]["records"]:
            if row[id_i] == "j1":
                lst = list(row)
                lst[plat_i] = "youtube"
                moved = tuple(lst)
            else:
                kept.append(row)
        plan.per_platform["chzzk"]["records"] = kept
        if moved is not None:
            plan.per_platform["youtube"]["records"].append(moved)
            plan.per_platform["youtube"]["records"].sort(key=lambda r: str(r[id_i]))
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", buggy_mis_plan)
    res_mis = verify_data_dir(src, out_mis)
    assert res_mis["ok"] is False and res_mis["checks"]["downloads_rows"] is False


def test_source_from_before_the_compat_columns_converts_and_verifies(tmp_path):
    """형식 판은 같지만 나중에 더한 칸이 없는 자료(옛 릴리스)도 변환·대조를 통과한다. 새 칸에 값이 생기면 잡는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    names = [(t, c) for t, c, _ in rec_store.COMPAT_COLUMNS]
    db = sqlite3.connect(src / "recorder.sqlite3")
    for table, col in names:
        db.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
    db.commit()
    db.close()
    convert_data_dir(src, out)
    res = verify_data_dir(src, out)
    assert res["ok"] is True, res
    db = sqlite3.connect(out / "chzzk" / "recorder.sqlite3")
    assert db.execute("UPDATE sessions SET archived_at='2026-01-01' WHERE id=(SELECT MIN(id) FROM sessions)").rowcount == 1
    db.commit()
    db.close()
    assert verify_data_dir(src, out)["checks"]["schema_and_integrity"] is False


def test_source_with_the_past_jobs_table_converts_without_moving_it(tmp_path):
    """지난 부분 받기 작업 표는 앱이 판을 올리지 않고 더한다. 이 표가 있는 자료도 점검·변환·대조를 통과하고, 표는 옮기지 않는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    db = sqlite3.connect(src / "recorder.sqlite3")
    db.executescript(rec_store.PAST_JOBS_SCHEMA)
    db.execute(
        "INSERT INTO past_jobs(platform,channel_id,live_id,folder,part_path,final_path,start_seq,stop_seq,stop_time,"
        "segment_seconds,created_at) VALUES('youtube','UC1234567890abcdefghij','L20','/rec/youtube/yt1','/rec/youtube/p.part',"
        "'/rec/youtube/p.mp4',0,120,'2026-12-21T00:10:00.000+00:00',5.0,'2026-12-21T00:20:00.000+00:00')"
    )
    db.commit()
    db.close()
    report = preview_all(src / "recorder.sqlite3", src / "replay" / "replay.sqlite3")
    assert report["stop"] is False and report["recorder"]["extra_tables"] == [], report["stop_reasons"]
    convert_data_dir(src, out)
    res = verify_data_dir(src, out)
    assert res["ok"] is True, res
    for plat in ("chzzk", "youtube", "cime"):
        db = sqlite3.connect(out / plat / "recorder.sqlite3")
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='past_jobs'").fetchone() is None
        db.close()


def test_verify_catches_extra_table_and_column_in_output_db(tmp_path):
    """출력 DB에 원본에 없는 여분 표나 여분 칸이 있으면 verify가 잡는다."""
    src = tmp_path / "src"
    _build_full_source(src)

    cases = [
        ("chzzk/recorder.sqlite3", "CREATE TABLE extra_rec_tbl(x TEXT)"),
        ("chzzk/recorder.sqlite3", "ALTER TABLE channels ADD COLUMN extra_col TEXT"),
        ("chzzk/downloads.sqlite3", "CREATE TABLE extra_dl_tbl(x TEXT)"),
        ("chzzk/downloads.sqlite3", "ALTER TABLE downloads ADD COLUMN extra_col TEXT"),
    ]
    for idx, (rel_db, ddl) in enumerate(cases):
        out = tmp_path / f"out_{idx}"
        convert_data_dir(src, out)
        db = sqlite3.connect(out / rel_db)
        db.execute(ddl)
        db.commit()
        db.close()
        res = verify_data_dir(src, out)
        assert res["ok"] is False, (rel_db, ddl, res)
        assert res["checks"]["schema_and_integrity"] is False, (rel_db, ddl, res)


def test_verify_catches_extra_index_trigger_view_in_output_db(tmp_path):
    """출력 DB에 원본에 없는 인덱스·트리거·뷰가 있으면 verify가 잡는다."""
    src = tmp_path / "src"
    _build_full_source(src)

    cases = [
        ("chzzk/recorder.sqlite3", "CREATE INDEX idx_extra_rec ON channels(name)"),
        ("chzzk/recorder.sqlite3", "CREATE TRIGGER trg_extra_rec AFTER INSERT ON meta BEGIN SELECT 1; END"),
        ("chzzk/recorder.sqlite3", "CREATE VIEW vw_extra_rec AS SELECT key FROM meta"),
        ("chzzk/downloads.sqlite3", "CREATE INDEX idx_extra_dl ON downloads(title)"),
        ("chzzk/downloads.sqlite3", "CREATE TRIGGER trg_extra_dl AFTER INSERT ON logs BEGIN SELECT 1; END"),
        ("chzzk/downloads.sqlite3", "CREATE VIEW vw_extra_dl AS SELECT video FROM downloads"),
    ]
    for idx, (rel_db, ddl) in enumerate(cases):
        out = tmp_path / f"out_{idx}"
        convert_data_dir(src, out)
        db = sqlite3.connect(out / rel_db)
        db.execute(ddl)
        db.commit()
        db.close()
        res = verify_data_dir(src, out)
        assert res["ok"] is False, (rel_db, ddl, res)
        assert res["checks"]["schema_and_integrity"] is False, (rel_db, ddl, res)


def test_verify_catches_extra_sqlite_internal_table(tmp_path):
    """sqlite_sequence 외의 sqlite_% 여분 표가 출력 DB에 있으면 verify가 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)

    db = sqlite3.connect(out / "chzzk" / "recorder.sqlite3")
    db.execute("ANALYZE")  # sqlite_stat1 생성
    db.commit()
    db.close()

    res = verify_data_dir(src, out)
    assert res["ok"] is False, res
    assert res["checks"]["schema_and_integrity"] is False, res


def test_verify_catches_tampered_manifest_fields(tmp_path):
    """splitmigrate.json의 모든 필드(created_at 제외)가 출력과 다르면 verify가 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)
    manifest_path = out / "splitmigrate.json"
    base = json.loads(manifest_path.read_text(encoding="utf-8"))

    # created_at만 바꾼 경우는 통과
    changed_time = dict(base)
    changed_time["created_at"] = "2099-01-01T00:00:00.000+00:00"
    manifest_path.write_text(json.dumps(changed_time, ensure_ascii=False), encoding="utf-8")
    assert verify_data_dir(src, out)["ok"] is True

    def mutate_recorder_rows(m):
        m["recorder_rows"]["channels"]["chzzk"] = 999

    def mutate_downloads_rows(m):
        m["downloads_rows"]["downloads"]["chzzk"] = 999

    def mutate_settings_routing(m):
        m["settings_routing"]["replay_legacy_dir_defaulted"] = True

    def mutate_settings_by_key(m):
        m["settings_routing"]["by_key"]["notify_enabled"] = ["chzzk"]

    def mutate_transforms(m):
        m["transforms"]["merged_download_pairs"] = 99

    def mutate_files(m):
        m["files"]["copied_counts"]["hub_secrets"] = 99

    def mutate_platform_selection(m):
        m["platform_selection"]["chzzk"] = 1

    def mutate_hub_settings_seed_keys(m):
        m["hub_settings_seed_keys"] = ["login_limit_enabled"]

    def mutate_tool_version(m):
        m["tool_version"] = 99

    def mutate_extra_key(m):
        m["unexpected_field"] = True

    def mutate_missing_key(m):
        m.pop("tool_version")

    for name, fn in (
        ("recorder_rows", mutate_recorder_rows),
        ("downloads_rows", mutate_downloads_rows),
        ("settings_routing", mutate_settings_routing),
        ("settings_by_key", mutate_settings_by_key),
        ("transforms", mutate_transforms),
        ("files", mutate_files),
        ("platform_selection", mutate_platform_selection),
        ("hub_settings_seed_keys", mutate_hub_settings_seed_keys),
        ("tool_version", mutate_tool_version),
        ("extra_key", mutate_extra_key),
        ("missing_key", mutate_missing_key),
    ):
        bad = json.loads(json.dumps(base))
        fn(bad)
        manifest_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        res = verify_data_dir(src, out)
        assert res["ok"] is False, (name, res)
        assert res["checks"]["manifest"] is False, (name, res)


def test_verify_catches_downloads_db_missing_expected_column_or_extra_object_even_if_plan_matches(tmp_path):
    """원본의 다운로드 DB 표·칸이 dl_layout.TABLES와 다르거나 출력이 다르면 verify가 잡는다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)

    # 출력 sqlite_sequence의 sessions, logs 행을 아예 지운 경우도 잡아야 한다
    rdb = sqlite3.connect(out / "chzzk" / "recorder.sqlite3")
    rdb.execute("DELETE FROM sqlite_sequence WHERE name='sessions'")
    rdb.commit()
    rdb.close()
    res_r = verify_data_dir(src, out)
    assert res_r["ok"] is False and res_r["checks"]["recorder_rows"] is False

    out2 = tmp_path / "out2"
    convert_data_dir(src, out2)
    ddb = sqlite3.connect(out2 / "chzzk" / "downloads.sqlite3")
    ddb.execute("DELETE FROM sqlite_sequence WHERE name='logs'")
    ddb.commit()
    ddb.close()
    res_d = verify_data_dir(src, out2)
    assert res_d["ok"] is False and res_d["checks"]["downloads_rows"] is False


def test_convert_cleans_staging_and_parents_on_chmod_failure(tmp_path, monkeypatch, capsys):
    """임시 폴더 또는 새로 만든 상위 폴더 권한 설정에 실패해도 아무것도 남지 않는다."""
    src = tmp_path / "src"
    _build_full_source(src)

    # 1. staging 권한 설정 실패 + 새로 만든 상위 폴더 정리
    existing = tmp_path / "existing"
    existing.mkdir()
    out1 = existing / "new_p1" / "new_p2" / "out"
    orig_chmod = os.chmod

    def fail_staging_chmod(path, mode, *args, **kwargs):
        if Path(path).name.startswith(".splitmigrate-tmp-"):
            raise PermissionError("injected-staging-chmod-error")
        return orig_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", fail_staging_chmod)
    rc1 = main(["convert", "--source", str(src), "--out", str(out1)])
    capsys.readouterr()
    assert rc1 == EXIT_FAIL
    assert existing.is_dir()
    assert not (existing / "new_p1").exists()

    # 2. 상위 폴더 권한 설정 실패 시 앞서 만든 상위 폴더도 정리
    out2 = existing / "parent_a" / "parent_b" / "out"

    def fail_parent_chmod(path, mode, *args, **kwargs):
        if Path(path).name == "parent_b":
            raise PermissionError("injected-parent-chmod-error")
        return orig_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", fail_parent_chmod)
    rc2 = main(["convert", "--source", str(src), "--out", str(out2)])
    capsys.readouterr()
    assert rc2 == EXIT_FAIL
    assert existing.is_dir()
    assert not (existing / "parent_a").exists()


def test_convert_cleans_created_parents_on_mid_flight_failure(tmp_path, monkeypatch, capsys):
    """변환 도중 실패하면 임시 폴더·출력 폴더뿐 아니라 도구가 새로 만든 상위 폴더도 지운다."""
    src = tmp_path / "src"
    _build_full_source(src)
    existing = tmp_path / "existing"
    existing.mkdir()
    out = existing / "new_top" / "new_sub" / "out"

    def boom(_path: Path, _data: bytes) -> None:
        raise RuntimeError("injected-write-error")

    monkeypatch.setattr(convert, "_write_private_bytes", boom)
    rc = main(["convert", "--source", str(src), "--out", str(out)])
    capsys.readouterr()
    assert rc == EXIT_FAIL
    assert existing.is_dir()
    assert not (existing / "new_top").exists()


def test_place_output_fallback_cleans_up_on_move_and_rmdir_failure(tmp_path, monkeypatch):
    """폴백 옮기기 중 실패하거나 마지막 rmdir이 실패해도 out에 옮긴 것과 임시 폴더가 남지 않는다."""
    src = tmp_path / "src"
    _build_full_source(src)
    orig_rename = os.rename
    orig_rmdir = Path.rmdir

    # (a) 항목별 옮기기 도중 실패
    out_a = tmp_path / "out_a"
    out_a.mkdir()
    item_renames = 0

    def fail_mid_move(src_p, dst_p):
        nonlocal item_renames
        sp, dp = Path(src_p), Path(dst_p)
        if dp == out_a and sp.name.startswith(".splitmigrate-tmp-"):
            raise OSError("EXDEV")
        if dp.parent == out_a:
            item_renames += 1
            if item_renames == 2:
                raise OSError("injected-move-error")
        return orig_rename(src_p, dst_p)

    monkeypatch.setattr(os, "rename", fail_mid_move)
    with pytest.raises(OSError, match="injected-move-error"):
        convert_data_dir(src, out_a)
    assert out_a.is_dir() and list(out_a.iterdir()) == []
    assert not list(tmp_path.glob(".splitmigrate-tmp-*"))

    # (b) 마지막 staging.rmdir() 실패
    out_b = tmp_path / "out_b"
    out_b.mkdir()

    def force_fallback(src_p, dst_p):
        sp, dp = Path(src_p), Path(dst_p)
        if dp == out_b and sp.name.startswith(".splitmigrate-tmp-"):
            raise OSError("EXDEV")
        return orig_rename(src_p, dst_p)

    def fail_staging_rmdir(self):
        if self.name.startswith(".splitmigrate-tmp-"):
            raise OSError("injected-rmdir-error")
        return orig_rmdir(self)

    monkeypatch.setattr(os, "rename", force_fallback)
    monkeypatch.setattr(Path, "rmdir", fail_staging_rmdir)
    with pytest.raises(OSError, match="injected-rmdir-error"):
        convert_data_dir(src, out_b)
    assert out_b.is_dir() and list(out_b.iterdir()) == []
    assert not list(tmp_path.glob(".splitmigrate-tmp-*"))


def test_convert_cleans_up_on_keyboard_interrupt(tmp_path, monkeypatch):
    """KeyboardInterrupt가 나도 임시 폴더·출력 폴더·새로 만든 상위 폴더가 남지 않는다."""
    src = tmp_path / "src"
    _build_full_source(src)
    existing = tmp_path / "existing"
    existing.mkdir()
    out = existing / "ki_parent" / "out"

    def interrupt(_path: Path, _data: bytes) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(convert, "_write_private_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        convert_data_dir(src, out)
    assert existing.is_dir()
    assert not (existing / "ki_parent").exists()
    assert not list(tmp_path.glob(".splitmigrate-tmp-*"))


def test_convert_out_resolves_parent_symlink_and_rejects_broken_or_self_symlink(tmp_path, capsys):
    """상위 경로의 정상 링크는 realpath로 풀어 쓰고, 끊어진·순환 링크나 --out 자체 링크는 종료 코드 2로 거부한다."""
    src = tmp_path / "src"
    _build_full_source(src)

    # 1. 정상 상위 링크 → 실제 경로에 생성되고 verify 통과
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link_parent"
    link_parent.symlink_to(real_parent)
    out_via_link = link_parent / "new_sub" / "out"
    rc_ok = main(["convert", "--source", str(src), "--out", str(out_via_link)])
    capsys.readouterr()
    assert rc_ok == EXIT_OK
    assert (real_parent / "new_sub" / "out" / "splitmigrate.json").is_file()
    assert verify_data_dir(src, out_via_link)["ok"] is True
    assert verify_data_dir(src, real_parent / "new_sub" / "out")["ok"] is True

    # 2. 끊어진 상위 링크 → 종료 코드 2
    broken = tmp_path / "broken_parent"
    broken.symlink_to(tmp_path / "does_not_exist")
    rc_broken = main(["convert", "--source", str(src), "--out", str(broken / "out")])
    capsys.readouterr()
    assert rc_broken == EXIT_USAGE

    # 3. 순환 상위 링크 → 종료 코드 2
    loop1 = tmp_path / "loop1"
    loop2 = tmp_path / "loop2"
    loop1.symlink_to(loop2)
    loop2.symlink_to(loop1)
    rc_loop = main(["convert", "--source", str(src), "--out", str(loop1 / "out")])
    capsys.readouterr()
    assert rc_loop == EXIT_USAGE

    # 4. --out 자체가 심볼릭 링크 → 종료 코드 2
    real_empty = tmp_path / "real_empty"
    real_empty.mkdir()
    out_link = tmp_path / "out_link"
    out_link.symlink_to(real_empty)
    rc_self = main(["convert", "--source", str(src), "--out", str(out_link)])
    capsys.readouterr()
    assert rc_self == EXIT_USAGE
    assert list(real_empty.iterdir()) == []

    # 5. 상위 링크가 원본 안을 가리켜 겹치는 경우 → 종료 코드 2
    link_to_src = tmp_path / "link_to_src"
    link_to_src.symlink_to(src)
    rc_overlap = main(["convert", "--source", str(src), "--out", str(link_to_src / "sub")])
    capsys.readouterr()
    assert rc_overlap == EXIT_USAGE
    assert not (src / "sub").exists()

    # 6. 상위 링크가 파일을 가리키는 경우 → 종료 코드 2
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("x", encoding="utf-8")
    link_to_file = tmp_path / "link_to_file"
    link_to_file.symlink_to(regular_file)
    rc_file_parent = main(["convert", "--source", str(src), "--out", str(link_to_file / "out")])
    capsys.readouterr()
    assert rc_file_parent == EXIT_USAGE


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_convert_and_verify_reject_nonempty_orphan_download_sidecars(tmp_path, capsys, suffix):
    """다운로드 DB 본체 없이 내용이 있는 -wal/-journal만 남은 사본은 종료 코드 2로 거부한다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    (src / "replay" / "replay.sqlite3").unlink()
    sidecar = src / "replay" / f"replay.sqlite3{suffix}"
    sidecar.write_bytes(b"leftover-data")

    rc_conv = main(["convert", "--source", str(src), "--out", str(out)])
    conv_err = capsys.readouterr().err
    assert rc_conv == EXIT_USAGE
    assert "불완전한 사본" in conv_err
    assert f"replay.sqlite3{suffix}" in conv_err
    assert not out.exists()

    out.mkdir()
    rc_ver = main(["verify", "--source", str(src), "--out", str(out)])
    ver_err = capsys.readouterr().err
    assert rc_ver == EXIT_USAGE
    assert "불완전한 사본" in ver_err
    assert f"replay.sqlite3{suffix}" in ver_err


def test_convert_keeps_empty_orphan_download_sidecars_in_unclaimed(tmp_path):
    """다운로드 DB 본체 없이 빈 옆 파일만 있으면 진행하되 hub/unclaimed와 기록에 남긴다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    (src / "replay" / "replay.sqlite3").unlink()
    for suffix in ("-wal", "-shm", "-journal"):
        (src / "replay" / f"replay.sqlite3{suffix}").write_bytes(b"")

    manifest = convert_data_dir(src, out)
    assert manifest["downloads_db_present"] is False
    for suffix in ("-wal", "-shm", "-journal"):
        assert (out / "hub" / "unclaimed" / "replay" / f"replay.sqlite3{suffix}").is_file()
    assert manifest["files"]["unclaimed_counts"]["replay"] == 3
    assert "replay/replay.sqlite3-wal" not in manifest["files"]["skipped_items"]
    assert verify_data_dir(src, out)["ok"] is True


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_convert_and_verify_report_incomplete_copy_for_orphan_recorder_sidecars(tmp_path, capsys, suffix):
    """녹화 DB 본체 없이 내용이 있는 -wal/-journal만 남은 사본도 불완전한 사본으로 종료 코드 2 거부한다."""
    src = tmp_path / "src"
    out = tmp_path / "out"
    _build_full_source(src)
    (src / "recorder.sqlite3").unlink()
    (src / f"recorder.sqlite3{suffix}").write_bytes(b"leftover-data")

    rc_conv = main(["convert", "--source", str(src), "--out", str(out)])
    conv_err = capsys.readouterr().err
    assert rc_conv == EXIT_USAGE
    assert "불완전한 사본" in conv_err
    assert f"recorder.sqlite3{suffix}" in conv_err
    assert not out.exists()

    out.mkdir()
    rc_ver = main(["verify", "--source", str(src), "--out", str(out)])
    ver_err = capsys.readouterr().err
    assert rc_ver == EXIT_USAGE
    assert "불완전한 사본" in ver_err
    assert f"recorder.sqlite3{suffix}" in ver_err


# ---- 원본이 조용한지 확인: 실행 중 잠금, 내용이 남은 옆 파일 ----


def _wal_db_left_open(path: Path) -> sqlite3.Connection:
    """WAL에 내용이 남은 SQLite DB를 만든다. 돌려준 연결을 닫기 전까지 `-wal`이 비지 않는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE t(x)")
    db.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(20)])
    assert Path(f"{path}-wal").stat().st_size > 0
    return db


def _plain_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t(x)")
    db.execute("INSERT INTO t VALUES(1)")
    db.commit()
    db.close()


def _refused_untouched(src: Path, out: Path, capsys, needle: str) -> None:
    """변환과 대조가 모두 종료 코드 2로 거부하고, 원본은 그대로이며 출력에 아무것도 만들지 않는다."""
    before = _tree_snapshot(src)
    capsys.readouterr()
    assert main(["convert", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert needle in err, err
    assert not out.exists()
    out.mkdir()
    assert main(["verify", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
    assert needle in capsys.readouterr().err
    assert not any(out.iterdir())
    out.rmdir()
    assert _tree_snapshot(src) == before


@pytest.mark.parametrize("rel", ["ext/chzzk_log_ssalmuk/watch.sqlite3", "ext/retired_ext/old.sqlite3", "vendor/tool/state.db"])
def test_convert_and_verify_refuse_extra_db_with_nonempty_wal(tmp_path, capsys, rel):
    """복사할 자리(아는 확장·모르는 확장·그 밖)의 SQLite DB에 내용이 남은 `-wal`이 있으면 멈춘다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    db = _wal_db_left_open(src / rel)
    try:
        _refused_untouched(src, out, capsys, "정리되지 않은 DB")
        err_place = rel.split("/")[1] if rel.startswith("ext/") else rel.split("/")[0]
        assert main(["convert", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
        err = capsys.readouterr().err
        assert err_place in err
        assert Path(rel).name not in err  # 파일 이름은 찍지 않는다
        assert "wal_checkpoint(TRUNCATE)" in err  # 정리 방법을 정확히 알려 준다
    finally:
        db.close()
    # 정상으로 닫으면 옆 파일이 없어지고 변환·대조가 통과한다
    assert not Path(f"{src / rel}-wal").exists()
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True


def test_convert_and_verify_refuse_extra_db_with_nonempty_journal(tmp_path, capsys):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    _plain_sqlite(src / "ext" / "chzzk_chat" / "state.sqlite3")
    (src / "ext" / "chzzk_chat" / "state.sqlite3-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"x" * 64)
    _refused_untouched(src, out, capsys, "정리되지 않은 DB")


def test_convert_refuses_orphan_wal_of_extra_db(tmp_path, capsys):
    """본체 없이 SQLite WAL만 남은 것도 불완전한 사본이다(옆 파일의 머리로 알아본다)."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    db = _wal_db_left_open(src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3")
    try:
        wal = (src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3-wal").read_bytes()
    finally:
        db.close()
    (src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3").unlink()
    (src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3-wal").write_bytes(wal)
    _refused_untouched(src, out, capsys, "정리되지 않은 DB")


def test_convert_passes_empty_wal_garbage_shm_and_non_sqlite_lookalikes(tmp_path):
    """빈 `-wal`과 `-shm`(실행 뒤 남는 찌꺼기), SQLite가 아닌 파일의 닮은 이름은 그대로 복사한다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    base = src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3"
    _plain_sqlite(base)
    Path(f"{base}-wal").write_bytes(b"")
    Path(f"{base}-shm").write_bytes(os.urandom(32768))
    notes = src / "ext" / "chzzk_log_ssalmuk" / "notes"
    notes.write_text("그냥 글", encoding="utf-8")
    Path(f"{notes}-wal").write_text("SQLite가 아닌 내용", encoding="utf-8")
    Path(f"{notes}-journal").write_text("이것도", encoding="utf-8")

    convert_data_dir(src, out)
    copied = out / "chzzk" / "ext" / "chzzk_log_ssalmuk"
    for name in ("watch.sqlite3", "watch.sqlite3-wal", "watch.sqlite3-shm", "notes", "notes-wal", "notes-journal"):
        assert _sha256(copied / name) == _sha256(base.parent / name), name
    assert verify_data_dir(src, out)["ok"] is True


@pytest.mark.parametrize("lock_rel", ["instance.lock", "replay/manager.lock"])
def test_convert_and_verify_refuse_source_with_held_lock(tmp_path, capsys, lock_rel):
    """실행 중인 인스턴스(인스턴스 잠금)나 다운로드 저장소(그 잠금)가 쥔 원본은 건드리지 않는다."""
    import fcntl

    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    lock = src / lock_rel
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("12345", encoding="utf-8")
    os.chmod(lock, 0o400)  # 읽기 전용으로만 열어 보는지

    fd = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _refused_untouched(src, out, capsys, "쓰는 프로세스가 있습니다")
        with pytest.raises(convert.SourceBusyError):
            convert_data_dir(src, out)
        with pytest.raises(convert.SourceBusyError):
            out.mkdir()
            verify_data_dir(src, out)
        out.rmdir()
    finally:
        os.close(fd)

    # 쥔 프로세스가 없으면 남아 있는 잠금 파일은 문제가 아니다. 확인한 뒤에도 다른 프로세스가 잠글 수 있다
    before = _tree_snapshot(src)
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True
    assert _tree_snapshot(src) == before
    fd = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_source_lock_names_match_app_definitions(tmp_path):
    from live_recorder.core.config import AppConfig

    cfg = AppConfig(data_dir=tmp_path / "d", record_root=tmp_path / "r")
    assert scope.platform() is None
    assert cfg.lock_path == cfg.data_dir / convert.SOURCE_LOCK_FILES[0]
    assert convert.SOURCE_LOCK_FILES[1] == f"{dl_store.STATE_DIR}/{dl_store.LOCK_NAME}"
    assert len(convert.SOURCE_LOCK_FILES) == 2


# ---- 읽지 못한 자리는 건너뛰지 않고 멈춘다 ----

_NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root는 권한 없는 폴더도 읽는다")


@_NOT_ROOT
@pytest.mark.parametrize("mode", [0o100, 0o000, 0o400])  # 목록 못 읽음 / 아무것도 못 함 / 목록은 읽되 항목 상태를 못 봄
@pytest.mark.parametrize(
    "rel,place",
    [("ext/chzzk_chat", "ext/chzzk_chat"), ("secrets", "secrets"), ("replay", "replay"), ("ext/비밀 폴더", "ext/<invalid>")],
)
def test_convert_and_verify_stop_on_unreadable_source_folder(tmp_path, capsys, mode, rel, place):
    """원본의 폴더 하나를 읽지 못하면 그 안의 파일을 빼고 옮기지도, 빠진 채로 대조를 통과시키지도 않는다."""
    src, out, good = tmp_path / "src", tmp_path / "out", tmp_path / "good"
    _build_full_source(src)
    (src / rel).mkdir(exist_ok=True)
    (src / rel / "비밀파일.json").write_text("{}", encoding="utf-8")
    convert_data_dir(src, good)  # 읽을 수 있을 때 만든 출력
    assert verify_data_dir(src, good)["ok"] is True
    folder = src / rel
    os.chmod(folder, mode)
    try:
        capsys.readouterr()
        assert main(["convert", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
        err = capsys.readouterr().err
        assert "읽지 못한 자리" in err and "원본" in err and f"자리: {place}," in err, err
        assert "비밀" not in err and "channels.json" not in err  # 자리만 적고 이름은 적지 않는다
        assert not out.exists()
        assert not list(tmp_path.glob(".splitmigrate-tmp-*"))
        assert main(["verify", "--source", str(src), "--out", str(good)]) == EXIT_USAGE
        assert "읽지 못한 자리" in capsys.readouterr().err
        with pytest.raises(convert.UnreadableError):
            verify_data_dir(src, good)
    finally:
        os.chmod(folder, 0o700)
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True


@_NOT_ROOT
def test_verify_stops_on_unreadable_output_folder(tmp_path, capsys):
    """출력의 폴더를 읽지 못하면 그 안에 예상 밖 파일이 있어도 보이지 않으므로 통과시키지 않는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    convert_data_dir(src, out)
    folder = out / "chzzk" / "ext" / "chzzk_chat"
    (folder / "extra.json").write_text("{}", encoding="utf-8")
    assert verify_data_dir(src, out)["ok"] is False  # 읽을 수 있으면 예상 밖 파일로 잡힌다
    os.chmod(folder, 0o100)
    try:
        capsys.readouterr()
        assert main(["verify", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
        err = capsys.readouterr().err
        assert "읽지 못한 자리" in err and "출력" in err, err
    finally:
        os.chmod(folder, 0o700)


@pytest.mark.parametrize("walker", ["_count_symlinks", "_walk_files"])
def test_listing_errors_are_not_skipped(tmp_path, monkeypatch, walker):
    """목록 읽기 오류를 버리지 않는다(root로 돌아도 확인되도록 목록 읽기 자체를 실패시킨다)."""
    src = tmp_path / "src"
    _build_full_source(src)
    blocked = str(src / "ext" / "chzzk_chat")
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path) == blocked:
            raise PermissionError(13, "Permission denied", blocked)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(convert.UnreadableError) as caught:
        getattr(convert, walker)(src)
    assert "ext/chzzk_chat" in str(caught.value) and "PermissionError" in str(caught.value)
    with pytest.raises(convert.UnreadableError):
        getattr(convert, walker)(src, "출력")


@_NOT_ROOT
def test_existence_checks_tell_missing_from_denied(tmp_path, monkeypatch, capsys):
    """"없음"과 "볼 수 없음"을 가린다. 볼 수 없는 다운로드 DB를 없는 것으로 보고 넘어가지 않는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    assert convert._lstat(src / "nope", src) is None
    assert convert._lstat(src / "recorder.sqlite3" / "child", src) is None  # 파일 아래 경로도 없는 것이다
    assert convert._is_regular(src / "recorder.sqlite3", src) is True
    assert convert._is_regular(src / "replay", src) is False

    os.chmod(src / "replay", 0o000)
    try:
        with pytest.raises(convert.UnreadableError) as caught:
            convert._lstat(src / "replay" / "replay.sqlite3", src)
        assert "replay" in str(caught.value) and "replay.sqlite3" not in str(caught.value)
        with pytest.raises(convert.UnreadableError):
            convert._walk_files(src / "replay" / "sub")
        with pytest.raises(convert.UnreadableError):
            convert._check_orphan_sidecars(src, src / "replay" / "replay.sqlite3", "다운로드 DB")
        # 열어 보지 못한 잠금 파일도 "쥔 프로세스 없음"으로 넘기지 않는다
        with pytest.raises(convert.UnreadableError):
            convert._check_source_not_running(src)

        # 폴더 훑기와 잠금 확인이 먼저 잡지 못한 경우에도 두 DB의 존재 판단이 스스로 멈추는지 본다
        monkeypatch.setattr(convert, "_count_symlinks", lambda *_a, **_k: 0)
        monkeypatch.setattr(convert, "_check_source_not_running", lambda _src: None)
        with pytest.raises(convert.UnreadableError):
            convert_data_dir(src, out)
        assert not out.exists()
        out.mkdir()
        with pytest.raises(convert.UnreadableError):
            verify_data_dir(src, out)
    finally:
        os.chmod(src / "replay", 0o700)


@_NOT_ROOT
def test_unreadable_extra_db_is_not_taken_for_non_sqlite(tmp_path, capsys):
    """머리를 읽지 못한 DB와 옆 파일을 "SQLite가 아님"으로 넘기지 않는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    db = _wal_db_left_open(src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3")
    try:
        wal = (src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3-wal").read_bytes()
    finally:
        db.close()
    side = src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3-wal"
    side.write_bytes(wal)
    locked = [side, src / "ext" / "chzzk_log_ssalmuk" / "watch.sqlite3"]
    for path in locked:
        os.chmod(path, 0o000)
    try:
        capsys.readouterr()
        assert main(["convert", "--source", str(src), "--out", str(out)]) == EXIT_USAGE
        err = capsys.readouterr().err
        assert "읽지 못한 자리" in err and "ext/chzzk_log_ssalmuk" in err and "watch" not in err
        assert not out.exists()
    finally:
        for path in locked:
            os.chmod(path, 0o600)


# ---- 끝나지 않은 옛 후처리 ----


def _write_postproc_jobs(root: Path, content: bytes) -> None:
    path = root / convert.POSTPROC_JOBS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _postproc_stopped(src: Path, out: Path, capsys, needle: str) -> None:
    """변환이 멈춤(종료 코드 3)으로 끝나고 아무것도 만들지 않는다."""
    capsys.readouterr()
    assert main(["convert", "--source", str(src), "--out", str(out), "--json"]) == EXIT_STOP
    stop = json.loads(capsys.readouterr().out)
    assert stop["stop"] is True and any(needle in reason for reason in stop["stop_reasons"]), stop
    assert not out.exists()


# 앱이 아는 모든 상태(클라이언트와 작업기)를 앱의 "끝난 상태" 정의로 가른다. 도구의 정의가 어긋나면 여기서 걸린다
@pytest.mark.parametrize(
    "state", sorted({*postproc_client.ACTIVE, *postproc_client.DONE, *worker_protocol.STATES})
)
def test_old_postproc_job_states_stop_exactly_when_the_app_calls_them_unfinished(tmp_path, capsys, state):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    jobs = [{"id": 1, "state": "done"}, {"id": 2, "state": state, "token": "t", "source": SENTINEL_FILENAME}]
    _write_postproc_jobs(src, json.dumps(jobs).encode())
    if state in postproc_client.DONE:
        convert_data_dir(src, out)
        assert verify_data_dir(src, out)["ok"] is True
        assert _sha256(out / "hub" / convert.POSTPROC_JOBS_REL) == _sha256(src / convert.POSTPROC_JOBS_REL)
    else:
        _postproc_stopped(src, out, capsys, "끝나지 않은 작업 1개")


@pytest.mark.parametrize(
    "jobs,count",
    [
        ([{"id": 1, "state": "queued"}, {"id": 2, "state": "paused"}, {"id": 3, "state": "failed"}], 2),
        ([{"id": 1}], 1),  # 상태가 없다
        ([{"id": 1, "state": "weird"}], 1),  # 모르는 상태
        ([{"id": 1, "state": None}], 1),
        (["done"], 1),  # 작업이 아닌 것
    ],
)
def test_old_postproc_entries_that_are_not_known_finished_stop(tmp_path, capsys, jobs, count):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    _write_postproc_jobs(src, json.dumps(jobs).encode())
    _postproc_stopped(src, out, capsys, f"끝나지 않은 작업 {count}개")


@pytest.mark.parametrize("content", [b"{broken", b'{"jobs": []}', b"null", b"\xff\xfe\x00", b"", None])
def test_old_postproc_list_that_cannot_be_read_stops(tmp_path, capsys, content):
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    if content is None:
        (src / convert.POSTPROC_JOBS_REL).mkdir(parents=True)  # 파일 자리에 폴더
    else:
        _write_postproc_jobs(src, content)
    _postproc_stopped(src, out, capsys, "해석할 수 없습니다")


def test_no_or_empty_old_postproc_list_passes(tmp_path):
    src = tmp_path / "src"
    _build_full_source(src)
    assert not (src / convert.POSTPROC_JOBS_REL).exists()
    convert_data_dir(src, tmp_path / "out-none")
    assert verify_data_dir(src, tmp_path / "out-none")["ok"] is True
    _write_postproc_jobs(src, b"[]")
    convert_data_dir(src, tmp_path / "out-empty")
    assert verify_data_dir(src, tmp_path / "out-empty")["ok"] is True


@pytest.mark.parametrize("content", [json.dumps([{"id": 1, "state": "running"}]).encode(), b"{broken"])
def test_verify_also_stops_for_unfinished_old_postproc(tmp_path, capsys, content):
    """먼저 만든 출력이 원본과 똑같이 바뀌어 있어도(파일 해시가 맞아도) 대조는 통과하지 않는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    _write_postproc_jobs(src, json.dumps([{"id": 1, "state": "done"}]).encode())
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True
    _write_postproc_jobs(src, content)
    _write_postproc_jobs(out / "hub", content)

    report = verify_data_dir(src, out)
    assert report["ok"] is False and report["target_platforms"] == []
    assert any("후처리 작업 목록" in m for m in report["mismatches"]), report["mismatches"]
    capsys.readouterr()
    assert main(["verify", "--source", str(src), "--out", str(out)]) == EXIT_STOP
    assert "후처리 작업 목록" in capsys.readouterr().out


def test_a_job_the_old_one_process_app_queued_blocks_until_it_ends(tmp_path, monkeypatch, capsys):
    """앱이 실제로 적은 작업 목록으로 본다: 넣은 작업이 대기 중이면 멈추고, 작업기가 취소를 확인한 뒤에는 옮긴다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _build_full_source(src)
    rec, queue = tmp_path / "rec", tmp_path / "queue"
    (rec / worker_protocol.STAGING_NAME).mkdir(parents=True)
    worker_protocol.ensure_dirs(queue)
    monkeypatch.setattr(postproc_client.media, "probe", lambda *_a: {**postproc_client.media.EMPTY, "duration": 60.0})
    data = (src / convert.POSTPROC_JOBS_REL).parent
    client = postproc_client.Client(
        SimpleNamespace(record_root=str(rec), ffprobe="ffprobe"), data, logging.getLogger("test.splitmigrate"), queue=queue
    )
    assert client.state_path == src / convert.POSTPROC_JOBS_REL
    (rec / "방송.mp4").write_bytes(b"source")
    job = asyncio.run(client.create({"path": "방송.mp4"}, auto=True))
    assert job["state"] in postproc_client.ACTIVE and "owner" not in job

    _postproc_stopped(src, out, capsys, "끝나지 않은 작업 1개")

    worker_protocol.write_json(
        queue / "state" / f"{job['key']}.json", {"id": job["id"], "token": job["token"], "seq": 1, "state": "canceled"}
    )
    asyncio.run(client._poll())
    assert client.jobs[0]["state"] == "canceled"
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True


# ---- 줄 순서: 앱은 작업·분석을 rowid 순서로 다루고 번호는 만든 순서와 무관하다 ----

ORDER_CHZZK_URL = "https://chzzk.naver.com/video/10"
ORDER_YT_URL = "https://www.youtube.com/watch?v=abcdefghijk"
ORDER_OWNER = "admin"


def _build_minimal_source(src: Path) -> Path:
    """빈 녹화 DB와 빈 다운로드 DB(2판)만 있는 옛 자료 폴더. 다운로드 DB 경로를 돌려준다."""
    (src / "replay").mkdir(parents=True)
    rdb = sqlite3.connect(src / "recorder.sqlite3")
    rdb.executescript(rec_store.SCHEMA)
    rdb.execute("INSERT INTO meta(key, value) VALUES('schema_version', '5')")
    rdb.commit()
    rdb.close()
    ddb = sqlite3.connect(src / "replay" / "replay.sqlite3")
    ddb.executescript(convert._downloads_schema_sql())
    ddb.execute("PRAGMA user_version=2")
    ddb.commit()
    ddb.close()
    return src / "replay" / "replay.sqlite3"


def _order_job(ident: str, platform: str = "chzzk", status: str = "failed", **more) -> tuple:
    url, kind = (ORDER_YT_URL, "youtube") if platform == "youtube" else (ORDER_CHZZK_URL, "video")
    payload = {"id": ident, "status": status, "kind": kind, "platform": platform, "url": url, **more}
    return (ident, "job", ORDER_OWNER, status, dl_store.canonical(payload), platform)


def _order_analysis(ident: str, *urls: str, status: str = "completed") -> tuple:
    kinds = {ORDER_CHZZK_URL: ("video", "chzzk"), ORDER_YT_URL: ("youtube", "youtube")}
    items = [{"kind": kinds[u][0], "platform": kinds[u][1], "url": u} for u in urls]
    payload = {"id": ident, "status": status, "_urls": list(urls), "items": items}
    return (ident, "analysis", ORDER_OWNER, status, dl_store.canonical(payload), "")


def _insert_records(db_path: Path, rows: list[tuple]) -> None:
    db = sqlite3.connect(db_path)
    db.executemany("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def _column(db_path: Path, sql: str) -> list:
    db = sqlite3.connect(db_path)
    try:
        return [r[0] for r in db.execute(sql)]
    finally:
        db.close()


def _reorder_table(db_path: Path, table: str, order: str) -> None:
    """표의 줄을 값은 그대로 두고 다른 순서로 다시 넣는다(rowid만 바뀐다)."""
    db = sqlite3.connect(db_path)
    db.execute(f"CREATE TEMP TABLE moved AS SELECT * FROM {table} ORDER BY {order}")
    db.execute(f"DELETE FROM {table}")
    db.execute(f"INSERT INTO {table} SELECT * FROM moved ORDER BY rowid")
    db.commit()
    db.close()


def _mixed_order_source(src: Path) -> Path:
    """만든 순서(rowid)와 번호 순서가 거꾸로인 작업·분석(섞인 분석 포함)과 수집 목록."""
    dl = _build_minimal_source(src)
    _insert_records(dl, [
        _order_job("f" * 32, "chzzk"),
        _order_analysis("e" * 32, ORDER_CHZZK_URL, ORDER_YT_URL),  # 섞인 분석: 두 플랫폼으로 나뉜다
        _order_job("d" * 32, "youtube"),
        _order_analysis("c" * 32, ORDER_CHZZK_URL),
        _order_job("b" * 32, "chzzk"),
        _order_job("a" * 32, "youtube"),
        _order_analysis("9" * 32, ORDER_YT_URL, ORDER_CHZZK_URL),
    ])
    db = sqlite3.connect(dl)
    db.executemany(
        "INSERT INTO catalog_videos(channel,video,title,video_type,publish_date,month,adult,platform)"
        " VALUES('ch',?,'t','VOD','2026-12-01','2026-12',0,?)",
        [("yt3", "youtube"), ("77", "chzzk"), ("yt1", "youtube"), ("yt2", "youtube"), ("12", "chzzk")],
    )
    db.commit()
    db.close()
    return dl


def test_records_and_catalog_rows_keep_the_source_row_order_on_each_platform(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _mixed_order_source(src)
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True

    by_rowid = "SELECT substr(id,1,1) FROM records ORDER BY rowid"
    assert _column(out / "chzzk" / "downloads.sqlite3", by_rowid) == ["f", "e", "c", "b", "9"]
    assert _column(out / "youtube" / "downloads.sqlite3", by_rowid) == ["e", "d", "a", "9"]
    videos = "SELECT video FROM catalog_videos ORDER BY rowid"
    assert _column(out / "youtube" / "downloads.sqlite3", videos) == ["yt3", "yt1", "yt2"]
    assert _column(out / "chzzk" / "downloads.sqlite3", videos) == ["77", "12"]
    # 앱의 수집 목록 질의도 게시 날짜가 같은 영상을 옮기기 전과 같은 순서로 보인다
    listed = ("SELECT video FROM catalog_videos WHERE platform='youtube' AND channel='ch' AND month='2026-12'"
              + dl_catalog.Collector.ORDER)
    assert _column(out / "youtube" / "downloads.sqlite3", listed) == _column(src / "replay" / "replay.sqlite3", listed)


def test_the_app_lists_and_prunes_the_same_newest_rows_after_conversion(tmp_path):
    """작업 201개·분석 200개: 앱의 목록(최근 200개)과 분석 이력 정리(최근 100개)가 옮기기 전과 같은 줄을 고른다."""
    src, out = tmp_path / "src", tmp_path / "out"
    dl = _build_minimal_source(src)
    _insert_records(dl, [_order_analysis(f"{200 - i:032x}", ORDER_CHZZK_URL) for i in range(200)])
    _insert_records(dl, [_order_job(f"{1201 - i:032x}", created_at=f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z") for i in range(201)])
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True

    def listed_and_kept(db_path: Path, name: str) -> tuple[list[str], set[str]]:
        copy = tmp_path / name  # 앱의 지우기는 사본에 돌린다
        copy.write_bytes(db_path.read_bytes())
        db = sqlite3.connect(copy)
        try:
            m = dl_mgr.ReplayManager.__new__(dl_mgr.ReplayManager)
            m.db = db
            jobs = [j["id"] for j in m.list_jobs(ORDER_OWNER)["jobs"]]
            m._prune_analyses(ORDER_OWNER)
            return jobs, {r[0] for r in db.execute("SELECT id FROM records WHERE kind='analysis'")}
        finally:
            db.close()

    before, after = listed_and_kept(dl, "before.db"), listed_and_kept(out / "chzzk" / "downloads.sqlite3", "after.db")
    assert before[0][0] == f"{1001:032x}" and len(before[0]) == 200  # 가장 나중에 만든 작업이 맨 위
    assert after[0] == before[0]
    assert len(before[1]) == 100 and f"{1:032x}" in before[1] and after[1] == before[1]


def test_the_latest_file_name_survives_the_first_start_after_conversion(tmp_path):
    """같은 영상을 두 번 받은 완료 작업이 남아 있을 때: 앱은 처음 열면서 완료 작업으로 받은 기록을 다시 채운다.
    줄 순서가 바뀌면 옛 작업의 파일 이름이 최신 것을 덮는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    dl = _build_minimal_source(src)
    _insert_records(dl, [  # 나중에 만든 작업의 번호가 더 작다
        _order_job("f" * 32, status="completed", filename="old.mp4", quality="q", title="제목",
                   completed_at="2026-12-28T00:00:00Z", updated_at="2026-12-28T00:00:00Z"),
        _order_job("a" * 32, status="completed", filename="new.mp4", quality="q", title="제목",
                   completed_at="2026-12-28T00:05:00Z", updated_at="2026-12-28T00:05:00Z"),
    ])
    db = sqlite3.connect(dl)
    db.execute("INSERT INTO downloads(video,quality,title,filename,completed_at,platform)"
               " VALUES('10','q','제목','new.mp4','2026-12-28T00:05:00Z','chzzk')")
    db.commit()
    db.close()
    convert_data_dir(src, out)
    assert verify_data_dir(src, out)["ok"] is True
    converted = out / "chzzk" / "downloads.sqlite3"
    assert _column(converted, "SELECT filename FROM downloads") == ["new.mp4"]

    def first_start(db_path: Path, name: str) -> tuple[str, str]:
        state = tmp_path / name
        root = state / "video"
        root.mkdir(parents=True)
        (root / "new.mp4").write_bytes(b"video")
        (state / "downloads.sqlite3").write_bytes(db_path.read_bytes())
        m = dl_mgr.ReplayManager(state, root, 0, db_name="downloads.sqlite3", lock_name="downloads.lock")
        try:
            return m.db.execute("SELECT filename FROM downloads").fetchone()[0], m.video_states(["10"])["10"]
        finally:
            m.store.close()

    assert first_start(dl, "before") == ("new.mp4", "downloaded")
    assert first_start(converted, "after") == ("new.mp4", "downloaded")


@pytest.mark.parametrize("table,order", [("records", "id"), ("catalog_videos", "video")])
def test_verify_catches_a_changed_row_order_in_both_checks(tmp_path, table, order):
    """값은 모두 같고 줄 순서만 바뀐 출력: 기본 대조와 독립 대조가 저마다 잡는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _mixed_order_source(src)
    convert_data_dir(src, out)
    _reorder_table(out / "youtube" / "downloads.sqlite3", table, order)
    report = verify_data_dir(src, out)
    assert report["ok"] is False and report["checks"]["downloads_rows"] is False
    assert f"youtube 다운로드 DB {table} 표의 줄 순서가 원본과 다릅니다" in report["mismatches"]
    assert f"독립 검사: youtube {table} 표의 줄 순서가 원본과 다릅니다" in report["mismatches"]
    assert all("chzzk" not in m for m in report["mismatches"]), report["mismatches"]


@pytest.mark.parametrize("table,key", [("records", "id"), ("catalog_videos", "video")])
def test_verify_independent_catches_a_plan_that_reorders_rows(tmp_path, monkeypatch, table, key):
    """계획 함수가 줄을 번호 순서로 넣는 잘못(고치기 전 동작)을 변환과 대조가 함께 써도 독립 대조가 잡는다."""
    src, out = tmp_path / "src", tmp_path / "out"
    _mixed_order_source(src)
    real_plan = convert._plan_downloads

    def id_ordered_plan(dl_db, targets):
        plan = real_plan(dl_db, targets)
        at = plan.table_columns[table].index(key)
        for plat in targets:
            plan.per_platform[plat][table].sort(key=lambda row: str(row[at]))
        return plan

    monkeypatch.setattr(convert, "_plan_downloads", id_ordered_plan)
    convert_data_dir(src, out)
    report = verify_data_dir(src, out)
    assert report["ok"] is False
    assert [m for m in report["mismatches"] if "줄 순서" in m] == [
        f"독립 검사: {plat} {table} 표의 줄 순서가 원본과 다릅니다" for plat in ("chzzk", "youtube")
    ]
