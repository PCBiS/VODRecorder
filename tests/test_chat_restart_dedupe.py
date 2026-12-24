import gzip
import json
import os
from datetime import UTC, datetime, timedelta

from chat_worker.__main__ import Worker
from chat_worker.archive import Archive, Broadcast
from chat_worker.protocol import Channel

NOW = datetime(2026, 12, 15, tzinfo=UTC)
CHANNEL = Channel("b" * 32, "채널")
LIVE = Broadcast("room", "123", NOW.isoformat(), "title", "live", NOW)
OFF = Broadcast("room", "123", NOW.isoformat(), "title", "off", NOW + timedelta(hours=1))
BASE = 1796083200000


def msg(i, text=None):
    return dict(msgTime=BASE + i, msg=text or f"m{i}", msgTypeCode=1,
                profile=dict(nickname="n", userIdHash="u"))


def folder(root):
    return root / Archive(root, CHANNEL).name


def lines(root):
    return [p.read_bytes().count(b"\n") for p in sorted(folder(root).glob("*.jsonl"))]


def test_restart_skips_saved(tmp_path):
    a = Archive(tmp_path, CHANNEL)
    for i in range(5):
        assert a.write(LIVE, msg(i), True, NOW)
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == 5
    for i in range(5):
        assert not b.write(LIVE, msg(i), True, NOW)
        assert b.result == "duplicate"
    assert lines(tmp_path) == [5]
    assert b.write(LIVE, msg(9), False, NOW)
    assert lines(tmp_path) == [6]


def test_other_file_kind_is_duplicate(tmp_path):
    Archive(tmp_path, CHANNEL).write(LIVE, msg(1), True, NOW)
    b = Archive(tmp_path, CHANNEL)
    assert not b.write(OFF, msg(1), True, NOW)
    assert b.result == "duplicate"
    assert len(list(folder(tmp_path).glob("*.jsonl"))) == 1


def test_large_file_tail(tmp_path):
    a = Archive(tmp_path, CHANNEL)
    a.write(LIVE, msg(0), True, NOW)
    path = next(folder(tmp_path).glob("*.jsonl"))
    pad = (json.dumps(dict(pad="x" * 1000)) + "\n").encode()
    with path.open("ab") as f:
        for _ in range(9000):
            f.write(pad)
    a.write(LIVE, msg(1), True, NOW)
    assert path.stat().st_size > 8 * 1024 * 1024
    b = Archive(tmp_path, CHANNEL)
    assert not b.write(LIVE, msg(1), True, NOW)
    assert b.primed == 1
    assert b.write(LIVE, msg(0), True, NOW)  # outside the tail


def test_bad_lines_skipped(tmp_path):
    a = Archive(tmp_path, CHANNEL)
    a.write(LIVE, msg(1), True, NOW)
    path = next(folder(tmp_path).glob("*.jsonl"))
    (tmp_path / "x").mkdir()
    other = Archive(tmp_path / "x", CHANNEL)
    other.write(LIVE, msg(2), True, NOW)
    good = next((tmp_path / "x").rglob("*.jsonl")).read_bytes()
    with path.open("ab") as f:
        f.write(b"{broken\n[]\n" + b'{"messageAt": "t"}\n' + b'{"user": 1}\n' + b"\n")
        f.write(good.rstrip(b"\n"))  # no trailing newline
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == 1
    assert not b.write(LIVE, msg(1), True, NOW)
    assert b.write(LIVE, msg(2), True, NOW)


def test_gz_symlink_missing_folder(tmp_path):
    a = Archive(tmp_path, CHANNEL)
    a.write(LIVE, msg(1), True, NOW)
    path = next(folder(tmp_path).glob("*.jsonl"))
    data = path.read_bytes()
    path.unlink()
    (folder(tmp_path) / "old.jsonl.gz").write_bytes(gzip.compress(data))
    real = tmp_path / "real.jsonl"
    real.write_bytes(data)
    (folder(tmp_path) / "link.jsonl").symlink_to(real)
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == 0
    assert b.write(LIVE, msg(1), True, NOW)
    assert Archive(tmp_path / "none", CHANNEL).primed == 0


def test_limit(tmp_path):
    a = Archive(tmp_path, CHANNEL)
    a.write(LIVE, msg(0), True, NOW)
    path = next(folder(tmp_path).glob("*.jsonl"))
    a.order.clear()
    a.seen.clear()
    for i in range(1, 6000):
        a.write(LIVE, msg(i), True, NOW)
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == len(b.order) == 5000
    assert path.read_bytes().count(b"\n") == 6000
    assert b.write(LIVE, msg(0), True, NOW)
    assert b.write(LIVE, msg(1), True, NOW)
    assert not b.write(LIVE, msg(5999), True, NOW)


def test_newest_three_files(tmp_path):
    for n in range(4):
        a = Archive(tmp_path, CHANNEL)
        show = Broadcast("r", "1", NOW.isoformat(), "t", "live", NOW + timedelta(hours=n))
        a.write(show, msg(n), True, NOW)
        path = max(folder(tmp_path).glob("*.jsonl"), key=lambda p: p.name)
        os.utime(path, (1000 + n, 1000 + n))
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == 3
    assert b.write(LIVE, msg(0), True, NOW)


def test_diag_primed(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    Archive(tmp_path / "data", CHANNEL).write(LIVE, msg(1), True, NOW)
    monkeypatch.setenv("CHAT_DIAG", "1")
    worker = Worker(tmp_path / "q", tmp_path / "data", CHANNEL)
    worker.diag.flush()
    events = (tmp_path / "data/.chat-diag" / CHANNEL.channel_id).glob("events-*.jsonl")
    rows = [json.loads(x) for p in events for x in p.read_text().splitlines()]
    assert [r["n"] for r in rows if r.get("what") == "primed"] == [1]
