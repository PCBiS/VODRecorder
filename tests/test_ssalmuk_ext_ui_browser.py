"""시청 화면 브라우저 시험(Playwright). 브라우저가 없으면 건너뛴다(test_settings_tabs와 같은 가드)."""

import json
import os
import threading

import pytest

from conftest import REPLAY_EXTENSIONS
from ssalmuk_fake_worker import FakeWorker
from ssalmuk_fixtures import NAME, fresh_watch_probe, make_queue  # noqa: F401
from test_settings_tabs import browser_site, open_page, until  # noqa: F401

CH = "9f" * 16


def enable(h):
    h.store.set_extra({"ext:enabled": list(REPLAY_EXTENSIONS) + [NAME]})


def view_only(h):
    enable(h)
    h.cfg.account_path.unlink()


@pytest.fixture
def worker(tmp_path, fresh_watch_probe):
    q = make_queue(tmp_path)
    fresh_watch_probe.setenv("SSALMUK_WORKER_QUEUE", str(q))
    fresh_watch_probe.setenv("SSALMUK_WORKER_TEST_NOMOUNT", "1")
    w = FakeWorker(q)
    w.hello()
    stop = threading.Event()

    def beat():
        while not stop.is_set():
            w.status()
            stop.wait(1.0)

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    yield w
    stop.set()
    t.join(5)
    w.close()


def requests_of(page, method, part):
    out = []
    page.on("request", lambda r: out.append(r) if r.method == method and part in r.url else None)
    return out


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_watch_tab_rest_and_refresh(worker, browser_site):
    page = open_page(browser_site)
    states = requests_of(page, "GET", "/api/watch/state")
    page.click('.tab[data-view="watch"]')
    page.wait_for_selector("#view-watch:not([hidden])")
    until(page, "document.getElementById('watch-state').textContent !== ''")
    n = len(states)
    page.wait_for_timeout(6000)  # 동기 API는 호출 중에만 사건을 받는다
    assert len(states) > n  # 5초마다 다시 읽는다
    until(page, "document.getElementById('watch-state').textContent === '동작 중'", timeout=15)
    page.click("#watch-rest-1")
    until(page, "!document.getElementById('watch-rest-banner').hidden")
    until(page, "document.getElementById('watch-badge').textContent === '쉼'")
    assert "쉬는 중입니다" in page.text_content("#watch-rest-text")
    page.click("#watch-rest-clear")
    until(page, "document.getElementById('watch-rest-banner').hidden")
    assert json.loads((worker.q / "busy.json").read_text())["user_hold"] is None
    assert page.errors == []


CH2 = "8e" * 16
CH3 = "7d" * 16


def tiny_png(w=32, h=18):
    import struct
    import zlib

    raw = b"".join(b"\x00" + b"\x20\x80\x40" * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def with_login_and_channels(h):
    """녹화기 치지직 로그인과 녹화 채널 둘(CH 자동 녹화, CH2 자동 녹화 꺼짐), CH의 마지막 그림."""
    from live_recorder.platforms import credentials as CR

    enable(h)
    CR.save(h.cfg, "chzzk", {n: f"SENTINELui{i}" + "q" * 20 for i, n in enumerate(CR.names("chzzk"))})
    h.add_channel(CH, "모으는채널", auto_record=True, platform="chzzk")
    h.add_channel(CH2, "꺼진채널", auto_record=False, platform="chzzk")
    shots = h.cfg.data_dir / "ext" / NAME / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    (shots / f"{CH}.png").write_bytes(tiny_png())
    # 받아 둔 팔로잉: 녹화 채널 둘(1순위 목록에 보임)과 팔로우만 하는 채널 하나
    import time as _t

    follows = [{"id": CH, "name": "모으는채널", "open": True}, {"id": CH2, "name": "꺼진채널", "open": False},
               {"id": CH3, "name": "팔로우만", "open": False}]
    (shots.parent / "followings.json").write_text(json.dumps({"at": "2026-12-11T23:00:00+09:00", "at_epoch": _t.time(),
                                                               "key": None, "list": follows}))


def watching(worker):
    import time as _t

    now = _t.time()
    worker.status_over.update({
        "current": CH, "current_name": "모으는채널", "watching": True, "session": {"minutes": 20},
        "hour": {"anchor": worker.iso(now - 25 * 60), "eta": worker.iso(now + 35 * 60)},
        "info": {"quality": {"height": 360, "mode": "lowest"}, "balance": 3410},
        "candidates": [{"id": CH, "live": True}], "accrual": {"state": "ok"},
        "cookie": {"present": True, "names": ["A", "B"]},
    })
    worker.events([worker.line("watch", ch=CH, amount=10, ts=worker.iso(now - 20 * 60)),
                   worker.line("watch", ch=CH, amount=10, ts=worker.iso(now - 10 * 60))])


def overflow(page):
    return page.evaluate("""() => {
      const n = document.querySelector('.expand');
      const parts = [n, ...n.querySelectorAll('.expand-side, .expand-kv, .expand-foot, .expand-media, .expand-board')];
      return parts.filter((x) => x.clientHeight && x.scrollHeight > x.clientHeight + 1)
        .map((x) => [x.className, x.scrollHeight, x.clientHeight]);
    }""")


@pytest.mark.parametrize("browser_site", [with_login_and_channels], indirect=True)
@pytest.mark.parametrize("size", [(1280, 900), (390, 844), (900, 560)])
def test_expand_watch_parts_fit_without_scroll(worker, browser_site, size):
    """시청 칸(게이지 판·5분 시간표·통나무 값·채널 그림)이 들어가도 창 안에 스크롤이 없다(넓은·좁은 화면)."""
    watching(worker)
    page = open_page(browser_site, width=size[0])
    page.set_viewport_size({"width": size[0], "height": size[1]})
    summaries = requests_of(page, "GET", f"/api/watch/channel/{CH}")
    card = f'#channel-list .card[data-channel="{CH}"]'
    page.wait_for_selector(card)
    until(page, f"document.querySelector('{card} .ext-badge') && document.querySelector('{card} .ext-badge').textContent === '통나무 모으는 중'",
          timeout=20)
    page.click(f"{card} .card-title")
    page.wait_for_selector(".expand")
    until(page, "document.querySelector('.expand .watch-ring') && document.querySelectorAll('.expand .watch-slots i.on').length >= 1",
          timeout=15)
    until(page, "(() => { const i = document.querySelector('.expand .watch-expand-shot'); return i && i.complete && i.naturalWidth > 0; })()")
    page.wait_for_timeout(400)
    assert overflow(page) == []
    info = page.evaluate("""() => {
      const n = document.querySelector('.expand');
      return { cells: [...n.querySelectorAll('.expand-cell')].filter((x) => x.offsetParent).map((x) => x.dataset.key),
               pill: n.querySelector('.watch-pill').textContent, caption: n.querySelector('.expand-bl .expand-tag').textContent,
               action: n.querySelector('.expand-action button') ? n.querySelector('.expand-action button').textContent : null };
    }""")
    if size[0] >= 760 and size[1] >= 800:
        assert info["cells"] == ["today", "balance", "bytes", "accrual"]
    assert info["pill"] == "모으는 중" and info["caption"].startswith("시청 화면")
    assert info["action"] and info["action"].startswith("새로 가져오기")
    n = len(summaries)
    page.wait_for_timeout(5600)
    assert len(summaries) > n  # 창이 열린 동안 5초마다
    page.keyboard.press("Escape")
    until(page, "!document.querySelector('.expand')")
    n = len(summaries)
    page.wait_for_timeout(5600)
    assert len(summaries) == n  # 닫으면 멈춘다
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [with_login_and_channels], indirect=True)
def test_expand_queued_shows_today_only(worker, browser_site):
    """DESIGN 9.2a. 대기 = 게이지 자리에 "대기 n순위 · 지금은 X 시청 중", 통나무 값은 오늘 받은 것만."""
    import time as _t

    now = _t.time()
    worker.status_over.update({
        "current": CH2, "current_name": "꺼진채널", "watching": True, "session": {"minutes": 5},
        "hour": {"anchor": worker.iso(now - 5 * 60), "eta": worker.iso(now + 55 * 60)},
        "info": {"quality": {"height": 360, "mode": "lowest"}, "balance": 3410},
        "candidates": [{"id": CH2, "live": True}, {"id": CH, "live": True, "balance": 100}],
        "cookie": {"present": True, "names": ["A", "B"]},
    })
    page = open_page(browser_site, width=1280)
    page.set_viewport_size({"width": 1280, "height": 900})
    card = f'#channel-list .card[data-channel="{CH}"]'
    page.wait_for_selector(card)
    until(page, f"!!document.querySelector('#channel-list .card[data-channel=\"{CH2}\"] .ext-badge')", timeout=20)  # 작업기 연결이 ok
    page.click(f"{card} .card-title")
    until(page, "!!document.querySelector('.expand .watch-pill')", timeout=15)
    until(page, "document.querySelector('.expand .watch-pill').textContent === '대기 2순위'", timeout=15)
    info = page.evaluate("""() => {
      const n = document.querySelector('.expand');
      return { keys: [...n.querySelectorAll('.expand-cell')].filter((x) => x.offsetParent).map((x) => x.dataset.key),
               ring: !!n.querySelector('.watch-ring'), slots: !!n.querySelector('.watch-slots'),
               text: n.querySelector('.expand-board').textContent };
    }""")
    assert "balance" not in info["keys"] and "accrual" not in info["keys"] and "today" in info["keys"]
    assert not info["ring"] and not info["slots"]
    assert "지금은 꺼진채널 시청 중" in info["text"]
    assert overflow(page) == []
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [with_login_and_channels], indirect=True)
def test_expand_shot_reads_use_etag_and_cooldown(worker, browser_site):
    """그림 읽기는 10초에 한 번(ETag 304), 새로 가져오기는 서버가 전역 30초로 막는다."""
    watching(worker)
    page = open_page(browser_site)
    shots = []
    page.on("response", lambda r: shots.append(r.status) if r.url.endswith(f"/api/watch/channel/{CH}/shot") else None)
    card = f'#channel-list .card[data-channel="{CH}"]'
    page.wait_for_selector(card)
    until(page, f"!!document.querySelector('{card} .ext-badge')", timeout=20)  # 작업기 연결이 ok
    page.click(f"{card} .card-title")
    until(page, "(() => { const i = document.querySelector('.expand .watch-expand-shot'); return i && i.naturalWidth > 0; })()",
          timeout=15)
    assert shots == [200]
    page.keyboard.press("Escape")
    page.click(f"{card} .card-title")  # 10초 안에 다시 열면 메모리의 그림을 쓴다
    until(page, "(() => { const i = document.querySelector('.expand .watch-expand-shot'); return i && i.naturalWidth > 0; })()")
    assert shots == [200]
    # 새로 가져오기: 서버가 shot 명령을 받고 30초 쿨다운(두 번째는 429)
    r1 = page.evaluate("fetch('/api/watch/cmd', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify({name: 'shot'})}).then((r) => r.status)")
    r2 = page.evaluate("fetch('/api/watch/cmd', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify({name: 'shot'})}).then(async (r) => [r.status, (await r.json()).code])")
    assert r1 == 200 and r2 == [429, "cooldown"]
    until(page, "(() => { const b = document.querySelector('.expand-action button'); return b && b.disabled && /\\d+초/.test(b.textContent); })()",
          timeout=8)
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [with_login_and_channels], indirect=True)
def test_channel_edit_collect_toggle(worker, browser_site):
    """D2. 채널 수정 창의 "통나무 모으기" 칸 → POST /api/watch/collect."""
    page = open_page(browser_site)
    posts = requests_of(page, "POST", "/api/watch/collect")
    page.wait_for_selector(f'#channel-list .card[data-channel="{CH}"]')
    page.click(f'#channel-list .card[data-channel="{CH}"] [data-action="edit"]')
    page.wait_for_selector("#channel-dialog[open]")
    assert page.evaluate("document.getElementById('channel-ext-edit').hidden") is False
    box = "#channel-ext-edit input[type=checkbox]"
    assert page.is_checked(box)
    page.uncheck(box)
    page.click("#channel-form button[type=submit]")
    until(page, "!document.getElementById('channel-dialog').open")
    assert posts and json.loads(posts[-1].post_data) == {"id": CH, "collect": False}
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [with_login_and_channels], indirect=True)
def test_settings_login_group_save_dirty(worker, browser_site):
    page = open_page(browser_site)
    page.goto(browser_site["url"] + "/#settings/watch")
    page.wait_for_selector("#spanel-watch:not([hidden])")
    until(page, "document.getElementById('watch-set-quality').value === 'lowest'")
    # 수동 쿠키 칸·채널 추가 칸은 없다. 로그인은 녹화기 것을 쓴다(기본 서브탭: 로그인·작업기)
    assert page.query_selector("#watch-set-cookie-text") is None and page.query_selector("#watch-set-add-id") is None
    until(page, "document.getElementById('watch-set-login-rows').textContent.includes('있음')", timeout=15)
    until(page, "document.getElementById('watch-set-worker-rows').textContent.includes('연결 상태')", timeout=15)
    assert "null" not in page.text_content("#watch-set-login-rows") + page.text_content("#watch-set-worker-rows")  # r4: 빠진 칸이 글자로
    # 1순위: 녹화 채널(자동 녹화 꺼짐 표시) — 시청 채널 서브탭
    page.click("#watch-set-stab-channels")
    page.wait_for_selector("#watch-set-spanel-channels:not([hidden])")
    until(page, "document.getElementById('watch-set-group').textContent.includes('모으는채널')", timeout=15)
    assert "자동 녹화 꺼짐" in page.text_content("#watch-set-group")
    # 1순위 목록에 있는 채널은 2순위 팔로우 목록에 다시 적지 않는다. 1순위 줄에 "팔로우 중"
    until(page, "document.getElementById('watch-set-follow').textContent.includes('팔로우만')", timeout=15)
    assert "모으는채널" not in page.text_content("#watch-set-follow") and "꺼진채널" not in page.text_content("#watch-set-follow")
    assert page.text_content("#watch-set-group").count("팔로우 중") == 2
    assert page.text_content("#watch-set-follow-note").startswith("1개(1순위에 있는 2개 제외)")
    # 통나무 모으기 끄기 → 시청 채널 묶음 저장에 ext.exclude_ids
    puts = requests_of(page, "PUT", "/api/watch/config")
    page.uncheck(f"#watch-set-group input[aria-label='꺼진채널 통나무 모으기']")
    page.click("#watch-set-channels button[type=submit]")
    until(page, "document.getElementById('watch-set-channels-result').textContent === '저장했습니다'")
    body = json.loads(puts[-1].post_data)
    assert body == {"ext": {"exclude_ids": [CH2]}, "queue": {"include_followings": True, "pin": "", "pin_switch": "immediate"}}
    # 묶음별 저장: 알림 묶음을 고치고 시청 방식 묶음 키만 보낸다
    page.click("#watch-set-stab-notify")
    page.wait_for_selector("#watch-set-spanel-notify:not([hidden])")
    page.check("#watch-set-notify-hourly")  # 알림 묶음은 고치기만 한다
    page.click("#watch-set-stab-mode")
    page.wait_for_selector("#watch-set-spanel-mode:not([hidden])")
    page.check("#watch-set-paused")
    page.click("#watch-set-mode button[type=submit]")
    until(page, "document.getElementById('watch-set-mode-result').textContent === '저장했습니다'")
    body = json.loads(puts[-1].post_data)
    assert set(body) == {"queue"}
    assert set(body["queue"]) == {"quality", "active_hours", "preempt", "claim_others", "volume", "paused"}
    # 알림 묶음은 아직 저장하지 않았다: 다른 하위 탭으로 가려 하면 페이지 안 확인 줄로 묻는다
    page.click("#stab-record")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    assert "저장하지 않은 변경" in page.inner_text("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    page.click("#watch-set-stab-notify")
    page.wait_for_selector("#watch-set-spanel-notify:not([hidden])")
    page.click("#watch-set-notify button[type=submit]")
    until(page, "document.getElementById('watch-set-notify-result').textContent === '저장했습니다'")
    page.click("#stab-record")
    page.wait_for_selector("#spanel-record:not([hidden])")
    assert page.locator(".inline-confirm").count() == 0
    assert page.dialogs == []
    stored = page.evaluate("JSON.stringify(Object.entries(localStorage)) + JSON.stringify(Object.entries(sessionStorage))")
    assert "SENTINELui" not in stored and "SENTINELui" not in page.content()
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [view_only], indirect=True)
def test_view_only_mode_has_no_watch_tab(worker, browser_site):
    ctx = browser_site["browser"].new_context()
    page = ctx.new_page()
    page.goto(browser_site["url"] + "/?view=1")
    page.wait_for_selector("#view-channels:not([hidden])")
    tab = page.query_selector('.tab[data-view="watch"]')
    assert tab is None or not tab.is_visible()
    assert not page.is_visible("#view-watch")


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_watch_restart_inline_confirm(worker, browser_site):
    """Part D(watch.js): Chrome 다시 띄우기 확인 줄(취소 -> 확인 후 restart 요청, window.confirm 미호출)."""
    page = open_page(browser_site, width=1280)
    script = """(() => {
      window.__nativePopups = window.__nativePopups || [];
      window.confirm = (m) => { window.__nativePopups.push('confirm:' + m); return true; };
      window.alert = (m) => { window.__nativePopups.push('alert:' + m); };
    })();"""
    page.add_init_script(script)
    page.evaluate(script)
    cmds = []
    page.on("request", lambda r: cmds.append(json.loads(r.post_data)) if r.method == "POST" and r.url.endswith("/api/watch/cmd") else None)

    page.click('.tab[data-view="watch"]')
    page.wait_for_selector("#view-watch:not([hidden])")
    page.click("#watch-stab-act")
    page.wait_for_selector("#watch-spanel-act:not([hidden])")
    page.click("#watch-cmd-restart")
    page.wait_for_selector("#view-watch .inline-confirm")
    assert "Chrome을 닫고" in page.inner_text("#view-watch .inline-confirm")
    page.click("#view-watch .inline-confirm button:has-text('취소')")
    assert cmds == []

    page.click("#watch-cmd-restart")
    page.wait_for_selector("#view-watch .inline-confirm")
    with page.expect_response("**/api/watch/cmd"):
        page.click("#view-watch .inline-confirm button.danger")
    until(page, "document.querySelector('#view-watch .inline-confirm') === null")
    assert any(c.get("name") == "restart" for c in cmds)
    assert page.evaluate("window.__nativePopups") == []
    assert page.dialogs == [] and page.errors == []


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chzzk_card_with_three_extensions_fits_945x940(worker, browser_site):
    """실제 치지직 확장 3개(시청·클립·다시보기) + 감시 주기가 945×940에 스크롤 없이 들어가고 플랫폼 탭 거절 문구가 새 위치를 가리킨다."""
    page = open_page(browser_site, width=945, hash_="#settings/general/platform")
    page.wait_for_selector("[data-optin=chzzk] p.platform-note")
    assert "치지직 탭에서" in page.inner_text("[data-optin=chzzk] p.platform-note")
    page.click("#gstab-chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    names = page.eval_on_selector_all("#gspanel-chzzk .extensions-list input", "els => els.map(e => e.name)")
    assert set(names) == {"replay", "clips", NAME}
    measured = []
    for vw, vh in ((945, 940), (1265, 1300), (1905, 940), (750, 750)):
        page.set_viewport_size({"width": vw, "height": vh})
        m = page.evaluate("""() => ({
          innerW: window.innerWidth, innerH: window.innerHeight,
          scrollW: document.documentElement.scrollWidth,
          scrollH: document.documentElement.scrollHeight
        })""")
        measured.append({"route": "general_chzzk_3ext", "viewport": f"{vw}x{vh}", **m})
        assert m["scrollW"] <= m["innerW"] + 1, (vw, vh, m)
        if (vw, vh) == (945, 940):
            assert m["scrollH"] <= m["innerH"] + 1, (vw, vh, m)
    if os.environ.get("LR_CHZZK3_MEASURE_OUT"):
        from pathlib import Path
        Path(os.environ["LR_CHZZK3_MEASURE_OUT"]).write_text(json.dumps(measured, ensure_ascii=False, indent=2), encoding="utf-8")
    assert page.errors == []
