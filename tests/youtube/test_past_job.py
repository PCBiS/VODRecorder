"""수신기 입출력만 대신하고 실제 세션과 다음 작업을 본다."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import CHANNEL, Harness, fast_timings
from live_recorder.core.config import ConfigError, Settings
from live_recorder.platforms import base, registry
from live_recorder.recording.engine import ChannelWorker
from live_recorder.recording.pastwork import PastWork
from live_recorder.web.routes.channels import platform_info


def test_setting():
    assert Settings().past_fill_seconds == 0
    for value in (0, 1, 3600):
        assert Settings.validate('past_fill_seconds', value) == value
    for value in (-1, 3601):
        with pytest.raises(ConfigError):
            Settings.validate('past_fill_seconds', value)
    assert Settings().past_start_hours == 0
    assert [Settings.validate('past_start_hours', v) for v in (0, 24)] == [0, 24]
    for value in (-1, 25, 1.5):
        with pytest.raises(ConfigError):
            Settings.validate('past_start_hours', value)
    for name in ('chzzk', 'youtube', 'cime'):
        assert bool(platform_info(registry.get(name))['features'].get('past_segments')) == (name == 'youtube')


@pytest.mark.parametrize('case', ['disconnect', 'endlist', 'restart', 'old', 'empty', 'disabled', 'chzzk', 'cime'])
def test_jobs(tmp_path, monkeypatch, case):
    platform = case if case in ('chzzk', 'cime') else 'youtube'
    channel = {'chzzk': CHANNEL, 'cime': '123', 'youtube': 'UCabcdefghijklmnopqrstuv'}[platform]
    master = 'http://127.0.0.1/master'
    h = Harness(tmp_path, Mock(base=master), ('', ''))
    ch = h.add_channel(channel, platform=platform)
    if case != 'disabled':
        h.store.set_settings({'past_fill_seconds': 3600}, past_fill_agree=True)
    eng = Mock(store=h.store, stopping=False, cfg=h.cfg, t=fast_timings(endlist_wait_override=0),
               suppress={}, load_credentials=AsyncMock(return_value={}))
    eng.client_for.return_value.playback = AsyncMock(return_value=base.Playback(master, 'live'))
    eng.disk_free.return_value = 10**12
    eng.past = PastWork(eng)  # 꺼져 있으면 아무것도 지켜보지 않는다
    worker = ChannelWorker(eng, platform, channel)
    monkeypatch.setattr(worker.platform, 'allowed_hosts', lambda cfg: ('127.0.0.1',))
    info = base.LiveInfo('1', '방송', '', False, '', '', None)
    worker.stabilize = AsyncMock(return_value=info)
    worker.sleep = AsyncMock()
    online, offline = base.CheckResult(base.Verdict.LIVE, info), base.CheckResult(base.Verdict.OFFLINE)
    checks = {'disconnect': [online, offline], 'empty': [online, online, offline],
              'endlist': [offline, offline]}.get(case, [offline])
    worker.check_live = AsyncMock(side_effect=checks)
    when = '2026-01-01T00:00:05+00:00'
    if case in ('restart', 'old', 'disabled', 'chzzk', 'cime'):
        fields = {} if case == 'old' else {'last_seq': 0}
        h.store.create_session(platform=platform, channel_id=channel, live_id='1', bytes=1, last_media_time=when,
                               end_reason='server_shutdown', ended_at=when, **fields)
    jobs = []
    saved = Mock(wraps=h.store.update_session)
    monkeypatch.setattr(h.store, 'update_session', saved)

    async def spawn(*args, **kw):
        rc = 1 if case in ('disconnect', 'empty') else 0
        proc = Mock(pid=123, returncode=rc, wait=AsyncMock(return_value=rc))
        proc.stdout, proc.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        proc.stderr.feed_eof()
        proc.stdin.drain = AsyncMock()

        def receive(raw):
            job = json.loads(raw)
            jobs.append(job)
            if not (case == 'empty' and len(jobs) == 2):
                Path(job['output']).write_bytes(b'G')
                for event, number in [('progress', 3), ('exit', 4)]:
                    ev = dict(event=event, code=rc, reason='endlist', bytes=1, last_media_time=when, last_seq=number, first_seq=2)
                    proc.stdout.feed_data(json.dumps(ev).encode() + b'\n')
            proc.stdout.feed_eof()

        proc.stdin.write = receive
        return proc

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)

    async def run():
        await worker.record_broadcast(ch, info, manual=False)
        if case == 'endlist':
            await worker.record_broadcast(ch, info, manual=False)

    asyncio.run(run())
    if case in ('chzzk', 'cime', 'disabled'):
        assert not any(k.startswith('past_') or k == 'last_seq' for k in jobs[0])
        return
    assert jobs[0]['past_fill_seconds'] == 3600
    assert jobs[-1]['start_after'] == when
    if case == 'empty':
        assert jobs[1]['last_seq'] == 4 and jobs[2].get('last_seq') is None
        assert 'past_fill_seconds' not in jobs[2]
    else:
        assert jobs[-1].get('last_seq') == {'restart': 0, 'old': None}.get(case, 4)
    assert any(c.kwargs.get('last_seq') == 3 and c.kwargs.get('last_media_time') == when for c in saved.call_args_list)
    assert any(c.kwargs.get('first_seq') == 2 and 'ended_at' not in c.kwargs for c in saved.call_args_list)
    assert h.store.last_session(channel, platform)['last_seq'] == 4
    assert h.store.last_session(channel, platform)['first_seq'] == 2
