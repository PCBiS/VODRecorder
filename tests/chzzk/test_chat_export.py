import gzip
import hashlib
import json
from contextlib import closing
from datetime import datetime, timedelta, UTC

from chat_worker import catalog
from chat_worker.archive import KST
from test_chat_integration import A, chat_dirs, chat_site

# 제목에 흔한 결합 문자(U+200D)와 전각 공백(U+3000)이 든 녹화본의 채팅도 내보낸다
TITLE = "👩\u200d💻\u3000merged"


def test_exports(chat_site, chat_dirs):
    w = chat_site
    root = chat_dirs[1]
    path = next(root.glob("*/*_live.jsonl"))
    raw = path.read_bytes()
    url = "/api/chat/exports"

    def issue(enabled):
        key = w.call("POST", "/api/keys", json=dict(name="export", scope="view", chat_read=enabled)).json()
        return {"Authorization": "Bearer " + key["value"]}
    headers = issue(True)
    denied = issue(False)
    assert w.client.get(url, headers=denied).status_code == 403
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
