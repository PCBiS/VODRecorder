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
