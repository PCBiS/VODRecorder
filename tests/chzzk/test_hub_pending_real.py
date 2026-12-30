"""허브에서 끈 플랫폼이 거부하면 화면이 "적용 대기"를 보인다.

실제 소켓의 허브와 허브에 물린 플랫폼 앱(치지직)을 붙이고, 플랫폼의 상태 보고가 실제 허브와 오간다.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
import uvicorn

from conftest import REPLAY_EXTENSIONS, Harness
from live_recorder import web
from live_recorder.core import link
from live_recorder.core import store as st
from live_recorder.hub import forward
from live_recorder.hub.peers import Peer
from live_recorder.instance import state_link
from test_hub_forward import PASSWORD, USER, Hub, Serve
from test_hub_forward_browser import ENV_TO_CLEAR
from test_hub_gate import setup_attached_env
from test_hub_screens import _playwright, _until, enable_from_settings, open_platform_switches, platform_switch

PLATFORM = "chzzk"
ROW = f'.hub-row[data-platform="{PLATFORM}"]'
NOT_APPLIED = "플랫폼이 아직 적용하지 않았습니다"


class _Held(Serve):
    """미리 잡아 둔 소켓으로 띄운다: 허브가 상대의 포트를 알아야 하고, 플랫폼은 허브의 주소를 알아야 뜬다."""

    def __init__(self, sock: socket.socket, app: Any, **config: Any) -> None:
        super().__init__(app, **config)
        self.sock, self.port = sock, sock.getsockname()[1]

    def start(self) -> "_Held":
        self.server = uvicorn.Server(uvicorn.Config(self.app, log_config=None, access_log=False, server_header=False,
                                                    date_header=False, **self.config))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock.dup()]}, daemon=True)
        self.thread.start()
        _wait(lambda: self.server.started, "플랫폼 서버가 뜨지 않았다", 30)
        return self


def _wait(check: Callable[[], Any], what: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


def _bind(port: int = 0) -> socket.socket:
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


class Site:
    def __init__(self, hub: Hub, harness: Harness, sock: socket.socket, join: Callable[[], None]) -> None:
        self.hub, self.harness, self.port = hub, harness, sock.getsockname()[1]
        self.join = join   # 접점 값을 환경에 넣는다(플랫폼은 읽은 비밀을 환경에서 지우므로 뜰 때마다 넣는다)
        self.app: Any = None
        self.platform: _Held | None = None
        self.sock: socket.socket | None = sock

    def start_platform(self) -> None:
        sock = self.sock or _bind(self.port)
        self.sock = None
        self.join()
        self.app = web.create_app(self.harness.cfg, self.harness.timings, disk_free=self.harness.disk_free)
        before = self.hub.receiver.snapshot(PLATFORM)
        self.platform = _Held(sock, self.app, timeout_graceful_shutdown=5).start()
        _wait(lambda: (shot := self.hub.receiver.snapshot(PLATFORM)) is not None
              and (before is None or shot.generation != before.generation), "플랫폼의 첫 보고가 오지 않았다")
        time.sleep(1.05 - time.time() % 1)      # 관문은 뜬 초의 다음 초부터 서명된 것을 받는다

    def stop_platform(self) -> None:
        if self.platform is not None:
            self.platform.stop()
            self.platform = None

    def reports(self, count: int = 2) -> None:
        """지금부터 보고가 `count`번 더 올 때까지 기다린다(앞의 것에 대한 답을 플랫폼이 처리한 뒤를 본다)."""
        start = self.hub.receiver.snapshot(PLATFORM).seq
        _wait(lambda: self.hub.receiver.snapshot(PLATFORM).seq >= start + count, "보고가 이어지지 않는다")

    def choose(self, action: str) -> dict[str, Any]:
        reply = self.hub.request("POST", f"/api/platforms/{PLATFORM}/{action}", [("Content-Type", "application/json")], b"{}")
        assert reply.status == 200, reply.body
        return reply.json()["platform"]

    def row(self) -> dict[str, Any]:
        rows = self.hub.get("/api/platforms").json()["platforms"]
        return next(r for r in rows if r["id"] == PLATFORM)

    def settle(self, selected: bool) -> None:
        _wait(lambda: (row := self.row())["pending"] is False and row["running"] is selected, "선택이 적용되지 않았다")

    def refuse(self) -> None:
        """켜서 적용된 뒤에 끈다. 확장이 켜져 있어 플랫폼이 거부한다."""
        self.choose("enable")
        self.settle(True)
        assert self.choose("disable")["selected"] is False
        self.reports()


@pytest.fixture
def site(tmp_path: Path, server: Any, tools: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Any:
    raw_secret = setup_attached_env(monkeypatch, PLATFORM)
    harness = Harness(tmp_path / "platform", server, tools)
    harness.store.set_extra({"ext:enabled": list(REPLAY_EXTENSIONS)})
    harness.store.close()
    sock = _bind()
    peers = {PLATFORM: Peer(PLATFORM, "http", "127.0.0.1", sock.getsockname()[1], link.Secret.from_text(raw_secret))}
    with pytest.MonkeyPatch.context() as mp:
        for name in ENV_TO_CLEAR:
            mp.delenv(name, raising=False)
        hub = Hub(tmp_path / "hubside", peers, max_connections=forward.MAX_CONNECTIONS).start()
    def join() -> None:
        monkeypatch.setenv(state_link.URL_ENV, hub.url)
        monkeypatch.setenv(state_link.SECRET_ENV, raw_secret)
        monkeypatch.setenv(state_link.INTERVAL_ENV, "0.2")

    made = Site(hub, harness, sock, join)
    try:
        hub.login()
        made.start_platform()
        yield made
    finally:
        made.stop_platform()
        hub.stop()
        if made.sock is not None:
            made.sock.close()


def _set_extensions(harness: Harness, names: list[str]) -> None:
    store = st.Store(harness.cfg.db_path, harness.cfg.record_root, harness.cfg.telegram_path)
    try:
        store.set_extra({"ext:enabled": names})
    finally:
        store.close()


def test_a_refused_turn_off_stays_pending_until_the_extension_is_off(site: Site) -> None:
    site.refuse()
    engine = site.app.state.engine
    row = site.row()
    assert (row["selected"], row["pending"], row["running"]) == (False, True, True)
    assert engine.platform_on(PLATFORM) is True
    status = site.hub.get(f"/status/{PLATFORM}", auth="none").json()
    assert (status["selected"], status["pending"]) == (False, True)
    # 다시 눌러도 확장이 켜져 있는 한 풀리지 않는다
    site.choose("disable")
    site.reports(3)
    assert (site.row()["pending"], site.row()["running"]) == (True, True)
    assert engine.platform_on(PLATFORM) is True
    # 확장을 끄고 다시 띄우면 저장해 둔 켜짐을 이어받은 플랫폼이 허브의 꺼짐을 적용한다
    site.stop_platform()
    _set_extensions(site.harness, [])
    site.start_platform()
    site.settle(False)
    assert site.app.state.engine.platform_on(PLATFORM) is False
    assert site.row()["selected"] is False


def _login(browser: Any, url: str) -> tuple[Any, Any, list[str]]:
    context = browser.new_context(viewport={"width": 960, "height": 540}, locale="ko-KR")
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.clock.install()
    page.goto(url + "/login")
    page.fill("#username", USER)
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector(ROW)
    return context, page, errors


def _text(role: str) -> str:
    return f'(document.querySelector(\'{ROW} [data-role="{role}"]\') || {{}}).textContent'


def test_the_hub_screen_shows_pending_and_why_it_cannot_be_turned_off(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    site.refuse()
    sync_playwright = _playwright(monkeypatch)
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
        try:
            lookups: list[str] = []
            context, page, errors = _login(browser, site.hub.url)
            page.on("request", lambda r: lookups.append(r.url) if r.url.endswith(f"/p/{PLATFORM}/api/platforms") else None)
            _until(page, f'{_text("pending")} === "적용 대기"')
            _until(page, f'String({_text("blocked")}).includes("끌 수 없습니다")')
            assert page.locator(f'{ROW} a[href="/p/{PLATFORM}/"]').is_visible()
            assert "확장" in page.inner_text(f'{ROW} [data-role="blocked"]')
            assert page.inner_text(f'{ROW} [data-role="selected"]') == "꺼짐"
            assert page.locator(f'{ROW} [data-role="blocked"]').is_visible()

            open_platform_switches(page)
            switch = platform_switch(page, PLATFORM)
            assert "끌 수 없습니다" in switch.locator('[data-role="blocked"]').inner_text()
            assert switch.locator('[data-role="pending"]').inner_text() == "적용 대기"
            assert switch.locator('[data-role="selected"]').inner_text() == "꺼짐"

            # 목록을 몇 번 다시 읽어도 까닭은 남고, 30초 안에는 다시 묻지 않는다
            def refresh(milliseconds: int) -> None:
                with page.expect_response(lambda r: r.url.endswith("/api/platforms") and "/p/" not in r.url):
                    page.clock.fast_forward(milliseconds)
                page.wait_for_timeout(300)

            first = len(lookups)
            for _ in range(3):
                refresh(5000)
                assert "끌 수 없습니다" in switch.locator('[data-role="blocked"]').inner_text()
                assert "끌 수 없습니다" in page.inner_text(f'{ROW} [data-role="blocked"]')
            assert len(lookups) == first, lookups
            refresh(31000)
            _wait_browser(page, lambda: len(lookups) == first + 1)
            assert not errors, errors
            context.close()

            # 까닭을 받지 못하면 적용하지 않았다는 말만 보인다
            context = browser.new_context(viewport={"width": 960, "height": 540}, locale="ko-KR")
            context.route(f"**/p/{PLATFORM}/api/platforms",
                          lambda route: route.fulfill(status=200, content_type="application/json",
                                                      body=json.dumps({"platforms": []})))
            page = context.new_page()
            page.goto(site.hub.url + "/login")
            page.fill("#username", USER)
            page.fill("#password", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_selector(ROW)
            _until(page, f'{_text("blocked")} === "{NOT_APPLIED}"')

            # 다시 켜면 적용되어 대기 표시와 까닭이 사라진다
            enable_from_settings(page, PLATFORM)
            site.settle(True)
            _until(page, f'document.querySelector(\'{ROW} [data-role="pending"]\') === null')
            assert page.locator(f'{ROW} [data-role="blocked"]').count() == 0
            context.close()
        finally:
            browser.close()


def test_the_reason_is_shown_only_for_a_row_that_was_turned_off(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """켜기를 기다리는 행에는 표시만 있고 까닭 안내와 조회가 없다. 대기가 풀리면 앞서 받은 까닭을 다시 보이지 않는다."""
    sync_playwright = _playwright(monkeypatch)
    row = {"id": PLATFORM, "name": PLATFORM, "prefix": f"/p/{PLATFORM}", "state": "ok", "chosen": True,
           "needs_consent": False, "consented": False}
    shown: dict[str, Any] = {"selected": True, "pending": True, "running": True}
    reason = {"disable_blocked": "가짜 까닭입니다"}

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
        try:
            context = browser.new_context(viewport={"width": 960, "height": 540}, locale="ko-KR")
            lookups: list[str] = []

            def platform_list(route: Any) -> None:
                lookups.append(route.request.url)
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"platforms": [{"id": PLATFORM, **reason}]}))

            context.route(f"**/p/{PLATFORM}/api/platforms", platform_list)
            context.route(site.hub.url + "/api/platforms",
                          lambda route: route.fulfill(status=200, content_type="application/json",
                                                      body=json.dumps({"platforms": [{**row, **shown}]})))
            page = context.new_page()
            page.clock.install()
            page.goto(site.hub.url + "/login")
            page.fill("#username", USER)
            page.fill("#password", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_selector(f'{ROW} [data-role="pending"]')

            def refresh(selected: str) -> None:
                page.clock.fast_forward(5000)
                _until(page, f'{_text("selected")} === "{selected}"')

            assert page.locator(f'{ROW} [data-role="blocked"]').count() == 0 and lookups == []
            # 꺼 달라고 했고 아직 적용 전이지만 플랫폼이 이미 일하지 않는 행에는 까닭 안내가 없다
            shown.update(selected=False, running=False)
            refresh("꺼짐")
            assert page.locator(f'{ROW} [data-role="blocked"]').count() == 0 and lookups == []
            shown.update(running=True)
            page.clock.fast_forward(5000)
            _until(page, f'{_text("blocked")} === "가짜 까닭입니다"')
            # 적용됐다가 30초 안에 다시 대기가 되면 옛 까닭 대신 기본 안내를 보이고, 다시 묻지 않는다
            shown.update(selected=True, pending=False)
            refresh("켜짐")
            shown.update(selected=False, pending=True)
            refresh("꺼짐")
            assert page.inner_text(f'{ROW} [data-role="blocked"]') == NOT_APPLIED
            assert len(lookups) == 1, lookups
            context.close()
        finally:
            browser.close()


def _wait_browser(page: Any, check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "브라우저 요청을 기다리다 시간이 지났다"
        page.wait_for_timeout(100)


def turn_off(site: Site) -> None:
    site.stop_platform()
    _set_extensions(site.harness, [])
    site.start_platform()
    site.choose("enable")
    site.settle(True)
    assert site.hub.get(f"/p/{PLATFORM}/api/channels").status == 200
    site.choose("disable")
    site.settle(False)


def test_off_routes_and_reopening(site: Site) -> None:
    site.refuse()
    hub = site.hub
    prefix = f"/p/{PLATFORM}"
    assert hub.get(prefix + "/").status == 200
    assert hub.get(prefix + "/api/channels").status == 200
    site.stop_platform()
    _set_extensions(site.harness, [])
    site.start_platform()
    site.settle(False)
    assert hub.get(prefix).status == 308
    page = hub.get(prefix + "/")
    assert page.status == 409 and page.one("content-type").startswith("text/html")
    assert "꺼져 있습니다" in page.body.decode() and b'href="/"' in page.body
    assert page.one("cache-control") == "no-store" and b"<script" not in page.body and b"<style" not in page.body
    for inner in ("/api/channels", "/api/view/channels", "/api/sessions", "/api/view/sessions", "/api/logs",
                  "/api/files/list", "/static/app.js", "/api/openapi.json", "/api/guide",
                  "/api/platforms/", "/api/platforms?more=1"):
        reply = hub.get(prefix + inner)
        assert reply.status == 409, inner
        assert reply.one("cache-control") == "no-store"
        assert reply.json() == {"code": "platform_off", "state": "off", "error": "플랫폼이 꺼져 있습니다."}
    notice = prefix + "/api/platforms"
    assert hub.get(notice).status == 200
    assert hub.request("HEAD", notice).status == 409
    assert hub.request("POST", notice).status == 409
    assert hub.get(prefix + "/api/%70latforms").status == 404
    assert hub.get(prefix + "/api%2Fplatforms").status == 404
    assert hub.get(notice, auth="none").status == 401
    assert hub.get(prefix + "/", auth="none").status == 303
    assert hub.request("POST", notice, csrf=False).status == 403
    assert hub.get(notice, auth=("bearer", "vr_" + "0" * 43)).status == 401
    for scope in ("view", "operate", "archive"):
        value, _ = hub.make_key(scope)
        for inner in ("/", "/api/channels", "/api/platforms"):
            reply = hub.get(prefix + inner, auth=("bearer", value))
            if scope == "archive":
                assert reply.status == 403
            else:
                assert reply.status == 409
                assert reply.json() == {"code": "platform_off", "state": "off", "detail": "플랫폼이 꺼져 있습니다."}
    site.choose("enable")
    site.settle(True)
    assert hub.get(prefix + "/").status == 200
    assert hub.get(prefix + "/api/channels").status == 200


def test_off_view_only(site: Site) -> None:
    turn_off(site)
    hub = site.hub
    hub.cfg.account_path.unlink()  # 시험용 허브를 계정 없는 보기 전용으로 바꾼다
    assert hub.get("/api/mode", auth="none").json()["mode"] == "view"
    for path in ("/", "/api/platforms", "/api/view/channels"):
        assert hub.get(f"/p/{PLATFORM}" + path, auth="none").status == 409
    refused = hub.request("POST", f"/p/{PLATFORM}/api/channels", auth="none")
    assert refused.status == 403 and refused.json()["view_only"]


def test_gate_only_when_working(site: Site) -> None:
    def has_gate():
        rows = site.hub.get(f"/p/{PLATFORM}/api/platforms").json()["platforms"]
        return "gate" in next(row for row in rows if row["id"] == PLATFORM)

    assert not has_gate()  # 기본 켜짐도 허브가 고르기 전에는 일하지 않는다
    site.refuse()
    assert has_gate()
    site.stop_platform()
    _set_extensions(site.harness, [])
    site.start_platform()
    site.settle(False)
    assert not has_gate()


@pytest.mark.parametrize("dirty", [False, True])
def test_off_browser(site: Site, monkeypatch: pytest.MonkeyPatch, dirty: bool) -> None:
    turn_off(site)
    url = site.hub.url
    platform = f"{url}/p/{PLATFORM}/"
    with _playwright(monkeypatch)() as p:
        browser = p.chromium.launch()
        try:
            context, page, errors = _login(browser, url)
            if not dirty:
                for width, height in ((945, 940), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    assert page.goto(platform).status == 409
                    assert "꺼져 있습니다" in page.inner_text("h1")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.get_by_role("link", name="홈으로 돌아가기").click()
                    page.wait_for_selector(ROW)
            site.choose("enable")
            site.settle(True)
            page.goto(platform)
            page.wait_for_selector("#view-channels:not([hidden])")
            page.wait_for_selector("#platform-switcher")
            page.route("**/api/conflict-test", lambda r: r.fulfill(status=409, json={"code": "conflict"}))
            assert page.evaluate('api("GET", "/api/conflict-test").catch(e => e.status)') == 409
            assert page.evaluate("timer !== null")
            dialogs, moves = [], []
            page.on("request", lambda r: moves.append(r.url) if r.is_navigation_request() else None)
            if dirty:
                page.click('button.tab[data-view="settings"]')
                page.click("#stab-general")
                field = page.locator('#settings-general-form select[name="display_date_format"]')
                target = "YYYY.MM.DD" if field.input_value() != "YYYY.MM.DD" else "YYYY/MM/DD"
                field.select_option(target)

                def stay(dialog):
                    dialogs.append(dialog.type)
                    dialog.dismiss()

                page.on("dialog", stay)
            site.choose("disable")
            site.settle(False)
            if dirty:
                page.evaluate("""() => Promise.allSettled([api("GET", "/api/channels"), api("GET", "/api/logs")])
                             .then(() => null)""")
                page.clock.fast_forward(10000)
                assert page.evaluate('api("GET", "/api/channels").catch(e => e.status)') == 409
                assert dialogs == ["beforeunload"] and not moves
                assert page.evaluate("timer === null") and field.input_value() == target
            else:
                with page.expect_response(lambda r: r.url.startswith(platform + "api/") and r.status == 409):
                    page.clock.fast_forward(5000)
                page.wait_for_selector(ROW, timeout=8000)
                assert moves == [url + "/"]
                assert page.locator(f'{ROW} a[href^="/p/"]').count() == 0
                assert page.locator(f'{ROW} a[href="#settings/platforms"]').inner_text() == "전역설정에서 켜기"
            assert not [e for e in errors if "status of 409" not in e]
            context.close()
        finally:
            browser.close()
