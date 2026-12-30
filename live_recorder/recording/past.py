"""목록에서 빠진 구간을 먼저 찾고, 찾은 조각만 순서대로 받는다."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from statistics import median
import time
from typing import TYPE_CHECKING

import httpx

from ..core import httpread

if TYPE_CHECKING:
    from .receiver import MediaPlaylist, Receiver, Segment, Track


REREAD_SECONDS = 30  # 이보다 길게 메웠을 때만 목록을 다시 읽는다


class GiveUp(Exception):
    """지금 목록에서 이어 받는다. 인자가 있으면 그만두게 한 HTTP 상태다."""


class Renewed(Exception):
    """정기 갱신으로 주소가 바뀌었다."""


class Refresh(Exception):
    """새 주소의 목록으로 남은 구간을 다시 찾는다."""


class Plan:
    def __init__(self, r: Receiver, heads: list[Segment]):
        self.r = r
        self.heads = heads
        self.deadline = time.monotonic() + float(r.job.get("past_probe_seconds", 20))
        self.left = int(r.job.get("past_max_probes", 160))
        self.headers = dict(r.platform.request_headers("stream", None), **httpread.MEDIA_ENCODINGS)

    def uri(self, head: Segment, seq: int, back: int) -> str:
        url = self.r.platform.past_segment(head.uri, head.seq, seq, back)
        if not url:
            raise GiveUp
        return self.r._segment_url(url)

    def probe(self, head: Segment, seq: int, back: int) -> bool:
        # 본문은 받지 않는다. 없는 조각이라는 응답만 경계를 옮기는 근거로 쓴다.
        left = self.deadline - time.monotonic()
        if self.r.stop.is_set() or self.left <= 0 or left <= 0:
            raise GiveUp
        self.left -= 1
        url = self.uri(head, seq, back)
        with self.r.client.stream("GET", url, headers=self.headers, timeout=min(left, self.r.segment_timeout)) as resp:
            if time.monotonic() > self.deadline:
                raise GiveUp
            if resp.status_code in (200, 404, 410):
                return resp.status_code == 200
            self.r.log(f"지난 조각 탐색 중단: HTTP {resp.status_code}")
            raise GiveUp(resp.status_code)

    def ranges(self, start: int) -> list[tuple[range, int]]:
        head = self.heads[0]
        end, back = head.seq, 0
        found = []
        sections = int(self.r.job.get("past_max_sections", 8))
        for i in range(sections):
            # end는 현재 구간의 첫 조각이거나, 바로 앞 번호가 이 구간임을 확인한 경계다.
            lo, hi = start, end
            if self.probe(head, lo, back):
                hi = lo
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if self.probe(head, mid, back):
                    hi = mid
                else:
                    lo = mid
            if hi < end:
                if len(self.heads) > 1 and not self.probe(self.heads[1], hi, back):
                    break
                found.append((range(hi, end), back))
            if hi == start or i + 1 == sections:
                break
            end = hi
            for prev in range(back + 1, back + 33):
                if not self.r.platform.past_segment(head.uri, head.seq, end - 1, prev):
                    return found[::-1]
                if self.probe(head, end - 1, prev):
                    back = prev
                    break
            else:
                break
        return found[::-1]

    def download(self, head: Segment, seq: int, back: int, video: bool, limit: int,
                 *, drain_until: float | None = None, strict: bool = False) -> bytes | None:
        """strict면 TS·AAC가 아닌 200을 없는 조각으로 읽지 않고 다시 받는다."""
        url = self.uri(head, seq, back)
        gone = 0
        for attempt in range(4):
            timeout = min(self.r.segment_timeout, 8)
            if self.r.stop.is_set():
                if attempt or drain_until is None:
                    raise GiveUp
                timeout = min(timeout, drain_until - time.monotonic())
                if timeout <= 0:
                    raise GiveUp
            try:
                with self.r.client.stream("GET", url, headers=self.headers, timeout=timeout) as resp:
                    status = resp.status_code
                    if status in (401, 403):
                        raise Refresh
                    if status == 200:
                        chunks = []
                        for chunk in httpread.iter_body(resp, limit):
                            if self.r.stop.is_set() and (drain_until is None or time.monotonic() >= drain_until):
                                raise GiveUp
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if data and (not video or (data[0] == 0x47 and len(data) % 188 == 0)) and (
                                video or not strict or data[:3] == b"ID3" or data[:2] >= b"\xff\xf0"):
                            return data
                        if strict:
                            continue
                    elif status >= 500:
                        continue
                    elif status not in (404, 410):
                        self.r.log(f"지난 조각 받기 중단: HTTP {status}")
                        raise GiveUp(status)
                    gone += 1
                    if gone == 2:
                        return None
            except httpx.HTTPError:
                pass
        raise GiveUp


class PastFill:
    def __init__(self, r: Receiver, limit: int):
        self.r = r
        self.limit = limit
        self.enabled = True
        self.refresh_tried = False
        self.catching_up = False
        self.resume = r.job.get("last_seq")
        self.start = r.job.get("past_start_seq")  # 처음부터 받는 시험에서만 쓴다

    @staticmethod
    def plausible(tail: Segment, seq: int, when: datetime, duration: float) -> bool:
        if not tail.pdt or tail.seq < seq or bool(tail.pdt.tzinfo) != bool(when.tzinfo):
            return False
        elapsed = (tail.pdt - when).total_seconds() + tail.duration
        return (tail.seq - seq) * duration <= elapsed + 2 * duration + 5

    def anchor(self, segs: list[Segment], duration: float) -> None:
        r = self.r
        seq, when = self.resume, r.start_after
        self.resume = None
        if self.start is not None:
            seq = self.start - 1
            self.start = None
            if segs[0].pdt:
                when = segs[0].pdt - timedelta(seconds=(segs[0].seq - seq - 1) * duration)
        if seq is None or not when or not self.plausible(segs[-1], seq, when, duration):
            return
        for track in r.tracks():
            track.anchored = True
            track.last_seq = seq
            track.first_seq = seq + 1
            track.first_pdt_planned = when

    def before(self, track: Track, playlist: MediaPlaylist) -> bool:
        """참이면 새 목록으로 다시 시작한다. 거짓이면 지금 목록을 그대로 처리한다."""
        r, segs = self.r, playlist.segments
        if not self.enabled or not segs or track.done:
            return False
        head = segs[0]
        if track.last_seq is not None and track.last_seq + 1 >= head.seq:
            if track is r.video:
                self.catching_up = False
            return False
        if track.last_seq is None and (track is not r.video or (self.resume is None and self.start is None)):
            return False
        duration = median(s.duration for s in segs)
        if duration <= 0:
            return False
        if track.last_seq is None:
            self.anchor(segs, duration)
        if track.last_seq is None or head.seq <= track.last_seq + 1:
            return False
        start = track.last_seq + 1
        when = track.last_end or track.first_pdt_planned
        if not when:
            return False
        # 상한이나 빠진 조각을 건너뛴 뒤 주소가 바뀌어도 시각의 기준은 마지막으로 쓴 조각이다.
        origin = track.written_seq + 1 if track.written_seq is not None else track.first_seq
        if origin is not None:
            when += timedelta(seconds=(start - origin) * duration)
        if not self.plausible(segs[-1], start - 1, when, duration):
            r._resume_by_time(track, segs, when)
            return False
        tracks, heads = [track], [head]
        audio = r.audio
        if track is r.video and audio and not audio.done and audio.last_seq is not None and audio.last_seq < head.seq - 1:
            other = r._playlist(audio).segments
            if not other:
                return False
            tracks.append(audio)
            heads.append(next((s for s in other if s.seq == head.seq), other[0]))
            # 두 목록의 끝이 달랐다면 뒤진 쪽만 먼저 따라잡는다.
            if audio.last_seq + 1 < start:
                when -= timedelta(seconds=(start - audio.last_seq - 1) * duration)
                start = audio.last_seq + 1
        first = start if self.catching_up else max(start, head.seq - int(r.job["past_fill_seconds"] / duration))
        self.catching_up = True
        return self.fill(tracks, heads, start, first, when, duration)

    def fill(self, tracks: list[Track], heads: list[Segment], start: int, first: int,
             when: datetime, duration: float) -> bool:
        r, track, head = self.r, tracks[0], heads[0]
        missing = 0
        retry = done = False
        try:
            if first >= head.seq or any(h.map_uri for h in heads):
                raise GiveUp
            plan = Plan(r, heads)
            ranges = plan.ranges(first)
            if not ranges:
                raise GiveUp
            first = ranges[0][0].start
            missing = first - start
            for t in tracks:
                t.last_seq = max(t.last_seq, first - 1)
            consecutive = 0
            for numbers, back in ranges:
                for n, bodies in self.batches(plan, tracks, numbers, back, duration):
                    pdt = when + timedelta(seconds=(n - start) * duration)
                    for t in tracks:
                        t.last_seq = max(t.last_seq, n)
                    if None in bodies:
                        missing += 1
                        consecutive += 1
                        if consecutive >= 3:
                            raise GiveUp
                        continue
                    consecutive = 0
                    for t, h, body in zip(tracks, heads, bodies):
                        if body:
                            r._store_segment(t, replace(h, seq=n, pdt=pdt, duration=duration), body)
            done = True
            # 짧게 메운 뒤에도 다시 읽으면 그사이 목록이 한 칸 움직여 목록 맨 앞을 벗어나지 못한다. 손에 든 목록을 이어 받는다.
            retry = (head.seq - first) * duration > REREAD_SECONDS
        except Renewed:
            retry = True
        except Refresh:
            if not r.stop.is_set() and not self.refresh_tried:
                self.refresh_tried = True
                retry = r._refresh("past_auth", once=True)
        except (GiveUp, httpx.HTTPError):
            pass
        if not retry and not done and not r.stop.is_set():
            self.enabled = False
            missing += head.seq - min(t.last_seq for t in tracks) - 1
            for t in tracks:
                t.last_seq = max(t.last_seq, head.seq - 1)
                t.last_new = time.monotonic()
        if missing:
            r.gaps += missing
            r._gap(track, missing=missing)
        return retry

    def batches(self, plan: Plan, tracks: list[Track], numbers: range, back: int, duration: float):
        """영상은 최대 10초분만 들고, 짝이 되는 음성을 받을 때마다 함께 쓴다."""
        r = self.r
        step = max(1, int(10 / duration)) if len(tracks) > 1 else 1
        first = numbers.start
        while first < numbers.stop:
            if r.stop.is_set():
                raise GiveUp
            if r.refresh_spec and time.monotonic() - r.url_time > r.refresh_after:
                if r._refresh("scheduled"):
                    raise Renewed
                if r.changed or r.codec_next:
                    raise GiveUp
                r.url_time = time.monotonic()
            batch = []
            size = 0
            error = None
            for n in range(first, min(numbers.stop, first + step)):
                try:
                    body = b""  # 다른 쪽보다 먼저 쓴 조각
                    if tracks[0].last_seq < n:
                        body = plan.download(plan.heads[0], n, back, tracks[0] is r.video, self.limit)
                except (GiveUp, Refresh) as e:
                    error = e
                    break
                batch.append((n, body))
                size += len(body or b"")
                if body is None or size >= self.limit:
                    break
            deadline = time.monotonic() + 3
            for n, body in batch:
                bodies = [body]
                if len(tracks) > 1 and body is not None and tracks[1].last_seq < n:
                    bodies.append(plan.download(plan.heads[1], n, back, False, self.limit, drain_until=deadline))
                yield n, bodies
            if error:
                raise error
            first += len(batch)
