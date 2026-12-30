import gzip
import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from chat_worker.migrate import migrate
from chat_worker.catalog import database

ID = "a" * 32


@pytest.fixture
def snapshot(tmp_path):
    src = tmp_path / "legacy"
    data = src / "data"
    for folder in [src / "config", data / "old", data / ".chzzk-index", data / ".chzzk-archive",
                   data / ".chzzk-emoji/files"]:
        folder.mkdir(parents=True)
    (src / "config/streamers.json").write_text(json.dumps([
        dict(channelId=ID, name="old", enabled=False), dict(channelId="b"*32, name="other", enabled=True)]))
    (src / "config/credentials.json").write_text("never import")
    (data / ".chzzk-emoji/files" / ("0"*32)).write_bytes(b"image")
    with closing(sqlite3.connect(data / ".chzzk-index/chat.sqlite")) as index, closing(
            sqlite3.connect(data / ".chzzk-archive/state.sqlite")) as states:
        index.execute("CREATE TABLE messages(file_path TEXT)")
        states.execute("CREATE TABLE archives(id TEXT PRIMARY KEY, metadata TEXT)")
        for kind in ("live", "off"):
            name = "old/261201_01h02m03s_old_" + kind + ".jsonl"
            stamp = "2026-12-01T01:02:03+09:00"
            row = dict(schemaVersion=1, recordedAt=stamp, messageAt=stamp, streamer=dict(channelId=ID, name="old"),
                       broadcast=dict(sessionId="123", title="", openedAt=stamp, kind=kind),
                       user=dict(id=None, nickname="anon"), event="chat", message="hello", hidden=False, recent=False)
            raw = (json.dumps(row) + "\n").encode()
            index.execute("INSERT INTO messages VALUES(?)", (name,))
            if kind == "live":
                (data / (name + ".gz")).write_bytes(gzip.compress(raw))
                states.execute("INSERT INTO archives VALUES(?,?)", (name, json.dumps(dict(
                    sha256=hashlib.sha256(raw).hexdigest(), rawBytes=len(raw), state="COMPRESSED"))))
            else:
                (data / name).write_bytes(raw)
        index.commit()
        states.commit()
    return src


def test_migration(snapshot, tmp_path):
    dest = tmp_path / "bundle"
    before = migrate(snapshot)
    assert before["files"] == 3 and not dest.exists()
    result = migrate(snapshot, dest, [ID])
    assert result["sha256"] == before["sha256"] and result["messages"] == 2
    assert not (dest / "chat/.chzzk-index").exists() and database(dest / "chat").is_file()
    assert not list(dest.rglob("credentials.json"))
    settings = json.loads((dest / "channels.json").read_text())
    assert settings["excluded"] == [ID] and settings["channels"][0]["source"] == "manual"
    with pytest.raises(ValueError):
        migrate(snapshot, dest)
    assert before == migrate(snapshot)


@pytest.mark.parametrize("failure", ["count", "hash", "link", "partial", "wal"])
def test_stop_before_publish(snapshot, tmp_path, failure):
    dest = tmp_path / "bundle"
    data = snapshot / "data"
    if failure == "count":
        with closing(sqlite3.connect(data / ".chzzk-index/chat.sqlite")) as db:
            db.execute("DELETE FROM messages")
            db.commit()
    elif failure == "hash":
        with closing(sqlite3.connect(data / ".chzzk-archive/state.sqlite")) as db:
            db.execute("""UPDATE archives SET metadata='{"sha256":"bad","rawBytes":1}'""")
            db.commit()
    elif failure == "link":
        (data / "link").symlink_to(data / "old")
    elif failure == "wal":
        (data / ".chzzk-index/chat.sqlite-wal").touch()
    else:
        with next(data.glob("old/*.jsonl")).open("ab") as f:
            f.write(b"partial")
    with pytest.raises(ValueError):
        migrate(snapshot, dest)
    assert not dest.exists()
