"""splitmigrate.preview 읽기 전용 미리 보기 및 CLI 시험."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from live_recorder.core import store as rec_store
from live_recorder.downloads import store as dl_store
from live_recorder.splitmigrate import EXIT_OK, EXIT_STOP, preview_all
from live_recorder.splitmigrate import preview as preview_mod
from live_recorder.splitmigrate.preview import main

SENTINEL_URL = "https://www.youtube.com/watch?v=SECRETVID01"
SENTINEL_TITLE = "비밀영상제목_LEAK_CHECK"
SENTINEL_FILENAME = "비밀파일명_LEAK_CHECK.mp4"
SENTINEL_COOKIE = "SECRET_COOKIE_TOKEN_VALUE"
SENTINEL_CHANNEL = "비밀채널명_LEAK_CHECK"


def _create_recorder_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(rec_store.SCHEMA)
    db.execute("INSERT INTO meta(key, value) VALUES('schema_version', '5')")
    db.execute("INSERT INTO meta(key, value) VALUES('installed_at', '2026-01-01T00:00:00+00:00')")
    db.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('chzzk','ch1',?,'/rec/chzzk/ch1','best','.mp4',1,'2026-01-01T00:00:00+00:00')",
        (SENTINEL_CHANNEL,),
    )
    db.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('youtube','yt1','yt','/rec/youtube/yt1','best','.mp4',1,'2026-01-01T00:00:00+00:00')"
    )
    db.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('cime','cm1','cm','/rec/cime/cm1','best','.mp4',1,'2026-01-01T00:00:00+00:00')"
    )
    db.execute(
        "INSERT INTO channel_state(platform,channel_id,state,updated_at)"
        " VALUES('chzzk','ch1','watching','2026-12-25T00:00:00+00:00')"
    )
    db.execute(
        "INSERT INTO sessions(platform,channel_id,started_at,final_path)"
        " VALUES('youtube','yt1','2026-12-25T00:00:00+00:00',?)",
        (SENTINEL_FILENAME,),
    )
    db.execute(
        "INSERT INTO control(platform,channel_id,action,created_at)"
        " VALUES('chzzk','ch1','start','2026-12-25T00:00:00+00:00')"
    )
    db.execute(
        "INSERT INTO merges(platform,channel_id,live_id,session_ids,output_path,fragment_dir,status,created_at)"
        " VALUES('cime','cm1','L1','[1]',?,'/frag','done','2026-12-25T00:00:00+00:00')",
        (SENTINEL_FILENAME,),
    )
    settings_rows = [
        ("notify_enabled", json.dumps(True)),
        ("filename_pattern", json.dumps("[{date}] {title}")),
        ("check_interval", json.dumps(60)),
        ("platform:gate", json.dumps({"chzzk": {"scan": 60, "gap": 15}})),
        ("platform:enabled", json.dumps(["youtube", "cime"])),
        ("platform:disabled", json.dumps([])),
        ("ext:enabled", json.dumps(["downloads", "replay", "youtube_video", "reencode"])),
        ("ext:downloads:replay_dir", json.dumps("replay")),
        (
            "ext:downloads:replay_window_rules",
            json.dumps([
                {"days": [0], "start": "00:00", "end": "06:00"},
                {"days": [1], "start": "01:00", "end": "05:00", "target": f"chzzk:{SENTINEL_CHANNEL}"},
                {"days": [2], "start": "01:00", "end": "05:00", "target": "youtube:yt1"},
            ]),
        ),
        ("ext:youtube_video:youtube_video_codec", json.dumps("vp9")),
        ("replay_paused", json.dumps(False)),  # 옛 이름
    ]
    db.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", settings_rows)
    db.commit()
    db.close()


def _create_downloads_db(path: Path, *, user_version: int = 2, wal: bool = False) -> None:
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        "".join(f"CREATE TABLE {name}({cols});" for name, cols in dl_store.TABLES.items())
        + """
        CREATE TABLE requests(
            owner TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL, ids TEXT NOT NULL,
            PRIMARY KEY(owner, key));
        CREATE TABLE logs(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
            at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
        """
    )
    db.executemany(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES(?,?,?,?,?,?)",
        [
            ("12345", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "chzzk"),
            ("clip:CLIP1", "720p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "chzzk"),
            ("youtube:SECRETVID01", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "chzzk"),
            ("youtube:SECRETVID01", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "youtube"),
            ("cime:vod:77", "1080p", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "chzzk"),
            ("cime:clip:88", "clip", SENTINEL_TITLE, SENTINEL_FILENAME, "2026-12-25T00:00:00+00:00", "cime"),
        ],
    )
    job_rows = [
        ("j1", "cancelled", "chzzk", {"id": "j1", "kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/12345", "title": SENTINEL_TITLE, "filename": None, "cookie": SENTINEL_COOKIE}),
        ("j2", "failed", "chzzk", {"id": "j2", "kind": "youtube", "platform": "youtube", "url": SENTINEL_URL, "title": SENTINEL_TITLE, "filename": None}),
        ("j3", "paused", "chzzk", {"id": "j3", "kind": "cime_vod", "platform": "cime", "url": "https://ci.me/@h/vods/77", "title": SENTINEL_TITLE, "filename": None}),
        ("j4", "interrupted", "cime", {"id": "j4", "kind": "cime_clip", "platform": "cime", "url": "https://ci.me/clips/88", "title": SENTINEL_TITLE, "filename": None}),
    ]
    for jid, status, plat, payload in job_rows:
        db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", (jid, "job", "admin", status, json.dumps(payload), plat))

    mixed_analysis = {
        "id": "a1",
        "_urls": ["https://chzzk.naver.com/video/12345", SENTINEL_URL, "https://ci.me/clips/88"],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/12345", "title": SENTINEL_TITLE},
            {"kind": "youtube", "platform": "youtube", "url": SENTINEL_URL, "title": SENTINEL_TITLE},
            {"kind": "cime_clip", "platform": "cime", "url": "https://ci.me/clips/88", "title": SENTINEL_TITLE},
        ],
    }
    unfinished_analysis = {"id": "a2", "_urls": [SENTINEL_URL], "items": []}
    db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", ("a1", "analysis", "admin", "completed", json.dumps(mixed_analysis), ""))
    db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", ("a2", "analysis", "admin", "running", json.dumps(unfinished_analysis), ""))

    db.execute("INSERT INTO requests(owner,key,body,ids) VALUES(?,?,?,?)", ("admin", "req1", json.dumps({"items": [{"url": SENTINEL_URL}]}), json.dumps(["j1", "j2", "j3"])))
    db.executemany(
        "INSERT INTO logs(job,at,level,message) VALUES(?,?,?,?)",
        [
            ("j1", "2026-12-25T00:00:00+00:00", "info", SENTINEL_TITLE),
            ("j2", "2026-12-25T00:00:01+00:00", "info", SENTINEL_COOKIE),
            ("gone-job", "2026-12-25T00:00:02+00:00", "info", SENTINEL_FILENAME),
        ],
    )
    db.execute("INSERT INTO catalog_videos(channel,video,title,video_type,adult,platform) VALUES('c1','1',?,'VOD',0,'chzzk')", (SENTINEL_TITLE,))
    db.execute("INSERT INTO catalog_channels(channel,status,mode,platform) VALUES('c1','done','full','chzzk')")
    db.execute("INSERT INTO replay_channels(channel,name,added_at,platform) VALUES('c1',?,'2026','cime')", (SENTINEL_CHANNEL,))
    db.execute("INSERT INTO replay_channels_removed(channel,removed_at,platform) VALUES('c2','2026','cime')")
    db.execute(f"PRAGMA user_version={user_version}")
    db.commit()
    if wal:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_preview_clean_readonly_and_no_sensitive_output(tmp_path, capsys):
    rec_db = tmp_path / "rec #1.sqlite3"
    dl_db = tmp_path / "dl ?2.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db, user_version=2, wal=True)
    # WAL 파일 없이 단일 사본만 있는 상태를 흉내낸다
    for suffix in ("-wal", "-shm"):
        Path(f"{dl_db}{suffix}").unlink(missing_ok=True)

    before_files = sorted(p.name for p in tmp_path.iterdir())
    before_hashes = {rec_db.name: _sha256(rec_db), dl_db.name: _sha256(dl_db)}

    # 사람용 출력
    rc_text = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db)])
    text_out = capsys.readouterr().out
    assert rc_text == EXIT_OK

    # JSON 출력
    rc_json = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db), "--json"])
    json_out = capsys.readouterr().out
    assert rc_json == EXIT_OK

    report = json.loads(json_out)
    assert report["stop"] is False
    assert report["recorder"]["tables"]["channels"]["by_platform"] == {"chzzk": 1, "cime": 1, "youtube": 1}
    assert report["recorder"]["tables"]["control"]["pending"] == 1
    assert report["recorder"]["settings"]["by_category"] == {
        "hub": 1,
        "replicate": 1,
        "split": 2,
        "extension_owner": 2,
        "special": 4,
        "legacy": 1,
        "unknown": 0,
    }
    assert report["recorder"]["settings"]["ext_enabled_by_owner"] == {"chzzk": 1, "downloads": 1, "hub": 1, "youtube": 1}
    assert report["recorder"]["settings"]["replay_window_rules_by_platform"] == {"chzzk": 1, "global": 1, "youtube": 1}
    assert report["downloads"]["downloads_merge_pairs"] == 1
    assert report["downloads"]["mixed_rows"] == 2
    assert report["downloads"]["orphan_log_rows"] == 1
    assert report["downloads"]["orphan_log_jobs"] == 1
    assert report["downloads"]["tables"]["records_job"]["by_verdict"] == {"ok": 2, "stale": 2}
    assert report["downloads"]["tables"]["records_analysis"]["by_verdict"] == {"mixed": 1, "stale": 1}

    # 민감 값이 출력에 없어야 한다
    for output in (text_out, json_out):
        for secret in (SENTINEL_URL, SENTINEL_TITLE, SENTINEL_FILENAME, SENTINEL_COOKIE, SENTINEL_CHANNEL):
            assert secret not in output

    # 원본 불변 & 임시 파일 없음
    assert sorted(p.name for p in tmp_path.iterdir()) == before_files
    assert _sha256(rec_db) == before_hashes[rec_db.name]
    assert _sha256(dl_db) == before_hashes[dl_db.name]


def test_preview_stop_reasons_exit_code_3(tmp_path, capsys):
    rec_db = tmp_path / "recorder.sqlite3"
    dl_db = tmp_path / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db)

    # 녹화 DB: 모르는 설정 키, 빈 플랫폼 채널, 모르는 플랫폼 세션, 모르는 확장
    rdb = sqlite3.connect(rec_db)
    rdb.execute("INSERT INTO settings(key, value) VALUES('unknown_custom_key', '1')")
    rdb.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('ext:enabled', ?)", (json.dumps(["downloads", "mystery_ext"]),))
    rdb.execute(
        "INSERT INTO channels(platform,channel_id,name,output_dir,quality,extension,auto_record,created_at)"
        " VALUES('','empty1','n','/rec','best','.mp4',1,'2026')"
    )
    rdb.execute(
        "INSERT INTO sessions(platform,channel_id,started_at)"
        " VALUES('twitch','t1','2026')"
    )
    rdb.commit()
    rdb.close()

    # 다운로드 DB: 모르는 열쇠, 어긋난 작업, 합칠 수 없는 겹침
    ddb = sqlite3.connect(dl_db)
    ddb.execute(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES('soop:123','1080p',?,'f','2026','chzzk')",
        (SENTINEL_TITLE,),
    )
    ddb.execute(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES('cime:vod:77','1080p','t','f','2026','')"
    )
    bad_job = {"id": "jbad", "kind": "video", "platform": "youtube", "url": "https://chzzk.naver.com/video/99", "title": SENTINEL_TITLE}
    ddb.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES('jbad','job','admin','failed',?,'chzzk')", (json.dumps(bad_job),))
    ddb.commit()
    ddb.close()

    rc = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db), "--json"])
    out = capsys.readouterr().out
    assert rc == EXIT_STOP
    report = json.loads(out)
    assert report["stop"] is True
    assert "unknown_custom_key" in report["recorder"]["settings"]["unknown_keys"]
    assert "mystery_ext" in report["recorder"]["settings"]["unknown_extensions"]
    assert not any("확장" in r for r in report["stop_reasons"])
    assert report["recorder"]["tables"]["channels"]["empty_platform"] == 1
    assert report["recorder"]["tables"]["sessions"]["unknown_platform"] == 1
    assert report["downloads"]["downloads_merge_stop_pairs"] == 1
    assert report["downloads"]["tables"]["downloads"]["by_verdict"]["unknown"] == 1
    assert report["downloads"]["tables"]["records_job"]["by_verdict"]["conflict"] == 1
    assert SENTINEL_TITLE not in out
    assert SENTINEL_COOKIE not in out


def test_preview_stops_on_old_and_unknown_downloads_schema_version(tmp_path, capsys):
    rec_db = tmp_path / "recorder.sqlite3"
    _create_recorder_db(rec_db)

    # 형식 1판(platform 열 없는 옛 표)
    v1_db = tmp_path / "v1.sqlite3"
    conn = sqlite3.connect(v1_db)
    conn.execute("CREATE TABLE downloads(video TEXT, quality TEXT, title TEXT, filename TEXT, completed_at TEXT)")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    report_v1 = preview_all(rec_db, v1_db)
    assert report_v1["stop"] is True
    assert report_v1["downloads"]["schema_version"] == 1
    assert report_v1["downloads"]["schema_ok"] is False
    assert any("먼저 앱으로 열어 형식을 올려야 합니다" in r for r in report_v1["stop_reasons"])

    rc_v1 = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(v1_db)])
    assert rc_v1 == EXIT_STOP
    assert "먼저 앱으로 열어 형식을 올려야 합니다" in capsys.readouterr().out

    # 모르는 판(user_version=99)
    v99_db = tmp_path / "v99.sqlite3"
    _create_downloads_db(v99_db, user_version=99)
    report_v99 = preview_all(rec_db, v99_db)
    assert report_v99["stop"] is True
    assert report_v99["downloads"]["schema_version"] == 99
    assert report_v99["downloads"]["schema_ok"] is False
    assert any("도구를 새 판으로 올려야 합니다" in r for r in report_v99["stop_reasons"])
    assert not any("먼저 앱으로 열어" in r for r in report_v99["stop_reasons"])


def test_known_schema_versions_match_the_app():
    assert preview_mod.RECORDER_SCHEMA_VERSION == rec_store.SCHEMA_VERSION
    assert preview_mod.DOWNLOADS_SCHEMA_VERSION == dl_store.SCHEMA_VERSION


def test_preview_stops_on_old_and_unknown_recorder_schema_version(tmp_path):
    dl_db = tmp_path / "downloads.sqlite3"
    _create_downloads_db(dl_db)
    for version, phrase in (("4", "먼저 앱으로 열어 형식을 올려야 합니다"), ("99", "도구를 새 판으로 올려야 합니다"), ("x", "형식 판을 읽지 못했습니다")):
        rec_db = tmp_path / f"rec-{version}.sqlite3"
        _create_recorder_db(rec_db)
        conn = sqlite3.connect(rec_db)
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (version,))
        conn.commit()
        conn.close()
        report = preview_all(rec_db, dl_db)
        assert report["stop"] is True
        assert report["recorder"]["schema_ok"] is False
        assert any(phrase in r and "녹화 DB" in r for r in report["stop_reasons"]), version


def _snapshot(folder: Path) -> dict[str, tuple[str, int]]:
    return {p.name: (_sha256(p), p.stat().st_mtime_ns) for p in sorted(folder.iterdir())}


def test_preview_does_not_touch_leftover_sidecar_files(tmp_path):
    """앱이 정상 종료한 뒤 남은 빈 -wal과 -shm이 옆에 있어도 어떤 파일도 고치거나 만들지 않는다."""
    src = tmp_path / "src"
    src.mkdir()
    rec_db = src / "recorder.sqlite3"
    dl_db = src / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db, wal=True)
    for db_path in (rec_db, dl_db):
        Path(f"{db_path}-wal").write_bytes(b"")
        Path(f"{db_path}-shm").write_bytes(b"\0" * 32768)
    before = _snapshot(src)

    report = preview_all(rec_db, dl_db)

    assert report["stop"] is False
    assert _snapshot(src) == before


def test_preview_refuses_copy_with_unsettled_wal(tmp_path, capsys):
    """-wal에 내용이 남은 사본은 본체만 읽으면 옛 내용이므로 읽지 않고 돌려보낸다."""
    live = tmp_path / "live"
    live.mkdir()
    live_db = live / "downloads.sqlite3"
    _create_downloads_db(live_db, wal=True)
    writer = sqlite3.connect(live_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO replay_channels(channel,name,added_at,platform) VALUES('late','n','2026','chzzk')")
        writer.commit()
        src = tmp_path / "src"
        src.mkdir()
        rec_db = src / "recorder.sqlite3"
        dl_db = src / "downloads.sqlite3"
        _create_recorder_db(rec_db)
        dl_db.write_bytes(live_db.read_bytes())
        wal_bytes = Path(f"{live_db}-wal").read_bytes()
        assert wal_bytes
        Path(f"{dl_db}-wal").write_bytes(wal_bytes)
    finally:
        writer.close()
    before = _snapshot(src)

    rc = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db)])
    captured = capsys.readouterr()

    assert rc == preview_mod.EXIT_USAGE
    assert "정리되지 않은 DB 사본" in captured.err
    assert captured.out == ""
    assert _snapshot(src) == before


def test_preview_refuses_copy_with_leftover_journal(tmp_path, capsys):
    """본체 옆에 내용이 있는 -journal이 남은 사본은 끝나지 않은 쓰기가 있었다는 뜻이라 읽지 않고 돌려보낸다. 빈 -journal은 받는다."""
    src = tmp_path / "src"
    src.mkdir()
    rec_db = src / "recorder.sqlite3"
    dl_db = src / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db)
    journal = Path(f"{rec_db}-journal")
    journal.write_bytes(b"")
    assert main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db)]) in (0, preview_mod.EXIT_STOP)
    capsys.readouterr()
    journal.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 504)
    before = _snapshot(src)

    rc = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db)])
    captured = capsys.readouterr()

    assert rc == preview_mod.EXIT_USAGE
    assert "정리되지 않은 DB 사본" in captured.err and "-journal" in captured.err
    assert captured.out == ""
    assert _snapshot(src) == before


def test_preview_refuses_symlink_db_with_unsettled_wal_beside_target(tmp_path, capsys):
    """DB 파일 자체가 심볼릭 링크일 때 실제 대상 옆의 -wal에 내용이 남아 있으면 거부한다."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    rec_db = real_dir / "recorder.sqlite3"
    dl_db = real_dir / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db, wal=True)
    Path(f"{dl_db}-wal").write_bytes(b"unsettled-wal-bytes")

    link_dir = tmp_path / "links"
    link_dir.mkdir()
    dl_link = link_dir / "downloads.sqlite3"
    dl_link.symlink_to(dl_db)
    assert not Path(f"{dl_link}-wal").exists()

    before_real = _snapshot(real_dir)
    rc = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_link)])
    captured = capsys.readouterr()

    assert rc == preview_mod.EXIT_USAGE
    assert "정리되지 않은 DB 사본" in captured.err
    assert captured.out == ""
    assert _snapshot(real_dir) == before_real


def test_preview_warnings_do_not_stop(tmp_path, capsys):
    """처리 전 요청, 모르는 확장 이름, 주인 없는 로그는 주의로만 알리고 통과시킨다."""
    rec_db = tmp_path / "recorder.sqlite3"
    dl_db = tmp_path / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db)
    rdb = sqlite3.connect(rec_db)
    rdb.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('ext:enabled', ?)", (json.dumps(["downloads", "mystery_ext", "Bad Name!"]),))
    rdb.commit()
    rdb.close()

    rc = main(["preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db)])
    out = capsys.readouterr().out
    report = preview_all(rec_db, dl_db)

    assert rc == EXIT_OK
    assert report["stop"] is False
    assert report["recorder"]["settings"]["unknown_extensions"] == ["<invalid>", "mystery_ext"]
    joined = "\n".join(report["warnings"])
    assert "처리 전 요청 1개" in joined
    assert "모르는 확장 이름 2개" in joined
    assert "주인 작업이 없는 줄 1개" in joined
    assert "[주의] 3건" in out
    assert "Bad Name!" not in out


def test_preview_stops_on_tables_and_keys_it_does_not_know(tmp_path):
    rec_db = tmp_path / "recorder.sqlite3"
    dl_db = tmp_path / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db)
    rdb = sqlite3.connect(rec_db)
    rdb.execute("CREATE TABLE later_feature(x)")
    rdb.execute("INSERT INTO settings(key, value) VALUES(?, '1')", (f"weird key {SENTINEL_TITLE}",))
    rdb.commit()
    rdb.close()
    ddb = sqlite3.connect(dl_db)
    ddb.execute(f'CREATE TABLE "{SENTINEL_TITLE}"(x)')
    ddb.commit()
    ddb.close()

    report = preview_all(rec_db, dl_db)

    assert report["stop"] is True
    assert report["recorder"]["extra_tables"] == ["later_feature"]
    assert report["downloads"]["extra_tables"] == ["<invalid>"]
    assert report["recorder"]["settings"]["unknown_keys"] == ["<invalid>"]
    assert any("녹화 DB에 이 도구가 모르는 표 1개" in r for r in report["stop_reasons"])
    assert any("다운로드 DB에 이 도구가 모르는 표 1개" in r for r in report["stop_reasons"])
    assert SENTINEL_TITLE not in json.dumps(report, ensure_ascii=False)


def test_module_entrypoint_exit_code(tmp_path):
    rec_db = tmp_path / "recorder.sqlite3"
    dl_db = tmp_path / "downloads.sqlite3"
    _create_recorder_db(rec_db)
    _create_downloads_db(dl_db)
    proc = subprocess.run(
        [sys.executable, "-m", "live_recorder.splitmigrate", "preview", "--recorder-db", str(rec_db), "--downloads-db", str(dl_db), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == EXIT_OK, proc.stderr
    assert json.loads(proc.stdout)["stop"] is False


def test_preview_checks_legacy_replay_window_rules(tmp_path):
    """옛 이름 replay_window_rules에도 현재 키와 같은 검사를 적용한다."""
    dl_db = tmp_path / "downloads.sqlite3"
    _create_downloads_db(dl_db)
    for bad_rules in (
        [{"days": [0], "start": "00:00", "end": "01:00", "target": "soop:123"}],
        [{"days": [0], "start": "00:00", "end": "01:00", "target": "no_colon"}],
        ["not-a-dict"],
    ):
        rec_db = tmp_path / f"rec-{abs(hash(str(bad_rules)))}.sqlite3"
        _create_recorder_db(rec_db)
        rdb = sqlite3.connect(rec_db)
        rdb.execute("DELETE FROM settings WHERE key='ext:downloads:replay_window_rules'")
        rdb.execute("INSERT INTO settings(key, value) VALUES('replay_window_rules', ?)", (json.dumps(bad_rules),))
        rdb.commit()
        rdb.close()
        report = preview_all(rec_db, dl_db)
        assert report["stop"] is True, bad_rules
        assert any("시간대 규칙" in r for r in report["stop_reasons"]), (bad_rules, report["stop_reasons"])

