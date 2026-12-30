"""Shared queue protocol, including single-channel v1 compatibility."""
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

LIMIT = 16 * 1024


@dataclass(frozen=True)
class Channel:
    channel_id: str
    name: str


def regular(fd: int) -> None:
    check_regular(os.fstat(fd))


def check_regular(info) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsafe file")


REOPEN = 3  # tries when the writer's os.replace lands between open and fstat


def read_json(queue, filename, limit=LIMIT):
    for attempt in range(REOPEN):
        fd = os.open(queue / filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)  # one fstat: a second one could see a replace the first missed
            # nlink 0: atomic() replaced the file after we opened it. Try the new one; if the
            # writer keeps winning, read what we opened: it was complete when opened and no
            # longer has any name, so it cannot be a hard link (the case nlink != 1 refuses).
            if info.st_nlink == 0 and stat.S_ISREG(info.st_mode):
                if attempt < REOPEN - 1:
                    continue
            else:
                check_regular(info)
            data = stream.read(limit + 1)
        break
    if len(data) > limit:
        raise ValueError("config size")
    return json.loads(data)


def read_config(queue: Path):
    cfg = read_json(queue, "config.json", MAX_CONFIG)
    if isinstance(cfg, dict) and "channels" in cfg:
        return validate(cfg)
    return single(cfg)


def single(cfg):
    if not isinstance(cfg, dict) or set(cfg) != {"version", "channelId", "name", "enabled"}:
        raise ValueError("config schema")
    if type(cfg["version"]) is not int or cfg["version"] != 1 or type(cfg["enabled"]) is not bool:
        raise ValueError("config version or state")
    cid, name = cfg["channelId"], cfg["name"]
    if not isinstance(cid, str) or not re.fullmatch("[a-f0-9]{32}", cid):
        raise ValueError("channel id")
    if isinstance(name, str) and any(ord(c) < 32 for c in name):
        raise ValueError("channel name")
    if not isinstance(name, str) or not name.strip() or len(name.encode()) > 120:
        raise ValueError("channel name")
    return Channel(cid, name) if cfg["enabled"] else None


MAX_CONFIG = 512 * 1024
SOURCES = ("recording", "follow", "manual")
GAP_DEFAULT, GAP_MIN = 15, 5  # seconds between lookups; the recorder settings warn below 5 too


def validate(cfg):
    if (not isinstance(cfg, dict) or type(cfg.get("version")) is not int or cfg["version"] != 1
            or type(cfg.get("limit")) is not int or not 1 <= cfg["limit"] <= 100
            or not isinstance(cfg.get("channels"), list) or len(cfg["channels"]) > 1000
            or type(cfg.get("delete")) is not bool
            or ("gap" in cfg and (type(cfg["gap"]) is not int or not GAP_MIN <= cfg["gap"] <= 600))
            or ("hints_at" in cfg and type(cfg["hints_at"]) is not int)):
        raise ValueError("channel config")
    seen = set()
    for row in cfg["channels"]:
        if not isinstance(row, dict) or row.get("source") not in SOURCES:
            raise ValueError("source")
        single(dict(version=1, channelId=row.get("id"), name=row.get("name"), enabled=row.get("enabled")))
        if row["id"] in seen or type(row.get("open")) not in (bool, type(None)) or type(row.get("keep")) not in (bool, type(None)):
            raise ValueError("duplicate or bad hint")
        seen.add(row["id"])
    return cfg


def atomic(path, value, limit=MAX_CONFIG):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    if len(data) > limit:
        raise ValueError("size")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def publish(queue: Path, filename: str, **fields) -> None:
    if filename not in ("status.json", "hello.json", "storage.json", "config.json", "cookie.inbox",
                        "delete.json", "deleted.json", "events.json"):
        raise ValueError("invalid destination")
    atomic(queue / filename, dict(fields, version=1),
           MAX_CONFIG if filename in ("config.json", "status.json") else LIMIT)
