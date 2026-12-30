"""Read-only sidecars. No permanent output or sent flags in the recorder."""
import gzip
import hashlib
import json
import os
import re
import stat
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unicodedata import category

from .reader import KST


def recordings(ctx, now):
    first = (now - timedelta(days=60)).isoformat(timespec="milliseconds")
    groups = {}
    for row in ctx.store.sessions_between(first, now.isoformat(timespec="milliseconds")):
        if row["platform"] == "chzzk" and row["live_id"] and row["started_at"] >= first:
            groups.setdefault((row["channel_id"], row["live_id"]), []).append(row)
    for (cid, sid), rows in groups.items():
        if any(not r["ended_at"] for r in rows):
            continue
        merges = ctx.store.merges_for_live("chzzk", cid, sid)
        candidates = [m for m in merges if m["status"] == "done"]
        candidates += [r for r in rows if r["finalize_status"] == "done"]
        for item in candidates:
            raw = item["output_path"] or item.get("final_path")
            if not raw or item.get("deleted_in_app_at"):
                continue
            path = Path(raw)
            if not path.is_relative_to(ctx.cfg.record_root):
                continue
            parts = path.relative_to(ctx.cfg.record_root).parts
            if (len(parts) != 3 or parts[0] != "chzzk" or any(
                    x.startswith(".") or "\\" in x or any(category(c) in ("Cc", "Cs") for c in x) for x in parts)
                    or path.suffix.lower() not in (".mp4", ".ts")
                    or re.search(r"\.(raw|part|remux)\.", path.name, re.I)):
                continue
            stamp = re.match(r"^\[(\d{4})-(\d{2})-\d{2} ", path.name)
            short = re.match(r"^\[(\d{2})(\d{2})\d{2}_\d{6}\] ", path.name)
            month = ("".join(stamp.groups()) if stamp else "20" + "".join(short.groups()) if short
                     else datetime.fromisoformat(item["ended_at"]).astimezone(KST).strftime("%Y%m"))
            yield cid, sid, f"live/chzzk/{parts[1]}/{month}/{path.name}"
            break


def lines(root, entries):
    for name, length in entries:
        parts = name.split("/")
        if len(parts) != 2 or any(not x or x.startswith(".") for x in parts):
            raise ValueError("invalid file")
        folder = os.open(root / parts[0], os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(parts[1], flags, dir_fd=folder)
                compressed = False
            except FileNotFoundError:
                fd = os.open(parts[1] + ".gz", flags, dir_fd=folder)
                compressed = True
        finally:
            os.close(folder)
        with os.fdopen(fd, "rb") as raw:
            info = os.fstat(raw.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid file")
            with (gzip.GzipFile(fileobj=raw) if compressed else raw) as stream:
                while length:
                    line = stream.readline(min(length, 4 * 1024**2))
                    if not line.endswith(b"\n"):
                        raise ValueError("incomplete record")
                    length -= len(line)
                    yield line


def chunks(root, entries, kind, today, only=None):
    encoders = {}
    for line in lines(root, entries):
        day = ""
        if kind == "off":
            at = datetime.fromisoformat(json.loads(line)["recordedAt"])
            day = at.astimezone(KST).strftime("%Y%m%d")
            if day >= today:
                continue
        if only is not None and day != only:
            continue
        if day not in encoders:
            encoders[day] = zlib.compressobj(6, wbits=31)
        block = encoders[day].compress(line)
        if block:
            yield day, block
    for day, encoder in encoders.items():
        yield day, encoder.flush()


def manifest(db, ctx):
    now = datetime.now(UTC)
    today = now.astimezone(KST).strftime("%Y%m%d")
    hints = ctx.live_states("chzzk")
    plans, pending = {}, 0
    for cid, sid, video in recordings(ctx, now):
        rows = db.execute("SELECT path,offset,opened,valid FROM files WHERE channel=? AND session=? ORDER BY path",
                          (cid, sid)).fetchall()
        if not rows:
            continue
        off = [(r["path"], r["offset"]) for r in rows if r["path"].endswith("_off.jsonl")]
        live = [(r["path"], r["offset"]) for r in rows if r["path"].endswith("_live.jsonl")]
        hint = hints.get(cid)
        closed = hint and hint[0] is False and 0 <= time.time() - hint[1] <= 300
        later = db.execute("SELECT 1 FROM files WHERE channel=? AND session!=? AND opened>? AND valid=1 LIMIT 1",
                           (cid, sid, max(r["opened"] for r in rows))).fetchone()
        if not all(r["valid"] for r in rows) or not (off or closed or later):
            pending += 1
            continue
        for kind, entries in (("live", live), ("off", off)):
            hashes, sizes = {}, {}
            for day, block in chunks(ctx.chat.root, entries, kind, today):
                hashes.setdefault(day, hashlib.sha256()).update(block)
                sizes[day] = sizes.get(day, 0) + len(block)
            for day, checksum in hashes.items():
                path = str(Path(video).with_suffix("")) + (f".chat-off.{day}" if day else ".chat") + ".jsonl.gz"
                digest = checksum.hexdigest()
                ident = hashlib.sha256((path + digest).encode()).hexdigest()
                item = dict(id=ident, path=path, video=video, bytes=sizes[day], sha256=digest)
                plans[ident] = (item, entries, kind, today, day)
    ctx.chat.exports = plans
    return dict(files=[v[0] for v in plans.values()], pending=pending)


def download(root, plan):
    item, entries, kind, today, day = plan
    digest = hashlib.sha256()
    for _, block in chunks(root, entries, kind, today, day):
        digest.update(block)
        yield block
    if digest.hexdigest() != item["sha256"]:
        raise ValueError("archive changed")
