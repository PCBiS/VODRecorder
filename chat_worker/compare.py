"""Compare this worker's JSONL with the reference collector's, optionally using CHAT_DIAG logs.

python -m chat_worker.compare --new DIR --ref DIR --channel ID --from ISO --to ISO [--diag DIR] [--show]
Output carries no message text or nicknames unless --show is given.
Per-broadcast verdict: ref == 0 is "hold"; only_ref <= 0.2% of ref (integer compare) is "pass", else "fail".
Extra copies of a key the other side also has (new_copies, ref_copies) are reported apart and do not count.
With --diag, rejects inside the window are classified. Only supported kinds fail.
Overall verdict is "hold" without --diag, without any broadcast, or when the diagnostics are not trustworthy.
Exit code: 0 pass, 1 fail, 3 hold.
"""
import argparse
import bisect
import gzip
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from .archive import EVENTS
from .diag import LOG, digest

NEAR_MS = 5000
FRAME_REASONS = ("frame_not_object", "payload_not_list")
STORED = ("saved", "duplicate")
LIMIT = 500  # only_ref * LIMIT <= ref means at most 0.2%
EXIT = {"pass": 0, "fail": 1, "hold": 3}


def when(text):
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def files(paths):
    found = []
    for path in map(Path, paths):
        if path.is_dir():
            found += [p for p in path.rglob("*") if p.is_file() and p.name.endswith((".jsonl", ".jsonl.gz"))]
        else:
            found.append(path)
    return sorted(set(found))


def load(paths, channel, start, end):
    """Return (records, malformed). A record is (key, messageAt, meta)."""
    rows, bad = [], 0
    for path in files(paths):
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        at, event = row["messageAt"], row["event"]
                        user, text = row["user"], row["message"]
                        who = user.get("id") or user["nickname"]
                        stamp = when(at)
                        cid = row.get("streamer", {}).get("channelId")
                        broadcast = row.get("broadcast") or {}
                        if not all(isinstance(v, str) for v in (at, event, who, text)):
                            raise ValueError("types")
                    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                        bad += 1
                        continue
                    if (channel and cid != channel) or (start and stamp < start) or (end and stamp >= end):
                        continue
                    rows.append(((at, who, text, event), dict(
                        at=at, event=event, recent=row.get("recent"), session=broadcast.get("sessionId"),
                        kind=broadcast.get("kind"), nick=user.get("nickname"), text=text, who=who)))
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            print(f"read error {path.name}: {type(exc).__name__}", file=sys.stderr)
            bad += 1
    return rows, bad


def side(rows):
    keys = Counter(key for key, _ in rows)
    return dict(total=len(rows), events=dict(sorted(Counter(m["event"] for _, m in rows).items())),
                recent=sum(1 for _, m in rows if m["recent"]),
                duplicate_records=sum(n - 1 for n in keys.values()),
                duplicate_keys=sum(1 for n in keys.values() if n > 1))


def entry(meta, show, extra=None):
    out = dict(messageAt=meta["at"], event=meta["event"], recent=meta["recent"],
               sessionId=meta["session"], kind=meta["kind"])
    if show:
        out.update(nickname=meta["nick"], message=meta["text"])
    return out | (extra or {})


def read_diag(directory):
    directory = Path(directory)
    key = (directory / "key").read_bytes()
    if len(key) != 32:
        raise ValueError("bad key")
    recv, saves, rejects, life = defaultdict(list), defaultdict(list), [], []
    reject_fp = defaultdict(set)
    bad = 0
    try:
        counters = json.loads((directory / "counters.json").read_text(encoding="utf-8"))["counters"]
        diag_error = counters.get("diag_error", 0)
        if type(diag_error) is not int:
            diag_error = None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        counters, diag_error = None, None
    for path in sorted(directory.iterdir()):
        if not LOG.fullmatch(path.name):
            continue
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    stage, ts = row["stage"], row["ts"]
                    if type(ts) is not int:
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    bad += 1
                    continue
                if stage == "recv":
                    recv[row.get("fp")].append(row)
                elif stage == "save":
                    saves[row.get("fp")].append(row)
                elif stage == "reject":
                    rejects.append(row)
                    if row.get("fp"):
                        reject_fp[row["fp"]].add(row.get("reason"))
                elif stage == "life":
                    life.append(row)
    life.sort(key=lambda r: r["ts"])
    # One span per (run, link) from connected until that link's disconnect or next connect, or until a
    # line from another run (killed worker). Lines without `link` (older logs) belong to link 0.
    # "Connected" means any link is connected, so the spans are merged as a union.
    raw, opened = [], {}
    for row in life:
        what, link = row.get("what"), row.get("link", 0)
        for lk, (start, run) in list(opened.items()):
            if row.get("run") != run or (lk == link and what in ("connect", "disconnect")):
                raw.append((start, row["ts"]))
                del opened[lk]
        if what == "connected":
            opened[link] = (row["ts"], row.get("run"))
    raw += [(start, float("inf")) for start, _ in opened.values()]
    spans = []
    for start, end in sorted(raw):
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    by_t, untimed = defaultdict(list), []
    for row in rejects:
        if type(row.get("t")) is int:
            by_t[row["t"]].append(row.get("reason"))
        elif not row.get("fp") and row.get("reason") not in FRAME_REASONS:
            untimed.append((row["ts"], row.get("reason")))
    untimed.sort()
    stored = {fp for fp, rows in saves.items() if any(r.get("result") in STORED for r in rows)}
    return dict(key=key, recv=recv, saves=saves, rejects=rejects, stored=stored, diag_error=diag_error, counters=counters, by_t=by_t, reject_fp=reject_fp, untimed=untimed, spans=spans, malformed=bad,
                lines=dict(recv=sum(map(len, recv.values())), save=sum(map(len, saves.values())),
                           reject=len(rejects), life=len(life)))


def classify(info, meta):
    """Explain why a reference-only record is absent from the new side."""
    fp = digest(info["key"], meta["at"], meta["who"], meta["text"], meta["event"])
    ms = int(when(meta["at"]).timestamp() * 1000)
    if fp in info["recv"]:
        results = sorted({r.get("result") for r in info["saves"].get(fp, [])})
        if not results:
            return fp, dict(cls="received_no_save_result", detail=[])
        if "saved" in results:
            return fp, dict(cls="received_and_saved", detail=results)
        return fp, dict(cls="received_then_dropped", detail=results)
    if fp in info["reject_fp"]:
        return fp, dict(cls="received_then_rejected", detail=sorted(info["reject_fp"][fp]))
    if ms in info["by_t"]:
        return fp, dict(cls="rejected_candidate", detail=sorted(set(info["by_t"][ms])))
    # Rejects without a message time (e.g. bad_time) are matched by when they were logged.
    near = info["untimed"][bisect.bisect_left(info["untimed"], (ms - NEAR_MS,)):
                           bisect.bisect_right(info["untimed"], (ms + NEAR_MS, "~"))]
    if near:
        return fp, dict(cls="rejected_candidate_untimed", detail=sorted({r for _, r in near}))
    starts = [s for s, _ in info["spans"]]
    i = bisect.bisect_right(starts, ms) - 1
    inside = i >= 0 and ms <= info["spans"][i][1]
    return fp, dict(cls="not_received_while_connected" if inside else "not_received_while_disconnected", detail=[])


def summarize_rejects(info, start=None, end=None):
    """Count rejects inside [start, end) by kind. Message time `t` is used when it is an integer, else the log time."""
    lo = None if start is None else int(start.timestamp() * 1000)
    hi = None if end is None else int(end.timestamp() * 1000)
    out = dict(supported=0, unclassified=0, unsupported=0, before_connected_saved=0)
    reasons = Counter()
    for row in info["rejects"]:
        at = row["t"] if type(row.get("t")) is int else row["ts"]
        if (lo is not None and at < lo) or (hi is not None and at >= hi):
            continue
        reason, code, fp = row.get("reason"), row.get("code"), row.get("fp")
        reasons[reason] += 1
        if type(code) is int:
            if code not in EVENTS:
                out["unsupported"] += 1
            elif reason == "before_connected" and fp in info["stored"]:
                out["before_connected_saved"] += 1
            else:
                out["supported"] += 1
        elif reason not in FRAME_REASONS and reason != "before_connected":
            out["unclassified"] += 1
    return dict(out, by_reason=dict(sorted(reasons.items(), key=lambda kv: str(kv[0]))))


def pair(new_metas, ref_metas):
    """Pair equal-key records, same broadcast first. Return (pairs, only_new, only_ref)."""
    by_new, by_ref = defaultdict(list), defaultdict(list)
    for meta in new_metas:
        by_new[meta["session"]].append(meta)
    for meta in ref_metas:
        by_ref[meta["session"]].append(meta)
    pairs, rest_new, rest_ref = [], [], []
    for sid in sorted(by_new.keys() | by_ref.keys(), key=str):
        a, b = by_new.get(sid, []), by_ref.get(sid, [])
        n = min(len(a), len(b))
        pairs += list(zip(a[:n], b[:n]))
        rest_new += a[n:]
        rest_ref += b[n:]
    n = min(len(rest_new), len(rest_ref))
    pairs += list(zip(rest_new[:n], rest_ref[:n]))
    return pairs, rest_new[n:], rest_ref[n:]


def judge(result, info):
    reasons, hold, fail = [], False, False
    for row in result["broadcasts"]:
        ref = row["ref"]
        row["only_ref_pct"] = round(row["only_ref"] * 100 / ref, 3) if ref else None
        row["verdict"] = "hold" if ref == 0 else "pass" if row["only_ref"] * LIMIT <= ref else "fail"
        if row["verdict"] == "fail":
            fail = True
            reasons.append(f"broadcast {row['sessionId']}: only_ref {row['only_ref']} of {ref} exceeds 0.2%")
        elif row["verdict"] == "hold":
            hold = True
            reasons.append(f"broadcast {row['sessionId']}: no reference records")
    if not result["broadcasts"]:
        hold = True
        reasons.append("no broadcasts in the window")
    if info is None:
        hold = True
        reasons.append("no --diag: rejected frames cannot be judged")
    else:
        rejects = result["diag"]["rejects"]
        if rejects["supported"] > 0:
            fail = True
            reasons.append(f"rejects of supported kinds: {rejects['supported']}")
        if result["diag"]["diag_error"] != 0:
            hold = True
            reasons.append(f"diag_error is {result['diag']['diag_error']}")
    result["verdict"] = "fail" if fail else "hold" if hold else "pass"
    result["verdict_reasons"] = reasons
    return result


def compare(new_rows, ref_rows, show=False, info=None, window=(None, None)):
    new_by, ref_by = defaultdict(list), defaultdict(list)
    for key, meta in new_rows:
        new_by[key].append(meta)
    for key, meta in ref_rows:
        ref_by[key].append(meta)
    only_new, only_ref, common = [], [], 0
    # Extra copies of a key the other side has at least once (e.g. a collector restart storing its recent
    # messages again) are counted apart and kept out of the verdict: nothing was missed.
    new_copies, ref_copies = [], []
    sessions = defaultdict(lambda: dict(new=0, ref=0, common=0, only_new=0, only_ref=0, new_copies=0, ref_copies=0, kind=None))
    for key, metas in ref_by.items():
        for meta in metas:
            row = sessions[meta["session"]]
            row["ref"] += 1
            row["kind"] = row["kind"] or meta["kind"]
    classes = Counter()
    for key in sorted(set(new_by) | set(ref_by), key=lambda k: k[0]):
        pairs, rest_new, rest_ref = pair(new_by.get(key, []), ref_by.get(key, []))
        common += len(pairs)
        for _, meta in pairs:
            sessions[meta["session"]]["common"] += 1
            sessions[meta["session"]]["new"] += 1
        for meta in rest_ref:
            if new_by.get(key):
                ref_copies.append(entry(meta, show))
                sessions[meta["session"]]["ref_copies"] += 1
                continue
            extra = {}
            if info:
                fp, found = classify(info, meta)
                extra = dict(fp=fp, **found)
                classes[found["cls"]] += 1
            only_ref.append(entry(meta, show, extra))
            sessions[meta["session"]]["only_ref"] += 1
        for meta in rest_new:
            row = sessions[meta["session"]]
            if ref_by.get(key):
                new_copies.append(entry(meta, show))
                row["new_copies"] += 1
            else:
                only_new.append(entry(meta, show))
                row["only_new"] += 1
            row["new"] += 1
            row["kind"] = row["kind"] or meta["kind"]
    order = lambda item: (item["messageAt"], item["event"])
    only_new.sort(key=order)
    only_ref.sort(key=order)
    new_copies.sort(key=order)
    ref_copies.sort(key=order)
    result = dict(
        new=side(new_rows), ref=side(ref_rows), common=common, only_new=only_new, only_ref=only_ref,
        new_copies=new_copies, ref_copies=ref_copies,
        broadcasts=[dict(sessionId=sid, **row) for sid, row in sorted(sessions.items(), key=lambda kv: str(kv[0]))],
        # New-only records are reported for review: the reference collector may have missed them.
        only_new_review=len(only_new), exact_match=not (only_new or only_ref or new_copies or ref_copies),
        relative=dict(new_missing=len(only_ref), ref_missing=len(only_new), new_not_worse=len(only_ref) <= len(only_new),
                      note="relative to the union of both collectors; informational only"))
    if info:
        result["diag"] = dict(only_ref_classes=dict(sorted(classes.items())), lines=info["lines"],
                              connected_spans=len(info["spans"]), malformed=info["malformed"],
                              diag_error=info["diag_error"], rejects=summarize_rejects(info, *window))
    return judge(result, info)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chat_worker.compare", description=__doc__.splitlines()[0])
    parser.add_argument("--new", nargs="+", required=True)
    parser.add_argument("--ref", nargs="+", required=True)
    parser.add_argument("--channel")
    parser.add_argument("--from", dest="start", type=when)
    parser.add_argument("--to", dest="end", type=when)
    parser.add_argument("--diag")
    parser.add_argument("--show", action="store_true", help="include message text and nicknames of mismatches")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    new, bad_new = load(args.new, args.channel, args.start, args.end)
    ref, bad_ref = load(args.ref, args.channel, args.start, args.end)
    info = read_diag(args.diag) if args.diag else None
    result = compare(new, ref, args.show, info, (args.start, args.end))
    result["window"] = dict(channel=args.channel, start=args.start and args.start.isoformat(),
                            end=args.end and args.end.isoformat())
    result["malformed"] = dict(new=bad_new, ref=bad_ref)
    text = json.dumps(result, ensure_ascii=False, indent=1) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
    else:
        sys.stdout.write(text)
    return EXIT[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
