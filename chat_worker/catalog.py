"""Derived SQLite catalog. The collector appends JSONL independently of this scanner."""
import gzip
import hashlib
import re
import zlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from datetime import datetime

from .archive import KST
from .protocol import regular

MAX_LINE = 4 * 1024 * 1024
CLOCK_SKEW_SECONDS = 5 * 60
ARCHIVE_NAME = re.compile(r"[0-9]{6}_[0-9]{2}h[0-9]{2}m[0-9]{2}s_.+_(live|off)\.jsonl(?:\.gz)?")
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
 path TEXT PRIMARY KEY, generation TEXT, size INTEGER, mtime INTEGER, offset INTEGER,
 channel TEXT, session TEXT, opened REAL, last_record REAL, valid INTEGER,
 sha256 TEXT, raw_size INTEGER);
CREATE TABLE IF NOT EXISTS messages(
 path TEXT, offset INTEGER, channel TEXT, session TEXT, kind TEXT, at TEXT,
 event TEXT, nickname TEXT, uid TEXT, message TEXT,
 PRIMARY KEY(path,offset)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS broadcast ON messages(channel,session,at);
CREATE INDEX IF NOT EXISTS timeline ON messages(at);
CREATE INDEX IF NOT EXISTS participant ON messages(uid,at);
CREATE TABLE IF NOT EXISTS details(path TEXT PRIMARY KEY, title TEXT);
CREATE TABLE IF NOT EXISTS icons(path TEXT, offset INTEGER, icons TEXT, PRIMARY KEY(path,offset)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS emojis(
 key TEXT PRIMARY KEY, url TEXT, mime TEXT, retry REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS badges(path TEXT, offset INTEGER, badges TEXT, PRIMARY KEY(path,offset)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS channel_badges(id TEXT PRIMARY KEY, key TEXT);
"""


def database(root):
    return root / ".chat-index" / "search.sqlite3"


def connect(root):
    path = database(root)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("unsafe index")
    db = sqlite3.connect(path, timeout=2)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('files','badges')"
        )}
        if "files" in tables and "badges" not in tables:
            with db:
                db.execute("UPDATE files SET generation=''")
        db.executescript(SCHEMA)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 3:
            with db:
                if version < 2:
                    if version == 0:
                        db.execute("UPDATE files SET generation=''")
                    else:
                        db.execute("UPDATE files SET generation='' WHERE valid=0")
                db.execute("PRAGMA user_version=3")
        return db
    except Exception:
        db.close()
        raise


def search(root, text, *, field="message", channel=None, session=None, limit=100):
    if field not in ("message", "nickname", "uid") or not 1 <= limit <= 500:
        raise ValueError("invalid query")
    sql = f"SELECT * FROM messages WHERE instr({field},?)>0"
    params = [text]
    for column, value in (("channel", channel), ("session", session)):
        if value is not None:
            sql += f" AND {column}=?"
            params.append(value)
    with closing(sqlite3.connect(database(root).absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(sql + " ORDER BY at DESC,path,offset DESC LIMIT ?", [*params, limit]).fetchall()


def epoch(value):
    dt = datetime.fromisoformat(value)
    return (dt if dt.tzinfo else dt.replace(tzinfo=KST)).timestamp()


def source(path):
    if path.parent.is_symlink():
        raise ValueError("unsafe directory")
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    try:
        regular(stream.fileno())
        return stream
    except Exception:
        stream.close()
        raise


def generation(info):
    return f"{info.st_dev}:{info.st_ino}"


def parse(line):
    row = json.loads(line)
    stream, broadcast, user = row["streamer"], row["broadcast"], row["user"]
    channel, session = stream["channelId"], broadcast["sessionId"]
    kind, at = broadcast["kind"], row["messageAt"]
    values = (channel, session, kind, at, row["event"], user["nickname"], user["id"], row["message"])
    if (not channel or not session or row["schemaVersion"] != 1 or kind not in ("live", "off")
            or not all(isinstance(x, str) for x in (*values[:6], values[7]))
            or not isinstance(user["id"], str | None)):
        raise ValueError("invalid row")
    epoch(at)
    return (values, epoch(broadcast["openedAt"]), epoch(row["recordedAt"]),
            row.get("extras"), broadcast.get("title"), row.get("badges"))


def scan_file(db, root, path):
    from .emoji import enqueue, enqueue_badges

    compressed = path.suffix == ".gz"
    checksum = hashlib.sha256() if compressed else None
    name = (path.with_suffix("") if compressed else path).relative_to(root).as_posix()
    with source(path) as raw, db:
        info = os.fstat(raw.fileno())
        gen = generation(info)
        old = db.execute("SELECT generation,size,mtime,offset,channel,session,opened,last_record,valid "
                         "FROM files WHERE path=?", (name,)).fetchone()
        if old and old[:3] == (gen, info.st_size, info.st_mtime_ns):
            return False
        if old and not compressed and old[0] == gen and old[1] < info.st_size:
            offset, channel, session, opened, last, valid = old[3:]
        else:
            db.execute("DELETE FROM messages WHERE path=?", (name,))
            db.execute("DELETE FROM icons WHERE path=?", (name,))
            db.execute("DELETE FROM badges WHERE path=?", (name,))
            db.execute("DELETE FROM details WHERE path=?", (name,))
            offset, channel, session, opened, last, valid = 0, None, None, None, 0, True
        with (gzip.GzipFile(fileobj=raw) if compressed else raw) as stream:
            stream.seek(offset)
            while compressed or offset < info.st_size:
                line = stream.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE:
                    raise ValueError("oversized record")
                if compressed:
                    if not line.endswith(b"\n"):
                        raise ValueError("incomplete gzip record")
                    checksum.update(line)
                if not line.endswith(b"\n") or (not compressed and offset + len(line) > info.st_size):
                    break
                try:
                    values, start, recorded, extras, title, raw_badges = parse(line)
                    if not channel:
                        channel, session, opened = *values[:2], start
                    if (channel, session, opened) != (*values[:2], start) or not name.endswith(f"_{values[2]}.jsonl"):
                        valid = False
                    if recorded + CLOCK_SKEW_SECONDS < start:
                        valid = False
                    last = max(last, recorded)
                    db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)", (name, offset, *values))
                    if offset == 0:
                        db.execute("INSERT OR REPLACE INTO details VALUES(?,?)", (name, title if isinstance(title,str) else ""))
                    icons = enqueue(db, extras)
                    if icons:
                        db.execute("INSERT INTO icons VALUES(?,?,?)", (name, offset, json.dumps(icons)))
                    found_badges = enqueue_badges(db, raw_badges)
                    if found_badges:
                        db.execute("INSERT INTO badges VALUES(?,?,?)", (name, offset, json.dumps(found_badges)))
                except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
                    valid = False
                offset += len(line)
        db.execute("INSERT OR REPLACE INTO files(path,generation,size,mtime,offset,channel,session,"
                   "opened,last_record,valid,sha256,raw_size) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (name, gen, info.st_size, info.st_mtime_ns, offset, channel, session, opened, last, valid,
                    checksum.hexdigest() if compressed else None, offset if compressed else None))
        return True


def scan(db, root, *, deadline=None, stop=None):
    found = set()
    candidates = []
    errors = 0
    for folder in root.iterdir():
        if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not ARCHIVE_NAME.fullmatch(path.name):
                continue
            logical = path.with_suffix("") if path.suffix == ".gz" else path
            name = logical.relative_to(root).as_posix()
            found.add(name)
            try:
                info = path.lstat()
            except OSError:
                errors += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                errors += 1
                continue
            if path != logical and logical.exists():
                errors += 1
                continue
            candidates.append((path.suffix == ".gz", -info.st_mtime_ns, name, path))
    with db:
        for (name,) in db.execute("SELECT path FROM files").fetchall():
            if name not in found:
                db.execute("DELETE FROM messages WHERE path=?", (name,))
                db.execute("DELETE FROM files WHERE path=?", (name,))
                db.execute("DELETE FROM icons WHERE path=?", (name,))
                db.execute("DELETE FROM badges WHERE path=?", (name,))
                db.execute("DELETE FROM details WHERE path=?", (name,))
    candidates.sort()
    processed = 0
    for _, _, _, path in candidates:
        try:
            changed = scan_file(db, root, path)
        except (OSError, EOFError, ValueError, zlib.error):
            errors += 1
            changed = True
        if changed:
            processed += 1
            if (stop and stop.is_set()) or (deadline is not None and time.monotonic() >= deadline):
                break
    return errors
