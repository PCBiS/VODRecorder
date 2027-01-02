"""Read-only sidecars. No permanent output or sent flags in the recorder."""
import gzip
import hashlib
import json
import os
import re
import stat
import threading
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from unicodedata import category

from .reader import KST

CACHE_SECONDS = 60       # 한국 날짜가 같으면 이 동안 지난 결과를 그대로 준다
KEEP_SECONDS = 15 * 60   # 지난 목록의 식별자로도 받을 수 있는 시간
KEEP_MAX = 500           # 남겨 두는 지난 목록의 항목 수(지금 목록은 세지 않는다)


class Cache:
    """내보내기 목록의 단일 실행 잠금과 마지막 결과. 값은 잠금 안에서만 바꾼다."""

    def __init__(self):
        self.lock = threading.Lock()
        self.today = None     # 마지막 계산의 한국 날짜
        self.made = 0.0       # 마지막 계산을 끝낸 때
        self.plans = {}
        self.pending = 0
        self.kept = {}        # 식별자 → (마지막으로 목록에 실린 때, 계획)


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


def ready(db, ctx, now):
    """내보낼 수 있는 방송의 (영상, 방송 중 파일, 방송 밖 파일) 목록과 보류 건수. 파일은 (경로, 길이)이며 원본은 읽지 않는다."""
    hints = ctx.live_states("chzzk")
    jobs, pending = [], 0
    for cid, sid, video in recordings(ctx, now):
        rows = db.execute("SELECT path,offset,opened,valid FROM files WHERE channel=? AND session=? ORDER BY path",
                          (cid, sid)).fetchall()
        if not rows:
            continue
        off = tuple((r["path"], r["offset"]) for r in rows if r["path"].endswith("_off.jsonl"))
        live = tuple((r["path"], r["offset"]) for r in rows if r["path"].endswith("_live.jsonl"))
        hint = hints.get(cid)
        closed = hint and hint[0] is False and 0 <= time.time() - hint[1] <= 300
        later = db.execute("SELECT 1 FROM files WHERE channel=? AND session!=? AND opened>? AND valid=1 LIMIT 1",
                           (cid, sid, max(r["opened"] for r in rows))).fetchone()
        if not all(r["valid"] for r in rows) or not (off or closed or later):
            pending += 1
            continue
        jobs.append((video, live, off))
    return jobs, pending


def pack(root, jobs, today):
    """원본을 압축해 크기와 해시를 잰다. 식별자 → 내려받기 계획."""
    plans = {}
    for video, live, off in jobs:
        for kind, entries in (("live", live), ("off", off)):
            hashes, sizes = {}, {}
            for day, block in chunks(root, entries, kind, today):
                hashes.setdefault(day, hashlib.sha256()).update(block)
                sizes[day] = sizes.get(day, 0) + len(block)
            for day, checksum in hashes.items():
                path = str(Path(video).with_suffix("")) + (f".chat-off.{day}" if day else ".chat") + ".jsonl.gz"
                digest = checksum.hexdigest()
                ident = hashlib.sha256((path + digest).encode()).hexdigest()
                item = dict(id=ident, path=path, video=video, bytes=sizes[day], sha256=digest)
                plans[ident] = (item, entries, kind, today, day)
    return plans


def keep(chat, cache):
    """지금 목록에 지난 목록의 항목을 합친다. 다른 클라이언트가 목록을 새로 받아도 받던 식별자가 404가 되지 않는다."""
    now = monotonic()
    old = sorted(((i, v) for i, v in cache.kept.items() if i not in cache.plans and now - v[0] <= KEEP_SECONDS),
                 key=lambda entry: entry[1][0], reverse=True)[:KEEP_MAX]
    cache.kept = dict(old) | {i: (now, plan) for i, plan in cache.plans.items()}
    chat.exports = {i: plan for i, (_, plan) in cache.kept.items()}  # 내려받기는 잠금 없이 읽으므로 통째로 바꾼다


def manifest(db, ctx):
    cache = ctx.chat.export_cache
    with cache.lock:  # 기다리던 요청은 방금 끝난 결과를 함께 쓴다
        now = datetime.now(UTC)
        today = now.astimezone(KST).strftime("%Y%m%d")
        # 방송 밖 채팅은 쉬지 않고 쌓이므로 색인이 바뀌었는지는 보지 않는다. 늘어난 오늘 몫은 어차피 내보내지 않는다
        if cache.today != today or monotonic() - cache.made > CACHE_SECONDS:
            jobs, pending = ready(db, ctx, now)
            cache.plans = pack(ctx.chat.root, jobs, today)
            cache.pending, cache.today, cache.made = pending, today, monotonic()
        keep(ctx.chat, cache)
        return dict(files=[plan[0] for plan in cache.plans.values()], pending=cache.pending)


def download(root, plan):
    item, entries, kind, today, day = plan
    digest = hashlib.sha256()
    for _, block in chunks(root, entries, kind, today, day):
        digest.update(block)
        yield block
    if digest.hexdigest() != item["sha256"]:
        raise ValueError("archive changed")
