"""Offline import from a consistent Chat Archive snapshot. Dry run by default."""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import catalog, protocol


def directory(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("expected directory")
    return path


def database(path):
    directory(path.parent)
    if path.is_symlink() or not path.is_file() or any(
            os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-journal")):
        raise ValueError("expected closed database")
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return closing(db)


def channels(source, recordings):
    config = directory(source / "config")
    if (config / "streamers.json").exists():
        items = protocol.read_json(config, "streamers.json", protocol.MAX_CONFIG)
    else:
        items = protocol.read_json(config, "crawler.json", protocol.MAX_CONFIG)["streamers"]
    rows, excluded = [], []
    for item in items:
        cid, name, enabled = item["channelId"], item["name"], item["enabled"]
        protocol.single(dict(version=1, channelId=cid, name=name, enabled=enabled))
        if cid in recordings:
            if not enabled:
                excluded.append(cid)
        else:
            rows.append(dict(id=cid, name=name, source="manual", enabled=enabled))
    if len(set(x["channelId"] for x in items)) != len(items) or len(items) > 1000:
        raise ValueError("channel list")
    return dict(limit=100, delete=False, recording=True, excluded=excluded, channels=rows)


def sources(data):
    for folder in sorted(data.iterdir()):
        if folder.name.startswith("."):
            continue
        if folder.is_symlink():
            raise ValueError("link")
        if folder.is_dir():
            for file in sorted(folder.iterdir()):
                if file.name.endswith((".jsonl", ".jsonl.gz")):
                    if not catalog.ARCHIVE_NAME.fullmatch(file.name):
                        raise ValueError("unknown archive name")
                    yield file
    emoji = data / ".chzzk-emoji"
    if emoji.exists():
        for file in sorted(directory(directory(emoji) / "files").iterdir()):
            if re.fullmatch("[0-9a-f]{32}", file.name):
                yield file


def inventory(data):
    result = {}
    for path in sources(data):
        with catalog.source(path) as f:
            result[path.relative_to(data).as_posix()] = (
                os.fstat(f.fileno()).st_size, hashlib.file_digest(f, "sha256").hexdigest())
    return result


def migrate(source, destination=None, recordings=()):
    source = directory(source.absolute())
    data = directory(source / "data")
    settings = channels(source, recordings)
    before = inventory(data)
    if not before:
        raise ValueError("no archives")
    with database(data / ".chzzk-index/chat.sqlite") as old:
        counts = Counter(dict(old.execute("SELECT file_path,count(*) FROM messages GROUP BY file_path")))
    with database(data / ".chzzk-archive/state.sqlite") as old:
        states = {k: json.loads(v) for k, v in old.execute("SELECT id,metadata FROM archives")}
    report = dict(files=len(before), bytes=sum(x[0] for x in before.values()),
                  sha256=hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest(),
                  old_messages=sum(counts.values()), manual=len(settings["channels"]), dry_run=destination is None)
    if destination is None:
        return report
    dest = destination.absolute()
    if os.path.lexists(dest) or dest.resolve().is_relative_to(source.resolve()):
        raise ValueError("use a new destination outside the source")
    with tempfile.TemporaryDirectory(dir=directory(dest.parent)) as tmp:
        stage = Path(tmp) / "bundle"
        target = stage / "chat"
        target.mkdir(parents=True, mode=0o700)
        with closing(catalog.connect(target)) as index:
            for i, name in enumerate(before, 1):
                path = target / name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with catalog.source(data / name) as raw, path.open("xb") as out:
                    shutil.copyfileobj(raw, out, length=1024**2)
                if name.endswith((".jsonl", ".jsonl.gz")):
                    catalog.scan_file(index, target, path)
                    logical = name.removesuffix(".gz")
                    valid, offset, sha = index.execute(
                        "SELECT valid,offset,sha256 FROM files WHERE path=?", (logical,)).fetchone()
                    if not valid or (sha is None and offset != before[name][0]):
                        raise ValueError("invalid records")
                    if sha and (states[logical]["sha256"], states[logical]["rawBytes"]) != (sha, offset):
                        raise ValueError("archive metadata mismatch")
                print(f"{i}/{len(before)}", file=sys.stderr)
            new = Counter(dict(index.execute("SELECT path,count(*) FROM messages GROUP BY path")))
            if counts != new or not new:
                raise ValueError("index mismatch")
            report["messages"] = sum(new.values())
        if inventory(target) != before or inventory(data) != before:
            raise ValueError("inventory mismatch")
        protocol.atomic(stage / "channels.json", settings)
        protocol.atomic(stage / "report.json", report)
        if os.path.lexists(dest):
            raise FileExistsError
        stage.rename(dest)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--stage", type=Path)
    parser.add_argument("--recording", action="append", default=[])
    args = parser.parse_args()
    os.umask(0o077)
    os.nice(10)
    try:
        print(json.dumps(migrate(args.source, args.stage, set(args.recording))))
    except Exception as exc:
        parser.exit(1, f"Import stopped ({type(exc).__name__}). Check snapshot, counts and destination.\n")


if __name__ == "__main__":
    main()
