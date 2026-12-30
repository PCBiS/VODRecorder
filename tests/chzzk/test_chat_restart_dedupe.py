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


TWIN = Channel("c" * 32, "채널")


def owners(root):
    """Folder name -> channel IDs of every line in it."""
    found = {}
    for path in root.glob("*/*.jsonl"):
        found.setdefault(path.parent.name, set()).update(
            json.loads(line)["streamer"]["channelId"] for line in path.read_text().splitlines())
    return found


def test_same_name_channels_keep_apart(tmp_path):
    """이름이 같은 두 채널을 함께 시작해도(폴더가 아직 없음) 원본과 중복 판정이 섞이지 않는다."""
    a, b = Archive(tmp_path, CHANNEL), Archive(tmp_path, TWIN)
    assert a.write(LIVE, msg(1), True, NOW) and b.write(LIVE, msg(1), True, NOW)
    assert a.write(LIVE, msg(2), True, NOW)
    assert owners(tmp_path) == {"채널": {CHANNEL.channel_id}, "채널_cccccccc": {TWIN.channel_id}}
    # 다시 시작하는 순서가 바뀌어도 저마다 자기 폴더와 자기 중복 목록을 쓴다
    b, a = Archive(tmp_path, TWIN), Archive(tmp_path, CHANNEL)
    assert (a.name, a.primed, b.name, b.primed) == ("채널", 2, "채널_cccccccc", 1)
    assert not b.write(LIVE, msg(1), True, NOW) and b.write(LIVE, msg(2), True, NOW)


def test_folder_choice_is_stable(tmp_path):
    a, b = Archive(tmp_path, CHANNEL), Archive(tmp_path, TWIN)
    a.write(LIVE, msg(1), True, NOW)
    b.write(LIVE, msg(1), True, NOW)
    first = next((tmp_path / "채널").glob("*.jsonl"))
    # 압축본만 남아도 주인을 안다
    first.with_name(first.name + ".gz").write_bytes(gzip.compress(first.read_bytes()))
    first.unlink()
    assert Archive(tmp_path, Channel("d" * 32, "채널")).name == "채널_dddddddd"
    # 앞 채널의 폴더가 없어져도 이미 쓰던 폴더를 계속 쓴다
    next((tmp_path / "채널").iterdir()).unlink()
    (tmp_path / "채널").rmdir()
    assert Archive(tmp_path, TWIN).name == "채널_cccccccc"
    # 읽을 수 없는 원본만 있으면 전처럼 이름 그대로다
    (tmp_path / "채널").mkdir()
    (tmp_path / "채널" / first.name).write_text("broken\n")
    assert Archive(tmp_path, CHANNEL).name == "채널"


def test_prime_ignores_other_channels(tmp_path):
    """이미 섞여 있는 폴더에서도 다른 채널의 줄로 중복을 판정하지 않는다."""
    a = Archive(tmp_path, CHANNEL)
    a.write(LIVE, msg(1), True, NOW)
    path = next(folder(tmp_path).glob("*.jsonl"))
    row = json.loads(path.read_text())
    row["streamer"]["channelId"], row["message"] = TWIN.channel_id, "m2"
    row["messageAt"] = row["messageAt"].replace(".001Z", ".002Z")
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")
    b = Archive(tmp_path, CHANNEL)
    assert b.primed == 1 and b.write(LIVE, msg(2), True, NOW)
