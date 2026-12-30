"""허브 첫 화면의 최근 녹화, 다운로드 모두 멈춤·이어서, 고르기 안내를 브라우저로 본다.

허브만 띄우고 `/p/<플랫폼>/…`의 답은 브라우저에서 끼워 넣는다. 실제로 물린 플랫폼으로 보는 시험은
`tests/chzzk/test_hub_home_live.py`다.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from live_recorder.core import link, secretstore
from live_recorder.hub import store as hub_store
from test_hub_screens import _playwright, _start_server, _until, open_platform_switches, platform_switch
from test_hub_web import PASSWORD, USER, site  # noqa: F401  (fixture)

SIZES = [(945, 940), (750, 750), (390, 844)]
IDS = ("chzzk", "cime", "youtube")
NAMES = {"chzzk": "첫째", "cime": "둘째", "youtube": "셋째"}


def session(number: int, **over: Any) -> dict[str, Any]:
    row = {"id": number, "channel_name": f"채널 {number}", "title": f"방송 제목 {number} " + "아주 긴 제목 " * 12,
           "started_at": "2026-01-02T03:04:00+00:00", "ended_at": "2026-01-02T05:06:00+00:00", "media_seconds": 3723}
    row.update(over)
    return row


class Fakes:
    """플랫폼의 답. 플랫폼마다 바꿔 가며 쓴다."""

    def __init__(self) -> None:
        self.sessions: dict[str, Any] = {p: [session(1), session(2), session(3)] for p in IDS}
        self.downloads: dict[str, bool] = {p: True for p in IDS}
        self.fail: set[tuple[str, str, str]] = set()     # (플랫폼, 방식, 안쪽 경로)
        self.calls: list[tuple[str, str, str, Any]] = [] # (플랫폼, 방식, 안쪽 경로와 질의, 본문)

    def handle(self, route: Any) -> None:
        request = route.request
        parts = urlsplit(request.url)
        _, _, platform, inner = parts.path.split("/", 3)
        inner = "/" + inner
        body = json.loads(request.post_data) if request.post_data else None
        self.calls.append((platform, request.method, inner + (f"?{parts.query}" if parts.query else ""), body))
        if (platform, request.method, inner) in self.fail:
            route.fulfill(status=502, content_type="application/json", body='{"error": "<b>받는 쪽</b> 오류"}')
        elif inner == "/api/sessions":
            route.fulfill(json={"sessions": self.sessions[platform]})
        elif inner == "/api/settings":
            settings = {"quality_ceiling": "best", "replay_paused": False} if self.downloads[platform] else {"a_paused": "x"}
            route.fulfill(json={"settings": settings})
        else:
            route.fulfill(status=404, json={"error": "없음"})

    def count(self, platform: str, inner: str, method: str = "GET") -> int:
        return sum(1 for p, m, i, _ in self.calls if (p, m, i.split("?")[0]) == (platform, method, inner))


@pytest.fixture
def home(site, monkeypatch):  # noqa: F811
    """플랫폼 셋이 연결된 허브와 첫 화면. `open_page(selected=...)`가 브라우저를 연다."""
    sync_playwright = _playwright(monkeypatch)
    s = site(platforms=IDS)
    with TestClient(s.app) as client:
        for platform in IDS:
            assert s.report(client, platform, name=NAMES[platform], selected=False).status_code == 200
    srv, thread, url = _start_server(s.app)
    fakes = Fakes()
    with sync_playwright() as p, p.chromium.launch() as browser:
        pages = []

        def open_page(selected=IDS, *, width=945, height=940, hash_=""):
            for platform in IDS:
                s.store.choose(platform, platform in selected)
            context = browser.new_context(viewport={"width": width, "height": height}, locale="ko-KR")
            page = context.new_page()
            page.errors = []
            page.on("pageerror", lambda e: page.errors.append(str(e)))
            page.clock.install()
            page.route(re.compile(r"/p/[a-z]+/api/(sessions|settings)(\?.*)?$"), fakes.handle)
            if hash_:
                login = page.request.post(url + "/api/login", headers={"Origin": url},
                                          data={"username": USER, "password": PASSWORD})
                assert login.ok
                page.goto(url + "/" + hash_)
                page.locator("#platform-tabs a").first.wait_for()
            else:
                page.goto(url + "/login")
                page.fill("#username", USER)
                page.fill("#password", PASSWORD)
                page.click("button[type=submit]")
                page.wait_for_selector("#hub-list .hub-row")
            pages.append(page)
            return page

        try:
            yield s, fakes, open_page, url
            for page in pages:
                assert page.errors == []
        finally:
            srv.should_exit = True
            thread.join(10)


def row(page: Any, platform: str) -> Any:
    return page.locator(f'.hub-row[data-platform="{platform}"]')


def refresh(page: Any, url: str, ms: int = 5000) -> None:
    """화면 시계를 돌려 목록 갱신 한 번을 일으키고 그 답을 기다린다."""
    with page.expect_response(url + "/api/platforms"):
        page.clock.fast_forward(ms)
    page.wait_for_timeout(200)


# ---- 최근 녹화 ----

def test_recent_recordings_of_each_open_platform(home):
    _s, fakes, open_page, _url = home
    fakes.sessions["chzzk"] = [session(1, title="<img src=x onerror=window.bad=1>", channel_name="<b>굵게</b>",
                                       ended_at=None, media_seconds=None),
                               session(2, channel_name=None, title=""), session(3, media_seconds=None), session(4)]
    fakes.sessions["cime"] = []
    page = open_page(selected=("chzzk", "cime"))
    items = row(page, "chzzk").locator(".hub-recent li")
    items.first.wait_for()
    assert items.count() == 3                                       # 답에 더 있어도 3건만
    first = items.nth(0)
    assert first.locator(".hub-recent-channel").inner_text() == "<b>굵게</b>"
    assert first.locator(".hub-recent-title").inner_text() == "<img src=x onerror=window.bad=1>"
    assert first.locator(".hub-recent-len").inner_text() == "녹화 중"
    assert first.locator(".hub-recent-when").inner_text() == "2026-01-02 12:04"   # 한국 시각
    assert items.nth(1).locator(".hub-recent-channel").inner_text() == "지운 채널"
    assert items.nth(1).locator(".hub-recent-title").inner_text() == "제목 없음"
    assert items.nth(1).locator(".hub-recent-len").inner_text() == "1:02:03"
    assert items.nth(2).locator(".hub-recent-len").inner_text() == "2:02:00"      # 길이를 모르면 시작과 끝의 차이
    assert page.locator(".hub-list img, .hub-list b").count() == 0 and page.evaluate("window.bad") is None
    assert ("chzzk", "GET", "/api/sessions?limit=3", None) in fakes.calls
    assert row(page, "chzzk").locator('a[href="/p/chzzk/#history"]').count() == 1
    assert row(page, "cime").locator(".hub-recent").inner_text() == "녹화가 없습니다"
    assert row(page, "youtube").locator(".hub-recent").count() == 0             # 닫힌 플랫폼
    assert row(page, "youtube").locator('a[href$="#history"]').count() == 0
    assert fakes.count("youtube", "/api/sessions") == 0 and fakes.count("youtube", "/api/settings") == 0
    assert row(page, "chzzk").locator(".hub-row-name").inner_text() == NAMES["chzzk"]


def test_a_platform_that_fails_says_so_only_in_its_own_row(home):
    _s, fakes, open_page, url = home
    fakes.fail.add(("cime", "GET", "/api/sessions"))
    fakes.sessions["youtube"] = None
    page = open_page()
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    _until(page, "document.querySelectorAll('.hub-recent-failed').length === 2")
    for platform in ("cime", "youtube"):
        assert row(page, platform).locator(".hub-recent").inner_text() == "받지 못했습니다"
    assert not page.is_visible("#hub-error")
    refresh(page, url)                                          # 목록을 다시 그려도 그대로다
    assert row(page, "cime").locator(".hub-recent").inner_text() == "받지 못했습니다"
    assert row(page, "chzzk").locator(".hub-recent li").count() == 3


def test_recent_recordings_are_asked_when_opened_each_minute_and_when_a_platform_opens(home):
    s, fakes, open_page, url = home
    page = open_page(selected=("chzzk",))
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    assert fakes.count("chzzk", "/api/sessions") == 1 and fakes.count("cime", "/api/sessions") == 0
    for _ in range(10):                                         # 50초: 목록은 다시 읽어도 최근 녹화는 그대로다
        refresh(page, url)
    assert fakes.count("chzzk", "/api/sessions") == 1
    refresh(page, url, 5000)
    refresh(page, url, 5000)
    assert fakes.count("chzzk", "/api/sessions") == 2
    s.store.choose("cime", True)                                # 열림이 바뀌면 1분을 기다리지 않는다
    refresh(page, url)
    row(page, "cime").locator(".hub-recent li").first.wait_for()
    assert fakes.count("cime", "/api/sessions") == 1 and fakes.count("chzzk", "/api/sessions") == 2
    s.store.choose("cime", False)                               # 닫히면 앞서 보인 것도 뺀다
    refresh(page, url)
    assert row(page, "cime").locator(".hub-recent").count() == 0
    s.store.choose("cime", True)                                # 다시 열리면 앞의 것을 그대로 보이지 않고 새로 묻는다
    fakes.fail.add(("cime", "GET", "/api/sessions"))
    refresh(page, url)
    row(page, "cime").locator(".hub-recent-failed").wait_for()
    assert row(page, "cime").locator(".hub-recent li").count() == 0 and fakes.count("cime", "/api/sessions") == 2
    before = fakes.count("chzzk", "/api/sessions")
    page.click('.tab[data-view="settings"]')
    page.click('.tab[data-view="platforms"]')                   # 화면을 다시 열면 바로 묻는다
    _until_count(page, fakes, "chzzk", before + 1)


def test_recent_recordings_are_asked_again_when_a_lost_platform_comes_back(home):
    s, fakes, open_page, url = home
    page = open_page(selected=("chzzk",))
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    s.mono += 40                                                # 보고가 끊겼다. 켜기로 골랐으므로 열린 채다
    fakes.fail.add(("chzzk", "GET", "/api/sessions"))
    refresh(page, url)
    assert row(page, "chzzk").get_attribute("data-state") == "lost" and fakes.count("chzzk", "/api/sessions") == 1
    page.click('.tab[data-view="settings"]')
    page.click('.tab[data-view="platforms"]')
    row(page, "chzzk").locator(".hub-recent-failed").wait_for()
    fakes.fail.clear()
    assert s.report(TestClient(s.app), "chzzk", name=NAMES["chzzk"], selected=True, seq=2).status_code == 200
    refresh(page, url)                                          # 1분을 기다리지 않는다
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    assert fakes.count("chzzk", "/api/sessions") == 3
    refresh(page, url)
    assert fakes.count("chzzk", "/api/sessions") == 3
    s.mono += 40                                                # 화면을 다시 열지 않아도 끊겼던 것을 기억한다
    refresh(page, url)
    assert fakes.count("chzzk", "/api/sessions") == 3
    assert s.report(TestClient(s.app), "chzzk", name=NAMES["chzzk"], selected=True, seq=3).status_code == 200
    refresh(page, url)
    assert fakes.count("chzzk", "/api/sessions") == 4


def _until_count(page: Any, fakes: Fakes, platform: str, want: int) -> None:
    for _ in range(100):
        if fakes.count(platform, "/api/sessions") >= want:
            break
        page.wait_for_timeout(50)
    assert fakes.count(platform, "/api/sessions") == want


def test_a_late_answer_for_a_closed_platform_is_not_shown(home):
    s, fakes, open_page, url = home
    held: list[Any] = []
    page = open_page(selected=())
    page.route(re.compile(r"/p/chzzk/api/sessions"), lambda route: held.append(route))
    s.store.choose("chzzk", True)
    refresh(page, url)
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    s.store.choose("chzzk", False)
    refresh(page, url)
    s.store.choose("chzzk", True)
    refresh(page, url)
    for _ in range(100):
        if len(held) == 2:
            break
        page.wait_for_timeout(50)
    held[1].fulfill(json={"sessions": [session(1, title="새 답")]})
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    held[0].fulfill(json={"sessions": [session(1, title="옛 답")]})
    page.wait_for_timeout(300)
    assert row(page, "chzzk").locator(".hub-recent-title").all_inner_texts() == ["새 답"]


# ---- 모두 멈춤·이어서 ----

def controls(fakes: Fakes) -> list[tuple[str, Any]]:
    return [(p, body) for p, method, inner, body in fakes.calls if method == "PATCH"]


def results(page: Any) -> list[str]:
    return page.locator("#hub-download-result li").all_inner_texts()


def test_pause_all_and_resume_all_change_each_platform_that_has_downloads(home):
    _s, fakes, open_page, _url = home
    fakes.downloads["cime"] = False
    page = open_page()
    page.locator("#hub-downloads").wait_for()
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 2")
    assert controls(fakes) == [("chzzk", {"replay_paused": True}), ("youtube", {"replay_paused": True})]
    assert results(page) == ["첫째: 멈췄습니다", "셋째: 멈췄습니다"]

    fakes.calls.clear()
    page.click("#hub-resume-all")
    confirm = page.locator(".inline-confirm")
    assert "따로 멈춰 둔" in confirm.inner_text()
    page.wait_for_timeout(200)
    assert controls(fakes) == []                               # 확인하기 전에는 보내지 않는다
    confirm.get_by_text("취소").click()
    page.wait_for_timeout(200)
    assert controls(fakes) == [] and page.locator(".inline-confirm").count() == 0
    page.click("#hub-resume-all")
    page.locator(".inline-confirm").get_by_text("모두 이어서").click()
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 2"
                 " && document.getElementById('hub-download-result').textContent.includes('이어')")
    assert controls(fakes) == [("chzzk", {"replay_paused": False}), ("youtube", {"replay_paused": False})]
    assert results(page) == ["첫째: 이어서 받습니다", "셋째: 이어서 받습니다"]


def test_a_failing_platform_does_not_stop_the_others(home):
    _s, fakes, open_page, _url = home
    page = open_page()
    page.locator("#hub-downloads").wait_for()
    for platform in ("chzzk", "youtube"):
        row(page, platform).locator(".hub-recent li").first.wait_for()
    fakes.fail |= {("chzzk", "PATCH", "/api/settings"), ("cime", "GET", "/api/settings")}
    fakes.calls.clear()
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 3")
    # 설정을 받지 못해도 앞서 안 이름으로 바꾼다
    assert controls(fakes) == [("chzzk", {"replay_paused": True}), ("cime", {"replay_paused": True}), ("youtube", {"replay_paused": True})]
    assert results(page) == ["첫째: 실패했습니다 (<b>받는 쪽</b> 오류)", "둘째: 멈췄습니다", "셋째: 멈췄습니다"]
    assert page.locator("#hub-download-result b").count() == 0
    assert page.is_enabled("#hub-pause-all")


def test_a_platform_whose_downloads_were_never_known_is_reported_as_failed(home):
    _s, fakes, open_page, _url = home
    fakes.fail.add(("cime", "GET", "/api/settings"))
    page = open_page()
    page.locator("#hub-downloads").wait_for()
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 3")
    assert [p for p, _ in controls(fakes)] == ["chzzk", "youtube"]
    assert results(page)[1].startswith("둘째: 실패했습니다")


def test_closed_platforms_are_not_paused_and_the_buttons_need_a_target(home):
    s, fakes, open_page, url = home
    fakes.downloads = {p: p == "cime" for p in IDS}
    page = open_page(selected=("chzzk",))
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    assert not page.is_visible("#hub-downloads")              # 다운로드가 있는 열린 플랫폼이 없다
    s.store.choose("cime", True)
    refresh(page, url)
    page.locator("#hub-downloads").wait_for()
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 1")
    assert [p for p, _ in controls(fakes)] == ["cime"] and fakes.count("youtube", "/api/settings") == 0
    s.store.choose("cime", False)
    refresh(page, url)
    assert not page.is_visible("#hub-downloads")


@pytest.mark.parametrize("settings", [{}, {"replay_paused": "false"}, {"replay_paused": None}, {"paused_at": True}])
def test_only_an_on_off_pause_setting_makes_a_target(home, settings):
    s, _fakes, open_page, url = home
    page = open_page(selected=())
    page.route(re.compile(r"/p/chzzk/api/settings"), lambda route: route.fulfill(json={"settings": settings}))
    s.store.choose("chzzk", True)
    refresh(page, url)
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    assert not page.is_visible("#hub-downloads")


# ---- 고르기 안내와 보기 전용 ----

def test_the_guide_shows_only_while_nothing_is_selected(home):
    s, _fakes, open_page, url = home
    page = open_page(selected=())
    guide = page.locator("#hub-none")
    assert guide.inner_text() == "켜진 플랫폼이 없습니다. 전역설정 > 플랫폼에서 사용할 플랫폼을 켜 주십시오."
    guide.get_by_role("link", name="전역설정 > 플랫폼").click()
    page.locator("#spanel-platforms").wait_for()
    assert urlsplit(page.url).fragment == "settings/platforms"
    with page.expect_response(url + "/api/platforms"):
        page.locator('.tab[data-view="platforms"]').click()
    assert guide.is_visible()
    s.store.choose("cime", True)
    refresh(page, url)
    guide.wait_for(state="hidden")


def test_view_only_neither_asks_platforms_nor_shows_the_controls(site, monkeypatch):  # noqa: F811
    sync_playwright = _playwright(monkeypatch)
    s = site(account=False)
    with TestClient(s.app) as client:
        assert s.report(client, "chzzk", selected=True).status_code == 200
        assert s.report(client, "cime", selected=False).status_code == 200
    s.store.choose("chzzk", True)
    srv, thread, url = _start_server(s.app)
    try:
        with sync_playwright() as p, p.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 945, "height": 940}, locale="ko-KR")
            requests: list[str] = []
            page.on("request", lambda req: requests.append(req.url))
            page.clock.install()
            page.goto(url + "/?view=1")
            page.wait_for_selector("#hub-list .hub-row")
            refresh(page, url, 65000)
            assert not any("/p/" in request for request in requests)
            assert page.locator(".hub-recent").count() == 0 and page.locator("#hub-list a").count() == 1
            assert not page.is_visible("#hub-downloads")
            tabs = page.locator("#platform-tabs a")
            assert tabs.count() == 1 and tabs.first.is_visible()
            assert tabs.first.get_attribute("href") == "/p/chzzk/"
            assert page.locator("#platform-switches button, #hub-list a[href='#settings/platforms']").count() == 0
            s.store.choose("chzzk", False)
            refresh(page, url)
            assert not page.is_visible("#hub-none")
            assert tabs.count() == 1  # 끄기 적용을 기다리는 동안에는 열린 채다
            selection = s.store.selection("chzzk")
            assert s.report(TestClient(s.app), "chzzk", selected=False, seq=2,
                            applied_selection=selection.number, applied_selected=False).status_code == 200
            refresh(page, url)
            assert tabs.count() == 0
    finally:
        srv.should_exit = True
        thread.join(10)


# ---- 화면 크기 ----

def test_three_platforms_with_three_recordings_each_fit_without_page_scroll(home):
    _s, _fakes, open_page, _url = home
    page = open_page()
    _until(page, "document.querySelectorAll('.hub-recent li').length === 9")
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 3")
    page.click("#hub-resume-all")
    page.locator(".inline-confirm").wait_for()
    for width, height in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        wide, high = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
        assert wide <= width, (width, wide)
        confirm = page.locator(".inline-confirm").bounding_box()
        first = page.locator("#hub-download-result li").first.bounding_box()
        assert confirm["y"] + confirm["height"] <= first["y"], (width, "확인 줄이 결과를 덮는다")
        title = row(page, "chzzk").locator(".hub-recent-title").first.bounding_box()
        assert title["width"] >= 200, (width, title["width"])          # 좁은 화면에서도 제목이 읽힌다
        if width > 390:
            assert high <= height, (width, high)


# ---- 위쪽 플랫폼 링크와 전역설정 > 플랫폼 ----

@pytest.mark.parametrize(("hash_", "panel"), [
    ("#files", "#view-files"),
    ("#settings/account", "#spanel-account"),
])
def test_direct_links_show_platform_tabs_without_reading_recent_recordings(home, hash_, panel):
    s, fakes, open_page, url = home
    page = open_page(selected=("chzzk",), hash_=hash_)
    page.locator(panel).wait_for()
    assert urlsplit(page.url).fragment == hash_[1:]
    assert page.locator("#platform-tabs a").all_text_contents() == [NAMES["chzzk"]]
    s.store.choose("youtube", True)
    refresh(page, url, 65000)
    assert page.locator("#platform-tabs a").all_text_contents() == [NAMES["chzzk"], NAMES["youtube"]]
    assert fakes.calls == []  # 홈을 열기 전에는 최근 녹화와 다운로드 설정을 묻지 않는다
    page.locator('.tab[data-view="platforms"]').click()
    row(page, "chzzk").locator(".hub-recent li").first.wait_for()
    assert fakes.count("chzzk", "/api/sessions") == 1


def test_platform_switches_fit_and_keep_focus_on_refresh(home):
    _s, _fakes, open_page, url = home
    page = open_page(selected=("chzzk", "youtube"))
    open_platform_switches(page)
    for width, height in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        wide, high = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
        assert wide <= width, (width, wide)
        if width > 390:
            assert high <= height, (height, high)

    enable = platform_switch(page, "cime").locator('button:text-is("켜기")')
    enable.focus()
    refresh(page, url)
    assert enable.evaluate("(button) => button === document.activeElement")


def test_platform_list_failure_is_shown_on_home_and_settings(home):
    _s, _fakes, open_page, url = home
    page = open_page()
    open_platform_switches(page)
    path = url + "/api/platforms"
    page.route(path, lambda route: route.fulfill(status=503, json={"error": "목록을 읽지 못했습니다"}))
    refresh(page, url)
    error = page.locator("#platform-switch-error")
    assert error.is_visible() and error.inner_text() == "목록을 읽지 못했습니다"
    page.locator('.tab[data-view="platforms"]').click()
    page.locator('#hub-error:text-is("목록을 읽지 못했습니다")').wait_for()
    page.unroute(path)
    refresh(page, url)
    assert page.locator("#hub-error").get_attribute("hidden") is not None
    assert error.get_attribute("hidden") is not None


def test_platform_switch_keeps_focus_after_blocked_reason_arrives(home):
    s, _fakes, open_page, url = home
    page = open_page(selected=())
    held = []
    page.route(url + "/p/cime/api/platforms", lambda route: held.append(route))
    assert s.report(TestClient(s.app), "cime", selected=True, seq=2).status_code == 200
    open_platform_switches(page)
    switch = platform_switch(page, "cime")
    note = switch.locator('[data-role="blocked"]')
    note.wait_for()
    assert note.inner_text() == "플랫폼이 아직 적용하지 않았습니다"
    enable = switch.locator('button:text-is("켜기")')
    enable.focus()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert len(held) == 1
    held[0].fulfill(json={"platforms": [{"id": "cime", "disable_blocked": "녹화 중이라 끌 수 없습니다"}]})
    switch.locator('[data-role="blocked"]:text-is("녹화 중이라 끌 수 없습니다")').wait_for()
    refresh(page, url)
    assert enable.evaluate("(button) => button === document.activeElement")


def test_a_late_platform_list_cannot_undo_a_switch(home):
    _s, _fakes, open_page, url = home
    page = open_page(selected=("chzzk",))
    open_platform_switches(page)
    delayed = []

    def hold_first_list(route):
        if not delayed:
            delayed.append((route, route.fetch().json()))
        else:
            route.continue_()

    page.route(url + "/api/platforms", hold_first_list)
    page.clock.fast_forward(5000)
    for _ in range(100):
        if delayed:
            break
        page.wait_for_timeout(50)
    assert len(delayed) == 1
    captured, old_list = delayed[0]
    switch = platform_switch(page, "cime")
    switch.locator('button:text-is("켜기")').click()
    link = page.locator('#platform-tabs a[href="/p/cime/"]')
    link.wait_for()

    with page.expect_response(url + "/api/platforms"):
        captured.fulfill(json=old_list)
    page.wait_for_timeout(200)
    assert link.is_visible()
    assert switch.locator('[data-role="selected"]').inner_text() == "켜짐"


def test_platform_list_connection_failure_is_shown_in_both_places(home):
    _s, _fakes, open_page, _url = home
    page = open_page()
    open_platform_switches(page)
    page.evaluate("""() => {
      const fetchOnline = window.fetch;
      window.fetch = (url, options) => url === "/api/platforms"
        ? Promise.reject(new TypeError("시험 연결 끊김"))
        : fetchOnline(url, options);
    }""")
    page.clock.fast_forward(5000)
    error = "서버에 연결하지 못했습니다."
    page.locator(f'#platform-switch-error:text-is("{error}")').wait_for(timeout=5000)
    page.locator('.tab[data-view="platforms"]').click()
    page.locator(f'#hub-error:text-is("{error}")').wait_for()
