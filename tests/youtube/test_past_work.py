"""지난 부분 받기의 관리: 일 만들기, 받기·양보·재시도, 조립·등록·복구, 멈추는 길, 보호.

실시간 녹화의 수신기는 입출력만 대신하고, 지난 부분 수신기는 덩어리 폴더를 만드는 작은 프로그램을 실제로 띄운다.
시간은 `PastWork.now`를 바꿔 돌린다.
"""
import asyncio
import dataclasses
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import CHANNEL, Harness, fast_timings
from live_recorder.core import logs, naming
from live_recorder.core import store as st
from live_recorder.core.pathguard import guard
from live_recorder.platforms import base, registry
from live_recorder.recording import pastwork
from live_recorder.recording.engine import ChannelWorker, Engine
from live_recorder.recording.maintenance import MaintenanceRunner
from live_recorder.recording.pastwork import Source, work_dir

YT = 'UCabcdefghijklmnopqrstuv'
LIVE = 'live-one'
MASTER = 'http://127.0.0.1:9/hidden-master/index.m3u8?sig=SIGNATURE-VALUE'
RENEWED = 'http://127.0.0.1:9/renewed-master/index.m3u8?sig=SIGNATURE-TWO'
COOKIE = 'secret-cookie-value'
T0 = 1_800_000_000.0
WHEN = '2026-01-01T05:00:00+00:00'  # 실시간 녹화의 첫 조각 시각
D = 5.0  # 조각 길이. 덩어리 하나는 120조각이다

# 지난 부분 수신기 흉내: 작업을 적어 두고, 계획대로 덩어리를 확정하고, 멈추거나 정한 까닭으로 끝난다
FAKE = r'''
import json, os, signal, sys, time
here = os.path.dirname(os.path.abspath(__file__))
job = json.loads(sys.stdin.read())
runs = os.path.join(here, 'runs.jsonl')
n = sum('job' in json.loads(line) for line in open(runs)) if os.path.exists(runs) else 0
with open(runs, 'a') as f:
    f.write(json.dumps({'pid': os.getpid(), 'nice': os.getpriority(os.PRIO_PROCESS, 0), 'job': job}) + '\n')
steps = json.load(open(os.path.join(here, 'plan.json')))
step = steps[min(n, len(steps) - 1)]
stopped = []
signal.signal(signal.SIGTERM, lambda *_: stopped.append(1))
def emit(event, **data):
    print(json.dumps(dict(data, event=event)), flush=True)
folder = job['folder']
os.makedirs(folder, exist_ok=True)
per = max(1, round(job['chunk_seconds'] / job['segment_seconds']))
def low():
    ends = {}
    for name in os.listdir(folder):
        if name.startswith('c-'):
            a, b = name[2:].split('-')
            ends[int(b)] = int(a)
    top = job['stop']
    while top - 1 in ends:
        top = ends[top - 1]
    return top
names = 'va' if step.get('audio', True) else 'v'
total = 0
if step.get('source'):
    emit('source', master_url=step['source'])
for _ in range(step.get('chunks', 10 ** 6)):
    hi = low()
    lo = max(job['start'], hi - per)
    if hi <= job['start'] or stopped:
        break
    part = os.path.join(folder, 'part')
    os.makedirs(part, exist_ok=True)
    sizes = {}
    for name in names:
        data = b''.join(b'%s%05d|' % (name.encode(), i) for i in range(lo, hi))
        with open(os.path.join(part, name), 'wb') as f:
            f.write(data)
        sizes[name] = len(data)
    with open(os.path.join(part, 'info.json'), 'w') as f:
        json.dump({'first': lo, 'last': hi - 1, 'bytes': sizes}, f)
    os.rename(part, os.path.join(folder, 'c-%d-%d' % (lo, hi - 1)))
    total += sum(sizes.values())
    emit('chunk', first=lo, last=hi - 1, bytes=sum(sizes.values()))
    emit('progress', low=lo, bytes=total, segments=0)
    time.sleep(step.get('delay', 0))
if step.get('hang'):
    while not stopped:
        time.sleep(0.01)
reason = 'signal' if stopped else step.get('reason') or ('past_done' if low() <= job['start'] else 'past_net')
code = 4 if reason in ('past_throttled', 'past_auth', 'past_net') else 0
emit('exit', code=code, reason=reason, low=low(), bytes=total)
with open(runs, 'a') as f:
    f.write(json.dumps({'end': os.getpid()}) + '\n')
sys.exit(code)
'''


def body(track, first, stop):
    return b''.join(b'%s%05d|' % (track.encode(), i) for i in range(first, stop))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # 끝났지만 거두지 않은 프로세스는 죽은 것으로 본다
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return True


class Rig:
    """저장소·폴더는 그대로 두고 엔진만 새로 만들어 재기동을 흉내 낸다."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.tool = tmp_path / 'tool'
        self.tool.mkdir()
        (self.tool / 'recv.py').write_text(FAKE)
        self.plan([{}])
        self.h = Harness(tmp_path, Mock(base='http://127.0.0.1:9'), ('', ''),
                         timings=fast_timings(monitor_poll=0.02, stop_grace=2.0),
                         receiver_cmd=(sys.executable, str(self.tool / 'recv.py')))
        self.store = self.h.store
        self.ch = self.h.add_channel(YT, platform='youtube')
        self.folder = Path(self.ch.output_dir)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.store.set_platform_enabled('youtube', True)
        self.store.set_settings({'past_start_hours': 5}, past_start_agree=True)
        monkeypatch.setattr(registry.get('youtube'), 'allowed_hosts', lambda cfg: ('127.0.0.1',))
        logs.setup(self.h.cfg.log_dir, console=False)
        self.clock = T0
        self.free = 10 ** 13
        self.works = []
        self.boot()

    def boot(self):
        """새 엔진(다시 뜬 서버). 기동 복구는 부르는 쪽이 `eng.recover()`로 돌린다."""
        self.eng = eng = Engine(self.h.cfg, self.h.timings, disk_free=lambda _: self.free)
        eng.store = self.store
        eng.schedule_finalize = Mock()
        eng.load_credentials = AsyncMock(return_value={'SID': COOKIE})
        self.work = eng.past
        self.work.now = lambda: self.clock
        self.works.append(self.work)
        return eng

    def chunks(self, jid, first, stop=300, per=120):
        """수신기가 확정해 둔 덩어리를 직접 만든다. 받다 만 것(`part`)도 하나 남긴다."""
        folder = Path(work_dir(self.get(jid)))
        for hi in range(stop, first, -per):
            lo = max(first, hi - per)
            chunk = folder / f'c-{lo}-{hi - 1}'
            chunk.mkdir(parents=True)
            for track in 'va':
                (chunk / track).write_bytes(body(track, lo, hi))
            (chunk / 'info.json').write_text(json.dumps({'first': lo, 'last': hi - 1, 'bytes': {
                t: len(body(t, lo, hi)) for t in 'va'}}))
        (folder / 'part').mkdir()
        (folder / 'part' / 'v').write_bytes(b'half')
        self.store.update_past_job(jid, low=first, started_at='2026-01-01T07:00:00.000+00:00')
        return folder

    def plan(self, steps):
        (self.tool / 'plan.json').write_text(json.dumps(steps))

    def runs(self):
        return [r for r in self.lines() if 'job' in r]

    def lines(self):
        path = self.tool / 'runs.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def job(self, live_id=LIVE, stop=300, start=0, **fields):
        name = f'{live_id}.mp4'
        jid = self.store.create_past_job(
            platform='youtube', channel_id=YT, live_id=live_id, title='방송', folder=str(self.folder),
            part_path=str(self.folder / name) + '.part', final_path=str(self.folder / name), quality_label='720p',
            video_codec='h264', start_seq=start, stop_seq=stop, stop_time=WHEN, segment_seconds=D,
            variant={'codec': 'h264', 'height': 720, 'separate_audio': True}, **fields)
        self.work.sources[('youtube', live_id)] = Source(MASTER, {'video': 'x'})
        return jid

    def get(self, jid):
        return self.store.past_job(jid)

    def live(self, live_id=LIVE, **fields):
        """그 방송을 지금 녹화하고 있는 채널 작업자."""
        values = dict(in_broadcast=True, recording=True, last_live_id=live_id, last_live=(True, T0), platform_id='youtube',
                      channel_id=YT, stop_requested=False, wake=asyncio.Event(), task=None)
        self.eng.workers[('youtube', YT)] = w = SimpleNamespace(**{**values, **fields})
        return w

    def offline(self):
        return self.live(in_broadcast=False, recording=False, last_live_id=None, last_live=(False, T0))

    async def until(self, pred, what, timeout=4.0):
        """관리 한 바퀴를 직접 돌리며 기다린다."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await self.work.tick()
            if value := pred():
                return value
            await asyncio.sleep(0.02)
        raise AssertionError(f'시간 안에 만족하지 못했다: {what}; 일={self.store.past_jobs()} 실행={len(self.runs())}')

    async def ended(self, jid):
        return await self.until(lambda: (j := self.get(jid))['status'] in st.PAST_ENDED and not self.work.busy and j, '일이 끝남')

    def past_sessions(self):
        return [s for s in self.store.list_sessions(None, 500) if s['source'] == 'past']

    def log_text(self):
        return self.h.log_text()

    def events(self, name):
        return [r for r in map(json.loads, self.log_text().splitlines()) if r.get('event') == name]

    def leak_free(self):
        """주소와 쿠키가 저장소와 로그에 없다."""
        for handler in logs.logging.getLogger('live_recorder').handlers:
            handler.flush()
        dump = '\n'.join(sqlite3.connect(self.h.cfg.db_path).iterdump()) + self.log_text()
        for secret in (COOKIE, 'hidden-master', 'renewed-master', 'SIGNATURE'):
            assert secret not in dump, secret


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    yield r
    logs.setup(None, console=False)
    for work in r.works:
        work._pool.shutdown(wait=True)
    for run in r.runs():
        assert not alive(run['pid']), '수신기 프로세스가 남았다'


# ---- 1. 일 만들기 ----

def progress(**over):
    ev = dict(event='progress', bytes=5000, media_seconds=10.0, first_media_time=WHEN, last_media_time=WHEN, last_seq=4000,
              first_seq=3600, audio_first_seq=3600, behind=1, audio_behind=1, segment_seconds=D)
    ev.update(over)
    return ev


START = dict(event='start', codec='h264', codecs='avc1.4d401f,mp4a.40.2', width=1280, height=720, frame_rate=30.0,
             first_media_time=WHEN, start_seq=3600, separate_audio=True, offered=[])


def record(rig, events, *, live_id=LIVE, platform='youtube', rc=0, started=None, method='record_once', checks=None):
    """실시간 녹화를 수신기 입출력만 대신해 한 번 돌린다. 수신기에 넘긴 작업들을 돌려준다."""
    eng = rig.eng
    channel = YT if platform == 'youtube' else CHANNEL
    ch = rig.store.get_channel(channel, platform) or rig.h.add_channel(channel, platform=platform, output_dir='other')
    Path(ch.output_dir).mkdir(parents=True, exist_ok=True)
    eng.client_for = Mock()
    eng.client_for.return_value.playback = AsyncMock(return_value=base.Playback(MASTER, 'live', refresh={'video': 'x'}))
    eng.notifier = Mock()
    worker = ChannelWorker(eng, platform, channel)
    rig.monkeypatch.setattr(worker.platform, 'allowed_hosts', lambda cfg: ('127.0.0.1',))
    info = base.LiveInfo(live_id, '방송', '', False, '', '', started)
    worker.stabilize = AsyncMock(return_value=info)
    worker.sleep = AsyncMock()
    worker.check_live = AsyncMock(side_effect=checks or [base.CheckResult(base.Verdict.OFFLINE)])
    jobs = []

    async def spawn(*args, **kw):
        proc = Mock(pid=4242, returncode=rc, wait=AsyncMock(return_value=rc))
        proc.stdout, proc.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        proc.stderr.feed_eof()
        proc.stdin.drain = AsyncMock()

        def receive(raw):
            job = json.loads(raw)
            jobs.append(job)
            Path(job['output']).write_bytes(b'G' * 10)
            for ev in [*events, dict(progress(), event='exit', code=rc, reason='endlist')]:
                proc.stdout.feed_data(json.dumps(ev).encode() + b'\n')
            proc.stdout.feed_eof()

        proc.stdin.write = receive
        return proc

    rig.monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    settings = rig.store.get_settings()
    if method == 'record_once':
        asyncio.run(worker.record_once(ch, info, settings, rewind=0, resume_after=None))
    else:
        asyncio.run(worker.record_broadcast(ch, info, manual=False))
    return jobs


A_JOB_KEYS = {'output', 'audio_output', 'master_url', 'mode', 'rewind_seconds', 'start_after', 'want_height', 'want_codec',
              'codec_prefer', 'refresh', 'refresh_first', 'platform_module', 'cookies', 'allowed_hosts', 'allow_http',
              'segment_timeout', 'segment_attempts', 'stream_timeout', 'refresh_after', 'refresh_attempts', 'refresh_delay',
              'reload_interval'}


def test_job_is_made_once_when_the_recording_has_caught_up(rig):
    """따라잡기 전에는 만들지 않고, 따라잡은 뒤에는 보고가 몇 번 와도 하나다. 범위·시각·이름·변형을 만들 때 적는다."""
    rig.store.set_settings({'filename_pattern': '{date} {time} {recording_time} {broadcast_time} {channel_name}'})
    began = datetime(2026, 1, 1, 9, 0, 0, tzinfo=naming.KST)
    jobs = record(rig, [START, progress(behind=7), progress(behind=3, audio_behind=7), progress(), progress(), progress()],
                  started=began)
    assert set(jobs[0]) == A_JOB_KEYS | {'report_source'} and jobs[0]['report_source'] is True
    [job] = rig.store.past_jobs()
    assert (job['start_seq'], job['stop_seq'], job['stop_time'], job['segment_seconds']) == (0, 3600, WHEN, D)
    assert (job['status'], job['tries'], job['low'], job['session_id']) == ('queued', 0, None, None)
    assert job['folder'] == str(rig.folder) and job['part_path'] == job['final_path'] + '.part'
    a = rig.store.list_sessions(None)[0]
    # 이름의 날짜·시각 토큰은 모두 방송 시작 시각이다(실시간 녹화의 이름은 지금 시각이라 다르다)
    assert Path(job['final_path']).name == '2026-01-01 09h00m00s 260101_090000 260101_090000 시험채널.mp4'
    assert Path(a['final_path']).name.endswith('260101_090000 시험채널.mp4') and a['final_path'] != job['final_path']
    assert job['variant'] == dict(codec='h264', codecs='avc1.4d401f,mp4a.40.2', width=1280, height=720, frame_rate=30.0,
                                  separate_audio=True)
    assert (job['title'], job['quality_label']) == (a['title'], a['quality_label'])
    assert rig.work.sources[('youtube', LIVE)] == Source(MASTER, {'video': 'x'})
    assert len(rig.events('past_created')) == 1
    # 끝난 일은 같은 방송을 다시 녹화해도 다시 만들지 않는다
    rig.store.finish_past_job(job['id'], 'stopped', 'user_stop')
    record(rig, [START, progress()])
    assert len(rig.store.past_jobs()) == 1
    rig.leak_free()


def test_job_range_is_cut_by_the_hours_and_named_like_the_recording_without_a_time(rig):
    """거슬러 받을 시간으로 범위를 자른다. 이름 양식에 시각이 없으면 실시간 녹화와 같은 이름이라 뒤에 번호가 붙는다."""
    rig.store.set_settings({'filename_pattern': '{channel_name}', 'past_start_hours': 1})
    record(rig, [START, progress(first_seq=3600, audio_first_seq=3600)])
    [job] = rig.store.past_jobs()
    assert (job['start_seq'], job['stop_seq']) == (3600 - 720, 3600)
    assert Path(job['final_path']).name == '시험채널 (1).mp4'
    # 그 이름은 일 줄이 지킨다: 다음 녹화가 고르지 못한다
    Path(rig.store.list_sessions(None)[0]['part_path']).unlink()
    guard.track(rig.eng.locked_paths, True)
    try:
        with guard.reserve() as reservation:
            assert naming.unique_path(rig.folder, '시험채널.mp4', reservation=reservation).name == '시험채널 (2).mp4'
    finally:
        guard.track(rig.eng.locked_paths, False)
    assert os.path.realpath(rig.folder) in rig.eng._busy_channel_dirs()
    assert {work_dir(job), job['part_path'], job['final_path']} <= set(rig.eng.locked_paths())


@pytest.mark.parametrize('case', ['off', 'chzzk', 'ts', 'no_remux', 'from_start', 'audio_differs', 'audio_not_yet', 'behind',
                                  'audio_behind', 'no_first_seq', 'no_time'])
def test_no_job_unless_every_condition_holds(rig, case):
    events = [START, progress()]
    platform = 'youtube'
    if case == 'off':
        rig.store.set_settings({'past_start_hours': 0})
    elif case == 'chzzk':
        platform = 'chzzk'
    elif case == 'ts':
        rig.store.update_channel(YT, 'youtube', extension='.ts')
    elif case == 'no_remux':
        rig.store.set_settings({'remux_enabled': False})
    elif case == 'from_start':
        events = [START, progress(first_seq=0, audio_first_seq=0)]
    elif case == 'audio_differs':
        events = [START, progress(audio_first_seq=3601), progress(audio_first_seq=3601)]
    elif case == 'audio_not_yet':
        events = [START, progress(audio_first_seq=None)]
    elif case == 'behind':
        events = [START, progress(behind=7), progress(behind=None)]
    elif case == 'audio_behind':
        events = [START, progress(audio_behind=7)]
    elif case == 'no_first_seq':  # 이 방송에서 받은 앞 세션에 첫 번호가 없다(이 기능이 없던 빌드가 받았다)
        rig.store.create_session(platform='youtube', channel_id=YT, live_id=LIVE, bytes=10, ended_at=WHEN)
        events = [START, progress(), progress()]
    elif case == 'no_time':
        events = [START, progress(first_media_time=None)]
    jobs = record(rig, events, platform=platform)
    assert rig.store.past_jobs() == []
    assert not (rig.folder / '.work').exists()
    reasons = [r['reason'] for r in rig.events('past_skipped')]
    assert reasons == {'audio_differs': ['audio_start_differs'], 'no_first_seq': ['first_seq_missing'],
                       'no_time': ['start_time_missing']}.get(case, [])  # 까닭은 한 번만 남긴다
    if case in ('off', 'chzzk'):
        # 꺼져 있으면 실시간 녹화의 작업·파일·사건이 예전과 같다
        assert set(jobs[0]) == A_JOB_KEYS
        assert rig.work.sources == {} and rig.work.rates == {} and rig.work.pause == {}
        assert not [r for r in map(json.loads, rig.log_text().splitlines()) if str(r.get('event', '')).startswith('past_')]
        folder = rig.folder if platform == 'youtube' else Path(rig.store.get_channel(CHANNEL, 'chzzk').output_dir)
        assert sorted(p.name for p in folder.iterdir()) == [Path(jobs[0]['output']).name]
    else:
        assert jobs[0]['report_source'] is True


def test_job_starts_at_the_earliest_received_session_of_the_broadcast(rig):
    """이 방송에서 받은 세션들의 첫 번호 가운데 가장 작은 것이 끝이고, 시각은 그 세션의 첫 시각이다. 받지 못한 세션은 세지 않는다."""
    early = '2026-01-01T04:00:00+00:00'
    rig.store.create_session(platform='youtube', channel_id=YT, live_id=LIVE, bytes=10, ended_at=WHEN, first_seq=2880,
                             first_media_time=early, last_seq=3000)
    rig.store.create_session(platform='youtube', channel_id=YT, live_id=LIVE, bytes=0, ended_at=WHEN)
    rig.store.create_session(platform='youtube', channel_id=YT, live_id='other', bytes=10, ended_at=WHEN, first_seq=7)
    record(rig, [START, progress()])
    [job] = rig.store.past_jobs()
    assert (job['start_seq'], job['stop_seq'], job['stop_time']) == (0, 2880, early)


def test_recording_trouble_asks_the_past_job_to_give_way(rig):
    """실시간 녹화에 빠짐·주소 갱신·밀림·끊김이 있으면 1분 양보를 건다. 갱신한 주소는 메모리로만 넘겨받는다."""
    for events, rc in (([START, dict(event='gap', missing=1)], 0), ([START, dict(progress(), event='refresh', reason='x', ok=True)], 0),
                       ([START, progress(behind=13)], 0), ([START, progress(audio_behind=13)], 0), ([START, progress()], 1)):
        rig.work.pause.clear()
        rig.clock += 1000
        record(rig, events, rc=rc)
        assert rig.work.pause == {'youtube': rig.clock + 60}, events
    rig.work.pause.clear()
    rig.job()
    record(rig, [START, progress(behind=12), dict(event='source', master_url=RENEWED)])
    assert rig.work.pause == {}
    assert rig.work.sources[('youtube', LIVE)].master_url == RENEWED
    assert rig.work.rates[('youtube', LIVE)] == 500.0
    rig.leak_free()
    # 일이 없는 방송의 주소는 녹화가 끝나면 잊는다
    record(rig, [START, progress(first_seq=0, audio_first_seq=0)], live_id='another')
    assert ('youtube', 'another') not in rig.work.sources and ('youtube', LIVE) in rig.work.sources


def test_restart_resumes_the_recording_from_its_own_file_when_the_past_row_is_newest(rig):
    """지난 부분의 줄이 가장 새 줄이어도, 다시 뜬 뒤의 실시간 녹화는 자기 앞 파일의 끝에서 잇는다."""
    rig.store.set_settings({'past_fill_seconds': 60}, past_fill_agree=True)
    last = '2026-01-01T06:00:00+00:00'
    a = rig.store.create_session(platform='youtube', channel_id=YT, live_id=LIVE, bytes=10, first_seq=3600, last_seq=4320,
                                 first_media_time=WHEN, last_media_time=last, end_reason=st.END_SHUTDOWN, ended_at=last)
    jid = rig.job(stop=3600)
    sid = rig.store.finish_past_job(jid, 'done', 'past_done', session=dict(
        started_at=last, ended_at=last, bytes=99, first_seq=0, last_seq=3599, last_media_time=WHEN, clean_exit=1,
        end_reason=st.END_BROADCAST))
    assert sid > a and rig.store.list_sessions(None)[-1]['id'] == sid
    jobs = record(rig, [START, progress()], method='record_broadcast')
    assert (jobs[0]['start_after'], jobs[0]['last_seq'], jobs[0]['rewind_seconds']) == (last, 4320, 0)
    assert len(rig.store.past_jobs()) == 1


# ---- 2. 받기, 양보, 다시 시도 ----

def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='milliseconds')


def test_receives_then_joins_and_registers_one_ended_session(rig):
    jid = rig.job()
    rig.live()
    before = st.now_iso()

    async def main():
        return await rig.ended(jid)

    job = asyncio.run(main())
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], job['session_id'], job['pid'], job['low']) == ('done', 'past_done', s['id'], None, 0)
    part = Path(job['part_path'])
    assert part.read_bytes() == body('v', 0, 300) and naming.audio_part(part).read_bytes() == body('a', 0, 300)
    assert not Path(work_dir(job)).exists() and not Path(work_dir(job, 'gone')).exists()
    assert sorted(p.name for p in rig.folder.iterdir()) == ['.work', naming.audio_part(part).name, part.name]
    # 끝난 세션 한 줄: 번호로 실시간 녹화와 이어지고, 시작·끝 시각은 실제로 받은 때다
    assert (s['source'], s['live_id'], s['channel_id'], s['platform']) == ('past', LIVE, YT, 'youtube')
    assert (s['first_seq'], s['last_seq'], s['clean_exit'], s['end_reason'], s['end_detail']) == (0, 299, 1, st.END_BROADCAST, 'past_done')
    assert (s['first_media_time'], s['last_media_time']) == ('2026-01-01T04:35:00+00:00', WHEN)
    assert (s['part_path'], s['final_path'], s['finalize_status']) == (job['part_path'], job['final_path'], 'pending')
    assert s['bytes'] == len(body('v', 0, 300)) * 2 and s['media_seconds'] is None and s['note'] is None and s['pid'] is None
    assert (s['title'], s['quality_label'], s['video_codec']) == ('방송', '720p', 'h264')
    assert before <= s['started_at'] == job['started_at'] <= s['ended_at'] <= st.now_iso()
    rig.eng.schedule_finalize.assert_called_once_with(s['id'])
    # 수신기에는 메모리의 주소와 쿠키가 가고, 낮은 우선순위로 뜬다
    [run] = rig.runs()
    sent = run['job']
    assert (sent['mode'], sent['folder'], sent['start'], sent['stop'], sent['segment_seconds'], sent['chunk_seconds']) == (
        'past', work_dir(job), 0, 300, D, 600)
    assert (sent['master_url'], sent['refresh'], sent['cookies'], sent['report_source']) == (MASTER, {'video': 'x'}, {'SID': COOKIE}, True)
    assert (sent['want_height'], sent['want_codec'], sent['variant']) == (720, 'h264', job['variant'])
    assert sent['allowed_hosts'] == ['127.0.0.1'] and sent['platform_module'] == registry.module_name(registry.get('youtube'))
    assert run['nice'] > os.getpriority(os.PRIO_PROCESS, 0)
    assert [e['status'] for e in rig.events('past_ended')] == ['done'] and len(rig.events('past_started')) == 1
    # 녹화 시작·종료 사건은 내지 않는다
    assert not rig.events('record_start') and not rig.events('record_end')
    assert rig.work.state('youtube', YT) is None and rig.eng.locked_paths().count(job['part_path']) == 1  # 이제 세션 줄이 지킨다
    rig.leak_free()


def test_one_at_a_time_ended_broadcasts_first_then_oldest(rig):
    live_job = rig.job('live-now', stop=120)
    old, older = rig.job('ended-b', stop=120), rig.job('ended-c', stop=120)
    rig.live('live-now')
    rig.plan([{'delay': 0.05}])

    async def main():
        for jid in (live_job, old, older):
            await rig.ended(jid)

    asyncio.run(main())
    lines = rig.lines()
    assert [Path(r['job']['folder']).name for r in lines if 'job' in r] == [
        Path(work_dir(rig.get(j))).name for j in (old, older, live_job)]
    assert ['job' in r for r in lines] == [True, False] * 3  # 앞의 것이 끝난 뒤에 다음 것이 뜬다
    assert len(rig.past_sessions()) == 3


def test_failures_wait_then_retry_and_give_up_after_three_without_a_chunk(rig):
    jid = rig.job()
    rig.live()
    net = {'chunks': 0, 'reason': 'past_net'}
    rig.plan([net, {'chunks': 0, 'reason': 'past_auth'}, {'chunks': 1, 'reason': 'past_throttled'}, net, {'chunks': 0}, net])

    async def step(runs, reason, tries, wait):
        job = await rig.until(lambda: len(rig.runs()) == runs and not rig.work.busy and rig.get(jid), f'{runs}번째 실행이 끝남')
        assert (job['status'], job['reason'], job['tries'], job['pid']) == ('waiting', reason, tries, None)
        assert job['next_try_at'] == iso(rig.clock + wait)
        rig.clock += wait - 1
        for _ in range(3):
            await rig.work.tick()
        assert len(rig.runs()) == runs and not rig.work.busy, '기다리는 동안에는 다시 띄우지 않는다'
        rig.clock += 1

    async def main():
        await step(1, 'past_net', 1, 60)
        await step(2, 'past_auth', 2, 60)
        await step(3, 'past_throttled', 1, 600)  # 덩어리가 확정돼 횟수가 0으로 돌아간 뒤의 첫 실패
        assert rig.get(jid)['low'] == 180
        await step(4, 'past_net', 2, 60)
        await step(5, 'past_net', 3, 60)  # 끝난 까닭 없이 끝난 수신기도 연결 실패로 센다
        return await rig.ended(jid)

    job = asyncio.run(main())
    assert len(rig.runs()) == 6
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], job['session_id']) == ('gave_up', 'past_net', s['id'])
    assert (s['first_seq'], s['last_seq'], s['end_detail']) == (180, 299, 'past_net') and s['note'].endswith('연결이 이어서 실패했습니다')
    assert Path(s['part_path']).read_bytes() == body('v', 180, 300)
    assert [(e['reason'], e['attempt']) for e in rig.events('past_retry')] == [
        ('past_net', 1), ('past_auth', 2), ('past_throttled', 1), ('past_net', 2), ('past_net', 3)]
    rig.leak_free()


@pytest.mark.parametrize('reason,status', [('past_gone', 'done'), ('past_variant', 'gave_up'), ('unsupported', 'gave_up')])
def test_final_reasons_are_not_retried(rig, reason, status):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'reason': reason}])
    job = asyncio.run(rig.ended(jid))
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], len(rig.runs()), s['first_seq']) == (status, reason, 1, 180)
    assert s['end_detail'] == reason and s['note'].startswith('지난 부분을 처음까지 받지 못했습니다: ')


def test_gives_way_to_the_recording_and_resumes_a_minute_later(rig):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'hang': True}, {'source': RENEWED}])

    async def main():
        await rig.until(lambda: rig.get(jid)['low'] == 180 and rig.get(jid)['status'] == 'running', '첫 덩어리')
        pid = rig.get(jid)['pid']
        assert pid == rig.runs()[0]['pid']
        assert rig.work.state('youtube', YT) == dict(status='running', reason=None, done_seconds=600.0, total_seconds=1500.0,
                                                     live_id=LIVE)
        rig.work.give_way('youtube')
        job = await rig.until(lambda: not rig.work.busy and rig.get(jid), '양보')
        assert (job['status'], job['reason'], job['tries'], job['pid'], job['next_try_at']) == ('waiting', 'yield', 0, None,
                                                                                               iso(rig.clock + 60))
        assert not alive(pid)
        rig.clock += 59
        rig.work.give_way('youtube')  # 또 문제가 생기면 그때부터 다시 1분이다
        rig.clock += 59
        for _ in range(3):
            await rig.work.tick()
        assert len(rig.runs()) == 1 and not rig.work.busy
        rig.clock += 2
        return await rig.ended(jid)

    job = asyncio.run(main())
    assert (job['status'], job['tries'], len(rig.runs()), len(rig.events('past_yielded'))) == ('done', 0, 2, 1)
    assert Path(job['part_path']).read_bytes() == body('v', 0, 300)
    # 수신기가 갱신한 주소도 메모리로만 넘겨받는다
    assert rig.work.sources[('youtube', LIVE)].master_url == RENEWED
    rig.leak_free()


def test_no_chunk_for_ten_minutes_of_receiving_gives_up_but_waiting_does_not_count(rig):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 0, 'hang': True}])

    async def running(n):
        await rig.until(lambda: len(rig.runs()) == n and rig.get(jid)['status'] == 'running', '받는 중')
        for _ in range(3):
            await asyncio.sleep(0.03)
            await rig.work.tick()
        assert rig.get(jid)['status'] == 'running' and alive(rig.runs()[-1]['pid'])

    async def main():
        await running(1)
        rig.clock += 599
        await running(1)
        rig.work.give_way('youtube')
        await rig.until(lambda: rig.get(jid)['status'] == 'waiting', '양보')
        rig.clock += 5000  # 양보·대기한 시간은 세지 않는다
        await running(2)
        rig.clock += 2
        return await rig.ended(jid)

    job = asyncio.run(main())
    assert (job['status'], job['reason'], job['session_id']) == ('gave_up', 'stalled', None)
    assert rig.past_sessions() == [] and not Path(work_dir(job)).exists()
    rig.eng.schedule_finalize.assert_not_called()


def test_deadline_after_the_broadcast_ends_runs_even_while_giving_way(rig):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'hang': True}])

    async def main():
        await rig.until(lambda: rig.get(jid)['low'] == 180, '첫 덩어리')
        assert rig.get(jid)['deadline_at'] is None
        rig.offline()
        await rig.until(lambda: rig.get(jid)['deadline_at'], '기한')
        assert rig.get(jid)['deadline_at'] == iso(rig.clock + 900)  # 남은 180조각 × 5초
        assert rig.eng.disable_block_reason('youtube') is None  # 지난 부분만 받는 것은 녹화 중이 아니다
        assert rig.store.open_sessions() == []  # 합치기와 다운로드가 녹화 중으로 세는 열린 세션이 없다
        rig.live()  # 같은 방송을 다시 녹화하면 기한을 푼다
        await rig.until(lambda: rig.get(jid)['deadline_at'] is None, '기한 풀림')
        rig.offline()
        rig.clock += 100
        await rig.until(lambda: rig.get(jid)['deadline_at'], '기한')
        end = rig.clock + 900
        assert rig.get(jid)['deadline_at'] == iso(end) and rig.get(jid)['status'] == 'running'
        rig.work.give_way('youtube')
        await rig.until(lambda: rig.get(jid)['status'] == 'waiting', '양보')
        rig.clock = end - 1
        rig.work.pause['youtube'] = end + 1000  # 계속 양보하는 중이다
        for _ in range(3):
            await rig.work.tick()
        assert rig.get(jid)['status'] == 'waiting'
        rig.clock = end
        return await rig.ended(jid)

    job = asyncio.run(main())
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], s['first_seq'], len(rig.runs())) == ('gave_up', 'deadline', 180, 1)
    assert Path(s['part_path']).read_bytes() == body('v', 180, 300)


@pytest.mark.parametrize('segments,seconds', [(10, 600), (240, 1200), (10 ** 5, 6 * 3600)])
def test_deadline_is_the_length_left_between_ten_minutes_and_six_hours(rig, segments, seconds):
    jid = rig.job(stop=segments)
    rig.offline()
    rig.work.pause['youtube'] = rig.clock + 10 ** 6
    asyncio.run(rig.until(lambda: rig.get(jid)['deadline_at'], '기한'))
    assert rig.get(jid)['deadline_at'] == iso(rig.clock + seconds) and rig.runs() == []


def test_low_disk_does_not_start_and_running_out_midway_keeps_what_was_received(rig):
    jid = rig.job()
    rig.live()
    rig.work.rates[('youtube', LIVE)] = 1000.0
    need = 2 * 1000 * 1500 + 2 * rig.store.get_settings().min_free_bytes  # 남은 1500초의 예상 크기 2배 + 최소 여유 2배
    rig.free = need - 1
    rig.plan([{'delay': 0.4}])
    chunk = len(body('v', 180, 300)) * 2

    async def main():
        for _ in range(3):
            await rig.work.tick()
        job = rig.get(jid)
        assert (job['status'], job['reason'], job['next_try_at'], rig.runs()) == ('waiting', 'disk_low', iso(rig.clock + 60), [])
        assert len([e for e in rig.events('past_retry') if e['reason'] == 'disk_low']) == 1
        rig.clock += 61
        rig.free = need
        # 첫 덩어리 뒤에는 남은 900초분의 2배에, 붙일 때 한 벌 더 드는 받은 크기까지 있어야 한다
        rig.eng.disk_free = lambda _: (need - 2 * 1000 * 600 + chunk - 1 if os.path.isdir(work_dir(job) + '/c-180-299')
                                       else need)
        return await rig.ended(jid)

    job = asyncio.run(main())
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], s['first_seq']) == ('gave_up', 'disk_low', 180)
    assert Path(s['part_path']).read_bytes() == body('v', 180, 300)


# ---- 3. 조립, 등록, 기동 복구 ----

class Killed(BaseException):
    """그 자리에서 프로세스가 죽었다."""


KILLS = ['before_join', 'mid_join', 'halted', 'before_rename', 'video_only', 'before_commit', 'after_commit', 'folder_renamed',
         'commit_lost', 'all_commits_lost']


@pytest.mark.parametrize('at', KILLS)
def test_killed_anywhere_while_joining_leaves_one_session_with_whole_bytes(rig, at):
    jid = rig.job(start=60)
    folder = rig.chunks(jid, 60)
    part = Path(rig.get(jid)['part_path'])
    audio = naming.audio_part(part)
    snap = rig.tmp / 'snap.db'
    work, mp = rig.work, rig.monkeypatch

    def snapshot():
        src, dst = sqlite3.connect(rig.h.cfg.db_path), sqlite3.connect(snap)
        src.backup(dst)
        src.close()
        dst.close()

    def die(*a, **k):
        raise Killed

    renames = []
    real_rename, real_rmtree, real_finish, real_join = os.rename, shutil.rmtree, rig.store.finish_past_job, work._join

    def rename(src, dst):
        if os.path.basename(src).startswith('out.'):
            renames.append(src)
            if len(renames) == {'before_rename': 1, 'video_only': 2}.get(at):
                raise Killed
        return real_rename(src, dst)

    def rmtree(path, *a, **k):
        if str(path) == work_dir(rig.get(jid), 'gone') and os.path.isdir(path):
            raise Killed
        return real_rmtree(path, *a, **k)

    def half(job):
        with open(folder / 'out.v', 'wb') as f:
            f.write(body('v', 60, 100))
        raise Killed

    def finish(*a, **k):
        snapshot()
        return real_finish(*a, **k)

    if at == 'before_join':
        mp.setattr(work, '_join', die)
    elif at == 'mid_join':
        mp.setattr(work, '_join', half)
    elif at == 'halted':  # 붙이는 도중 서버가 꺼졌다
        mp.setattr(work, '_join', lambda job: (setattr(rig.eng, 'stopping', True), real_join(job))[1])
    elif at in ('before_rename', 'video_only'):
        mp.setattr(os, 'rename', rename)
    elif at == 'before_commit':
        mp.setattr(rig.store, 'finish_past_job', die)
    elif at == 'after_commit':
        mp.setattr(pastwork, '_drop', die)
    elif at == 'folder_renamed':
        mp.setattr(shutil, 'rmtree', rmtree)
    elif at == 'commit_lost':
        mp.setattr(rig.store, 'finish_past_job', finish)
    elif at == 'all_commits_lost':
        snapshot()

    async def first():
        job = rig.get(jid)
        if at in ('halted', 'commit_lost', 'all_commits_lost'):
            await work._assemble(job, 'past_done')
        else:
            with pytest.raises(Killed):
                await work._assemble(job, 'past_done')

    asyncio.run(first())
    mp.undo()
    rig.monkeypatch.setattr(registry.get('youtube'), 'allowed_hosts', lambda cfg: ('127.0.0.1',))
    # 죽은 자리의 모습
    assert folder.exists() == (at not in ('folder_renamed', 'commit_lost', 'all_commits_lost'))
    assert part.exists() == (at in ('video_only', 'before_commit', 'after_commit', 'folder_renamed', 'commit_lost',
                                     'all_commits_lost'))
    assert audio.exists() == (part.exists() and at != 'video_only')
    assert Path(work_dir(rig.get(jid), 'gone')).exists() == (at == 'folder_renamed')
    if at.endswith('commit_lost') or at == 'all_commits_lost':  # 전원이 나가 마지막 커밋이 사라졌다
        assert rig.get(jid)['status'] == 'done'
        rig.store.close()
        for suffix in ('', '-wal', '-shm'):
            Path(str(rig.h.cfg.db_path) + suffix).unlink(missing_ok=True)
        shutil.copy(snap, rig.h.cfg.db_path)
        rig.store = rig.h.store = st.Store(rig.h.cfg.db_path, rig.h.root, rig.h.cfg.telegram_path)
        assert rig.get(jid)['status'] == ('assembling' if at == 'commit_lost' else 'queued') and rig.past_sessions() == []

    rig.boot()

    async def again():
        await rig.eng.recover()  # 지난 부분의 복구가 `.part` 검사와 마무리 예약보다 먼저 돈다
        known = rig.store.known_part_paths()
        for p in rig.folder.glob('*.part'):
            assert str(p) in known or str(p)[:-len('.audio.part')] + '.part' in known, p
        return await rig.ended(jid)

    job = asyncio.run(again())
    [s] = rig.past_sessions()
    assert job['session_id'] == s['id']
    assert (job['status'], job['reason']) == (('gave_up', 'interrupted') if at == 'all_commits_lost' else ('done', 'past_done'))
    assert part.read_bytes() == body('v', 60, 300) and audio.read_bytes() == body('a', 60, 300)
    assert (s['first_seq'], s['last_seq'], s['bytes'], s['finalize_status']) == (60, 299, len(body('v', 60, 300)) * 2, 'pending')
    assert s['first_media_time'] == '2026-01-01T04:40:00+00:00' and s['started_at'] == '2026-01-01T07:00:00.000+00:00'
    assert sorted(p.name for p in rig.folder.iterdir()) == ['.work', audio.name, part.name]
    assert list((rig.folder / '.work').iterdir()) == []
    rig.eng.schedule_finalize.assert_called_once_with(s['id'])
    assert not rig.events('recover_orphan')
    # 한 번 더 떠도 그대로다
    rig.boot()
    asyncio.run(rig.eng.recover())
    assert [x['id'] for x in rig.past_sessions()] == [s['id']] and part.read_bytes() == body('v', 60, 300)


def test_join_uses_only_the_chunks_joined_to_the_recording_and_whole(rig):
    """실시간 녹화에 이어진 덩어리만 붙인다. 크기가 적어 둔 것과 다른 덩어리와 그 아래는 쓰지 않는다."""
    jid = rig.job()
    folder = rig.chunks(jid, 0, per=60)
    shutil.rmtree(folder / 'c-120-179')  # 여기서 끊긴다
    with open(folder / 'c-180-239' / 'a', 'ab') as f:
        f.write(b'x')  # 깨진 덩어리
    job = asyncio.run(rig.work._assemble(rig.get(jid), 'user_stop')) or rig.get(jid)
    [s] = rig.past_sessions()
    assert (job['status'], job['reason'], s['first_seq'], s['last_seq']) == ('stopped', 'user_stop', 240, 299)
    assert Path(s['part_path']).read_bytes() == body('v', 240, 300)
    assert not folder.exists()


def test_join_failure_keeps_the_chunks_and_is_tried_again(rig):
    """붙이지 못하면(디스크가 참) 덩어리를 그대로 두고 조금 뒤 다시 붙인다."""
    jid = rig.job(start=180)
    folder = rig.chunks(jid, 180)
    rig.live()
    real = os.fsync
    rig.monkeypatch.setattr(os, 'fsync', Mock(side_effect=OSError(28, 'No space left on device')))

    async def main():
        await rig.until(lambda: rig.get(jid)['next_try_at'] and not rig.work.busy, '붙이기 실패')
        job = rig.get(jid)
        assert (job['status'], job['reason'], job['next_try_at']) == ('assembling', 'past_done', iso(rig.clock + 60))
        assert (folder / 'c-180-299' / 'v').exists() and rig.past_sessions() == []
        rig.monkeypatch.setattr(os, 'fsync', real)
        for _ in range(3):
            await rig.work.tick()
        assert rig.get(jid)['status'] == 'assembling' and not rig.work.busy
        rig.clock += 60
        return await rig.ended(jid)

    job = asyncio.run(main())
    [s] = rig.past_sessions()
    assert (job['status'], s['first_seq'], rig.runs()) == ('done', 180, [])
    assert len([e for e in rig.events('past_retry') if e['reason'] == 'join_failed']) == 1


@pytest.mark.parametrize('case', ['resumed', 'offline', 'unknown'])
def test_shutdown_leaves_the_job_queued_and_the_next_start_goes_on(rig, case):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'hang': True}, {}])

    async def first():
        await rig.until(lambda: rig.get(jid)['low'] == 180 and rig.get(jid)['status'] == 'running', '첫 덩어리')
        pid = rig.get(jid)['pid']
        rig.eng.stopping = True  # 실시간 녹화와 같은 표시를 보고 같은 유예로 끝난다
        await rig.work.close()
        assert not alive(pid) and not rig.work.busy
        return rig.get(jid)

    job = asyncio.run(first())
    assert (job['status'], job['pid'], job['low'], job['session_id']) == ('queued', None, 180, None)
    assert (Path(work_dir(job)) / 'c-180-299' / 'v').exists() and rig.past_sessions() == []
    rig.boot()
    assert rig.work.sources == {}

    async def second():
        await rig.eng.recover()
        if case == 'resumed':  # 같은 방송을 다시 녹화하면 그 주소로 이어 받는다
            rig.live()
            rig.work.sources[('youtube', LIVE)] = Source(RENEWED, None)
        elif case == 'offline':  # 방송이 끝난 것을 확인했다. 주소가 없으므로 받은 것으로 끝낸다
            rig.offline()
        else:  # 확인하지 못한 채로는 기한까지 기다린다
            rig.live(in_broadcast=False, recording=False, last_live=None, last_live_id=None)
            for _ in range(3):
                await rig.work.tick()
            rig.live(in_broadcast=False, recording=False)  # 같은 방송이 보였지만 아직 녹화를 시작하지 않았다
            for _ in range(3):
                await rig.work.tick()
            assert (rig.get(jid)['status'], rig.get(jid)['deadline_at'], rig.work.busy) == ('queued', iso(rig.clock + 900), {})
            rig.clock += 900
        return await rig.ended(jid)

    done = asyncio.run(second())
    [s] = rig.past_sessions()
    first_seq = 0 if case == 'resumed' else 180
    assert (done['status'], done['reason']) == {'resumed': ('done', 'past_done'), 'offline': ('gave_up', 'no_source'),
                                                'unknown': ('gave_up', 'deadline')}[case]
    assert s['first_seq'] == first_seq and Path(s['part_path']).read_bytes() == body('v', first_seq, 300)
    assert s['started_at'] == job['started_at']  # 처음 받기 시작한 때
    assert len(rig.runs()) == (2 if case == 'resumed' else 1)
    if case == 'resumed':
        assert rig.runs()[1]['job']['master_url'] == RENEWED
    rig.leak_free()


def test_orphan_receiver_is_reaped_by_pid_only_if_it_is_ours(rig):
    """지난 실행이 남긴 수신기는 적어 둔 pid로 끝낸다. 명령이 다르거나 일을 시작하기 전부터 돌던 프로세스는 건드리지 않는다."""
    rig.plan([{'chunks': 0, 'hang': True}])
    cmd = list(rig.h.cfg.receiver_cmd)
    procs = []
    try:
        long_ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()  # 일은 여러 번 다시 뜬다
        for i, (command, started) in enumerate([(cmd, long_ago), (['sleep', '30'], st.now_iso()),
                                                (cmd, (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())]):
            jid = rig.job(f'live-{i}')
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, start_new_session=True)
            procs.append(proc)
            if command is cmd:
                proc.stdin.write(json.dumps(dict(folder=work_dir(rig.get(jid)), stop=300, start=0, chunk_seconds=600,
                                                 segment_seconds=D)).encode())
                proc.stdin.close()
            rig.store.update_past_job(jid, status='running', pid=proc.pid, started_at=started)
        for _ in range(200):
            if len(rig.runs()) == 2:
                break
            time.sleep(0.02)
        assert len(rig.runs()) == 2, '수신기 둘이 떠야 한다'
        rig.boot()
        reaper = threading.Thread(target=procs[0].wait)  # 시험의 자식이라 거둬 줘야 끝난 것으로 보인다
        reaper.start()
        asyncio.run(rig.eng.recover())
        reaper.join(timeout=5)
        assert procs[0].returncode is not None
        assert procs[1].poll() is None and procs[2].poll() is None
        assert [(j['status'], j['pid']) for j in rig.store.past_jobs()] == [('queued', None)] * 3
    finally:
        for proc in procs:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


# ---- 4. 멈추는 길과 보호 ----

@pytest.mark.parametrize('how', ['stop_past', 'manual_stop', 'remove', 'platform_off', 'link_forbidden'])
def test_every_way_to_stop_ends_the_receiver_and_the_job(rig, how):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'hang': True}])

    async def main():
        await rig.until(lambda: rig.get(jid)['low'] == 180 and rig.get(jid)['status'] == 'running', '첫 덩어리')
        pid = rig.get(jid)['pid']
        assert alive(pid) and rig.store.past_hold('youtube', YT, LIVE)
        if how == 'stop_past':  # 방송이 끝난 뒤의 "그만 받기"
            rig.offline()
            assert await rig.eng.stop_past('youtube', YT) == '그만 받기 요청함'
        elif how == 'manual_stop':  # 녹화 중지
            assert await rig.eng.manual_stop(YT, 'youtube') == '중지 요청함'
            assert rig.eng.workers[('youtube', YT)].stop_requested
        elif how == 'remove':
            assert await rig.eng.remove_channel(YT, 'youtube') == '삭제함'
            assert rig.get(jid)['status'] == 'stopped' and not alive(pid), '삭제는 다 끝난 뒤에 돌아온다'
        elif how == 'platform_off':
            rig.store.set_platform_enabled('youtube', False)
        else:
            rig.eng.link_allows_recording = lambda: False
            for _ in range(3):  # 끄기를 눌렀다가 거부되는 잠깐에는 끝내지 않는다
                await rig.work.tick()
            rig.clock += 9
            rig.eng.link_allows_recording = lambda: True
            await rig.work.tick()
            rig.eng.link_allows_recording = lambda: False
            await rig.work.tick()
            rig.clock += 9
            await rig.work.tick()
            assert not rig.work.halts and alive(pid)
            rig.clock += 1
        job = await rig.ended(jid)
        assert not alive(pid)
        return job

    job = asyncio.run(main())
    reason = {'stop_past': 'user_stop', 'manual_stop': 'user_stop', 'remove': 'channel_removed'}.get(how, how)
    assert (job['status'], job['reason'], job['pid'], len(rig.runs())) == ('stopped', reason, None, 1)
    assert not Path(work_dir(job)).exists()
    if how == 'remove':  # 붙이지 않고 지운다
        assert rig.past_sessions() == [] and job['session_id'] is None and rig.store.get_channel(YT, 'youtube') is None
        assert not list(rig.folder.glob('*.part'))
    else:  # 새로 받지 않고 받은 것으로 붙인다
        [s] = rig.past_sessions()
        assert (s['first_seq'], s['end_detail']) == (180, reason) and Path(s['part_path']).read_bytes() == body('v', 180, 300)
        rig.eng.schedule_finalize.assert_called_once_with(s['id'])
        assert asyncio.run(rig.eng.stop_past('youtube', YT)) == '받는 중이 아님'
        # 마무리가 끝날 때까지는 이 방송을 합치지 않는다
        assert rig.store.past_hold('youtube', YT, LIVE)
        rig.store.update_session(s['id'], finalize_status='done')
        assert not rig.store.past_hold('youtube', YT, LIVE)
    assert rig.eng.past_state('youtube', YT) is None
    rig.leak_free()


@pytest.mark.parametrize('how', ['stop_past', 'remove'])
def test_stopping_a_job_that_is_not_running(rig, how):
    """기다리는 일도 끝난 상태로 간다. 중지는 받아 둔 것을 붙이고, 채널 삭제는 지운다."""
    jid, empty = rig.job(), rig.job('never-started')
    folder = rig.chunks(jid, 180)
    rig.live(recording=False, in_broadcast=False)
    rig.work.pause['youtube'] = rig.clock + 10 ** 6
    assert rig.eng.past_state('youtube', YT) == dict(status='queued', reason=None, done_seconds=600.0, total_seconds=1500.0,
                                                    live_id=LIVE)

    async def main():
        if how == 'stop_past':
            await rig.eng.stop_past('youtube', YT)
        else:
            await rig.eng.remove_channel(YT, 'youtube')
        return [await rig.ended(j) for j in (jid, empty)]

    job, other = asyncio.run(main())
    assert rig.runs() == [] and not folder.exists()
    assert (other['status'], other['session_id']) == ('stopped', None)
    assert [s['first_seq'] for s in rig.past_sessions()] == ([180] if how == 'stop_past' else [])
    assert job['reason'] == ('user_stop' if how == 'stop_past' else 'channel_removed')


def test_join_failure_after_a_stop_request_also_waits(rig):
    """그만 받기를 누른 일도 붙이지 못하면 쉬지 않고 되풀이하지 않는다(디스크가 찼을 때 계속 쓰지 않게)."""
    jid = rig.job()
    rig.chunks(jid, 180)
    rig.live()
    joins, real = [], rig.work._join

    def join(job):
        joins.append(job['id'])
        if len(joins) == 1:
            raise OSError(28, 'No space left on device')
        return real(job)

    rig.work._join = join

    async def main():
        await rig.eng.stop_past('youtube', YT)
        await rig.until(lambda: joins and not rig.work.busy, '붙이기 실패')
        for _ in range(5):
            await rig.work.tick()
            await asyncio.sleep(0.01)
        assert len(joins) == 1 and rig.get(jid)['status'] == 'assembling'
        rig.clock += 60
        return await rig.ended(jid)

    job = asyncio.run(main())
    assert (job['status'], job['reason'], len(joins), len(rig.past_sessions())) == ('stopped', 'user_stop', 2, 1)


@pytest.mark.parametrize('reason, told', [('deadline', True), ('receiver_died', True), ('user_stop', False), ('past_done', False)])
def test_giving_up_is_told_once_and_a_stop_is_not(rig, reason, told):
    jid = rig.job()
    rig.chunks(jid, 0 if reason == 'past_done' else 180)
    rig.live()
    rig.eng.notifier = Mock()
    rig.work.asks[jid] = reason
    assert asyncio.run(rig.ended(jid))['reason'] == reason
    [s] = rig.past_sessions()
    assert (s['note'] is None) == (reason == 'past_done') and reason not in (s['note'] or '')
    if not told:
        return rig.eng.notifier.notify.assert_not_called()
    [call] = rig.eng.notifier.notify.call_args_list
    _, event, key, name, text, file = call.args
    assert (event, key, name, file) == ('abnormal_end', f'{YT}:past', rig.ch.name, f'{LIVE}.mp4')
    assert text.startswith('지난 부분을 처음까지 받지 못했습니다: ') and '(0.2/0.4시간)' in text and reason not in text


def test_channel_removed_while_checking_the_disk_starts_no_receiver(rig):
    jid = rig.job()
    folder = rig.chunks(jid, 180)
    rig.live()
    room = rig.work._room

    async def slow(job):
        await rig.eng.past.remove('youtube', YT)
        return await room(job)

    rig.work._room = slow

    async def main():
        await rig.work.tick()
        assert not rig.work.busy
        return rig.get(jid)

    job = asyncio.run(main())
    assert (job['status'], job['reason']) == ('stopped', 'channel_removed')
    assert rig.runs() == [] and not folder.exists() and rig.past_sessions() == []


def test_turning_the_setting_off_only_blocks_new_jobs(rig):
    jid = rig.job()
    rig.live()
    rig.plan([{'chunks': 1, 'hang': True}, {}])

    async def main():
        await rig.until(lambda: rig.get(jid)['low'] == 180 and rig.get(jid)['status'] == 'running', '첫 덩어리')
        rig.store.set_settings({'past_start_hours': 0})
        for _ in range(5):
            await rig.work.tick()
            await asyncio.sleep(0.02)
        assert rig.get(jid)['status'] == 'running' and alive(rig.get(jid)['pid'])
        rig.work.give_way('youtube')  # 도는 일은 계속 양보하고 이어 받는다
        await rig.until(lambda: rig.get(jid)['status'] == 'waiting', '양보')
        rig.clock += 61
        return await rig.ended(jid)

    assert asyncio.run(main())['status'] == 'done'
    # 꺼진 뒤의 녹화는 주소를 알리지 않고 새 일도 만들지 않는다. 다만 받는 일이 남아 있는 동안에는 양보할 일을 알린다
    jid2 = rig.job('still-going')
    rig.work.active.add('youtube')
    rig.work.sources.clear()
    jobs = record(rig, [START, progress(behind=13)], live_id='new-live')
    assert set(jobs[0]) == A_JOB_KEYS and rig.work.sources == {} and rig.work.pause == {'youtube': rig.clock + 60}
    assert [j['id'] for j in rig.store.past_jobs()] == [jid, jid2]


def test_periodic_check_does_not_quarantine_the_work_folder(rig):
    rig.store.set_settings({'dotdir_quarantine_enabled': True})
    jid = rig.job()
    rig.chunks(jid, 180)
    (rig.folder / '.strange').mkdir()
    runner = MaintenanceRunner(rig.h.cfg, rig.store, busy_dirs_provider=rig.eng._busy_channel_dirs)
    assert runner.run_once()['quarantined'] == 0  # 받는 일이 있는 채널 폴더는 훑지 않는다
    rig.store.finish_past_job(jid, 'stopped', 'user_stop')
    assert rig.eng._busy_channel_dirs() == set() and work_dir(rig.get(jid)) not in rig.eng.locked_paths()
    assert runner.run_once()['quarantined'] == 1  # 끝난 뒤에도 `.work` 아래는 그대로 둔다
    assert (Path(work_dir(rig.get(jid))) / 'c-180-299' / 'v').exists() and not (rig.folder / '.strange').exists()


def test_the_loop_runs_jobs_by_itself_and_sleeps_when_there_is_none(rig):
    reads = Mock(wraps=rig.store.past_jobs)
    rig.monkeypatch.setattr(rig.store, 'past_jobs', reads)

    async def main():
        rig.work.start()
        await asyncio.sleep(0.2)
        assert reads.call_count == 1, '일이 없으면 저장소를 다시 읽지 않는다'
        rig.live()
        jid = rig.job()
        rig.work.active.add('youtube')  # 일을 만든 쪽이 하는 일: 적어 두고 깨운다
        rig.work.wake()
        for _ in range(200):
            await asyncio.sleep(0.02)
            if rig.get(jid)['status'] in st.PAST_ENDED and not rig.work.busy:
                break
        await asyncio.sleep(0.1)
        settled = reads.call_count
        await asyncio.sleep(0.2)
        assert reads.call_count == settled, '끝난 뒤에도 다시 잔다'
        rig.eng.stopping = True
        await rig.work.close()
        return rig.get(jid)

    job = asyncio.run(main())
    [s] = rig.past_sessions()
    assert (job['status'], s['first_seq'], s['last_seq']) == ('done', 0, 299)


def test_the_real_receiver_takes_the_job_and_its_failure_is_retried(rig):
    """실제 수신기 명령이 이 작업 형식을 받아 past 모드로 돈다. 닿지 않는 주소라 연결 실패로 끝나고 다시 받기로 넘어간다."""
    jid = rig.job()
    rig.live()
    rig.eng.cfg = dataclasses.replace(rig.h.cfg, receiver_cmd=(sys.executable, '-m', 'live_recorder.recording.receiver'))

    async def main():
        return await rig.until(lambda: rig.get(jid)['status'] == 'waiting' and not rig.work.busy and rig.get(jid), '수신기가 끝남',
                               timeout=20)

    job = asyncio.run(main())
    assert (job['reason'], job['tries'], job['low'], job['pid']) == ('past_net', 1, 300, None)
    assert job['started_at'] and rig.runs() == []
    assert '지난 부분 받기 종료: code=4 reason=past_net low=300' in rig.log_text()  # 수신기가 스스로 밝힌 까닭이다
    assert Path(work_dir(job)).is_dir() and not list(Path(work_dir(job)).iterdir())
    rig.leak_free()


@pytest.mark.parametrize('target', ['list', 'stat'])
def test_join_read_error_keeps_chunks(rig, monkeypatch, target):
    jid = rig.job()
    folder = rig.chunks(jid, 0)
    if target == 'list':
        monkeypatch.setattr(pastwork, 'confirmed', Mock(side_effect=OSError(5, 'I/O error')))
    else:
        real = os.path.getsize

        def size(path):
            if Path(path) == folder / 'c-60-179' / 'v':
                raise OSError(5, 'I/O error')
            return real(path)

        monkeypatch.setattr(os.path, 'getsize', size)
    asyncio.run(rig.work._assemble(rig.get(jid), 'past_done'))
    job = rig.get(jid)
    assert (job['status'], job['next_try_at']) == ('assembling', iso(rig.clock + 60))
    assert not rig.past_sessions() and (folder / 'c-60-179' / 'v').read_bytes() == body('v', 60, 180)


@pytest.mark.parametrize('first', [180, 300])
def test_missing_chunks_are_not_done(rig, first):
    jid = rig.job()
    if first < 300:
        rig.chunks(jid, first)
    rig.eng.notifier = Mock()
    asyncio.run(rig.work._assemble(rig.get(jid), 'past_done'))
    job = rig.get(jid)
    assert (job['status'], job['reason']) == ('gave_up', 'chunk_broken')
    assert [s['first_seq'] for s in rig.past_sessions()] == ([180] if first < 300 else [])
    rig.eng.notifier.notify.assert_called_once()


def test_stale_remove_keeps_registered_parts(rig):
    jid = rig.job()
    rig.chunks(jid, 0)
    stale = rig.get(jid)

    async def main():
        await rig.work._assemble(stale, 'past_done')
        await rig.work._discard(stale)

    asyncio.run(main())
    part = Path(stale['part_path'])
    assert part.read_bytes() == body('v', 0, 300)
    assert naming.audio_part(part).read_bytes() == body('a', 0, 300)
    assert rig.get(jid)['session_id'] == rig.past_sessions()[0]['id']


def test_interrupted_discard_stays_removed(rig, monkeypatch):
    jid = rig.job()
    folder = rig.chunks(jid, 180)
    with monkeypatch.context() as mp:
        mp.setattr(shutil, 'rmtree', Mock(side_effect=Killed))
        with pytest.raises(Killed):
            asyncio.run(rig.work._discard(rig.get(jid)))
    assert rig.get(jid)['reason'] == pastwork.REMOVE
    rig.boot()
    asyncio.run(rig.work.recover())
    assert asyncio.run(rig.ended(jid))['reason'] == pastwork.REMOVE
    assert not folder.exists() and not rig.past_sessions()


def test_discard_killed_after_the_folder_is_gone_deletes_the_parts_too(rig, monkeypatch):
    """받는 폴더까지 지우고 꺼졌다. 남은 원본을 등록하지 않고 마저 지운다."""
    jid = rig.job()
    rig.chunks(jid, 180)
    part = Path(rig.get(jid)['part_path'])
    parts = [part, naming.audio_part(part)]
    for path in parts:
        path.write_bytes(b'moved')
    with monkeypatch.context() as mp:
        mp.setattr(pastwork, '_unlink', Mock(side_effect=Killed))
        with pytest.raises(Killed):
            asyncio.run(rig.work._discard(rig.get(jid)))
    assert not Path(work_dir(rig.get(jid))).exists() and all(p.exists() for p in parts)
    rig.boot()
    asyncio.run(rig.work.recover())
    assert asyncio.run(rig.ended(jid))['reason'] == pastwork.REMOVE
    assert not rig.past_sessions() and not any(p.exists() for p in parts)


def test_same_id_other_database_keeps_both_folders(rig):
    jid = rig.job()
    job = rig.get(jid)
    rig.store.finish_past_job(jid, 'stopped', 'user_stop')
    for prefix in ('past', 'gone'):
        other = Path(work_dir(dict(job, created_at='2000-01-01T00:00:00+00:00'), prefix))
        other.mkdir(parents=True)
        (other / 'v').write_bytes(b'other')
        asyncio.run(rig.work.recover())
        assert (other / 'v').read_bytes() == b'other'
        assert work_dir(job, prefix) != work_dir(dict(job, live_id='another'), prefix)


@pytest.mark.parametrize('low', [60, None])
def test_room_after_restart_counts_confirmed_bytes(rig, low):
    jid = rig.job()
    rig.chunks(jid, 60)
    rig.store.update_past_job(jid, low=low)  # 덩어리 확정 뒤 보고를 받기 전에 꺼질 수 있다
    rig.boot()
    asyncio.run(rig.work.recover())
    got = len(body('v', 60, 300)) * 2
    rig.free = 2 * rig.store.get_settings().min_free_bytes + got
    assert not asyncio.run(rig.work._room(rig.get(jid)))  # 남은 분량의 속도도 덩어리에서 구한다
    assert rig.work.sizes[jid] == got
    rig.free += got // 2  # 남은 60조각의 두 배
    assert asyncio.run(rig.work._room(rig.get(jid)))


def test_join_retry_frees_old_copy_and_reserves_live_space(rig):
    jid = rig.job()
    folder = rig.chunks(jid, 0)
    job = rig.get(jid)
    part = Path(job['part_path'])
    copies = [part, naming.audio_part(part), folder / 'out.v', folder / 'out.a']
    for path in copies:
        path.write_bytes(b'old')
    rig.free = rig.store.get_settings().min_free_bytes + 2 * len(body('v', 0, 300)) - 1
    asyncio.run(rig.work._assemble(job, 'past_done'))
    assert not any(path.exists() for path in copies)
    assert rig.get(jid)['next_try_at'] == iso(rig.clock + 60)
    assert (folder / 'c-180-299' / 'v').read_bytes() == body('v', 180, 300)
    rig.clock += 60
    rig.free += 1
    assert asyncio.run(rig.ended(jid))['status'] == 'done'
    assert part.read_bytes() == body('v', 0, 300)


def test_finish_syncs_only_its_transaction(rig):
    jid = rig.job()
    db = rig.store._db
    trace = []
    db.set_trace_callback(trace.append)
    try:
        with pytest.raises(st.StoreError):
            rig.store.finish_past_job(jid + 1, 'stopped', 'user_stop')
        assert db.execute('PRAGMA synchronous').fetchone()[0] == 1
        rig.store.finish_past_job(jid, 'stopped', 'user_stop')
        assert db.execute('PRAGMA synchronous').fetchone()[0] == 1
    finally:
        db.set_trace_callback(None)
    assert [q for q in trace if q.startswith(('BEGIN', 'COMMIT', 'ROLLBACK', 'PRAGMA synchronous='))] == [
        'PRAGMA synchronous=FULL', 'BEGIN IMMEDIATE', 'ROLLBACK', 'PRAGMA synchronous=1',
        'PRAGMA synchronous=FULL', 'BEGIN IMMEDIATE', 'COMMIT', 'PRAGMA synchronous=1']


@pytest.mark.parametrize('bad', ['low', 'empty_video', 'empty_audio', 'no_audio'])
def test_restore_incomplete_parts_keeps_files_unregistered(rig, bad):
    jid = rig.job(status='assembling', reason='past_done', low=None if bad == 'low' else 0)
    part = Path(rig.get(jid)['part_path'])
    audio = naming.audio_part(part)
    part.write_bytes(b'' if bad == 'empty_video' else b'v')
    if bad != 'no_audio':
        audio.write_bytes(b'' if bad == 'empty_audio' else b'a')
    before = {p: p.read_bytes() for p in rig.folder.glob('*.part')}
    rig.boot()
    rig.eng.notifier = Mock()
    asyncio.run(rig.eng.recover())
    job = rig.get(jid)
    assert (job['status'], job['reason'], job['session_id']) == ('gave_up', 'interrupted', None)
    assert not rig.past_sessions() and rig.events('recover_orphan')
    assert {p: p.read_bytes() for p in rig.folder.glob('*.part')} == before
    rig.eng.schedule_finalize.assert_not_called()


def test_stop_while_creating_job(rig, monkeypatch):
    watch = rig.work.watch
    create = pastwork.Watch._create

    def remember(worker, *args):
        rig.eng.workers[('youtube', YT)] = worker
        return watch(worker, *args)

    async def stop_then_create(w, *args):
        await rig.eng.manual_stop(YT, 'youtube')
        return await create(w, *args)

    monkeypatch.setattr(rig.work, 'watch', remember)
    monkeypatch.setattr(pastwork.Watch, '_create', stop_then_create)
    record(rig, [START, progress()])
    [job] = rig.store.past_jobs()
    assert rig.work.asks == {job['id']: 'user_stop'}
    assert asyncio.run(rig.ended(job['id']))['status'] == 'stopped'
    assert not rig.runs()


def test_failed_notice_does_not_skip_finalize(rig, monkeypatch):
    jid = rig.job()
    rig.chunks(jid, 180)
    monkeypatch.setattr(rig.store, 'get_channel', Mock(side_effect=sqlite3.OperationalError('read error')))
    asyncio.run(rig.work._assemble(rig.get(jid), 'deadline'))
    [s] = rig.past_sessions()
    rig.eng.schedule_finalize.assert_called_once_with(s['id'])
    assert rig.events('past_exception') and rig.get(jid)['status'] == 'gave_up'


def test_finalize_scheduled_before_cleanup(rig, monkeypatch):
    jid = rig.job()
    rig.chunks(jid, 0)
    monkeypatch.setattr(pastwork, '_drop', Mock(side_effect=Killed))
    with pytest.raises(Killed):
        asyncio.run(rig.work._assemble(rig.get(jid), 'past_done'))
    rig.eng.schedule_finalize.assert_called_once_with(rig.get(jid)['session_id'])


@pytest.mark.parametrize('reason', ['user_stop', 'channel_removed'])
def test_database_full_waits_even_if_retry_write_fails(rig, monkeypatch, reason):
    jid = rig.job()
    folder = rig.chunks(jid, 180)
    rig.work.asks[jid] = reason
    write = Mock(side_effect=sqlite3.OperationalError('disk full'))

    async def main():
        with monkeypatch.context() as mp:
            mp.setattr(rig.store, 'update_past_job', write)
            await rig.work.tick()
            await asyncio.gather(*rig.work.busy.values())
            assert write.call_count == 2 and folder.exists()
            rig.clock += 59
            await rig.work.tick()
            assert not rig.work.busy and write.call_count == 2
            await rig.work.remove('youtube', YT)  # 채널 삭제가 직접 불러도 쉬는 동안에는 되풀이하지 않는다
            assert not rig.work.busy and write.call_count == 2
            rig.work.asks[jid] = reason
        rig.clock += 1
        return await rig.ended(jid)

    assert asyncio.run(main())['reason'] == reason
    assert not rig.work.retry_at and not folder.exists()
