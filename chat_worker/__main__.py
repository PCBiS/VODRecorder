"""Chat worker process. Each subscription has its own receive task."""
import asyncio
import os
import random
import shutil
import signal
import time
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path


from . import __version__, chzzk, diag
from .archive import Archive, iso
from .protocol import publish, read_config
from .storage import maintain
from .worklog import LOG, say


CONFIG_GRACE = 300  # seconds to keep the last valid config on read or reconcile errors


def read_state(queue):
    try:
        return read_config(queue), "idle"
    except FileNotFoundError:
        return None, "missing"
    except (ValueError, OSError, RecursionError):
        return None, "invalid_config"


class Fatal(Exception):
    """A save failure inside a link. It ends the whole session instead of being retried by that link."""


STALE_LIMIT = 600  # seconds without any link, on failing lookups, before a session starts over


def jitter(seconds):
    """Spread retries so links cut at the same moment do not come back at the same moment."""
    return seconds * random.uniform(0.5, 1.5)


def link_count(environ=os.environ):
    return 1 if environ.get("CHAT_LINKS", "").strip() == "1" else 2


class Worker:
    def __init__(self, queue, root, channel):
        self.queue = queue
        self.archive = Archive(root, channel)
        self.show = None
        self.count = 0
        self.gap = None
        self.state = "starting"
        self.restriction_reason = None
        self.paused = False
        self.next_check = 0
        self.poll_interval = 30
        self.stale = None
        self.unsaved = False
        self.delay = 2
        self.fleet = None
        self.last = None
        self.links = link_count()
        self.stagger = 20
        self.backoff = 2
        self.auth = {}
        self.failures = 0
        self.live, self.since, self.attempts = set(), {}, {}
        self.diag = diag.Diag(root, channel.channel_id, lambda: self.show) if diag.enabled() else None
        if self.diag:
            self.diag.event("primed", n=self.archive.primed)

    def note(self, exc, link=None):
        if self.diag:
            self.diag.event("error", link=getattr(exc, "link", 0) if link is None else link, exc=type(exc).__name__)

    def kind(self):
        """Target age of the next routine poll (fleet.deadline). Off air, failing or with every socket down it is
        a start or room check (detect); only a healthy live session can wait longer (live)."""
        if self.stale or not self.live or not self.show or self.show.kind != "live":
            return "detect"
        return "live"

    async def lookup(self, urgent=False):
        if self.fleet:
            return await self.fleet.lookup(self.archive.channel, self.show, urgent, self.kind())
        return await chzzk.lookup(self.archive.channel, self.show)

    def report(self, state):
        self.state = state
        if self.fleet:
            return
        publish(self.queue, "status.json", state=state, recorded=self.count,
                at=iso(datetime.now(UTC)), gapSince=self.gap,
                channelId=self.archive.channel.channel_id,
                kind=self.show.kind if self.show else None,
                **({"reason": self.restriction_reason} if self.restriction_reason else {}))

    def transition(self, state, reason=None):
        changed = self.state != state or self.restriction_reason != reason
        if self.fleet and changed:
            self.fleet.event(self.archive.channel, state, reason)
        self.restriction_reason = reason
        if self.diag and state != "connected" and state != self.state:
            self.diag.event("state", state=state)
        if state == "connected" and self.gap:
            say(event="gap_end", since=self.gap, at=iso(datetime.now(UTC)))
            self.gap = None
            self.log(LOG.end, "chat_gap")
        elif self.state == "connected" and state != "connected":
            self.gap = iso(datetime.now(UTC))
            say(event="gap_start", at=self.gap)
            self.log(LOG.begin, "chat_gap", state=state, reason=reason)
        elif changed:
            self.log(LOG.note, "channel_state", state=state, reason=reason)
        self.report(state)

    def log(self, write, event, **fields):
        write(event, self.archive.channel.channel_id, live_id=self.show.session if self.show else None, **fields)

    def space(self):
        if time.monotonic() >= self.next_check:
            free = shutil.disk_usage(self.archive.root).free
            self.paused = free < (12 if self.paused else 10) * 1024**3
            self.next_check = time.monotonic() + 60
        return not self.paused

    def save(self, item, recent, link=0):
        fp = self.diag.fp(item) if self.diag else None
        if not self.space():
            if self.diag:
                self.diag.saved(fp, "low_space", link)
            raise OSError("space")
        try:
            wrote = self.archive.write(self.show, item, recent, datetime.now(UTC))
        except Exception as exc:
            if self.diag:
                self.diag.saved(fp, "sealed" if str(exc) == "sealed archive" else "append_error", link)
            self.unsaved = True
            self.log(LOG.begin, "save_failed", error=type(exc).__name__)
            raise
        if self.unsaved:
            self.unsaved = False
            self.log(LOG.end, "save_failed")
        if self.diag:
            self.diag.saved(fp, self.archive.result, link)
        if wrote:
            self.count += 1
            self.last = int(time.time())

    @property
    def authenticated(self):
        return any(self.auth.values())

    def stagger_wait(self, link):
        others = [t for n, t in self.attempts.items() if n != link]
        return max(others) + self.stagger - time.monotonic() if others else 0

    async def pause(self, link):
        """Keep each link's connect attempts at least `stagger` seconds after the other link's latest one.
        The fleet gate comes before the stamp, so waiting there cannot squeeze the two links together."""
        while True:
            wait = self.stagger_wait(link)
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            if self.fleet:
                await self.fleet.admit()
            if self.stagger_wait(link) <= 0:
                self.attempts[link] = time.monotonic()
                return

    def ready(self, link):
        self.failures = 0
        self.log(LOG.end, "session_failed")
        self.log(LOG.end, "room_recheck")
        self.live.add(link)
        self.since[link] = time.monotonic()
        if self.state != "connected":
            self.transition("connected")

    async def link(self, n):
        """One receive link. With several links it reconnects on its own; with one the error ends the session."""
        from websockets.asyncio.client import connect
        from websockets.exceptions import WebSocketException

        view = self.diag.view(n) if self.diag else None

        def store(item, recent):
            try:
                self.save(item, recent, n)
            except Exception as exc:
                raise Fatal(exc) from None

        delay = self.backoff
        while True:
            await self.pause(n)
            try:
                if view:
                    view.event("connect")
                try:
                    cookies = self.fleet.cookies if self.fleet else None
                    access, uid = await chzzk.access_for(self.show.room, cookies)
                    if uid and self.fleet and cookies is not self.fleet.cookies:
                        raise ValueError("credentials changed")
                    self.auth[n] = uid is not None
                    async with connect(chzzk.endpoint(self.show.room), proxy=None, compression=None,
                                       open_timeout=10, close_timeout=2, max_size=2**20) as ws:
                        await chzzk.receive(ws, self.show.room, access, lambda: self.ready(n), store, uid, view)
                finally:
                    if n in self.live:
                        self.live.discard(n)
                        self.dropped = time.monotonic()
                    if view:
                        view.event("disconnect")
            except (OSError, HTTPException, ValueError, WebSocketException, RecursionError, TimeoutError) as exc:
                exc.link = n
                if self.links == 1 or str(exc) == "credentials changed":
                    raise
                self.note(exc, n)
                LOG.tally("link_dropped")
                if time.monotonic() - self.since.pop(n, float("inf")) >= self.poll_interval:
                    delay = self.backoff
                if not self.live:
                    self.transition("retry")
                    if self.fleet:
                        self.fleet.hurry(self.archive.channel.channel_id, self.kind())
                await asyncio.sleep(jitter(delay))
                delay = min(120, delay * 2)
            except (chzzk.Restricted, chzzk.Throttled) as exc:
                exc.link = n
                raise

    async def session(self):
        self.live, self.since, self.attempts = set(), {}, {}
        self.dropped = None  # when a link that was up last went down
        links = [asyncio.create_task(self.link(n)) for n in range(self.links)]
        poll, self.stale = None, None

        def ended(done):
            try:
                return done.pop().result()
            except Fatal as fatal:
                raise fatal.args[0] from None

        try:
            while True:
                done, _ = await asyncio.wait(links, timeout=self.poll_interval, return_when=asyncio.FIRST_COMPLETED)
                if done:
                    return ended(done)
                if not self.space():
                    raise OSError("space")
                # The poll may wait long in the shared queue. A link that ends meanwhile still ends the session.
                poll = asyncio.create_task(self.lookup())
                done, _ = await asyncio.wait([*links, poll], return_when=asyncio.FIRST_COMPLETED)
                if poll not in done:
                    return ended(done)
                try:
                    new = poll.result()
                except (OSError, HTTPException, ValueError, RecursionError, chzzk.Throttled, chzzk.Restricted) as exc:
                    # A failed poll says nothing about the sockets. Keep receiving on the last known broadcast.
                    # Starting over needs a lookup that works, so it cannot help while a link is still up: a room
                    # whose lookups kept failing lost 82 minutes of chat this way. Links reconnect without a lookup, so once
                    # one was up they get STALE_LIMIT from the last drop, also when the poll says restricted.
                    if isinstance(exc, chzzk.Throttled) and not self.fleet:
                        raise
                    self.note(exc)
                    self.stale = self.stale or time.monotonic()
                    say(event="lookup_failed", channel=self.archive.channel.channel_id, error=type(exc).__name__,
                        reason=chzzk.reason(exc), seconds=round(time.monotonic() - self.stale), at=iso(datetime.now(UTC)))
                    self.log(LOG.begin, "lookup_failed", error=type(exc).__name__, reason=chzzk.reason(exc))
                    if not self.live:
                        if self.dropped is None and isinstance(exc, chzzk.Restricted):
                            raise
                        if time.monotonic() - max(self.stale, self.dropped or 0) >= STALE_LIMIT:
                            raise
                    continue
                self.stale = None
                self.log(LOG.end, "lookup_failed")
                if new.room != self.show.room:
                    self.show = new
                    self.transition("switching")
                    return
                self.show = new
                self.delay = 2
                self.report(self.state)
        finally:
            pending = [*links, poll] if poll else links
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def run(self):
        from websockets.exceptions import WebSocketException

        while True:
            try:
                if not self.space():
                    self.transition("low_space")
                    await asyncio.sleep(60)
                    continue
                if self.state != "switching":
                    # First lookups and recovery go ahead of routine polls, until a channel keeps failing.
                    first = self.show is None
                    self.show = await self.lookup(urgent=self.failures < 3)
                    if first:
                        self.show = self.archive.resume(self.show)
                await self.session()
                continue
            except chzzk.Restricted as exc:
                self.failures += 1
                self.note(exc)
                self.transition("restricted", "penalized" if isinstance(exc, chzzk.Penalized) else "login")
                await asyncio.sleep(jitter(300))
            except chzzk.Throttled as exc:
                self.failures += 1
                self.note(exc)
                if self.fleet:
                    self.fleet.block()
                self.transition("throttled")
                await asyncio.sleep(jitter(300))
            except (OSError, HTTPException, ValueError, WebSocketException, RecursionError) as exc:
                self.failures += 1
                self.note(exc)
                self.log(LOG.begin, "session_failed", error=type(exc).__name__, reason=chzzk.reason(exc))
                self.transition("low_space" if self.paused else "retry")
                await asyncio.sleep(jitter(self.delay))
                self.delay = min(120, self.delay * 2)


async def main():
    queue = Path(os.environ.get("CHAT_WORKER_QUEUE", "/chatq"))
    root = Path(os.environ.get("CHAT_DATA", "/chat"))
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    publish(queue, "hello.json", worker="chat", release=__version__, at=iso(datetime.now(UTC)))
    LOG.note("worker_start", release=__version__, links=link_count())
    async with asyncio.TaskGroup() as group:
        group.create_task(LOG.run(root, stop))
        group.create_task(maintain(queue, root, stop))
        group.create_task(watchdog(stop))
        await collect(queue, root, stop)
    publish(queue, "storage.json", state="stopped")
    LOG.note("worker_stop")
    try:
        await asyncio.wait_for(LOG.flush(root), 3)
    except TimeoutError:
        pass


async def watchdog(stop, clock=time.monotonic):
    """Report event loop stalls: a 1 s sleep that took 5 s or more longer than planned."""
    while not stop.is_set():
        begin = clock()
        try:
            await asyncio.wait_for(stop.wait(), 1)
        except TimeoutError:
            pass
        late = clock() - begin - 1
        if late >= 5 and not stop.is_set():
            say(event="loop_stall", seconds=round(late, 1), at=iso(datetime.now(UTC)))
            LOG.note("loop_stall", seconds=round(late, 1))


async def collect(queue, root, stop, clock=time.monotonic):
    from .fleet import Fleet
    fleet = Fleet(queue, root, Worker)
    last_cfg, invalid_since, error_since = None, None, None
    try:
        while not stop.is_set():
            begin = clock()
            raw, state = read_state(queue)
            if state != "invalid_config":
                LOG.end("config_invalid")
            if state == "missing" or (state == "idle" and raw is None):
                last_cfg, invalid_since = None, None
                cfg, state = None, "idle"
            elif state == "idle":
                last_cfg, invalid_since = raw, None
                cfg = raw
            else:
                if invalid_since is None:
                    invalid_since = begin
                LOG.begin("config_invalid", held=last_cfg is not None)
                if last_cfg is not None and begin - invalid_since < CONFIG_GRACE:
                    cfg = last_cfg
                else:
                    if last_cfg is not None:
                        LOG.note("hold_expired", reason="config", count=len(fleet.jobs))
                    last_cfg, cfg = None, None
            try:
                await fleet.reconcile(cfg, state)
                error_since = None
                LOG.end("reconcile_failed")
            except (OSError, TypeError, ValueError, RecursionError) as exc:
                LOG.begin("reconcile_failed", error=type(exc).__name__)
                if error_since is None:
                    error_since = begin
                if (fleet.last_status is not None or fleet.jobs) and begin - error_since < CONFIG_GRACE:
                    # Keep receiving across transient errors; preserve the last snapshot timestamp so prolonged failure ages offline.
                    if fleet.last_status is not None:
                        fleet.publish_status("status.json", **(fleet.last_status | dict(state="invalid_config")))
                else:
                    if fleet.jobs:
                        LOG.note("hold_expired", reason="reconcile", count=len(fleet.jobs))
                    last_cfg = None
                    await fleet.close()
                    fleet.publish_status("status.json", state="invalid_config")
            reconciled = clock()
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                pass
            total = clock() - begin
            if total >= 10:
                say(event="slow_cycle", seconds=round(total, 1), reconcile=round(reconciled - begin, 1),
                    at=iso(datetime.now(UTC)))
                LOG.note("slow_cycle", seconds=round(total, 1))
    finally:
        await fleet.close()
        fleet.publish_status("status.json", state="stopped")


if __name__ == "__main__":
    asyncio.run(main())
