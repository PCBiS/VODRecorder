"""실시간 녹화가 받기 전의 조각을 뒤에서부터 덩어리로 받는다. 수신기와 같은 명령으로 뜬다(작업의 `mode`가 `past`).

- 번호 [start, stop)을 stop 쪽부터 `chunk_seconds`만큼씩 받는다. 덩어리 안은 번호순으로 영상·소리를 번갈아 받는다.
- 다 받은 덩어리는 `folder`의 `c-<첫>-<끝>` 폴더다(`v`, 소리를 따로 두는 방송은 `a`, `info.json`). 받는 동안은 `part`이고
  이름을 한 번 바꿔 확정한다. 다시 뜨면 `part`를 지우고 stop에 이어진 덩어리의 아래부터 잇는다.
- 빠진 조각은 건너뛰지 않는다. 소리 원본에는 시각이 없어 하나가 빠지면 그 뒤가 모두 앞당겨진다. 없는 조각(404·410)을 만나면
  그 위쪽만 확정하고 끝낸다. 429·5xx·시간 초과·잘못된 본문은 없는 조각으로 읽지 않는다.
- 주소 갱신은 한 번뿐이다. 받을 범위·재시도·양보·디스크 여유는 코어가 정한다.

끝난 까닭(exit의 `reason`): past_done·past_gone·past_variant·signal은 0, past_throttled·past_auth·past_net은 4, write_error는 6.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import time
from typing import Any

import httpx

from ..platforms.base import ApiError, stream_allowed
from .past import GiveUp, Plan, Refresh
from .receiver import (EXIT_BAD_JOB, EXIT_OK, EXIT_PLAYLIST, EXIT_UNSUPPORTED, EXIT_WRITE, MAX_SEGMENT, PlaylistHTTPError,
                       Receiver, Segment, Unsupported, parse_media)

PART = "part"  # 받는 중인 덩어리
SECTIONS = 33  # 구간 값을 이만큼까지 내려가며 찾는다(Plan.ranges와 같다)
_CHUNK = re.compile(r"c-(\d+)-(\d+)")
_FAILED = ("past_throttled", "past_auth", "past_net")


class End(Exception):
    """끝난 까닭."""


class Interrupted(BaseException):
    """신호를 받고도 멈춘 연결에서 돌아오지 못했다."""


def confirmed(folder: str, stop: int) -> list[tuple[int, int]]:
    """확정된 덩어리의 (첫, 끝) 번호. stop 바로 아래부터 이어진 것만, 위에서 아래로."""
    ends = {int(m[2]): int(m[1]) for m in map(_CHUNK.fullmatch, os.listdir(folder)) if m and int(m[1]) <= int(m[2])}
    found = []
    while stop - 1 in ends:
        found.append((ends[stop - 1], stop - 1))
        stop = ends[stop - 1]
    return found


def _sync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class PastJob(Receiver):
    def __init__(self, job: dict[str, Any]):
        super().__init__({"past_max_probes": 8000, "past_probe_seconds": 600, **job, "output": str(job["folder"])})
        self.folder = str(job["folder"])
        self.part = os.path.join(self.folder, PART)
        self.bottom, self.top = int(job["start"]), int(job["stop"])
        seconds = float(job["segment_seconds"])
        if not 0 <= self.bottom <= self.top or seconds <= 0:
            raise ValueError("받을 범위가 잘못됐습니다")
        self.per = max(1, round(float(job.get("chunk_seconds", 600)) / seconds))  # 덩어리 하나의 조각 수
        self.want = job.get("variant") or {}
        self.got: dict[str, Any] = {}
        self.low = self.top  # 확정된 아래 끝
        self.kept = 0  # 확정된 바이트
        self.sizes = [0, 0]  # 받는 중인 덩어리의 영상·소리 바이트
        self.count = 0
        self.files: list[io.BufferedWriter] = []
        self.heads: list[Segment] = []
        self.plan: Plan
        self.spans: list[tuple[int, int]] = []  # (그 구간에 있다고 확인한 가장 낮은 번호, 구간 값). 위에서 아래로
        self.renewed = False
        self.closing = False

    def on_signal(self, *_: Any) -> None:
        """받던 덩어리는 버리므로 멈춘 연결을 기다리지 않는다. 1.5초 안에 스스로 끝나지 못하면 그 자리에서 끊는다."""
        if not self.stop.is_set() and not self.closing and hasattr(signal, "setitimer"):
            signal.signal(signal.SIGALRM, self._abort)
            signal.setitimer(signal.ITIMER_REAL, 1.5)
        self.stop.set()

    def _abort(self, *_: Any) -> None:
        if not self.closing:
            raise Interrupted

    def _snapshot(self) -> dict[str, Any]:
        return {"low": self.low, "bytes": self.kept + sum(self.sizes), "segments": self.count}

    def _exit(self, code: int, reason: str, **extra: Any) -> int:
        self.emit("exit", code=code, reason=reason, **self._snapshot())
        self.log(f"지난 부분 받기 종료: code={code} reason={reason} low={self.low} segments={self.count}")
        return code

    def run(self) -> int:
        code, reason = EXIT_OK, "past_done"
        try:
            try:
                if stream_allowed(self.master_url, self.allowed_hosts, self.allow_http):
                    self._work()
                else:
                    self.log("허용하지 않는 호스트의 재생 주소")
                    code, reason = EXIT_BAD_JOB, "bad_host"
            finally:
                self.closing = True  # 여기부터는 끊지 않는다
        except End as e:
            reason = e.args[0]
            code = EXIT_PLAYLIST if reason in _FAILED else EXIT_OK
        except Interrupted:
            reason = "signal"
        except Unsupported as e:
            self.log(f"지원하지 않는 스트림: {e}")
            code, reason = EXIT_UNSUPPORTED, "unsupported"
        except OSError as e:
            self.log(f"파일 쓰기 실패: {e.strerror or type(e).__name__}")
            code, reason = EXIT_WRITE, "write_error"
        finally:
            self._close()
            self.client.close()
        shutil.rmtree(self.part, ignore_errors=True)
        self.sizes = [0, 0]
        try:
            self._rescan()
        except OSError:
            pass
        return self._exit(code, reason)

    def _close(self) -> None:
        for f in self.files:
            try:
                f.close()
            except OSError:
                pass
        self.files = []

    def _work(self) -> None:
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        self._rescan()
        try:
            if self.low > self.bottom:
                self._open(self.master_url)
        except Refresh:
            self._renew()
        except httpx.HTTPError as e:  # 받았지만 읽을 수 없는 목록(BadPlaylist)
            self.log(f"재생목록을 읽을 수 없습니다: {type(e).__name__}")
            raise End("past_net") from None
        while self.low > self.bottom:
            try:
                self._chunk()
            except Refresh:
                self._renew()

    def _rescan(self) -> None:
        chunks = confirmed(self.folder, self.top)
        self.low = chunks[-1][0] if chunks else self.top
        paths = [os.path.join(self.folder, f"c-{a}-{b}", name) for a, b in chunks for name in "va"]
        self.kept = sum(os.path.getsize(p) for p in paths if os.path.exists(p))

    # ---- 주소 ----
    def _get_list(self, url: str) -> tuple[str, str]:
        for _ in range(3):
            if self.stop.is_set():
                raise End("signal")
            try:
                return super()._get_list(url)
            except PlaylistHTTPError as e:
                if e.status == 429:
                    raise End("past_throttled") from None
                if e.status < 500:
                    raise Refresh from None
            except httpx.HTTPError as e:
                self.log(f"재생목록 요청 오류: {type(e).__name__}")
        raise End("past_net")

    def _open(self, url: str) -> None:
        """목록은 주소 틀을 얻으려고만 읽는다. 실시간 녹화와 같은 변형이 아니면 받지 않는다."""
        self._open_master(url)
        v, before = self.variant, self.got
        self.got = {"separate_audio": bool(self.audio_url)}
        if v:
            self.got.update(codec=v.codec, codecs=v.codecs, width=v.width, height=v.height, frame_rate=v.frame_rate)
        if (before and before != self.got) or any(
                self.want.get(k) not in (None, "", x) for k, x in self.got.items() if x not in (None, "")):
            raise End("past_variant")
        lists = [self._playlist(self.video).segments]
        if self.audio_url:
            lists.append(parse_media(*self._get_list(self.audio_url)).segments)
        if not all(lists):
            raise End("past_net")
        head = next((s for s in lists[0] if s.seq >= self.top - 1), lists[0][-1])
        self.heads = [head] + [next((s for s in other if s.seq == head.seq), other[0]) for other in lists[1:]]
        if any(h.map_uri for h in self.heads):
            raise End("past_variant")
        if head.seq < self.top - 1:  # 묵은 목록. 더 뒤의 구간 값은 알 수 없다
            raise End("past_net")
        self.plan = Plan(self, self.heads)
        self.spans = [(head.seq, 0)]

    def _renew(self) -> None:
        """새 목록에서 틀과 구간을 다시 얻는다. 받던 덩어리는 처음부터 다시 받는다."""
        if self.renewed or not self.refresh_spec or self.stop.is_set():
            raise End("signal" if self.stop.is_set() else "past_auth")
        self.renewed = True
        try:
            url = self.platform.refresh_stream(self.client, self.refresh_spec, self.cookies)
            self._open(url)
        except (Refresh, ApiError) as e:  # 방송이 바뀌었다는 답도 여기다
            self.log(f"주소를 갱신해도 받을 수 없습니다: {type(e).__name__}")
            raise End("past_auth") from None
        except httpx.HTTPError:
            raise End("past_net") from None
        if self.job.get("report_source"):
            self.emit("source", master_url=url)
        self.log("재생 주소를 갱신했습니다")

    # ---- 구간 ----
    def _why(self, status: int) -> End:
        if self.stop.is_set():
            return End("signal")
        if status == 429:
            return End("past_throttled")
        if not status and self.plan.left <= 0:
            self.log("탐색 상한에 닿아 더 찾지 않습니다")
            return End("past_gone")
        return End("past_net")

    def _exists(self, n: int, back: int, head: Segment | None = None) -> bool:
        for _ in range(4):
            try:
                return self.plan.probe(head or self.heads[0], n, back)
            except GiveUp as e:
                status = e.args[0] if e.args else 0
                if status in (401, 403):
                    raise Refresh from None
                if status < 500:
                    raise self._why(status) from None
            except httpx.HTTPError:
                pass
        raise End("past_net")

    def _seek(self, n: int, back: int, head: Segment | None = None) -> int | None:
        """n번이 든 구간 값. 없다는 답이 잠깐일 수 있어 두 번 훑는다."""
        head = head or self.heads[0]
        for _ in range(2):
            for b in range(back, back + SECTIONS):
                try:
                    self.plan.uri(head, n, b)
                except GiveUp:
                    break  # 구간 값이 바닥났다
                if self._exists(n, b, head):
                    return b
        return None

    def _cover(self, lo: int) -> int:
        """lo까지 내려가며 구간을 찾아 둔다. 돌려준 번호 아래로는 조각이 없다(lo면 다 있다)."""
        self.plan.deadline = time.monotonic() + float(self.job["past_probe_seconds"])
        while True:
            end, back = self.spans[-1]
            if end <= lo:
                return lo
            a, b = lo, end
            if self._exists(a, back):
                b = a
            while b - a > 1:
                mid = (a + b) // 2
                if self._exists(mid, back):
                    b = mid
                else:
                    a = mid
            self.spans[-1] = (b, back)
            if b == lo:
                return lo
            found = self._seek(b - 1, back)
            if found is None:
                return b
            self.spans.append((b - 1, found))

    # ---- 덩어리 ----
    def _get(self, head: Segment, n: int, back: int, video: bool) -> bytes | None:
        try:
            return self.plan.download(head, n, back, video, MAX_SEGMENT, strict=True)
        except GiveUp as e:
            raise self._why(e.args[0] if e.args else 0) from None

    def _fetch(self, n: int) -> list[bytes] | None:
        """n번의 영상·소리. 다시 받고 구간을 다시 찾아도 한쪽이 없으면 None."""
        back = next(b for end, b in self.spans if end <= n)
        bodies = []
        for i, head in enumerate(self.heads):
            body = self._get(head, n, back, not i)
            if body is None:
                self.plan.deadline = time.monotonic() + float(self.job["past_probe_seconds"])
                found = self._seek(n, self.spans[0][1], head)
                if found is None:
                    return None
                back = found
                body = self._get(head, n, back, not i)
                if body is None:
                    return None
            bodies.append(body)
        return bodies

    def _chunk(self) -> None:
        hi = self.low
        lo = max(self.bottom, hi - self.per)
        if self.spans[-1][0] > hi:
            # 목록이 받을 자리보다 위에 있다(다시 떴거나 방송이 흘렀다). 그 사이는 훑지 않고 받을 자리의 구간 값부터 찾는다.
            self.plan.deadline = time.monotonic() + float(self.job["past_probe_seconds"])
            found = self._seek(hi - 1, self.spans[-1][1])
            if found is not None:
                self.spans = [(hi - 1, found)]
        start = self._cover(lo)
        gone = start > lo
        while len(self.spans) > 1 and self.spans[0][0] >= hi:
            del self.spans[0]  # 이 덩어리보다 위의 구간은 더 쓰지 않는다
        self._close()
        shutil.rmtree(self.part, ignore_errors=True)  # 확정하지 못한 것(앞선 실행이 남긴 것 포함)은 다시 받는다
        os.mkdir(self.part, 0o700)
        self.files = [open(os.path.join(self.part, name), "ab") for name in "va"[:len(self.heads)]]
        self.sizes = [0, 0]
        for n in range(start, hi):
            if self.stop.is_set():
                raise End("signal")
            bodies = self._fetch(n)
            if bodies is None:
                # 구멍 아래는 쓸 수 없다. 버리고 구멍 다음부터 다시 쓴다.
                self.log(f"조각 {n}이 없습니다. 그 위쪽만 남깁니다")
                gone, start = True, n + 1
                for f in self.files:
                    f.truncate(0)
                self.sizes = [0, 0]
                continue
            for i, body in enumerate(bodies):
                self.files[i].write(body)
                self.sizes[i] += len(body)
            self.count += 1
            self._progress()
        if start < hi:
            self._commit(start, hi - 1)
        if gone:
            raise End("past_gone")

    def _commit(self, first: int, last: int) -> None:
        """파일과 폴더를 디스크에 내린 뒤 이름을 한 번 바꾼다. 그 전에 죽으면 `part`로 남아 다음에 지워진다."""
        for f in self.files:
            f.flush()
            os.fsync(f.fileno())
        self._close()
        info = {"first": first, "last": last, "bytes": dict(zip("va"[:len(self.heads)], self.sizes)), "variant": self.got}
        with open(os.path.join(self.part, "info.json"), "w", encoding="utf-8") as out:
            json.dump(info, out)
            out.flush()
            os.fsync(out.fileno())
        _sync_dir(self.part)
        os.rename(self.part, os.path.join(self.folder, f"c-{first}-{last}"))
        _sync_dir(self.folder)
        size = sum(self.sizes)
        self.sizes = [0, 0]
        self._rescan()
        self.emit("chunk", first=first, last=last, bytes=size)
        self._progress(force=True)
