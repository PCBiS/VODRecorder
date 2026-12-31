"""Chat Archive 0.7.4 JSONL. Only the collector writes this private volume."""
import gzip
import hashlib
import json
import os
import re
import threading
import unicodedata
import zlib
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from . import badges
from .protocol import Channel, regular

PUBLISH_LOCK = threading.Lock()
KST = timezone(timedelta(hours=9))
EVENTS = {1: "chat", 10: "donation", 11: "subscription", 12: "subscription", 30: "system"}  # 12: 구독 선물


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Broadcast:
    room: str
    session: str
    opened: str
    title: str
    kind: str
    start: datetime


def obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def parse(raw):
    """Return ((event, uid, nick, text, hidden, at), None) or (None, reject reason)."""
    if not isinstance(raw, dict):
        return None, "not_dict"
    code = raw.get("msgTypeCode") or raw.get("messageTypeCode")
    event = EVENTS.get(code) if type(code) is int else None
    if not event:
        return None, "unknown_code"
    profile = obj(raw.get("profile")) or {}
    uid = profile.get("userIdHash")
    nick = profile.get("nickname") or ("SYSTEM" if event == "system" else "익명")
    hidden = "HIDDEN" in (raw.get("msgStatusType"), raw.get("messageStatusType"))
    text = "[블라인드 처리됨]" if hidden else raw.get("msg") or raw.get("content") or ""
    ms = raw.get("msgTime") or raw.get("messageTime")
    if not isinstance(text, str) or not isinstance(nick, str) or not isinstance(uid, str | None):
        return None, "bad_type"
    if type(ms) is not int or not 0 < ms < 253402300799000:
        return None, "bad_time"
    return (event, uid, nick, text, hidden, iso(datetime.fromtimestamp(ms / 1000, UTC))), None


def record(channel, show, raw, recent, now):
    fields, _ = parse(raw)
    if fields is None:
        return None
    event, uid, nick, text, hidden, at = fields
    row = dict(schemaVersion=1, recordedAt=iso(now), messageAt=at,
                streamer=dict(channelId=channel.channel_id, name=channel.name),
                broadcast=dict(sessionId=show.session, liveId=show.session, title=show.title,
                               openedAt=show.opened, kind=show.kind),
                event=event, user=dict(id=uid, nickname=nick), message=text, hidden=hidden,
                recent=recent, extras=obj(raw.get("extras")))
    if found := badges.collect(obj(raw.get("profile")) or {}):
        row["badges"] = found
    return row


def append(root, name, filename, data):
    (root / name).mkdir(mode=0o700, exist_ok=True)
    directory = os.open(root / name, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.stat(filename + ".gz", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("sealed archive")
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(filename, flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            regular(fd)
            stream.write(data)
    finally:
        os.close(directory)


PRIME_FILES = 3
PRIME_TAIL = 8 * 1024 * 1024
SEEN_LIMIT = 5000


def first_row(directory, name):
    """The first record of an original or its packed copy. None when it cannot be read as a record."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        regular(fd)
        try:
            if name.endswith(".gz"):
                with gzip.GzipFile(fileobj=stream) as uncompressed:
                    line = uncompressed.readline(PRIME_TAIL)
            else:
                line = stream.readline(PRIME_TAIL)
            row = json.loads(line)
        except (EOFError, zlib.error, gzip.BadGzipFile, ValueError, RecursionError):  # 깨진 압축본. 판단은 append가 한다
            return None
    return row if isinstance(row, dict) else None


def file_session(folder, filename):
    try:
        directory = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        for suffix in ("", ".gz"):
            try:
                row = first_row(directory, filename + suffix)
            except FileNotFoundError:
                continue
            try:
                return str(row["broadcast"]["sessionId"])
            except (KeyError, TypeError):
                return None
    finally:
        os.close(directory)
    return None


OWNER_FILES = 5
OFF_NAME = re.compile(r"([0-9]{6}_[0-9]{2}h[0-9]{2}m[0-9]{2}s)_.+_off\.jsonl")


def complete(directory, name):
    """True when the file ends with a newline. Appending after a cut line would spoil the whole file."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        regular(fd)
        size = os.fstat(fd).st_size
        return size > 0 and os.pread(fd, 1, size - 1) == b"\n"


def folder_owner(folder):
    """Channel ID in the newest readable original of a folder. None when nothing there tells."""
    try:
        directory = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        names = sorted((n for n in os.listdir(directory) if n.endswith((".jsonl", ".jsonl.gz"))), reverse=True)
        for name in names[:OWNER_FILES]:
            try:
                return str(first_row(directory, name)["streamer"]["channelId"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    finally:
        os.close(directory)
    return None


def dedupe_key(row) -> bytes:
    key = (row["messageAt"], row["user"]["id"] or row["user"]["nickname"], row["message"], row["event"])
    extras = row.get("extras")
    if isinstance(extras, dict) and extras.get("giftId") is not None:
        # 한 사람이 여러 명에게 보낸 구독 선물은 시각과 본문이 같을 수 있다.
        key += (extras["giftId"], extras.get("receiverUserIdHash"))
    return hashlib.sha256(json.dumps(key).encode()).digest()


def tail_lines(directory, name):
    """Return complete lines from the last PRIME_TAIL bytes of a regular file."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        regular(fd)
        size = os.fstat(fd).st_size
        start = max(0, size - PRIME_TAIL)
        os.lseek(fd, start, os.SEEK_SET)
        chunks, left = [], size - start
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    lines.pop()  # unterminated last line (or the empty tail after the final newline)
    if start > 0 and lines:
        lines.pop(0)  # cut in the middle
    return lines


def line_key(line, channel_id):
    try:
        row = json.loads(line)
        if not (isinstance(row, dict) and isinstance(row["user"], dict)) or row["streamer"]["channelId"] != channel_id:
            return None
        uid, nick = row["user"].get("id"), row["user"]["nickname"]
        if not (isinstance(uid, str | None) and isinstance(nick, str) and isinstance(row["messageAt"], str)
                and isinstance(row["message"], str) and isinstance(row["event"], str)):
            return None
        return dedupe_key(row)
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


class Archive:
    def __init__(self, root: Path, channel: Channel):
        self.root = root
        self.channel = channel
        self.order = deque()
        self.seen = set()
        self.result = None  # outcome of the last write(), read by diagnostics only
        self.output = None
        self.primed = 0
        clean = re.sub(r"[^\w.-]+", "_", unicodedata.normalize("NFKC", channel.name))
        self.base = clean.strip("-_.")[:80] or "unknown"
        self.name = self.claim()
        self.prime()

    def claim(self):
        """Two channels can have the same display name. A folder that holds another channel's originals is
        left alone and the channel ID is added to the name. Once a channel has its own folder it stays there."""
        ident = self.channel.channel_id
        names = (self.base, f"{self.base}_{ident[:8]}", f"{self.base}_{ident}")
        owners = [folder_owner(self.root / name) for name in names]
        for wanted in (ident, None):
            if wanted in owners:
                return names[owners.index(wanted)]
        return names[-1]

    def prime(self):
        """Fill the duplicate list from the newest records on disk so a restart does not store them again."""
        try:
            directory = os.open(self.root / self.name, os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return
        try:
            files = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                            files.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
                    except OSError:
                        continue
            keys = []
            for _, name in sorted(files, reverse=True)[:PRIME_FILES][::-1]:
                try:
                    lines = tail_lines(directory, name)
                except (OSError, ValueError):
                    continue
                keys.extend(k for k in (line_key(line, self.channel.channel_id) for line in lines) if k is not None)
            for key in keys[-SEEN_LIMIT:]:
                if key not in self.seen:
                    self.order.append(key)
                    self.seen.add(key)
            self.primed = len(self.order)
        except (OSError, ValueError, MemoryError):
            pass
        finally:
            os.close(directory)

    def resume(self, show: Broadcast) -> Broadcast:
        """After a restart, keep writing to the newest off-air file while it belongs to the same broadcast."""
        if show.kind != "off":
            return show
        try:
            directory = os.open(self.root / self.name, os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return show
        try:
            names = set(os.listdir(directory))
            name = max((n for n in names if OFF_NAME.fullmatch(n.removesuffix(".gz"))), default="")
            if not name or name.endswith(".gz") or name + ".gz" in names or not complete(directory, name):
                return show
            row = first_row(directory, name)
            shown = row["broadcast"]
            if (row["streamer"]["channelId"], shown["sessionId"], shown["openedAt"], shown["kind"]) != (
                    self.channel.channel_id, show.session, show.opened, "off"):
                return show
            start = datetime.strptime(OFF_NAME.fullmatch(name)[1], "%y%m%d_%Hh%Mm%Ss").replace(tzinfo=KST)
            return replace(show, start=start)
        except (OSError, ValueError, KeyError, TypeError):
            return show
        finally:
            os.close(directory)

    def write(self, show: Broadcast, raw, recent: bool, now: datetime) -> bool:
        row = record(self.channel, show, raw, recent, now)
        if row is None:
            self.result = "rejected"
            return False
        key = dedupe_key(row)
        if key in self.seen:
            self.result = "duplicate"
            return False
        stamp = show.start.astimezone(KST).strftime("%y%m%d_%Hh%Mm%Ss")
        output_key = (stamp, show.kind, show.session)
        try:
            data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode()
        except (ValueError, RecursionError):
            self.result = "encode_error"
            return False
        with PUBLISH_LOCK:
            if self.output and self.output[0] == output_key:
                filename = self.output[1]
            else:
                self.name = self.claim()  # 같은 이름의 채널이 그사이 먼저 폴더를 만들었을 수 있다
                filename = f"{stamp}_{self.name}_{show.kind}.jsonl"
                existing = file_session(self.root / self.name, filename)
                if existing is not None and existing != show.session:
                    # 같은 초에 시작한 다른 방송의 원본에는 덧붙이지 않는다.
                    suffix = hashlib.sha256(show.session.encode()).hexdigest()[:16]
                    filename = f"{stamp}_{self.name}_{suffix}_{show.kind}.jsonl"
            append(self.root, self.name, filename, data)
            self.output = (output_key, filename)
        if len(self.order) >= SEEN_LIMIT:
            self.seen.remove(self.order.popleft())
        self.order.append(key)
        self.seen.add(key)
        self.result = "saved"
        return True
