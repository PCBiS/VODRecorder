import gzip
import io
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from chat_worker import catalog, emoji
from chat_worker.archive import Archive, Broadcast
from chat_worker.protocol import Channel

NOW = datetime(2026, 12, 15, tzinfo=UTC)
OLD = datetime(2026, 12, 1, tzinfo=UTC)
CHANNEL = Channel("b" * 32, "테스트")
SHOW = Broadcast("room", "123", OLD.isoformat(), "title", "live", OLD)
MSG = dict(msgTime=1796083200000, msg="시험_100%", msgTypeCode=1,
           profile=dict(nickname="테스터", userIdHash="abc"))
URL = "https://ssl.pstatic.net/emoji.png"


@pytest.fixture
def db(tmp_path):
    db = catalog.connect(tmp_path)
    yield db
    db.close()


def sample(root):
    archive = Archive(root, CHANNEL)
    archive.write(SHOW, MSG, False, OLD)
    path = next(root.glob("*/*.jsonl"))
    os.utime(path, (OLD.timestamp(), OLD.timestamp()))
    return path


def test_incremental(db, tmp_path):
    path = sample(tmp_path)
    data = path.read_bytes()
    with path.open("ab") as out:
        out.write(data[:20])
    assert catalog.scan(db, tmp_path) == 0
    assert len(catalog.search(tmp_path, "_100%", session="123")) == 1
    with path.open("ab") as out:
        out.write(data[20:])
    for _ in range(2):
        assert catalog.scan(db, tmp_path) == 0
    assert len(catalog.search(tmp_path, "테스", field="nickname")) == 2
    assert len(catalog.search(tmp_path, "abc", field="uid", channel=CHANNEL.channel_id)) == 2
    assert not catalog.search(tmp_path, "시험", session="124")
    path.unlink()
    catalog.scan(db, tmp_path)
    assert not catalog.search(tmp_path, "시험")



@pytest.mark.parametrize(("skew", "valid"), [(0.05, 1), (300, 1), (300.01, 0)])
def test_catalog_tolerates_clock_skew(db, tmp_path, skew, valid):
    archive = Archive(tmp_path, CHANNEL)
    archive.write(SHOW, MSG, False, OLD - timedelta(seconds=skew))
    archive.write(SHOW, MSG | {"msg": "후속 채팅"}, False, OLD + timedelta(seconds=5))
    assert catalog.scan(db, tmp_path) == 0
    assert db.execute("SELECT valid FROM files").fetchone() == (valid,)
    assert db.execute("SELECT count(*) FROM messages").fetchone() == (2,)


def test_catalog_rechecks_only_previously_invalid_files(tmp_path, monkeypatch):
    archive = Archive(tmp_path, CHANNEL)
    for day, session, skew in [(0, "123", 0.05), (1, "124", 301), (2, "125", 0)]:
        start = OLD + timedelta(days=day)
        show = Broadcast("room", session, start.isoformat(), "title", "live", start)
        archive.write(show, MSG | {"msg": session, "msgTime": int(start.timestamp() * 1000)},
                      False, start - timedelta(seconds=skew))

    old = catalog.connect(tmp_path)
    try:
        assert catalog.scan(old, tmp_path) == 0
        with old:
            old.execute("UPDATE files SET valid=0 WHERE session IN ('123', '124')")
            old.execute("PRAGMA user_version=1")
    finally:
        old.close()

    parsed = []
    parse = catalog.parse

    def track(line):
        row = parse(line)
        parsed.append(row[0][1])
        return row

    monkeypatch.setattr(catalog, "parse", track)
    for expected_parses in (["123", "124"], []):
        db = catalog.connect(tmp_path)
        try:
            assert catalog.scan(db, tmp_path) == 0
            assert db.execute("SELECT session,valid FROM files ORDER BY session").fetchall() == [
                ("123", 1), ("124", 0), ("125", 1),
            ]
            assert db.execute("SELECT count(*) FROM messages").fetchone() == (3,)
            assert sorted(parsed) == expected_parses
            parsed.clear()
        finally:
            db.close()


def test_compressed_rebuild(db, tmp_path):
    path = sample(tmp_path)
    import hashlib
    raw = path.read_bytes()
    path.with_suffix(".jsonl.gz").write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
    assert not catalog.scan(db, tmp_path)
    assert db.execute("SELECT sha256,raw_size FROM files").fetchone() == (hashlib.sha256(raw).hexdigest(), len(raw))
    assert len(catalog.search(tmp_path, "시험")) == 1


@pytest.mark.parametrize("url", ["http://ssl.pstatic.net/x", "https://ssl.pstatic.net.evil/x",
                                "https://ssl.pstatic.net@localhost/x", "https://ssl.pstatic.net:80/x",
                                "https://ssl.pstatic.net/\nx", "https://[bad"])
def test_bad_url(url):
    assert not emoji.allowed(url)


def test_image_queue(db, tmp_path, monkeypatch):
    Archive(tmp_path, CHANNEL).write(SHOW, MSG | dict(extras={"emojis": {"smile": URL}}), False, OLD)
    catalog.scan(db, tmp_path)
    def open_image(url, timeout):
        assert url == URL
        f = io.BytesIO(body)
        f.headers = {}
        return f
    monkeypatch.setattr(emoji, "build_opener", lambda *args: SimpleNamespace(open=open_image))
    for body in (b"<html>", b"GIF89a" + bytes(emoji.LIMIT)):
        assert emoji.fetch_one(db, tmp_path, 100)
        assert not emoji.fetch_one(db, tmp_path, 101)
        db.execute("UPDATE emojis SET retry=0")
    body = b"GIF89a-test"
    assert emoji.fetch_one(db, tmp_path, 4000)
    assert not emoji.fetch_one(db, tmp_path, 8000)
    assert (tmp_path / ".chzzk-emoji/files" / emoji.key_for(URL)).read_bytes() == body
    assert len(catalog.search(tmp_path, "시험")) == 1


def successor(root):
    archive = Archive(root, CHANNEL)
    archive.write(Broadcast("room2", "124", NOW.isoformat(), "next", "live", NOW), dict(MSG, msg="시험_200%"), False, NOW)


def test_verify_and_rebuild(db, tmp_path):
    from chat_worker.compress import compress_one
    import hashlib
    path = sample(tmp_path)
    original = path.read_bytes()
    catalog.scan(db, tmp_path)
    assert not compress_one(db, tmp_path, NOW.timestamp())
    successor(tmp_path)
    catalog.scan(db, tmp_path)
    assert compress_one(db, tmp_path, NOW.timestamp())
    assert not path.exists()
    assert gzip.decompress(path.with_suffix(".jsonl.gz").read_bytes()) == original
    catalog.scan(db, tmp_path)
    assert db.execute("SELECT sha256,raw_size FROM files WHERE session='123'").fetchone() == (
        hashlib.sha256(original).hexdigest(), len(original))
    assert len(catalog.search(tmp_path, "시험")) == 2
    with pytest.raises(ValueError):
        Archive(tmp_path, CHANNEL).write(SHOW, MSG, False, OLD)


@pytest.mark.parametrize("case", ["young", "partial", "invalid", "other", "exists", "recent"])
def test_defer(db, tmp_path, case):
    from chat_worker.compress import compress_one
    path = sample(tmp_path)
    successor(tmp_path)
    if case == "other":
        row = json.loads(path.read_bytes())
        row["streamer"]["channelId"] = "another"
        path.write_text(json.dumps(row) + "\n")
    if case == "recent":
        row = json.loads(path.read_bytes())
        row["recordedAt"] = NOW.isoformat()
        path.write_text(json.dumps(row) + "\n")
    if case in ("invalid", "partial"):
        with path.open("ab") as out:
            out.write(b"bad\n" if case == "invalid" else b"{")
    if case == "exists":
        path.with_suffix(".jsonl.gz").write_bytes(b"existing")
    stamp = (NOW if case == "young" else OLD).timestamp()
    os.utime(path, (stamp, stamp))
    catalog.scan(db, tmp_path)
    assert not compress_one(db, tmp_path, NOW.timestamp())
    assert path.exists()


@pytest.mark.parametrize("case", ["hash", "race"])
def test_preserve_on_failure(db, tmp_path, monkeypatch, case):
    from chat_worker import compress
    path = sample(tmp_path)
    successor(tmp_path)
    catalog.scan(db, tmp_path)
    original = path.read_bytes()
    verify = compress.verify

    def inject(temp):
        if case == "hash":
            return "bad", len(original)
        with path.open("ab") as out:
            out.write(original)
        return verify(temp)

    monkeypatch.setattr(compress, "verify", inject)
    with pytest.raises(ValueError):
        compress.compress_one(db, tmp_path, NOW.timestamp())
    assert path.read_bytes() == original * (2 if case == "race" else 1)
    assert not path.with_suffix(".jsonl.gz").exists()


def test_maintenance(db, tmp_path, monkeypatch):
    import asyncio
    from chat_worker import storage
    queue = tmp_path / "queue"
    queue.mkdir()
    sample(tmp_path)
    successor(tmp_path)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=20 * storage.GIB))

    async def exercise():
        stop = asyncio.Event()
        task = asyncio.create_task(storage.maintain(queue, tmp_path, stop))
        try:
            async with asyncio.timeout(5):
                while not (queue / "storage.json").exists():
                    await asyncio.sleep(.01)
        finally:
            stop.set()
            await task
    asyncio.run(exercise())
    status = json.loads((queue / "storage.json").read_bytes())
    assert status["state"] == "ready" and status["compressed"] == 1
    assert len(catalog.search(tmp_path, "시험")) == 2


def test_link_rejected(db, tmp_path):
    path = sample(tmp_path)
    other = tmp_path / "outside"
    path.rename(other)
    path.symlink_to(other)
    assert catalog.scan(db, tmp_path) == 1
    assert not catalog.search(tmp_path, "시험")


def test_index_unavailable_does_not_stop_writes(tmp_path, monkeypatch):
    import asyncio
    from chat_worker import storage
    queue = tmp_path / "queue"
    queue.mkdir()
    (tmp_path / ".chat-index").symlink_to(queue)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=20 * storage.GIB))

    async def exercise():
        stop = asyncio.Event()
        task = asyncio.create_task(storage.maintain(queue, tmp_path, stop))
        try:
            async with asyncio.timeout(5):
                while not (queue / "storage.json").exists():
                    await asyncio.sleep(.01)
            assert json.loads((queue / "storage.json").read_bytes())["state"] == "error"
            assert sample(tmp_path).stat().st_size > 0
        finally:
            stop.set()
            await task
    asyncio.run(exercise())


def test_corrupt_gzip_does_not_block_other_files(db, tmp_path):
    path = sample(tmp_path)
    bad = path.with_suffix(".jsonl.gz")
    bad.write_bytes(gzip.compress(path.read_bytes())[:-4])
    path.unlink()
    successor(tmp_path)
    assert catalog.scan(db, tmp_path) == 1
    assert not catalog.search(tmp_path, "시험", session="123")
    assert len(catalog.search(tmp_path, "시험", session="124")) == 1
    assert bad.exists()


def test_unrelated_files_are_ignored(db, tmp_path):
    path = sample(tmp_path)
    other = path.with_name("other.jsonl")
    path.rename(other)
    assert not catalog.scan(db, tmp_path)
    assert not catalog.search(tmp_path, "시험")


def _badge_profile(front_urls, mark="PARTNER", channel_id="medal_128"):
    return dict(
        nickname="테스터",
        userIdHash="abc",
        verifiedMarkType=mark,
        activityBadges=[dict(imageUrl=u, activated=True) for u in front_urls],
        streamingProperty=dict(activatedAchievementBadgeIds=[channel_id]),
    )


def test_badge_enqueue_download_and_resolve(db, tmp_path, monkeypatch):
    from chat_worker import badges

    assert emoji.enqueue_badges(db, None) == {}
    assert emoji.enqueue_badges(db, "invalid") == {}
    many = [f"https://ssl.pstatic.net/front/{i}.png" for i in range(12)]
    filtered = emoji.enqueue_badges(
        db,
        dict(
            front=["http://ssl.pstatic.net/bad.png", "https://evil.example/x.png", *many],
            mark="UNKNOWN",
            channel="none",
        ),
    )
    assert len(filtered["front"]) == badges.FRONT_MAX
    assert "mark" not in filtered and "channel" not in filtered
    assert emoji.enqueue_badges(db, dict(channel="../bad")) == {}
    db.execute("DELETE FROM emojis")
    db.execute("DELETE FROM badges")
    db.execute("DELETE FROM channel_badges")

    front1 = "https://ssl.pstatic.net/static/nng/glive/icon/front1.png"
    front2 = "https://nng-phinf.pstatic.net/glive/badge/front2.png"
    mark_url = badges.mark_url("PARTNER")
    chan_url = "https://ssl.pstatic.net/static/nng/glive/badge/medal_128.png"
    Archive(tmp_path, CHANNEL).write(
        SHOW,
        MSG | dict(profile=_badge_profile([front1, front2])),
        False,
        OLD,
    )
    assert catalog.scan(db, tmp_path) == 0

    stored_row = db.execute("SELECT badges FROM badges").fetchone()
    assert stored_row is not None
    stored = json.loads(stored_row[0])
    assert stored == dict(
        front=[emoji.key_for(front1), emoji.key_for(front2)],
        mark=emoji.key_for(mark_url),
        channel="medal_128",
    )
    assert db.execute("SELECT id,key FROM channel_badges").fetchall() == [("medal_128", None)]
    queued = dict(db.execute("SELECT key,url FROM emojis").fetchall())
    assert queued == {
        emoji.key_for(front1): front1,
        emoji.key_for(front2): front2,
        emoji.key_for(mark_url): mark_url,
    }

    calls = []

    def fake_fetch(url):
        calls.append(url)
        return dict(
            data=[
                dict(badgeId="medal_128", imageUrl=chan_url),
                dict(badgeId="medal_128", imageUrl=chan_url),
                dict(badgeId="other_badge", imageUrl="https://ssl.pstatic.net/other.png"),
                dict(badgeId="bad_host", imageUrl="https://evil.example/bad.png"),
                "not-a-dict",
            ]
        )

    assert emoji.resolve_channel_badges(db, fetch_fn=fake_fetch) == 1
    assert calls == [badges.CHANNEL_BADGES_URL]
    chan_key = emoji.key_for(chan_url)
    assert db.execute("SELECT id,key FROM channel_badges").fetchall() == [("medal_128", chan_key)]
    assert db.execute("SELECT url FROM emojis WHERE key=?", (chan_key,)).fetchone() == (chan_url,)
    assert db.execute("SELECT count(*) FROM emojis").fetchone() == (4,)

    def fail_if_called(url):
        raise AssertionError("unexpected fetch")

    assert emoji.resolve_channel_badges(db, fetch_fn=fail_if_called) == 0

    png = b"\x89PNG\r\n\x1a\nfake"

    def open_image(url, timeout):
        f = io.BytesIO(png)
        f.headers = {}
        return f

    monkeypatch.setattr(emoji, "build_opener", lambda *args: SimpleNamespace(open=open_image))
    for _ in range(4):
        assert emoji.fetch_one(db, tmp_path, 1000)
    assert not emoji.fetch_one(db, tmp_path, 1001)
    assert db.execute("SELECT count(*) FROM emojis WHERE mime='image/png'").fetchone() == (4,)
    for key in (emoji.key_for(front1), emoji.key_for(front2), emoji.key_for(mark_url), chan_key):
        assert (tmp_path / ".chzzk-emoji/files" / key).read_bytes() == png


def test_badge_rows_deleted_with_file(db, tmp_path):
    front1 = "https://ssl.pstatic.net/static/nng/glive/icon/front_del.png"
    Archive(tmp_path, CHANNEL).write(SHOW, MSG | dict(profile=_badge_profile([front1])), False, OLD)
    path = next(tmp_path.glob("*/*.jsonl"))
    assert catalog.scan(db, tmp_path) == 0
    assert db.execute("SELECT count(*) FROM badges").fetchone() == (1,)
    path.unlink()
    assert catalog.scan(db, tmp_path) == 0
    assert db.execute("SELECT count(*) FROM badges").fetchone() == (0,)


def test_catalog_upgrades_v2_without_badges_and_reindexes(tmp_path):
    import sqlite3

    front1 = "https://ssl.pstatic.net/static/nng/glive/icon/legacy_front.png"
    Archive(tmp_path, CHANNEL).write(SHOW, MSG | dict(profile=_badge_profile([front1])), False, OLD)
    path = next(tmp_path.glob("*/*.jsonl"))
    info = path.stat()
    name = path.relative_to(tmp_path).as_posix()

    db_path = catalog.database(tmp_path)
    db_path.parent.mkdir(mode=0o700, exist_ok=True)
    legacy = sqlite3.connect(db_path)
    try:
        legacy.executescript(
            """
            CREATE TABLE files(
             path TEXT PRIMARY KEY, generation TEXT, size INTEGER, mtime INTEGER, offset INTEGER,
             channel TEXT, session TEXT, opened REAL, last_record REAL, valid INTEGER,
             sha256 TEXT, raw_size INTEGER);
            CREATE TABLE messages(
             path TEXT, offset INTEGER, channel TEXT, session TEXT, kind TEXT, at TEXT,
             event TEXT, nickname TEXT, uid TEXT, message TEXT,
             PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE details(path TEXT PRIMARY KEY, title TEXT);
            CREATE TABLE icons(path TEXT, offset INTEGER, icons TEXT, PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE emojis(key TEXT PRIMARY KEY, url TEXT, mime TEXT, retry REAL DEFAULT 0);
            PRAGMA user_version=2;
            """
        )
        legacy.execute(
            "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, catalog.generation(info), info.st_size, info.st_mtime_ns, info.st_size,
             CHANNEL.channel_id, SHOW.session, OLD.timestamp(), OLD.timestamp(), 1, None, None),
        )
        legacy.commit()
    finally:
        legacy.close()

    upgraded = catalog.connect(tmp_path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone() == (3,)
        assert upgraded.execute("SELECT generation FROM files WHERE path=?", (name,)).fetchone() == ("",)
        assert catalog.scan(upgraded, tmp_path) == 0
        row = upgraded.execute("SELECT badges FROM badges WHERE path=?", (name,)).fetchone()
        assert row is not None
        assert json.loads(row[0])["front"] == [emoji.key_for(front1)]
        assert upgraded.execute("SELECT id,key FROM channel_badges").fetchall() == [("medal_128", None)]
    finally:
        upgraded.close()


def test_maintain_resolves_channel_badges_with_cooldown_and_guards(tmp_path, monkeypatch):
    import asyncio
    from chat_worker import storage, worklog

    queue = tmp_path / "queue"
    queue.mkdir()
    Archive(tmp_path, CHANNEL).write(SHOW, MSG | dict(profile=_badge_profile([])), False, OLD)
    with storage.closing(catalog.connect(tmp_path)) as idx:
        assert catalog.scan(idx, tmp_path) == 0
        idx.execute("DELETE FROM emojis")
        idx.commit()

    clock = [10_000.0]
    mono = [0.0]

    def fake_monotonic():
        mono[0] += 10.0
        return mono[0]

    fake_log = worklog.Worklog(clock=lambda: clock[0])
    monkeypatch.setattr(storage, "LOG", fake_log)
    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=fake_monotonic, time=lambda: clock[0]))
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=20 * storage.GIB))

    badge_calls = []

    def failing_resolve(root):
        badge_calls.append((root, clock[0]))
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(storage, "resolve_badges", failing_resolve)

    async def exercise_cooldown():
        stop = asyncio.Event()
        task = asyncio.create_task(storage.maintain(queue, tmp_path, stop))
        try:
            async with asyncio.timeout(5):
                while len(badge_calls) < 1:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
            status = json.loads((queue / "storage.json").read_bytes())
            expected_keys = {
                "version", "state", "files", "invalidFiles", "scanErrors", "compressed",
                "indexBytes", "images", "pendingImages", "failedImages", "freeBytes", "at",
            }
            assert set(status) == expected_keys
            clock[0] += 1800.0
            await asyncio.sleep(1.2)
            assert len(badge_calls) == 1
            assert json.loads((queue / "storage.json").read_bytes())["state"] == "ready"
            assert any(r["event"] == "image_failed" and r["phase"] == "start" for r in fake_log.rows)
            clock[0] += 1800.0
            async with asyncio.timeout(5):
                while len(badge_calls) < 2:
                    await asyncio.sleep(0.01)
        finally:
            stop.set()
            await task

    asyncio.run(exercise_cooldown())
    assert [c[0] for c in badge_calls] == [tmp_path, tmp_path]
    assert any(r["event"] == "image_failed" and r["phase"] == "start" for r in fake_log.rows)

    # Low disk space pauses badge lookups even when unresolved rows exist.
    badge_calls.clear()
    (queue / "storage.json").unlink(missing_ok=True)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=5 * storage.GIB))

    async def exercise_paused():
        stop = asyncio.Event()
        task = asyncio.create_task(storage.maintain(queue, tmp_path, stop))
        try:
            async with asyncio.timeout(5):
                while not (queue / "storage.json").exists():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
        finally:
            stop.set()
            await task

    asyncio.run(exercise_paused())
    assert json.loads((queue / "storage.json").read_bytes())["state"] == "low_space"
    assert badge_calls == []

    # When no unresolved channel badges remain, resolve_badges is never called.
    (queue / "storage.json").unlink(missing_ok=True)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=20 * storage.GIB))
    with storage.closing(catalog.connect(tmp_path)) as idx:
        with idx:
            idx.execute("UPDATE channel_badges SET key=?", ("0" * 32,))

    async def exercise_resolved():
        stop = asyncio.Event()
        task = asyncio.create_task(storage.maintain(queue, tmp_path, stop))
        try:
            async with asyncio.timeout(5):
                while not (queue / "storage.json").exists():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
        finally:
            stop.set()
            await task

    asyncio.run(exercise_resolved())
    assert json.loads((queue / "storage.json").read_bytes())["state"] == "ready"
    assert badge_calls == []


def test_catalog_migration_commits_reset_before_creating_badges_table(tmp_path, monkeypatch):
    import sqlite3

    front1 = "https://ssl.pstatic.net/static/nng/glive/icon/crash_front.png"
    Archive(tmp_path, CHANNEL).write(SHOW, MSG | dict(profile=_badge_profile([front1])), False, OLD)
    path = next(tmp_path.glob("*/*.jsonl"))
    info = path.stat()
    name = path.relative_to(tmp_path).as_posix()

    db_path = catalog.database(tmp_path)
    db_path.parent.mkdir(mode=0o700, exist_ok=True)
    legacy = sqlite3.connect(db_path)
    try:
        legacy.executescript(
            """
            CREATE TABLE files(
             path TEXT PRIMARY KEY, generation TEXT, size INTEGER, mtime INTEGER, offset INTEGER,
             channel TEXT, session TEXT, opened REAL, last_record REAL, valid INTEGER,
             sha256 TEXT, raw_size INTEGER);
            CREATE TABLE messages(
             path TEXT, offset INTEGER, channel TEXT, session TEXT, kind TEXT, at TEXT,
             event TEXT, nickname TEXT, uid TEXT, message TEXT,
             PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE details(path TEXT PRIMARY KEY, title TEXT);
            CREATE TABLE icons(path TEXT, offset INTEGER, icons TEXT, PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE emojis(key TEXT PRIMARY KEY, url TEXT, mime TEXT, retry REAL DEFAULT 0);
            PRAGMA user_version=2;
            """
        )
        legacy.execute(
            "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, catalog.generation(info), info.st_size, info.st_mtime_ns, info.st_size,
             CHANNEL.channel_id, SHOW.session, OLD.timestamp(), OLD.timestamp(), 1, None, None),
        )
        legacy.commit()
    finally:
        legacy.close()

    real_connect = sqlite3.connect

    class InterruptingConnection:
        def __init__(self, conn):
            self._conn = conn

        def executescript(self, sql):
            self._conn.executescript(sql)
            raise sqlite3.OperationalError("interrupted after schema")

        def __getattr__(self, attr):
            return getattr(self._conn, attr)

        def __enter__(self):
            return self._conn.__enter__()

        def __exit__(self, *args):
            return self._conn.__exit__(*args)

    monkeypatch.setattr(catalog.sqlite3, "connect", lambda *a, **k: InterruptingConnection(real_connect(*a, **k)))
    with pytest.raises(sqlite3.OperationalError, match="interrupted after schema"):
        catalog.connect(tmp_path)

    monkeypatch.setattr(catalog.sqlite3, "connect", real_connect)
    check = real_connect(db_path)
    try:
        assert check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='badges'").fetchone() is not None
        assert check.execute("PRAGMA user_version").fetchone() == (2,)
        assert check.execute("SELECT generation FROM files WHERE path=?", (name,)).fetchone() == ("",)
    finally:
        check.close()

    recovered = catalog.connect(tmp_path)
    try:
        assert recovered.execute("PRAGMA user_version").fetchone() == (3,)
        assert recovered.execute("SELECT generation FROM files WHERE path=?", (name,)).fetchone() == ("",)
        assert catalog.scan(recovered, tmp_path) == 0
        row = recovered.execute("SELECT badges FROM badges WHERE path=?", (name,)).fetchone()
        assert row is not None and json.loads(row[0])["front"] == [emoji.key_for(front1)]
    finally:
        recovered.close()


def test_scan_prioritizes_newest_jsonl_and_resumes_after_deadline(db, tmp_path, monkeypatch):
    archive = Archive(tmp_path, CHANNEL)
    times = [
        ("301", OLD, True),
        ("302", OLD + timedelta(days=1), False),
        ("303", OLD + timedelta(days=2), False),
    ]
    paths = {}
    for session, start, pack in times:
        show = Broadcast("room", session, start.isoformat(), "title", "live", start)
        archive.write(show, MSG | {"msg": f"msg-{session}", "msgTime": int(start.timestamp() * 1000)}, False, start)
        matches = [p for p in tmp_path.glob("*/*.jsonl") if p not in paths.values()]
        path = matches[0]
        stamp = start.timestamp()
        if pack:
            gz = path.with_suffix(".jsonl.gz")
            gz.write_bytes(gzip.compress(path.read_bytes()))
            path.unlink()
            os.utime(gz, (stamp + 86400 * 10, stamp + 86400 * 10))  # newer mtime than plain jsonl
            paths[session] = gz
        else:
            os.utime(path, (stamp, stamp))
            paths[session] = path

    now = [100.0]
    real_scan_file = catalog.scan_file
    seen = []

    def tracking_scan_file(conn, root, path):
        seen.append(path.name)
        changed = real_scan_file(conn, root, path)
        if changed:
            now[0] += 10.0  # first re-indexed file exceeds deadline
        return changed

    monkeypatch.setattr(catalog, "scan_file", tracking_scan_file)
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])

    # Pre-seed a row for session 301 so we also confirm partial scan never deletes existing rows.
    with db:
        db.execute(
            "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (paths["301"].with_suffix("").relative_to(tmp_path).as_posix(), "", 1, 1, 0,
             CHANNEL.channel_id, "301", OLD.timestamp(), OLD.timestamp(), 1, None, None),
        )

    assert catalog.scan(db, tmp_path, deadline=now[0] + 5.0) == 0
    assert seen == [paths["303"].name]
    assert db.execute("SELECT session FROM files ORDER BY session").fetchall() == [("301",), ("303",)]

    seen.clear()
    assert catalog.scan(db, tmp_path, deadline=now[0] + 5.0) == 0
    assert seen == [paths["303"].name, paths["302"].name]
    assert db.execute("SELECT session FROM files ORDER BY session").fetchall() == [("301",), ("302",), ("303",)]

    seen.clear()
    assert catalog.scan(db, tmp_path, deadline=now[0] + 5.0) == 0
    assert seen == [paths["303"].name, paths["302"].name, paths["301"].name]
    assert db.execute("SELECT count(*) FROM messages").fetchone() == (3,)
