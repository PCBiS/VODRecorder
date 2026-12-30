"""Recorder-side settings. Only the worker touches the archive."""
import asyncio
import contextlib
import json
import os
import re
import time
from pathlib import Path

import httpx

from chat_worker import protocol as p
from live_recorder.core import httpread
from live_recorder.platforms import credentials, registry
from live_recorder.platforms.base import host_allowed

from . import workerlog

ID = re.compile("[0-9a-f]{32}")
STATES = {"starting", "connected", "throttled", "low_space", "switching", "restricted",
          "stopped", "error", "retry", "idle", "running", "invalid_config"}
# Seconds of failing broadcast checks before the screen and Telegram say so. Only for a channel last seen live:
# chat off air is simply stored as it comes, so a failing check there needs no attention.
LOOKUP_WARN = 600
HINTS_REFRESH = 60
NAMES_MAX = 10


def initial():
    dev = os.getenv("CHAT_DEV_CHANNEL", "")
    rows = []
    if ID.fullmatch(dev):
        rows.append(dict(id=dev, name=os.getenv("CHAT_DEV_NAME") or dev, source="manual", enabled=True))
    return dict(limit=100, delete=False, recording=True, excluded=[], channels=rows)


def name_for(name, cid):
    return ("".join(c for c in str(name or "") if c.isprintable()).strip()[:30] or cid)


def channels(settings, recordings, hints, follows):
    rows = {}
    if settings["recording"]:
        for ch in recordings:
            cid = ch.channel_id
            if ch.platform == "chzzk" and ID.fullmatch(cid):
                hint = hints.get(cid)
                rows[cid] = dict(id=cid, name=name_for(ch.name, cid), source="recording",
                                 enabled=cid not in settings["excluded"],
                                 open=hint[0] if hint and time.time() - hint[1] < 300 else None)
                if rows[cid]["open"] and len(hint) > 2 and hint[2]:
                    rows[cid]["live_id"] = hint[2]
    # Following is never consent. Only explicit, persisted selections enter the queue.
    live = {x["id"]: x["open"] for x in follows}
    for row in settings["channels"]:
        rows.setdefault(row["id"], dict(row, open=live.get(row["id"]) if row["source"] == "follow" else None))
    # Recorder channels keep their sockets off air even when added by hand (the worker keeps "recording" rows anyway).
    recorder = {ch.channel_id for ch in recordings if ch.platform == "chzzk"}
    for row in rows.values():
        if row["source"] != "recording" and row["id"] in recorder:
            row["keep"] = True
    return list(rows.values())


class FollowingCredentialsRejected(ValueError):
    pass


async def following(ctx, values):
    platform = registry.get("chzzk")
    url = platform.following_url(ctx.cfg)
    if not host_allowed(url, platform.allowed_hosts(ctx.cfg), bool(ctx.cfg.allow_http)):
        raise ValueError("host")
    gate = ctx.request_gate("chzzk")
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        async with (gate.slot(2) if gate else contextlib.nullcontext()) as ticket:
            result = await httpread.aget(client, url, 2 * 1024**2, headers=platform.request_headers("api", values))
            if ticket is not None and result.status_code == 429:
                ticket.blocked()
    if result.status_code in (401, 403):
        raise FollowingCredentialsRejected("following")
    if result.status_code != 200:
        raise ValueError("following")
    out = {}
    for cid, label, live in platform.parse_following(json.loads(result.content)):
        out[cid] = dict(id=cid, name=name_for(label, cid), open=live)
    return list(out.values())


def snapshot_detail(queue, file):
    """Return (data, problem). problem is None, missing, os:<class>, invalid or schema."""
    try:
        data = p.read_json(queue, file, p.MAX_CONFIG)
    except FileNotFoundError:
        return {}, "missing"
    except OSError as exc:
        return {}, "os:" + type(exc).__name__
    except (ValueError, RecursionError):
        return {}, "invalid"
    if isinstance(data, dict) and data.get("version") == 1:
        return data, None
    return {}, "schema"


def snapshot(queue, file):
    return snapshot_detail(queue, file)[0]


def restriction_fields(row):
    reason = row.get("reason")
    return {"reason": reason} if row["state"] == "restricted" and reason in ("penalized", "login") else {}


def safe_status(queue):
    status, problem = snapshot_detail(queue, "status.json")
    rows = status.get("channels")
    rows = rows if isinstance(rows, dict) else {}
    now = time.time()
    age = now - status["at"] if type(status.get("at")) is int else None
    if problem is None:
        if age is None:
            problem = "no_at"
        elif age >= 300:
            problem = "stale"
        elif age < -5:
            problem = "future"
    online = age is not None and -5 <= age < 300
    states = {}
    for cid, r in rows.items():
        if ID.fullmatch(cid) and isinstance(r, dict) and r.get("state") in tuple(STATES):
            states[cid] = {k: v for k, v in r.items() if k == "state" or
                           (k in ("recorded", "last", "checked") and type(v) is int) or (k == "kind" and v in ("live", "off"))
                           or (k == "failing" and online and r.get("kind") == "live" and type(v) is int and v >= LOOKUP_WARN)}
            states[cid].update(restriction_fields(r))
    waiting, idle = status.get("waiting"), status.get("idle")
    storage = snapshot(queue, "storage.json")
    events = snapshot(queue, "events.json").get("events")
    lookup = status.get("lookup")
    return dict(online=online, channels=states,
                lookup={k: v for k, v in lookup.items() if k in ("gap", "queued", "blocked", "oldest") and type(v) is int}
                if isinstance(lookup, dict) else {},
                age=None if age is None else round(age), problem=problem,
                waiting=[x for x in waiting if isinstance(x, str) and ID.fullmatch(x)] if isinstance(waiting, list) else [],
                idle=[x for x in idle if isinstance(x, str) and ID.fullmatch(x)] if isinstance(idle, list) else [],
                storage={k: v for k, v in storage.items() if k in ("freeBytes", "indexBytes", "compressed",
                         "pendingImages", "failedImages", "images", "invalidFiles", "scanErrors") and type(v) is int},
                events=[dict(id=x["id"], state=x["state"], at=x["at"], **restriction_fields(x)) for x in events[-60:]
                        if isinstance(x, dict) and isinstance(x.get("id"), str) and ID.fullmatch(x["id"])
                        and x.get("state") in tuple(STATES) and type(x.get("at")) is int] if isinstance(events, list) else [])


class Control:
    def __init__(self, ctx):
        self.ctx = ctx
        self.queue = Path(os.environ["CHAT_WORKER_QUEUE"])
        self.root = Path(os.getenv("CHAT_DATA", "/chat"))
        self.path = ctx.data_dir / "channels.json"
        self.follows = []
        self.rows = []
        self.config = None
        self.next_follow = self.sent_at = 0
        self.follow_task = None
        self.generation = self.last_boot = None
        self.started = time.time()
        self.alerts = set()
        self.offline_since = None
        self.failing = set()  # channels already told about
        self.settings = initial()
        self.broken = False
        self.worker_rows, self.worker_skipped = [], 0  # 로그 묶음은 이 사본만 쓴다(이벤트 루프에서 파일을 열지 않게)
        self.log_task = None
        self.next_log = 0

    def load(self):
        if self.path.exists():
            self.settings = p.read_json(self.path.parent, self.path.name, p.MAX_CONFIG)
        else:
            p.atomic(self.path, self.settings)

    def refresh(self, settings=None):
        ctx = self.ctx
        cfg = self.settings if settings is None else settings
        source = getattr(ctx, "live_states_with_ids_provider", None) or ctx.live_states
        rows = channels(cfg, ctx.store.list_channels(), source("chzzk"), self.follows)
        now = int(time.time())
        body = p.validate(dict(version=1, channels=rows, limit=cfg["limit"], delete=cfg["delete"],
                               gap=cfg.get("gap", p.GAP_DEFAULT), generation=self.generation))
        if settings is not None:
            p.atomic(self.path, settings)
            self.settings = settings
        prev_at = self.config.get("hints_at") if isinstance(self.config, dict) else None
        prev_body = {k: v for k, v in self.config.items() if k != "hints_at"} if isinstance(self.config, dict) else None
        due = type(prev_at) is not int or not 0 <= now - prev_at < HINTS_REFRESH
        if body != prev_body or due or not (self.queue / "config.json").exists():
            config = p.validate(dict(body, hints_at=now))
            p.atomic(self.queue / "config.json", config)
            self.config = config
        self.rows = rows

    async def sync(self):
        now = time.time()
        cfg = self.ctx.cfg
        try:
            st = credentials.path(cfg, "chzzk").stat()
            generation = f"{st.st_ino}-{st.st_mtime_ns}-{st.st_size}"
        except OSError:
            generation = None
        status = snapshot(self.queue, "status.json")
        boot = status.get("boot")
        inbox = self.queue / "cookie.inbox"
        if self.generation != generation:
            self.follows = []
            self.next_follow = 0
            if self.follow_task:
                self.follow_task.cancel()
                await asyncio.gather(self.follow_task, return_exceptions=True)
                self.follow_task = None
            inbox.unlink(missing_ok=True)
            self.generation = generation
            self.sent_at = 0
        if self.follow_task and self.follow_task.done():
            try:
                self.follows = self.follow_task.result()
                self.next_follow = now + 3600
            except FollowingCredentialsRejected:
                self.next_follow = now + 3600
            except Exception:
                self.next_follow = now + 300
            self.follow_task = None
        if inbox.exists() and now - self.sent_at > 30:
            inbox.unlink(missing_ok=True)
        retry = status.get("generation") != generation and now - self.sent_at >= 60
        if generation and (now >= self.next_follow or boot != self.last_boot or not self.sent_at or retry):
            try:
                values = credentials.load(cfg, "chzzk")
            except (OSError, ValueError):  # 쿠키 파일이 깨져도 익명 채널 설정과 장애 알림은 계속한다
                values = {}
            if all(values.get(k) for k in credentials.names("chzzk")):
                if now >= self.next_follow and not self.follow_task:
                    self.follow_task = asyncio.create_task(following(self.ctx, values))
                    self.next_follow = now + 3600
                if (isinstance(boot, str) and status.get("generation") != generation
                        and type(status.get("at")) is int and abs(now - status["at"]) < 15):
                    p.publish(self.queue, "cookie.inbox", generation=generation, values=values)
                    self.sent_at, self.last_boot = now, boot
        self.refresh()
        health = safe_status(self.queue)
        active = {"penalized" if r.get("reason") == "penalized" else r["state"] for r in health["channels"].values()}
        conditions = {"offline": not health["online"] and now - self.started >= 300,
                      "restricted": "restricted" in active, "penalized": "penalized" in active,
                      "low_space": "low_space" in active}
        for key, message in (("offline", "채팅 작업기가 5분 이상 응답하지 않습니다"),
                             ("restricted", "연령 제한 채널의 치지직 로그인을 확인해 주세요"),
                             ("penalized", "이 계정이 이 채팅방에서 제재되었습니다. 약 5분 뒤 다시 시도합니다"),
                             ("low_space", "디스크 여유 부족으로 채팅 수집을 멈췄습니다")):
            if conditions[key] and key not in self.alerts:
                result = self.ctx.notify(message, key=key, dedupe_seconds=300)
                if key == "offline":
                    self.offline_since = now
                    log = getattr(self.ctx, "log", None)
                    if log:
                        worker_state = status.get("state")
                        log.warning("채팅 수집기 응답 없음 판정", extra={
                            "event": "chat_worker_offline", "status_age": health["age"], "status_problem": health["problem"],
                            "worker_state": worker_state if isinstance(worker_state, str) and worker_state in STATES else None,
                            "notify_result": str(result)})
        if "offline" in self.alerts and not conditions["offline"]:
            log = getattr(self.ctx, "log", None)
            if log:
                since = self.offline_since
                log.info("채팅 수집기 응답 복구", extra={
                    "event": "chat_worker_online",
                    "offline_seconds": None if since is None else max(0, int(now - since)), "status_age": health["age"]})
            self.offline_since = None
        self.alerts = {k for k, v in conditions.items() if v}
        if health["online"] and health["problem"] is None:  # an unreadable file is not a recovery
            self.lookup_alert(health["channels"], now)

    def lookup_alert(self, states, now):
        """One Telegram message for the channels whose broadcast checks have newly failed for LOOKUP_WARN seconds.
        The worker keeps receiving meanwhile, so nothing else would show it."""
        failing = {cid: r for cid, r in states.items() if "failing" in r}
        fresh = [cid for cid in failing if cid not in self.failing]
        recovered = len(self.failing - set(failing))
        self.failing = set(failing)
        log = getattr(self.ctx, "log", None)
        if fresh:
            names = {r["id"]: r["name"] for r in self.rows}
            lines = [f"· {names.get(cid, cid)}: {failing[cid]['failing'] // 60}분째, "
                     + ("채팅은 받는 중" if failing[cid]["state"] == "connected" else "채팅도 끊김") for cid in fresh[:NAMES_MAX]]
            if len(fresh) > NAMES_MAX:
                lines.append(f"· 외 {len(fresh) - NAMES_MAX}곳")
            lines.append("방송이 이미 끝났거나, 채팅이 바뀌기 전 방송 정보로 저장되고 있을 수 있습니다.")
            result = self.ctx.notify(f"채팅 수집: 방송 중이던 채널의 상태를 {LOOKUP_WARN // 60}분 넘게 확인하지 못했습니다", "\n".join(lines),
                                     key="lookup")
            if log:
                log.warning("채팅 방송 상태 확인 실패 지속", extra={
                    "event": "chat_lookup_failing", "count": len(fresh), "notify_result": str(result)})
        if recovered and log:
            log.info("채팅 방송 상태 확인 회복", extra={"event": "chat_lookup_recovered", "count": recovered})

    def read_worker_log(self, now):
        """작업기 기록의 끝부분을 1분마다 스레드에서 읽어 둔다. 디스크가 멈춰 있어도 이 루프는 기다리지 않는다."""
        if self.log_task and self.log_task.done():
            if not self.log_task.cancelled() and not self.log_task.exception():  # 못 읽으면 앞 사본을 둔다
                self.worker_rows, self.worker_skipped = self.log_task.result()
            self.log_task = None
        if not self.log_task and now >= self.next_log:
            self.next_log = now + 60
            self.log_task = asyncio.create_task(asyncio.to_thread(workerlog.tail, self.root))

    async def run(self):
        log = getattr(self.ctx, "log", None)
        while True:
            self.read_worker_log(time.monotonic())
            try:
                await self.sync()
                if self.broken and log:
                    log.info("채팅 제어 회복", extra={"event": "chat_control_recovered"})
                self.broken = False
            except Exception as exc:
                if not self.broken and log:
                    log.warning("채팅 제어 오류: %s", type(exc).__name__, extra={"event": "chat_control_error"})
                self.broken = True
            await asyncio.sleep(5)

    async def stop(self):
        self.task.cancel()
        if self.follow_task:
            self.follow_task.cancel()
        if self.log_task:
            self.log_task.cancel()
        await asyncio.gather(self.task, *(t for t in (self.follow_task, self.log_task) if t), return_exceptions=True)
        (self.queue / "cookie.inbox").unlink(missing_ok=True)
