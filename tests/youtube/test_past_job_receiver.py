"""지난 부분 수신기: 덩어리 확정, 이어받기, 구멍, 끝난 까닭."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time

import pytest

from live_recorder.platforms.base import BroadcastChanged
from live_recorder.platforms.youtube import platform as yt
from live_recorder.recording import pastjob
from test_past_fill import live, packet  # noqa: F401  (live는 fixture)

ROOT = Path(__file__).resolve().parents[2]
SECTIONS = ((0, 1), (3, 2), (4, 3), (12, 7), (20, 8), (29, 30))  # 덩어리 안 여러 경계, 건너뛴 구간 값
COOKIE = 'secret-cookie-value'


class Killed(BaseException):
    pass


def make(live, **opts):
    job = dict(mode='past', folder=str(live.folder / 'past'), master_url=live.base + '/old/master', start=0, stop=30,
               segment_seconds=5, chunk_seconds=40, platform_module=yt.__name__, allowed_hosts=['127.0.0.1'], allow_http=True,
               refresh={'fake': True}, cookies={'SID': COOKIE}, report_source=True)
    job.update(opts)
    return job


def leak_free(live, out, err):
    events = [json.loads(line) for line in out.splitlines()]
    rest = err + ''.join(json.dumps(e) for e in events if e['event'] != 'source')
    for secret in (COOKIE, '/sq/', 'lmt', 'master', live.base + '/'):
        assert secret not in rest, secret
    return events


def run(live, capfd, **opts):
    """작업을 끝까지 돌리고 사건을 돌려준다. 마지막은 exit다."""
    job = pastjob.PastJob(make(live, **opts))
    live.job = job
    code = job.run()
    events = leak_free(live, *capfd.readouterr())
    assert events[-1]['event'] == 'exit' and events[-1]['code'] == code
    assert not (live.folder / 'past' / 'part').exists()
    return events


def chunks(live, stop=30):
    return pastjob.confirmed(str(live.folder / 'past'), stop)[::-1]


def joined(live, track, stop=30):
    return b''.join((live.folder / 'past' / f'c-{a}-{b}' / track).read_bytes() for a, b in chunks(live, stop))


def expect(track, start, stop=30):
    return b''.join(packet(track, n) for n in range(start, stop))


def check(live, start, stop=30):
    for track in ('va' if live.split else 'v'):
        assert joined(live, track, stop) == expect(track, start, stop), track
    if not live.split:
        assert not list((live.folder / 'past').glob('c-*/a'))


@pytest.mark.parametrize('split', [True, False])
@pytest.mark.parametrize('seconds', [40, 15, 5, 600])
def test_chunks_join_to_the_same_bytes(live, capfd, split, seconds):
    live.split, live.sections = split, SECTIONS
    end = run(live, capfd, chunk_seconds=seconds)[-1]
    assert (end['reason'], end['code'], end['low']) == ('past_done', 0, 0)
    per = seconds // 5
    assert chunks(live) == sorted((max(0, hi - per), hi - 1) for hi in range(30, 0, -per))
    check(live, 0)
    tracks = 2 if split else 1
    assert end['bytes'] == 188 * 30 * tracks and end['segments'] == 30
    info = json.loads((live.folder / 'past' / f'c-{chunks(live)[0][0]}-{chunks(live)[0][1]}' / 'info.json').read_text())
    first, last = chunks(live)[0]
    count = last - first + 1
    assert info == dict(first=first, last=last, bytes=dict(zip('va'[:tracks], [188 * count] * 2)),
                        variant=dict(separate_audio=split, codec='', codecs='', width=None, height=None, frame_rate=None))
    assert max(n for _, n, *_ in live.requests) < 30  # 실시간 쪽은 받지 않는다
    assert live.lists == ({'v': 1, 'a': 1} if split else {'v': 1})
    # 조각마다 한 번씩 받고, 탐색은 구간 수와 덩어리 수에 비례한다
    assert len(live.requests) <= 30 * tracks + len(chunks(live)) + len(SECTIONS) * (5 + 25)
    if split:
        assert sorted(n for t, n, *_ in live.requests if t == 'a') == list(range(30))


def test_events(live, capfd):
    events = run(live, capfd)
    assert [(e['first'], e['last'], e['bytes']) for e in events if e['event'] == 'chunk'] == [
        (22, 29, 3008), (14, 21, 3008), (6, 13, 3008), (0, 5, 2256)]
    progress = [e for e in events if e['event'] == 'progress']
    assert [e['low'] for e in progress][-4:] == [22, 14, 6, 0] and progress[0]['low'] == 30
    assert progress[-1]['bytes'] == 188 * 60 and progress[-1]['segments'] == 30
    assert set(events[-1]) == {'event', 'code', 'reason', 'low', 'bytes', 'segments'}
    assert oct((live.folder / 'past').stat().st_mode & 0o777) == '0o700'


def test_range_and_leftovers(live, capfd):
    """받을 범위 밖과 모르는 이름은 건드리지 않고, 확정하지 못한 것과 S에서 끊긴 덩어리는 쓰지 않는다."""
    folder = live.folder / 'past'
    for name in ('part', 'c-2-3', 'c-40-45', 'keep'):
        (folder / name).mkdir(parents=True)
        (folder / name / 'v').write_bytes(b'junk')
    end = run(live, capfd, start=5, stop=27)[-1]
    assert (end['reason'], end['low']) == ('past_done', 5)
    check(live, 5, 27)
    assert chunks(live, 27) == [(5, 10), (11, 18), (19, 26)]
    assert all((folder / name / 'v').read_bytes() == b'junk' for name in ('c-2-3', 'c-40-45', 'keep'))
    assert {n for _, n, *_ in live.requests} <= set(range(5, 27))


@pytest.mark.parametrize('head,stop', [(30, 33), (30, 36), (41, 30), (29, 30)])
def test_playlist_window_above_or_around_stop(live, capfd, head, stop):
    """목록의 어느 조각을 틀로 삼든 stop 위는 받지 않고, 목록과 stop 사이의 구간 경계도 넘는다."""
    live.head, live.sections = head, SECTIONS + ((32, 31), (38, 40))
    end = run(live, capfd, start=9, stop=stop)[-1]
    assert (end['reason'], end['low']) == ('past_done', 9)
    check(live, 9, stop)
    assert max(n for _, n, *_ in live.requests) < stop


def test_far_section_values_are_walked_from_the_playlist(live, capfd):
    """받을 자리의 구간 값이 목록에서 멀면 목록부터 경계를 하나씩 내려간다. 이때만 stop 위 번호를 본문 없이 묻는다."""
    live.head, live.sections = 41, ((0, 20), (12, 40), (29, 70), (33, 100), (38, 125))
    end = run(live, capfd, start=9)[-1]
    assert (end['reason'], end['low']) == ('past_done', 9)
    check(live, 9)
    above = [(t, n) for t, n, *_ in live.requests if n >= 30]
    assert above and all(t == 'v' for t, n in above) and len(above) <= 2 * (4 + 31)


def test_stale_playlist(live, capfd):
    live.head = 20  # 목록이 stop에 닿지 않는다
    end = run(live, capfd)[-1]
    assert (end['reason'], end['code']) == ('past_net', 4) and not live.requests


def test_already_done(live, capfd):
    run(live, capfd)
    live.requests.clear()
    live.lists.clear()
    assert run(live, capfd)[-1]['reason'] == 'past_done'
    assert not live.requests and not live.lists


def test_stop_in_a_chunk_then_resume(live, capfd):
    live.sections = SECTIONS
    live.error = lambda t, n, v: live.job.stop.set() if (t, n) == ('a', 17) else None
    end = run(live, capfd)[-1]
    assert (end['reason'], end['code'], end['low'], end['bytes']) == ('signal', 0, 22, 3008)
    assert chunks(live) == [(22, 29)]
    live.error = None
    live.requests.clear()
    assert run(live, capfd)[-1]['reason'] == 'past_done'
    check(live, 0)
    assert not any(n >= 22 for _, n, *_ in live.requests)  # 확정된 덩어리의 번호는 다시 요청하지 않는다


# (죽는 자리, 몇 번째, 그때 확정돼 있는 덩어리 수, 임시 폴더가 남는가). fsync는 덩어리마다 영상·소리·info·임시 폴더·부모 순이다
STEPS = [('write', 3, 0, True), ('fsync', 0, 0, True), ('fsync', 1, 0, True), ('fsync', 2, 0, True), ('fsync', 3, 0, True),
         ('rename', 0, 0, True), ('renamed', 0, 1, False), ('fsync', 4, 1, False), ('write', 12, 1, True), ('fsync', 7, 1, True),
         ('fsync', 9, 2, False), ('renamed', 2, 3, False)]


@pytest.mark.parametrize('step,nth,count,left', STEPS)
def test_killed_at_each_step_of_confirming(live, capfd, monkeypatch, step, nth, count, left):
    """파일 쓰기, fsync, 이름 바꾸기 앞뒤에서 죽은 뒤 다시 띄운다."""
    live.sections = SECTIONS
    seen = []

    def dying(name, real, after=False):
        def call(*args, **more):
            if after:
                real(*args)
            seen.append(name)
            if seen.count(name) == nth + 1:
                raise Killed
            return None if after else real(*args)
        return call

    with monkeypatch.context() as patch:
        if step == 'write':
            patch.setattr(pastjob.PastJob, '_progress', dying('write', lambda *args: None))  # 조각을 쓴 바로 뒤
        elif step == 'fsync':
            patch.setattr(os, 'fsync', dying('fsync', os.fsync))
        else:
            patch.setattr(os, 'rename', dying(step, os.rename, after=step == 'renamed'))
        with pytest.raises(Killed):
            pastjob.PastJob(make(live)).run()
    capfd.readouterr()
    done = chunks(live)
    assert done == [(6, 13), (14, 21), (22, 29)][3 - count:]
    assert (live.folder / 'past' / 'part').exists() == left
    low = done[0][0] if done else 30
    live.requests.clear()
    assert run(live, capfd)[-1]['reason'] == 'past_done'
    check(live, 0)
    assert not any(t == 'a' and n >= low for t, n, *_ in live.requests)


@pytest.mark.parametrize('track', ['v', 'a', 'va'])
@pytest.mark.parametrize('hole,kept', [(17, [(18, 21), (22, 29)]), (14, [(15, 21), (22, 29)]), (21, [(22, 29)]),
                                       (29, [])])
def test_hole_keeps_only_the_part_above(live, capfd, track, hole, kept):
    live.sections = SECTIONS
    live.error = lambda t, n, v: (404, b'') if n == hole and t in track else None
    end = run(live, capfd)[-1]
    assert (end['reason'], end['code'], end['low']) == ('past_gone', 0, hole + 1)
    assert chunks(live) == kept
    check(live, hole + 1)
    assert min(n for _, n, *_ in live.requests) >= (hole + 1 - 8 if hole in (21, 29) else 14)  # 구멍 아래 덩어리로 가지 않는다


@pytest.mark.parametrize('track,n,times', [('v', 17, 2), ('v', 17, 3), ('a', 17, 3), ('v', 11, 1), ('v', 3, 1)])
def test_brief_404_is_not_a_hole(live, capfd, track, n, times):
    """없다는 답이 잠깐이면(받을 때, 구간을 찾을 때) 다시 보고 이어 받는다."""
    live.sections = SECTIONS
    live.error = lambda t, i, v: (404, b'') if (t, i) == (track, n) and live.requests.count((t, i, live.section(i), v)) <= times else None
    assert run(live, capfd)[-1]['reason'] == 'past_done'
    check(live, 0)


def test_start_of_broadcast_is_gone(live, capfd):
    """앞부분이 통째로 없으면 있는 데까지만 받는다."""
    live.sections = SECTIONS
    live.error = lambda t, n, v: (410, b'') if n < 11 else None
    end = run(live, capfd)[-1]
    assert (end['reason'], end['low']) == ('past_gone', 11)
    assert chunks(live) == [(11, 13), (14, 21), (22, 29)]
    check(live, 11)


def failing(live, failure, at):
    def fail(t, n, v):
        if n != at or (failure == 'audio' and t == 'v'):
            return None
        if failure == 'timeout':
            time.sleep(0.25)
            return 200, packet(t, n)
        if isinstance(failure, int):
            return failure, b''
        return 200, {'empty': b'', 'html': b'<' * 188, 'short': b'G', 'audio': b'<html>'}[failure]
    return fail


@pytest.mark.parametrize('at', [12, 6])  # 받는 중, 구간을 찾는 중
@pytest.mark.parametrize('failure,reason', [(429, 'past_throttled'), (503, 'past_net'), (500, 'past_net'), ('timeout', 'past_net'),
                                            ('empty', 'past_net'), ('html', 'past_net'), ('short', 'past_net'),
                                            ('audio', 'past_net'), (400, 'past_net')])
def test_errors_are_not_holes(live, capfd, at, failure, reason):
    live.error = failing(live, failure, at)
    end = run(live, capfd, segment_timeout=0.12)[-1]
    assert (end['reason'], end['code'], end['low']) == (reason, 4, 14)
    assert chunks(live) == [(14, 21), (22, 29)]  # 이미 확정된 덩어리는 남는다
    check(live, 14)
    assert live.refresh.call_count == 0
    live.error = None
    assert run(live, capfd)[-1]['reason'] == 'past_done'
    check(live, 0)


@pytest.mark.parametrize('at', [12, 6])
@pytest.mark.parametrize('mode', ['renewed', 'refused', 'changed', 'failed', 'no_refresh'])
def test_auth(live, capfd, at, mode):
    live.sections = SECTIONS
    live.error = lambda t, n, v: (403, b'') if n == at and (v == 'old' or mode == 'refused') else None
    if mode in ('changed', 'failed'):
        live.refresh.side_effect = BroadcastChanged('다른 방송') if mode == 'changed' else yt.ApiError('youtube: error')
    events = run(live, capfd, **({'refresh': None} if mode == 'no_refresh' else {}))
    end = events[-1]
    assert live.refresh.call_count == (0 if mode == 'no_refresh' else 1)
    sources = [e for e in events if e['event'] == 'source']
    if mode == 'renewed':
        assert (end['reason'], end['code'], end['low']) == ('past_done', 0, 0)
        assert sources == [{'event': 'source', 'master_url': live.base + '/new/master'}]
        check(live, 0)
        assert {v for _, n, _, v in live.requests if n < 6} == {'new'}
    else:
        assert (end['reason'], end['code'], end['low']) == ('past_auth', 4, 14)
        assert len(sources) == (mode == 'refused')  # 갱신은 됐는데도 거부되면 새 주소는 이미 알렸다
        check(live, 14)


def test_playlist_errors(live, capfd):
    real = live.get
    for status, reason, refreshed in ((429, 'past_throttled', 0), (503, 'past_net', 0), (403, 'past_auth', 1)):
        live.refresh.reset_mock()
        live.get = lambda path, status=status: (status, b'') if path.count('/') == 2 else real(path)
        end = run(live, capfd)[-1]
        assert (end['reason'], end['code'], end['low']) == (reason, 4, 30)
        assert not live.requests and live.refresh.call_count == refreshed


MASTER = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g",URI="a"\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="g",CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,FRAME-RATE=60\nv\n')
SAME = dict(codec='h264', codecs='avc1.640028,mp4a.40.2', width=1920, height=1080, frame_rate=60, separate_audio=True)


@pytest.mark.parametrize('variant', [SAME, {}, dict(SAME, codec=None, frame_rate=None), dict(SAME, codec='hevc'),
                                     dict(SAME, codecs='avc1.4d401f,mp4a.40.2'), dict(SAME, width=1280), dict(SAME, height=720),
                                     dict(SAME, frame_rate=30), dict(SAME, separate_audio=False), 'fmp4'])
def test_other_variant_is_not_received(live, capfd, variant):
    real, playlist = live.get, live.playlist
    live.get = lambda path: (200, MASTER.encode()) if path.endswith('/master') else real(path)
    if variant == 'fmp4':
        live.playlist = lambda track, version: playlist(track, version).replace(b'#EXTINF', b'#EXT-X-MAP:URI="init"\n#EXTINF', 1)
    end = run(live, capfd, variant=SAME if variant == 'fmp4' else variant)[-1]
    if variant != 'fmp4' and (variant in (SAME, {}) or variant['codec'] is None):
        assert end['reason'] == 'past_done'
        check(live, 0)
    else:
        assert (end['reason'], end['code'], end['low']) == ('past_variant', 0, 30)
        assert not live.requests


def test_variant_changes_with_the_new_address(live, capfd):
    """갱신한 주소의 변형이 받던 것과 다르면 한 폴더에 섞지 않는다."""
    real = live.get
    live.get = lambda path: (200, MASTER.encode()) if path == '/new/master' else real(path)
    live.error = lambda t, n, v: (403, b'') if n == 12 and v == 'old' else None
    end = run(live, capfd)[-1]
    assert (end['reason'], end['code'], end['low']) == ('past_variant', 0, 14)
    assert not any(v == 'new' for *_, v in live.requests)
    check(live, 14)


def test_probe_limit_ends_the_job(live, capfd):
    live.sections = SECTIONS
    end = run(live, capfd, past_max_probes=6)[-1]
    assert (end['reason'], end['code']) == ('past_gone', 0)
    check(live, end['low'])


def test_bad_job(live):
    for bad in (dict(start=31), dict(start=-1), dict(segment_seconds=0)):
        with pytest.raises(ValueError):
            pastjob.PastJob(make(live, **bad))


# ---- 실제 프로세스: 수신기와 같은 명령, 신호, 강제 종료 ----
def spawn(live, **opts):
    (live.folder / 'job.json').write_text(json.dumps(make(live, refresh=None, **opts)))
    with open(live.folder / 'job.json') as job:
        return subprocess.Popen([sys.executable, '-m', 'live_recorder.recording.receiver'], cwd=ROOT, stdin=job,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGKILL])
def test_process_signal_and_kill(live, sig):
    """멈춘 연결에서 신호를 받아도 2초 안에 끝난다. 강제 종료 뒤에는 남은 임시 폴더를 지우고 이어 받는다."""
    live.sections = SECTIONS
    reached, release = Event(), Event()

    def hang(t, n, v):
        if (t, n) == ('v', 17) and not release.is_set():
            reached.set()
            release.wait(20)

    live.error = hang
    proc = spawn(live)
    try:
        assert reached.wait(20)
        began = time.monotonic()
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=10)
        assert time.monotonic() - began < 2
    finally:
        release.set()
        proc.kill()
    part = live.folder / 'past' / 'part'
    assert chunks(live) == [(22, 29)]
    if sig == signal.SIGTERM:
        end = leak_free(live, out, err)[-1]
        assert (proc.returncode, end['reason'], end['code'], end['low']) == (0, 'signal', 0, 22)
        assert not part.exists()
    else:
        assert proc.returncode == -signal.SIGKILL and part.exists()
    proc = spawn(live)
    out, err = proc.communicate(timeout=30)
    events = leak_free(live, out, err)
    assert proc.returncode == 0 and events[-1]['reason'] == 'past_done'
    assert [e['first'] for e in events if e['event'] == 'chunk'] == [14, 6, 0]
    assert not part.exists()
    check(live, 0)
