"""허브 최소 화면·상태 주소·플랫폼 전환 줄·날짜 모양.

문서·자산·API 왕복과 상태 주소, `/api/display`의 접근 규칙과 값, 그리고 브라우저(Playwright)로
허브 화면(목록·동의·고지 실패·보기 전용·960x540 무스크롤)과 플랫폼 화면 전환 줄을 확인한다.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from urllib.parse import urlparse
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder import PROGRAM_NAME
from live_recorder.core import link, secretstore
from live_recorder.hub import statelink, webapp
from live_recorder.hub.app import HEALTH_PATH
from live_recorder.web import access as acc
from live_recorder.web import keyauth, shell
from test_hub_statelink import make_report, signed
from test_hub_web import PASSWORD, USER, peer, site  # noqa: F401  (fixture)
from test_settings_tabs import WORK as _PW_WORK
from test_settings_tabs import browser_site  # noqa: F401  (fixture)
from test_web import PASSWORD as WEB_PASSWORD
from test_web import USER as WEB_USER
from test_web import Web

NOTICE_ERROR = "고지 글을 불러오지 못했습니다. 플랫폼이 뜬 뒤 다시 시도해 주십시오"


def _asset_urls(html_text: str) -> list[str]:
    return re.findall(r'(?:src|href)="(/static/[^"]+)"', html_text)


def _start_server(app):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    import uvicorn

    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
    t = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while not srv.started:
        if not t.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("시험 서버가 뜨지 않았다(시작 실패)")
        time.sleep(0.05)
    return srv, t, f"http://127.0.0.1:{port}"


def _playwright(monkeypatch):
    libs = [_PW_WORK / "syslibs/usr/lib/x86_64-linux-gnu", _PW_WORK / "syslibs/lib/x86_64-linux-gnu"]
    libs = [p for p in libs if p.exists()]
    if libs:
        monkeypatch.setenv("LD_LIBRARY_PATH", ":".join(str(p) for p in libs))
    if (_PW_WORK / "fonts.conf").exists():
        monkeypatch.setenv("FONTCONFIG_FILE", str(_PW_WORK / "fonts.conf"))
    if _PW_WORK.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_PW_WORK / "pw-browsers"))
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("Playwright가 없다")
    return sync_playwright


def _until(page, expr: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if page.evaluate(expr):
            return
        time.sleep(0.05)
    raise AssertionError(f"시간 안에 참이 되지 않았다: {expr}")


# ---- 허브 문서·자산·분기·상태 주소 ----

def test_hub_index_document_assets_and_csp(site):  # noqa: F811
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        page = client.get("/")
        assert page.status_code == 200
        text = page.text
        assert PROGRAM_NAME in text and "{{PROGRAM_NAME}}" not in text
        assert 'id="hub-list"' in text and 'src="/static/app.js"' in text
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text, re.I)
        assert not re.search(r"<style\b", text, re.I)
        assert not re.search(r'\bstyle="', text, re.I)
        assert not re.search(r'\bon[a-z]+="', text, re.I)
        assert page.headers["content-security-policy"] == shell.content_security_policy()
        assets = _asset_urls(text)
        assert "/static/style.css" in assets and "/static/theme.js" in assets and "/static/boot.js" in assets
        assert "/static/app.js" in assets
        scripts = re.search(r'<meta id="lr-scripts" name="lr-scripts" content="([^"]*)">', text).group(1).split()
        assert scripts == ["/static/views/platforms.js", "/static/views/files.js",
                           "/static/views/log-merge.js", "/static/views/logs.js",
                           "/static/views/settings.js", "/static/views/settings-hub.js"]
        assets += scripts
        for url in assets:
            res = client.get(url)
            assert res.status_code == 200, url
        hub_js = client.get("/static/views/platforms.js").text
        assert "innerHTML" not in hub_js and "outerHTML" not in hub_js


def test_hub_root_redirects_and_view_only_branch(site):  # noqa: F811
    s = site(account=False)
    with TestClient(s.app, follow_redirects=False) as client:
        first = client.get("/")
        assert first.status_code == 303 and first.headers["location"] == "/setup"
        view = client.get("/?view=1")
        assert view.status_code == 200 and 'src="/static/app.js"' in view.text
        assert client.get("/api/mode").json()["mode"] == "view"
        assert client.get("/api/platforms").status_code == 200
    s2 = site(account=True)
    with TestClient(s2.app, follow_redirects=False) as client:
        first = client.get("/")
        assert first.status_code == 303 and first.headers["location"] == "/login"
        assert client.get("/api/mode").json()["mode"] == "login"
        assert client.get("/api/session").status_code == 401
        assert client.get("/api/platforms").status_code == 401
        setup_resp = client.get("/setup")
        assert setup_resp.status_code == 303 and setup_resp.headers["location"] == "/login"
        extra_resp = client.get("/status/chzzk/extra")
        assert extra_resp.status_code == 303 and extra_resp.headers["location"] == "/login"


def test_hub_status_endpoints_and_public_surface(site):  # noqa: F811
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        # 로그인 없이 열리는 상태 주소: 세부를 싣지 않고 상태만 돌려준다
        assert client.get(HEALTH_PATH).json() == {"ok": True, "role": "hub"}
        top = client.get("/status")
        assert top.status_code == 200
        assert top.json() == {"ok": True, "role": "hub", "platforms": {"chzzk": "waiting", "cime": "waiting"}}
        one = client.get("/status/chzzk")
        assert one.status_code == 200
        assert one.json() == {"platform": "chzzk", "state": "waiting", "selected": False, "pending": None}
        assert client.get("/status/nope").status_code == 404

        # 보고·선택·판 불일치·응답 없음 상태 반영
        assert s.report(client, "chzzk", opt_in=False, seq=1).status_code == 200
        s.store.choose("chzzk", True)
        other = link.LINK_VERSION + 1
        headers, wire = signed(
            s.peers["cime"],
            make_report("cime", link_version=other, seq=1),
            now=int(s.receiver.clock()),
            version=other,
        )
        assert client.post(statelink.STATE_PATH, content=wire, headers={**headers, "Content-Type": "application/json"}).status_code == 200
        top = client.get("/status")                            # 판이 다른 cime는 고르지 않았으므로 200이다
        assert top.status_code == 200
        assert top.json()["platforms"] == {"chzzk": "ok", "cime": "version"}
        assert client.get("/status/chzzk").json() == {"platform": "chzzk", "state": "ok", "selected": True, "pending": True}
        s.mono += statelink.STALE_AFTER + 1
        top = client.get("/status")                            # 고른 chzzk가 응답 없음이면 200을 주지 않는다
        assert top.status_code == 503
        assert top.json() == {"ok": False, "role": "hub", "platforms": {"chzzk": "lost", "cime": "lost"}}

        # 로그인 없이 열리는 경로는 상태 주소·로그인 화면·mode·정적 자산뿐이다
        for method, shape in keyauth.flat_routes(s.inner):
            if shape.startswith("/static"):
                continue
            level = acc.access_level(method, shape, webapp.ACCESS)
            if level == acc.PUBLIC:
                assert (method, shape) in {
                    ("GET", "/login"),
                    ("GET", "/status"),
                    ("GET", "/status/{platform}"),
                    ("GET", "/api/mode"),
                    ("POST", "/api/login"),
                }, (method, shape)
            else:
                assert level in (acc.VIEW, acc.LOGIN), (method, shape, level)


# ---- 플랫폼 /api/display ----

def test_platform_display_endpoint_rules_and_value(tmp_path, server, tools):
    assert acc.access_level("GET", "/api/display") == acc.VIEW
    assert acc.key_permission("GET", "/api/display") == acc.KEY_VIEW
    # 계정이 없는 보기 전용에서도 열린다
    from conftest import Harness
    from live_recorder import web

    h = Harness(tmp_path / "view", server, tools)
    h.store.set_settings({"display_date_format": "YYYY.MM.DD", "display_time_format": "오전/오후 H:MM"})
    view_app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    with TestClient(view_app, base_url="http://testserver", follow_redirects=False) as client:
        mode_disp = client.get("/api/mode").json()["display"]
        got = client.get("/api/display")
        assert got.status_code == 200 and got.json() == {"display": mode_disp}
        assert got.json()["display"] == {"date": "YYYY.MM.DD", "time": "오전/오후 H:MM"}
    # 계정이 있으면 로그인이나 보기 키가 필요하다
    with Web(tmp_path / "login", server, tools) as w:
        w.h.store.set_settings({"display_date_format": "YY.MM.DD", "display_time_format": "HH:MM:SS"})
        assert w.client.get("/api/display").status_code == 401
        w.login()
        mode_disp2 = w.client.get("/api/mode").json()["display"]
        assert w.client.get("/api/display").json() == {"display": mode_disp2}
        assert mode_disp2 == {"date": "YY.MM.DD", "time": "HH:MM:SS"}
        issued = w.call("POST", "/api/keys", json={"name": "보기", "scope": "view", "expiry": "none"})
        assert issued.status_code == 201, issued.text
        bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        key_resp = bare.get("/api/display", headers={"Authorization": f"Bearer {issued.json()['value']}"})
        assert key_resp.status_code == 200 and key_resp.json() == {"display": mode_disp2}


# ---- 브라우저 시험: 허브 화면 ----

def _login_hub_page(browser, url, *, width=960, height=540):
    ctx = browser.new_context(viewport={"width": width, "height": height}, locale="ko-KR")
    page = ctx.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(url + "/login")
    page.fill("#username", USER)
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector("#hub-list .hub-row")
    return page


def platform_switch(page, platform):
    return page.locator(f'#platform-switches .switch-row[data-platform="{platform}"]')


def open_platform_switches(page):
    page.locator('.tab[data-view="settings"]').click()
    if not page.is_visible("#spanel-platforms"):
        page.locator("#stab-platforms").click()
    page.locator("#spanel-platforms").wait_for()


def enable_from_settings(page, platform):
    """고지 동의가 필요 없는 플랫폼을 켜고 홈으로 돌아간다."""
    open_platform_switches(page)
    switch = platform_switch(page, platform)
    switch.locator('button:text-is("켜기")').click()
    switch.locator('[data-role="selected"]:text-is("켜짐")').wait_for()
    page.locator('.tab[data-view="platforms"]').click()
    page.locator("#view-platforms").wait_for()


def test_hub_browser_list_consent_notice_failure_and_no_scroll(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    s = site()
    # 3줄이 좁은 화면(960×540)에 세로 스크롤 없이 보이는지 확인하려고 세 번째 플랫폼을 더한다
    s.peers["youtube"] = peer("youtube")
    s.receiver = statelink.StateReceiver(s.peers, s.store, monotonic=lambda: s.mono)
    s.ctx.receiver = s.receiver
    s.app.receiver = s.receiver
    s.store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False)
    s.store.observe("cime", applied_number=0, applied_selected=None, opt_in=True)
    s.store.observe("youtube", applied_number=0, applied_selected=None, opt_in=False)
    with TestClient(s.app) as seed_client:
        assert s.report(seed_client, "chzzk", opt_in=False, seq=1).status_code == 200
        assert s.report(seed_client, "cime", opt_in=True, seq=1).status_code == 200
        assert s.report(seed_client, "youtube", opt_in=False, seq=1).status_code == 200
    s.store.choose("chzzk", True)

    srv, thread, url = _start_server(s.app)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
            try:
                page = _login_hub_page(browser, url, width=960, height=540)
                rows = page.locator("#hub-list .hub-row")
                assert rows.count() == 3
                assert page.locator('.hub-row[data-platform="cime"] a[href^="/p/"]').count() == 0
                assert rows.locator("button").count() == 0
                assert page.evaluate("document.documentElement.scrollHeight <= window.innerHeight")
                assert page.locator('.hub-row[data-platform="chzzk"] a[href="/p/chzzk/"]').count() == 1
                assert page.locator('.hub-row[data-platform="chzzk"] [data-role="selected"]').inner_text() == "켜짐"
                assert page.locator('.hub-row[data-platform="cime"] [data-role="selected"]').inner_text() == "꺼짐"
                assert page.locator('.hub-row[data-platform="chzzk"] [data-role="state"]').inner_text() == "연결됨"

                open_platform_switches(page)
                switch = platform_switch(page, "cime")
                # 고지 글을 못 받으면 켜지 않고 안내만 보인다
                page.route(
                    "**/p/cime/api/platforms",
                    lambda route: route.fulfill(status=502, content_type="application/json", body='{"error":"down"}'),
                )
                switch.locator('button:text-is("켜기")').click()
                _until(page, f"document.getElementById('platform-switch-error').textContent.includes({NOTICE_ERROR!r})")
                assert page.locator("dialog.notice-dialog").count() == 0
                assert s.store.selection("cime").selected is False

                # 답은 왔는데 고지 글이 비었거나 없어도 같다(읽을 글 없이 동의를 받지 않는다)
                for body in ('{"platforms":[{"id":"cime","name":"씨미","opt_in":true,"notice":{"title":"씨미 고지","lines":[]}}]}',
                             '{"platforms":[{"id":"cime","name":"씨미","opt_in":true}]}',
                             '{"platforms":[]}'):
                    page.unroute("**/p/cime/api/platforms")
                    page.route("**/p/cime/api/platforms",
                               lambda route, _request=None, body=body: route.fulfill(
                                   status=200, content_type="application/json", body=body))
                    switch.locator('button:text-is("켜기")').click()  # 누르는 순간 앞선 안내는 지워진다
                    _until(page, f"document.getElementById('platform-switch-error').textContent.includes({NOTICE_ERROR!r})")
                    assert page.locator("dialog.notice-dialog").count() == 0, body
                    assert s.store.selection("cime").selected is False

                # 고지 글을 받으면 대화상자를 열고 동의를 받은 뒤에만 {"agree": true}로 켠다
                page.unroute("**/p/cime/api/platforms")
                page.route(
                    "**/p/cime/api/platforms",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body='{"platforms":[{"id":"cime","name":"씨미","opt_in":true,"notice":{"title":"씨미 고지","lines":["첫 번째 안내입니다.","두 번째 안내입니다."],"agree_label":"동의하고 켜기"}}]}',
                    ),
                )
                switch.locator('button:text-is("켜기")').click()
                page.wait_for_selector("dialog.notice-dialog")
                assert "첫 번째 안내입니다." in page.locator("dialog.notice-dialog").inner_text()
                assert s.store.selection("cime").selected is False
                page.click('dialog.notice-dialog button:has-text("동의하고 켜기")')
                switch.locator('[data-role="selected"]:text-is("켜짐")').wait_for()
                assert s.store.selection("cime").selected is True
                assert s.store.selection("cime").consent != ""
                assert page.locator('#platform-tabs a[href="/p/cime/"]').is_visible()
                page.locator('.tab[data-view="platforms"]').click()
                assert page.locator('.hub-row[data-platform="cime"] a[href="/p/cime/"]').is_visible()
                assert page.errors == []
            finally:
                browser.close()
    finally:
        srv.should_exit = True
        thread.join(10)


def test_hub_tabs_follow_configured_order_and_platform_switches(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    order = ("chzzk", "youtube", "cime")
    names = {"chzzk": "치지직", "youtube": "유튜브", "cime": "씨미"}
    s = site(platforms=order)
    with TestClient(s.app) as client:
        for platform in order:
            assert s.report(client, platform, name=names[platform], selected=False).status_code == 200
    s.select("chzzk", "youtube")

    srv, thread, url = _start_server(s.app)
    try:
        with sync_playwright() as p, p.chromium.launch() as browser:
            page = _login_hub_page(browser, url)
            tabs = page.locator(".tabs .tab, .tabs .platform-tab")
            links = page.locator("#platform-tabs a.platform-tab")
            assert tabs.all_inner_texts() == ["홈", "치지직", "유튜브", "파일", "로그", "전역설정"]
            assert links.evaluate_all("(links) => links.map(link => link.getAttribute('href'))") == ["/p/chzzk/", "/p/youtube/"]

            page.locator('.hub-row[data-platform="cime"]').get_by_role("link", name="전역설정에서 켜기").click()
            page.locator("#spanel-platforms").wait_for()
            assert urlparse(page.url).fragment == "settings/platforms"
            switch = platform_switch(page, "cime")
            cime_link = page.locator('#platform-tabs a[href="/p/cime/"]')
            switch.locator('button:text-is("켜기")').click()
            cime_link.wait_for()
            assert tabs.all_inner_texts() == ["홈", "치지직", "유튜브", "씨미", "파일", "로그", "전역설정"]
            assert links.evaluate_all("(links) => links.map(link => link.getAttribute('href'))") == [f"/p/{pid}/" for pid in order]

            switch.locator('button:text-is("끄기")').click()
            cime_link.wait_for(state="detached")
            assert tabs.all_inner_texts() == ["홈", "치지직", "유튜브", "파일", "로그", "전역설정"]
            assert page.errors == []
    finally:
        srv.should_exit = True
        thread.join(10)


def test_hub_browser_view_only(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    s_view = site(account=False)
    srv_v, thread_v, url_v = _start_server(s_view.app)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
            try:
                # 보기 전용: 안내와 첫 설정 링크가 보이고, 켜기·끄기 단추와 로그아웃이 감춰진다
                ctx = browser.new_context(viewport={"width": 960, "height": 540}, locale="ko-KR")
                page = ctx.new_page()
                page.errors = []
                page.on("pageerror", lambda e: page.errors.append(str(e)))
                paths = []
                page.on("request", lambda req: paths.append(urlparse(req.url).path))
                page.goto(url_v + "/?view=1#files")
                page.wait_for_selector("#hub-list .hub-row")
                assert page.is_visible("#view-only-banner")
                assert not page.is_visible('.tab[data-view="files"]')
                assert not page.is_visible('.tab[data-view="settings"]')
                assert not any(path.startswith("/api/files/") for path in paths)
                assert page.locator('#view-only-banner a[href="/setup"]').count() == 1
                assert not page.is_visible("#logout")
                assert not page.is_visible('.tab[data-view="logs"]')
                assert page.locator("#hub-list button").count() == 0
                assert page.locator("#hub-list a").count() == 0
                assert page.locator('.hub-row[data-platform="chzzk"] [data-role="state"]').inner_text() == "연결 기다림"
                assert page.errors == []
                ctx.close()
            finally:
                browser.close()
    finally:
        srv_v.should_exit = True
        thread_v.join(10)


def test_hub_browser_not_reported(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    s_login = site(account=True)
    srv_l, thread_l, url_l = _start_server(s_login.app)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
            try:
                # 한 번도 보고하지 않은 플랫폼을 켜려 하면 안내 글이 뜬다
                page = _login_hub_page(browser, url_l, width=960, height=540)
                open_platform_switches(page)
                platform_switch(page, "chzzk").locator('button:text-is("켜기")').click()
                _until(page, "!document.getElementById('platform-switch-error').hidden && document.getElementById('platform-switch-error').textContent.includes('연결되지 않았습니다')")
                assert s_login.store.selection("chzzk").selected is False
                assert page.errors == []
            finally:
                browser.close()
    finally:
        srv_l.should_exit = True
        thread_l.join(10)


# ---- 브라우저 시험: 플랫폼 화면 전환 줄과 날짜 모양 ----

def test_platform_switcher_and_attached_display(browser_site):  # noqa: F811
    url = browser_site["url"]
    browser = browser_site["browser"]

    # 1. 역할 없는 실행(lr-prefix 비어 있음): 전환 줄 없음, /api/display 호출 없음
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
    page = ctx.new_page()
    seen_urls = []
    page.on("request", lambda req: seen_urls.append(req.url))
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(url + "/login")
    page.fill("#username", WEB_USER)
    page.fill("#password", WEB_PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector("#view-channels:not([hidden])")
    assert page.locator("#platform-switcher").count() == 0
    assert not any("/api/display" in u for u in seen_urls)
    assert sum(1 for u in seen_urls if u.endswith("/api/platforms")) == 1
    page.route("**/api/off-test", lambda r: r.fulfill(status=409, json={"code": "platform_off"}))
    assert page.evaluate('api("GET", "/api/off-test").catch(e => e.status)') == 409
    assert page.evaluate("timer !== null") and page.locator("#view-channels").is_visible()
    assert page.errors == []
    ctx.close()

    # 2. lr-prefix가 있는 문서: 전환 줄과 /api/display 반영
    ctx2 = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
    page2 = ctx2.new_page()
    page2.errors = []
    page2.on("pageerror", lambda e: page2.errors.append(str(e)))
    page2.goto(url + "/login")
    page2.fill("#username", WEB_USER)
    page2.fill("#password", WEB_PASSWORD)
    page2.click("button[type=submit]")
    page2.wait_for_selector("#view-channels:not([hidden])")

    def inject_prefix(route):
        resp = route.fetch()
        body = resp.text().replace(
            '<meta id="lr-prefix" name="lr-prefix" content="">',
            '<meta id="lr-prefix" name="lr-prefix" content="/p/chzzk">',
        )
        headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
        route.fulfill(status=resp.status, headers=headers, body=body)

    def route_hub_platforms(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"platforms":[{"id":"chzzk","name":"치지직","prefix":"/p/chzzk"},{"id":"cime","name":"씨미","prefix":"/p/cime","open":true},'
                 '{"id":"youtube","name":"유튜브","prefix":"/p/youtube","open":false}]}',
        )

    def route_prefixed(route):
        target = route.request.url.replace("/p/chzzk/", "/", 1)
        resp = route.fetch(url=target)
        headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
        route.fulfill(status=resp.status, headers=headers, body=resp.body())

    page2.route(url + "/", inject_prefix)
    page2.route(url + "/api/platforms", route_hub_platforms)
    page2.route(url + "/p/chzzk/**", route_prefixed)
    page2.route(url + "/p/chzzk/api/display", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body='{"display":{"date":"YYYY.MM.DD","time":"오전/오후 H:MM"}}',
    ))
    page2.goto(url + "/")
    page2.wait_for_selector("#platform-switcher")
    links = page2.locator("#platform-switcher a")
    assert links.count() == 2    # 닫힌 플랫폼은 링크를 두지 않는다
    assert page2.locator('#platform-switcher a[href="/"]').inner_text() == "홈"
    assert page2.locator('#platform-switcher a[href="/p/cime/"]').inner_text() == "씨미"
    assert page2.locator('#platform-switcher .switcher-current[aria-current="page"]').inner_text() == "치지직"
    assert page2.evaluate("display") == {"date": "YYYY.MM.DD", "time": "오전/오후 H:MM"}
    assert page2.errors == []

    # 3. 전환 줄·/api/display 읽기가 실패하면 줄을 그리지 않고 /api/mode의 값을 쓴다
    page2.unroute(url + "/api/platforms")
    page2.unroute(url + "/p/chzzk/api/display")
    page2.route(url + "/api/platforms", lambda r: r.fulfill(status=500, content_type="application/json", body='{}'))
    page2.route(url + "/p/chzzk/api/display", lambda r: r.fulfill(status=500, content_type="application/json", body='{}'))
    page2.goto(url + "/")
    page2.wait_for_selector("#view-channels:not([hidden])")
    assert page2.locator("#platform-switcher").count() == 0
    mode_disp = page2.evaluate("fetch('/api/mode').then(r => r.json()).then(d => d.display)")
    assert page2.evaluate("display") == mode_disp
    assert page2.errors == []
    ctx2.close()


def test_hub_browser_shared_shell_and_consent_dialog(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    s = site()
    with TestClient(s.app) as client:
        assert s.report(client, "chzzk", selected=True).status_code == 200
        assert s.report(client, "cime", opt_in=True).status_code == 200
    s.store.choose("chzzk", True)

    srv, thread, url = _start_server(s.app)
    try:
        with sync_playwright() as p, p.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 1100, "height": 940}, locale="ko-KR")
            requests, errors, console_errors = [], [], []
            page.on("request", lambda req: requests.append(req.url))
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.clock.install()
            page.goto(url + "/login")
            page.fill("#username", USER)
            page.fill("#password", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_selector("#hub-list .hub-row")
            assert page.evaluate("location.hash") == "#platforms"
            assert page.locator(".tabs .tab").all_text_contents() == ["홈", "파일", "로그", "전역설정"]
            assert page.locator("#app-version").is_visible() and page.locator("#disk").count() == 0
            assert requests.count(url + "/api/platforms") == 1
            assert url + "/api/extensions" not in requests
            assert not any("/static/ext/reencode/" in request for request in requests)
            assert not errors and not console_errors
            for width, height in [(945, 940), (750, 750), (390, 844)]:
                page.set_viewport_size({"width": width, "height": height})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                if width > 390:
                    assert page.evaluate("document.documentElement.scrollHeight <= window.innerHeight")

            open_platform_switches(page)
            switch = platform_switch(page, "cime")
            page.route("**/p/cime/api/platforms", lambda route: route.fulfill(json={
                "platforms": [{"id": "cime", "notice": {"title": "플랫폼 고지", "lines": ["이용 안내입니다."]}}],
            }))
            switch.locator('button:text-is("켜기")').click()
            dialog = page.locator("dialog.notice-dialog")
            dialog.wait_for()
            initial = requests.count(url + "/api/platforms")
            page.clock.fast_forward(10000)
            page.wait_for_timeout(300)
            assert requests.count(url + "/api/platforms") == initial
            dialog.get_by_text("동의하고 켜기").click()
            switch.locator('[data-role="selected"]:text-is("켜짐")').wait_for()

            chzzk = platform_switch(page, "chzzk")
            chzzk.locator('button:text-is("끄기")').click()
            # "적용 대기"는 누르기 전에도 붙어 있을 수 있다. 끄기가 저장된 뒤에만 나오는 "꺼짐"을 먼저 기다린다
            chzzk.locator('[data-role="selected"]:text-is("꺼짐")').wait_for()
            assert chzzk.locator('[data-role="pending"]').inner_text() == "적용 대기"
            assert s.store.selection("chzzk").selected is False
            page.click("#logout")
            page.wait_for_selector("#username")
            assert page.url == url + "/login" and not errors
    finally:
        srv.should_exit = True
        thread.join(10)


def test_hub_browser_view_only_does_not_request_disable_reason(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    monkeypatch.setenv("LIVE_RECORDER_SETUP_CODE", "off")
    s = site(account=False)
    with TestClient(s.app) as client:
        assert s.report(client, "chzzk", selected=True).status_code == 200
    s.store.choose("chzzk", True)
    s.store.choose("chzzk", False)

    srv, thread, url = _start_server(s.app)
    try:
        with sync_playwright() as p, p.chromium.launch() as browser:
            page = browser.new_page()
            requests, errors = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.clock.install()
            page.on("request", lambda req: requests.append(req.url))
            page.goto(url + "/?view=1")
            note = page.locator('.hub-row[data-platform="chzzk"] [data-role="blocked"]')
            note.wait_for()
            assert page.evaluate("location.hash") == "#platforms"
            assert page.locator(".tabs .tab:not([hidden])").all_text_contents() == ["홈"]
            with page.expect_response(url + "/api/platforms", timeout=12000):
                page.clock.fast_forward(5000)
            assert requests.count(url + "/p/chzzk/api/platforms") == 0
            assert note.inner_text() == "플랫폼이 아직 적용하지 않았습니다"
            assert not errors
            secretstore.create_account(s.cfg.account_path, USER, PASSWORD)
            page.clock.fast_forward(5000)
            page.wait_for_selector("#username")
            assert page.url == url + "/login"
    finally:
        srv.should_exit = True
        thread.join(10)
