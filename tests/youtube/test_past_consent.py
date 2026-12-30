"""켤 때마다 고지와 동의가 필요하다."""
import json
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import time

import pytest

from test_hub_forward import Hub, PortalTransport
from live_recorder.hub.peers import Peer
from live_recorder.core import link
from test_hub_gate import make_rig, setup_attached_env
from test_settings_tabs import browser_site, open_page  # noqa: F401
from test_web import Web
from live_recorder.splitmigrate.convert import _plan_settings


@pytest.fixture(params=['all', 'attached'])
def settings(tmp_path, monkeypatch, request):
    server = SimpleNamespace(base='http://127.0.0.1:9')
    if request.param == 'all':
        with Web(tmp_path, server, ('true', 'true')) as web:
            web.h.store.set_platform_enabled('youtube', True)
            web.login()
            yield lambda **data: web.call('PATCH', '/api/settings', json=data)
    else:
        env = setup_attached_env(monkeypatch, 'youtube')
        for rig in make_rig(tmp_path, server, ('true', 'true'), env, None, monkeypatch, [], platform='youtube'):
            peer = Peer('youtube', 'http', '127.0.0.1', 9, link.Secret.from_text(env))
            hub = Hub(tmp_path / 'hubside', {'youtube': peer}, transport=PortalTransport(rig.client)).start()
            try:
                time.sleep(max(0, rig.hub.earliest - time.time()))
                hub.login()
                hub.report('youtube')
                hub.store.choose('youtube', True)

                def patch(**data):
                    result = hub.request('PATCH', '/p/youtube/api/settings', [('Content-Type', 'application/json')],
                                         json.dumps(data).encode())
                    return SimpleNamespace(status_code=result.status, json=result.json)

                yield patch
            finally:
                hub.stop()


OPTIONS = [('past_fill', 'past_fill_seconds', 4, '끊긴-구간-메우기', 20), ('past_start', 'past_start_hours', 6, '방송-처음부터-녹화', 24)]


@pytest.mark.parametrize('name,key,lines,anchor,value', OPTIONS)
def test_consent(settings, name, key, lines, anchor, value):
    agree = name + '_agree'
    other = next(o for o in OPTIONS if o[0] != name)
    assert settings().json()['settings'][key] == 0
    for _ in range(2):
        for extra in ({}, {other[0] + '_agree': True}):  # 다른 기능의 동의로는 켜지지 않는다
            result = settings(**{key: value, 'rewind_seconds': 4, **extra})
            assert result.status_code == 409 and result.json()['setting'] == key
        notice = result.json()['notice']
        assert len(notice['lines']) == lines
        link = notice['url']
        root = Path(__file__).resolve().parents[2]
        manual = root / 'tools/public/overlay/docs/MANUAL.md'
        if not manual.exists():  # 내보낸 사본에서는 이 자리에 있다
            manual = root / 'docs/MANUAL.md'
        assert link.endswith('/docs/MANUAL.md#' + anchor)
        assert '### ' + link.split('#')[1].replace('-', ' ') + '\n' in manual.read_text()
        assert settings().json()['settings']['rewind_seconds'] == 3600
        assert settings(**{key: value, agree: 1}).status_code == 400
        assert settings(**{key: value, agree: True}).json()['settings'][key] == value
        assert settings(**{key: 2}).json()['settings'][key] == 2
        assert settings(delete_original=False).json()['settings'][key] == 2
        assert settings().json()['settings'][other[1]] == 0
        assert settings(**{key: 0}).json()['settings'][key] == 0


def test_split_off():
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE settings (key TEXT, value TEXT)')
        db.execute("INSERT INTO settings VALUES ('past_fill_seconds', '3600'), ('past_start_hours', '24')")
        plan = _plan_settings(db, ['youtube']).per_platform['youtube']
        assert plan['past_fill_seconds'] == plan['past_start_hours'] == '0'


@pytest.mark.parametrize('browser_site', [lambda h: h.store.set_platform_enabled('youtube', True)], indirect=True)
@pytest.mark.parametrize('name,key,lines,preset,length_value', [('past_fill', 'past_fill_seconds', 4, '3600', 70), ('past_start', 'past_start_hours', 6, '24', 5)])
def test_dialog(browser_site, name, key, lines, preset, length_value):
    page = open_page(browser_site, hash_='#settings/record')
    toggle = page.locator(f'[name={name}_enabled]')
    length = page.locator(f'[name={key}]')
    dialog = page.locator('dialog.notice-dialog')
    assert not toggle.is_checked() and length.is_disabled()
    for action in ('취소', 'Escape', '위험을 이해했고 켭니다'):
        toggle.click()
        dialog.wait_for()
        assert dialog.locator('li').count() == lines
        assert dialog.locator('button:focus').inner_text() == '취소'
        assert dialog.locator('a[rel~=noopener][target=_blank]').count() == 1
        if action == 'Escape':
            page.keyboard.press(action)
        else:
            dialog.get_by_role('button', name=action).click()
        dialog.wait_for(state='detached')
        if action != '위험을 이해했고 켭니다':
            assert not toggle.is_checked() and length.is_disabled()
    assert toggle.is_checked() and length.input_value() == preset
    length.fill(str(length_value))
    with page.expect_response(lambda r: r.url.endswith('/api/settings') and r.request.method == 'PATCH') as response:
        page.click('#settings-form button[type=submit]')
    assert response.value.json()['settings'][key] == length_value
    sent = response.value.request.post_data_json
    assert [k for k in sent if k.endswith('_agree')] == [name + '_agree'] and sent[name + '_agree'] is True
    toggle.click()
    assert length.is_disabled()
    toggle.click()
    dialog.wait_for()
    page.keyboard.press('Escape')
    dialog.wait_for(state='detached')
    assert not toggle.is_checked() and length.is_disabled()
    assert not page.errors
    page.context.close()


@pytest.mark.parametrize('name,key', [('past_fill', 'past_fill_seconds'), ('past_start', 'past_start_hours')])
def test_consent_logged_once_per_enable(tmp_path, caplog, name, key):
    from live_recorder.core import store

    db = store.Store(tmp_path / 'record.sqlite3', tmp_path)
    try:
        with caplog.at_level('INFO', logger='live_recorder.store'):
            for _ in range(2):
                with pytest.raises(store.PastFillConsentRequired):
                    db.set_settings({key: 1})
                db.set_settings({key: 20}, **{name + '_agree': True})
                db.set_settings({key: 10}, **{name + '_agree': True})
                db.set_settings({key: 0})
        assert sum(getattr(r, 'event', None) == name + '_consent' for r in caplog.records) == 2
    finally:
        db.close()
