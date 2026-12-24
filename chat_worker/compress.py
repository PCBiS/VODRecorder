"""Compress only complete, unchanged broadcasts on the worker's private volume."""
import gzip
import hashlib
import os
import tempfile
from pathlib import Path

from .archive import PUBLISH_LOCK
from .catalog import generation, source

WEEK = 7 * 86400


def fingerprint(info):
    return generation(info), info.st_size, info.st_mtime_ns


def digest(stream, out=None):
    sha = hashlib.sha256()
    length = 0
    while chunk := stream.read(256 * 1024):
        sha.update(chunk)
        length += len(chunk)
        if out is not None:
            out.write(chunk)
    return sha.hexdigest(), length


def verify(path):
    with gzip.open(path, "rb") as check:
        return digest(check)


def pack(path, expected):
    final = path.with_suffix(".jsonl.gz")
    with source(path) as src:
        if fingerprint(os.fstat(src.fileno())) != expected:
            raise ValueError("source changed since scan")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", compresslevel=9, mtime=0) as out:
                    original = digest(src, out)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                src.seek(0)
                if verify(temp) != original or digest(src) != original or original[1] != expected[1]:
                    raise ValueError("archive verification failed")
                # Serialize only publication with append. Compression never holds the lock.
                with PUBLISH_LOCK:
                    if fingerprint(path.lstat()) != expected or path.parent.is_symlink():
                        raise ValueError("source changed before publication")
                    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.link(temp, final)  # never replace an existing archive
                        temp.unlink()
                        os.fsync(directory)
                        path.unlink()
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                return original
            finally:
                temp.unlink(missing_ok=True)


def compress_one(db, root, now):
    # A distinct, later live broadcast from the same channel is required, even for off-air files.
    candidates = db.execute("""
        SELECT f.path,f.generation,f.size,f.mtime FROM files f
        WHERE f.valid AND f.offset=f.size AND f.size>0 AND f.sha256 IS NULL
          AND f.last_record<=? AND f.mtime<=?
          AND EXISTS (
            SELECT 1 FROM files next WHERE next.channel=f.channel AND next.valid
            AND next.session<>f.session AND next.opened>f.opened AND next.opened<=?
            AND next.last_record<=? AND EXISTS (
                SELECT 1 FROM messages m WHERE m.path=next.path AND m.kind='live'))
        ORDER BY f.last_record
    """, (now - WEEK, int((now - WEEK) * 1e9), now, now))
    for name, gen, size, mtime in candidates.fetchall():
        rel = Path(name)
        if rel.is_absolute() or len(rel.parts) != 2 or ".." in rel.parts or rel.suffix != ".jsonl":
            continue
        path = root / rel
        final = path.with_suffix(".jsonl.gz")
        if not path.exists() or final.exists() or final.is_symlink():
            continue
        sha, length = pack(path, (gen, size, mtime))
        with db:
            db.execute("UPDATE files SET generation=?,size=?,mtime=?,sha256=?,raw_size=? WHERE path=?",
                       (*fingerprint(final.stat()), sha, length, name))
        return True
    return False
