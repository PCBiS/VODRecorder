"""One paced lookup queue, independent sockets, one status snapshot."""
import asyncio
import heapq
import itertools
import os
import time
from collections import deque
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import chzzk, protocol as p
from .archive import iso
from .worklog import LOG, say

LOOKUP_GAP = 15  # seconds between lookup starts
TOKEN_GAP = 1  # seconds between chat token requests across the fleet
RESTART_LIMIT = 600  # longest wait before a crashed channel task is made again
TAIL = 600  # seconds a channel that is not kept stays connected after its broadcast ends
PROBE_EVERY = 60  # at most one live check a minute for a channel without sockets
# When the queue is full, routine checks go by deadline: the last check plus a target age ((2)).
DETECT_TARGET = 120  # off air or unknown: how soon a broadcast start is seen (operator target 1~2 minutes)
LIVE_TARGET = 300  # connected to a live broadcast: only title, end and room changes wait for this check
LIVE_RECHECK = 600  # 방송 중이라는 힌트가 같아도 채팅방이 바뀌었는지 다시 묻는 간격
DOWN_RECHECK = 60  # 접속이 모두 끊긴 채널의 채팅방을 다시 묻는 간격
DETAIL_RETRY = 60  # 방송 ID 불일치 상세 조회 재시도 간격
DETAIL_TRIES = 4  # 즉시 1회 + 60초 간격 3회 뒤에는 10분 간격
HINTS_FRESH = 300  # seconds; the recorder refreshes hints_at every minute, older hints are dropped


def kept(row):
    """Recorder channels (and so a pinned watch channel, which is always one) keep their sockets off air."""
    return row["source"] == "recording" or row.get("keep") is True


def ranked(rows, known):
    def priority(row):
        live = row.get("open") if row["source"] == "recording" else known.get(row["id"], row.get("open"))
        return (live is not True, p.SOURCES.index(row["source"]))
    return sorted((r for r in rows if r["enabled"]), key=priority)


class Fleet:
    def __init__(self, queue, root, worker):
        self.queue, self.root, self.worker = queue, root, worker
        self.jobs = {}
        self.hints = {}
        self.checked_hints = {}
        self.live_ids = {}
        self.checked_live_ids = {}
        self.known = {}
        self.waiters = []  # [rank, deadline, order, future]: rank 0 first lookups and recovery (in order), 1 routine by deadline
        self.pending = {}  # channel id -> its entry while it waits for a turn
        self.order = itertools.count()
        self.busy = False
        self.timer = None
        self.next = 0
        self.gap = None  # lookup spacing from config.json; None keeps LOOKUP_GAP
        self.blocked = 0
        self.gate = asyncio.Lock()
        self.token_next = 0
        self.restarts = {}
        self.strikes = 0
        self.checked = {}
        self.succeeded = {}
        self.probes = {}
        self.probe_kinds = {}
        self.shows = {}
        self.off_since = {}
        self.cookies = None
        self.generation = None
        self.rejected_generation = None
        self.publish_failed = set()
        self.events = deque(maxlen=60)
        self.boot = os.urandom(12).hex()
        self.last_status = None
        self.stages = {}  # channel id -> logged stage of a broadcast id mismatch
        self.titles = {}  # channel id -> (broadcast id, title) last seen, only to log that it changed

    def spawn(self, channel):
        """Make a channel task (first start and restart alike)."""
        worker = self.worker(self.queue, self.root, channel)
        worker.fleet = self
        return worker

    def event(self, channel, state, reason=None):
        event = dict(at=int(time.time()), id=channel.channel_id, state=state)
        if reason is not None:
            event["reason"] = reason
        self.events.append(event)

    def dispatch(self):
        """Hand the lookup turn to the best waiter once the pacing gap has passed."""
        if self.busy or self.timer:
            return
        while self.waiters and self.waiters[0][-1].done():
            heapq.heappop(self.waiters)
        if not self.waiters:
            return
        wait = self.next - time.monotonic()
        if wait > 0:
            self.timer = asyncio.get_running_loop().call_later(wait, self.wake)
            return
        self.busy = True
        heapq.heappop(self.waiters)[-1].set_result(None)

    def wake(self):
        self.timer = None
        self.dispatch()

    def release(self):
        self.busy = False
        self.dispatch()

    def deadline(self, cid, kind):
        """Last check plus the target age of this kind. A channel never checked counts as checked DETECT_TARGET ago:
        a new channel is due now."""
        target = dict(detect=DETECT_TARGET, live=LIVE_TARGET)[kind]
        return self.checked.get(cid, time.monotonic() - DETECT_TARGET) + target

    async def turn(self, rank, deadline=0.0, cid=None):
        future = asyncio.get_running_loop().create_future()
        entry = [rank, 0.0 if rank == 0 else deadline, next(self.order), future]
        heapq.heappush(self.waiters, entry)
        if cid:
            self.pending[cid] = entry
        self.dispatch()
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.release()
            raise
        finally:
            if cid and self.pending.get(cid, [None])[-1] is future:
                del self.pending[cid]

    def hurry(self, cid, kind):
        """Move a routine check that is still waiting up to the deadline of `kind` when that is earlier
        (its sockets all dropped: the room may have changed). The old entry stays in the heap as spent."""
        entry = self.pending.get(cid)
        if not entry or entry[0] == 0 or entry[-1].done():
            return
        deadline = self.deadline(cid, kind)
        if deadline >= entry[1]:
            return
        spent = asyncio.get_running_loop().create_future()
        spent.set_result(None)
        future, entry[-1] = entry[-1], spent
        fresh = [1, deadline, next(self.order), future]
        heapq.heappush(self.waiters, fresh)
        self.pending[cid] = fresh
        self.dispatch()

    async def lookup(self, channel, previous, urgent=False, kind="detect"):
        cid = channel.channel_id
        hint = self.hints.get(cid)
        live_id = self.live_ids.get(cid)
        hint_mismatch = False
        live_recheck = bool(previous and hint is True and previous.kind == "live")
        id_mismatch = live_recheck and live_id is not None and live_id != previous.session
        asked, count, since = self.checked_live_ids.get(cid, (None, 0, 0))
        new_id = id_mismatch and asked != live_id
        now = time.monotonic()
        job = self.jobs.get(cid)
        down = bool(job and hasattr(job[0], "live") and not job[0].live)
        force_detail = id_mismatch and (new_id or now - since >= (DETAIL_RETRY if count < DETAIL_TRIES else LIVE_RECHECK))
        if previous and hint is not None:
            if hint == (previous.kind == "live"):
                recheck = DOWN_RECHECK if down else LIVE_RECHECK
                success = self.succeeded.get(cid, float("-inf"))
                if not live_recheck or (not force_detail and self.checked.get(cid, success) <= success
                                        and now - success < recheck):
                    return previous
            else:
                hint_mismatch = self.checked_hints.get(cid) != hint
        rank = 0 if hint_mismatch or new_id or (urgent and not live_recheck) else 1
        await self.turn(rank, self.deadline(cid, kind), cid)
        try:
            # 요청에 실패해도 같은 힌트로 정기 조회의 순서를 계속 앞지르지 않는다.
            if hint_mismatch and self.hints.get(cid) == hint:
                self.checked_hints[cid] = hint
            if force_detail and self.live_ids.get(cid) == live_id:
                self.checked_live_ids[cid] = (live_id, 1 if new_id else count + 1, time.monotonic())
            self.checked[cid] = time.monotonic()
            self.next = time.monotonic() + self.spacing
            options = {"force_detail": True} if force_detail else {}
            try:
                try:
                    result = await chzzk.lookup(channel, previous, **options)
                except chzzk.Restricted:
                    credentials = self.cookies
                    if not credentials:
                        raise
                    result = await chzzk.lookup(channel, previous, credentials, **options)
                    if credentials is not self.cookies:
                        raise chzzk.Restricted
            except chzzk.Throttled:
                self.block()
                raise
            self.strikes = 0
            LOG.end("lookup_blocked")
            self.succeeded[cid] = time.monotonic()
            self.known[cid] = result.kind == "live"
            self.shows[cid] = result
            with suppress(Exception):  # log lines only: they must not fail a check that succeeded
                self.log_result(cid, previous, result, down, id_mismatch and (1 if new_id else count + 1))
            if live_recheck and self.hints.get(cid) is True:
                if result.kind == "off":
                    return previous
                if (result.room, result.session) == (previous.room, previous.session):
                    if result.title == previous.title:
                        return previous
                    return replace(previous, title=result.title)
            return result
        finally:
            self.release()

    def log_result(self, cid, previous, result, down, tries):
        """tries: which detail check this was while the recorder names another broadcast, or False."""
        stage = tries and ("first" if tries == 1 else "retry" if tries <= DETAIL_TRIES else "slow")
        if stage != self.stages.get(cid, False):
            self.stages[cid] = stage
            LOG.note("broadcast_id_mismatch", cid, live_id=result.session, stage=stage or "clear")
        if down and previous and previous.kind == "live":
            if result.room != previous.room:
                LOG.note("room_changed", cid, live_id=result.session)
            else:
                LOG.begin("room_recheck", cid, live_id=result.session)
        session, title = self.titles.get(cid, (None, None))
        self.titles[cid] = (result.session, result.title)
        if result.kind == "live" and session == result.session and title != result.title:
            LOG.note("title_changed", cid, live_id=result.session)

    @property
    def spacing(self):
        return self.gap or LOOKUP_GAP

    def block(self):
        if self.next - time.monotonic() <= self.spacing:
            self.next = time.monotonic() + (300, 600, 1200)[self.strikes]
            self.blocked = self.next
            LOG.begin("lookup_blocked", wait=round(self.next - time.monotonic()))
            self.strikes = min(2, self.strikes + 1)

    async def admit(self):
        """Space chat token requests across all channels and hold new connections while lookups are blocked."""
        async with self.gate:
            while (wait := max(self.token_next, self.blocked) - time.monotonic()) > 0:
                await asyncio.sleep(wait)
            self.token_next = time.monotonic() + TOKEN_GAP

    def probe_kind(self, row):
        """Kind of check for a channel without sockets: a live one over the limit is live."""
        return "live" if self.known.get(row["id"]) is True else "detect"

    async def check_waiting(self, waiting):
        """Channels without sockets (over the limit or off air) still need live checks. Never connect them here.
        Each gets its own place in the lookup queue. A waiting check whose kind changed is asked again."""
        candidates = {r["id"]: (r, self.probe_kind(r)) for r in waiting if r["id"] not in self.hints}
        for cid, task in list(self.probes.items()):
            if cid in candidates and candidates[cid][1] == self.probe_kinds.get(cid) and not task.done():
                continue
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            del self.probes[cid]
            self.probe_kinds.pop(cid, None)
        now = time.monotonic()
        for cid, (row, kind) in candidates.items():
            if cid not in self.probes and (cid not in self.checked or now - self.checked[cid] >= PROBE_EVERY):
                self.probes[cid] = asyncio.create_task(
                    self.lookup(p.Channel(cid, row["name"]), self.shows.get(cid), kind=kind))
                self.probe_kinds[cid] = kind

    def take_credentials(self, generation):
        if generation != self.generation:
            self.cookies = None
            self.generation = None
        if generation != self.rejected_generation:
            self.rejected_generation = None
        if not generation or self.generation == generation:
            return
        path = self.queue / "cookie.inbox"
        if generation == self.rejected_generation:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            return
        try:
            inbox = p.read_json(self.queue, "cookie.inbox")
            if not isinstance(inbox, dict) or inbox.get("version") != 1 or not isinstance(inbox.get("generation"), str):
                raise ValueError("invalid credential inbox")
            if inbox["generation"] != generation:
                return
            values = inbox.get("values")
            if not isinstance(values, dict) or any(not isinstance(values.get(k), str) or not values[k]
                    or not values[k].isascii() or not values[k].isprintable() or ";" in values[k]
                    for k in ("NID_AUT", "NID_SES")):
                raise ValueError("invalid credentials")
            path.unlink(missing_ok=True)
        except OSError:
            return  # 아직 없거나 잠깐 못 읽었다. 다음 바퀴에 다시 본다
        except (ValueError, RecursionError) as exc:
            self.rejected_generation = generation
            with suppress(OSError):
                path.unlink(missing_ok=True)
            say(event="cookie_rejected", error=type(exc).__name__)
            LOG.note("cookie_rejected", error=type(exc).__name__)
            return
        self.cookies, self.generation = values, generation

    def publish_status(self, filename, **fields):
        try:
            p.publish(self.queue, filename, **fields)
        except OSError as exc:
            if filename not in self.publish_failed:
                self.publish_failed.add(filename)
                say(event="publish_failed", file=filename, error=type(exc).__name__)
                LOG.begin("publish_failed", error=type(exc).__name__)
        else:
            if filename in self.publish_failed:
                self.publish_failed.remove(filename)
                say(event="publish_recovered", file=filename)
                LOG.end("publish_failed")

    async def reconcile(self, cfg, state):
        raw_cfg = cfg
        if isinstance(cfg, p.Channel):
            cfg = dict(limit=1, channels=[dict(id=cfg.channel_id, name=cfg.name, source="manual", enabled=True)])
        cfg = cfg or dict(limit=1, channels=[])
        before = self.generation
        if state != "invalid_config" or raw_cfg is None:
            self.take_credentials(None if raw_cfg is None else cfg.get("generation"))
        self.gap = cfg.get("gap")
        hints_at = cfg.get("hints_at")
        rows = cfg["channels"]
        if type(hints_at) is int and not -60 <= time.time() - hints_at <= HINTS_FRESH:
            rows = [{k: v for k, v in r.items() if k not in ("open", "live_id")} for r in rows]
            LOG.begin("hints_expired")
        else:
            LOG.end("hints_expired")
        ordered = ranked(rows, self.known)
        self.hints = {r["id"]: r["open"] for r in ordered if r["source"] == "recording" and r.get("open") is not None}
        self.checked_hints = {cid: hint for cid, hint in self.checked_hints.items() if self.hints.get(cid) == hint}
        self.live_ids = {r["id"]: live_id for r in ordered if self.hints.get(r["id"]) is True
                         and isinstance(live_id := r.get("live_id"), str) and live_id.isdecimal()}
        self.checked_live_ids = {cid: asked for cid, asked in self.checked_live_ids.items()
                                 if self.live_ids.get(cid) == asked[0]}
        now = time.monotonic()
        for cid in set(self.off_since) - {r["id"] for r in ordered}:
            del self.off_since[cid]

        def active(row):
            """Kept channels always; others only while live, and for TAIL seconds after they go off."""
            cid = row["id"]
            if kept(row):
                return True
            live = self.known.get(cid, row.get("open"))
            if live is True:
                self.off_since.pop(cid, None)
                return True
            if cid in self.jobs and live is False:
                return now - self.off_since.setdefault(cid, now) < TAIL
            return cid in self.jobs

        flags = {r["id"]: active(r) for r in ordered}
        eligible = [r for r in ordered if flags[r["id"]]]
        idle = [r for r in ordered if not flags[r["id"]]]
        selected = {r["id"]: r for r in eligible[:cfg["limit"]]}
        await self.check_waiting(eligible[len(selected):] + idle)
        for cid, (worker, task) in list(self.jobs.items()):
            if (cid not in selected or selected[cid]["name"] != worker.archive.channel.name
                    or (before != self.generation and (worker.authenticated
                        or (self.generation is not None and worker.state == "restricted")))):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.close_diag(worker)
                self.event(worker.archive.channel, "stopped")
                LOG.note("channel_state", cid, state="stopped")
                LOG.forget(cid)
                del self.jobs[cid]
                self.restarts.pop(cid, None)
        for cid, row in selected.items():
            if cid not in self.jobs:
                worker = self.spawn(p.Channel(cid, row["name"]))
                fresh = self.shows.get(cid)
                last_success = self.succeeded.get(cid, float("-inf"))
                live_id = self.live_ids.get(cid)
                if (fresh and fresh.kind == "live" and now - last_success < 30
                        and self.checked.get(cid, last_success) <= last_success
                        and (live_id is None or live_id == fresh.session)):
                    # A probe has just seen it go live: connect now instead of asking again.
                    worker.show, worker.state = fresh, "switching"
                self.jobs[cid] = (worker, asyncio.create_task(worker.run()))
        self.revive()
        rows = {}
        now, wall = time.monotonic(), time.time()
        for cid, (worker, task) in self.jobs.items():
            rows[cid] = dict(state=worker.state, recorded=worker.count, last=worker.last,
                             kind=worker.show.kind if worker.show else None, gapSince=worker.gap)
            if worker.state == "restricted" and (reason := getattr(worker, "restriction_reason", None)):
                rows[cid]["reason"] = reason
            stale = getattr(worker, "stale", None)
            if stale is not None:  # seconds since its broadcast checks began to fail
                rows[cid]["failing"] = max(0, int(now - stale))
            if cid in self.checked:
                rows[cid]["checked"] = int(wall - (now - self.checked[cid]))
        queued = sum(1 for entry in self.waiters if not entry[-1].done())
        # How long the least recently checked channel has waited: the real lookup round, connected or not.
        ages = [now - self.checked[r["id"]] for r in ordered if r["id"] not in self.hints and r["id"] in self.checked]
        kinds = dict(detect=[], live=[])
        for r in ordered:
            cid = r["id"]
            if cid in self.hints or cid not in self.checked:
                continue
            kind = getattr(self.jobs[cid][0], "kind", None) if cid in self.jobs else None
            kinds[kind() if callable(kind) else self.probe_kind(r)].append(now - self.checked[cid])
        oldest = {f"oldest{k.title()}": round(max(v)) if v else 0 for k, v in kinds.items()}
        status_fields = dict(state=state if state == "invalid_config" else ("running" if rows else state), at=int(wall),
                  boot=self.boot, generation=self.generation, channels=rows,
                  waiting=[r["id"] for r in eligible[len(selected):]], idle=[r["id"] for r in idle],
                  lookup=dict(gap=self.spacing, queued=queued, blocked=max(0, round(self.blocked - now)),
                              oldest=round(max(ages)) if ages else 0, **oldest), log=LOG.counters())
        self.last_status = status_fields
        self.publish_status("status.json", **status_fields)
        self.publish_status("events.json", events=list(self.events))
        if (self.queue / "delete.json").exists():
            try:
                self.delete(state != "invalid_config" and cfg.get("delete") is True)
            except (OSError, ValueError, RecursionError):
                with suppress(OSError):
                    (self.queue / "delete.json").unlink(missing_ok=True)

    @staticmethod
    def close_diag(worker):
        if diagnostic := getattr(worker, "diag", None):
            diagnostic.close()

    def revive(self):
        """Make a crashed channel task again after a growing wait. Other channels never wait for it."""
        now = time.monotonic()
        for cid, (worker, task) in list(self.jobs.items()):
            if not task.done():
                if cid in self.restarts and self.restarts[cid][1] is None and worker.state == "connected":
                    del self.restarts[cid]
                continue
            if task.cancelled() or not task.exception():
                continue
            worker.state = "error"
            count, due = self.restarts.get(cid, (0, None))
            if due is None:
                self.close_diag(worker)
                due = now + min(RESTART_LIMIT, 30 * 2 ** count)
                self.restarts[cid] = (count, due)
                error = type(task.exception()).__name__
                say(event="channel_crash", channel=cid, error=error, retry=round(due - now), at=iso(datetime.now(UTC)))
                LOG.note("channel_crash", cid, error=error, wait=round(due - now))
            elif now >= due:
                fresh = self.spawn(worker.archive.channel)
                self.jobs[cid] = (fresh, asyncio.create_task(fresh.run()))
                self.restarts[cid] = (count + 1, None)
                self.event(worker.archive.channel, "restarted")
                LOG.note("channel_restarted", cid)

    def delete(self, allowed):
        from .catalog import ARCHIVE_NAME
        cmd = p.read_json(self.queue, "delete.json")
        name = cmd.get("path", "") if isinstance(cmd, dict) else ""
        result = "refused"
        if allowed and isinstance(name, str) and isinstance(cmd, dict) and cmd.get("version") == 1 and cmd.get("boot") == self.boot:
            rel = Path(name)
            if (len(rel.parts) == 2 and not rel.is_absolute() and not rel.parts[0].startswith(".")
                    and ARCHIVE_NAME.fullmatch(rel.name) and name.endswith(".jsonl")):
                path = self.root / rel
                packed = path.with_suffix(".jsonl.gz")
                # Only sealed files can be deleted. Never touch a writable source.
                if not path.parent.is_symlink() and not path.exists() and packed.is_file() and not packed.is_symlink():
                    packed.unlink()
                    result = "deleted"
        self.publish_status("deleted.json", result=result, at=int(time.time()))
        (self.queue / "delete.json").unlink(missing_ok=True)

    async def close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        await self.check_waiting([])
        for _, task in self.jobs.values():
            task.cancel()
        await asyncio.gather(*(task for _, task in self.jobs.values()), return_exceptions=True)
        for worker, _ in self.jobs.values():
            self.close_diag(worker)
        self.jobs.clear()
