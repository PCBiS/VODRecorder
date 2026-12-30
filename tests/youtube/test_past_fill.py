"""지난 조각의 번호와 구간을 모두 확인하는 로컬 방송."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from live_recorder.platforms.youtube import platform as yt
from live_recorder.recording import merge, receiver


def stamp(n):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=5 * n)).isoformat()


def packet(track, n):
    return (b'ID3' if track == 'a' else b'G').ljust(184, b'.') + n.to_bytes(4, 'big')


class Stream:
    head = 30
    size = 6
    split = True
    ended = True
    sections = ((0, 1),)
    short = None
    skew = 0
    error = None
    hook = None

    def __init__(self):
        self.requests = []
        self.lists = Counter()
        self.events = []

    def section(self, n):
        return max(s for start, s in self.sections if start <= n)

    def playlist(self, track, version):
        self.lists[track] += 1
        if self.hook:
            self.hook(track)
        lines = ['#EXTM3U', '#EXT-X-TARGETDURATION:5', f'#EXT-X-MEDIA-SEQUENCE:{self.head}']
        for n in range(self.head, self.head + self.size):
            if n == self.head or self.section(n) != self.section(n - 1):
                if n != self.head:
                    lines.append('#EXT-X-DISCONTINUITY')
                lines.append('#EXT-X-PROGRAM-DATE-TIME:' + stamp(n + self.skew))
            field = 'goap' if track == 'a' else 'govp'
            uri = f'/{version}/{track}/sq/{n}/{field}/lmt%3D{self.section(n)}'
            if not self.split:
                uri += f'/goap/lmt%3D{self.section(n)}'
            lines.extend([f'#EXTINF:{1 if n == self.short else 5},', uri])
        if self.ended:
            lines.append('#EXT-X-ENDLIST')
        return '\n'.join(lines).encode()

    def get(self, path):
        version, track, *rest = path.strip('/').split('/')
        if track == 'master':
            audio = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g",URI="a"\n' if self.split else ''
            return 200, f'#EXTM3U\n{audio}#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="g"\nv\n'.encode()
        if not rest:
            return 200, self.playlist(track, version)
        n = int(rest[1])
        sections = [int(x) for x in re.findall(r'lmt%3D(\d+)', path)]
        self.requests.append((track, n, sections[0], version))
        if sections != [self.section(n)] * (1 if self.split else 2):
            return 404, b''
        if self.error:
            reply = self.error(track, n, version)
            if reply is not None:
                return reply
        return 200, packet(track, n)

    def record(self, **opts):
        job = dict(output=str(self.folder / 'v'), audio_output=str(self.folder / 'a'),
                   master_url=self.base + '/old/master', platform_module=yt.__name__,
                   allowed_hosts=['127.0.0.1'], allow_http=True, last_seq=9, start_after=stamp(10),
                   past_fill_seconds=3600, refresh={'fake': True}, reload_interval=0, segment_attempts=2)
        job.update(opts)
        self.r = receiver.Receiver(job)
        self.r.emit = lambda event, **data: self.events.append((event, data))
        assert self.r.run() == 0
        return self.events[-1][1]

    def check(self, start, end, *, gaps=()):
        for track in ('va' if self.split else 'v'):
            assert (self.folder / track).read_bytes() == b''.join(
                packet(track, n) for n in range(start, end) if n not in gaps)

    def missing(self):
        return [d['missing'] for event, d in self.events if event == 'gap']


@pytest.fixture
def live(tmp_path, monkeypatch):
    stream = Stream()
    stream.folder = tmp_path

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            status, body = stream.get(self.path)
            try:
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        stream.base = f'http://127.0.0.1:{server.server_port}'
        stream.refresh = Mock(return_value=stream.base + '/new/master')
        monkeypatch.setattr(yt.PLATFORM, 'refresh_stream', stream.refresh)
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield stream
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize('split,size', [(True, 6), (False, 7)])
def test_seam(live, split, size):
    live.split, live.size = split, size
    live.skew = -0.04  # 뒤에서 거꾸로 셈하면 첫 키프레임이 잘린다
    end = live.record()
    live.check(10, 30 + size)
    assert end['first_media_time'] == stamp(10)
    assert end['last_media_time'] == stamp(30 + size + live.skew)
    assert end['last_seq'] == 29 + size and end['reason'] == 'endlist'
    prev = SimpleNamespace(session=dict(clean_exit=1, last_media_time=stamp(10)))
    assert merge.compute_overlap_trim('', prev, SimpleNamespace(session=end)) == merge.FragmentTrim()
    assert not live.missing()


@pytest.mark.parametrize('sections', [((0, 1), (17, 2)), ((0, 1), (17, 21)),
                                     ((0, 1), (14, 3), (17, 4), (30, 5))])
def test_boundaries(live, sections):
    live.sections, live.short, live.skew = sections, 30, 720
    assert live.record()['first_media_time'] == stamp(10)
    live.check(10, 36)
    assert not live.missing()


@pytest.mark.parametrize('earliest,limit,start', [(19, 3600, 19), (0, 24, 26), (28, 25, 28)])
def test_prefix(live, earliest, limit, start):
    live.error = lambda t, n, v: (404, b'') if n < earliest else None
    assert live.record(past_fill_seconds=limit)['first_media_time'] == stamp(start)
    live.check(start, 36)
    assert live.missing() == [start - 10]
    assert min(n for _, n, *_ in live.requests) >= 30 - limit // 5


@pytest.mark.parametrize('failure', [404, 403, 429, 503, 'timeout', 'empty', 'html', 'short', 'audio'])
def test_fallback(live, failure):
    def fail(t, n, v):
        if n >= live.head or (failure == 'audio' and t == 'v'):
            return None
        if failure == 'timeout':
            time.sleep(0.18)
            return 200, packet(t, n)
        if isinstance(failure, int):
            return failure, b''
        if t == 'a':
            return 404, b''
        return 200, {'empty': b'', 'html': b'<' * 188, 'short': b'G'}[failure]

    live.error = fail
    assert live.record(segment_timeout=0.09)['reason'] == 'endlist'
    live.check(30, 36)
    assert live.missing() == [20]
    assert live.refresh.call_count == 0
    if failure in (403, 429, 503, 'timeout'):
        assert sum(n < 30 for _, n, *_ in live.requests) == 1


@pytest.mark.parametrize('head,skew,last,start', [(0, 8, 9, 2), (30, -22, 9, 32), (30, -22, None, 32),
                                                 (6, 100, 9, 10)])
def test_sequence_guard(live, head, skew, last, start):
    live.head, live.skew = head, skew
    live.record(last_seq=last)
    live.check(start, head + 6)
    assert min(n for _, n, *_ in live.requests) == start


def test_disabled(live):
    end = live.record(past_fill_seconds=0)
    live.check(30, 36)
    assert 'last_seq' not in end
    assert live.lists == {'v': 2, 'a': 1}
    assert [(t, n) for t, n, *_ in live.requests] == [(t, n) for t in 'av' for n in range(30, 36)]


@pytest.mark.parametrize('fields', ['govp/lmt%3D21', 'goap/lmt%3D21', 'govp/lmt%3D21/goap/lmt%3D21'])
def test_uri(fields):
    uri = 'https://example.org/a/sq/35/' + fields + '/z/sq2/35?x=/sq/35/#stay'
    assert yt.past_segment(uri, 35, 4, 20) == uri.replace('/sq/35/', '/sq/4/', 1).replace('%3D21', '%3D1')
    assert yt.past_segment(uri, 36, 4, 0) is None
    assert yt.past_segment(uri, 35, 4, 22) is None


@pytest.mark.parametrize('path', ['sq/35', 'govp/lmt%3D3', 'sq/35/govp/lmt%3D1/goap/lmt%3D2',
                                  'sq/35/govp/lmt%3D1/sq/35', 'sq/35/govp/lmt%3D3x'])
def test_bad_uri(path):
    assert yt.past_segment('https://example.org/' + path, 35, 1, 0) is None


def test_stop_during_fill(live):
    def stop(t, n, v):
        if t == 'v' and n == 15:
            live.r.stop.set()

    live.error = stop
    end = live.record()
    assert end['reason'] == 'signal' and end['last_seq'] == 14
    live.check(10, end['last_seq'] + 1)
    assert live.lists == {'v': 1, 'a': 1}


def test_window_moves_twice(live):
    def move(t):
        if t == 'v' and live.lists[t] == 2:
            live.head = 41
        if t == 'v' and live.lists[t] == 3:
            live.head, live.ended = 45, True

    live.hook = move
    live.ended = False
    live.record(past_fill_seconds=40)
    live.check(22, 51)
    assert live.missing() == [12]
    assert live.lists == {'v': 3, 'a': 4}


@pytest.mark.parametrize('size', [60, 180])
def test_both_tracks_leave_moving_window_head(live, size):
    """목록을 읽을 때마다 창이 움직여도 영상과 음성이 모두 목록 맨 앞을 벗어나 실시간에 닿는다."""
    live.ended, live.size = False, size
    marks = []

    def move(t):
        live.head += 1
        marks.append((live.r.video.written_seq or 0, (live.r.audio.written_seq if live.r.audio else 0) or 0))
        if sum(live.lists.values()) > size:
            live.ended = True
        if sum(live.lists.values()) > size * 3:
            live.r.stop.set()  # 맨 앞에 묶이면 끝나지 않으므로 여기서 멈춘다

    live.hook = move
    live.record()
    tail = live.head + size
    assert any(v > tail - 20 for v, _ in marks) and any(a > tail - 20 for _, a in marks)
    assert max(abs(v - a) for v, a in marks) <= 6 + 6  # 한 번에 받는 30초와 그사이 움직인 만큼
    assert not live.missing()


def test_live_falls_behind(live):
    live.ended = False

    def move(t):
        if t == 'v' and live.lists[t] == 2:
            live.head = 43
            live.ended = True

    live.hook = move
    live.record(last_seq=29, start_after=stamp(30))
    live.check(30, 49)
    assert not live.missing()


@pytest.mark.parametrize('mode', ['scheduled', 'auth', 'refused'])
def test_refresh(live, mode):
    def expire(t, n, v):
        if n == 15 and v == 'old' and mode == 'scheduled':
            live.r.url_time -= 100000
        if 15 <= n < 30 and (mode == 'refused' or (mode == 'auth' and v == 'old')):
            return 403, b''

    live.error = expire
    live.record()
    assert live.refresh.call_count == 1
    assert any(v == 'new' and n < 30 for _, n, _, v in live.requests)
    if mode == 'refused':
        assert live.missing() == [15]
        live.check(10, 36, gaps=range(15, 30))
    else:
        assert not live.missing()
        live.check(10, 36)


@pytest.mark.parametrize('fail', [404, 410, 429, 503, 'timeout', 'empty', 'html', 'short', 'audio'])
def test_broken_body_during_fill(live, fail):
    def broken(t, n, v):
        if not 14 <= n < 30 or (fail == 'audio' and t == 'v'):
            return None
        if fail == 'timeout':
            time.sleep(0.18)
            return 200, packet(t, n)
        if isinstance(fail, int):
            return fail, b''
        return (404, b'') if t == 'a' else (200, {'empty': b'', 'html': b'<' * 188, 'short': b'G'}[fail])

    live.error = broken
    end = live.record(segment_timeout=0.09)
    assert end['reason'] == 'endlist'
    live.check(10, 36, gaps=range(14, 30))
    assert live.missing() == [16]
    counts = Counter(n for t, n, *_ in live.requests if t == ('a' if fail == 'audio' else 'v') and 14 <= n < 30)
    if fail in (503, 'timeout', 429):
        assert counts == {14: 1 if fail == 429 else 4}
    else:
        assert counts == {14: 2, 15: 2, 16: 2}


def test_skipped_last_is_not_saved(live):
    live.error = lambda t, n, v: (404, b'') if n == 35 and t == 'v' else None
    end = live.record()
    assert (end['last_seq'], end['last_media_time']) == (34, stamp(35))


def test_from_start(live):
    live.sections = tuple((i * 3, i + 1) for i in range(10))
    end = live.record(last_seq=None, start_after=None, past_start_seq=0, past_max_sections=12,
                      past_fill_seconds=99999, past_probe_seconds=60, past_max_probes=500)
    assert end['first_media_time'] == stamp(0)
    live.check(0, 36)
    assert live.lists == {'v': 2, 'a': 2}


@pytest.mark.parametrize('key', ['past_probe_seconds', 'past_max_probes'])
def test_probe_limit(live, key):
    live.record(**{key: 0})
    live.check(30, 36)
    assert not any(n < 30 for _, n, *_ in live.requests)


def test_resume_after_auth_with_prefix(live):
    live.error = lambda t, n, v: (403, b'') if n == 20 and t == 'a' and v == 'old' and (
        sum(1 for k, i, *_ in live.requests if k == 'a' and i == 20) > 1) else None
    end = live.record(past_fill_seconds=50)
    assert live.refresh.call_count == 1
    assert live.missing() == [10]
    assert end['first_media_time'] == stamp(20)
    live.check(20, 36)


def test_limit_sections(live):
    live.sections = tuple((i * 3, i + 1) for i in range(10))
    live.record(last_seq=None, start_after=None, past_start_seq=0)
    live.check(6, 36)
    assert live.missing() == [6]


def test_gap_and_recovery(live):
    live.error = lambda t, n, v: (404, b'') if n in (18, 19) and t == 'a' else None
    live.record()
    live.check(10, 36, gaps=[18, 19])
    assert live.missing() == [2]


def test_probe_error_is_not_a_boundary(live):
    live.error = lambda t, n, v: (404 if n == 10 else 503, b'') if n in (10, 20) else None
    live.record()
    live.check(30, 36)
    assert [n for _, n, *_ in live.requests if n < 30] == [10, 20]


def test_sequence_jumps_in_live_playlist(live):
    live.ended = False

    def move(t):
        if t == 'v' and live.lists[t] == 2:
            live.head, live.skew, live.ended = 110, -74, True

    live.hook = move
    live.record(last_seq=29, start_after=stamp(30))
    live.check(30, 116, gaps=range(36, 110))
    assert not any(36 <= n < 110 for _, n, *_ in live.requests)


def test_av_batch(live):
    live.record()
    order = [t for t, n, *_ in live.requests if n < 30]
    assert ''.join(order) == 'va' + 'vvaa' * 10


def test_35_second_window_without_rewind(live):
    live.size = 7
    live.record(rewind_seconds=0)
    live.check(10, 37)


def test_abandon_once(live):
    live.ended = False

    def move(t):
        if t == 'v' and live.lists[t] == 2:
            live.head, live.ended = 41, True

    live.hook = move
    live.error = lambda t, n, v: (429, b'') if n < 30 else None
    live.record()
    live.check(30, 47, gaps=range(36, 41))
    assert not any(36 <= n < 41 for _, n, *_ in live.requests)


@pytest.mark.parametrize('lagging', ['a', 'v'])
def test_tracks_leave_different_cursors(live, lagging):
    live.ended = False

    def move(t):
        if live.lists[t] == 1:
            live.size = 4 if t == lagging else 6
        else:
            live.head, live.size, live.ended = 43, 6, True

    live.hook = move
    live.record(last_seq=29, start_after=stamp(30))
    live.check(30, 49)
    assert not live.missing()


# ---- 지난 부분을 받을 근거: 실제로 쓴 첫 조각과 목록 끝까지 남은 조각 ----
@pytest.mark.parametrize('fill', [0, 3600])
def test_reports_first_and_behind(live, fill):
    live.error = lambda track, n, version: (404, b'') if (track, n) == ('v', 30) else None
    end = live.record(past_fill_seconds=fill, last_seq=None, start_after=None, rewind_seconds=3600)
    # 목록 맨 앞에서 10초 안쪽(32번)에서 시작한다
    assert (end['first_seq'], end['audio_first_seq'], end['behind'], end['audio_behind'], end['segment_seconds']) == (32, 32, 0, 0, 5)
    seen = [d['behind'] for event, d in live.events if event == 'progress']
    assert seen and seen[0] == 3, seen  # 32번을 쓴 때 목록 끝은 35번이다. 받는 중인 조각은 아직 남은 것으로 센다


def test_first_written_differs_when_one_side_is_lost(live):
    live.error = lambda track, n, version: (404, b'') if (track, n) == ('v', 32) else None
    end = live.record(past_fill_seconds=0, last_seq=None, start_after=None, rewind_seconds=3600)
    assert (end['first_seq'], end['audio_first_seq']) == (33, 32)


def test_source_is_reported_only_when_asked(live):
    for ask in (False, True):
        live.events.clear()
        r = receiver.Receiver(dict(output='x', master_url=live.base + '/old/master', platform_module=yt.__name__, refresh={'fake': True},
                                   allowed_hosts=['127.0.0.1'], allow_http=True, **({'report_source': True} if ask else {})))
        r.emit = lambda event, **data: live.events.append((event, data))
        assert r._refresh('scheduled')
        r.client.close()
        assert [d for event, d in live.events if event == 'source'] == ([{'master_url': live.base + '/new/master'}] if ask else [])
