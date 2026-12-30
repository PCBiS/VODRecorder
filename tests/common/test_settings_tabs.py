"""설정 화면의 하위 탭.

마크업 검사는 늘 돈다. 동작(한 탭만 보임, 주소 # 유지, 탭별 저장, 저장하지 않은 변경 확인, 화살표 키, 좁은 화면)은
헤드리스 Chromium(Playwright)으로 실제 화면을 눌러 본다. Playwright나 브라우저가 없으면 그 시험만 건너뛴다.
"""

import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import quote_plus

import pytest

from live_recorder.core import logs, secretstore
from live_recorder import web

from test_web import PASSWORD, USER
from webui_files import index_html, all_js

UI = Path(web.UI_DIR)
PARTS = ["record", "replay", "notify", "account", "general"]  # 저장할 설정이 있는 탭
LABELS = ["녹화", "다시보기", "알림", "계정·보안", "일반"]
TABS = PARTS + ["about"]  # 정보 탭은 저장할 설정이 없고 맨 끝에 있다
FORMS = {"record": "settings-form", "replay": "settings-replay-form", "notify": "settings-notify-form",
         "account": "settings-account-form", "general": "settings-general-form"}
# 탭마다 들어가야 하는 설정 칸(묶음)
FIELDS = {
    # 전역 확인 주기 칸(check_interval)은 플랫폼별 스캔 주기·채널 사이 간격으로 바뀌었다(플랫폼 줄은 따로 저장)
    "record": ["min_free_gib", "timemachine_enabled", "rewind_seconds", "remux_enabled", "delete_original",
               "merge_pause_mode", "filename_pattern"],
    "replay": ["replay_dir", "replay_min_free_gib", "replay_connections", "replay_segment_connections", "replay_pause_while_recording", "replay_preallocate",
               "replay_window_enabled", "replay_window_end_action"],
    "notify": ["notify_enabled", "notify_dedupe_seconds"],
    "account": ["session_minutes", "login_limit_enabled", "trusted_proxies"],
    "general": ["fm_enabled", "fm_readonly", "fm_trash", "fm_show_hidden", "fm_zip_max_gib", "dotdir_quarantine_enabled", "fm_roots"],
}
# 화면 칸 이름 → 저장 키(GiB 칸은 바이트 키로 보낸다)
KEY_OF = {"min_free_gib": "min_free_bytes", "replay_min_free_gib": "replay_min_free_bytes"}
WORK = Path(os.environ.get("LIVE_RECORDER_TEST_WORK", "/nonexistent"))  # 브라우저·글꼴을 따로 둔 폴더(있으면)


def panel(html, part):
    start = html.index(f'<div id="spanel-{part}"')
    end = html.find('<div id="spanel-', start + 10)
    end = end if end >= 0 else html.index("</section>\n</main>", start)
    return html[start:end]


def test_markup_groups_and_roles():
    """탭 다섯 개와 role, 탭마다 들어갈 칸, 탭마다 저장 단추. 다른 폼(텔레그램·비밀번호·로그)도 맞는 탭에 있다."""
    html = index_html()
    tablist = html[html.index('id="settings-tabs"'):html.index("</div>", html.index('id="settings-tabs"'))]
    assert 'role="tablist"' in tablist
    tabs = re.findall(r'<button class="subtab" id="stab-([a-z]+)" type="button" role="tab" data-stab="\1" aria-controls="spanel-\1"'
                      r' aria-selected="false" tabindex="-1">([^<]+)</button>', tablist)
    # 후처리 확장의 하위 탭(작업기 설정이 있을 때만 켜진다)은 다시보기 다음 자리에 들어간다. 칸 검사는 중심부 탭만 한다
    expected = list(zip(PARTS, LABELS)) + [("about", "정보")]
    expected.insert(PARTS.index("replay") + 1, ("postprocess", "후처리"))
    expected.insert(PARTS.index("replay") + 2, ("watch", "시청"))
    expected.insert(PARTS.index("replay") + 1, ("chat", "채팅"))
    assert tabs == expected
    for part in PARTS:
        body = panel(html, part)
        assert f'role="tabpanel" aria-labelledby="stab-{part}"' in body and " hidden>" in body.split("\n")[0]
        assert f'<form id="{FORMS[part]}" class="panel" data-part="{part}"' in body
        assert body.count('type="submit">이 탭 저장</button>') == 1
        for name in FIELDS[part]:
            assert f'name="{name}"' in body, (part, name)
            for other in PARTS:
                if other != part:
                    assert f'name="{name}"' not in panel(html, other), (name, other)
    assert 'id="event-list"' in panel(html, "notify") and 'id="telegram-form"' in panel(html, "notify")
    assert 'id="password-form"' in panel(html, "account") and 'id="export-form"' in panel(html, "about")  # 로그 내려받기는 정보 탭
    about = panel(html, "about")
    assert 'role="tabpanel" aria-labelledby="stab-about"' in about and 'id="about-list"' in about and "이 탭 저장" not in about
    assert 'id="window-rules"' in panel(html, "replay")
    js = all_js()
    keys = {KEY_OF.get(n, n) for names in FIELDS.values() for n in names} | {"replay_window_rules"}
    for key in keys:
        assert f"{key}:" in js, key


def _playwright():
    if WORK.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(WORK / "pw-browsers"))
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("Playwright가 없다")
    return sync_playwright


@pytest.fixture
def browser_site(tmp_path, server, tools, monkeypatch, request):
    libs = [WORK / "syslibs/usr/lib/x86_64-linux-gnu", WORK / "syslibs/lib/x86_64-linux-gnu"]
    libs = [p for p in libs if p.exists()]
    if libs:
        # 이 환경의 Playwright 드라이버(node)와 Chromium이 쓰는 라이브러리. 이 시험 동안만 둔다
        monkeypatch.setenv("LD_LIBRARY_PATH", ":".join(str(p) for p in libs))
    if (WORK / "fonts.conf").exists():
        monkeypatch.setenv("FONTCONFIG_FILE", str(WORK / "fonts.conf"))
    sync_playwright = _playwright()
    import uvicorn

    from conftest import Harness

    h = Harness(tmp_path, server, tools)
    secretstore.create_account(h.cfg.account_path, USER, PASSWORD)
    logs.setup(h.cfg.log_dir, console=False)
    from conftest import REPLAY_EXTENSIONS

    h.store.set_extra({"ext:enabled": list(REPLAY_EXTENSIONS)})  # 설정의 "다시보기" 하위 탭은 downloads 확장이 켜져 있을 때만 있다
    prepare = getattr(request, "param", None)  # 간접 매개변수로 앱을 만들기 전 준비(가짜 확장 켜기 등)
    if callable(prepare):
        prepare(h)
    app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
    # 잡은 소켓을 닫지 않고 넘긴다. 닫은 뒤 같은 포트로 다시 bind하면 그사이 병렬 시험이 가져갈 수 있다
    t = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    deadline = time.monotonic() + 30  # 서버가 뜨지 못하면(시작 실패) 끝없이 기다리지 않는다
    while not srv.started:
        if not t.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("시험 서버가 뜨지 않았다(시작 실패)")
        time.sleep(0.05)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
            try:
                yield {"url": f"http://127.0.0.1:{port}", "browser": browser, "store": h.store, "app": app}
            finally:
                browser.close()
    finally:
        srv.should_exit = True
        t.join(10)
        logs.setup(None, console=False)
        h.store.close()


def open_page(site, width=1280, hash_=""):
    ctx = site["browser"].new_context(viewport={"width": width, "height": 900}, locale="ko-KR")
    page = ctx.new_page()
    page.dialogs = []
    page.answer = True
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))

    def on_dialog(d):
        page.dialogs.append(d.message)
        try:
            d.accept() if page.answer else d.dismiss()
        except Exception:  # noqa: BLE001  화면이 넘어가는 중이면 답할 대화상자가 이미 없다. 기록은 남았다
            pass

    page.on("dialog", on_dialog)
    page.goto(site["url"] + "/login")
    page.fill("#username", USER)
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector("#view-channels:not([hidden])")
    if hash_:
        page.goto(site["url"] + "/" + hash_)
        page.wait_for_selector("#view-settings:not([hidden])")
        until(page, "document.querySelector('#settings-form [name=rewind_seconds]').value !== ''")
    return page


def until(page, expr, timeout=10.0):
    """CSP(unsafe-eval 없음) 때문에 wait_for_function 대신 evaluate로 기다린다. 묻는 동안 화면이 새로 열리면 새 화면에 다시 묻는다."""
    from playwright.sync_api import Error

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if page.evaluate(expr):
                return
        except Error as e:
            if "Execution context was destroyed" not in str(e):
                raise
        time.sleep(0.05)
    raise AssertionError(f"시간 안에 참이 되지 않았다: {expr}")


def visible_part(page):
    shown = [p for p in TABS if page.is_visible(f"#spanel-{p}")]
    assert len(shown) == 1, shown
    selected = [p for p in TABS if page.get_attribute(f"#stab-{p}", "aria-selected") == "true"]
    assert selected == shown
    assert [p for p in TABS if page.get_attribute(f"#stab-{p}", "tabindex") == "0"] == shown
    return shown[0]


def hash_of(page):
    return page.evaluate("location.hash")


def test_one_tab_hash_deep_link_reload_and_keys(browser_site):
    page = open_page(browser_site, hash_="#settings/notify")
    assert visible_part(page) == "notify" and hash_of(page) == "#settings/notify"
    page.click("#stab-account")
    assert visible_part(page) == "account" and hash_of(page) == "#settings/account"
    page.reload()
    page.wait_for_selector("#view-settings:not([hidden])")
    assert visible_part(page) == "account"
    # 다른 메뉴를 다녀와도 고른 탭이 남는다. 다른 메뉴의 주소는 그대로다
    page.click(".tab[data-view=channels]")
    assert hash_of(page) == "#channels"
    page.click(".tab[data-view=settings]")
    assert visible_part(page) == "account" and hash_of(page) == "#settings/account"
    # 주소창에서 바꿔도 따라간다
    page.evaluate("location.hash = '#settings/replay'")
    until(page, "document.getElementById('stab-replay').getAttribute('aria-selected') === 'true'")
    assert visible_part(page) == "replay"
    # 잘못된 탭 이름은 녹화 탭
    page.goto(browser_site["url"] + "/#settings/nope")
    page.wait_for_selector("#view-settings:not([hidden])")
    assert visible_part(page) == "record"
    # 화살표·Home·End
    page.focus("#stab-record")
    page.keyboard.press("ArrowRight")
    assert visible_part(page) == "replay" and page.evaluate("document.activeElement.id") == "stab-replay"
    page.keyboard.press("End")
    assert visible_part(page) == "about"
    page.keyboard.press("ArrowRight")
    assert visible_part(page) == "record"  # 끝에서 처음으로 돈다
    page.keyboard.press("ArrowLeft")
    assert visible_part(page) == "about"
    page.keyboard.press("Home")
    assert visible_part(page) == "record" and hash_of(page) == "#settings/record"
    assert page.errors == [] and page.dialogs == []


def test_per_tab_save_sends_only_that_tab(browser_site):
    page = open_page(browser_site, hash_="#settings/record")
    sent = []
    page.on("request", lambda r: sent.append(json.loads(r.post_data)) if r.method == "PATCH" and r.url.endswith("/api/settings") else None)
    # 다른 곳(CLI 등)에서 알림 설정을 바꿔 둔다. 녹화 탭 저장이 이 값을 덮으면 안 된다
    browser_site["store"].set_settings({"notify_dedupe_seconds": 777, "session_minutes": 55})
    page.fill("#settings-form [name=rewind_seconds]", "61")
    page.click("#rstab-name")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    page.fill("#settings-form [name=filename_pattern]", "{channel_name} {safe_live_title}{file_extension}")
    page.click("#settings-form button[type=submit]")
    page.wait_for_selector("#toast:has-text('설정을 저장')")
    assert sent == [{"rewind_seconds": 61, "filename_pattern": "{channel_name} {safe_live_title}{file_extension}"}]
    s = browser_site["store"].get_settings()
    assert s.rewind_seconds == 61 and s.notify_dedupe_seconds == 777 and s.session_minutes == 55
    # 저장한 뒤 고치던 것이 없는 다른 탭은 서버의 새 값으로 다시 채운다
    assert page.input_value("#settings-account-form [name=session_minutes]") == "55"
    # 계정 탭: 바꾼 칸만 보낸다
    page.click("#stab-account")
    page.check("#settings-account-form [name=login_limit_enabled]") if not page.is_checked(
        "#settings-account-form [name=login_limit_enabled]") else page.uncheck("#settings-account-form [name=login_limit_enabled]")
    page.click("#settings-account-form button[type=submit]")
    until(page, "document.querySelectorAll('#toast').length && !document.getElementById('toast').hidden")
    time.sleep(0.3)
    assert list(sent[-1]) == ["login_limit_enabled"]
    assert browser_site["store"].get_settings().notify_dedupe_seconds == 777
    # 고치던 탭은 다른 탭을 저장해도 그대로 남고, 저장할 때 바꾼 칸만 보낸다(그 사이 서버에서 바뀐 값을 덮지 않는다)
    page.click("#stab-notify")
    page.check("#settings-notify-form [name=notify_enabled]") if not page.is_checked("#settings-notify-form [name=notify_enabled]") \
        else page.uncheck("#settings-notify-form [name=notify_enabled]")
    page.evaluate("location.hash = '#settings/general'")  # 주소로 옮기기도 확인을 받는다(받아들이면 버린다)
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    assert "저장하지 않은 변경" in page.inner_text("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    assert visible_part(page) == "general" and page.dialogs == []
    page.click("#stab-notify")
    browser_site["store"].set_settings({"notify_dedupe_seconds": 888})
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "889")
    page.click("#stab-record")  # 확인을 받아들이면 버린다
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#spanel-record:not([hidden])")
    page.click("#stab-notify")
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "889")
    browser_site["store"].set_settings({"session_minutes": 66})
    page.click("#settings-notify-form button[type=submit]")
    until(page, "document.getElementById('settings-notify-form').notify_dedupe_seconds.value === '889'")
    time.sleep(0.3)
    assert sent[-1] == {"notify_dedupe_seconds": 889} and browser_site["store"].get_settings().session_minutes == 66
    # 바뀐 값이 없으면 보내지 않는다
    n = len(sent)
    page.click("#stab-general")
    page.click("#settings-general-form button[type=submit]")
    page.wait_for_selector("#toast:has-text('바뀐 값이 없습니다')")
    assert len(sent) == n


def test_unsaved_changes_are_confirmed(browser_site):
    page = open_page(browser_site, hash_="#settings/notify")
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "4321")
    # 다른 탭으로: 거절하면 그대로 남는다
    page.click("#stab-record")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    assert "저장하지 않은 변경" in page.inner_text("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    assert page.locator(".inline-confirm").count() == 0
    assert visible_part(page) == "notify" and page.input_value("#settings-notify-form [name=notify_dedupe_seconds]") == "4321"
    # 다른 메뉴로: 거절하면 설정에 남는다
    page.click(".tab[data-view=history]")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.keyboard.press("Escape")
    assert page.locator(".inline-confirm").count() == 0
    assert page.is_visible("#view-settings") and hash_of(page) == "#settings/notify"
    # 화살표 키도 묻는다
    page.focus("#stab-notify")
    page.keyboard.press("ArrowRight")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    assert visible_part(page) == "notify"
    # 받아들이면 옮기고, 고치던 값은 저장된 값으로 돌아간다
    page.click("#stab-account")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#spanel-account:not([hidden])")
    assert visible_part(page) == "account"
    page.click("#stab-notify")
    assert page.input_value("#settings-notify-form [name=notify_dedupe_seconds]") != "4321"
    assert page.locator(".inline-confirm").count() == 0  # 고친 것이 없으면 묻지 않는다
    # 비밀 칸(비밀번호 변경)에 적어 둔 것도 저장하지 않은 변경이다
    page.click("#stab-account")
    page.click("#astab-password")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    page.fill("#password-form [name=current]", "something")
    page.click(".tab[data-view=channels]")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    assert page.is_visible("#view-settings")
    page.click(".tab[data-view=channels]")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#view-channels:not([hidden])")
    assert page.is_visible("#view-channels") and hash_of(page) == "#channels"
    page.click(".tab[data-view=settings]")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert page.input_value("#password-form [name=current]") == ""
    # 접근 키 폐기 체크 상자는 기본으로 켜져 있고, 그대로면 변경이 아니다. 끄면 저장하지 않은 변경이고, 버리면 다시 켜진다
    assert page.is_checked("#password-form [name=revoke_keys]")
    page.click("#stab-notify")
    assert page.locator(".inline-confirm").count() == 0
    page.click("#stab-account")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert page.locator(".inline-confirm").count() == 0
    page.uncheck("#password-form [name=revoke_keys]")
    page.click("#stab-notify")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#spanel-notify:not([hidden])")
    assert visible_part(page) == "notify"
    page.click("#stab-account")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert page.is_checked("#password-form [name=revoke_keys]")
    assert page.dialogs == [] and page.errors == []


def test_narrow_screen_all_tabs_reachable(browser_site):
    page = open_page(browser_site, width=390, hash_="#settings/record")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    for part in TABS:
        box = page.locator(f"#stab-{part}").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390, part
        page.click(f"#stab-{part}")
        assert visible_part(page) == part
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_export_strict_confirmation_and_notice(browser_site):
    """"더 가리기"는 기본 꺼짐. 켤 때 한 번 묻고 취소하면 꺼진 채로 둔다. 끌 때는 묻지 않는다. 무엇이 들어가는지 늘 보인다."""
    page = open_page(browser_site, hash_="#settings/about/export")
    page.wait_for_selector("#abspanel-export:not([hidden])")
    info = page.inner_text("#export-info")
    assert page.is_visible("#export-info")
    for text in ("채널 이름·방송 제목·파일 이름이 들어갑니다", "쿠키·비밀번호·토큰·접속 주소는 들어가지 않습니다", "docs/LOG-EXPORT.md"):
        assert text in info, text
    assert not page.is_checked("#export-strict")
    page.click("#export-strict")
    page.wait_for_selector("#export-form .inline-confirm")
    assert "문제 분석이 어려워" in page.inner_text("#export-form .inline-confirm")
    page.click("#export-form .inline-confirm button:has-text('취소')")
    assert not page.is_checked("#export-strict")
    page.click("#export-strict")
    page.wait_for_selector("#export-form .inline-confirm")
    page.click("#export-form .inline-confirm button:has-text('켜기')")
    assert page.is_checked("#export-strict")
    page.click("#export-strict")  # 끌 때는 묻지 않는다
    assert page.locator("#export-form .inline-confirm").count() == 0 and not page.is_checked("#export-strict")
    # 보내는 값: 기본은 strict false, 켜면 true
    bodies = []
    page.on("request", lambda r: bodies.append(json.loads(r.post_data)) if r.url.endswith("/api/logs/export") else None)
    with page.expect_download() as dl:
        page.click("#export-button")
    assert re.fullmatch(r"vodrecorder-logs-\d{8}-\d{6}\.zip", dl.value.suggested_filename)
    page.click("#export-strict")
    page.wait_for_selector("#export-form .inline-confirm")
    page.click("#export-form .inline-confirm button:has-text('켜기')")
    with page.expect_download():
        page.click("#export-button")
    assert bodies == [{"range": "3", "strict": False}, {"range": "3", "strict": True}]
    assert page.dialogs == [] and page.errors == []


def test_display_and_filename_formats_follow_settings(browser_site):
    """화면 모양을 바꾸면 기록 목록의 시각이 바뀌고(새로고침 뒤에도), 파일 이름 예시는 고른 모양을 따른다."""
    from datetime import datetime, timedelta, timezone

    from conftest import CHANNEL

    store = browser_site["store"]
    store.add_channel(CHANNEL, "시각채널", "ch1")
    started = datetime.now(timezone.utc) - timedelta(hours=2)
    sid = store.create_session(channel_id=CHANNEL, title="시각 방송", started_at=started.isoformat())
    store.update_session(sid, ended_at=(started + timedelta(minutes=30)).isoformat(), end_reason="broadcast_end", bytes=1000)
    page = open_page(browser_site)
    page.click(".tab[data-view=history]")
    page.wait_for_selector("#session-list .s-time")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", page.inner_text("#session-list .s-time"))
    # 파일 이름 예시(녹화 탭)
    page.click(".tab[data-view=settings]")
    page.click("#stab-record")
    page.click("#rstab-name")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    until(page, "document.getElementById('filename-example').textContent.length > 0")
    page.select_option("#settings-form [name=filename_date_format]", "YYMMDD")
    page.select_option("#settings-form [name=filename_time_format]", "HH시MM분SS초")
    until(page, "/^\\[\\d{6} \\d{2}시\\d{2}분\\d{2}초\\]/.test(document.getElementById('filename-example').textContent)")
    page.fill("#settings-form [name=filename_pattern]", "{없는토큰}")
    until(page, "document.getElementById('filename-example').textContent.includes('모르는 토큰')")
    # 화면 모양(일반 탭): 녹화 탭에 고친 것을 버리고 옮긴다
    page.click("#stab-general")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    page.select_option("#settings-general-form [name=display_date_format]", "M월 D일")
    page.select_option("#settings-general-form [name=display_time_format]", "오전/오후 H:MM")
    assert re.search(r"\d+월 \d+일 (오전|오후) \d+:\d{2}", page.inner_text("#display-example"))
    page.click("#settings-general-form button[type=submit]")
    page.wait_for_selector("#toast:has-text('설정을 저장')")
    page.click(".tab[data-view=history]")
    until(page, "/^\\d+월 \\d+일 (오전|오후) \\d+:\\d{2}$/.test((document.querySelector('#session-list .s-time') || {}).textContent || '')")
    assert re.fullmatch(r"\d+월 \d+일 (오전|오후) \d+:\d{2}", page.inner_text("#session-list .s-time"))
    page.reload()
    page.wait_for_selector("#session-list .s-time")
    assert re.fullmatch(r"\d+월 \d+일 (오전|오후) \d+:\d{2}", page.inner_text("#session-list .s-time"))
    assert store.get_settings().display_time_format == "오전/오후 H:MM"
    assert store.get_settings().filename_time_format == "HHhMMmSSs"  # 녹화 탭은 저장하지 않았다
    assert page.errors == []


def test_token_table_inserts_at_caret_and_fits_narrow_screen(browser_site):
    """표는 펼친 채로 열리고 접을 수 있다. 토큰을 누르면 커서 자리에 들어가고 저장하지 않은 변경이 된다."""
    page = open_page(browser_site, hash_="#settings/record/name")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    until(page, "document.querySelectorAll('#token-rows .token-row').length === 11")  # {platform}을 더해 11개
    assert page.evaluate("document.getElementById('token-help').open") is True
    tokens = page.eval_on_selector_all("#token-rows .token-insert", "els => els.map(e => e.textContent)")
    assert "{date}" in tokens and "{time}" in tokens and "{legacy_time}" not in tokens
    page.fill("#settings-form [name=filename_pattern]", "AB")
    page.evaluate("() => { const i = document.querySelector('#settings-form [name=filename_pattern]'); i.focus(); i.setSelectionRange(1, 1); }")
    page.click("#token-rows .token-insert >> text='{channel_name}'")
    assert page.input_value("#settings-form [name=filename_pattern]") == "A{channel_name}B"
    until(page, "document.getElementById('filename-example').textContent.startsWith('A채널 이름B')")
    # 저장하지 않은 변경이므로 다른 탭으로 갈 때 묻는다
    page.click("#stab-general")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    assert visible_part(page) == "record" and page.dialogs == []
    # 모양을 바꾸면 예시 값이 바뀐다
    page.select_option("#settings-form [name=filename_time_format]", "HH-MM")
    until(page, "/^\\d{2}-\\d{2}$/.test([...document.querySelectorAll('#token-rows .token-row')][1].lastElementChild.textContent)")
    page.click("#token-help > summary")
    assert page.evaluate("document.getElementById('token-help').open") is False
    page.click("#token-help > summary")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    right = page.evaluate("Math.max(...[...document.querySelectorAll('#token-help *')].map(e => e.getBoundingClientRect().right))")
    assert right <= 390
    assert page.errors == []


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_theme_button_shows_icons(browser_site, scheme):
    """색 구성 단추는 글자 대신 그림(자동: 반씩 나눈 달·해와 A, 밝게: 해, 어둡게: 달)을 보이고, 지금 상태는
    접근성 이름과 풍선 도움말로 둔다. 동작·순서(자동 → 밝게 → 어둡게)와 저장 방식은 그대로다.
    LR_CAPTURE_DIR가 있으면 상태마다 단추 캡처를 남긴다."""
    page = open_page(browser_site)
    page.emulate_media(color_scheme=scheme)
    capture = os.environ.get("LR_CAPTURE_DIR")
    seen = []
    for expected in ("auto", "light", "dark"):
        state = page.get_attribute("#theme", "data-state")
        label = page.get_attribute("#theme", "aria-label")
        visible = [i for i in ("auto", "light", "dark") if page.is_visible(f"#theme .theme-icon[data-icon={i}]")]
        seen.append((state, label, page.get_attribute("#theme", "title"), visible, page.inner_text("#theme").strip()))
        if capture:
            Path(capture).mkdir(parents=True, exist_ok=True)
            page.locator(".topbar, header").first.screenshot(path=str(Path(capture) / f"theme-{scheme}-{expected}.png"))
        page.click("#theme")
    labels = {"auto": "색: 자동", "light": "색: 밝게", "dark": "색: 어둡게"}
    assert [s[0] for s in seen] == ["auto", "light", "dark"]
    for state, label, title, visible, text in seen:
        assert label == title == labels[state] and visible == [state] and text == "", (state, label, visible, text)
    assert page.evaluate("localStorage.getItem('lr-theme')") is None  # 어둡게 다음은 다시 자동(저장을 지운다)
    box = page.locator("#theme .theme-icon[data-icon=auto]").bounding_box()
    assert box and box["width"] >= 16 and box["height"] >= 16
    assert page.errors == []


def test_about_tab_versions_and_header_version(browser_site):
    """머리글의 "여유" 왼쪽에 판(v…)이 보인다. 정보 탭은 주요 요소의 판을 보이고, 저장할 것이 없어 오가도 묻지 않는다."""
    from live_recorder import __version__

    page = open_page(browser_site, hash_="#settings/record")
    version = page.locator("#app-version")
    assert version.is_visible() and version.inner_text() == f"v{__version__}"
    vbox, dbox = version.bounding_box(), page.locator("#disk").bounding_box()
    assert vbox["x"] + vbox["width"] <= dbox["x"]  # 여유 공간 표시의 왼쪽
    page.click("#stab-about")
    assert visible_part(page) == "about" and hash_of(page) == "#settings/about"
    until(page, "document.querySelectorAll('#about-list dt').length > 0")
    rows = dict(zip(page.locator("#about-list dt").all_inner_texts(), page.locator("#about-list dd").all_inner_texts()))
    assert rows["Python"] and rows["SQLite"] and rows["FFmpeg"] and rows["fastapi"]
    assert __version__ in rows.values()
    assert [t for t in page.locator("#about-list h3").all_inner_texts()][:3] == ["프로그램", "실행 환경", "영상 도구"]
    assert "켜진 확장" in page.locator("#about-list h3").all_inner_texts()  # 시험 서버는 다운로드 확장을 켠다
    assert page.is_visible("#abstab-export")
    page.click("#abstab-export")
    page.wait_for_selector("#abspanel-export:not([hidden])")
    assert hash_of(page) == "#settings/about/export" and page.is_visible("#export-form")  # 로그 내려받기는 정보의 서브탭
    page.click("#stab-general")
    page.click("#stab-about")
    page.click(".tab[data-view=channels]")
    assert page.dialogs == [] and page.errors == []


def test_about_tab_narrow_screen(browser_site):
    page = open_page(browser_site, width=390, hash_="#settings/about")
    until(page, "document.querySelectorAll('#about-list dt').length > 0")
    assert not page.is_visible("#app-version")  # 1000px 이하에서는 이름 글자와 판 번호를 숨긴다
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.errors == []


def test_topbar_single_line_and_responsive(browser_site):
    """공통 상단 줄: 945px에서 한 줄·글자 꺾임 없음, 1000px 이하 이름·판 숨김, 750px 가로 넘침 없음."""
    page = open_page(browser_site, width=1265)
    assert page.is_visible(".topbar .brand-name") and page.is_visible("#app-version")
    page.set_viewport_size({"width": 945, "height": 940})
    assert not page.is_visible(".topbar .brand-name") and not page.is_visible("#app-version")
    topbar_h = page.locator(".topbar").bounding_box()["height"]
    assert topbar_h <= 56
    tab_heights = page.eval_on_selector_all(".topbar .tab", "els => els.map(e => e.getBoundingClientRect().height)")
    assert max(tab_heights) <= 40, tab_heights
    page.set_viewport_size({"width": 750, "height": 750})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.errors == []


def test_channel_grid_max_three_per_row_and_switch_nowrap(browser_site):
    """채널 카드는 1265×1300·945×940에서 한 줄 최대 3개이고 '자동' 글자가 줄바꿈되지 않는다."""
    store = browser_site["store"]
    for i in range(5):
        store.add_channel(f"{i:032x}", f"채널{i}", f"ch{i}")
    page = open_page(browser_site, width=1265)
    page.wait_for_selector("#channel-list .card[data-channel]")
    for vw, vh in ((1265, 1300), (945, 940)):
        page.set_viewport_size({"width": vw, "height": vh})
        info = page.evaluate("""() => {
          const cards = [...document.querySelectorAll('#channel-list .card')];
          const firstTop = cards[0].getBoundingClientRect().top;
          const row1 = cards.filter(c => Math.abs(c.getBoundingClientRect().top - firstTop) <= 2).length;
          const wraps = [...document.querySelectorAll('#channel-list .switch')].map(sw => {
            const r = document.createRange();
            r.selectNodeContents(sw.lastChild);
            return r.getClientRects().length;
          });
          const maxH = Math.max(...[...document.querySelectorAll('#channel-list .switch')].map(e => e.getBoundingClientRect().height));
          return { row1, wraps, maxH };
        }""")
        assert info["row1"] <= 3, (vw, info)
        assert all(n == 1 for n in info["wraps"]), (vw, info)
        assert info["maxH"] <= 30, (vw, info)
    assert page.errors == []


def test_general_subtabs_deep_links_keyboard_back_tools_gate_and_chzzk_toggle(browser_site):
    """설정 > 일반 한 줄 서브탭(화면·파일 | 플랫폼 | 공통 | 켜진 플랫폼), 꺼진 탭 숨김·주소 안내, 옛 주소 호환."""
    page = open_page(browser_site, width=1280, hash_="#settings/record")
    # 녹화 탭에서 감시 주기 묶음이 빠졌고, 구형 일반 확장·플랫폼 알약 요소가 없다
    assert page.query_selector("#gate-group") is None
    assert page.query_selector("#optin-group") is None
    assert page.query_selector("#tools-group") is None
    assert page.query_selector("#gstab-ext") is None
    assert page.query_selector("#gspanel-ext") is None
    assert page.query_selector("#platform-pills") is None

    # 직접 딥링크: #settings/general -> 화면·파일
    page.goto(browser_site["url"] + "/#settings/general")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    assert page.get_attribute("#gstab-main", "aria-selected") == "true"
    assert page.get_attribute("#gstab-platform", "aria-selected") == "false"

    # 한 줄 서브탭 순서: 기본(치지직 켜짐, 유튜브·씨미 꺼짐)에서는 화면·파일 | 플랫폼 | 공통 | 치지직만 보인다
    tab_ids = page.eval_on_selector_all("#general-subtabs [role=tab]", "els => els.map(e => e.dataset.gstab)")
    assert tab_ids == ["main", "platform", "common", "chzzk"]
    assert page.locator("#gstab-youtube").count() == 0 and page.locator("#gstab-cime").count() == 0

    # 키보드 내비게이션(ArrowRight, End, Home) + 뒤로 가기
    page.focus("#gstab-main")
    page.keyboard.press("ArrowRight")
    page.wait_for_selector("#gspanel-platform:not([hidden])")
    assert hash_of(page) == "#settings/general/platform"
    assert page.get_attribute("#gstab-platform", "aria-selected") == "true"
    page.keyboard.press("End")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    assert hash_of(page) == "#settings/general/chzzk"
    page.go_back()
    page.wait_for_selector("#gspanel-platform:not([hidden])")
    assert hash_of(page) == "#settings/general/platform"
    page.keyboard.press("Home")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    assert hash_of(page) == "#settings/general"

    # 옛 주소 호환: #settings/general/ext -> #settings/general/common, #settings/general/platform/common -> #settings/general/common
    for legacy in ("#settings/general/ext", "#settings/general/platform/common"):
        page.goto(browser_site["url"] + "/" + legacy)
        page.wait_for_selector("#gspanel-common:not([hidden])")
        until(page, "location.hash === '#settings/general/common'")
        assert page.get_attribute("#gstab-common", "aria-selected") == "true"
        assert page.locator("#gspanel-common .extensions-list input").count() == 1
        assert page.is_visible("#gspanel-common .extensions-list input[name=downloads]")
        assert page.locator("#gspanel-common #extensions-note").count() == 1  # 적용 전 안내는 저장 뒤에만 보인다

    # 옛 주소 #settings/general/platform/chzzk -> #settings/general/chzzk
    page.goto(browser_site["url"] + "/#settings/general/platform/chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    until(page, "location.hash === '#settings/general/chzzk'")
    chzzk_exts = page.eval_on_selector_all("#gspanel-chzzk .extensions-list input", "els => els.map(e => e.name)")
    assert set(chzzk_exts) >= {"replay", "clips"} and "downloads" not in chzzk_exts
    assert page.locator("#gspanel-chzzk #extensions-note").count() == 1
    assert page.is_visible("#gspanel-chzzk [data-gate=chzzk]")
    assert page.locator("#gspanel-chzzk [data-optin]").count() == 0
    assert page.locator("#gspanel-chzzk [data-tool=yt-dlp]").count() == 0

    # 꺼진 플랫폼 탭 주소(#settings/general/youtube, #settings/general/platform/youtube) -> 플랫폼 탭을 열고 먼저 켜도록 안내
    for off_hash in ("#settings/general/youtube", "#settings/general/platform/youtube"):
        page.goto(browser_site["url"] + "/" + off_hash)
        page.wait_for_selector("#gspanel-platform:not([hidden])")
        until(page, "location.hash === '#settings/general/platform'")
        assert "먼저 켜야 합니다" in page.inner_text("#platform-disabled-notice")

    # 플랫폼 탭에는 켜기·끄기만 모인다(감시 주기·확장·외부 도구 없음)
    assert page.locator("#gspanel-platform [data-optin]").count() >= 3
    assert page.locator("#gspanel-platform [data-gate]").count() == 0
    assert page.locator("#gspanel-platform .extensions-list").count() == 0
    assert page.locator("#gspanel-platform [data-tool]").count() == 0

    # 유튜브 켜기 고지 창 취소
    page.click("[data-optin=youtube] button")
    page.wait_for_selector("dialog.notice-dialog[open]")
    page.click("dialog.notice-dialog button:has-text('취소')")

    # 저장하지 않은 일반 설정 변경 시 바깥 탭 이동 확인
    page.click("#gstab-main")
    page.wait_for_selector("#gspanel-main:not([hidden])")
    page.select_option("#settings-general-form [name=display_time_format]", "HH:MM:SS")
    page.click("#stab-record")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    assert "저장하지 않은 변경" in page.inner_text("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    assert visible_part(page) == "general"
    assert page.dialogs == [] and page.errors == []


def _no_extensions(h):
    h.store.set_extra({"ext:enabled": []})


@pytest.mark.parametrize("browser_site", [_no_extensions], indirect=True)
def test_platform_extensions_cross_group_deps_save_and_leave_confirm(browser_site):
    """묶음을 넘는 의존 안내(위치 포함), 저장 시 다른 묶음 체크 유지, 미저장 이동 확인, 2개 이상 플랫폼 확장은 공통 배치."""
    from live_recorder.core import extensions as ext_mod
    from live_recorder.core.extensions import Extension as FakeExtBase

    class MultiPlatformExt(FakeExtBase):
        name = "fakemulti"
        title = "공통 다중"
        description = "둘 이상의 플랫폼을 쓰는 시험 확장"
        version = "1.0"
        requires_platforms = ("chzzk", "youtube")

    class ThirdChzzkExt(FakeExtBase):
        name = "fakechzzk3"
        title = "치지직 셋째"
        description = "치지직 카드 높이·3개 배치 확인용 시험 확장"
        version = "1.0"
        requires_platforms = ("chzzk",)

    ext_mod.register(MultiPlatformExt())
    ext_mod.register(ThirdChzzkExt())
    try:
        page = open_page(browser_site, width=945, hash_="#settings/general/common")
        page.set_viewport_size({"width": 945, "height": 940})
        page.wait_for_selector("#gspanel-common:not([hidden])")
        # 2개 이상 플랫폼을 필요로 하는 확장은 공통에 놓인다
        common_exts = page.eval_on_selector_all("#gspanel-common .extensions-list input", "els => els.map(e => e.name)")
        assert "fakemulti" in common_exts and "fakechzzk3" not in common_exts
        assert "필요한 플랫폼: 치지직, 유튜브" in page.inner_text("#gspanel-common [data-ext=fakemulti]")

        # 치지직 탭에 확장 3개(다시보기·클립·치지직 셋째)가 있어도 945×940에서 세로 스크롤이 생기지 않는다
        page.click("#gstab-chzzk")
        page.wait_for_selector("#gspanel-chzzk:not([hidden])")
        chzzk_exts = page.eval_on_selector_all("#gspanel-chzzk .extensions-list input", "els => els.map(e => e.name)")
        assert set(chzzk_exts) == {"replay", "clips", "fakechzzk3"}
        m3 = page.evaluate("""() => ({
          innerW: window.innerWidth, innerH: window.innerHeight,
          scrollW: document.documentElement.scrollWidth,
          scrollH: document.documentElement.scrollHeight
        })""")
        assert m3["scrollW"] <= m3["innerW"] + 1 and m3["scrollH"] <= m3["innerH"] + 1, m3

        # 1) 공통 › 다운로드가 꺼진 상태에서 치지직 › 다시보기 켜기 시도 -> 위치 포함 토스트, 체크 안 됨
        replay_box = page.locator("#gspanel-chzzk .extensions-list input[name=replay]")
        replay_box.click()
        page.wait_for_selector("#toast.error")
        assert "공통 › 다운로드" in page.inner_text("#toast")
        assert not replay_box.is_checked()

        # 2) 공통에서 downloads 체크 후 미저장 상태에서 플랫폼/화면·파일 탭으로 이동 시 확인 줄
        page.click("#gstab-common")
        page.wait_for_selector("#gspanel-common:not([hidden])")
        page.check("#gspanel-common .extensions-list input[name=downloads]")
        page.click("#gstab-platform")
        page.wait_for_selector("#general-subtabs + .inline-confirm")
        assert "저장하지 않은 변경" in page.inner_text("#general-subtabs + .inline-confirm")
        page.click("#general-subtabs + .inline-confirm button:has-text('취소')")
        assert page.is_checked("#gspanel-common .extensions-list input[name=downloads]")

        # 3) 치지직 탭으로 이동해 replay 체크 후 저장 -> 모든 묶음 체크가 함께 저장되고 새로고침 후에도 유지됨
        puts = []
        page.on("request", lambda r: puts.append(json.loads(r.post_data)) if r.method == "PATCH" and r.url.endswith("/api/extensions") else None)
        page.click("#gstab-chzzk")
        page.wait_for_selector("#gspanel-chzzk:not([hidden])")
        page.check("#gspanel-chzzk .extensions-list input[name=replay]")
        page.click("#gspanel-chzzk .extensions-form button[type=submit]")
        bar = page.locator("#gspanel-chzzk .inline-confirm")
        bar.wait_for(state="visible")
        assert "서버를 다시 시작해야 적용" in bar.inner_text()
        with page.expect_response("**/api/extensions"):
            bar.locator("button", has_text="저장").click()
        assert puts and puts[-1]["changes"] == {"downloads": True, "replay": True}
        assert "아직 적용되지 않았습니다" in page.inner_text("#gspanel-chzzk #extensions-note")

        page.reload()
        page.wait_for_selector("#gspanel-chzzk:not([hidden])")
        assert page.is_checked("#gspanel-chzzk .extensions-list input[name=replay]")
        page.click("#gstab-common")
        page.wait_for_selector("#gspanel-common:not([hidden])")
        assert page.is_checked("#gspanel-common .extensions-list input[name=downloads]")
        assert "아직 적용되지 않았습니다" in page.inner_text("#gspanel-common #extensions-note")

        # 4) 공통에서 downloads 끄기 -> 다른 묶음(치지직 › 다시보기) 위치 포함 확인 줄
        page.uncheck("#gspanel-common .extensions-list input[name=downloads]")
        page.wait_for_selector("#gspanel-common .inline-confirm")
        assert "치지직 › 다시보기" in page.inner_text("#gspanel-common .inline-confirm")
        page.click("#gspanel-common .inline-confirm button:has-text('취소')")
        assert page.is_checked("#gspanel-common .extensions-list input[name=downloads]")

        assert page.dialogs == [] and page.errors == []
    finally:
        ext_mod.unregister("fakemulti")
        ext_mod.unregister("fakechzzk3")


def _enable_all_platforms(h):
    h.store.set_extra({"ext:enabled": ["downloads", "replay", "clips", "youtube_video", "cime_media"]})
    h.store.set_platform_enabled("youtube", True)
    h.store.set_platform_enabled("cime", True)


@pytest.mark.parametrize("browser_site", [_enable_all_platforms], indirect=True)
def test_settings_general_and_record_viewports(browser_site):
    """설정 > 일반 여섯 탭(화면·파일|플랫폼|공통|치지직|유튜브|씨미) 945×940 한 줄·스크롤 0, 750px 넘침 없음, 4개 뷰포트 측정."""
    page = open_page(browser_site, width=945, hash_="#settings/general")
    page.set_viewport_size({"width": 945, "height": 940})
    page.wait_for_selector("#general-subtabs")
    # 945px에서 여섯 탭이 /api/platforms 순서대로 한 줄에 다 보인다
    expected_tabs = ["main", "platform", "common"] + page.evaluate(
        "() => fetch('/api/platforms', {credentials: 'same-origin'}).then(r => r.json()).then(d => d.platforms.map(p => p.id))"
    )
    tab_info = page.evaluate("""() => {
      const bar = document.getElementById('general-subtabs');
      const btns = [...bar.querySelectorAll('[role=tab]')];
      return {
        ids: btns.map(b => b.dataset.gstab),
        tops: btns.map(b => Math.round(b.getBoundingClientRect().top)),
        barScrollW: bar.scrollWidth,
        barClientW: bar.clientWidth,
      };
    }""")
    assert tab_info["ids"] == expected_tabs and len(tab_info["ids"]) == 6
    assert max(tab_info["tops"]) - min(tab_info["tops"]) <= 2, tab_info
    assert tab_info["barScrollW"] <= tab_info["barClientW"] + 1, tab_info

    routes = [
        ("general_main", "#settings/general", "#gspanel-main:not([hidden])"),
        ("general_platform", "#settings/general/platform", "#gspanel-platform:not([hidden])"),
        ("general_common", "#settings/general/common", "#gspanel-common:not([hidden])"),
        ("general_chzzk", "#settings/general/chzzk", "#gspanel-chzzk:not([hidden])"),
        ("general_youtube", "#settings/general/youtube", "#gspanel-youtube:not([hidden])"),
        ("general_cime", "#settings/general/cime", "#gspanel-cime:not([hidden])"),
        ("record", "#settings/record", "#spanel-record:not([hidden])"),
    ]
    out_path = os.environ.get("LR_MEASURE_OUT")
    measured = []
    for name, h, sel in routes:
        for vw, vh in ((945, 940), (1265, 1300), (1905, 940), (750, 750)):
            page.set_viewport_size({"width": vw, "height": vh})
            page.goto(browser_site["url"] + "/" + h)
            page.wait_for_selector(sel)
            m = page.evaluate("""() => ({
              innerW: window.innerWidth, innerH: window.innerHeight,
              scrollW: document.documentElement.scrollWidth,
              scrollH: document.documentElement.scrollHeight
            })""")
            measured.append({"route": name, "viewport": f"{vw}x{vh}", **m})
            assert m["scrollW"] <= m["innerW"] + 1, (name, vw, vh, m)
            if (vw, vh) == (945, 940):
                assert m["scrollH"] <= m["innerH"] + 1, (name, vw, vh, m)
    if out_path:
        Path(out_path).write_text(json.dumps(measured, ensure_ascii=False, indent=2), encoding="utf-8")
    assert page.errors == []


def _enable_downloads_and_yt(h):
    h.store.set_extra({"ext:enabled": ["downloads"]})
    h.store.set_platform_enabled("youtube", True)


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
def test_chzzk_toggle_uses_confirm_not_notice_in_ui(browser_site):
    """플랫폼 탭 켜기·끄기에 따라 플랫폼 서브탭이 나타나고 사라지며, 외부 도구는 켜진 플랫폼 탭에만 보인다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general/youtube")
    page.wait_for_selector("#gspanel-youtube:not([hidden])")
    page.wait_for_selector("#gspanel-youtube [data-tool=yt-dlp]")
    assert page.is_visible("#gspanel-youtube [data-tool=yt-dlp]")
    assert page.locator("#gspanel-youtube [data-optin]").count() == 0

    page.click("#gstab-chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    assert page.locator("#gspanel-chzzk [data-tool=yt-dlp]").count() == 0

    # 플랫폼 탭에서 치지직 끄기 -> 치지직 서브탭이 사라짐, 켜기 -> 다시 나타남
    page.click("#gstab-platform")
    page.wait_for_selector("[data-optin=chzzk] button")
    page.click("[data-optin=chzzk] button")
    page.wait_for_selector("[data-optin=chzzk] .inline-confirm")
    page.click("[data-optin=chzzk] .inline-confirm button.danger")
    until(page, "document.querySelector('[data-optin=chzzk] .badge')?.textContent === '꺼짐'", timeout=15)
    assert page.locator("#gstab-chzzk").count() == 0
    assert page.dialogs == [] and page.query_selector("dialog.notice-dialog") is None

    page.click("[data-optin=chzzk] button")
    page.wait_for_selector("[data-optin=chzzk] .inline-confirm")
    page.click("[data-optin=chzzk] .inline-confirm button.primary")
    until(page, "document.querySelector('[data-optin=chzzk] .badge')?.textContent === '켜짐'", timeout=15)
    assert page.locator("#gstab-chzzk").count() == 1
    assert page.dialogs == [] and page.query_selector("dialog.notice-dialog") is None

    # 유튜브 끄기 -> 유튜브 서브탭이 사라지고 주소 직접 접근 시 플랫폼 탭 안내
    page.click("[data-optin=youtube] button")
    page.wait_for_selector("[data-optin=youtube] .inline-confirm")
    page.click("[data-optin=youtube] .inline-confirm button.danger")
    until(page, "document.querySelector('[data-optin=youtube] .badge')?.textContent === '꺼짐'", timeout=15)
    assert page.locator("#gstab-youtube").count() == 0
    page.goto(browser_site["url"] + "/#settings/general/youtube")
    page.wait_for_selector("#gspanel-platform:not([hidden])")
    assert "먼저 켜야 합니다" in page.inner_text("#platform-disabled-notice")
    assert page.errors == []


def test_record_and_account_inner_subtabs_persist_scroll_and_keys_hidden(browser_site):
    """설정 > 녹화·계정 안쪽 서브탭: 주소·뒤로 가기·키보드, 녹화 서브탭 간 입력 유지 및 일괄 저장, 토큰/접근 키 칸 안 스크롤, 접근 키 숨김 조건."""
    page = open_page(browser_site, width=945, hash_="#settings/record")
    page.set_viewport_size({"width": 945, "height": 940})
    page.wait_for_selector("#rspanel-main:not([hidden])")
    assert page.get_attribute("#rstab-main", "aria-selected") == "true"

    # 녹화 서브탭 딥링크·뒤로 가기·키보드
    page.goto(browser_site["url"] + "/#settings/record/merge")
    page.wait_for_selector("#rspanel-merge:not([hidden])")
    assert page.get_attribute("#rstab-merge", "aria-selected") == "true"
    page.goto(browser_site["url"] + "/#settings/record/nope")
    page.wait_for_selector("#rspanel-main:not([hidden])")
    until(page, "location.hash === '#settings/record'")

    page.focus("#rstab-main")
    page.keyboard.press("ArrowRight")
    page.wait_for_selector("#rspanel-merge:not([hidden])")
    assert hash_of(page) == "#settings/record/merge"
    page.keyboard.press("End")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    assert hash_of(page) == "#settings/record/name"
    page.go_back()
    page.wait_for_selector("#rspanel-merge:not([hidden])")
    assert hash_of(page) == "#settings/record/merge"
    page.keyboard.press("Home")
    page.wait_for_selector("#rspanel-main:not([hidden])")
    assert hash_of(page) == "#settings/record"

    # 세 안쪽 탭을 옮겨도 입력이 유지되고 확인 줄이 뜨지 않으며, 한 번 저장으로 전부 저장된다
    sent = []
    page.on("request", lambda r: sent.append(json.loads(r.post_data)) if r.method == "PATCH" and r.url.endswith("/api/settings") else None)
    page.fill("#settings-form [name=min_free_gib]", "7.5")
    page.click("#rstab-merge")
    page.wait_for_selector("#rspanel-merge:not([hidden])")
    assert page.locator(".inline-confirm").count() == 0
    was_merge = page.is_checked("#settings-form [name=merge_auto]")
    page.uncheck("#settings-form [name=merge_auto]") if was_merge else page.check("#settings-form [name=merge_auto]")
    page.click("#rstab-name")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    assert page.locator(".inline-confirm").count() == 0
    until(page, "document.querySelectorAll('#token-rows .token-row').length === 11")

    # 토큰 표: 945×940에서 칸 안 스크롤 + 스티키 머리줄 + 클릭 삽입
    tok_info = page.evaluate("""() => {
      const wrap = document.querySelector('#token-help .token-table-wrap');
      const head = document.querySelector('#token-help .token-head');
      const before = head.getBoundingClientRect().top;
      wrap.scrollTop = 100;
      const after = head.getBoundingClientRect().top;
      return {
        overflows: wrap.scrollHeight > wrap.clientHeight,
        stickyOk: Math.abs(after - before) <= 1.5,
        sh: document.documentElement.scrollHeight,
        ih: window.innerHeight,
      };
    }""")
    assert tok_info["overflows"] and tok_info["stickyOk"], tok_info
    assert tok_info["sh"] <= tok_info["ih"] + 1, tok_info
    # 낮은 창에서도 토큰 표가 저장 단추를 덮지 않는다
    page.set_viewport_size({"width": 750, "height": 940})
    top = page.evaluate("document.querySelector('.topbar').getBoundingClientRect().height")
    for h in (600, 712, 750):
        page.set_viewport_size({"width": 750, "height": h})
        got = page.evaluate("""() => {
          const b = document.querySelector('#settings-form > .form-actions button[type=submit]');
          b.scrollIntoView({block: 'center'});
          const r = b.getBoundingClientRect(), t = document.querySelector('#token-help').getBoundingClientRect();
          return [r.top - t.bottom, [.2, .5, .8].every(y => document.elementFromPoint(r.left + r.width / 2, r.top + r.height * y) === b),
                  document.querySelector('.topbar').getBoundingClientRect().height];
        }""")
        assert got[0] >= 0 and got[1] and got[2] == top, (h, got, top)
    page.set_viewport_size({"width": 945, "height": 940})
    page.fill("#settings-form [name=filename_pattern]", "X")
    page.click("#token-rows .token-insert >> text='{date}'")
    assert page.input_value("#settings-form [name=filename_pattern]") == "X{date}"

    # 다시 녹화·마무리로 옮겨도 입력이 그대로 있고, 저장 한 번으로 세 탭 키가 모두 전송된다
    page.click("#rstab-main")
    page.wait_for_selector("#rspanel-main:not([hidden])")
    assert page.input_value("#settings-form [name=min_free_gib]") == "7.5"
    page.click("#settings-form button[type=submit]")
    page.wait_for_selector("#toast:has-text('설정을 저장')")
    assert sent[-1] == {
        "min_free_bytes": round(7.5 * 1024 ** 3),
        "merge_auto": not was_merge,
        "filename_pattern": "X{date}",
    }

    # 계정·보안 서브탭: 주소·뒤로 가기·키보드·미저장 확인 줄·접근 키 10개 칸 안 스크롤
    for i in range(10):
        browser_site["app"].state.keys.create(f"k{i:02d}", "view", "none")
    page.goto(browser_site["url"] + "/#settings/account")
    page.wait_for_selector("#akpanel-main:not([hidden])")
    until(page, "!document.getElementById('astab-keys').hidden")
    page.focus("#astab-main")
    page.keyboard.press("ArrowRight")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert hash_of(page) == "#settings/account/password"
    page.keyboard.press("End")
    page.wait_for_selector("#akpanel-keys:not([hidden])")
    assert hash_of(page) == "#settings/account/keys"
    until(page, "document.querySelectorAll('#apikeys-table tbody tr').length >= 10")
    keys_info = page.evaluate("""() => {
      const wrap = document.querySelector('.apikeys-table-wrap');
      const th = document.querySelector('#apikeys-table thead th');
      const before = th.getBoundingClientRect().top;
      wrap.scrollTop = 120;
      const after = th.getBoundingClientRect().top;
      return {
        overflows: wrap.scrollHeight > wrap.clientHeight,
        stickyOk: Math.abs(after - before) <= 1.5,
        sh: document.documentElement.scrollHeight,
        ih: window.innerHeight,
      };
    }""")
    assert keys_info["overflows"] and keys_info["stickyOk"], keys_info
    assert keys_info["sh"] <= keys_info["ih"] + 1, keys_info

    page.go_back()
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert hash_of(page) == "#settings/account/password"
    page.fill("#password-form [name=current]", "dirty")
    page.click("#astab-main")
    page.wait_for_selector("#account-subtabs + .inline-confirm")
    page.click("#account-subtabs + .inline-confirm button:has-text('버리고 옮기기')")
    page.wait_for_selector("#akpanel-main:not([hidden])")
    assert page.dialogs == [] and page.errors == []


@pytest.fixture
def disable_api_keys_env(monkeypatch):
    monkeypatch.setenv("LIVE_RECORDER_API_KEYS", "off")


def test_account_keys_tab_hidden_when_disabled(disable_api_keys_env, browser_site):
    """LIVE_RECORDER_API_KEYS=off 설치에서는 접근 키 탭이 숨겨지고 주소 접근 시 로그인 탭으로 돌아간다."""
    page = open_page(browser_site, width=945, hash_="#settings/account/keys")
    page.wait_for_selector("#akpanel-main:not([hidden])")
    until(page, "location.hash === '#settings/account'")
    assert page.is_hidden("#astab-keys")
    assert page.is_hidden("#apikeys-group")
    page.focus("#astab-main")
    page.keyboard.press("End")
    page.wait_for_selector("#akpanel-password:not([hidden])")
    assert hash_of(page) == "#settings/account/password"
    assert page.dialogs == [] and page.errors == []


def _hold(page, pattern, method="GET"):
    """pattern에 맞는 첫 요청 하나를 붙잡는다. 붙잡은 route 목록을 돌려준다(시험이 풀어 준다)."""
    held = []

    def handler(route):
        if route.request.method != method or held:
            return route.continue_()
        held.append(route)

    page.route(pattern, handler)
    return held


def _wait_held(page, held, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not held:
        assert time.monotonic() < deadline, "붙잡을 요청이 오지 않았다"
        page.wait_for_timeout(25)  # Playwright의 사건(route)이 돌게 기다린다


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
def test_unchanged_platform_list_keeps_open_confirm(browser_site):
    """설정에 들어가며 다시 읽은 플랫폼 값이 같으면 그사이 연 확인 줄이 남고 그 확인으로 켜진다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general/platform")
    page.wait_for_selector("[data-optin=chzzk] button")
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/chzzk/enable") else None)
    held = _hold(page, "**/api/tools")  # 끈 뒤 새로 열린 화면이 설정에 들어가며 다시 읽는 묶음을 붙잡는다
    page.click("[data-optin=chzzk] button")
    page.click("[data-optin=chzzk] .inline-confirm button.danger")
    until(page, "document.querySelector('[data-optin=chzzk] .badge')?.textContent === '꺼짐'", timeout=15)
    _wait_held(page, held)
    page.click("[data-optin=chzzk] button")
    confirm = page.wait_for_selector("[data-optin=chzzk] .inline-confirm button.primary")
    assert page.locator("#gspanel-youtube [data-tool=yt-dlp]").count() == 0
    held[0].continue_()
    # 도구 칸은 붙잡았던 응답이 와야 그려지므로, 이것이 보이면 다시 그리기가 끝난 것이다
    until(page, "document.querySelector('#gspanel-youtube [data-tool=yt-dlp]') !== null")
    assert confirm.evaluate("(node) => node.isConnected")
    confirm.click()
    until(page, "document.querySelector('[data-optin=chzzk] .badge')?.textContent === '켜짐'", timeout=15)
    assert len(posts) == 1
    assert page.errors == []


def _row_off(row):
    row["enabled"] = False


def _row_blocked(row):
    row["disable_blocked"] = "시험용으로 막은 까닭입니다"


def _row_name(row):
    row["name"] = "이름이 바뀐 플랫폼"


def _row_notice(row):
    row["notice"] = {**row["notice"], "disable_label": "바뀐 끄기 단추"}


def _row_opt(row):
    row["opt_in"] = row["opt_out"] = False


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
@pytest.mark.parametrize("change, probe", [
    (_row_off, "row.querySelector('.badge').textContent === '꺼짐'"),
    (_row_blocked, "row.querySelector('.platform-note').textContent === '시험용으로 막은 까닭입니다' && row.querySelector('button').disabled"),
    (_row_name, "row.querySelector('h2').textContent === '이름이 바뀐 플랫폼'"),
    (_row_notice, "row.querySelector('button').textContent === '바뀐 끄기 단추'"),
    (_row_opt, "row.querySelector('button') === null"),
], ids=["enabled", "disable_blocked", "name", "notice", "opt"])
def test_changed_platform_value_redraws_list(browser_site, change, probe):
    """다시 읽은 플랫폼 값이 하나라도 달라지면 목록을 새로 그리고 옛 확인 줄을 닫는다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general/platform")
    until(page, "document.querySelector('#gspanel-youtube [data-tool=yt-dlp]') !== null")
    page.click("[data-optin=chzzk] button")
    page.wait_for_selector("[data-optin=chzzk] .inline-confirm")

    def altered(route):
        response = route.fetch()
        body = response.json()
        change(next(p for p in body["platforms"] if p["id"] == "chzzk"))
        route.fulfill(response=response, json=body)

    page.route("**/api/platforms", altered)
    page.evaluate("refreshPlatformsAndTools()")
    assert page.evaluate(f"(() => {{ const row = document.querySelector('[data-optin=chzzk]'); return {probe}; }})()")
    assert page.locator("[data-optin=chzzk] .inline-confirm").count() == 0
    assert page.errors == []


def test_platform_disabled_notice_redraws_list(browser_site):
    """꺼진 플랫폼 탭 주소로 들어오면 안내 글이 나타나고, 플랫폼 탭을 다시 누르면 사라진다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general/platform")
    page.wait_for_selector("[data-optin=youtube]")
    assert page.locator("#platform-disabled-notice").count() == 0
    page.evaluate("location.hash = '#settings/general/youtube'")
    page.wait_for_selector("#platform-disabled-notice")
    page.click("#gstab-platform")
    until(page, "document.getElementById('platform-disabled-notice') === null")
    assert page.errors == []


GENERAL_FORM = "#settings-general-form"
DATE_SHAPE = GENERAL_FORM + " [name=display_date_format]"
TIME_SHAPE = GENERAL_FORM + " [name=display_time_format]"


def _patches(page):
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json)
            if r.method == "PATCH" and r.url.endswith("/api/settings") else None)
    return sent


def _reopen_settings(page, sub="general"):
    """다른 메뉴에 갔다가 돌아와 설정을 다시 읽는다."""
    page.click('nav.tabs button.tab[data-view="channels"]')
    page.wait_for_selector("#view-channels:not([hidden])")
    page.click('nav.tabs button.tab[data-view="settings"]')
    page.wait_for_selector(f"#spanel-{sub}:not([hidden])")


def _open_general_before_response(browser_site):
    """설정 응답을 붙잡은 채 일반 탭을 연다. 서버 값은 화면의 기본값과 다르게 둔다."""
    browser_site["store"].set_settings({"display_date_format": "YYYY.MM.DD", "display_time_format": "HH:MM:SS",
                                        "fm_zip_max_gib": 55})
    page = open_page(browser_site, width=1280)
    held = _hold(page, "**/api/settings")
    page.click('nav.tabs button.tab[data-view="settings"]')
    page.click("#stab-general")
    page.wait_for_selector(GENERAL_FORM + ":visible")
    _wait_held(page, held)
    return page, held


def test_late_settings_response_keeps_edited_field(browser_site):
    """설정 응답 전에 고친 칸은 그대로 두고 나머지만 서버 값으로 채우며, 저장하면 고친 칸만 보낸다."""
    page, held = _open_general_before_response(browser_site)
    sent = _patches(page)
    page.select_option(DATE_SHAPE, "MM/DD")
    page.check(GENERAL_FORM + " [name=fm_show_hidden]")
    held[0].continue_()
    until(page, f"document.querySelector('{TIME_SHAPE}').value === 'HH:MM:SS'")
    assert page.input_value(DATE_SHAPE) == "MM/DD"
    assert page.is_checked(GENERAL_FORM + " [name=fm_show_hidden]")
    assert page.input_value(GENERAL_FORM + " [name=fm_zip_max_gib]") == "55"
    # 예시도 고른 모양을 따른다(서버 값의 모양은 점으로 나뉜다)
    assert re.match(r"\d\d/\d\d ", page.inner_text("#display-example"))
    page.click("#stab-record")  # 고친 칸이 남았으므로 떠날 때 묻는다
    page.click("#settings-tabs + .inline-confirm button:has-text('취소')")
    page.click(GENERAL_FORM + " button[type=submit]")
    until(page, "document.getElementById('toast').textContent.includes('저장')")
    assert sent == [{"display_date_format": "MM/DD", "fm_show_hidden": True}]
    # 저장한 뒤에는 잊는다. 서버 값이 바뀌면 다시 읽을 때 따라간다
    browser_site["store"].set_settings({"display_date_format": "YY.MM.DD"})
    _reopen_settings(page)
    until(page, f"document.querySelector('{DATE_SHAPE}').value === 'YY.MM.DD'")
    assert page.errors == []


def test_late_settings_response_keeps_typed_field_still_focused(browser_site):
    """글자를 치기만 하고 칸을 벗어나지 않은 값(change 사건이 아직 없다)도 늦게 온 응답이 덮지 않는다."""
    page, held = _open_general_before_response(browser_site)
    sent = _patches(page)
    box = GENERAL_FORM + " [name=fm_zip_max_gib]"
    page.focus(box)
    page.keyboard.press("Control+A")
    page.keyboard.type("77")
    assert page.evaluate(f"document.activeElement === document.querySelector('{box}')")
    held[0].continue_()
    until(page, f"document.querySelector('{TIME_SHAPE}').value === 'HH:MM:SS'")
    assert page.input_value(box) == "77"
    page.click(GENERAL_FORM + " button[type=submit]")
    until(page, "document.getElementById('toast').textContent.includes('저장')")
    assert sent == [{"fm_zip_max_gib": 77}]
    assert page.errors == []


def test_edit_equal_to_server_value_is_not_a_change(browser_site):
    """응답 전에 고른 값이 서버 값과 같으면 바뀐 것이 없고, 다음에 다시 읽을 때도 붙들지 않는다."""
    page, held = _open_general_before_response(browser_site)
    sent = _patches(page)
    page.select_option(DATE_SHAPE, "YYYY.MM.DD")
    held[0].continue_()
    until(page, f"document.querySelector('{TIME_SHAPE}').value === 'HH:MM:SS'")
    page.click(GENERAL_FORM + " button[type=submit]")
    until(page, "document.getElementById('toast').textContent === '바뀐 값이 없습니다'")
    assert sent == []
    browser_site["store"].set_settings({"display_date_format": "YY.MM.DD"})
    _reopen_settings(page)
    until(page, f"document.querySelector('{DATE_SHAPE}').value === 'YY.MM.DD'")
    assert page.errors == []


def test_discard_forgets_edited_field(browser_site):
    """변경을 버리고 나가면 고친 칸을 잊는다. 다시 들어오면 서버 값을 따른다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general")
    page.select_option(DATE_SHAPE, "MM/DD")
    page.click('nav.tabs button.tab[data-view="channels"]')
    page.click(".inline-confirm button:has-text('버리고')")
    page.wait_for_selector("#view-channels:not([hidden])")
    browser_site["store"].set_settings({"display_date_format": "YY.MM.DD"})
    page.click('nav.tabs button.tab[data-view="settings"]')
    until(page, f"document.querySelector('{DATE_SHAPE}').value === 'YY.MM.DD'")
    assert page.errors == []


def test_late_settings_response_keeps_rebuilt_event_box(browser_site):
    """다시 채울 때 새로 만드는 알림 사건 칸도, 다시 읽는 사이 고친 것은 남는다."""
    page = open_page(browser_site, width=1280, hash_="#settings/notify")
    until(page, "document.querySelector('#event-list input') !== null")
    box = "#event-list input:not([disabled])"
    name = page.get_attribute(box, "name")
    was = page.is_checked(box)
    browser_site["store"].set_settings({"notify_dedupe_seconds": 999})
    held = _hold(page, "**/api/settings")
    sent = _patches(page)
    _reopen_settings(page, "notify")
    _wait_held(page, held)
    page.click(box)
    held[0].continue_()
    until(page, "document.querySelector('#settings-notify-form [name=notify_dedupe_seconds]').value === '999'")
    assert page.is_checked(box) is not was
    page.click("#settings-notify-form button[type=submit]")
    until(page, "document.getElementById('toast').textContent.includes('저장')")
    assert sent == [{name: not was}]
    assert page.errors == []


def test_late_settings_response_keeps_token_table_shape(browser_site):
    """녹화 탭에서 응답 전에 고른 파일 이름 날짜 모양은 토큰 설명 표의 예시에도 남는다."""
    page = open_page(browser_site, width=1280)
    held = _hold(page, "**/api/settings")
    page.click('nav.tabs button.tab[data-view="settings"]')
    page.click("#rstab-name")
    page.wait_for_selector("#rspanel-name:not([hidden])")
    _wait_held(page, held)
    select = "#settings-form [name=filename_date_format]"
    values = page.eval_on_selector_all(select + " option", "(nodes) => nodes.map((n) => n.value)")
    stored = browser_site["store"].get_settings().filename_date_format
    picked = next(v for v in values if v != stored)
    queries = []
    page.on("request", lambda r: queries.append(r.url) if "/api/settings/filename-tokens" in r.url else None)
    page.select_option(select, picked)
    held[0].continue_()
    until(page, "document.querySelector('#settings-form [name=rewind_seconds]').value !== ''")
    assert page.input_value(select) == picked
    assert queries and f"date_format={quote_plus(picked)}&" in queries[-1], queries
    assert page.errors == []


def test_second_late_settings_response_keeps_edited_field(browser_site):
    """설정 탭을 다시 눌러 읽기가 둘이 된 때도 두 번째 응답까지 고친 칸을 덮지 않는다."""
    page = open_page(browser_site, width=1280)
    held = []
    page.route("**/api/settings", lambda route: held.append(route))
    tab = 'nav.tabs button.tab[data-view="settings"]'
    page.click(tab)
    page.click(tab)  # 아직 고친 것이 없어 한 번 더 읽는다
    page.click("#stab-general")
    deadline = time.monotonic() + 10
    while len(held) < 2:
        assert time.monotonic() < deadline, "읽기 둘이 오지 않았다"
        page.wait_for_timeout(25)
    page.select_option(DATE_SHAPE, "MM/DD")
    for index, size in enumerate((55, 56)):
        browser_site["store"].set_settings({"fm_zip_max_gib": size})  # 응답이 채워졌는지 보는 표지
        held[index].continue_()
        until(page, f"document.querySelector('{GENERAL_FORM} [name=fm_zip_max_gib]').value === '{size}'")
        assert page.input_value(DATE_SHAPE) == "MM/DD"
    assert page.errors == []


def test_saved_tab_shows_server_value_not_typed_text(browser_site):
    """저장 뒤에는 고친 칸도 서버 값으로 채운다. 적은 글을 붙들지 않는다."""
    page = open_page(browser_site, width=1280, hash_="#settings/general")
    size = GENERAL_FORM + " [name=fm_zip_max_gib]"
    page.fill(size, "055")
    page.click(GENERAL_FORM + " button[type=submit]")
    until(page, f"document.querySelector('{size}').value === '55'")
    assert page.errors == []


# ---- 다시 읽은 값이 그대로인 설정 칸은 다시 그리지 않는다 ----


def _open_general(browser_site, sub):
    """설정을 열며 읽는 것이 끝난 뒤(접근 키까지 읽은 뒤) 일반의 그 안쪽 탭을 연다."""
    page = open_page(browser_site, width=1280)
    with page.expect_response("**/api/keys"):
        page.click('nav.tabs button.tab[data-view="settings"]')
    page.click("#stab-general")
    page.click(f"#gstab-{sub}")
    page.wait_for_selector(f"#gspanel-{sub}:not([hidden])")
    return page


def _altered(page, pattern, change):
    """그 뒤의 GET 응답 본문을 change로 바꿔 내려 준다."""
    def handler(route):
        if route.request.method != "GET":
            return route.continue_()
        response = route.fetch()
        body = response.json()
        change(body)
        route.fulfill(response=response, json=body)

    page.route(pattern, handler)


def _platform_of(body, pid):
    return next(p for p in body["platforms"] if p["id"] == pid)


def _release_platforms(page, route, pid):
    """붙잡은 플랫폼 응답을 풀되 pid 줄의 단추 글만 바꾼다. 그 글이 보이면 다시 그리기가 끝난 것이다."""
    response = route.fetch()
    body = response.json()
    row = _platform_of(body, pid)
    row["notice"] = {**row["notice"], "enable_label": "다시 읽음", "disable_label": "다시 읽음"}
    route.fulfill(response=response, json=body)
    until(page, f"document.querySelector('[data-optin={pid}] button')?.textContent === '다시 읽음'")


def _reread_held(page, sub="general"):
    """설정을 다시 열고 그때 읽는 플랫폼 응답을 붙잡는다."""
    held = _hold(page, "**/api/platforms")
    _reopen_settings(page, sub)
    _wait_held(page, held)
    return held


def _requests(page, method, suffix):
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json if r.post_data else None)
            if r.method == method and r.url.endswith(suffix) else None)
    return sent


DOWNLOADS_BOX = "#gspanel-common .extensions-list input[name=downloads]"


def test_unchanged_common_card_keeps_dependents_confirm(browser_site):
    """다시 읽은 확장 값이 같으면 함께 끄기 확인 줄과 끈 상자가 남고, 확인한 대로 저장된다."""
    page = _open_general(browser_site, "common")
    puts = _requests(page, "PATCH", "/api/extensions")
    held = _reread_held(page)
    page.click(DOWNLOADS_BOX)
    confirm = page.wait_for_selector("#gspanel-common .inline-confirm button.danger")
    _release_platforms(page, held[0], "youtube")
    assert confirm.evaluate("(node) => node.isConnected")
    assert not page.is_checked(DOWNLOADS_BOX)
    confirm.click()
    assert not page.is_checked(DOWNLOADS_BOX)
    page.click("#gspanel-common .extensions-form button[type=submit]")
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-common .inline-confirm button.primary")
    assert puts == [{"changes": {"downloads": False, "replay": False, "clips": False}}]
    assert page.errors == []


def _ext_of(body, name):
    return next(x for x in body["extensions"] if x["name"] == name)


def _ext_enabled(body):
    _ext_of(body, "downloads")["enabled"] = False


def _ext_text(body):
    _ext_of(body, "downloads")["description"] = "바뀐 확장 설명"


def _ext_restart(body):
    body["restart_needed"] = True


@pytest.mark.parametrize("change, probe", [
    (_ext_enabled, "!card.querySelector('input[name=downloads]').checked"),
    (_ext_text, "card.textContent.includes('바뀐 확장 설명')"),
    (_ext_restart, "!card.querySelector('.extensions-note').hidden"),
], ids=["enabled", "list", "restart_needed"])
def test_changed_extension_value_redraws_common_card(browser_site, change, probe):
    """다시 읽은 확장 값이 달라지면 공통 카드를 새로 그리고 옛 확인 줄을 닫는다."""
    page = _open_general(browser_site, "common")
    page.click("#gspanel-common .extensions-form button[type=submit]")
    page.wait_for_selector("#gspanel-common .inline-confirm")
    before = page.query_selector("#plat-card-common")
    _altered(page, "**/api/extensions", change)
    page.evaluate("refreshPlatformsAndTools()")
    assert not before.evaluate("(node) => node.isConnected")
    assert page.evaluate(f"(() => {{ const card = document.getElementById('plat-card-common'); return {probe}; }})()")
    assert page.locator("#gspanel-common .inline-confirm").count() == 0
    assert page.errors == []


TOOL = "#gspanel-youtube [data-tool=yt-dlp]"
GATE = "#gspanel-chzzk [data-gate=chzzk]"
SCAN = GATE + " input[aria-label$='스캔 주기(초)']"
REPLAY_BOX = "#gspanel-chzzk .extensions-list input[name=replay]"


def _fake_tool_action(page, status=200, body=None):
    """도구 조작은 바깥으로 나가지 않게 대신 답한다."""
    sent = []

    def handler(route):
        sent.append(route.request.url)
        route.fulfill(status=status, json=body or {"message": "이미 최신 판입니다"})

    page.route("**/api/tools/*/*", handler)
    return sent


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
def test_unchanged_panel_keeps_tool_confirm(browser_site):
    """다시 읽은 값이 같은 플랫폼 패널은 외부 도구의 확인 줄이 남고, 조작 뒤 값이 같으면 단추가 풀리며 결과 글이 남는다."""
    page = _open_general(browser_site, "youtube")
    posts = _fake_tool_action(page)
    held = _reread_held(page)
    button = TOOL + " button.primary:not(.inline-confirm button)"
    page.click(button)
    confirm = page.wait_for_selector(TOOL + " .inline-confirm button.primary")
    other = page.query_selector("#plat-card-chzzk")
    _release_platforms(page, held[0], "chzzk")
    assert confirm.evaluate("(node) => node.isConnected")
    assert not other.evaluate("(node) => node.isConnected")  # 값이 달라진 패널만 새로 그렸다
    with page.expect_response("**/api/tools"):
        confirm.click()
    until(page, f"document.querySelector('{TOOL} [data-result]').textContent === '이미 최신 판입니다'")
    assert len(posts) == 1
    assert page.is_enabled(button)
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
def test_failed_tool_action_reenables_button(browser_site):
    """도구 조작이 실패해 값이 그대로여도 단추를 다시 누를 수 있다."""
    page = _open_general(browser_site, "youtube")
    posts = _fake_tool_action(page, 409, {"detail": "지금은 갱신할 수 없습니다"})
    button = TOOL + " button.primary:not(.inline-confirm button)"
    page.click(button)
    with page.expect_response("**/api/tools"):
        page.click(TOOL + " .inline-confirm button.primary")
    until(page, f"!document.querySelector('{TOOL} button.primary').disabled")
    assert len(posts) == 1
    assert page.errors == []


def test_unchanged_panel_keeps_gate_confirm_and_typed_input(browser_site):
    """다시 읽은 값이 같으면 감시 주기의 경고 확인 줄과 고치던 칸이 남고, 확인하면 한 번 저장한다."""
    page = _open_general(browser_site, "chzzk")
    puts = _requests(page, "PUT", "/api/platforms/chzzk/gate")
    held = _reread_held(page)
    page.fill(SCAN, "20")
    page.click(GATE + " .form-actions button.primary")
    confirm = page.wait_for_selector(GATE + " .inline-confirm button.danger")
    _release_platforms(page, held[0], "youtube")
    assert confirm.evaluate("(node) => node.isConnected")
    assert page.input_value(SCAN) == "20"
    with page.expect_response("**/api/platforms/chzzk/gate"):
        confirm.click()
    assert [body["scan"] for body in puts] == [20]
    assert page.errors == []


def test_unchanged_panel_keeps_extension_save_confirm(browser_site):
    """다시 읽은 값이 같으면 플랫폼 패널의 확장 저장 확인 줄과 바꾼 상자가 남고, 확인하면 한 번 저장한다."""
    page = _open_general(browser_site, "chzzk")
    puts = _requests(page, "PATCH", "/api/extensions")
    held = _reread_held(page)
    page.uncheck(REPLAY_BOX)
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    confirm = page.wait_for_selector("#gspanel-chzzk .inline-confirm button.primary")
    _release_platforms(page, held[0], "youtube")
    assert confirm.evaluate("(node) => node.isConnected")
    assert not page.is_checked(REPLAY_BOX)
    with page.expect_response("**/api/extensions"):
        confirm.click()
    assert puts == [{"changes": {"replay": False}}]
    assert page.errors == []


def _tool_of(body):
    return next(t for t in body["tools"] if t["name"] == "yt-dlp")


def _tool_version(body):
    _tool_of(body)["version"] = "9999.01.01"


def _tool_running(body):
    _tool_of(body)["running"] = True


def _gate_scan(body):
    _platform_of(body, "youtube")["gate"]["scan"] = 1234


def _gate_channels(body):
    _platform_of(body, "youtube")["gate"]["channels"] = 77


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
@pytest.mark.parametrize("pattern, change, probe", [
    ("**/api/tools", _tool_version, "card.textContent.includes('9999.01.01')"),
    ("**/api/tools", _tool_running, "card.querySelector('[data-tool] button.primary').disabled"),
    ("**/api/platforms", _gate_scan, "card.querySelector('[data-gate] input').value === '1234'"),
    ("**/api/platforms", _gate_channels, "card.querySelector('[data-gate]').textContent.includes('77개')"),
], ids=["tool_version", "tool_running", "gate_scan", "gate_channels"])
def test_changed_value_redraws_only_that_panel(browser_site, pattern, change, probe):
    """한 플랫폼의 값이 달라지면 그 패널만 새로 그리고 다른 패널의 노드는 그대로 둔다."""
    page = _open_general(browser_site, "youtube")
    page.click(TOOL + " button.primary")
    page.wait_for_selector(TOOL + " .inline-confirm")
    mine = page.query_selector("#plat-card-youtube")
    other = page.query_selector("#plat-card-chzzk")
    common = page.query_selector("#plat-card-common")
    _altered(page, pattern, change)
    page.evaluate("refreshPlatformsAndTools()")
    assert page.evaluate(f"(() => {{ const card = document.getElementById('plat-card-youtube'); return {probe}; }})()")
    assert not mine.evaluate("(node) => node.isConnected")
    assert other.evaluate("(node) => node.isConnected") and common.evaluate("(node) => node.isConnected")
    assert page.locator("#gspanel-youtube .inline-confirm").count() == 0
    assert page.is_visible("#plat-card-youtube")
    assert page.errors == []


@pytest.mark.parametrize("change, probe", [
    (_ext_text, "card.textContent.includes('바뀐 확장 설명')"),
    (_ext_restart, "!card.querySelector('.extensions-note').hidden"),
], ids=["list", "restart_needed"])
def test_changed_extension_value_redraws_panel(browser_site, change, probe):
    """다시 읽은 확장 값이 달라지면 플랫폼 패널도 새로 그린다."""
    page = _open_general(browser_site, "chzzk")
    if change is _ext_text:
        def change(body):
            _ext_of(body, "replay")["description"] = "바뀐 확장 설명"
    _altered(page, "**/api/extensions", change)
    page.evaluate("refreshPlatformsAndTools()")
    assert page.evaluate(f"(() => {{ const card = document.getElementById('plat-card-chzzk'); return {probe}; }})()")
    assert page.errors == []


def test_changed_platform_name_redraws_dependency_label(browser_site):
    """다른 플랫폼의 이름이 달라지면 그 이름을 적은 패널도 새로 그린다."""
    page = _open_general(browser_site, "chzzk")

    def depends_on_other(body):
        body["extensions"].append({**_ext_of(body, "replay"), "name": "fakeother", "title": "다른 확장", "requires": [],
                                   "requires_platforms": ["youtube"], "requires_platform_ids": ["youtube"]})
        _ext_of(body, "replay")["requires"] = ["fakeother"]

    _altered(page, "**/api/extensions", depends_on_other)
    page.evaluate("refreshPlatformsAndTools()")
    needs = "document.querySelector('#gspanel-chzzk [data-ext=replay] .ext-desc').textContent"
    assert page.evaluate(f"{needs}.includes('유튜브 › 다른 확장')")

    def renamed(body):
        _platform_of(body, "youtube")["name"] = "새 이름"

    _altered(page, "**/api/platforms", renamed)
    page.evaluate("refreshPlatformsAndTools()")
    assert page.evaluate(f"{needs}.includes('새 이름 › 다른 확장')")
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
def test_changed_display_shape_redraws_tool_time(browser_site):
    """화면의 날짜 모양이 달라지면 서버 값이 같아도 도구의 시각 글을 새로 그린다."""
    page = _open_general(browser_site, "youtube")

    def updated(body):
        _tool_of(body)["last_update"] = {"at": "2001-02-03T04:05:06+00:00", "result": "ok", "message": "갱신함"}

    _altered(page, "**/api/tools", updated)
    page.evaluate("refreshPlatformsAndTools()")
    assert "2001-02-03" in page.inner_text(TOOL)
    page.evaluate("setDisplay({ date: 'YYYY.MM.DD' }); refreshPlatformsAndTools()")
    assert "2001.02.03" in page.inner_text(TOOL)
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [_enable_downloads_and_yt], indirect=True)
@pytest.mark.parametrize("order", [["youtube", "chzzk"], ["chzzk"]], ids=["reordered", "removed"])
def test_changed_panel_list_redraws_all_panels(browser_site, order):
    """쓸 수 있는 플랫폼의 순서나 수가 달라지면 패널을 모두 새로 만든다."""
    page = _open_general(browser_site, "chzzk")
    ids = "[...document.querySelectorAll('#general-platform-panels > div')].map((n) => n.id + '/' + n.firstElementChild.id)"
    assert page.evaluate(ids) == [f"gspanel-{p}/plat-card-{p}" for p in ("chzzk", "youtube")]
    kept = page.query_selector("#plat-card-chzzk")

    def altered(body):
        rows = {p["id"]: p for p in body["platforms"]}
        rows["youtube"]["enabled"] = "youtube" in order
        body["platforms"] = [rows[i] for i in order] + [p for p in body["platforms"] if p["id"] not in order]

    _altered(page, "**/api/platforms", altered)
    page.evaluate("refreshPlatformsAndTools()")
    assert page.evaluate(ids) == [f"gspanel-{p}/plat-card-{p}" for p in order]
    assert not kept.evaluate("(node) => node.isConnected")
    assert page.is_visible("#plat-card-chzzk")
    assert page.errors == []


@pytest.mark.parametrize("leave", ["#gstab-main", "#stab-record"], ids=["subtab", "tab"])
def test_discard_redraws_panels_with_unchanged_values(browser_site, leave):
    """저장하지 않은 변경을 버리면 서버 값이 같아도 체크 상자와 감시 주기 칸이 되돌아온다."""
    page = _open_general(browser_site, "chzzk")
    scan = page.input_value(SCAN)
    page.fill(SCAN, "99")
    page.uncheck(REPLAY_BOX)
    page.click(leave)
    page.click(".inline-confirm button:has-text('버리고 옮기기')")
    page.click("#stab-general")
    page.click("#gstab-chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    assert page.input_value(SCAN) == scan
    assert page.is_checked(REPLAY_BOX)
    assert page.errors == []


def test_saving_extensions_redraws_panels_with_unchanged_values(browser_site):
    """확장 설정을 저장하면 값이 그대로여도 패널을 서버 값으로 다시 그린다."""
    page = _open_general(browser_site, "chzzk")
    scan = page.input_value(SCAN)
    page.fill(SCAN, "99")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    until(page, f"document.querySelector(\"{SCAN}\").value === '{scan}'")
    assert page.errors == []


KEY_ROWS = "#apikeys-table tbody"


def _open_keys(browser_site):
    browser_site["app"].state.keys.create("kept-key", "view", "none")
    page = _open_general(browser_site, "main")
    page.click("#stab-account")
    page.click("#astab-keys")
    page.wait_for_selector("#akpanel-keys:not([hidden])")
    until(page, f"document.querySelector('{KEY_ROWS}').textContent.includes('kept-key')")
    return page


def _release_keys(page, route):
    """붙잡은 키 목록 응답을 푼다. 표 아래 안내 글은 읽을 때마다 새로 쓰므로 표식이 지워지면 처리가 끝난 것이다."""
    page.evaluate("document.getElementById('apikeys-result').textContent = '읽기 전'")
    route.continue_()
    until(page, "document.getElementById('apikeys-result').textContent === ''")


def test_unchanged_key_table_keeps_revoke_confirm(browser_site):
    """설정에 다시 들어가며 읽은 키 목록이 같으면 그사이 연 폐기 확인 줄이 남고, 확인하면 한 번 폐기한다."""
    page = _open_keys(browser_site)
    deletes = []
    page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
    held = []
    page.route("**/api/keys", lambda route: held.append(route) if len(held) < 2 else route.continue_())
    _reopen_settings(page, "account")
    deadline = time.monotonic() + 10
    while len(held) < 2:  # 계정 탭을 고를 때와 설정을 다 읽은 뒤, 두 번 읽는다
        assert time.monotonic() < deadline, len(held)
        page.wait_for_timeout(25)
    page.click(f"{KEY_ROWS} button:has-text('폐기')")
    confirm = page.wait_for_selector(f"{KEY_ROWS} .inline-confirm button.danger")
    for route in held:
        _release_keys(page, route)
        assert confirm.evaluate("(node) => node.isConnected")
    with page.expect_response("**/api/keys/*"):
        confirm.click()
    until(page, f"!document.querySelector('{KEY_ROWS}').textContent.includes('kept-key')")
    assert len(deletes) == 1
    assert page.errors == []


def _key_name(body):
    body["keys"][0]["name"] = "renamed-key"


def _key_uses(body):
    body["keys"][0].update(last_used_at="2001-02-03T04:05:06+00:00", uses=42)


def _key_chat(body):
    body["keys"][0]["chat_read"] = True


@pytest.mark.parametrize("change, shown", [
    (_key_name, "renamed-key"), (_key_uses, "42번"), (_key_chat, "채팅 읽기 회수"),
], ids=["name", "uses", "chat_read"])
def test_changed_key_value_redraws_table(browser_site, change, shown):
    """다시 읽은 키 값이 달라지면 표를 새로 그리고 옛 확인 줄을 닫는다."""
    page = _open_keys(browser_site)
    page.click(f"{KEY_ROWS} button:has-text('폐기')")
    page.wait_for_selector(f"{KEY_ROWS} .inline-confirm")
    _altered(page, "**/api/keys", change)
    page.evaluate("loadApiKeys()")
    assert shown in page.inner_text(KEY_ROWS)
    assert page.locator(f"{KEY_ROWS} .inline-confirm").count() == 0
    assert page.errors == []


def test_screen_state_redraws_key_table(browser_site):
    """서버 값이 같아도 발급 폼의 채팅 칸이나 화면의 날짜 모양이 달라지면 표를 새로 그린다."""
    page = _open_keys(browser_site)
    assert "채팅 읽기 허용" not in page.inner_text(KEY_ROWS)
    page.evaluate("document.getElementById('apikeys-form').append(el('input', { type: 'checkbox', id: 'chat-key' })); loadApiKeys()")
    until(page, f"document.querySelector('{KEY_ROWS}').textContent.includes('채팅 읽기 허용')")
    created = page.inner_text(f"{KEY_ROWS} tr td:nth-child(4)")
    page.evaluate("setDisplay({ date: 'YYYY.MM.DD' }); loadApiKeys()")
    until(page, f"document.querySelector('{KEY_ROWS} tr td:nth-child(4)').textContent === '{created.replace('-', '.')}'")
    assert page.errors == []


def test_running_pause_countdown_does_not_redraw_panel(browser_site):
    """감시를 잠시 멈춘 동안 읽을 때마다 줄어드는 남은 시간은 패널이 보이지 않으므로 다시 그리지 않는다."""
    page = _open_general(browser_site, "chzzk")
    left = [600.0]

    def paused(body):
        left[0] -= 1.5
        _platform_of(body, "chzzk")["gate"].update(paused=True, pause_left=left[0])

    _altered(page, "**/api/platforms", paused)
    page.evaluate("refreshPlatformsAndTools()")  # 멈춤에 들어간 뒤의 첫 그림
    page.fill(SCAN, "20")
    page.click(GATE + " .form-actions button.primary")
    confirm = page.wait_for_selector(GATE + " .inline-confirm button.danger")
    page.evaluate("refreshPlatformsAndTools()")
    assert left[0] == 597.0
    assert confirm.evaluate("(node) => node.isConnected")
    assert page.errors == []


def test_reentering_settings_restores_unsaved_gate_input(browser_site):
    """저장하지 않고 고친 감시 주기 칸은 다른 메뉴에 다녀오면 응답을 기다리지 않고 서버 값으로 되돌아온다.
    떠날 때 묻지 않는 칸이라 남겨 두면 저장된 값처럼 보인다."""
    page = _open_general(browser_site, "chzzk")
    scan = page.input_value(SCAN)
    page.fill(SCAN, "99")
    held = _reread_held(page)
    assert page.input_value(SCAN) == scan
    _release_platforms(page, held[0], "youtube")
    assert page.input_value(SCAN) == scan
    assert page.errors == []


def test_extension_refresh_merges_local_edits_and_sends_only_them(browser_site):
    """다시 읽은 서버 값과 내 변경을 합쳐 변경분만 보낸다."""
    page = _open_general(browser_site, "chzzk")
    sent = _requests(page, "PATCH", "/api/extensions")
    page.uncheck(REPLAY_BOX)
    _altered(page, "**/api/extensions", lambda body: _ext_of(body, "clips").update(enabled=False))
    page.evaluate("refreshPlatformsAndTools()")
    assert not page.is_checked(REPLAY_BOX)
    assert not page.is_checked("#gspanel-chzzk .extensions-list input[name=clips]")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    assert sent == [{"changes": {"replay": False}}]
    assert page.errors == []


def test_extension_edit_matching_refreshed_server_is_clean(browser_site):
    """서버 값과 같아진 변경은 지운다."""
    page = _open_general(browser_site, "chzzk")
    page.uncheck(REPLAY_BOX)
    _altered(page, "**/api/extensions", lambda body: _ext_of(body, "replay").update(enabled=False))
    page.evaluate("refreshPlatformsAndTools()")
    assert not page.is_checked(REPLAY_BOX)
    page.click("#gstab-platform")
    assert page.locator("#general-subtabs + .inline-confirm").count() == 0
    assert page.errors == []


def test_extension_change_during_save_survives_response(browser_site):
    """저장 중 바꾼 값은 응답 뒤에도 남는다."""
    page = _open_general(browser_site, "chzzk")
    page.uncheck(REPLAY_BOX)
    held = _hold(page, "**/api/extensions", "PATCH")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    page.click("#gspanel-chzzk .inline-confirm button.primary")
    _wait_held(page, held)
    page.check(REPLAY_BOX)
    with page.expect_response("**/api/extensions"):
        held[0].continue_()
    until(page, "document.querySelector('#gspanel-chzzk input[name=replay]').checked")
    page.click("#gstab-platform")
    page.wait_for_selector("#general-subtabs + .inline-confirm")
    assert page.errors == []


def test_extension_save_keeps_external_server_edit_without_refresh(browser_site):
    """다시 읽지 않고 저장해도 다른 곳의 변경이 남는다."""
    page = _open_general(browser_site, "chzzk")
    page.uncheck(REPLAY_BOX)
    browser_site["store"].set_extra({"ext:enabled": ["downloads", "replay"]})
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    from live_recorder.core import extensions
    assert extensions.enabled_names(browser_site["store"]) == ["downloads"]
    assert page.errors == []


def test_extension_failed_save_refreshes_other_changes_and_keeps_edit(browser_site):
    """저장 실패 뒤 서버 값을 다시 읽고 내 변경은 지킨다."""
    page = _open_general(browser_site, "chzzk")
    page.uncheck(REPLAY_BOX)
    browser_site["store"].set_extra({"ext:enabled": ["replay", "clips"]})
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    with page.expect_response(lambda r: r.url.endswith("/api/extensions") and r.request.method == "PATCH") as response:
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    assert response.value.status == 400
    until(page, "!document.querySelector('#gspanel-common input[name=downloads]').checked")
    assert not page.is_checked(REPLAY_BOX)
    page.click("#gstab-platform")
    page.wait_for_selector("#general-subtabs + .inline-confirm")
    assert page.errors == []


def test_extension_save_uses_edits_after_confirm_opens(browser_site):
    """저장 확인 뒤의 변경분을 보낸다."""
    page = _open_general(browser_site, "chzzk")
    sent = _requests(page, "PATCH", "/api/extensions")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    page.uncheck(REPLAY_BOX)
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    assert sent == [{"changes": {"replay": False}}]
    assert page.errors == []


def test_extension_cancel_dependents_uses_latest_server_value(browser_site):
    """함께 끄기 취소는 최신 서버 값을 따른다."""
    page = _open_general(browser_site, "common")
    page.uncheck(DOWNLOADS_BOX)
    page.wait_for_selector("#gspanel-common .inline-confirm")
    page.evaluate("extensionList().find(x => x.name === 'downloads').enabled = false")
    page.click("#gspanel-common .inline-confirm button:has-text('취소')")
    assert not page.is_checked(DOWNLOADS_BOX)
    assert page.evaluate("!extDirty()")
    assert page.errors == []



def _hold_extension_patch_response(page):
    held = []

    def handler(route):
        if route.request.method != "PATCH" or held:
            return route.continue_()
        response = route.fetch()
        held.append((route, response))

    page.route("**/api/extensions", handler)
    return held


def test_extension_save_rejects_overlapping_request(browser_site):
    """저장 중 다시 저장하면 기다리라고 알리고 나중에 변경분만 보낸다."""
    page = _open_general(browser_site, "chzzk")
    sent = _requests(page, "PATCH", "/api/extensions")
    held = _hold_extension_patch_response(page)
    page.uncheck(REPLAY_BOX)
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    page.click("#gspanel-chzzk .inline-confirm button.primary")
    _wait_held(page, held)
    page.uncheck("#gspanel-chzzk input[name=clips]")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    page.click("#gspanel-chzzk .inline-confirm button.primary")
    page.wait_for_selector("#toast.error:has-text('앞의 저장이 끝난 뒤 다시 저장하십시오')", timeout=5000)
    assert sent == [{"changes": {"replay": False}}]
    with page.expect_response("**/api/extensions"):
        held[0][0].fulfill(response=held[0][1])
    until(page, "extensionList().find(x => x.name === 'replay').enabled === false")
    assert not page.is_checked("#gspanel-chzzk input[name=clips]")
    assert page.evaluate("extDirty()")
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    with page.expect_response("**/api/extensions"):
        page.click("#gspanel-chzzk .inline-confirm button.primary")
    assert sent == [{"changes": {"replay": False}}, {"changes": {"clips": False}}]
    assert page.errors == []


@pytest.mark.parametrize("destination, confirm", [
    ("#gstab-platform", "#general-subtabs + .inline-confirm"),
    ("#stab-record", "#settings-tabs + .inline-confirm"),
], ids=["general-subtab", "settings-tab"])
def test_extension_discard_during_save_stays_discarded(browser_site, destination, confirm):
    """저장 중 추가한 변경을 버리고 이동하면 응답 뒤에도 되살아나지 않는다."""
    page = _open_general(browser_site, "chzzk")
    held = _hold_extension_patch_response(page)
    page.uncheck(REPLAY_BOX)
    page.click("#gspanel-chzzk .extensions-form button[type=submit]")
    page.click("#gspanel-chzzk .inline-confirm button.primary")
    _wait_held(page, held)
    page.uncheck("#gspanel-chzzk input[name=clips]")
    page.click(destination)
    page.click(confirm + " button:has-text('버리고 옮기기')")
    with page.expect_response("**/api/extensions"):
        held[0][0].fulfill(response=held[0][1])
    until(page, "extensionList().find(x => x.name === 'replay').enabled === false")
    assert page.evaluate("!extDirty()")
    assert page.errors == []


def test_unedited_extension_follows_server_without_leave_warning(browser_site):
    """손대지 않은 확장은 서버를 따르며 이동할 때 변경으로 묻지 않는다."""
    page = _open_general(browser_site, "chzzk")
    _altered(page, "**/api/extensions", lambda body: _ext_of(body, "clips").update(enabled=False))
    page.evaluate("refreshPlatformsAndTools()")
    assert not page.is_checked("#gspanel-chzzk input[name=clips]")
    page.click("#gstab-platform")
    page.wait_for_selector("#gspanel-platform:not([hidden])")
    assert page.locator("#general-subtabs + .inline-confirm").count() == 0
    assert page.errors == []


def test_extension_save_clears_inflight_after_unexpected_error(browser_site):
    """예상 밖 오류로 저장이 중단되어도 다음 저장을 막지 않는다."""
    page = _open_general(browser_site, "chzzk")
    cleared = page.evaluate("""async () => {
      const oldAct = act, oldConfirm = inlineConfirm;
      try {
        act = async () => { throw new Error('test failure'); };
        inlineConfirm = async () => true;
        const submitter = document.querySelector('#gspanel-chzzk .extensions-form button[type=submit]');
        await saveExtensions({ preventDefault() {}, submitter }).catch(() => {});
        return extSavingEdits === null;
      } finally {
        act = oldAct;
        inlineConfirm = oldConfirm;
      }
    }""")
    assert cleared
    assert page.errors == []


def test_archive_key_scope_only_from_hub(browser_site):
    page = _open_keys(browser_site)
    choice = '#apikeys-form select[name="scope"]'
    assert page.locator(choice + ' option[value="archive"]').count() == 0

    def from_hub(body):
        body["scopes"]["archive"] = "아카이브"
        body["keys"][0].update(scope="archive", scope_label="아카이브")

    _altered(page, "**/api/keys", from_hub)
    page.evaluate("document.getElementById('apikeys-form').append(el('input', { type: 'checkbox', id: 'chat-key' })); loadApiKeys()")
    page.check("#chat-key")
    page.select_option(choice, "archive")
    assert page.is_disabled("#chat-key") and not page.is_checked("#chat-key")
    assert "아카이브" in page.inner_text(KEY_ROWS) and "채팅 읽기" not in page.inner_text(KEY_ROWS)
    page.select_option(choice, "view")
    assert page.is_enabled("#chat-key") and not page.errors


def test_unusable_stored_pattern_is_shown_but_not_sent(browser_site):
    """쓸 수 없는 저장된 패턴은 칸에 그대로 보이고, 다른 칸만 고쳐 저장하면 함께 보내지 않는다."""
    page = open_page(browser_site)
    stored = "{legacy_time} {channel_name}{file_extension}"

    def broken(body):
        body["filename_pattern_problem"] = {"stored": stored, "reason": "모르는 토큰"}

    _altered(page, "**/api/settings", broken)
    page.click('.tab[data-view="settings"]')
    until(page, "document.querySelector('#settings-form [name=filename_pattern]').value === " + repr(stored))
    page.click("#rstab-name")
    assert "기본 패턴을 쓰고 있습니다" in page.inner_text("#filename-pattern-problem")
    page.unroute("**/api/settings")
    sent = _patches(page)
    page.click("#rstab-merge")
    page.fill("#settings-form [name=merge_fragment_delete_days]", "45")
    page.click("#settings-form button[type=submit]")
    until(page, "document.getElementById('toast').textContent === '설정을 저장했습니다'")
    assert sent == [{"merge_fragment_delete_days": 45}]
    assert page.errors == []


@pytest.mark.parametrize("part,other,field,value", [
    ("general", "platform", '[name="fm_zip_max_gib"]', "77"),
    ("account", "password", '[name="session_minutes"]', "77"),
])
def test_refused_inner_address_is_put_back(browser_site, part, other, field, value):
    """안쪽 서브탭의 주소로 옮기다 취소하면 주소도 머문 자리로 돌아온다."""
    page = open_page(browser_site, hash_=f"#settings/{part}")
    until(page, "apiKeysEnabled !== null")
    page.fill(f"#settings-{part}-form {field}", value)
    page.evaluate(f"location.hash = '#settings/{part}/{other}'")
    page.wait_for_selector(f"#{part}-subtabs + .inline-confirm")
    page.click(f"#{part}-subtabs + .inline-confirm button:has-text('취소')")
    until(page, f"location.hash === '#settings/{part}'")
    assert page.input_value(f"#settings-{part}-form {field}") == value
    assert page.errors == []
