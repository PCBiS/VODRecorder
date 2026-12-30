import json
from datetime import UTC, datetime

from chat_worker import compare, diag, lossmap

CHANNEL = "a" * 32
T0 = 1797271323000
KEY = bytes(range(32))

# name -> offset in ms from T0
TIMES = dict(e0=0, e1=50, e2=800, ra=900, rb=1700, rc=9000, e3=5000, e4=5900, e5=30000, e6=70000, e7=70500,
             f0=100000, f1=101000, f2=102000, f3=103000)
MISSED = dict(ref={"e0", "e1", "e2", "ra", "rb", "rc", "e5"}, single={"e0", "e1", "e3", "e6"}, dual={"e4", "e5"})


def at(name):
    return datetime.fromtimestamp((T0 + TIMES[name]) / 1000, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def row(name):
    return dict(schemaVersion=1, messageAt=at(name), streamer=dict(channelId=CHANNEL, name="n"),
                broadcast=dict(sessionId="1", kind="live"), event="chat", user=dict(id="u", nickname="nick"),
                message=f"text-{name}", recent=False)


def fp(name):
    return diag.digest(KEY, at(name), "u", f"text-{name}", "chat")


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def build(tmp_path):
    for side, missed in MISSED.items():
        write_lines(tmp_path / side / "a.jsonl", [row(n) for n in TIMES if n not in missed])
    # dual collector's diagnostics: two links, default both live
    log = []
    for name in TIMES:
        links = dict(e2=[0], e3=[1], e5=[1], e0=[], e6=[]).get(name, [0, 1])
        for link in links:
            log.append(dict(ts=T0 + TIMES[name] + (50 if link == 0 else 80), conn=1, stage="recv", link=link,
                            cmd=15101 if name == "e5" else 93101, code=1, t=T0 + TIMES[name],
                            recent=name == "e5", fp=fp(name)))
    diagdir = tmp_path / "diag"
    diagdir.mkdir()
    (diagdir / "key").write_bytes(KEY)
    (diagdir / "events-20261215.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))
    (diagdir / "counters.json").write_text(json.dumps(dict(version=1, counters=dict(
        diag_error=0, reject_unknown_code=3, frame_cmd_7777=2, recv=5))))
    # reference collector's receive log: all but e0 and e5, lagging more near the start; one early recent line
    recv = []
    for name in TIMES:
        if name in ("e0", "e5"):
            continue
        lag = 900 if TIMES[name] < 2000 else 100
        recv.append(dict(ts=T0 + TIMES[name] + lag, cmd=93101, code=1, t=T0 + TIMES[name], fp=fp(name)))
    recv.append(dict(ts=T0 + TIMES["e4"] - 1000, cmd=15101, code=1, t=T0 + TIMES["e4"], fp=fp("e4")))
    write_lines(tmp_path / "recv.jsonl", recv)
    (tmp_path / "recv.key").write_bytes(KEY)


def run(tmp_path, *extra):
    out = tmp_path / "map.json"
    code = lossmap.main(["--side", f"ref={tmp_path / 'ref'}", "--side", f"single={tmp_path / 'single'}",
                         "--side", f"dual={tmp_path / 'dual'}", "--channel", CHANNEL,
                         "--from", "2026-01-01T00:00:00Z", "--to", "2027-01-01T00:00:00Z", "--out", str(out), *extra])
    return code, json.loads(out.read_text())


def test_missed_by_pairs_events_timeline(tmp_path):
    build(tmp_path)
    code, result = run(tmp_path)
    assert code == 0 and result["union"] == 15
    assert result["sides"]["ref"]["records"] == 8
    assert result["sides"]["dual"]["received_pct"] == round(13 * 100 / 15, 3)
    assert result["missed_by"] == {"none": 5, "ref": 4, "ref+dual": 1, "ref+single": 2, "dual": 1,
                                   "single": 2}
    pair = {(p["a"], p["b"]): p for p in result["pairs"]}[("ref", "single")]
    assert (pair["missed_a"], pair["missed_b"], pair["both_missed"]) == (7, 4, 2)
    assert pair["expected_independent"] == round(7 * 4 / 15, 3)
    assert pair["expected_bucketed"] == round(5 * 3 / 7, 3)     # the first 10 s bin holds 7 records
    assert pair["ratio_bucketed"] == round(2 / (5 * 3 / 7), 3)
    only_ref = result["events"]["ref"]
    assert only_ref == dict(records=4, events_100ms=3, events_1s=2, events_10s=1, largest_10s=4)
    assert result["events"]["single"]["events_10s"] == 2
    assert "none" not in result["events"]
    single = result["timeline"]["single"]
    assert sorted(single.values()) == [1, 1] and all(k.endswith("Z") for k in single)
    assert "text-" not in json.dumps(result)


def test_diag_per_link_recv_and_arrival(tmp_path):
    build(tmp_path)
    code, result = run(tmp_path, "--diag", f"dual={tmp_path / 'diag'}",
                       "--recv", f"ref={tmp_path / 'recv.jsonl'}:{tmp_path / 'recv.key'}")
    assert code == 0
    dual = result["receipts"]["dual"]
    assert dual["per_link"] == {"link0_only": 1, "link1_only": 2, "both": 10, "neither": 2}
    assert dual["recent_fill"] == {"link0": 0, "link1": 1}
    assert dual["diag_error"] == 0 and dual["rejects"] == {"unknown_code": 3} and dual["frame_cmd"] == {"frame_cmd_7777": 2}
    ref = result["receipts"]["ref"]
    assert ref["source"] == "recv" and ref["received"] == 13 and ref["realtime"] == 13
    arrival = result["arrival_ms"][0]
    assert (arrival["a"], arrival["b"]) == ("ref", "dual")
    diff = arrival["diff"]
    # ref arrives later than dual's first link: ts_ref - ts_dual is positive; the early recent line is ignored
    assert diff["n"] == 12 and diff["median"] == 50 and diff["min"] == 20 and diff["max"] == 850
    assert arrival["around_missing"]["n"] == 6 and arrival["around_missing"]["median"] == 850
    assert "text-" not in json.dumps(result)


def test_input_errors_exit_2(tmp_path, capsys):
    build(tmp_path)
    base = ["--channel", CHANNEL, "--from", "2026-01-01T00:00:00Z", "--to", "2027-01-01T00:00:00Z"]
    assert lossmap.main(["--side", f"ref={tmp_path / 'nope'}", *base]) == 2
    assert lossmap.main(["--side", f"ref={tmp_path / 'ref'}", "--diag", f"other={tmp_path / 'diag'}", *base]) == 2
    (tmp_path / "short.key").write_bytes(b"x")
    assert lossmap.main(["--side", f"ref={tmp_path / 'ref'}", "--recv",
                         f"ref={tmp_path / 'recv.jsonl'}:{tmp_path / 'short.key'}", *base]) == 2
    assert "input error" in capsys.readouterr().err


def test_compare_module_is_importable_for_loader():
    assert compare.load and lossmap.percentile([1, 2, 3, 4], 50) == 2
