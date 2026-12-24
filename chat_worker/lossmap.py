"""Receive-loss map across several collectors: how the missed records are structured, as numbers only.

python -m chat_worker.lossmap --side NAME=DIR[,DIR...] [--side ...] --channel ID --from ISO --to ISO
                              [--diag NAME=DIAGDIR] [--recv NAME=RECV_JSONL:KEYFILE] [--out FILE]
Output carries counts, times and keyed fingerprints only: no message text, nicknames or user ids.
Exit code: 0 always, 2 for input errors.
"""
import argparse
import bisect
import json
import os
import statistics
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path

from . import compare
from .diag import digest

BIN_MS = 10_000
GAPS = (("events_100ms", 100), ("events_1s", 1000), ("events_10s", 10_000))
NEAR_MS = 2000
RECENT_CMD = 15101
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MS = timedelta(milliseconds=1)


class InputError(Exception):
    pass


def millis(at):
    return (compare.when(at) - EPOCH) // MS


def spec(text, option):
    name, sep, value = text.partition("=")
    if not sep or not name or not value:
        raise InputError(f"{option} expects NAME=VALUE")
    return name, value


def iso_ms(ms):
    return (EPOCH + ms * MS).isoformat(timespec="seconds").replace("+00:00", "Z")


def percentile(ordered, pct):
    """Nearest-rank percentile of an ascending list."""
    return ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * pct // 100) - 1))]


def spread(values):
    if not values:
        return dict(n=0)
    ordered = sorted(values)
    return dict(n=len(ordered), median=statistics.median(ordered), p1=percentile(ordered, 1),
                p99=percentile(ordered, 99), min=ordered[0], max=ordered[-1])


def union(sides):
    """Elements of the union: per key as many as the largest per-side count. Return [(ms, key, had)]."""
    counts = {name: Counter(key for key, _ in rows) for name, rows in sides.items()}
    elements = []
    for key in set().union(*counts.values()):
        most = max(c.get(key, 0) for c in counts.values())
        ms = millis(key[0])
        for i in range(most):
            elements.append((ms, key, i, frozenset(n for n, c in counts.items() if c.get(key, 0) > i)))
    elements.sort(key=lambda e: (e[0], e[1], e[2]))
    return elements


def clusters(times, gap):
    sizes, last = [], None
    for t in times:
        if last is not None and t - last <= gap:
            sizes[-1] += 1
        else:
            sizes.append(1)
        last = t
    return sizes


def label(names, had):
    missed = [n for n in names if n not in had]
    return "+".join(missed) if missed else "none"


def load_recv(path, keyfile):
    """Reference collector receive log: {fp: [(ts, recent)]}."""
    key = Path(keyfile).read_bytes()
    if len(key) != 32:
        raise InputError("bad key file")
    rows = defaultdict(list)
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
                ts, fp = row["ts"], row["fp"]
                if type(ts) is not int or type(fp) is not str:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                continue
            rows[fp].append((ts, row.get("cmd") == RECENT_CMD, 0))
    return key, rows


def load_diag(path):
    info = compare.read_diag(path)
    rows = defaultdict(list)
    for fp, items in info["recv"].items():
        for r in items:
            link = r.get("link", 0)
            rows[fp].append((r["ts"], bool(r.get("recent")), link if type(link) is int else 0))
    return info, rows


def receipt(elements, key, rows):
    """Per element (first duplicate only): fingerprint rows (ts, recent, link) or None."""
    out = {}
    for ms, k, i, _ in elements:
        if i == 0:
            out[k] = rows.get(digest(key, k[0], k[1], k[2], k[3]))
    return out


def per_link(elements, got):
    links = sorted({link for rows in got.values() if rows for _, _, link in rows})
    keys = [f"link{n}_only" for n in links] + (["both"] if len(links) > 1 else []) + ["neither"]
    out, fill = dict.fromkeys(keys, 0), dict.fromkeys(links, 0)
    for ms, k, i, _ in elements:
        if i:
            continue
        rows = got.get(k) or []
        have = sorted({link for _, _, link in rows})
        if not have:
            out["neither"] += 1
        elif len(links) > 1 and len(have) == len(links):
            out["both"] += 1
        else:
            name = "+".join(f"link{n}" for n in have) + "_only"
            out[name] = out.get(name, 0) + 1
        for link in have:
            mine = [recent for _, recent, n in rows if n == link]
            others = [recent for _, recent, n in rows if n != link]
            if all(mine) and all(others):
                fill[link] += 1
    return out, dict(sorted(fill.items()))


def first_realtime(rows):
    stamps = [ts for ts, recent, _ in rows or [] if not recent]
    return min(stamps) if stamps else None


def arrival(a, b, elements, names, arrivals):
    """Arrival time difference ts_a - ts_b over elements both received live, and around one-sided misses."""
    common, missing = [], []
    for ms, k, i, had in elements:
        if i:
            continue
        ta, tb = arrivals[a].get(k), arrivals[b].get(k)
        if ta is not None and tb is not None:
            common.append((ms, ta - tb, k))
        if (a in had) != (b in had):
            missing.append((ms, k))
    common.sort(key=lambda c: c[0])
    stamps = [c[0] for c in common]
    around = []
    for ms, k in missing:
        near = common[bisect.bisect_left(stamps, ms - NEAR_MS):bisect.bisect_right(stamps, ms + NEAR_MS)]
        diffs = [d for _, d, other in near if other != k]
        if diffs:
            around.append(statistics.median(diffs))
    return dict(a=a, b=b, diff=spread([d for _, d, _ in common]), around_missing=spread(around))


def analyse(sides, channel, start, end, diags=(), recvs=()):
    names = list(sides)
    elements = union(sides)
    total = len(elements)
    out = dict(window=dict(channel=channel, start=start.isoformat(), end=end.isoformat()), union=total)
    out["sides"] = {n: dict(records=len(rows), received_pct=round(len(rows) * 100 / total, 3) if total else None)
                    for n, rows in sides.items()}
    combo = [label(names, e[3]) for e in elements]
    out["missed_by"] = dict(sorted(Counter(combo).items()))
    pairs = []
    bins = Counter(e[0] // BIN_MS for e in elements)
    for a, b in combinations(names, 2):
        ma = Counter(e[0] // BIN_MS for e in elements if a not in e[3])
        mb = Counter(e[0] // BIN_MS for e in elements if b not in e[3])
        both = sum(1 for e in elements if a not in e[3] and b not in e[3])
        na, nb = sum(ma.values()), sum(mb.values())
        indep = na * nb / total if total else 0
        bucketed = sum(ma[x] * mb[x] / bins[x] for x in ma if x in mb)
        pairs.append(dict(a=a, b=b, missed_a=na, missed_b=nb, both_missed=both,
                          expected_independent=round(indep, 3), expected_bucketed=round(bucketed, 3),
                          ratio_independent=round(both / indep, 3) if indep else None,
                          ratio_bucketed=round(both / bucketed, 3) if bucketed else None))
    out["pairs"] = pairs
    times = defaultdict(list)
    for e, c in zip(elements, combo):
        if c != "none":
            times[c].append(e[0])
    out["events"] = {}
    out["timeline"] = {}
    for c, stamps in sorted(times.items()):
        row = dict(records=len(stamps))
        for field, gap in GAPS:
            sizes = clusters(stamps, gap)
            row[field] = len(sizes)
            if gap == 10_000:
                row["largest_10s"] = max(sizes)
        out["events"][c] = row
        minutes = Counter(t // 60_000 * 60_000 for t in stamps)
        out["timeline"][c] = {iso_ms(m): n for m, n in sorted(minutes.items())}
    return out, elements, names


def run(args):
    sides, bad = {}, {}
    for text in args.side:
        name, dirs = spec(text, "--side")
        if name in sides:
            raise InputError("duplicate side name")
        for path in dirs.split(","):
            if not Path(path).exists():
                raise InputError("side folder not found")
        sides[name], bad[name] = compare.load(dirs.split(","), args.channel, args.start, args.end)
    out, elements, names = analyse(sides, args.channel, args.start, args.end)
    out["malformed"] = bad
    sources = {}
    for option, items in (("--diag", args.diag), ("--recv", args.recv)):
        for text in items:
            name, value = spec(text, option)
            if name not in sides or name in sources:
                raise InputError(f"{option}: unknown or repeated side name")
            if option == "--diag":
                info, rows = load_diag(value)
                sources[name] = ("diag", info["key"], rows, info)
            else:
                path, sep, keyfile = value.rpartition(":")
                if not sep or not path:
                    raise InputError("--recv expects NAME=RECV_JSONL:KEYFILE")
                key, rows = load_recv(path, keyfile)
                sources[name] = ("recv", key, rows, None)
    receipts, arrivals = {}, {}
    for name, (kind, key, rows, info) in sources.items():
        got = receipt(elements, key, rows)
        arrivals[name] = {k: first_realtime(v) for k, v in got.items()}
        row = dict(source=kind, received=sum(1 for v in got.values() if v),
                   realtime=sum(1 for v in arrivals[name].values() if v is not None),
                   duplicate_elements_skipped=sum(1 for e in elements if e[2]))
        if info:
            row["per_link"], fill = per_link(elements, got)
            row["recent_fill"] = {f"link{n}": c for n, c in fill.items()}
            counters = info["counters"] or {}
            row["diag_error"] = info["diag_error"]
            row["rejects"] = {k[7:]: v for k, v in sorted(counters.items()) if k.startswith("reject_")}
            row["frame_cmd"] = {k: v for k, v in sorted(counters.items()) if k.startswith("frame_cmd_")}
            row["malformed"] = info["malformed"]
        receipts[name] = row
    if receipts:
        out["receipts"] = receipts
        out["arrival_ms"] = [arrival(a, b, elements, names, arrivals)
                             for a, b in combinations([n for n in names if n in sources], 2)]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chat_worker.lossmap", description=__doc__.splitlines()[0])
    parser.add_argument("--side", action="append", required=True, metavar="NAME=DIR[,DIR...]")
    parser.add_argument("--channel", required=True)
    parser.add_argument("--from", dest="start", type=compare.when, required=True)
    parser.add_argument("--to", dest="end", type=compare.when, required=True)
    parser.add_argument("--diag", action="append", default=[], metavar="NAME=DIAGDIR")
    parser.add_argument("--recv", action="append", default=[], metavar="NAME=RECV_JSONL:KEYFILE")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except (InputError, OSError, ValueError) as exc:
        print(f"input error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(result, ensure_ascii=False, indent=1) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
