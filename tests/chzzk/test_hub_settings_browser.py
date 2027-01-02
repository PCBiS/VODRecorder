"""전역설정 화면과 허브에 물린 플랫폼의 설정 화면을 브라우저로 본다."""

from __future__ import annotations

import json
from typing import Any

import pytest

from test_hub_forward import PASSWORD, USER
from test_hub_forward_browser import PLATFORM, PREFIX, live_hub_platform  # noqa: F401  (fixture)
from test_hub_screens import _playwright, _until, enable_from_settings

SIZES = [(945, 940), (750, 750), (390, 844)]
HUB_TABS = ["platforms", "notify", "files", "general", "account", "about"]


@pytest.fixture
def screen(live_hub_platform: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    hub, platform, _harness = live_hub_platform
    with _playwright(monkeypatch)() as p, p.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 945, "height": 940}, locale="ko-KR")
        page.errors, page.paths = [], []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.on("request", lambda r: page.paths.append((r.method, r.url.removeprefix(hub.url))))
        page.goto(hub.url + "/login")
        page.fill("#username", USER)
        page.fill("#password", PASSWORD)
        page.click("button[type=submit]")
        page.wait_for_selector("#hub-list .hub-row")
        yield hub, platform, page
        assert page.errors == []


def fits(page: Any, where: str) -> None:
    for width, height in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        wide, high = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
        assert wide <= width, (where, width, wide)
        if width > 390 and (where, width) != ("notify", 750):    # 알림 탭은 역할 없는 화면에서도 작은 창에서 세로로 넘친다
            assert high <= height, (where, height, high)
    page.set_viewport_size({"width": 945, "height": 940})


def save(page: Any, form: str) -> dict[str, Any]:
    with page.expect_response(lambda r: r.request.method == "PATCH") as done:
        page.click(f"#{form} button[type=submit]")
    assert done.value.ok, done.value.text()
    _until(page, "!SETTINGS_PARTS.some(partDirty)")
    return json.loads(done.value.request.post_data)


def test_hub_settings_tabs_save_their_own_values(screen: Any) -> None:
    hub, _platform, page = screen
    page.click('.tab[data-view="settings"]')
    _until(page, "settingsLoaded !== null")
    assert page.evaluate("SETTINGS_PARTS") == HUB_TABS
    for name in HUB_TABS:
        page.click(f"#stab-{name}")
        assert page.is_visible(f"#spanel-{name}") and page.evaluate("location.hash") == f"#settings/{name}"
        assert not page.evaluate(f"partDirty('{name}')")
        if name == "about":
            page.wait_for_selector("#about-list .about-group")
        fits(page, name)

    page.click("#stab-files")
    page.check("#settings-files-form [name=fm_trash]")
    page.fill("#settings-files-form [name=fm_zip_max_gib]", "42")
    assert save(page, "settings-files-form") == {"fm_trash": True, "fm_zip_max_gib": 42}
    page.click("#stab-general")
    page.select_option("#settings-general-form [name=display_date_format]", "M월 D일")
    assert "월" in page.text_content("#display-example")
    assert save(page, "settings-general-form") == {"display_date_format": "M월 D일"}
    page.click("#stab-account")
    page.fill("#settings-account-form [name=session_minutes]", "45")
    assert save(page, "settings-account-form") == {"session_minutes": 45}
    page.click("#stab-notify")
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "90")
    assert save(page, "settings-notify-form") == {"notify_dedupe_seconds": 90}
    stored = hub.store.settings()
    assert (stored["fm_zip_max_gib"], stored["session_minutes"], stored["notify_dedupe_seconds"]) == (42, 45, 90)
    assert stored["display_date_format"] == "M월 D일"
    assert not any(path.startswith("/p/") for _method, path in page.paths)
    # 저장하지 않은 변경은 허브의 다른 탭으로 갈 때도 묻는다
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "91")
    page.click('.tab[data-view="platforms"]')
    page.wait_for_selector(".inline-confirm")
    page.click('.inline-confirm button:has-text("버리고 옮기기")')
    page.wait_for_selector("#view-platforms:not([hidden])")


def test_hub_offers_chat_reading_only_while_a_platform_can(screen: Any) -> None:
    hub, _platform, page = screen
    page.goto(hub.url + "/#settings/account/keys")
    page.wait_for_selector("#apikeys-form")
    offer = {"value": []}

    def keys(route: Any) -> None:
        reply = route.fetch()
        route.fulfill(response=reply, json={**reply.json(), "extras": offer["value"]})

    page.route("**/api/keys", keys)
    page.evaluate("loadApiKeys()")
    assert page.locator("#chat-key").count() == 0
    offer["value"] = ["chat_read"]
    page.evaluate("loadApiKeys()")
    page.check("#chat-key")
    fits(page, "keys")
    page.select_option("#apikeys-form [name=scope]", "archive")      # 칸이 나중에 생겨도 아카이브 키에는 줄 수 없다
    assert page.is_disabled("#chat-key") and not page.is_checked("#chat-key")
    page.select_option("#apikeys-form [name=scope]", "view")
    assert page.is_enabled("#chat-key")
    page.evaluate("loadApiKeys()")
    assert page.locator("#chat-key").count() == 1
    assert page.locator("#chat-export-key").count() == 0             # 옛 플랫폼은 내보내기 권한을 알리지 않는다
    offer["value"] = ["chat_export", "chat_read"]
    page.evaluate("loadApiKeys()")
    page.check("#chat-export-key")
    fits(page, "keys")
    page.select_option("#apikeys-form [name=scope]", "archive")
    assert page.is_disabled("#chat-export-key") and not page.is_checked("#chat-export-key")
    page.select_option("#apikeys-form [name=scope]", "view")
    assert page.is_enabled("#chat-export-key")
    offer["value"] = []
    page.evaluate("loadApiKeys()")
    _until(page, "document.getElementById('chat-key') === null")
    page.evaluate("loadApiKeys()")
    assert page.locator("#chat-key").count() == 0 and page.locator("#chat-export-key").count() == 0


def test_attached_screen_leaves_hub_settings_to_the_hub(screen: Any) -> None:
    hub, _platform, page = screen
    enable_from_settings(page, PLATFORM)
    page.click(f'.hub-row[data-platform="{PLATFORM}"] a:has-text("열기")')
    page.wait_for_selector("#view-channels:not([hidden])")
    assert page.locator('.tab[data-view="files"], #view-files, script[src*="settings-hub"], script[src*="views/files"]').count() == 0
    tab, link = page.locator('.tab[data-view="settings"]'), page.locator(".tab-link")
    look = "(n) => { const s = getComputedStyle(n); return [s.fontSize, s.color, s.padding, s.borderRadius, n.offsetHeight, n.offsetTop]; }"
    assert link.get_attribute("href") == "/#files" and link.evaluate(look) == tab.evaluate(look)

    page.click('.tab[data-view="settings"]')
    _until(page, "settingsLoaded !== null")
    parts = page.evaluate("SETTINGS_PARTS")
    assert not {"notify", "account"} & set(parts) and {"record", "general", "about"} <= set(parts)
    assert page.evaluate("generalParts()") == ["main", "common", PLATFORM]
    for name in parts:
        page.click(f"#stab-{name}")
        assert page.is_visible(f"#spanel-{name}")
    page.click("#stab-general")
    fits(page, "attached general")
    # 꺼진 화면 자리(플랫폼 켜고 끄기)를 가리키는 옛 주소는 첫 자리로 간다
    page.evaluate("location.hash = '#settings/general/platform'")
    _until(page, "location.hash === '#settings/general'")
    page.select_option("#settings-general-form [name=display_date_format]", "MM/DD")
    assert save(page, "settings-general-form") == {"display_date_format": "MM/DD"}
    assert ("PATCH", f"{PREFIX}/api/settings") in page.paths
    assert hub.store.settings()["display_date_format"] == "YYYY-MM-DD"
    assert page.locator(".hub-links span").inner_text() == "전역설정"
    page.click('.hub-links a:has-text("계정·보안")')
    page.wait_for_selector("#settings-account-form")
    assert page.url == hub.url + "/#settings/account"


def test_attached_channels_tell_what_lies_outside_the_platform_folder(screen: Any) -> None:
    hub, _platform, page = screen
    hub.store.choose(PLATFORM, True)

    def outside(route: Any) -> None:
        reply = route.fetch()
        route.fulfill(response=reply, json={**reply.json(), "outside": {"channels": 2, "sessions": 1}})

    page.route(f"**{PREFIX}/api/channels", outside)
    page.goto(f"{hub.url}{PREFIX}/")
    page.wait_for_selector("#gate-note:not([hidden])")
    note = page.text_content("#gate-note")
    assert "녹화하지 않는 채널 2개" in note and "닫지 못한 녹화 기록 1개" in note
    page.unroute(f"**{PREFIX}/api/channels")
    page.evaluate("fetchChannels()")
    _until(page, "document.getElementById('gate-note').hidden")


def test_fragment_cleanup_moves_to_attached_history(screen: Any) -> None:
    hub, _platform, page = screen
    hub.store.choose(PLATFORM, True)
    rows = [
        {"id": 42, "key": "known", "bundle": "합친 묶음", "channel_name": "채널", "recorded": True, "output_exists": True,
         "verified": True, "fragment_count": 2, "bytes": 1024, "locked": False},
        {"key": "loose", "bundle": "기록 없는 묶음", "channel_name": "채널", "recorded": False, "output_exists": False,
         "fragment_count": 3, "bytes": 2048, "locked": False},
        *[
            {"key": f"locked-{i}", "bundle": f"잠긴 묶음 {i}", "channel_name": "채널", "recorded": False,
             "fragment_count": 1, "bytes": 1024, "locked": True}
            for i in range(24)
        ],
    ]
    fragment_url = f"{PREFIX}/api/merges/fragments"
    requests = []

    def fragments(route: Any) -> None:
        scope = route.request.url.split("scope=")[1]
        items = [r for r in rows if scope == "all" or r["recorded"]]
        route.fulfill(json={"scope": scope, "bundles": items, "total_bytes": sum(r["bytes"] for r in items)})

    def remove(route: Any) -> None:
        requests.append(route.request.post_data_json)
        rows[:] = [r for r in rows if r["locked"]]
        route.fulfill(json={"deleted": 2, "freed_bytes": 3072})

    page.route(f"**{fragment_url}?*", fragments)
    page.route(f"**{fragment_url}/delete", remove)
    page.goto(f"{hub.url}{PREFIX}/")
    page.wait_for_selector("#view-channels:not([hidden])")
    assert not any(path.startswith(fragment_url) for _method, path in page.paths)
    page.locator('.tab[data-view="history"]').click()
    panel = page.locator("#view-history #merge-fragments-panel")
    panel.get_by_text("합친 묶음", exact=True).wait_for(timeout=8000)
    assert page.locator('script[src*="views/files.js"]').count() == 0
    page.select_option("#frag-scope", "all")
    panel.get_by_text("잠긴 묶음 23", exact=True).wait_for()
    fits(page, "fragments")
    assert panel.get_by_role("checkbox", name="잠긴 묶음 23 선택").is_disabled()
    for name in ("합친 묶음 선택", "기록 없는 묶음 선택"):
        panel.get_by_role("checkbox", name=name, exact=True).check()
    page.click("#frag-delete-sel")
    confirm = panel.locator(".inline-confirm")
    confirm.get_by_text("고른 조각 묶음 2개", exact=False).wait_for()
    assert requests == []
    confirm.get_by_role("button", name="삭제", exact=True).click()
    panel.get_by_text("합친 묶음", exact=True).wait_for(state="detached")
    assert requests == [{"scope": "all", "ids": [42], "keys": ["loose"]}]
