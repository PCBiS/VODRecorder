"""설정 화면에서 먼저 시작한 요청과 나중에 바꾼 입력의 처리 순서."""

from time import monotonic

import pytest

from test_r5_layout import prepare_r5
from test_settings_tabs import browser_site, open_page, until  # noqa: F401

DAYS = "#settings-form [name=merge_fragment_delete_days]"
REWIND = "#settings-form [name=rewind_seconds]"
SAVE = "#settings-form button[type=submit]"
RULES = "#window-rules .window-rule"


class HeldRequests:
    """요청을 받은 순서와 서버에 보내거나 브라우저에 돌려주는 순서를 따로 정한다."""

    def __init__(self, page, path, method="GET"):
        self.page = page
        self.path = path
        self.method = method
        self.routes = {}
        page.route(lambda url: url.split("?")[0].endswith(path), self.hold)
        self.key = f"{method} {path}"
        page.evaluate("""key => {
          if (!window.settingsTestRequests) {
            window.settingsTestRequests = {};
            const original = rawApi;
            const fetchOriginal = window.fetch;
            let requestIndex;
            window.fetch = (url, options) => {
              if (requestIndex !== undefined) {
                options = { ...options, headers: { ...options.headers, "X-Settings-Test-Request": requestIndex } };
              }
              return fetchOriginal(url, options);
            };
            rawApi = async (method, url, ...args) => {
              const calls = window.settingsTestRequests[method + " " + new URL(url, location.href).pathname];
              const index = calls?.push(false) - 1;
              let pending;
              requestIndex = calls ? index : undefined;
              try { pending = original(method, url, ...args); }
              finally { requestIndex = undefined; }
              try { return await pending; }
              finally { if (calls) setTimeout(() => { calls[index] = true; }, 0); }
            };
          }
          window.settingsTestRequests[key] = [];
        }""", self.key)

    def hold(self, route):
        index = route.request.headers.get("x-settings-test-request")
        if route.request.method == self.method and index is not None:
            self.routes[int(index)] = route
        else:
            route.fallback()

    def wait(self, index):
        until(self.page, f"window.settingsTestRequests[{self.key!r}].length > {index}", timeout=4)
        deadline = monotonic() + 4
        while index not in self.routes and monotonic() < deadline:
            self.page.evaluate("0")
        assert index in self.routes, self.key
        return self.routes[index]

    def reply(self, index, data=None, *, response=None, status=200, finished=True):
        route = self.wait(index)
        if response is None and data is None:
            response = route.fetch()
        if data is None:
            route.fulfill(response=response)
        else:
            route.fulfill(json=data, status=status)
        if finished:
            until(self.page, f"window.settingsTestRequests[{self.key!r}][{index}]", timeout=4)

    def count(self):
        return self.page.evaluate("key => window.settingsTestRequests[key].length", self.key)


def start(page, expression):
    page.evaluate(f"() => {{ {expression}; }}")


def settled(page, name):
    page.evaluate("""name => {
      const done = name + "Settled";
      window[done] = false;
      window[name].then(() => { window[done] = true; }, error => { window[done] = String(error); });
    }""", name)
    until(page, f"window.{name}Settled !== false", timeout=4)
    assert page.evaluate(f"window.{name}Settled") is True


def open_settings(site, part="record/merge"):
    page = open_page(site)
    page.set_default_timeout(4000)
    page.goto(site["url"] + "/#settings/" + part)
    return page


def base_settings(page):
    return page.evaluate("""async () => {
      const data = await fetch('/api/settings?fixture=1');
      return data.json();
    }""")  # Called before intercepting the settings URL.


def changed(data, **fields):
    return {**data, "settings": {**data["settings"], **fields}}


@pytest.mark.parametrize("area", ["settings", "keys", "platforms", "extensions"])
def test_reads_apply_in_success_order(browser_site, area):
    page = open_settings(browser_site, "general/common")
    until(page, "settingsLoaded !== null && extensionsInfo !== null && apiKeysEnabled !== null")
    if area == "settings":
        path, refresh = "/api/settings", "loadSettings()"
        data = base_settings(page)
        old, new = changed(data, rewind_seconds=201), changed(data, rewind_seconds=202)
        check = "document.querySelector('[name=rewind_seconds]').value"
        expected = "202"
    elif area == "keys":
        path, refresh = "/api/keys", "loadApiKeys()"
        old, new = {"enabled": False}, {"enabled": True, "keys": [], "max": 5}
        check, expected = "document.getElementById('apikeys-group').hidden", False
    elif area == "platforms":
        path, refresh = "/api/platforms", "refreshPlatformsAndTools()"
        platform = page.evaluate("usablePlatforms()[0]")
        old, new = ({"platforms": [{**platform, "name": name}]} for name in ("먼저", "나중"))
        check, expected = "document.querySelector('[data-dynamic-plat]').textContent", "나중"
    else:
        path, refresh = "/api/extensions", "refreshPlatformsAndTools()"
        data = page.evaluate("extensionsInfo")
        old, new = ({**data, "restart_needed": value} for value in (False, True))
        check, expected = "extensionsInfo.restart_needed", True
    held = HeldRequests(page, path)
    start(page, "window.read = " + refresh)
    held.wait(0)
    start(page, "window.olderRead = window.read")
    start(page, "window.read = " + refresh)
    held.reply(1, new)
    until(page, f"{check} === {str(expected).lower() if isinstance(expected, bool) else repr(expected)}", timeout=4)
    held.reply(0, old)
    settled(page, "olderRead")
    settled(page, "read")
    assert page.evaluate(check) == expected


def test_earlier_settings_read_can_succeed_after_later_error(browser_site):
    page = open_settings(browser_site)
    until(page, "settingsLoaded !== null")
    data = base_settings(page)
    get = HeldRequests(page, "/api/settings")
    start(page, "loadSettings()")
    get.wait(0)
    start(page, "loadSettings()")
    get.reply(1, {"detail": "읽지 못했습니다"}, status=500)
    get.reply(0, changed(data, rewind_seconds=202))
    assert page.input_value(REWIND) == "202"


def test_earlier_platform_read_can_succeed_after_later_error(browser_site):
    page = open_settings(browser_site, "general/common")
    until(page, "settingsLoaded !== null && extensionsInfo !== null && apiKeysEnabled !== null")
    platform = page.evaluate("usablePlatforms()[0]")
    path = "/api/platforms"
    get = HeldRequests(page, path)
    start(page, "window.platformEarlier = refreshPlatformsAndTools()")
    get.wait(0)
    start(page, "window.platformLater = refreshPlatformsAndTools()")
    get.reply(1, {"detail": "플랫폼을 읽지 못했습니다"}, status=500)
    settled(page, "platformLater")
    get.reply(0, {"platforms": [{**platform, "name": "읽은 플랫폼"}]})
    settled(page, "platformEarlier")
    assert page.locator("[data-dynamic-plat]").inner_text() == "읽은 플랫폼"


@pytest.mark.parametrize("saved", [True, False])
def test_settings_read_started_before_save(browser_site, saved):
    page = open_settings(browser_site)
    until(page, "settingsLoaded !== null")
    data = base_settings(page)
    get = HeldRequests(page, "/api/settings")
    patch = HeldRequests(page, "/api/settings", "PATCH")
    start(page, "loadSettings()")
    get.wait(0)
    page.fill(DAYS, "40")
    page.click(SAVE)
    if saved:
        patch.reply(0)
    else:
        patch.reply(0, {"detail": "저장하지 못했습니다"}, status=500)
    get.reply(0, changed(data, rewind_seconds=202))
    assert page.input_value(REWIND) == (str(data["settings"]["rewind_seconds"]) if saved else "202")
    assert page.input_value(DAYS) == "40"
    if not saved:
        page.click(SAVE)
        patch.reply(1)


def test_save_keeps_new_edits_and_rejects_overlap(browser_site):
    page = open_settings(browser_site)
    until(page, "settingsLoaded !== null")
    data = base_settings(page)
    patch = HeldRequests(page, "/api/settings", "PATCH")
    page.fill(DAYS, "40")
    page.click(SAVE)
    assert patch.wait(0).request.post_data_json == {"merge_fragment_delete_days": 40}
    page.fill(DAYS, "41")
    page.click(SAVE)
    try:
        page.get_by_text("앞의 저장이 끝난 뒤 다시 저장하십시오").wait_for()
        assert patch.count() == 1
    finally:
        patch.reply(0, changed(data, merge_fragment_delete_days=40))
    assert page.input_value(DAYS) == "41"
    page.click(SAVE)
    assert patch.wait(1).request.post_data_json == {"merge_fragment_delete_days": 41}
    patch.reply(1, changed(data, merge_fragment_delete_days=42))
    assert page.input_value(DAYS) == "42"


def test_save_collects_again_after_confirmation(browser_site):
    page = open_settings(browser_site)
    until(page, "settingsLoaded !== null")
    patch = HeldRequests(page, "/api/settings", "PATCH")
    page.fill(DAYS, "4000")
    page.click(SAVE)
    confirm = page.locator("#settings-form .inline-confirm")
    assert "4000일" in confirm.inner_text()
    page.fill(DAYS, "5000")
    fragment_delete = "#settings-form [name=merge_fragment_auto_delete]"
    later_checkbox = not page.is_checked(fragment_delete)
    page.set_checked(fragment_delete, later_checkbox)
    confirm.get_by_text("이대로 저장").click()
    assert "5000일" in confirm.inner_text()
    assert patch.count() == 0
    confirm.get_by_text("이대로 저장").click()
    assert patch.wait(0).request.post_data_json == {
        "merge_fragment_delete_days": 5000, "merge_fragment_auto_delete": later_checkbox,
    }
    patch.reply(0)


@pytest.mark.parametrize("read_ok", [True, False])
def test_save_before_first_settings_response(browser_site, read_ok):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    get = HeldRequests(page, "/api/settings")
    patch = HeldRequests(page, "/api/settings", "PATCH")
    page.goto(browser_site["url"] + "/#settings/record/merge")
    get.wait(0)
    page.fill(DAYS, "0")
    page.click(SAVE)
    page.click(SAVE)
    page.get_by_text("앞의 저장이 끝난 뒤 다시 저장하십시오").wait_for()
    assert get.count() == 1
    assert patch.count() == 0
    if not read_ok:
        get.reply(0, {"detail": "읽지 못했습니다"}, status=500)
        assert patch.count() == 0
        assert page.input_value(DAYS) == "0"
        page.click(SAVE)
        get.reply(1)
    else:
        get.reply(0)
    assert patch.wait(0).request.post_data_json == {"merge_fragment_delete_days": 0}
    patch.reply(0)
    assert page.input_value(DAYS) == "0"
    assert not page.errors


@pytest.mark.parametrize("part,field,target", [
    ("record/merge", DAYS, "#stab-notify"),
    ("general", "#settings-general-form [name=fm_zip_max_gib]", "#gstab-platform"),
])
def test_discard_edit_before_first_response(browser_site, part, field, target):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    get = HeldRequests(page, "/api/settings")
    page.goto(browser_site["url"] + "/#settings/" + part)
    get.wait(0)
    default = page.input_value(field)
    page.fill(field, "777")
    page.click(target)
    page.get_by_text("버리고 옮기기").click()
    assert page.input_value(field) == default
    get.reply(0)
    assert page.input_value(field) != "777"
    assert not page.errors


def rule(start, **extra):
    return {"days": list(range(7)), "start": start, "end": "19:00", "end_action": "pause", **extra}


def rule_starts(page):
    return page.locator(f"{RULES} [data-field=start]").evaluate_all("nodes => nodes.map(n => n.value)")


@pytest.mark.parametrize("response", ["read", "save"])
def test_window_rows_survive_settings_response(browser_site, response):
    page = open_settings(browser_site, "replay")
    until(page, "settingsLoaded !== null")
    data = base_settings(page)
    get = HeldRequests(page, "/api/settings")
    patch = HeldRequests(page, "/api/settings", "PATCH")
    start(page, "loadSettings()")
    get.reply(0, changed(data, replay_window_rules=[rule("07:00", target=""), rule("08:00")]))
    assert rule_starts(page) == ["07:00", "08:00"]
    # Empty target is the same as omitting target. A refresh must still adopt new rows.
    start(page, "loadSettings()")
    get.reply(1, changed(data, replay_window_rules=[rule("06:00"), rule("08:00")]))
    assert rule_starts(page) == ["06:00", "08:00"]
    if response == "save":
        page.locator(RULES).first.locator("[data-field=start]").fill("07:00")
        page.click("#settings-replay-form button[type=submit]")
        assert patch.wait(0).request.post_data_json == {"replay_window_rules": [rule("07:00"), rule("08:00")]}
    else:
        start(page, "loadSettings()")
        get.wait(2)
    page.locator(RULES).first.get_by_role("button", name="이 규칙 삭제").click()
    page.locator(RULES).last.get_by_role("button", name="규칙 더하기").click()
    page.locator(RULES).last.locator("[data-field=start]").fill("10:00")
    target = page.locator(RULES).last.locator("[data-field=target]")
    target.evaluate("""select => {
      select.append(new Option("다른 채널", "chzzk:" + "a".repeat(32)));
      select.value = select.options[select.options.length - 1].value;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }""")
    stale = changed(data, replay_window_rules=[rule("07:00"), rule("08:00")])
    if response == "save":
        patch.reply(0, stale)
    else:
        get.reply(2, stale)
    assert rule_starts(page) == ["08:00", "10:00"]
    assert page.locator("#window-end-default").is_hidden()
    assert "채널을 지정한 규칙" in page.inner_text("#window-now")
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert rule_starts(page) == ["07:00", "08:00"]


def test_discard_window_rows_before_first_response(browser_site):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    get = HeldRequests(page, "/api/settings")
    page.goto(browser_site["url"] + "/#settings/replay")
    get.wait(0)
    page.locator("#window-add").click()
    assert len(rule_starts(page)) == 1
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert rule_starts(page) == []
    get.reply(0)
    assert rule_starts(page) == []


@pytest.mark.parametrize("browser_site", [prepare_r5], indirect=True)
def test_platform_buttons_keep_focus_and_follow_membership(browser_site):
    page = open_settings(browser_site, "general")
    until(page, "apiKeysEnabled !== null")  # 화면이 스스로 하는 첫 조회가 붙잡은 요청 사이에 끼지 않게 끝나기를 기다린다
    until(page, "document.querySelectorAll('[data-dynamic-plat]').length >= 3")
    data = page.evaluate("usablePlatforms()")
    first, middle, last = data[:3]
    id_first = "#gstab-" + first["id"]
    page.focus(id_first)
    start(page, f"window.originalTab = document.querySelector({id_first!r})")
    get = HeldRequests(page, "/api/platforms")
    start(page, "window.refresh = refreshPlatformsAndTools()")
    get.reply(0, {"platforms": [{**first, "name": "새 이름"}, middle, last]})
    settled(page, "refresh")
    assert page.evaluate("document.activeElement === window.originalTab")
    assert page.locator(id_first).inner_text() == "새 이름"
    start(page, "window.refresh = refreshPlatformsAndTools()")
    get.reply(1, {"platforms": [first, last]})
    settled(page, "refresh")
    assert page.locator("#gstab-" + middle["id"]).count() == 0
    start(page, "window.refresh = refreshPlatformsAndTools()")
    get.reply(2, {"platforms": [first, middle, last]})
    settled(page, "refresh")
    assert page.locator("[data-dynamic-plat]").evaluate_all(
        "tabs => tabs.map(t => t.dataset.gstab)") == [p["id"] for p in (first, middle, last)]
    assert page.evaluate("document.activeElement === window.originalTab")


def test_window_status_read_order(browser_site):
    page = open_settings(browser_site, "replay")
    start(page, "stopRefresh()")
    # Both startup status reads start before the settings load's keys reply.
    until(page, "settingsLoaded !== null && apiKeysEnabled !== null")
    get = HeldRequests(page, "/api/replay/status")
    page.check("[name=replay_window_enabled]")
    page.locator("#window-add").click()
    start(page, "window.windowOlder = refreshWindowNow()")
    get.wait(0)
    start(page, "window.windowNewer = refreshWindowNow()")
    get.reply(1, {"admission": {"window_enabled": True, "reasons": []}})
    settled(page, "windowNewer")
    assert "시간대 안" in page.inner_text("#window-now")
    get.reply(0, {"admission": {"window_enabled": True, "reasons": ["window"]}})
    settled(page, "windowOlder")
    assert "시간대 안" in page.inner_text("#window-now")


def test_extension_read_started_before_save(browser_site):
    page = open_settings(browser_site, "general/common")
    until(page, "extensionsInfo !== null && document.querySelector('#common-card-host form') !== null")
    data = page.evaluate("extensionsInfo")
    get = HeldRequests(page, "/api/extensions")
    patch = HeldRequests(page, "/api/extensions", "PATCH")
    start(page, "window.staleExtensions = refreshPlatformsAndTools()")
    get.wait(0)
    start(page, "document.querySelector('#common-card-host form').requestSubmit()")
    page.locator(".inline-confirm").get_by_role("button", name="저장", exact=True).click()
    patch.reply(0, {**data, "restart_needed": True})
    get.reply(0, {**data, "restart_needed": False})
    settled(page, "staleExtensions")
    assert page.evaluate("extensionsInfo.restart_needed") is True


def test_private_form_dirty_before_first_response(browser_site):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    get = HeldRequests(page, "/api/settings")
    page.goto(browser_site["url"] + "/#settings/account/password")
    get.wait(0)
    revoke = page.locator("#password-form [name=revoke_keys]")
    revoke.uncheck()
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert revoke.is_checked()
    get.reply(0)
    assert revoke.is_checked()


@pytest.mark.parametrize("failed", ["tools", "platforms"])
def test_platform_and_tool_refresh_survives_partial_failure(browser_site, failed):
    page = open_settings(browser_site, "general")
    until(page, "apiKeysEnabled !== null")
    platform = page.evaluate("usablePlatforms()[0]")
    tool = {"name": "시험 도구", "platform": platform["id"], "source": "시험", "version": "기존 판"}
    platforms_get = HeldRequests(page, "/api/platforms")
    tools_get = HeldRequests(page, "/api/tools")
    start(page, "window.initialRefresh = refreshPlatformsAndTools()")
    platforms_get.reply(0, {"platforms": [platform]})
    tools_get.reply(0, {"tools": [tool]})
    settled(page, "initialRefresh")
    page.locator("#gstab-" + platform["id"]).click()
    panel = page.locator('#gspanel-' + platform["id"])
    assert "기존 판" in panel.locator('[data-tool="시험 도구"]').inner_text()

    start(page, "window.partialRefresh = refreshPlatformsAndTools()")
    if failed == "tools":
        updated = {**platform, "gate": {**platform["gate"], "scan": 66}}
        platforms_get.reply(1, {"platforms": [updated]})
        tools_get.reply(1, {"detail": "도구를 읽지 못했습니다"}, status=500)
    else:
        platforms_get.reply(1, {"detail": "플랫폼을 읽지 못했습니다"}, status=500)
        tools_get.reply(1, {"tools": [{**tool, "version": "새 판"}]})
    settled(page, "partialRefresh")
    if failed == "tools":
        assert "기존 판" in panel.locator('[data-tool="시험 도구"]').inner_text()
        assert panel.locator('[data-gate] input').first.input_value() == "66"
    else:
        assert len(page.locator("[data-dynamic-plat]").all()) == 1
        assert "새 판" in panel.locator('[data-tool="시험 도구"]').inner_text()


@pytest.mark.parametrize("refresh", ["read", "other-save"])
def test_reverted_field_adopts_new_server_settings(browser_site, refresh):
    page = open_settings(browser_site)
    until(page, "apiKeysEnabled !== null")
    data = base_settings(page)
    before = page.input_value(DAYS)
    page.fill(DAYS, "41")
    page.fill(DAYS, before)
    server = changed(data, merge_fragment_delete_days=65)
    if refresh == "read":
        get = HeldRequests(page, "/api/settings")
        start(page, "window.newSettings = loadSettings()")
        get.reply(0, server)
        settled(page, "newSettings")
    else:
        page.click("#stab-notify")
        page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "234")
        patch = HeldRequests(page, "/api/settings", "PATCH")
        page.locator("#settings-notify-form button[type=submit]").click()
        assert patch.wait(0).request.post_data_json == {"notify_dedupe_seconds": 234}
        patch.reply(0, changed(server, notify_dedupe_seconds=234))
    assert page.input_value(DAYS) == "65"
    if refresh == "other-save":
        page.click("#stab-record")
    page.click(SAVE)
    page.get_by_text("바뀐 값이 없습니다").wait_for()


def test_reverted_input_before_first_response_does_not_block_leaving(browser_site):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    get = HeldRequests(page, "/api/settings")
    page.goto(browser_site["url"] + "/#settings/record/merge")
    get.wait(0)
    before = page.input_value(DAYS)
    page.fill(DAYS, "41")
    page.fill(DAYS, before)
    page.click("#stab-notify")
    assert page.locator("#spanel-notify").is_visible()
    get.reply(0)


@pytest.mark.parametrize("revert", [True, False])
def test_alert_event_edit_uses_newly_built_checkbox_baseline(browser_site, revert):
    page = open_settings(browser_site, "notify")
    until(page, "apiKeysEnabled !== null")
    data = base_settings(page)
    event = data["events"][0]["key"]
    box = page.locator(f'#event-list input[name="{event}"]')
    original = box.is_checked()
    get = HeldRequests(page, "/api/settings")
    start(page, "window.eventRefresh = loadSettings()")
    get.wait(0)
    box.set_checked(not original)
    if revert:
        box.set_checked(original)
    get.reply(0, changed(data, **{event: not original if revert else original}))
    settled(page, "eventRefresh")
    assert box.is_checked() != original


@pytest.mark.parametrize("revert", [True, False])
def test_window_action_radio_uses_group_value_for_edits(browser_site, revert):
    page = open_settings(browser_site, "replay")
    until(page, "apiKeysEnabled !== null")
    data = base_settings(page)
    original = data["settings"]["replay_window_end_action"]
    other = "finish" if original == "pause" else "pause"
    radio = '[name="replay_window_end_action"]'
    get = HeldRequests(page, "/api/settings")
    start(page, "window.radioRefresh = loadSettings()")
    get.wait(0)
    page.check(f'{radio}[value="{other}"]')
    if revert:
        page.check(f'{radio}[value="{original}"]')
    get.reply(0, changed(data, replay_window_end_action=other if revert else original))
    settled(page, "radioRefresh")
    assert page.locator(f'{radio}:checked').input_value() == other


def test_platform_and_tool_refresh_order_is_independent(browser_site):
    page = open_settings(browser_site, "general")
    until(page, "apiKeysEnabled !== null")
    platform = page.evaluate("usablePlatforms()[0]")
    platforms_get = HeldRequests(page, "/api/platforms")
    tools_get = HeldRequests(page, "/api/tools")
    start(page, "window.earlierPartial = refreshPlatformsAndTools()")
    platforms_get.wait(0)
    tools_get.wait(0)
    start(page, "window.laterPartial = refreshPlatformsAndTools()")
    platforms_get.reply(1, {"detail": "플랫폼을 읽지 못했습니다"}, status=500)
    tools_get.reply(1, {"tools": [{"name": "나중 도구", "platform": platform["id"]}]})
    settled(page, "laterPartial")
    platforms_get.reply(0, {"platforms": [{**platform, "name": "읽은 플랫폼"}]})
    tools_get.reply(0, {"tools": [{"name": "먼저 도구", "platform": platform["id"]}]})
    settled(page, "earlierPartial")
    assert page.locator("[data-dynamic-plat]").inner_text() == "읽은 플랫폼"
    assert page.evaluate("toolsLoaded.map(tool => tool.name)") == ["나중 도구"]


def test_other_tab_save_rebases_unedited_fields_alongside_actual_edits(browser_site):
    page = open_settings(browser_site, "notify")
    until(page, "apiKeysEnabled !== null")
    data = base_settings(page)
    patch = HeldRequests(page, "/api/settings", "PATCH")
    page.fill("#settings-notify-form [name=notify_dedupe_seconds]", "234")
    page.locator("#settings-notify-form button[type=submit]").click()
    patch.wait(0)
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    page.click("#rstab-merge")
    fragment_delete = "#settings-form [name=merge_fragment_auto_delete]"
    original = page.is_checked(fragment_delete)
    page.set_checked(fragment_delete, not original)
    page.set_checked(fragment_delete, original)
    page.fill(DAYS, "41")
    patch.reply(0, changed(data, notify_dedupe_seconds=234, merge_fragment_auto_delete=not original))
    assert page.input_value(DAYS) == "41"
    assert page.is_checked(fragment_delete) != original
    page.click(SAVE)
    assert patch.wait(1).request.post_data_json == {"merge_fragment_delete_days": 41}
    patch.reply(1, changed(data, merge_fragment_auto_delete=not original, merge_fragment_delete_days=41))


def test_gate_save_discards_platform_read_started_before(browser_site):
    """감시 주기를 저장한 뒤의 다시 읽기가 실패해도, 저장 전에 떠난 읽기가 옛 값을 되살리지 않는다."""
    page = open_settings(browser_site, "general")
    until(page, "apiKeysEnabled !== null")
    platform = page.evaluate("usablePlatforms().find(p => p.gate)")
    gate = platform["gate"]
    page.locator("#gstab-" + platform["id"]).click()
    scan = page.locator(f'#gspanel-{platform["id"]} [data-gate] input').first
    platforms_get = HeldRequests(page, "/api/platforms")
    put = HeldRequests(page, f'/api/platforms/{platform["id"]}/gate', "PUT")
    start(page, "window.gateStale = refreshPlatformsAndTools()")
    platforms_get.wait(0)
    scan.fill("77")
    page.locator(f'#gspanel-{platform["id"]} [data-gate] button').click()
    put.reply(0, {**gate, "scan": 77})
    platforms_get.reply(1, {"detail": "읽지 못했습니다"}, status=500)
    platforms_get.reply(0, {"platforms": [platform]})
    settled(page, "gateStale")
    assert page.evaluate("id => platforms.find(p => p.id === id).gate.scan", platform["id"]) == 77
