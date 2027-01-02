import gzip
import hashlib
import json
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace

import pytest

from chat_worker import catalog
from chat_worker.archive import KST
from live_recorder.platforms.chzzk.chat import export, reader
from test_chat_integration import A, chat_dirs, chat_site

# 제목에 흔한 결합 문자(U+200D)와 전각 공백(U+3000)이 든 녹화본의 채팅도 내보낸다
TITLE = "👩\u200d💻\u3000merged"


def test_exports(chat_site, chat_dirs, monkeypatch):
    w = chat_site
    root = chat_dirs[1]
    path = next(root.glob("*/*_live.jsonl"))
    raw = path.read_bytes()
    url = "/api/chat/exports"
    monkeypatch.setattr(export, "CACHE_SECONDS", -1)  # 단계마다 바뀐 목록을 바로 본다. 캐시는 아래 시험이 따로 본다

    def issue(*extras):
        key = w.call("POST", "/api/keys", json=dict(name="export", scope="view", extras=list(extras))).json()
        return {"Authorization": "Bearer " + key["value"]}
    headers = issue("chat_export")
    denied = issue("chat_read")  # 채팅 읽기만으로는 원본을 받지 못한다
    for other in (denied, issue()):
        assert w.client.get(url, headers=other).status_code == 403
    store = w.h.store
    now = datetime.now(UTC)
    base = w.h.cfg.record_root / "chzzk" / "sample"
    fields = dict(channel_id=A, live_id="1234", platform="chzzk", started_at=(now-timedelta(hours=2)).isoformat(),
                  ended_at=now.isoformat(), finalize_status="done")
    for i in (1, 2):
        store.create_session(**fields, output_path=str(base / f"[2026-01-31 12h30m00s] part{i}.mp4"))
    def listing():
        reply = w.client.get(url, headers=headers)
        assert reply.status_code == 200
        return reply.json()
    assert listing() == {"files": [], "pending": 1}
    today = now.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(seconds=1)
    old = json.loads(raw)
    old["broadcast"].update(kind="off", openedAt=(yesterday-timedelta(hours=1)).isoformat())
    old["recordedAt"] = yesterday.astimezone(UTC).isoformat()
    new = dict(old, recordedAt=today.astimezone(UTC).isoformat())
    off = path.with_name(path.name.replace("_live.", "_off."))
    off.write_text(json.dumps(old)+"\n"+json.dumps(new)+"\n")
    with closing(catalog.connect(root)) as db:
        catalog.scan(db, root)
    assert all("part1.chat" in f["path"] for f in listing()["files"])
    store.create_merge(platform="chzzk", channel_id=A, live_id="1234", status="done",
                       output_path=str(base / f"[2026-01-31 12h30m00s] {TITLE}.mp4"), session_ids=[1,2],
                       fragment_dir=str(base / "pieces"), ended_at=now.isoformat())
    files = listing()["files"]
    assert len(files) == 2 and files == listing()["files"]
    for item in files:
        assert item["path"].startswith("live/chzzk/sample/202601/[2026-01-31 12h30m00s] " + TITLE + ".chat")
        link = url + "/" + item["id"]
        assert w.client.get(link, headers=denied).status_code == 403
        data = w.client.get(link, headers=headers).content
        assert hashlib.sha256(data).hexdigest() == item["sha256"] and len(data) == item["bytes"]
        if ".chat-off." in item["path"]:
            assert yesterday.strftime("%Y%m%d") in item["path"]
            assert json.loads(gzip.decompress(data)) == old
        else:
            assert gzip.decompress(data) == raw
    assert path.read_bytes() == raw
    path.with_suffix(".jsonl.gz").write_bytes(gzip.compress(raw))
    path.unlink()
    with closing(catalog.connect(root)) as db:
        catalog.scan(db, root)
    assert files == listing()["files"]


@pytest.fixture
def made(tmp_path, monkeypatch):
    """녹화 목록과 색인을 마음대로 바꾸는 내보내기. listing()은 요청 하나처럼 색인을 따로 열어 목록을 받는다."""
    (tmp_path / ".chat-index").mkdir()
    with closing(catalog.connect(tmp_path)) as db:
        db.commit()
    videos = []
    runs = []
    clock = SimpleNamespace(now=1000.0, date=datetime(2026, 1, 10, 12, tzinfo=KST))

    class Dated(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.date.astimezone(tz)

    monkeypatch.setattr(export, "datetime", Dated)
    monkeypatch.setattr(export, "recordings", lambda ctx, now: list(videos))
    monkeypatch.setattr(export, "monotonic", lambda: clock.now)
    real = export.chunks

    def chunks(*args):
        runs.append(args[1])
        return real(*args)

    monkeypatch.setattr(export, "chunks", chunks)
    ctx = SimpleNamespace(chat=SimpleNamespace(root=tmp_path, exports={}, export_cache=export.Cache()),
                          live_states=lambda _: {A: (False, time.time())})

    def add(session, text, off=()):
        """방송 중 파일 하나. off를 주면 그 시각들에 받은 방송 밖 파일도 둔다."""
        write(session, f"room/{session}_live.jsonl", json.dumps({"n": text}) + "\n")
        if off:
            write(session, f"room/{session}_off.jsonl", "".join(json.dumps({"recordedAt": t.isoformat()}) + "\n" for t in off))
        if not any(v[1] == session for v in videos):
            videos.append((A, session, f"live/chzzk/room/202601/{session}.mp4"))

    def write(session, name, text):
        data = text.encode()
        (tmp_path / "room").mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)
        with closing(catalog.connect(tmp_path)) as db:
            db.execute("INSERT OR REPLACE INTO files(path,offset,channel,session,opened,valid) VALUES(?,?,?,?,1,1)",
                       (name, len(data), A, session))
            db.commit()

    def listing():
        with reader.open_index(tmp_path) as db:
            return export.manifest(db, ctx)

    return SimpleNamespace(ctx=ctx, add=add, listing=listing, runs=runs, clock=clock, videos=videos, root=tmp_path)


def test_manifest_is_reused_for_a_minute(made):
    """한 번 만든 목록은 색인이 바뀌어도 60초 동안 그대로 돌려주고, 지나면 그때의 색인으로 다시 만든다."""
    made.add("1", "a")
    first = made.listing()
    assert len(first["files"]) == 1 and len(made.runs) == 2  # 방송 중·방송 밖 한 번씩
    made.add("2", "b")
    made.clock.now += 60
    assert made.listing() == first and len(made.runs) == 2
    made.clock.now += 1
    assert len(made.listing()["files"]) == 2 and len(made.runs) == 6
    with closing(catalog.connect(made.root)) as db:
        db.execute("UPDATE files SET valid=0 WHERE session='2'")
        db.commit()
    made.clock.now += 61
    got = made.listing()
    assert got["files"] == first["files"] and got["pending"] == 1


def test_growing_off_chat_does_not_repack(made):
    """방송 뒤 채팅이 계속 들어와도 60초 안에는 다시 압축하지 않는다. 한국 날짜가 바뀌면 곧바로 다시 만든다."""
    noon = made.clock.date
    off = [noon - timedelta(days=1), noon]
    made.add("1", "a", off)

    def days():
        return [f["path"].split(".chat-off.")[1][:8] for f in made.listing()["files"] if ".chat-off." in f["path"]]
    first = made.listing()
    assert days() == ["20260109"] and len(made.runs) == 2
    for i in range(1, 6):
        off.append(noon + timedelta(seconds=i))
        made.add("1", "a", off)
        made.clock.now += 10
        assert made.listing() == first
    assert len(made.runs) == 2
    made.clock.now += 11
    assert made.listing() == first and len(made.runs) == 4  # 오늘 몫은 빠지므로 다시 만들어도 내용은 같다
    made.clock.date = noon.replace(hour=23, minute=59)
    assert made.listing() == first and len(made.runs) == 4
    made.clock.date += timedelta(minutes=1)
    assert days() == ["20260109", "20260110"] and len(made.runs) == 6
    assert days() == ["20260109", "20260110"] and len(made.runs) == 6


def test_concurrent_listings_share_one_run(made, monkeypatch):
    """만드는 동안 들어온 요청은 색인이 그사이 바뀌어도 그 결과를 함께 쓴다."""
    made.add("1", "a")
    entered, release = threading.Event(), threading.Event()
    slow = export.chunks

    def chunks(*args):
        entered.set()
        assert release.wait(10)
        return slow(*args)

    monkeypatch.setattr(export, "chunks", chunks)
    arrived = threading.Semaphore(0)
    lock = made.ctx.chat.export_cache.lock

    class Lock:
        def __enter__(self):
            arrived.release()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    made.ctx.chat.export_cache.lock = Lock()
    got = []
    threads = [threading.Thread(target=lambda: got.append(made.listing())) for _ in range(5)]
    threads[0].start()
    assert entered.wait(10)
    for t in threads[1:]:
        t.start()
    for _ in threads:
        assert arrived.acquire(timeout=10)
    made.add("2", "b")
    release.set()
    for t in threads:
        t.join(10)
    assert len(got) == 5 and all(g == got[0] for g in got) and len(made.runs) == 2
    made.clock.now += 61
    assert len(made.listing()["files"]) == 2


def test_failed_run_is_not_cached(made):
    made.add("1", "a")
    path = made.root / "room/1_live.jsonl"
    data = path.read_bytes()
    path.write_bytes(b"")
    with pytest.raises(ValueError):
        made.listing()
    path.write_bytes(data)
    assert len(made.listing()["files"]) == 1


def test_earlier_listing_can_still_be_downloaded(made, monkeypatch):
    """다른 클라이언트가 새 목록을 받아도 앞 목록의 식별자는 15분 동안 남고, 오래된 것부터 지운다."""
    monkeypatch.setattr(export, "CACHE_SECONDS", -1)
    exports = lambda: made.ctx.chat.exports
    idents = []
    for i in range(4):
        made.add(str(i), f"a{i}")
        idents.append(next(f["id"] for f in made.listing()["files"] if f["path"].endswith(f"/{i}.chat.jsonl.gz")))
        made.clock.now += 1
    plan = exports()[idents[0]]
    made.videos.pop(0)
    made.clock.now += 600
    assert idents[0] not in [f["id"] for f in made.listing()["files"]]
    data = b"".join(export.download(made.root, exports()[idents[0]]))
    assert hashlib.sha256(data).hexdigest() == plan[0]["sha256"]
    (made.root / "room/0_live.jsonl").write_bytes(b'{"n": "xx"}\n')
    with pytest.raises(ValueError):  # 남겨 둔 계획도 내용이 바뀌었으면 끝까지 주지 않는다
        b"".join(export.download(made.root, exports()[idents[0]]))
    made.clock.now += export.KEEP_SECONDS - 300
    made.listing()
    assert idents[0] not in exports() and set(idents[1:]) <= set(exports())
    # 수가 넘치면 지난 목록의 것만 오래된 순서로 지운다. 지금 목록은 지우지 않는다
    monkeypatch.setattr(export, "KEEP_MAX", 2)
    made.clock.now += 1
    made.videos.pop(0)
    made.listing()
    made.clock.now += 1
    made.videos.pop(0)
    made.listing()
    made.clock.now += 1
    made.add("8", "b")
    made.add("9", "c")
    made.videos[:] = [v for v in made.videos if v[1] in ("8", "9")]
    now = {f["id"] for f in made.listing()["files"]}
    assert len(now) == 2 and set(exports()) == now | {idents[2], idents[3]}
