"""Opt-in receive/save diagnostics (CHAT_DIAG=1). Measurement only.

Only keyed fingerprints, numeric codes, counts, timestamps and room/session ids are written.
Never message text, nicknames, user id hashes, cookies or tokens.
"""
import functools
import hashlib
import hmac
import json
import math
import os
import re
import time
from collections import Counter

from .archive import parse
from .protocol import regular

KEEP = 7 * 86400
CMD_SLOTS = 32
LOG = re.compile(r"events-\d{8}\.jsonl")
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def enabled(environ=os.environ):
    return environ.get("CHAT_DIAG") == "1"


def digest(key, at, who, text, event):
    """HMAC of the canonical [messageAt, id-or-nickname, stored message, event]."""
    canon = json.dumps([at, who, text, event], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(key, canon.encode(), hashlib.sha256).digest()[:16].hex()


def fingerprint(key, fields):
    event, uid, nick, text, _, at = fields
    return digest(key, at, uid or nick, text, event)


def number(value):
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value) and abs(value) < 2**62:
        return int(value)
    return None


def safe(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self.dfd is None:
            return None
        try:
            return method(self, *args, **kwargs)
        except Exception:
            self.counts["diag_error"] += 1
            return None
    return wrapper


class Diag:
    def __init__(self, root, channel_id, show=lambda: None):
        self.counts = Counter()
        self.show = show
        self.run = os.urandom(4).hex()
        self.conn = 0
        self.dfd = self.fd = self.day = self.key = None
        self.flushed = 0
        try:
            self.open(root, channel_id)
        except (OSError, ValueError):
            self.close()

    def open(self, root, channel_id):
        if not NAME.fullmatch(channel_id):
            raise ValueError("channel id")
        base = root / ".chat-diag"
        base.mkdir(mode=0o700, exist_ok=True)
        top = os.open(base, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.mkdir(channel_id, 0o700, dir_fd=top)
            except FileExistsError:
                pass
            self.dfd = os.open(channel_id, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=top)
        finally:
            os.close(top)
        self.key = self.load_key()
        self.expire()

    def load_key(self):
        try:
            fd = os.open("key", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.dfd)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd, "rb") as stream:
                regular(fd)
                data = stream.read(33)
            if len(data) == 32:
                return data
        data = os.urandom(32)
        fd = os.open("key", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                     dir_fd=self.dfd)
        with os.fdopen(fd, "wb") as stream:
            regular(fd)
            stream.write(data)
        return data

    def expire(self):
        limit = time.time() - KEEP
        try:
            names = os.listdir(self.dfd)
        except OSError:
            self.counts["diag_error"] += 1
            return
        for name in names:
            try:
                if LOG.fullmatch(name) and os.stat(name, dir_fd=self.dfd, follow_symlinks=False).st_mtime < limit:
                    os.unlink(name, dir_fd=self.dfd)
            except OSError:
                self.counts["diag_error"] += 1

    def put(self, stage, **fields):
        if self.dfd is None:
            return
        now = time.time()
        day = time.strftime("%Y%m%d", time.gmtime(now))
        if day != self.day:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            if self.day is not None:
                self.expire()
            fd = os.open(f"events-{day}.jsonl", os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=self.dfd)
            try:
                regular(fd)
            except ValueError:
                os.close(fd)
                raise
            self.fd, self.day = fd, day
        line = dict(ts=int(now * 1000), conn=self.conn, stage=stage, **fields)
        os.write(self.fd, json.dumps(line, separators=(",", ":")).encode() + b"\n")
        if stage == "life" or now - self.flushed >= 5:
            self.flush(now)

    def flush(self, now=None):
        if self.dfd is None:
            return
        self.flushed = now or time.time()
        data = json.dumps(dict(version=1, updated=int(self.flushed * 1000), counters=dict(self.counts)),
                          separators=(",", ":")).encode()
        fd = os.open("counters.json.tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600,
                     dir_fd=self.dfd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace("counters.json.tmp", "counters.json", src_dir_fd=self.dfd, dst_dir_fd=self.dfd)

    def close(self):
        for name in ("fd", "dfd"):
            if getattr(self, name) is not None:
                try:
                    os.close(getattr(self, name))
                except OSError:
                    pass
                setattr(self, name, None)

    def view(self, link):
        return View(self, link)

    @safe
    def event(self, what, link=0, **fields):
        if what == "connect":
            self.conn += 1
        show = self.show()
        self.counts["life_" + what] += 1
        self.put("life", what=what, link=link, room=getattr(show, "room", None), kind=getattr(show, "kind", None),
                 sid=getattr(show, "session", None), run=self.run, **fields)

    def count(self, name):
        if self.dfd is not None:
            self.counts[name] += 1

    @safe
    def reject(self, cmd, reason, raw=None, fp=None, link=0):
        raw = raw if isinstance(raw, dict) else {}
        code = raw.get("msgTypeCode") or raw.get("messageTypeCode")
        self.counts["reject_" + reason] += 1
        extra = {} if fp is None else dict(fp=fp)
        self.put("reject", link=link, reason=reason, cmd=number(cmd), code=code if type(code) is int else None,
                 t=number(raw.get("msgTime") or raw.get("messageTime")), **extra)

    @safe
    def batch(self, cmd, items, recent, connected=True, link=0):
        self.counts["batch_items"] += len(items)
        if recent:
            self.put("batch", link=link, cmd=number(cmd), n=len(items))
        for raw in items:
            self.recv(cmd, raw, recent, connected, link)

    @safe
    def recv(self, cmd, raw, recent, connected=True, link=0):
        fields, reason = parse(raw)
        if not connected:
            # The reference collector stores these, so keep a fingerprint for exact matching.
            self.reject(cmd, "before_connected", raw, None if fields is None else fingerprint(self.key, fields), link)
        elif fields is None:
            self.reject(cmd, reason, raw, None, link)
        else:
            code = raw.get("msgTypeCode") or raw.get("messageTypeCode")
            self.counts["recv"] += 1
            self.put("recv", link=link, cmd=number(cmd), code=code, t=number(raw.get("msgTime") or raw.get("messageTime")),
                     recent=recent, fp=fingerprint(self.key, fields))

    @safe
    def fp(self, raw):
        fields, _ = parse(raw)
        return None if fields is None else fingerprint(self.key, fields)

    @safe
    def saved(self, fp, result, link=0):
        self.counts["save_" + result] += 1
        if fp is not None:
            self.put("save", fp=fp, result=result, link=link)

    @safe
    def count_cmd(self, cmd):
        """Count an unhandled frame command by number; at most CMD_SLOTS distinct numbers get their own counter."""
        num = number(cmd)
        if num is None or not 0 <= num <= 999999:
            name = "frame_cmd_invalid"
        else:
            name = f"frame_cmd_{num}"
            if name not in self.counts and sum(k.startswith("frame_cmd_") and k[10:].isdigit() for k in self.counts) >= CMD_SLOTS:
                name = "frame_cmd_overflow"
        self.counts[name] += 1


class View:
    """One receive link's handle on the shared Diag: the same calls with the link id attached."""

    def __init__(self, diag, link):
        self.diag, self.link = diag, link

    def event(self, what, **fields):
        self.diag.event(what, link=self.link, **fields)

    def count(self, name):
        self.diag.count(name)

    def reject(self, cmd, reason, raw=None, fp=None):
        self.diag.reject(cmd, reason, raw, fp, self.link)

    def batch(self, cmd, items, recent, connected=True):
        self.diag.batch(cmd, items, recent, connected, self.link)

    def count_cmd(self, cmd):
        self.diag.count_cmd(cmd)
