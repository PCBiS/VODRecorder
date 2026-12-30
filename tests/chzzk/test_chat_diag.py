import asyncio
import gzip
import json
import os
import stat
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from chat_worker import chzzk, compare, diag
from chat_worker.__main__ import Worker
from chat_worker.archive import Broadcast
from chat_worker.protocol import Channel

CHANNEL = Channel("a" * 32, "채널")
NOW = datetime(2026, 12, 14, 18, 2, 3, tzinfo=UTC)
SHOW = Broadcast("room", "123", "2026-12-15 03:02:03", "제목", "live", NOW)
MARK = "UNIQUEMARK7731"
T0 = 1797271323000


def msg(n=0, **extra):
    base = dict(msgTime=T0 + n * 1000, msg=f"text-{MARK}-{n}", msgTypeCode=1,
                profile=json.dumps(dict(nickname=f"nick-{MARK}", userIdHash=f"uid-{MARK}")))
    return base | extra


class Ws:
    def __init__(self, frames):
        self.frames = list(frames)

    async def send(self, data):
        pass

    async def recv(self):
        if not self.frames:
            raise OSError("end")
        frame = self.frames.pop(0)
        return frame if isinstance(frame, str) else json.dumps(frame)


CONNECT = dict(cmd=10100, bdy=dict(sid="s"))


def make(tmp_path, monkeypatch, on=True):
    if on:
        monkeypatch.setenv("CHAT_DIAG", "1")
    else:
        monkeypatch.delenv("CHAT_DIAG", raising=False)
    (tmp_path / "q").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    worker = Worker(tmp_path / "q", tmp_path / "data", CHANNEL)
    worker.show = SHOW
    worker.next_check = float("inf")
    return worker


def feed(worker, frames):
    async def go():
        with pytest.raises(OSError):
            await chzzk.receive(Ws(frames), "room", "tok", lambda: worker.transition("connected"),
                                worker.save, None, worker.diag)
    asyncio.run(go())


def lines(worker_or_root):
    base = worker_or_root / ".chat-diag" / CHANNEL.channel_id
    rows = []
    for path in sorted(base.glob("events-*.jsonl")):
        rows += [json.loads(line) for line in path.read_text().splitlines()]
    return rows


def archived(root):
    return sorted(p for p in root.rglob("*.jsonl") if ".chat-diag" not in p.parts)


def test_off_writes_nothing(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch, on=False)
    assert worker.diag is None
    feed(worker, [CONNECT, dict(cmd=93101, bdy=[msg(1), 5, msg(1)])])
    assert worker.count == 1
    assert not (tmp_path / "data" / ".chat-diag").exists()
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == [worker.archive.name]
    monkeypatch.setenv("CHAT_DIAG", "0")
    assert Worker(tmp_path / "q", tmp_path / "data", CHANNEL).diag is None


def test_on_fingerprints_and_privacy(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    data = tmp_path / "data"
    hidden = msg(2, msgStatusType="HIDDEN")
    feed(worker, [CONNECT, dict(cmd=15101, bdy=dict(messageList=[msg(1), hidden])),
                  dict(cmd=93101, bdy=[msg(1), msg(3, msgTypeCode=10)])])
    rows = lines(data)
    recv = [r for r in rows if r["stage"] == "recv"]
    save = [r for r in rows if r["stage"] == "save"]
    assert [r["fp"] for r in recv] == [r["fp"] for r in save]
    assert [r["result"] for r in save] == ["saved", "saved", "duplicate", "saved"]
    assert [r["recent"] for r in recv] == [True, True, False, False]
    assert recv[0]["cmd"] == 15101 and recv[0]["code"] == 1 and recv[0]["t"] == T0 + 1000
    assert [r["n"] for r in rows if r["stage"] == "batch"] == [2]
    # comparator fingerprint of the stored record equals the receipt fingerprint
    stored = [json.loads(line) for line in archived(data)[0].read_text().splitlines()]
    assert [r["message"] for r in stored][1] == "[블라인드 처리됨]"
    key = (data / ".chat-diag" / CHANNEL.channel_id / "key").read_bytes()
    fps = [diag.digest(key, r["messageAt"], r["user"]["id"] or r["user"]["nickname"], r["message"], r["event"])
           for r in stored]
    assert fps == [r["fp"] for r in save if r["result"] == "saved"]
    # privacy: no text, nickname, uid hash anywhere under the diag tree
    base = data / ".chat-diag"
    blob = b"".join(p.read_bytes() for p in base.rglob("*") if p.is_file() and p.name != "key")
    assert MARK.encode() not in blob and "블라인드".encode() not in blob
    worker.diag.flush()
    counters = json.loads((base / CHANNEL.channel_id / "counters.json").read_text())["counters"]
    assert counters["save_saved"] == 3 and counters["save_duplicate"] == 1
    # permissions
    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    assert stat.S_IMODE((base / CHANNEL.channel_id).stat().st_mode) == 0o700
    for path in (base / CHANNEL.channel_id).iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_reject_reasons(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    early = dict(cmd=93101, bdy=[msg(9)])
    items = [5, msg(1, msgTypeCode=99), msg(2, msg=12345), msg(3, msgTime=None, messageTime=None), msg(4)]
    feed(worker, [early, "[1]", CONNECT, "not json", dict(cmd=93101, bdy=dict(a=1)),
                  dict(cmd=15101, bdy=dict(messageList=items)), dict(cmd=7777, bdy=1)])
    rows = lines(tmp_path / "data")
    rejects = [(r["reason"], r["code"], r["t"]) for r in rows if r["stage"] == "reject"]
    early_fp = [r.get("fp") for r in rows if r["stage"] == "reject" and r["reason"] == "before_connected"]
    assert len(early_fp) == 1 and len(early_fp[0]) == 32
    assert all("fp" not in r for r in rows if r["stage"] == "reject" and r["reason"] != "before_connected")
    assert rejects == [("before_connected", 1, T0 + 9000), ("frame_not_object", None, None),
                       ("frame_not_object", None, None), ("payload_not_list", None, None),
                       ("not_dict", None, None), ("unknown_code", 99, T0 + 1000),
                       ("bad_type", 1, T0 + 2000), ("bad_time", 1, None)]
    assert sum(r["stage"] == "recv" for r in rows) == 1
    assert worker.count == 1
    worker.diag.flush()
    counters = json.loads((tmp_path / "data/.chat-diag" / CHANNEL.channel_id / "counters.json").read_text())
    assert counters["counters"]["frame_other_cmd"] == 1
    assert counters["counters"]["reject_bad_type"] == 1
    # rejected items never get a save line
    assert all("fp" in r for r in rows if r["stage"] == "save")


def test_save_drop_paths(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    data = tmp_path / "data"
    results = []

    def run(item):
        try:
            worker.save(item, False)
        except (OSError, ValueError):
            pass
        results.append([r["result"] for r in lines(data) if r["stage"] == "save"][-1])

    run(msg(1))
    run(msg(1))
    run(msg(2, extras='{"a":NaN}'))
    worker.next_check = 0
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=0))
    run(msg(3))
    monkeypatch.undo()
    worker.next_check = float("inf")
    worker.paused = False
    path = archived(data)[0]
    path.with_suffix(".jsonl.gz").touch()
    run(msg(4))
    path.with_suffix(".jsonl.gz").unlink()
    path.unlink()
    path.parent.rmdir()
    (data / worker.archive.name).symlink_to(data)
    run(msg(5))
    assert results == ["saved", "duplicate", "encode_error", "low_space", "sealed", "append_error"]
    # rejected item: no save line, one counter
    before = len([r for r in lines(data) if r["stage"] == "save"])
    worker.save(5, False)
    assert len([r for r in lines(data) if r["stage"] == "save"]) == before


def test_lifecycle_lines(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    worker.diag.event("connect")
    feed(worker, [CONNECT])
    worker.diag.event("error", exc="OSError")
    worker.diag.event("disconnect")
    rows = [r for r in lines(tmp_path / "data") if r["stage"] == "life" and r["what"] != "primed"]
    assert [r["what"] for r in rows] == ["connect", "connected", "error", "disconnect"]
    assert all(r["room"] == "room" and r["kind"] == "live" and r["sid"] == "123" for r in rows)
    assert rows[0]["conn"] == 1 and rows[2]["exc"] == "OSError"


def test_run_loop_lifecycle(tmp_path, monkeypatch):
    try:
        import websockets.exceptions  # noqa: F401
    except ImportError:  # the run loop only needs the exception class
        import sys
        import types
        package, module = types.ModuleType("websockets"), types.ModuleType("websockets.exceptions")
        module.WebSocketException = type("WebSocketException", (Exception,), {})
        monkeypatch.setitem(sys.modules, "websockets", package)
        monkeypatch.setitem(sys.modules, "websockets.exceptions", module)
    worker = make(tmp_path, monkeypatch)
    worker.delay = 0.001

    async def lookup(urgent=False):
        return SHOW

    async def session():
        raise OSError("down")

    monkeypatch.setattr(worker, "lookup", lookup)
    monkeypatch.setattr(worker, "session", session)

    async def go():
        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    rows = [r for r in lines(tmp_path / "data") if r["stage"] == "life" and r["what"] != "primed"]
    # connect/disconnect lines now come from the receive links (tests/chzzk/test_chat_dual.py), not from run()
    first = [(r["what"], r.get("exc") or r.get("state")) for r in rows][:2]
    assert first == [("error", "OSError"), ("state", "retry")]


def test_diag_failure_never_breaks_collection(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)

    def boom(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(worker.diag, "put", boom)
    feed(worker, [CONNECT, dict(cmd=93101, bdy=[msg(1)])])
    assert worker.count == 1
    assert worker.diag.counts["diag_error"] >= 1


def test_key_reuse_expiry_and_symlink(tmp_path, monkeypatch):
    first = make(tmp_path, monkeypatch)
    base = tmp_path / "data/.chat-diag" / CHANNEL.channel_id
    key = (base / "key").read_bytes()
    assert len(key) == 32
    first.diag.event("connect")
    old = base / "events-20200101.jsonl"
    old.write_text("{}\n")
    stale = time.time() - 8 * 86400
    os.utime(old, (stale, stale))
    fresh = base / "events-20200102.jsonl"
    fresh.write_text("{}\n")
    keep = base / "other.txt"
    keep.write_text("x")
    os.utime(keep, (stale, stale))
    again = Worker(tmp_path / "q", tmp_path / "data", CHANNEL)
    assert (base / "key").read_bytes() == key
    assert not old.exists() and fresh.exists() and keep.exists()
    assert again.diag.dfd is not None
    # a linked diag root disables diagnostics but not collection
    other = tmp_path / "other"
    other.mkdir()
    (other / "data").mkdir()
    (other / "data" / ".chat-diag").symlink_to(tmp_path)
    monkeypatch.setenv("CHAT_DIAG", "1")
    worker = Worker(tmp_path / "q", other / "data", CHANNEL)
    worker.show = SHOW
    worker.next_check = float("inf")
    feed(worker, [CONNECT, dict(cmd=93101, bdy=[msg(1)])])
    assert worker.count == 1 and worker.diag.dfd is None
    assert not (tmp_path / CHANNEL.channel_id).exists()


# comparator

def row(n, sid="1", kind="live", event="chat", text=None, uid="u", channel=CHANNEL.channel_id, recent=False,
        at=None):
    at = at or datetime.fromtimestamp((T0 + n * 1000) / 1000, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")
    return dict(schemaVersion=1, messageAt=at, streamer=dict(channelId=channel, name="n"),
                broadcast=dict(sessionId=sid, kind=kind), event=event, user=dict(id=uid, nickname="nick-" + MARK),
                message=text if text is not None else f"text-{MARK}-{n}", recent=recent)


def write(path, rows, gz=False, junk=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + "".join(j + "\n" for j in junk)
    if gz:
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write(data)
    else:
        path.write_text(data, encoding="utf-8")


def run(tmp_path, *extra, new, ref):
    out = tmp_path / "out.json"
    code = compare.main(["--new", *map(str, new), "--ref", *map(str, ref), "--out", str(out), *extra])
    return code, json.loads(out.read_text())


def clean_diag(tmp_path, log=(), counters=None, name="clean"):
    base = tmp_path / name
    base.mkdir()
    (base / "key").write_bytes(bytes(range(32)))
    (base / "events-20261215.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log))
    if counters is not False:
        (base / "counters.json").write_text(json.dumps(dict(version=1, counters=counters or {})))
    return base


def test_compare_pass_and_multiset(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a_live.jsonl", [row(1, sid="1"), row(2, sid="1"), row(2, sid="1"), row(3, recent=True)],
          junk=["{bad", "[]", '{"messageAt":1}'])
    write(ref / "a_live.jsonl.gz", [row(1), row(2), row(2), row(3, recent=True)], gz=True)
    code, result = run(tmp_path, "--channel", CHANNEL.channel_id, new=[new], ref=[ref])
    # no --diag: rejected frames cannot be judged, so the run holds even though nothing differs
    assert code == 3 and result["verdict"] == "hold" and result["exact_match"] is True and result["common"] == 4
    code, result = run(tmp_path, "--channel", CHANNEL.channel_id, "--diag", str(clean_diag(tmp_path)), new=[new], ref=[ref])
    assert code == 0 and result["verdict"] == "pass"
    assert result["new"]["total"] == 4 and result["new"]["duplicate_records"] == 1
    assert result["new"]["recent"] == 1 and result["ref"]["recent"] == 1
    assert result["malformed"] == dict(new=3, ref=0)
    assert result["new"]["events"] == {"chat": 4}


def test_compare_only_sides_window_and_broadcasts(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "x/live.jsonl", [row(1), row(2), row(5, sid="9"), row(50), row(1, channel="b" * 32)])
    write(new / "x/off.jsonl", [row(3, kind="off", sid="2")])
    write(ref / "y.jsonl", [row(1), row(3, sid="2", kind="off"), row(4, sid="2", kind="off"), row(60),
                            row(2, text="different")])
    start = datetime.fromtimestamp((T0 + 0) / 1000, UTC).isoformat()
    end = datetime.fromtimestamp((T0 + 10_000) / 1000, UTC).isoformat()
    code, result = run(tmp_path, "--channel", CHANNEL.channel_id, "--from", start, "--to", end, new=[new], ref=[ref])
    assert code == 1 and result["verdict"] == "fail" and result["exact_match"] is False
    assert result["only_new_review"] == 2
    assert result["common"] == 2
    assert [e["event"] for e in result["only_new"]] == ["chat", "chat"]
    assert {e["sessionId"] for e in result["only_new"]} == {"1", "9"}
    assert len(result["only_ref"]) == 2 and result["ref"]["total"] == 4
    by = {b["sessionId"]: b for b in result["broadcasts"]}
    assert by["2"] == dict(sessionId="2", new=1, ref=2, common=1, only_new=0, only_ref=1, new_copies=0, ref_copies=0,
                           kind="off", only_ref_pct=50.0, verdict="fail")
    assert by["1"]["ref"] == 2 and by["1"]["common"] == 1 and by["1"]["only_ref"] == 1 and by["1"]["only_new"] == 1
    assert by["9"]["only_new"] == 1 and by["9"]["ref"] == 0
    # window is half-open: --to equal to a record excludes it
    end = datetime.fromtimestamp((T0 + 3000) / 1000, UTC).isoformat()
    _, result = run(tmp_path, "--channel", CHANNEL.channel_id, "--from", start, "--to", end, new=[new], ref=[ref])
    assert result["new"]["total"] == 2 and result["ref"]["total"] == 2


def test_compare_text_only_with_show(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [row(1)])
    write(ref / "a.jsonl", [row(1), row(2)])
    out = tmp_path / "plain.json"
    compare.main(["--new", str(new), "--ref", str(ref), "--out", str(out)])
    assert MARK not in out.read_text()
    _, shown = run(tmp_path, "--show", new=[new], ref=[ref])
    assert shown["only_ref"][0]["message"] == f"text-{MARK}-2" and shown["only_ref"][0]["nickname"] == "nick-" + MARK


def synthetic_diag(tmp_path):
    base = tmp_path / "diag"
    base.mkdir()
    key = bytes(range(32))
    (base / "key").write_bytes(key)
    fp = lambda r: diag.digest(key, r["messageAt"], r["user"]["id"], r["message"], r["event"])
    rows = {n: row(n) for n in range(1, 9)}
    ts = lambda n: T0 + n * 1000 + 50
    log = [dict(ts=T0 + 100, conn=1, stage="life", what="connect"), dict(ts=T0 + 200, conn=1, stage="life", what="connected"),
           dict(ts=T0 + 4500, conn=1, stage="life", what="disconnect"),
           dict(ts=T0 + 6500, conn=2, stage="life", what="connect"), dict(ts=T0 + 6600, conn=2, stage="life", what="connected"),
           dict(ts=ts(1), stage="recv", fp=fp(rows[1]), t=T0 + 1000),
           dict(ts=ts(1), stage="save", fp=fp(rows[1]), result="saved"),
           dict(ts=ts(2), stage="recv", fp=fp(rows[2]), t=T0 + 2000),
           dict(ts=ts(2), stage="save", fp=fp(rows[2]), result="duplicate"),
           dict(ts=ts(3), stage="recv", fp=fp(rows[3]), t=T0 + 3000),
           dict(ts=ts(5), stage="reject", reason="bad_type", t=T0 + 5000),
           dict(ts=T0 + 7000, stage="reject", reason="before_connected", t=T0 + 8000, fp=fp(rows[8]))]
    (base / "events-20261215.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log) + "garbage\n")
    return base, rows


def test_compare_diag_classification(tmp_path):
    base, rows = synthetic_diag(tmp_path)
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [])
    write(ref / "a.jsonl", [rows[n] for n in range(1, 9)])
    code, result = run(tmp_path, "--diag", str(base), new=[new], ref=[ref])
    got = {(int(compare.when(e["messageAt"]).timestamp() * 1000) - T0) // 1000: (e["cls"], e["detail"])
           for e in result["only_ref"]}
    assert got == {
        1: ("received_and_saved", ["saved"]),
        2: ("received_then_dropped", ["duplicate"]),
        3: ("received_no_save_result", []),
        4: ("not_received_while_connected", []),   # before the disconnect at +4.5 s
        5: ("rejected_candidate", ["bad_type"]),
        6: ("not_received_while_disconnected", []),
        7: ("not_received_while_connected", []),   # open span after the reconnect
        8: ("received_then_rejected", ["before_connected"]),
    }
    assert result["diag"]["connected_spans"] == 2 and result["diag"]["malformed"] == 1
    assert all(len(e["fp"]) == 32 for e in result["only_ref"])
    assert MARK not in json.dumps(result)


def test_compare_new_only_needs_review(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [row(1), row(2)])
    write(ref / "a.jsonl", [row(1)])
    code, result = run(tmp_path, new=[new], ref=[ref])
    assert code == 3 and result["verdict"] == "hold" and result["exact_match"] is False
    assert result["only_new_review"] == 1 and result["only_ref"] == []
    assert result["relative"]["new_not_worse"] is True and result["broadcasts"][0]["verdict"] == "pass"


def test_compare_untimed_reject_and_killed_worker_span(tmp_path):
    base = tmp_path / "diag"
    base.mkdir()
    key = bytes(range(32))
    (base / "key").write_bytes(key)
    log = [dict(ts=T0 + 100, stage="life", what="connect", run="r1"),
           dict(ts=T0 + 200, stage="life", what="connected", run="r1"),
           # worker killed: no disconnect, restarted later with a new run id
           dict(ts=T0 + 9000, stage="life", what="connect", run="r2"),
           dict(ts=T0 + 9500, stage="life", what="connected", run="r2"),
           dict(ts=T0 + 2100, stage="reject", reason="bad_time", t=None),
           dict(ts=T0 + 2200, stage="reject", reason="frame_not_object", t=None)]
    (base / "events-20261215.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log))
    info = compare.read_diag(base)
    assert info["spans"][0] == (T0 + 200, T0 + 9000) and info["spans"][1][0] == T0 + 9500
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [])
    write(ref / "a.jsonl", [row(2), row(20)])
    _, result = run(tmp_path, "--diag", str(base), new=[new], ref=[ref])
    got = {e["messageAt"]: (e["cls"], e["detail"]) for e in result["only_ref"]}
    assert sorted(got.values()) == [("not_received_while_connected", []),
                                    ("rejected_candidate_untimed", ["bad_time"])]


def write_life(tmp_path, log):
    base = tmp_path / "diag"
    base.mkdir()
    (base / "key").write_bytes(bytes(range(32)))
    (base / "events-20261215.jsonl").write_text("".join(json.dumps(dict(stage="life", **x)) + "\n" for x in log))
    return base


def life(ts, what, link=None, run="r1"):
    return dict(ts=T0 + ts, what=what, run=run, **({} if link is None else dict(link=link)))


def test_compare_spans_union_over_links(tmp_path):
    log = [life(100, "connect", 0), life(200, "connected", 0),
           life(1000, "connect", 1), life(1100, "connected", 1),
           life(3000, "disconnect", 0),                      # link 1 still connected: no gap
           life(5000, "disconnect", 1),
           life(7000, "connect", 0), life(7100, "connected", 0),
           life(7200, "connect", 1), life(7300, "connected", 1),
           life(8000, "disconnect", 0), life(9000, "disconnect", 1)]
    info = compare.read_diag(write_life(tmp_path, log))
    assert info["spans"] == [(T0 + 200, T0 + 5000), (T0 + 7100, T0 + 9000)]
    meta = lambda n: dict(at=row(n)["messageAt"], who="u", text=f"text-{MARK}-{n}", event="chat")
    # +4 s is inside only because link 1 is connected; +6 s is between the spans
    assert compare.classify(info, meta(4))[1]["cls"] == "not_received_while_connected"
    assert compare.classify(info, meta(6))[1]["cls"] == "not_received_while_disconnected"
    assert compare.classify(info, meta(8.5))[1]["cls"] == "not_received_while_connected"


def test_compare_spans_old_logs_and_run_change(tmp_path):
    # lines without link are link 0 (older logs); a new run closes every open link of the old one
    old = [life(100, "connect"), life(200, "connected"), life(3000, "disconnect"),
           life(4000, "connect"), life(4100, "connected")]
    assert compare.read_diag(write_life(tmp_path, old))["spans"] == [(T0 + 200, T0 + 3000), (T0 + 4100, float("inf"))]
    (tmp_path / "diag" / "events-20261215.jsonl").unlink()
    killed = [life(100, "connected", 0), life(150, "connected", 1), life(6000, "connect", 0, run="r2")]
    assert compare.read_diag(tmp_path / "diag")["spans"] == []
    (tmp_path / "diag" / "events-20261215.jsonl").write_text(
        "".join(json.dumps(dict(stage="life", **x)) + "\n" for x in killed))
    assert compare.read_diag(tmp_path / "diag")["spans"] == [(T0 + 100, T0 + 6000)]


def test_diag_folder_ignored_by_catalog(tmp_path, monkeypatch):
    from chat_worker import catalog
    worker = make(tmp_path, monkeypatch)
    feed(worker, [CONNECT, dict(cmd=93101, bdy=[msg(1), msg(2)])])
    data = tmp_path / "data"
    assert any((data / ".chat-diag" / CHANNEL.channel_id).glob("events-*.jsonl"))
    db = catalog.connect(data)
    try:
        assert catalog.scan(db, data) == 0
        paths = {r[0] for r in db.execute("SELECT path FROM files")}
    finally:
        db.close()
    assert paths and not any(".chat-diag" in p for p in paths)


# verdicts

def iso(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def judged(tmp_path, only_ref, total=500, with_diag=True):
    tmp_path.mkdir(exist_ok=True)
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(ref / "a.jsonl", [row(n) for n in range(total)])
    write(new / "a.jsonl", [row(n) for n in range(only_ref, total)])
    extra = ["--diag", str(clean_diag(tmp_path))] if with_diag else []
    return run(tmp_path, *extra, new=[new], ref=[ref])


def test_verdict_boundary_is_integer_point_two_percent(tmp_path):
    code, result = judged(tmp_path / "one", 1)
    assert code == 0 and result["verdict"] == "pass" and result["broadcasts"][0]["only_ref_pct"] == 0.2
    code, result = judged(tmp_path / "two", 2)
    assert code == 1 and result["verdict"] == "fail" and result["broadcasts"][0]["only_ref_pct"] == 0.4
    assert result["verdict_reasons"]


def test_verdict_hold_without_ref_or_diag_or_broadcast(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [row(1)])
    write(ref / "a.jsonl", [])
    diag_dir = str(clean_diag(tmp_path))
    code, result = run(tmp_path, "--diag", diag_dir, new=[new], ref=[ref])
    assert code == 3 and result["broadcasts"][0]["verdict"] == "hold" and result["broadcasts"][0]["only_ref_pct"] is None
    write(new / "a.jsonl", [])
    code, result = run(tmp_path, "--diag", diag_dir, new=[new], ref=[ref])
    assert code == 3 and result["broadcasts"] == [] and result["verdict"] == "hold"
    code, result = judged(tmp_path / "nodiag", 0, with_diag=False)
    assert code == 3 and "diag" not in result and result["verdict"] == "hold"


def test_verdict_diag_error_and_missing_counters(tmp_path):
    for n, counters, want in ((0, dict(diag_error=2), 3), (1, False, 3), (2, dict(recv=5), 0)):
        (tmp_path / str(n)).mkdir()
        base = clean_diag(tmp_path / str(n), counters=counters)
        new, ref = tmp_path / str(n) / "new", tmp_path / str(n) / "ref"
        write(new / "a.jsonl", [row(1)])
        write(ref / "a.jsonl", [row(1)])
        code, result = run(tmp_path / str(n), "--diag", str(base), new=[new], ref=[ref])
        assert code == want, (n, result["verdict_reasons"])
        assert result["diag"]["diag_error"] == {0: 2, 1: None, 2: 0}[n]


def rejects_log(fp):
    ok = lambda n: dict(ts=T0 + n * 1000, stage="reject")
    return [
        ok(1) | dict(reason="bad_type", code=1, t=T0 + 1000),                      # supported
        ok(2) | dict(reason="before_connected", code=10, t=T0 + 2000, fp="f" * 32),  # supported, never stored
        ok(3) | dict(reason="before_connected", code=1, t=T0 + 3000, fp=fp),       # stored elsewhere: excluded
        ok(4) | dict(reason="not_dict", code=None, t=None),                         # unclassified
        ok(5) | dict(reason="unknown_code", code=99, t=T0 + 5000),                  # unsupported
        ok(6) | dict(reason="frame_not_object", code=None, t=None),                 # ignored
        ok(7) | dict(reason="bad_time", code=1, t=None),                            # supported, by ts
        ok(700) | dict(reason="bad_type", code=1, t=T0 + 700_000),                  # outside the window
        ok(8) | dict(reason="bad_type", code=1, t=T0 + 800_000),                    # t outside though ts inside
        dict(ts=T0 + 900_000, stage="reject", reason="bad_time", code=1, t=None),   # ts outside
        dict(ts=T0 + 3500, stage="save", fp=fp, result="saved"),
    ]


def test_reject_classification_window_and_exclusions(tmp_path):
    base = clean_diag(tmp_path, rejects_log("a" * 32) + [dict(ts=T0 + 3600, stage="save", fp="a" * 32, result="saved")])
    info = compare.read_diag(base)
    found = compare.summarize_rejects(info, compare.when(iso(T0)), compare.when(iso(T0 + 100_000)))
    assert (found["supported"], found["unclassified"], found["unsupported"]) == (3, 1, 1)
    assert found["before_connected_saved"] == 1
    assert found["by_reason"]["before_connected"] == 2 and "bad_time" in found["by_reason"]
    everything = compare.summarize_rejects(info)
    assert everything["supported"] == 6 and everything["by_reason"]["bad_type"] == 3
    # an unsaved fingerprint stays supported
    base = clean_diag(tmp_path, rejects_log("a" * 32)[:-1] + [dict(ts=T0, stage="save", fp="a" * 32, result="encode_error")], name="c2")
    found = compare.summarize_rejects(compare.read_diag(base), compare.when(iso(T0)), compare.when(iso(T0 + 100_000)))
    assert found["supported"] == 4 and found["before_connected_saved"] == 0


def test_reject_makes_run_fail_and_counts_unsupported_only(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [row(1)])
    write(ref / "a.jsonl", [row(1)])
    only_unsupported = [dict(ts=T0 + 1, stage="reject", reason="unknown_code", code=99, t=T0 + 1)]
    base = clean_diag(tmp_path, only_unsupported)
    code, result = run(tmp_path, "--diag", str(base), "--from", iso(T0), "--to", iso(T0 + 10_000), new=[new], ref=[ref])
    assert code == 0 and result["diag"]["rejects"]["unsupported"] == 1
    bad = [dict(ts=T0 + 1, stage="reject", reason="bad_type", code=30, t=T0 + 1)]
    base = clean_diag(tmp_path, bad, name="d2")
    code, result = run(tmp_path, "--diag", str(base), "--from", iso(T0), "--to", iso(T0 + 10_000), new=[new], ref=[ref])
    assert code == 1 and result["verdict"] == "fail"


def test_unclassified_reject_is_reported_without_affecting_verdict(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    write(new / "a.jsonl", [row(1)])
    write(ref / "a.jsonl", [row(1)])
    unclassified = dict(ts=T0 + 1, stage="reject", reason="not_dict", code=None, t=None)
    supported = dict(ts=T0 + 2, stage="reject", reason="bad_type", code=30, t=T0 + 2)
    cases = (
        ("pass", 0, [unclassified], 0, []),
        ("fail", 1, [unclassified, supported], 0, ["rejects of supported kinds: 1"]),
        ("hold", 3, [unclassified], 1, ["diag_error is 1"]),
    )
    for verdict, exit_code, rejects, diag_error, reasons in cases:
        base = clean_diag(tmp_path, rejects, counters=dict(diag_error=diag_error), name=verdict)
        code, result = run(tmp_path, "--diag", str(base), new=[new], ref=[ref])
        assert code == exit_code and result["verdict"] == verdict
        assert result["diag"]["rejects"]["unclassified"] == 1
        assert result["verdict_reasons"] == reasons


def test_matching_prefers_same_broadcast(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    # the same key sits in broadcasts 1 and 2; new has it only in 2, ref has it in both.
    # The broadcast-2 copy pairs; the extra broadcast-1 copy is not a miss (new has the key) and is reported apart.
    write(new / "a.jsonl", [row(1, sid="2"), row(2, sid="1")])
    write(ref / "a.jsonl", [row(1, sid="1"), row(1, sid="2"), row(2, sid="1")])
    _, result = run(tmp_path, new=[new], ref=[ref])
    by = {b["sessionId"]: b for b in result["broadcasts"]}
    assert (by["1"]["common"], by["1"]["only_ref"], by["1"]["ref_copies"], by["1"]["only_new"]) == (1, 0, 1, 0)
    assert (by["2"]["common"], by["2"]["only_ref"], by["2"]["only_new"]) == (1, 0, 0)
    # leftovers of different broadcasts still pair with each other
    write(new / "a.jsonl", [row(1, sid="9")])
    write(ref / "a.jsonl", [row(1, sid="1")])
    _, result = run(tmp_path, new=[new], ref=[ref])
    assert result["common"] == 1 and result["only_ref"] == [] and result["only_new"] == []


# diagnostics additions

def test_save_line_carries_link(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    feed(worker, [CONNECT, dict(cmd=93101, bdy=[msg(1)])])
    saves = [r for r in lines(tmp_path / "data") if r["stage"] == "save"]
    assert [r["link"] for r in saves] == [0]
    worker.save(msg(2), False, 3)
    assert [r["link"] for r in lines(tmp_path / "data") if r["stage"] == "save"] == [0, 3]


def test_unhandled_cmd_counted_by_number(tmp_path, monkeypatch):
    worker = make(tmp_path, monkeypatch)
    feed(worker, [CONNECT, dict(cmd=7777, bdy=1), dict(cmd=7777, bdy=1), dict(cmd=123, bdy=1)])
    counts = worker.diag.counts
    assert counts["frame_other_cmd"] == 3 and counts["frame_cmd_7777"] == 2 and counts["frame_cmd_123"] == 1
    for bad in ("x", None, -1, 1000000, True, float("nan")):
        worker.diag.count_cmd(bad)
    assert counts["frame_cmd_invalid"] == 6
    worker.diag.count_cmd(999999)
    worker.diag.count_cmd(5.0)
    assert counts["frame_cmd_999999"] == 1 and counts["frame_cmd_5"] == 1
    for n in range(100, 140):
        worker.diag.count_cmd(n)
    slots = [k for k in counts if k.startswith("frame_cmd_") and k[10:].isdigit()]
    assert len(slots) == 32
    before = counts["frame_cmd_overflow"]
    worker.diag.count_cmd(7777)          # a known number still counts in its own slot
    worker.diag.count_cmd(500000)
    assert counts["frame_cmd_7777"] == 3 and counts["frame_cmd_overflow"] == before + 1
    assert counts["diag_error"] == 0
    view = worker.diag.view(1)
    view.count_cmd(7777)
    assert counts["frame_cmd_7777"] == 4
    # no event line for these frames
    assert not [r for r in lines(tmp_path / "data") if "cmd" in r and r["stage"] not in ("recv", "batch", "reject")]


def test_extra_copies_are_reported_apart_from_misses(tmp_path):
    new, ref = tmp_path / "new", tmp_path / "ref"
    # ref stored row 1 twice (a restart storing recent messages again); new stored row 2 twice; row 3 only in ref
    write(new / "a_live.jsonl", [row(1), row(2), row(2)])
    write(ref / "a_live.jsonl", [row(1), row(1), row(2), row(3)])
    code, result = run(tmp_path, "--diag", str(clean_diag(tmp_path)), new=[new], ref=[ref])
    assert len(result["ref_copies"]) == 1 and len(result["new_copies"]) == 1
    assert len(result["only_ref"]) == 1 and result["only_new"] == [] and result["only_new_review"] == 0
    assert result["broadcasts"][0]["ref_copies"] == 1 and result["broadcasts"][0]["only_ref"] == 1
    assert result["exact_match"] is False and result["relative"]["new_missing"] == 1
    # the real miss (row 3) still fails at this size; the copy alone would not
    assert code == 1 and result["verdict"] == "fail"
    write(ref / "a_live.jsonl", [row(1), row(1), row(2)])
    code, result = run(tmp_path, "--diag", str(clean_diag(tmp_path, name="c2")), new=[new], ref=[ref])
    assert code == 0 and result["verdict"] == "pass" and len(result["ref_copies"]) == 1 and result["only_ref"] == []


def test_penalty_notices_for_others_are_counted(tmp_path, monkeypatch):
    """Kick, block and penalty notices about someone else keep the link and are counted by number."""
    worker = make(tmp_path, monkeypatch)
    feed(worker, [CONNECT, dict(cmd=94005, bdy=dict(quitUserIdList=["other"])), dict(cmd=94006, bdy=dict(userId="other")),
                  dict(cmd=94015, bdy=dict(userId="other", penaltyType="BAN")), dict(cmd=93101, bdy=[msg(1)])])
    assert worker.count == 1
    worker.diag.flush()
    counters = json.loads((tmp_path / "data/.chat-diag" / CHANNEL.channel_id / "counters.json").read_text())["counters"]
    assert counters["frame_cmd_94005"] == counters["frame_cmd_94006"] == counters["frame_cmd_94015"] == 1


def test_penalty_notice_for_this_account_is_counted_before_stopping(tmp_path, monkeypatch):
    """The notice that stops a signed-in link is still counted, so the stop can be told apart from a login failure."""
    worker = make(tmp_path, monkeypatch)
    for cmd in range(100, 200):
        worker.diag.count_cmd(cmd)

    async def go():
        with pytest.raises(chzzk.Penalized):
            await chzzk.receive(Ws([CONNECT, dict(cmd=94015, bdy=dict(userId="me", penaltyType="BAN"))]), "room", "tok",
                                lambda: worker.transition("connected"), worker.save, "me", worker.diag)
    asyncio.run(go())
    worker.diag.flush()
    counters = json.loads((tmp_path / "data/.chat-diag" / CHANNEL.channel_id / "counters.json").read_text())["counters"]
    assert counters["frame_cmd_94015"] == 1

    assert counters["frame_other_cmd"] == 1
