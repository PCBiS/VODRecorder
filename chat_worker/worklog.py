"""Event log of the worker: one JSON line per event in <root>/.chat-log, kept a week, read by the recorder's log export.

Callers sit in the receive loop, so they only append to a bounded list and never raise; run() writes from a thread.
A full disk or an unusable folder costs log lines, never chat. No message text, nicknames, titles, addresses, tokens
or exception texts: only fixed words, numbers, exception types, channel ids and broadcast ids.
"""
import asyncio
import functools
import json
import os
import re
import time
from collections import Counter, deque
from datetime import UTC, datetime, timedelta

from .protocol import regular

FOLDER = ".chat-log"
NAME = re.compile(r"worker-(\d{8})\.jsonl")
KEEP = 7  # days
DAY_MAX = 2 * 1024**2
QUEUE_MAX = 2000
EVERY = 2  # seconds between writes
REST = 60  # seconds without file access after a failed write
REPEAT = 600  # seconds between summaries of something that goes on
BURST = 12  # lines for one (event, channel) in REPEAT seconds; the rest is only counted


def safe(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception:
            self.dropped += 1
            return None
    return wrapper


def say(**row):
    """The same kind of line on stdout, for `podman logs`. A closed stdout must not end a channel task."""
    try:
        print(json.dumps(row), flush=True)
    except (OSError, ValueError):
        pass


class Worklog:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.run_id = os.urandom(4).hex()  # not the boot id: that one authorizes delete commands
        self.rows = deque()
        self.dropped = self.failed = self.told = 0
        self.rest = float("-inf")
        self.active = {}  # (event, channel) -> [since, last line, count since that line]
        self.recent = {}  # (event, channel) -> [window start, lines, skipped]
        self.sums = Counter()
        self.summed = clock()

    def put(self, event, **fields):
        if len(self.rows) >= QUEUE_MAX:
            self.dropped += 1
            return
        self.rows.append(dict(ts=datetime.now(UTC).isoformat(timespec="milliseconds"), event=event, run=self.run_id,
                              **{k: v for k, v in fields.items() if v is not None}))

    @safe
    def tally(self, event):
        """Only a number, written every REPEAT seconds."""
        self.sums[event] += 1

    @safe
    def note(self, event, channel=None, **fields):
        now = self.clock()
        slot = self.recent.get((event, channel))
        if slot is None or now - slot[0] >= REPEAT:
            slot = self.recent[event, channel] = [now, 0, slot[2] if slot else 0]
        if slot[1] >= BURST:
            slot[2] += 1
            return
        slot[1] += 1
        self.put(event, channel_id=channel, skipped=slot[2] or None, **fields)
        slot[2] = 0

    @safe
    def begin(self, event, channel=None, **fields):
        """Something that goes on: the first time a line, then a count every REPEAT seconds until end()."""
        now = self.clock()
        item = self.active.get((event, channel))
        if item is None:
            self.active[event, channel] = [now, now, 0]
            self.note(event, channel, phase="start", **fields)
            return
        item[2] += 1
        if now - item[1] >= REPEAT:
            self.note(event, channel, phase="ongoing", seconds=round(now - item[0]), count=item[2], **fields)
            item[1:] = now, 0

    @safe
    def end(self, event, channel=None, **fields):
        item = self.active.pop((event, channel), None)
        if item:
            self.note(event, channel, phase="end", seconds=round(self.clock() - item[0]), **fields)

    @safe
    def forget(self, channel):
        for table in (self.active, self.recent):
            for key in [k for k in table if k[1] == channel]:
                del table[key]

    @safe
    def summarize(self):
        if self.clock() - self.summed >= REPEAT:
            self.summed = self.clock()
            sums, self.sums = self.sums, Counter()
            for event, count in sums.items():
                self.put(event, phase="sum", count=count)

    def counters(self):
        return dict(dropped=self.dropped, failed=self.failed)

    def write(self, root, rows):
        """In a thread. Returns how many rows did not fit in the day's limit."""
        (root / FOLDER).mkdir(mode=0o700, exist_ok=True)
        folder = os.open(root / FOLDER, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            now = datetime.now(UTC)
            oldest = (now - timedelta(days=KEEP - 1)).strftime("%Y%m%d")
            for name in os.listdir(folder):
                found = NAME.fullmatch(name)
                if found and found[1] < oldest:
                    os.unlink(name, dir_fd=folder)
            fd = os.open(now.strftime("worker-%Y%m%d.jsonl"), os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW
                         | os.O_NONBLOCK, 0o600, dir_fd=folder)
            try:
                regular(fd)
                size = os.fstat(fd).st_size
                data, kept = b"", 0
                for row in rows:
                    line = json.dumps(row, separators=(",", ":")).encode() + b"\n"
                    if size + len(data) + len(line) > DAY_MAX:
                        break
                    data, kept = data + line, kept + 1
                if data and os.write(fd, data) != len(data):
                    os.ftruncate(fd, size)  # the disk filled up halfway: leave no broken line
                    raise OSError("short write")
                return len(rows) - kept
            finally:
                os.close(fd)
        finally:
            os.close(folder)

    async def flush(self, root):
        self.summarize()
        if self.clock() < self.rest:
            return
        if self.dropped > self.told:
            lost, self.told = self.dropped - self.told, self.dropped
            self.rows.append(dict(ts=datetime.now(UTC).isoformat(timespec="milliseconds"), event="log_dropped",
                                  run=self.run_id, count=lost, failed=self.failed))
        rows, self.rows = list(self.rows), deque()
        if not rows:
            return
        try:
            over = await asyncio.to_thread(self.write, root, rows)
            self.dropped += over
            self.told += over  # a full day would only add one more line that does not fit
        except Exception:
            self.failed += 1
            self.dropped += len(rows)
            self.rest = self.clock() + REST

    async def run(self, root, stop):
        while not stop.is_set():
            await self.flush(root)
            try:
                await asyncio.wait_for(stop.wait(), EVERY)
            except TimeoutError:
                pass


LOG = Worklog()
