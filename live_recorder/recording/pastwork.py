"""지난 부분 받기의 관리: 일 만들기, 수신기 실행·양보·재시도, 조립과 등록, 기동 복구, 멈추는 길.

실시간 녹화는 바꾸지 않는다. 여기서 무엇이 실패해도 실시간 녹화는 그대로 돈다.
- 일은 방송당 하나다. 실시간 녹화가 목록 끝을 따라잡으면 만든다. 받는 곳은 `<채널 폴더>/.work/past-<번호>-<표식>/`다.
- 플랫폼에서 한 번에 하나만 받는다. 끝난 방송의 일 먼저, 그다음 오래된 순이다.
- 재생 주소는 실시간 녹화가 알려 준 마지막 것을 메모리에만 둔다. 로그와 저장소에는 쓰지 않는다.
- 끝나면(완료·포기·중지) 이어진 덩어리를 한 원본으로 붙여 끝난 세션 한 줄로 등록하고 마무리에 넘긴다.
  붙이기 → 채널 폴더로 이름 바꾸기 → 등록(한 트랜잭션) → 받는 폴더 지우기 순서이고,
  다시 떴을 때는 저장소의 상태가 아니라 받는 폴더가 있는지로 어디까지 했는지를 가린다.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .. import lowprio
from ..core import childenv, dotdirs, naming
from ..core import store as st
from ..core.naming import KST, PART_SUFFIX, audio_part
from ..core.pathguard import guard
from ..platforms import registry
from .pastjob import confirmed

if TYPE_CHECKING:
    from .engine import ChannelWorker, Engine

log = logging.getLogger("live_recorder.engine")
rlog = logging.getLogger("live_recorder.receiver")

CHUNK_SECONDS = 600  # 덩어리 하나의 길이
CAUGHT_UP = 30.0  # 실시간 녹화가 목록 끝에서 이 안이면 따라잡은 것이다
YIELD_BEHIND = 60.0  # 실시간 녹화가 이보다 밀리면 양보한다
YIELD_SECONDS = 60.0  # 양보한 뒤 다시 받기까지
RETRY_SECONDS = 60.0  # 연결·인증 실패와 디스크 부족 뒤 다시 보기까지
THROTTLE_SECONDS = 600.0  # 플랫폼이 막았을 때 다시 받기까지
MAX_TRIES = 3  # 덩어리 하나 없이 이어서 실패할 수 있는 횟수
STALL_SECONDS = 600.0  # 받는 동안(양보·대기는 빼고) 이만큼 덩어리가 확정되지 않으면 그만둔다
FORBID_SECONDS = 10.0  # 허브의 녹화 금지가 이만큼 이어져야 그만둔다(끄기를 눌렀다가 거부되는 잠깐도 금지로 보인다)
DEADLINE_MIN, DEADLINE_MAX = 600.0, 6 * 3600.0  # 방송이 끝난 뒤의 기한(남은 길이만큼, 이 사이)
REMOVE = "channel_removed"
_DONE = ("past_done", "past_gone")  # 받을 수 있는 것을 다 받았다
_STOPPED = ("user_stop", "platform_off", "link_forbidden", REMOVE)
_FINAL = _DONE + ("past_variant", "unsupported")  # 수신기가 이 까닭으로 끝나면 다시 받지 않는다
# 끝까지 받지 못한 까닭의 글(기록의 메모와 알림). 없는 까닭은 수신기가 스스로 끝난 것이다
_WHY = {
    "chunk_broken": "받아 둔 덩어리가 없거나 온전하지 않습니다",
    "past_gone": "더 앞부분이 플랫폼에 남아 있지 않습니다", "user_stop": "그만 받기나 녹화 중지를 눌렀습니다",
    "platform_off": "플랫폼을 껐습니다", "link_forbidden": "플랫폼을 껐습니다", "interrupted": "받은 뒤 서버가 갑자기 꺼졌습니다",
    "deadline": "방송이 끝난 뒤 받을 수 있는 시간이 지났습니다", "stalled": "10분 동안 더 받지 못했습니다",
    "disk_low": "디스크 여유가 모자랍니다", "no_source": "방송이 끝나 재생 주소를 알 수 없습니다",
    "past_throttled": "플랫폼이 요청을 막았습니다", "past_auth": "재생 주소가 거부됐습니다", "past_net": "연결이 이어서 실패했습니다",
    "past_variant": "실시간 녹화와 같은 화질을 찾지 못했습니다", "unsupported": "지원하지 않는 형식입니다",
}
_OUT = "out."  # 받는 폴더 안의 붙인 파일(`out.v`, `out.a`)


class _Halt(Exception):
    """붙이는 도중 서버가 꺼지거나 채널이 지워졌다."""


@dataclass
class Source:
    master_url: str
    refresh: Any


def status_of(reason: str) -> str:
    return "done" if reason in _DONE else "stopped" if reason in _STOPPED else "gave_up"


def shortfall(reason: str) -> str:
    """끝까지 받지 못했다는 한 줄."""
    return f"지난 부분을 처음까지 받지 못했습니다: {_WHY.get(reason, '받는 도구가 멈췄습니다')}"


def work_dir(job: dict[str, Any], prefix: str = "past") -> str:
    # 새 저장소가 같은 녹화 폴더를 써도 앞 저장소의 덩어리를 건드리지 않는다.
    mark = hashlib.blake2s(f"{job['created_at']}:{job['live_id']}".encode(), digest_size=10).hexdigest()
    return os.path.join(job["folder"], dotdirs.WORK_DIR, f"{prefix}-{job['id']}-{mark}")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _ts(text: str | None) -> float:
    try:
        return datetime.fromisoformat(text).timestamp()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _size(path: str | Path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _unlink(*paths: str | Path) -> None:
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


def _sync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _drop(job: dict[str, Any]) -> None:
    """받는 폴더를 지운다. 이름을 한 번 바꾼 뒤 지워, 지우다 만 폴더가 덩어리 폴더로 보이지 않게 한다."""
    folder, gone = work_dir(job), work_dir(job, "gone")
    shutil.rmtree(gone, ignore_errors=True)
    try:
        os.rename(folder, gone)
    except OSError:
        return
    shutil.rmtree(gone, ignore_errors=True)


def _whole(folder: str, first: int, last: int, names: str) -> bool:
    """덩어리의 파일 크기가 확정할 때 적어 둔 것과 같은가."""
    base = os.path.join(folder, f"c-{first}-{last}")
    try:
        with open(os.path.join(base, "info.json"), encoding="utf-8") as f:
            sizes = json.load(f)["bytes"]
        return set(sizes) == set(names) and all(os.path.getsize(os.path.join(base, n)) == sizes[n] for n in names)
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return False


class Watch:
    """실시간 녹화 한 번을 지켜본다: 주소를 넘겨받고, 양보할 일을 알리고, 조건이 맞으면 일을 만든다."""

    def __init__(self, work: "PastWork", worker: "ChannelWorker", ch: st.Channel, info: Any, settings: Any, refresh: Any,
                 name_for: Callable[[datetime], str]):
        self.work, self.ch, self.info, self.settings = work, ch, info, settings
        self.worker = worker
        self.key = (worker.platform_id, str(info.live_id))
        self.refresh, self.name_for = refresh, name_for
        self.report = settings.past_start_hours > 0  # 꺼져 있으면 양보할 일만 알린다
        self.settled = not (self.report and ch.extension == ".mp4" and settings.remux_enabled)
        self.variant: dict[str, Any] | None = None
        self.broken = False

    async def event(self, sid: int, ev: dict[str, Any]) -> None:
        try:
            await self._event(sid, ev)
        except Exception:  # noqa: BLE001 - 지난 부분 때문에 실시간 녹화의 사건 읽기가 끊기지 않는다
            if not self.broken:
                self.broken = True
                log.exception("지난 부분 받기 준비 중 예외", extra={"event": "past_exception", "channel_id": self.ch.channel_id,
                                                                  "platform": self.key[0], "live_id": self.key[1]})

    async def _event(self, sid: int, ev: dict[str, Any]) -> None:
        work, kind = self.work, ev.get("event")
        if kind == "source":
            if self.report and isinstance(ev.get("master_url"), str):
                work.sources[self.key] = Source(ev["master_url"], self.refresh)
        elif kind == "start":
            self.variant = {k: ev.get(k) for k in ("codec", "codecs", "width", "height", "frame_rate")}
            self.variant["separate_audio"] = bool(ev.get("separate_audio"))
        elif kind in ("gap", "refresh"):
            work.give_way(self.key[0])
        elif kind == "progress":
            d = ev.get("segment_seconds") or 0
            lags = [ev.get("behind")] + ([ev.get("audio_behind")] if "audio_behind" in ev else [])
            late = None if None in lags else max(int(x) for x in lags if x is not None) * d
            if late is not None and late > YIELD_BEHIND:
                work.give_way(self.key[0])
            if ev.get("bytes") and ev.get("media_seconds"):
                work.rates[self.key] = ev["bytes"] / ev["media_seconds"]
            if not self.settled and d > 0 and late is not None and late <= CAUGHT_UP:
                await self._create(sid, ev, float(d))

    def ended(self, kind: str) -> None:
        """실시간 녹화 한 번이 끝났다. 끊겨서 끝났으면 다시 붙는 동안 양보한다."""
        if kind in ("disconnected", "stalled", "start_failed"):
            self.work.give_way(self.key[0])
        if self.key not in self.work.keys:
            self.work.sources.pop(self.key, None)
            self.work.rates.pop(self.key, None)

    def _skip(self, reason: str) -> None:
        self.settled = True
        log.info("지난 부분을 받지 않는다: %s", reason, extra={"event": "past_skipped", "channel_id": self.ch.channel_id,
                                                         "platform": self.key[0], "live_id": self.key[1], "reason": reason})

    async def _create(self, sid: int, ev: dict[str, Any], d: float) -> None:
        work, store = self.work, self.work.store
        platform_id, live_id = self.key
        mine = ev.get("first_seq")
        if not isinstance(mine, int) or ("audio_first_seq" in ev and ev["audio_first_seq"] is None):
            return
        if await work.db(store.past_job_of, platform_id, live_id):  # 끝난 일도 다시 만들지 않는다
            self.settled = True
            return
        if ev.get("audio_first_seq", mine) != mine:
            return self._skip("audio_start_differs")
        rows = [r for r in await work.db(store.sessions_of_live, self.ch.channel_id, live_id, platform_id)
                if r.get("source") != st.SOURCE_PAST and (r["id"] == sid or (r.get("bytes") or 0) > 0)]
        me = next((r for r in rows if r["id"] == sid), None)
        if me is None:
            return
        firsts = {r["id"]: mine if r["id"] == sid else r.get("first_seq") for r in rows}
        if None in firsts.values():
            return self._skip("first_seq_missing")
        own = min(rows, key=lambda r: firsts[r["id"]])
        stop = firsts[own["id"]]
        when = ev.get("first_media_time") if own["id"] == sid else own.get("first_media_time")
        if stop <= 0:  # 방송의 처음부터 받았다
            self.settled = True
            return
        if not when:
            return self._skip("start_time_missing")
        start = max(0, stop - int(self.settings.past_start_hours * 3600 / d))
        begin = self.info.started_at or (datetime.fromisoformat(when) - timedelta(seconds=(stop - start) * d)).astimezone(KST)
        folder = Path(self.ch.output_dir)
        async with guard.reserve() as reservation:
            # 이름은 지금 정해 적어 둔다. 그 뒤로는 일 줄이 이 자리를 지킨다
            final = await asyncio.to_thread(naming.unique_path, folder, self.name_for(begin), reservation=reservation)
            jid = await work.db(
                store.create_past_job, platform=platform_id, channel_id=self.ch.channel_id, live_id=live_id,
                title=me.get("title"), folder=str(folder), part_path=str(final) + PART_SUFFIX, final_path=str(final),
                quality_label=me.get("quality_label"), video_codec=me.get("video_codec"), start_seq=start, stop_seq=stop,
                stop_time=when, segment_seconds=d, variant=self.variant)
            if jid is not None and self.worker.stop_requested:
                work.asks.setdefault(jid, "user_stop")
        self.settled = True
        if jid is None:
            return
        work.keys.add(self.key)
        work.active.add(platform_id)
        log.info("지난 부분 받기를 만들었다: 조각 %d~%d (%.0f초)", start, stop - 1, (stop - start) * d,
                 extra={"event": "past_created", "channel_id": self.ch.channel_id, "platform": platform_id,
                        "live_id": live_id, "start_seq": start})
        work.wake()


class PastWork:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.now: Callable[[], float] = time.time  # 기한·대기·무진행을 재는 시계(시험에서 바꾼다)
        self.sources: dict[tuple[str, str], Source] = {}  # (플랫폼, 방송) → 마지막 재생 주소. 메모리에만 둔다
        self.rates: dict[tuple[str, str], float] = {}  # 실시간 녹화의 초당 바이트
        self.keys: set[tuple[str, str]] = set()  # 끝나지 않은 일이 있는 방송
        self.active: set[str] = set()  # 끝나지 않은 일이 있는 플랫폼
        self.pause: dict[str, float] = {}  # 플랫폼 → 양보가 끝나는 시각
        self.asks: dict[int, str] = {}  # 일 → 끝내 달라는 까닭(중지·삭제)
        self.retry_at: dict[int, float] = {}  # 저장소에 다음 시각을 쓰지 못해도 기다린다
        self.halts: dict[int, str] = {}  # 받는 중인 일 → 멈출 까닭(끄기·금지·기한)
        self.lows: dict[int, int] = {}  # 일 → 받는 중에 들은 아래 끝
        self.sizes: dict[int, int] = {}  # 일 → 받은 바이트
        self.idle: dict[int, float] = {}  # 일 → 덩어리 없이 받은 시간(초)
        self.forbidden: float | None = None  # 허브가 녹화를 금지하기 시작한 시각
        self.busy: dict[int, asyncio.Task[None]] = {}
        self.fetching: dict[str, int] = {}  # 플랫폼 → 받는 중인 일
        self.noted: set[int] = set()  # 조립 실패를 이미 남긴 일
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # 붙이기는 낮은 우선순위의 전용 스레드에서 한다. 리눅스 밖에서는 낮추면 프로세스 전체가 낮아져 그대로 둔다
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="past-join",
                                        initializer=lowprio.lower_self if sys.platform.startswith("linux") else None)

    @property
    def store(self) -> st.Store:
        return self.engine.store

    async def db(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    def wake(self) -> None:
        self._wake.set()

    def give_way(self, platform_id: str) -> None:
        """그 플랫폼의 실시간 녹화에 빠짐·주소 갱신·끊김·밀림이 있었다. 받던 것을 멈추고 1분 뒤에 잇는다."""
        self.pause[platform_id] = self.now() + YIELD_SECONDS

    # ---- 실시간 녹화 쪽 ----
    def watch(self, worker: "ChannelWorker", ch: st.Channel, info: Any, settings: Any, master: str, refresh: Any,
              name_for: Callable[[datetime], str]) -> Watch | None:
        """실시간 녹화를 시작할 때 부른다. 설정이 꺼져 있고 받는 일도 없으면 None이고, 그러면 녹화는 예전과 똑같다."""
        try:
            if not worker.platform.features.past_segments:
                return None
            on = settings.past_start_hours > 0
            if not on and worker.platform_id not in self.active:
                return None
            watch = Watch(self, worker, ch, info, settings, refresh, name_for)
            if on:
                self.sources[watch.key] = Source(master, refresh)
            return watch
        except Exception:  # noqa: BLE001 - 실시간 녹화의 시작을 막지 않는다
            log.exception("지난 부분 받기 준비 중 예외", extra={"event": "past_exception"})
            return None

    # ---- 화면·보호 ----
    def _mine(self, platform_id: str, channel_id: str) -> list[dict[str, Any]]:
        return [j for j in self.store.past_jobs(active=True) if j["platform"] == platform_id and j["channel_id"] == channel_id]

    def _low(self, job: dict[str, Any]) -> int:
        return self.lows.get(job["id"], job["stop_seq"] if job["low"] is None else job["low"])

    def state(self, platform_id: str, channel_id: str) -> dict[str, Any] | None:
        jobs = self._mine(platform_id, channel_id)
        if not jobs:
            return None
        job = min(jobs, key=lambda j: (j["status"] != "running", j["id"]))
        d = job["segment_seconds"]
        return {"status": job["status"], "reason": job["reason"], "done_seconds": (job["stop_seq"] - self._low(job)) * d,
                "total_seconds": (job["stop_seq"] - job["start_seq"]) * d, "live_id": job["live_id"]}

    def locked(self) -> list[str]:
        """끝나지 않은 일의 받는 폴더와 결과 경로. 다른 작업이 이 이름을 고르거나 옮기지 못한다."""
        out: list[str] = []
        for job in self.store.past_jobs(active=True):
            out += [work_dir(job), job["part_path"], str(audio_part(job["part_path"])), job["final_path"]]
        return out

    def busy_dirs(self) -> set[str]:
        return {os.path.realpath(job["folder"]) for job in self.store.past_jobs(active=True)}

    # ---- 멈추는 길 ----
    async def stop(self, platform_id: str, channel_id: str) -> bool:
        """그만 받는다. 받은 것은 붙여서 남긴다."""
        jobs = await self.db(self._mine, platform_id, channel_id)
        for job in jobs:
            self.asks.setdefault(job["id"], "user_stop")
        self.wake()
        return bool(jobs)

    async def remove(self, platform_id: str, channel_id: str) -> None:
        """채널 삭제. 받은 것을 붙이지 않고 지운다. 다 끝난 뒤에 돌아온다."""
        for _ in range(3):  # 지우지 못하는 일이 있어도 삭제를 붙잡지 않는다. 남은 일은 관리 바퀴가 다시 지운다
            jobs = await self.db(self._mine, platform_id, channel_id)
            if not jobs:
                return
            for job in jobs:
                self.asks[job["id"]] = REMOVE
                if job["id"] not in self.busy and self.retry_at.get(job["id"], 0) <= self.now():
                    self._spawn(job, self._discard(job))
            tasks = [self.busy[job["id"]] for job in jobs if job["id"] in self.busy]
            if not tasks:
                return
            await asyncio.wait(tasks)

    async def close(self) -> None:
        """서버 종료. 받던 수신기는 실시간 녹화와 같은 유예로 끝나고(엔진의 종료 표시를 함께 본다) 일은 다음 기동에 잇는다."""
        if self._task:
            self._task.cancel()
        tasks = list(self.busy.values())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self.engine.t.stop_grace + 6)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=self.engine.t.stop_grace + 6)
        self._pool.shutdown(wait=False)

    # ---- 기동 복구 ----
    async def recover(self) -> None:
        """기동 복구의 `.part` 검사와 마무리 예약보다 먼저 돈다."""
        await asyncio.to_thread(self._recover)

    def _recover(self) -> None:
        store = self.store
        for job in store.past_jobs():
            part = job["part_path"]
            if job["status"] in st.PAST_ENDED:
                _drop(job)  # 등록한 뒤 지우다 만 폴더
                continue
            self.engine._reap_receiver(job["pid"], job["started_at"], later=True)
            folder = work_dir(job)
            if os.path.isdir(folder):
                # 등록하기 전에 죽었다. 덩어리가 그대로 있으므로 붙이던 것과 옮기던 것을 버리고 덩어리에서 다시 한다
                _unlink(part, audio_part(part), *(os.path.join(folder, _OUT + n) for n in "va"))
            elif job["reason"] != REMOVE and (os.path.exists(part) or os.path.exists(audio_part(part))):
                # 저장소를 과거로 되돌린 경우다. 불확실한 원본은 그대로 두어 기동 검사가 알리게 한다.
                if job["low"] is None or not _size(part) or (
                        (job["variant"] or {}).get("separate_audio") and not _size(audio_part(part))):
                    store.finish_past_job(job["id"], "gave_up", "interrupted")
                    continue
                reason = job["reason"] if job["status"] == "assembling" and job["reason"] else "interrupted"
                self._register(job, reason, job["low"])
                log.warning("지난 부분의 등록만 다시 했다", extra={"event": "past_recovered", "channel_id": job["channel_id"],
                                                             "platform": job["platform"], "live_id": job["live_id"]})
                shutil.rmtree(work_dir(job, "gone"), ignore_errors=True)
                continue
            shutil.rmtree(work_dir(job, "gone"), ignore_errors=True)
            if job["status"] == "assembling":
                store.update_past_job(job["id"], pid=None, next_try_at=None)
            else:
                store.update_past_job(job["id"], status="queued", pid=None)
            self.keys.add((job["platform"], job["live_id"]))
            self.active.add(job["platform"])

    # ---- 돌리기 ----
    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="past-work")

    async def _loop(self) -> None:
        while not self.engine.stopping:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("지난 부분 받기 관리 중 예외", extra={"event": "past_exception"})
            try:
                # 일이 없으면 깨울 때까지 잔다(설정을 쓰지 않는 설치에서는 저장소를 읽지 않는다)
                await asyncio.wait_for(self._wake.wait(), self.engine.t.monitor_poll if self.active or self.busy else None)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> None:
        """끝낼 일을 끝내고, 플랫폼마다 받을 일 하나를 고른다."""
        if self.engine.stopping:
            return
        was_busy = set(self.busy)
        jobs = await self.db(self.store.past_jobs, active=True)
        self.keys = {(j["platform"], j["live_id"]) for j in jobs}
        self.active = {j["platform"] for j in jobs}
        now = self.now()
        ready: dict[str, list[dict[str, Any]]] = {}
        for job in jobs:
            if self.retry_at.get(job["id"], 0) > now:
                continue
            end = await self._verdict(job, now)
            if job["id"] in self.busy:
                if end not in (None, "past_done", "no_source"):
                    self.halts[job["id"]] = end
            elif job["id"] in was_busy:
                continue  # 읽는 사이에 작업이 끝났다. 묵은 줄로 정하지 않고 다음 바퀴에 새로 읽는다
            elif end:
                self._spawn(job, self._finish(job, end))
            elif _ts(job["next_try_at"]) <= now and (job["platform"], job["live_id"]) in self.sources:
                ready.setdefault(job["platform"], []).append(job)
        for platform_id, found in ready.items():
            if platform_id in self.fetching or self.pause.get(platform_id, 0) > now:
                continue
            job = min(found, key=lambda j: (j["deadline_at"] is None, j["id"]))  # 끝난 방송 먼저, 그다음 오래된 순
            if not await self._room(job):
                if job["reason"] != "disk_low":
                    log.warning("디스크 여유가 모자라 지난 부분을 받지 않고 기다린다",
                        extra={"event": "past_retry", "channel_id": job["channel_id"], "platform": job["platform"],
                               "live_id": job["live_id"], "reason": "disk_low"})
                await self.db(self.store.update_past_job, job["id"], status="waiting", reason="disk_low",
                              next_try_at=_iso(now + RETRY_SECONDS))
                continue
            fresh = await self.db(self.store.past_job, job["id"])
            if not fresh or fresh["status"] in st.PAST_ENDED or job["id"] in self.busy or job["id"] in self.asks:
                continue  # 디스크를 보는 사이에 채널 삭제나 그만 받기가 들어왔다
            self.fetching[platform_id] = job["id"]
            self._spawn(job, self._fetch(job))

    def _spawn(self, job: dict[str, Any], coro: Any) -> None:
        jid = job["id"]

        async def run() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001
                log.exception("지난 부분 받기 중 예외",
                    extra={"event": "past_exception", "channel_id": job["channel_id"], "platform": job["platform"],
                           "live_id": job["live_id"]})
                self.retry_at[jid] = self.now() + RETRY_SECONDS
                try:
                    if not await self.db(self.store.update_past_job, jid, next_try_at=_iso(self.retry_at[jid])):
                        self.retry_at.pop(jid, None)
                except Exception:  # noqa: BLE001
                    log.exception("지난 부분 받기 재시각 저장 중 예외", extra={"event": "past_exception"})

        def done(_: asyncio.Task[None]) -> None:
            self.busy.pop(jid, None)
            self.halts.pop(jid, None)
            if self.fetching.get(job["platform"]) == jid:
                del self.fetching[job["platform"]]
            self.wake()

        self.busy[jid] = task = asyncio.create_task(run(), name=f"past-{jid}")
        task.add_done_callback(done)

    def _live(self, job: dict[str, Any]) -> bool:
        """그 방송을 지금 녹화하고 있는가."""
        w = self.engine.workers.get((job["platform"], job["channel_id"]))
        return bool(w and w.in_broadcast and w.last_live_id == job["live_id"])

    def _over(self, job: dict[str, Any]) -> bool:
        """그 방송이 더는 녹화되지 않는 것을 확인했는가(방송 없음이나 다른 방송으로 확인됨)."""
        w = self.engine.workers.get((job["platform"], job["channel_id"]))
        return w is None or (w.last_live is not None and not w.in_broadcast
                             and not (w.last_live[0] and w.last_live_id == job["live_id"]))

    async def _verdict(self, job: dict[str, Any], now: float) -> str | None:
        """이 일을 끝낼 까닭. 없으면 None."""
        jid = job["id"]
        if self.asks.get(jid) == REMOVE or await self.db(self.store.get_channel, job["channel_id"], job["platform"]) is None:
            return REMOVE
        if job["status"] == "assembling":  # 그만 받기를 눌렀어도 붙이지 못한 뒤에는 기다렸다가 다시 붙인다
            return (job["reason"] or "interrupted") if _ts(job["next_try_at"]) <= now else None
        if jid in self.asks:
            return self.asks[jid]
        if registry.find(job["platform"]) is None or not await asyncio.to_thread(self.engine.platform_on, job["platform"]):
            return "platform_off"
        if self.engine.link_allows_recording():
            self.forbidden = None
        elif self.forbidden is None:
            self.forbidden = now
        elif now - self.forbidden >= FORBID_SECONDS:
            return "link_forbidden"
        low = self._low(job)
        if low <= job["start_seq"]:
            return "past_done"
        live = self._live(job)
        if live == bool(job["deadline_at"]):
            # 방송이 끝나면 남은 길이만큼의 기한을 건다. 양보·대기하는 동안에도 흐른다. 같은 방송을 다시 녹화하면 푼다
            left = min(max((low - job["start_seq"]) * job["segment_seconds"], DEADLINE_MIN), DEADLINE_MAX)
            job["deadline_at"] = None if live else _iso(now + left)
            await self.db(self.store.update_past_job, jid, deadline_at=job["deadline_at"])
        if job["deadline_at"] and now >= _ts(job["deadline_at"]):
            return "deadline"
        if (job["platform"], job["live_id"]) not in self.sources and self._over(job):
            return "no_source"  # 주소를 넘겨줄 녹화가 없다. 받은 것으로 끝낸다
        return None

    async def _room(self, job: dict[str, Any]) -> bool:
        """남은 부분의 예상 크기 2배 + 붙일 때 한 벌 더 드는 받은 크기 + 최소 여유의 2배가 있는가."""
        settings = await self.db(self.store.get_settings)
        jid = job["id"]
        if jid not in self.sizes:
            def received() -> tuple[int, int]:
                folder = work_dir(job)
                try:
                    chunks = confirmed(folder, job["stop_seq"])
                except FileNotFoundError:
                    chunks = []
                names = "va" if (job["variant"] or {}).get("separate_audio") else "v"
                size = sum(os.path.getsize(os.path.join(folder, f"c-{a}-{b}", n)) for a, b in chunks for n in names)
                return size, chunks[-1][0] if chunks else job["stop_seq"]

            try:
                self.sizes[jid], self.lows[jid] = await asyncio.to_thread(received)
            except OSError:
                return False
        low, d, got = self._low(job), job["segment_seconds"], self.sizes[jid]
        rate = self.rates.get((job["platform"], job["live_id"]))
        if rate is None and got and job["stop_seq"] > low:
            rate = got / ((job["stop_seq"] - low) * d)
        try:
            free = await asyncio.to_thread(self.engine.disk_free, Path(job["folder"]))
        except OSError:
            return False
        return bool(free >= 2 * (rate or 0) * (low - job["start_seq"]) * d + got + 2 * settings.min_free_bytes)

    # ---- 받기 ----
    async def _fetch(self, job: dict[str, Any]) -> None:
        eng, jid, key = self.engine, job["id"], (job["platform"], job["live_id"])
        platform, src = registry.get(job["platform"]), self.sources[key]
        ch = await self.db(self.store.get_channel, job["channel_id"], job["platform"])
        variant = job["variant"] or {}
        spec = {
            "mode": "past", "folder": work_dir(job), "start": job["start_seq"], "stop": job["stop_seq"],
            "segment_seconds": job["segment_seconds"], "chunk_seconds": CHUNK_SECONDS, "variant": variant,
            # 실시간 녹화가 실제로 받은 변형을 고르게 한다
            "want_height": variant.get("height"), "want_codec": variant.get("codec") or "",
            "codec_prefer": ch.video_codec if ch else "",
            "master_url": src.master_url, "refresh": src.refresh, "report_source": True,
            "platform_module": registry.module_name(platform), "cookies": await eng.load_credentials(platform.id),
            "allowed_hosts": list(platform.allowed_hosts(eng.cfg)), "allow_http": eng.cfg.allow_http,
            "segment_timeout": eng.t.segment_timeout,
        }
        try:
            proc = await asyncio.create_subprocess_exec(
                *lowprio.wrap(list(eng.cfg.receiver_cmd)),  # 실시간 녹화보다 낮은 우선순위
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, env=childenv.child_env(str(Path(__file__).resolve().parent.parent)))
        except OSError:
            return await self._failed(job, "spawn_error", job["tries"])
        seen: dict[str, Any] = {"tries": job["tries"], "mark": self.now(), "idle": self.idle.get(jid, 0.0), "short": False}
        out: dict[str, Any] = {}

        async def events() -> None:
            assert proc.stdout
            async for raw in proc.stdout:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                kind = ev.get("event") if isinstance(ev, dict) else None
                if kind == "source":
                    if isinstance(ev.get("master_url"), str):
                        self.sources[key] = Source(ev["master_url"], src.refresh)
                    continue
                if kind not in ("progress", "chunk", "exit"):
                    continue
                low = ev.get("low", ev.get("first"))
                if isinstance(low, int):
                    self.lows[jid] = low
                if kind == "chunk":  # 덩어리가 확정됐다. 실패 횟수와 무진행 시계를 처음으로 돌린다
                    seen.update(tries=0, mark=self.now(), idle=0.0, check=True)
                    await self.db(self.store.update_past_job, jid, tries=0, low=self.lows.get(jid))
                    continue
                if isinstance(ev.get("bytes"), int):
                    self.sizes[jid] = ev["bytes"]
                if kind == "exit":
                    out.update(ev)
                elif seen.pop("check", False):  # 덩어리마다 디스크를 다시 본다(확정 바로 뒤의 보고에 받은 크기가 온다)
                    seen["short"] = not await self._room(job)

        async def errors() -> None:
            assert proc.stderr
            async for raw in proc.stderr:
                rlog.info(raw.decode("utf-8", "replace").rstrip()[:500],
                          extra={"channel_id": job["channel_id"], "platform": job["platform"]})

        readers = [asyncio.create_task(events()), asyncio.create_task(errors())]
        waiter = asyncio.create_task(proc.wait())
        why: str | None = None
        try:
            await self.db(self.store.update_past_job, jid, status="running", reason=None, pid=proc.pid, next_try_at=None,
                          **({} if job["started_at"] else {"started_at": st.now_iso()}))
            log.info("지난 부분 받기 시작: 조각 %d부터 아래로", self._low(job) - 1,
                     extra={"event": "past_started", "channel_id": job["channel_id"], "platform": job["platform"],
                            "live_id": job["live_id"], "pid": proc.pid, "attempt": job["tries"]})
            try:
                assert proc.stdin
                proc.stdin.write(json.dumps(spec).encode())
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            while not why:
                done, _ = await asyncio.wait({waiter}, timeout=eng.t.monitor_poll)
                if done:
                    break
                now = self.now()
                if eng.stopping:
                    why = "shutdown"
                elif jid in self.asks or jid in self.halts:
                    why = self.asks.get(jid) or self.halts[jid]
                elif self.pause.get(job["platform"], 0) > now:
                    why = "yield"
                elif seen["short"]:
                    why = "disk_low"
                elif seen["idle"] + now - seen["mark"] > STALL_SECONDS:
                    why = "stalled"
        except asyncio.CancelledError:
            why = "shutdown"
        finally:
            if proc.returncode is None:
                await asyncio.shield(self._terminate(proc, waiter))
            try:
                await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 3)
            except asyncio.TimeoutError:
                for r in readers:
                    r.cancel()
        self.idle[jid] = seen["idle"] + self.now() - seen["mark"]
        low = {"low": self.lows[jid]} if jid in self.lows else {}
        if why == "shutdown" or eng.stopping:
            await self.db(self.store.update_past_job, jid, status="queued", pid=None, **low)
        elif why == "yield":
            until = max(self.pause.get(job["platform"], 0), self.now())
            await self.db(self.store.update_past_job, jid, status="waiting", reason="yield", pid=None, next_try_at=_iso(until), **low)
            log.info("실시간 녹화에 양보해 지난 부분 받기를 멈췄다",
                extra={"event": "past_yielded", "channel_id": job["channel_id"], "platform": job["platform"], "live_id": job["live_id"]})
        elif why:
            await self._finish(job, why)
        elif out.get("reason") in _FINAL:
            await self._assemble(job, out["reason"])
        else:
            if low:
                await self.db(self.store.update_past_job, jid, **low)
            await self._failed(job, str(out.get("reason") or "receiver_died"), seen["tries"])

    async def _terminate(self, proc: asyncio.subprocess.Process, waiter: asyncio.Task[int]) -> None:
        for sig, wait in ((signal.SIGTERM, self.engine.t.stop_grace), (signal.SIGKILL, 5)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            if (await asyncio.wait({waiter}, timeout=wait))[0]:
                return

    async def _failed(self, job: dict[str, Any], reason: str, tries: int) -> None:
        """막힘은 10분, 그 밖의 실패는 1분 뒤에 다시 받는다. 덩어리 하나 없이 세 번을 넘기면 받은 것으로 끝낸다."""
        tries += 1
        if tries > MAX_TRIES:
            return await self._assemble(job, reason)
        wait = THROTTLE_SECONDS if reason == "past_throttled" else RETRY_SECONDS
        await self.db(self.store.update_past_job, job["id"], status="waiting", reason=reason, tries=tries, pid=None,
                      next_try_at=_iso(self.now() + wait))
        log.warning("지난 부분 받기가 끊겨 %d초 뒤 다시 받는다: %s", wait, reason,
                    extra={"event": "past_retry", "channel_id": job["channel_id"], "platform": job["platform"],
                           "live_id": job["live_id"], "reason": reason, "attempt": tries})

    # ---- 끝내기 ----
    async def _finish(self, job: dict[str, Any], reason: str) -> None:
        await (self._discard(job) if reason == REMOVE else self._assemble(job, reason))

    def _ended(self, job: dict[str, Any], reason: str, first: int | None, size: int = 0) -> None:
        jid = job["id"]
        memos: tuple[dict[int, Any], ...] = (self.asks, self.halts, self.lows, self.sizes, self.idle, self.retry_at)
        for memo in memos:
            memo.pop(jid, None)
        self.noted.discard(jid)
        self.keys.discard((job["platform"], job["live_id"]))
        w = self.engine.workers.get((job["platform"], job["channel_id"]))
        if not (w and w.recording):
            self.sources.pop((job["platform"], job["live_id"]), None)
        seconds = 0.0 if first is None else (job["stop_seq"] - first) * job["segment_seconds"]
        status = status_of(reason)
        log.log(logging.INFO if status == "done" else logging.WARNING, "지난 부분 받기 끝 %s: %s (받은 길이 %.0f초)", status, reason,
                seconds,
                    extra={"event": "past_ended", "channel_id": job["channel_id"], "platform": job["platform"],
                           "live_id": job["live_id"], "status": status, "reason": reason, "bytes": size})

    async def _tell(self, job: dict[str, Any], reason: str, first: int | None) -> None:
        """받다가 포기하면 알림을 한 번 보낸다. 사용자가 멈춘 것은 알리지 않는다."""
        try:
            settings = await self.db(self.store.get_settings)
            ch = await self.db(self.store.get_channel, job["channel_id"], job["platform"])
            d = job["segment_seconds"]
            got, total = (0 if first is None else job["stop_seq"] - first) * d, (job["stop_seq"] - job["start_seq"]) * d
            # 같은 채널의 실시간 녹화 알림과 서로 중복으로 걸러지지 않게 키를 따로 쓴다
            self.engine.notifier.notify(settings, "abnormal_end", f"{job['channel_id']}:past", ch.name if ch else job["channel_id"],
                                        f"{shortfall(reason)} ({got / 3600:.1f}/{total / 3600:.1f}시간). 실시간 녹화와는 상관없습니다",
                                        "" if first is None else Path(job["final_path"]).name)
        except Exception:  # noqa: BLE001
            log.exception("지난 부분 받기 알림 중 예외", extra={"event": "past_exception"})

    async def _discard(self, job: dict[str, Any]) -> None:
        def clear() -> bool:
            # 조회 뒤 등록이 끝났으면 원본은 이미 세션의 것이다. 삭제 도중 꺼져도 까닭이 남는다.
            if not self.store.update_past_job(job["id"], status="assembling", reason=REMOVE, pid=None):
                return False
            shutil.rmtree(work_dir(job), ignore_errors=True)
            shutil.rmtree(work_dir(job, "gone"), ignore_errors=True)
            _unlink(job["part_path"], audio_part(job["part_path"]))  # 옮기다 만 것. 등록 전이라 이 일의 것이다
            self.store.finish_past_job(job["id"], "stopped", REMOVE)
            return True

        if await asyncio.to_thread(clear):
            self._ended(job, REMOVE, None)
        else:
            self.asks.pop(job["id"], None)

    async def _assemble(self, job: dict[str, Any], reason: str) -> None:
        """이어진 덩어리를 붙여 세션으로 등록한다. 서버 종료에 끊길 수 있고, 끊기면 다음 기동에 덩어리에서 다시 한다."""
        jid = job["id"]
        if not await self.db(self.store.update_past_job, jid, status="assembling", reason=reason, pid=None, next_try_at=None):
            return  # 이미 끝난 일이다
        job = await self.db(self.store.past_job, jid) or job
        first = sid = None
        size = 0
        try:
            made = await asyncio.get_running_loop().run_in_executor(self._pool, self._join, job)
            if reason == "past_done" and (made is None or made[0] > job["start_seq"]):
                reason = "chunk_broken"
            if made is None:
                await self.db(self.store.finish_past_job, jid, status_of(reason), reason)  # 받은 것이 없다
            else:
                first = made[0]
                await asyncio.to_thread(self._place, job, made[1])
                sid, size = await asyncio.to_thread(self._register, job, reason, first)
        except _Halt:
            if self.asks.get(jid) == REMOVE:
                await self._discard(job)
            return
        except OSError as e:
            # 덩어리는 그대로 둔다. 디스크가 차면 여기로 온다. 조금 뒤 다시 붙인다
            if jid not in self.noted:
                self.noted.add(jid)
                log.error("지난 부분을 붙이지 못했다: %s", e.strerror or type(e).__name__,
                    extra={"event": "past_retry", "channel_id": job["channel_id"], "platform": job["platform"],
                           "live_id": job["live_id"], "reason": "join_failed"})
            await self.db(self.store.update_past_job, jid, next_try_at=_iso(self.now() + RETRY_SECONDS))
            return
        if sid is not None and not self.engine.stopping:
            self.engine.schedule_finalize(sid)
        self._ended(job, reason, first, size)
        await asyncio.to_thread(_drop, job)  # 등록한 뒤에만 지운다
        if status_of(reason) == "gave_up":
            await self._tell(job, reason, first)

    def _join(self, job: dict[str, Any]) -> tuple[int, bool] | None:
        """받는 폴더 안에서 번호순으로 바이트 그대로 붙인다. 돌려주는 값은 (첫 조각 번호, 소리를 따로 받았는가)."""
        folder = work_dir(job)
        try:
            found = confirmed(folder, job["stop_seq"])  # 위에서 아래로
        except FileNotFoundError:
            return None
        names = "va" if (job["variant"] or {}).get("separate_audio") else "v"
        chunks: list[tuple[int, int]] = []
        for first, last in found:
            if not _whole(folder, first, last, names):
                break  # 그 아래는 이어지지 않는다
            chunks.insert(0, (first, last))
        if not chunks:
            return None
        # 앞 시도에서 옮기거나 붙이다 남긴 복사본을 먼저 치운다. 확정 덩어리는 등록까지 보존한다.
        part = Path(job["part_path"])
        for old in (part, audio_part(part), Path(folder) / "out.v", Path(folder) / "out.a"):
            old.unlink(missing_ok=True)
        needed = sum(os.path.getsize(os.path.join(folder, f"c-{a}-{b}", n)) for a, b in chunks for n in names)
        if self.engine.disk_free(part.parent) < needed + self.store.get_settings().min_free_bytes:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        for name in names:
            parts = [os.path.join(folder, f"c-{a}-{b}", name) for a, b in chunks]
            size = 0
            with open(os.path.join(folder, _OUT + name), "wb") as out:
                for path in parts:
                    with open(path, "rb") as src:
                        while block := src.read(1 << 20):
                            if self.engine.stopping or self.asks.get(job["id"]) == REMOVE:
                                raise _Halt
                            out.write(block)
                            size += len(block)
                out.flush()
                os.fsync(out.fileno())
            if size != sum(os.path.getsize(p) for p in parts):
                raise OSError("붙인 크기가 덩어리의 합과 다릅니다")
        return chunks[0][0], len(names) == 2

    @staticmethod
    def _place(job: dict[str, Any], audio: bool) -> None:
        """붙인 파일을 채널 폴더의 원본 이름으로 옮긴다(같은 파일시스템)."""
        folder, part = work_dir(job), job["part_path"]
        os.rename(os.path.join(folder, _OUT + "v"), part)
        if audio:
            os.rename(os.path.join(folder, _OUT + "a"), audio_part(part))
        _sync_dir(os.path.dirname(part))

    def _register(self, job: dict[str, Any], reason: str, first: int) -> tuple[int | None, int]:
        """끝난 세션 줄을 넣고 일을 끝난 상태로 바꾼다(한 트랜잭션). 시작·끝 시각은 실제로 받기 시작한 때와 붙인 때다."""
        part, stop, now = job["part_path"], job["stop_seq"], st.now_iso()
        try:
            begin = (datetime.fromisoformat(job["stop_time"]) - timedelta(seconds=(stop - first) * job["segment_seconds"])).isoformat()
        except (TypeError, ValueError):
            begin = None
        size = _size(part) + _size(audio_part(part))
        sid = self.store.finish_past_job(job["id"], status_of(reason), reason, session=dict(
            title=job["title"], quality_label=job["quality_label"], video_codec=job["video_codec"],
            started_at=job["started_at"] or now, ended_at=now, end_reason=st.END_BROADCAST, end_detail=reason,
            part_path=part, final_path=job["final_path"], bytes=size,
            first_media_time=begin, last_media_time=job["stop_time"], first_seq=first, last_seq=stop - 1, clean_exit=1,
            finalize_status="pending",
            note=None if reason == "past_done" else shortfall(reason)))
        return sid, size
