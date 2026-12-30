"""채팅·시청의 설정 응답과 저장하지 않은 입력."""

import pytest

from ssalmuk_fixtures import fresh_watch_probe  # noqa: F401
from test_chat_ui import chat_dirs, enable as enable_chat  # noqa: F401
from test_settings_order import HeldRequests, settled, start
from test_settings_tabs import browser_site, open_page, until  # noqa: F401
from test_ssalmuk_ext_ui_browser import CH, CH2, enable as enable_watch, worker  # noqa: F401


def enter(site, part):
    page = open_page(site)
    page.set_default_timeout(4000)
    page.goto(site["url"] + "/#settings/" + part)
    until(page, "apiKeysEnabled !== null")
    return page


def watch_data(page):
    return page.evaluate("""async (ids) => {
      const data = await (await fetch('/api/watch/config')).json();
      data.group = ids.map(id => ({ id, name: id.slice(0, 4), auto_record: true }));
      data.queue.volume = 0.2;
      return data;
    }""", [CH, CH2])


def chat_data(page):
    return page.evaluate("""async () => (await fetch('/api/chat/state')).json()""")


@pytest.mark.parametrize("browser_site", [enable_watch], indirect=True)
def test_watch_reload_and_common_settings_keep_local_values(worker, browser_site):
    page = enter(browser_site, "watch/channels")
    until(page, "document.querySelector('#watch-set-pin').options.length > 0")
    data = watch_data(page)
    config = HeldRequests(page, "/api/watch/config")
    start(page, "window.watchFirst = SETTINGS_SPECS.watch.load()")
    config.reply(0, data)
    settled(page, "watchFirst")
    page.select_option("#watch-set-pin", CH)
    exclude = page.locator(f'#watch-set-channels input[aria-label="{CH2[:4]} 통나무 모으기"]')
    exclude.uncheck()
    start(page, "window.watchEarlier = SETTINGS_SPECS.watch.load()")
    config.wait(1)
    start(page, "window.watchLater = SETTINGS_SPECS.watch.load()")
    config.reply(2, {**data, "queue": {**data["queue"], "volume": 0.4}})
    settled(page, "watchLater")
    config.reply(1, data)
    settled(page, "watchEarlier")
    assert page.input_value("#watch-set-pin") == CH
    assert not exclude.is_checked()
    assert page.input_value("#watch-set-volume") == "0.4"
    get = HeldRequests(page, "/api/settings")
    start(page, "window.commonSettings = loadSettings()")
    get.reply(0)
    assert page.input_value("#watch-set-pin") == CH
    assert not exclude.is_checked()
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert page.input_value("#watch-set-pin") == data["queue"]["pin"]
    assert exclude.is_checked()


@pytest.mark.parametrize("browser_site", [enable_watch], indirect=True)
def test_watch_group_save_preserves_edits_and_invalidates_read(worker, browser_site):
    page = enter(browser_site, "watch/mode")
    until(page, "document.querySelector('#watch-set-volume').value !== ''")
    data = watch_data(page)
    config = HeldRequests(page, "/api/watch/config")
    put = HeldRequests(page, "/api/watch/config", "PUT")
    start(page, "window.watchEarlier = SETTINGS_SPECS.watch.load()")
    config.wait(0)
    page.fill("#watch-set-volume", "0.3")
    page.locator("#watch-set-mode button[type=submit]").click()
    assert put.wait(0).request.post_data_json["queue"]["volume"] == 0.3
    page.fill("#watch-set-volume", "0.7")
    page.click("#watch-set-stab-channels")
    page.locator("#watch-set-include-followings").set_checked(not data["queue"]["include_followings"])
    put.reply(0, {**data, "queue": {**data["queue"], "volume": 0.3, "pin": CH}})
    assert page.input_value("#watch-set-volume") == "0.7"
    assert page.is_checked("#watch-set-include-followings") != data["queue"]["include_followings"]
    config.reply(0, data)
    settled(page, "watchEarlier")
    assert page.input_value("#watch-set-pin") == CH
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert page.input_value("#watch-set-volume") == "0.3"


@pytest.mark.parametrize("browser_site", [enable_watch], indirect=True)
@pytest.mark.parametrize("ok", [True, False])
def test_watch_save_waits_for_first_config(worker, browser_site, ok):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    data = watch_data(page)
    data["queue"]["quality"] = "144p-rewrite"
    common = HeldRequests(page, "/api/settings")
    config = HeldRequests(page, "/api/watch/config")
    put = HeldRequests(page, "/api/watch/config", "PUT")
    page.goto(browser_site["url"] + "/#settings/watch/mode")
    common.wait(0)
    config.wait(0)
    page.fill("#watch-set-volume", "0.7")
    page.click("#stab-record")
    page.get_by_text("저장하지 않은 변경이 있습니다.", exact=False).wait_for()
    page.locator(".inline-confirm").get_by_text("취소").click()
    page.locator("#watch-set-mode button[type=submit]").click()
    assert put.count() == 0
    if ok:
        config.reply(0, data)
        sent = put.wait(0).request.post_data_json["queue"]
        assert sent["volume"] == 0.7
        assert sent["quality"] == data["queue"]["quality"]
        put.reply(0, {**data, "queue": {**data["queue"], "volume": 0.7}})
    else:
        config.reply(0, {"detail": "읽지 못했습니다"}, status=500)
        assert put.count() == 0
        assert page.input_value("#watch-set-volume") == "0.7"
        page.click("#stab-record")
        page.get_by_text("버리고 옮기기").click()
        assert page.input_value("#watch-set-volume") == ""
    common.reply(0)


@pytest.mark.parametrize("browser_site", [enable_chat], indirect=True)
def test_chat_keeps_edits_for_reads_actions_and_apply(chat_dirs, browser_site):
    page = enter(browser_site, "chat")
    until(page, "document.querySelector('#chat-limit').value !== ''")
    data = chat_data(page)
    channel = {"id": CH, "name": "채널", "enabled": True, "source": "manual"}
    initial = {**data, "rows": [channel], "settings": {**data["settings"], "channels": [channel]}}
    get = HeldRequests(page, "/api/chat/state")
    put = HeldRequests(page, "/api/chat/settings", "PUT")
    common = HeldRequests(page, "/api/settings", "PATCH")
    start(page, "window.chatRead = SETTINGS_SPECS.chat.load()")
    get.reply(0, initial)
    settled(page, "chatRead")
    page.fill("#chat-limit", "32")
    page.press("#chat-limit", "Enter")
    assert common.count() == 0
    assert put.count() == 0
    assert page.locator("#chat-limit").evaluate("field => field.form === null")
    start(page, "window.chatEarlier = SETTINGS_SPECS.chat.load()")
    get.wait(1)
    start(page, "window.chatLater = SETTINGS_SPECS.chat.load()")
    newer = {**initial, "online": True}
    get.reply(2, newer)
    settled(page, "chatLater")
    get.reply(1, initial)
    settled(page, "chatEarlier")
    assert "연결" in page.inner_text("#chat-info")
    assert page.input_value("#chat-limit") == "32"

    start(page, "window.chatStale = SETTINGS_SPECS.chat.load()")
    get.wait(3)
    page.get_by_role("button", name="수집 중지").click()
    sent = put.wait(0).request.post_data_json
    assert not sent["channels"][0]["enabled"]
    assert sent["limit"] == initial["settings"]["limit"]
    stopped = {**newer, "rows": [{**channel, "enabled": False}], "settings": sent}
    put.reply(0, stopped)
    get.reply(3, initial)
    settled(page, "chatStale")
    assert page.input_value("#chat-limit") == "32"
    page.click("#chat-apply")
    sent = put.wait(1).request.post_data_json
    assert sent["limit"] == 32
    assert not sent["channels"][0]["enabled"]
    page.fill("#chat-limit", "33")
    put.reply(1, {**stopped, "settings": sent})
    assert page.input_value("#chat-limit") == "33"
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").click()
    assert page.input_value("#chat-limit") == "32"
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable_chat], indirect=True)
def test_chat_background_state_does_not_replace_saved_settings(chat_dirs, browser_site):
    page = enter(browser_site, "chat")
    until(page, "document.querySelector('#chat-limit').value !== ''")
    initial = chat_data(page)
    get = HeldRequests(page, "/api/chat/state")
    put = HeldRequests(page, "/api/chat/settings", "PUT")
    start(page, "window.chatTick = VIEWS.chat.tick()")
    get.wait(0)
    page.fill("#chat-limit", "32")
    page.click("#chat-apply")
    sent = put.wait(0).request.post_data_json
    put.reply(0, {**initial, "settings": sent})
    get.reply(0, initial)
    settled(page, "chatTick")
    page.fill("#chat-id", CH)
    page.fill("#chat-name", "채널")
    page.locator("#chat-add button").click()
    assert put.wait(1).request.post_data_json["limit"] == 32
    put.reply(1, {**initial, "settings": put.wait(1).request.post_data_json})


@pytest.mark.parametrize("browser_site", [enable_chat], indirect=True)
@pytest.mark.parametrize("action", ["apply", "add"])
def test_chat_action_waits_for_first_state(chat_dirs, browser_site, action):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    initial = chat_data(page)
    initial["settings"]["gap"] = 47
    common = HeldRequests(page, "/api/settings")
    get = HeldRequests(page, "/api/chat/state")
    put = HeldRequests(page, "/api/chat/settings", "PUT")
    page.goto(browser_site["url"] + "/#settings/chat")
    common.wait(0)
    get.wait(0)
    page.fill("#chat-limit", "32")
    if action == "apply":
        page.click("#chat-apply")
    else:
        page.fill("#chat-id", CH)
        page.fill("#chat-name", "직접 등록 채널")
        page.locator("#chat-add button").click()
    page.fill("#chat-limit", "34")
    assert put.count() == 0
    get.reply(0, initial)
    sent = put.wait(0).request.post_data_json
    assert sent["gap"] == 47
    if action == "apply":
        assert sent["limit"] == 34
    else:
        assert sent["limit"] == initial["settings"]["limit"]
        assert any(row["id"] == CH and row["name"] == "직접 등록 채널" for row in sent["channels"])
    put.reply(0, {**initial, "settings": sent})
    assert page.input_value("#chat-limit") == "34"
    common.reply(0)


@pytest.mark.parametrize("browser_site", [enable_chat], indirect=True)
def test_chat_save_reports_overlap_and_recovers_after_first_state_error(chat_dirs, browser_site):
    page = open_page(browser_site)
    page.set_default_timeout(4000)
    initial = chat_data(page)
    common = HeldRequests(page, "/api/settings")
    get = HeldRequests(page, "/api/chat/state")
    put = HeldRequests(page, "/api/chat/settings", "PUT")
    page.goto(browser_site["url"] + "/#settings/chat")
    common.wait(0)
    get.wait(0)
    page.fill("#chat-limit", "34")
    page.click("#chat-apply")
    get.reply(0, {"detail": "채팅 상태를 읽지 못했습니다"}, status=500)
    page.get_by_text("채팅 상태를 읽지 못했습니다", exact=True).wait_for()
    assert put.count() == 0
    assert page.input_value("#chat-limit") == "34"

    page.click("#chat-apply")
    get.reply(1, initial)
    sent = put.wait(0).request.post_data_json
    assert sent["limit"] == 34
    page.click("#chat-apply")
    page.get_by_text("앞의 저장이 끝난 뒤 다시 저장하십시오", exact=True).wait_for()
    assert put.count() == 1
    put.reply(0, {**initial, "settings": sent})
    common.reply(0)


@pytest.mark.parametrize("browser_site", [enable_chat], indirect=True)
def test_chat_repeated_save_during_put_displays_notice(chat_dirs, browser_site):
    page = enter(browser_site, "chat")
    until(page, "document.querySelector('#chat-limit').value !== ''")
    initial = chat_data(page)
    put = HeldRequests(page, "/api/chat/settings", "PUT")
    page.fill("#chat-limit", "34")
    page.click("#chat-apply")
    sent = put.wait(0).request.post_data_json
    page.click("#chat-apply")
    page.get_by_text("앞의 저장이 끝난 뒤 다시 저장하십시오", exact=True).wait_for()
    assert put.count() == 1
    put.reply(0, {**initial, "settings": sent})


@pytest.mark.parametrize("browser_site", [enable_watch], indirect=True)
def test_watch_pin_response_keeps_values_edited_meanwhile(worker, browser_site):
    """시청 화면에서 고정한 응답이 늦게 와도, 그사이 설정 탭에서 고친 값은 남는다."""
    page = enter(browser_site, "watch/mode")
    until(page, "document.querySelector('#watch-set-volume').value !== ''")
    data = watch_data(page)
    put = HeldRequests(page, "/api/watch/config", "PUT")
    page.route("**/api/watch/channels", lambda route: route.fulfill(
        json={"pin": "", "current": None, "include_followings": False, "truncated": False, "follows": [],
              "group": [{"id": CH, "name": "채널", "following": False, "live": None}]}))
    page.evaluate("location.hash = '#watch/now'")
    until(page, "document.querySelector('button.watch-pin') !== null")
    page.evaluate("document.querySelector('button.watch-pin').click()")
    sent = put.wait(0).request.post_data_json
    page.evaluate("location.hash = '#settings/watch/mode'")
    page.locator("#watch-set-volume").wait_for(state="visible")
    page.fill("#watch-set-volume", "0.7")
    put.reply(0, {**data, "queue": {**data["queue"], **sent["queue"]}})
    assert page.input_value("#watch-set-volume") == "0.7"
    page.click("#stab-record")
    page.get_by_text("버리고 옮기기").wait_for()
