"""기본 플랫폼 걷어내기: 옛 자료 해석, 저장소 거부, 명시적 INSERT, all 거부."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder.instance import scope

ROOT = Path(__file__).resolve().parents[2]


def _run_py(code: str, *args: str) -> None:
    run = subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr


def _make_v3_recorder_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '3');
        CREATE TABLE channels (
            channel_id TEXT PRIMARY KEY, name TEXT NOT NULL, output_dir TEXT NOT NULL,
            quality TEXT NOT NULL, extension TEXT NOT NULL, auto_record INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE channel_state (
            channel_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, started_at TEXT NOT NULL
        );
        CREATE TABLE control (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, action TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO channels VALUES ('legacy_ch', '옛채널', '/tmp/legacy', 'best', '.mp4', 1, '2026-01-01T00:00:00+00:00');
        INSERT INTO sessions (channel_id, started_at) VALUES ('legacy_ch', '2026-01-01T00:00:00+00:00');
    """)
    db.commit()
    db.close()


def _make_v1_downloads_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE records (id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE downloads (video TEXT NOT NULL, quality TEXT NOT NULL, title TEXT NOT NULL, filename TEXT NOT NULL,
                                completed_at TEXT NOT NULL, PRIMARY KEY(video, quality));
        INSERT INTO downloads VALUES ('12345', '1080p', '옛 다시보기', 'old.mp4', '2026-01-01T00:00:00+00:00');
    """)
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()


@pytest.mark.parametrize("role_platform", ["youtube", "cime"])
def test_non_chzzk_platform_role_refuses_legacy_dbs_without_touching_files(tmp_path, role_platform):
    """치지직 외 플랫폼 역할은 플랫폼 열이 없는 옛 저장소(녹화 v3, 다운로드 v1)를 건드리지 않고 거부한다."""
    rec_db = tmp_path / "recorder.sqlite3"
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    dl_db = dl_dir / "downloads.sqlite3"
    _make_v3_recorder_db(rec_db)
    _make_v1_downloads_db(dl_db)
    rec_sha = hashlib.sha256(rec_db.read_bytes()).hexdigest()
    dl_sha = hashlib.sha256(dl_db.read_bytes()).hexdigest()
    before_root = sorted(p.name for p in tmp_path.iterdir())
    before_dl = sorted(p.name for p in dl_dir.iterdir())

    _run_py(
        """
import sys
from pathlib import Path
from live_recorder.core import store as st
from live_recorder.downloads import store as dl_store
from live_recorder.instance import scope

pid, rec_db, dl_dir = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
scope.initialize(pid)

try:
    st.Store(rec_db, rec_db.parent / "rec")
except st.StoreError as e:
    assert "플랫폼 열이 없는 옛 저장소" in str(e) and pid in str(e), e
else:
    raise AssertionError("v3 recorder DB must be refused")

try:
    dl_store.Store(dl_dir, db_name="downloads.sqlite3", lock_name="downloads.lock")
except dl_store.MigrationError as e:
    assert "플랫폼 열이 없는 옛 다운로드 저장소" in str(e) and pid in str(e), e
else:
    raise AssertionError("v1 downloads DB must be refused")
""",
        role_platform, str(rec_db), str(dl_dir),
    )

    assert hashlib.sha256(rec_db.read_bytes()).hexdigest() == rec_sha
    assert hashlib.sha256(dl_db.read_bytes()).hexdigest() == dl_sha
    assert sorted(p.name for p in tmp_path.iterdir()) == before_root
    # downloads.lock은 파일 열기 잠금용으로 생길 수 있지만 백업/WAL/SHM은 생기면 안 된다
    assert not [n for n in (p.name for p in dl_dir.iterdir()) if n.endswith((".bak", "-wal", "-shm"))]
    assert set(before_dl) <= {p.name for p in dl_dir.iterdir()}


def test_chzzk_platform_role_still_migrates_legacy_dbs_as_chzzk(tmp_path):
    """치지직 플랫폼 역할에서는 옛 저장소를 기존 규칙대로 치지직으로 옮긴다."""
    rec_db = tmp_path / "recorder.sqlite3"
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    _make_v3_recorder_db(rec_db)
    _make_v1_downloads_db(dl_dir / "downloads.sqlite3")

    _run_py(
        """
import sys
from pathlib import Path
from live_recorder.core import store as st
from live_recorder.downloads import store as dl_store
from live_recorder.instance import scope

rec_db, dl_dir = Path(sys.argv[1]), Path(sys.argv[2])
scope.initialize("chzzk")
s = st.Store(rec_db, rec_db.parent / "rec")
try:
    assert s.list_channels()[0].platform == "chzzk"
    assert s.list_sessions()[0]["platform"] == "chzzk"
finally:
    s.close()
d = dl_store.Store(dl_dir, db_name="downloads.sqlite3", lock_name="downloads.lock")
try:
    row = d.db.execute("SELECT platform, video FROM downloads").fetchone()
    assert tuple(row) == ("chzzk", "12345"), tuple(row)
finally:
    d.close()
""",
        str(rec_db), str(dl_dir),
    )


def test_legacy_row_and_prefix_rules_per_role(tmp_path):
    """플랫폼이 빠지거나 빈 옛 세션·묶음 키 규칙: all과 chzzk만 옛 규칙, youtube·cime은 자기 것이 아님."""
    # all
    _run_py("""
from live_recorder.instance import scope
from live_recorder.recording.engine import Engine
from live_recorder.core.config import AppConfig
from live_recorder.web.routes.merges import _group_key
assert scope.platform() is None
assert scope.legacy_platform({}, "chzzk") == "chzzk"
assert scope.legacy_platform({"platform": ""}, "chzzk") == "chzzk"
assert scope.legacy_platform({"platform": ""}, "chzzk", empty_is_default=False) == ""
assert scope.legacy_platform({}, "chzzk", empty_is_default=False) == "chzzk"
assert _group_key("chzzk", "c1", "l1") == "c1:l1"
assert _group_key("youtube", "c1", "l1") == "youtube:c1:l1"
""")
    # youtube
    _run_py(
        """
import sys
from pathlib import Path
from live_recorder.instance import scope
from live_recorder.core.config import AppConfig
from live_recorder.recording.engine import Engine
from live_recorder.web.routes.merges import _group_key
from live_recorder.web.routes.history import build as history_build
from live_recorder.web.context import WebContext
from fastapi import FastAPI
from fastapi.testclient import TestClient

base = Path(sys.argv[1])
scope.initialize("youtube")
assert scope.legacy_platform({}, "chzzk") is None
assert scope.legacy_platform({"platform": ""}, "chzzk") is None
assert scope.legacy_platform({"platform": None}, "chzzk", empty_is_default=False) is None
assert scope.legacy_platform({"platform": "youtube"}, "chzzk") == "youtube"
assert _group_key("youtube", "c1", "l1") == "youtube:c1:l1"

cfg = AppConfig.from_env(str(base / "data"), str(base / "rec"), str(base / "logs"))
eng = Engine(cfg)
# 플랫폼 키가 없거나 빈 옛 세션은 youtube 끄기를 막지 않는다
assert eng.disable_block_reason("youtube", [{}, {"platform": ""}, {"platform": None}]) is None
# youtube 세션은 막는다
assert eng.disable_block_reason("youtube", [{"platform": "youtube"}]) is not None
""",
        str(tmp_path / "yt"),
    )
    # chzzk
    _run_py(
        """
import sys
from pathlib import Path
from live_recorder.instance import scope
from live_recorder.core.config import AppConfig
from live_recorder.recording.engine import Engine
from live_recorder.web.routes.merges import _group_key

base = Path(sys.argv[1])
scope.initialize("chzzk")
assert scope.legacy_platform({}, "chzzk") == "chzzk"
assert scope.legacy_platform({"platform": ""}, "chzzk") == "chzzk"
assert scope.legacy_platform({"platform": ""}, "chzzk", empty_is_default=False) == "chzzk"
assert _group_key("chzzk", "c1", "l1") == "c1:l1"

cfg = AppConfig.from_env(str(base / "data"), str(base / "rec"), str(base / "logs"))
eng = Engine(cfg)
assert eng.disable_block_reason("chzzk", [{}]) is not None
assert eng.disable_block_reason("chzzk", [{"platform": ""}]) is not None
""",
        str(tmp_path / "chz"),
    )


def test_history_and_busy_dirs_skip_legacy_rows_in_youtube_role(tmp_path):
    """가짜 저장소가 플랫폼 없는 옛 세션을 돌려줘도 youtube 역할에서는 자기 것으로 읽지 않는다."""
    _run_py(
        """
import sys
from pathlib import Path
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient

from live_recorder.core.config import AppConfig
from live_recorder.core.store import Channel
from live_recorder.instance import scope
from live_recorder.recording.engine import Engine
from live_recorder.web.routes import history as history_mod

base = Path(sys.argv[1])
scope.initialize("youtube")
cfg = AppConfig.from_env(str(base / "data"), str(base / "rec"), str(base / "logs"))
eng = Engine(cfg)
yt_dir = str(cfg.record_root / "yt")
ch = Channel("UCabcdefghijklmnopqrstuv", "YT", yt_dir, "best", ".mp4", True, platform="youtube")
legacy_row = {
    "id": 1, "channel_id": ch.channel_id, "live_id": "L1", "title": "legacy", "platform": "",
    "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T01:00:00+00:00",
    "output_path": None, "final_path": None,
}
own_row = dict(legacy_row, id=2, live_id="L2", title="own", platform="youtube")
eng.store = SimpleNamespace(
    list_channels=lambda: [ch],
    list_sessions=lambda *a, **k: [legacy_row, own_row],
    sessions_between=lambda *a, **k: [legacy_row, own_row],
    open_sessions=lambda: [legacy_row],
    unfinalized_sessions=lambda: [],
    list_merges=lambda limit=500: [],
    history_start=lambda: "2026-01-01T00:00:00+00:00",
    past_jobs=lambda active=False: [],
)
assert eng._busy_channel_dirs() == set()

async def _db(fn, *args, **kwargs):
    return fn(*args, **kwargs)

async def _disk():
    return None

ctx = SimpleNamespace(engine=eng, cfg=cfg, db=_db, disk_info=_disk)
app = FastAPI()
app.include_router(history_mod.build(ctx))
client = TestClient(app)
res = client.get("/api/sessions")
assert res.status_code == 200, res.text
sessions = res.json()["sessions"]
assert [(s["id"], s["platform"], s["group"]) for s in sessions] == [(2, "youtube", f"youtube:{ch.channel_id}:L2")]
""",
        str(tmp_path),
    )


def test_platform_role_inserts_explicit_platform_column(tmp_path):
    """플랫폼 역할에서 DEFAULT 'chzzk'가 걸린 표에 넣는 경로는 모두 자기 플랫폼을 명시한다."""
    _run_py(
        """
import sys
from pathlib import Path
from live_recorder.core import store as st
from live_recorder.downloads import catalog
from live_recorder.downloads.manager import ReplayManager
from live_recorder.instance import scope

base = Path(sys.argv[1])
scope.initialize("youtube")
rec_root = base / "rec"
rec_root.mkdir()
s = st.Store(base / "data" / "youtube" / "recorder.sqlite3", rec_root)
try:
    cid = "UCabcdefghijklmnopqrstuv"
    s.add_channel(cid, "유튜브", "youtube/yt")
    s.set_state(cid, st.STOPPED)
    s.create_session(channel_id=cid, live_id="L1", title="방송")
    s.push_control(cid, "start")
    s.create_merge(channel_id=cid, live_id="L1", session_ids=[1], output_path=str(rec_root / "o.mp4"),
                   fragment_dir=str(rec_root / "f"), status="queued")
    for table in ("channels", "channel_state", "sessions", "control", "merges"):
        rows = [r[0] for r in s._all(f"SELECT platform FROM {table}")]
        assert rows == ["youtube"], (table, rows)
finally:
    s.close()

dl_root = rec_root / "youtube" / "downloads"
dl_root.mkdir(parents=True)
m = ReplayManager(base / "data" / "youtube", dl_root, 0, download_base=rec_root,
                  db_name="downloads.sqlite3", lock_name="downloads.lock")
try:
    yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    (m.root / "y.mp4").write_bytes(b"x")
    with m.db:
        m.store.save("job", "admin", {"id": "a" * 32, "status": "completed", "url": yt_url, "platform": "youtube",
                                      "title": "t", "quality": "q", "filename": "y.mp4"})
        m.store.save("analysis", "admin", {"id": "b" * 32, "status": "queued", "platform": "youtube", "_urls": [yt_url]})
        m._remember({"url": yt_url, "quality": "q", "title": "t", "filename": "y.mp4"})
    assert [r[0] for r in m.db.execute("SELECT platform FROM records WHERE kind='job'")] == ["youtube"]
    assert [r[0] for r in m.db.execute("SELECT platform FROM records WHERE kind='analysis'")] == [""]
    assert [r[0] for r in m.db.execute("SELECT platform FROM downloads")] == ["youtube"]

    col = catalog.Collector(m.db, lambda: {}, default="youtube")
    assert col.add_recording(cid, "유튜브", "youtube")
    col.db.execute("INSERT INTO catalog_channels(platform,channel,status,mode) VALUES('youtube',?,'idle','full')", (cid,))
    col.db.execute("INSERT INTO catalog_videos(platform,channel,video,title,video_type,adult,seen) VALUES('youtube',?,'v1','t','v',0,1)", (cid,))
    col.db.execute("INSERT INTO replay_channels_removed(platform,channel,removed_at) VALUES('youtube',?,'2026-01-01T00:00:00+00:00')", (cid,))
    for table in ("replay_channels", "catalog_channels", "catalog_videos", "replay_channels_removed"):
        rows = [r[0] for r in m.db.execute(f"SELECT platform FROM {table}")]
        assert rows == ["youtube"], (table, rows)
finally:
    m.store.close()
""",
        str(tmp_path),
    )


def test_all_insert_statements_for_platform_tables_name_platform_column():
    """플랫폼 열이 있는 표로 넣는 제품 코드의 INSERT 문이 모두 platform 열을 명시한다."""
    import re

    tables = (
        "channels", "channel_state", "sessions", "control", "merges",
        "records", "downloads", "catalog_videos", "catalog_channels",
        "replay_channels", "replay_channels_removed",
    )
    pattern = re.compile(r"INSERT(?:\s+OR\s+\w+)?\s+INTO\s+(\w+)\s*\(([^)]+)\)", re.IGNORECASE)
    checked = 0
    for rel in ("live_recorder/core/store.py", "live_recorder/downloads/store.py",
                "live_recorder/downloads/manager.py", "live_recorder/downloads/catalog.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            table, cols = m.group(1), m.group(2)
            if table in tables:
                checked += 1
                col_names = [c.strip() for c in cols.split(",")]
                if col_names == ["{cols}"] and rel == "live_recorder/core/store.py" and table in ("sessions", "merges"):
                    continue  # create_session·create_merge는 아래에서 fields["platform"] 명시를 검사한다
                assert "platform" in col_names, (rel, table, cols)
    store_src = (ROOT / "live_recorder/core/store.py").read_text(encoding="utf-8")
    assert 'if scope.platform() is not None or not fields.get("platform"):' in store_src
    assert 'fields["platform"] = scope.select(fields.get("platform"), DEFAULT_PLATFORM)' in store_src
    assert checked >= 10, checked


def test_all_role_refuses_when_default_platform_missing(tmp_path, capsys, monkeypatch):
    """기본 플랫폼 모듈이 없으면 all 역할의 serve·web은 자료 폴더를 열기 전에 종료 코드 1로 끝낸다."""
    from live_recorder import cli
    from live_recorder.core import roles
    from live_recorder.platforms import registry

    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    monkeypatch.setattr(registry, "missing_names", lambda requested=None: {"chzzk"})
    data, rec = tmp_path / "data", tmp_path / "rec"
    for cmd in ("serve", "web"):
        rc = cli.main(["--data-dir", str(data), "--record-root", str(rec), cmd, "--role", "all"])
        assert rc == 1
        err = capsys.readouterr().err
        assert "이 설치본에는 기본 플랫폼이 없어 한 프로세스로 뜰 수 없습니다." in err
        assert "--role platform --platform <이름>으로 띄우십시오" in err
        assert "youtube" in err and "cime" in err
        assert not data.exists() and not rec.exists()
