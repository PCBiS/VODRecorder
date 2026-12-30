"""실제 허브가 넘긴 플랫폼 화면(`/p/<플랫폼>/…`)의 브라우저 종단 시험.

응답을 끼워 넣지 않고 실제 소켓의 허브와 허브에 물린 플랫폼 앱(치지직)을 붙여,
로그인 → 플랫폼 켜기 → 열기 → 접두 요청 확인 → 전환 줄 → 위쪽 탭 전체 순회 →
설정 저장(CSRF 포함) → 허브 복귀까지 브라우저(Playwright)로 확인한다.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from conftest import REPLAY_EXTENSIONS, Harness
from live_recorder import web
from live_recorder.core import link
from live_recorder.hub import forward
from live_recorder.hub.peers import Peer
from live_recorder.instance import state_link
from test_hub_forward import PASSWORD, USER, Hub, Serve
from test_hub_gate import setup_attached_env
from test_hub_screens import _playwright, _until, enable_from_settings

PLATFORM = "chzzk"
PREFIX = f"/p/{PLATFORM}"
ENV_TO_CLEAR = (
    "LIVE_RECORDER_ADMIN_USER",
    "LIVE_RECORDER_ADMIN_PASSWORD",
    "LIVE_RECORDER_PROXY_SECRET",
    "LIVE_RECORDER_ALLOWED_WEB_HOSTS",
    "LIVE_RECORDER_API_KEYS",
    "LIVE_RECORDER_TRUSTED_PROXIES",
)


def _hub_api_paths() -> frozenset[str]:
    boot_js = (Path(web.UI_DIR) / "boot.js").read_text(encoding="utf-8")
    match = re.search(r"const\s+HUB_ROOT_PATHS\s*=\s*(\[[^\]]*\])", boot_js)
    assert match is not None, "boot.js에서 HUB_ROOT_PATHS 목록을 찾지 못했습니다"
    paths = {p for p in json.loads(match.group(1)) if p.startswith("/api/")}
    paths.add("/api/platforms")  # 전환 줄이 허브 목록을 읽는 주소
    return frozenset(paths)


HUB_API_PATHS = _hub_api_paths()


class _NetLog:
    """브라우저 요청·응답·오류를 모아 접두 규칙과 오류 여부를 검사한다."""

    def __init__(self, origin: str, prefix: str) -> None:
        self.origin = origin
        self.prefix = prefix
        self.responses: list[tuple[str, str, int]] = []  # (방식, 경로, 상태 코드)
        self.external: list[str] = []
        self.failed: list[tuple[str, str, str]] = []
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self._inflight = 0
        self._active = False

    def start(self) -> None:
        self._inflight = 0
        self._active = True

    def stop(self) -> None:
        self._active = False

    def on_request(self, _req: Any) -> None:
        if self._active:
            self._inflight += 1

    def on_response(self, resp: Any) -> None:
        if not self._active:
            return
        self._inflight = max(0, self._inflight - 1)
        url = resp.url
        if not url.startswith(self.origin):
            self.external.append(url)
            return
        path = urlparse(url).path
        self.responses.append((resp.request.method, path, resp.status))

    def on_request_failed(self, req: Any) -> None:
        if not self._active:
            return
        self._inflight = max(0, self._inflight - 1)
        failure = req.failure
        reason = failure if isinstance(failure, str) else getattr(failure, "error_text", str(failure))
        if reason == "net::ERR_ABORTED":
            return
        self.failed.append((req.method, urlparse(req.url).path, reason))

    def wait_idle(self, page: Any, timeout: float = 10.0) -> None:
        """보낸 요청이 모두 끝날 때까지 잠깐씩 기다린다(탭별 응답 귀속을 정확히 맞춘다)."""
        deadline = time.monotonic() + timeout
        quiet_since: float | None = None
        while time.monotonic() < deadline:
            if self._inflight == 0:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= 0.15:
                    return
            else:
                quiet_since = None
            page.wait_for_timeout(50)

    def on_page_error(self, err: Any) -> None:
        if self._active:
            self.page_errors.append(str(err))

    def on_console(self, msg: Any) -> None:
        if self._active and msg.type == "error":
            self.console_errors.append(msg.text)

    def check_clean(self, where: str, start: int = 0) -> None:
        slice_rows = self.responses[start:]
        bad_status = [(m, p, s) for m, p, s in slice_rows if s >= 400]
        assert not bad_status, f"[{where}] 상태 코드 400 이상 응답: {bad_status}"
        assert not self.external, f"[{where}] 다른 출처로 나간 요청: {self.external}"
        assert not self.failed, f"[{where}] 실패한 요청: {self.failed}"
        assert not self.page_errors, f"[{where}] 페이지 오류: {self.page_errors}"
        assert not self.console_errors, f"[{where}] 콘솔 오류: {self.console_errors}"

        bad_static = [(m, p, s) for m, p, s in slice_rows if p.startswith("/static/")]
        assert not bad_static, f"[{where}] 접두 없는 정적 자산 요청: {bad_static}"

        bad_api = [(m, p, s) for m, p, s in slice_rows if p.startswith("/api/") and p not in HUB_API_PATHS]
        assert not bad_api, f"[{where}] 접두 없는 플랫폼 API 요청: {bad_api}"

        for m, p, s in slice_rows:
            if p.startswith(f"{self.prefix}/"):
                continue
            if p in (f"{self.prefix}", "/"):
                continue
            if p.startswith("/api/") and p in HUB_API_PATHS:
                continue
            raise AssertionError(f"[{where}] 예상 밖 경로로 간 요청: {m} {p} ({s})")


@pytest.fixture
def live_hub_platform(tmp_path: Path, server: Any, tools: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Any:
    """실제 소켓에 물린 플랫폼 앱과 실제 허브를 함께 띄운다."""
    raw_secret = setup_attached_env(monkeypatch, PLATFORM)
    harness = Harness(tmp_path / "platform", server, tools)
    harness.store.set_extra({"ext:enabled": list(REPLAY_EXTENSIONS)})
    # 물린 플랫폼은 자기 설정이 아니라 허브의 상태 답을 따르므로 켜졌다는 답을 받은 상태로 둔다.
    harness.store.close()

    platform_app = web.create_app(harness.cfg, harness.timings, disk_free=harness.disk_free)
    platform = Serve(platform_app, timeout_graceful_shutdown=5)

    with pytest.MonkeyPatch.context() as mp:
        for name in ENV_TO_CLEAR:
            mp.delenv(name, raising=False)
        platform.start()
        client = platform_app.state.state_client
        client.status = state_link.HubStatus(("state",), "none", None, True, None, fm_enabled=True)
        for hook in client.status_hooks:
            hook(client.status)
        peers = {PLATFORM: Peer(PLATFORM, "http", "127.0.0.1", platform.port, link.Secret.from_text(raw_secret))}
        hub = Hub(tmp_path / "hubside", peers, max_connections=forward.MAX_CONNECTIONS).start()

    try:
        hub.login()
        hub.report(PLATFORM)
        time.sleep(1.05 - time.time() % 1)      # 관문은 뜬 초의 다음 초부터 서명된 것을 받는다
        yield hub, platform, harness
    finally:
        hub.stop()
        platform.stop()


def test_hub_forwards_real_platform_screen_tabs_and_settings(live_hub_platform: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """허브 → 열기 → 플랫폼 첫 화면 → 전환 줄 → 전체 탭 순회 → 설정 변경(CSRF) → 허브 복귀."""
    hub, _platform, _harness = live_hub_platform
    sync_playwright = _playwright(monkeypatch)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR")
            page = ctx.new_page()
            net = _NetLog(hub.url, PREFIX)
            page.on("request", net.on_request)
            page.on("response", net.on_response)
            page.on("requestfailed", net.on_request_failed)
            page.on("pageerror", net.on_page_error)
            page.on("console", net.on_console)

            # 1. 허브 로그인 → 플랫폼 켜기 → "열기" 링크 눌러 /p/chzzk/ 이동
            page.goto(hub.url + "/login")
            page.fill("#username", USER)
            page.fill("#password", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_selector(f'.hub-row[data-platform="{PLATFORM}"]')
            enable_from_settings(page, PLATFORM)
            assert page.locator(f'.hub-row[data-platform="{PLATFORM}"] [data-role="selected"]').inner_text() == "켜짐"

            # 플랫폼 화면 진입 시점부터 요청·오류를 모은다
            net.start()
            page.click(f'.hub-row[data-platform="{PLATFORM}"] a:has-text("열기")')
            page.wait_for_selector("#view-channels:not([hidden])")
            page.wait_for_selector("#platform-switcher")
            _until(page, 'document.querySelector(".topbar") !== null')
            net.wait_idle(page)

            # 2. 주소·뼈대·로그인 화면 비이탈
            assert urlparse(page.url).path == f"{PREFIX}/", page.url
            assert page.locator(".topbar").is_visible()
            assert page.locator("#view-channels").is_visible()
            assert page.locator("#channel-list").is_visible()
            assert page.locator("#username").count() == 0

            # 3. 첫 화면 요청 접두·오류 검사
            net.check_clean("첫 화면")
            paths_seen = {path for _, path, _ in net.responses}
            for hub_path in ("/api/mode", "/api/session", "/api/platforms"):
                assert hub_path in paths_seen, f"허브 요청이 보이지 않았다: {hub_path}, 본 경로={sorted(paths_seen)}"
            for plat_path in (f"{PREFIX}/api/platforms", f"{PREFIX}/api/channels", f"{PREFIX}/api/extensions"):
                assert plat_path in paths_seen, f"플랫폼 요청이 보이지 않았다: {plat_path}, 본 경로={sorted(paths_seen)}"
            assert any(path.startswith(f"{PREFIX}/static/") for path in paths_seen), f"접두 붙은 정적 자산 요청이 없다: {sorted(paths_seen)}"

            # 4. 전환 줄 확인
            switcher = page.locator("#platform-switcher")
            assert switcher.is_visible()
            assert switcher.locator('a[href="/"]').inner_text().strip() == "홈"
            assert switcher.locator('.switcher-current[aria-current="page"]').inner_text().strip() == PLATFORM

            # 5. 위쪽 탭을 화면에서 읽어 모두 한 번씩 눌러 본다
            tab_buttons = page.locator("nav.tabs button.tab[role='tab']:visible")
            views = [tab_buttons.nth(i).get_attribute("data-view") for i in range(tab_buttons.count())]
            views = [v for v in views if v]
            assert len(views) >= 2, f"탭 목록이 비정상적이다: {views}"
            for view in views:
                mark = len(net.responses)
                page.click(f'nav.tabs button.tab[data-view="{view}"]')
                _until(
                    page,
                    f'document.querySelector(\'#view-{view}\') !== null'
                    f' && !document.querySelector(\'#view-{view}\').hidden'
                    f' && document.querySelector(\'nav.tabs button.tab[data-view="{view}"]\').getAttribute("aria-selected") === "true"',
                )
                net.wait_idle(page)
                assert urlparse(page.url).path == f"{PREFIX}/", (view, page.url)
                net.check_clean(f"탭:{view}", start=mark)

            # 설정 탭을 거쳤으므로 /p/chzzk/api/settings 요청이 있어야 한다
            assert any(path == f"{PREFIX}/api/settings" for _, path, _ in net.responses), (
                f"설정 탭 이동 뒤 {PREFIX}/api/settings 요청이 보이지 않았다"
            )

            # 6. 바깥 요청 없는 설정(화면 날짜 모양)을 화면에서 바꿔 저장하고 다시 읽어 확인한다
            mark = len(net.responses)
            page.click('nav.tabs button.tab[data-view="settings"]')
            _until(page, '!document.querySelector("#view-settings").hidden')
            page.click("#stab-general")
            _until(page, '!document.querySelector("#spanel-general").hidden')
            current_fmt = page.locator('#settings-general-form select[name="display_date_format"]').input_value()
            target_fmt = "YYYY.MM.DD" if current_fmt != "YYYY.MM.DD" else "YYYY/MM/DD"
            page.select_option('#settings-general-form select[name="display_date_format"]', target_fmt)
            page.click('#settings-general-form button[type="submit"]')
            _until(
                page,
                'document.getElementById("toast").textContent.includes("저장")',
            )
            net.wait_idle(page)
            net.check_clean("설정 저장", start=mark)
            patch_hits = [
                (m, path, s)
                for m, path, s in net.responses[mark:]
                if m == "PATCH" and path == f"{PREFIX}/api/settings"
            ]
            assert patch_hits == [("PATCH", f"{PREFIX}/api/settings", 200)], f"PATCH 응답 이상: {patch_hits}"

            # 화면의 api() 도우미로 다시 읽어 저장값이 유지됐는지 확인한다
            reread = page.evaluate('api("GET", "/api/settings").then(d => d.settings.display_date_format)')
            assert reread == target_fmt, (reread, target_fmt)
            # 허브 쪽에서 직접 다시 읽어도 같다
            direct = hub.get(f"{PREFIX}/api/settings")
            assert direct.status == 200 and direct.json()["settings"]["display_date_format"] == target_fmt

            # 전환 줄의 "허브" 링크를 눌러 허브 첫 화면으로 돌아온다
            net.stop()
            page.click('#platform-switcher a[href="/"]')
            page.wait_for_selector("#hub-list .hub-row")
            assert urlparse(page.url).path == "/", page.url
            ctx.close()
        finally:
            browser.close()
