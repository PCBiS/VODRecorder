import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from chat_worker import protocol
from test_chat_integration import NAME, B, chat_dirs, seed
from test_settings_tabs import browser_site, open_page, until


def enable(h):
    h.store.set_extra({"ext:enabled": [NAME]})


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_screen(chat_dirs, browser_site):
    seed(chat_dirs[1])
    page = open_page(browser_site)
    page.set_default_timeout(6000)
    def emoji_reply(route):
        response = route.fetch()
        data = response.json()
        for row in data["rows"]:
            row["message"] += " {:face:}{:facexx"
            row["icons"] = {"face": "a" * 32}
        route.fulfill(response=response, json=data)

    page.route("**/api/chat/messages?*", emoji_reply)
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-lines p")
    assert "테스트 메시지" in page.inner_text("#chat-lines")
    assert page.locator("#chat-lines img").count() == page.locator("#chat-lines p").count()
    assert "{:facexx" in page.inner_text("#chat-lines")
    page.unroute("**/api/chat/messages?*", emoji_reply)
    page.click("#chat-people")
    page.wait_for_selector("#chat-ranking li")
    page.fill("#chat-query", "없는말")
    page.click("#chat-search button")
    until(page, "document.querySelector('#chat-count').textContent === '0 / 0건'")
    page.click(".tab[data-view=settings]")
    page.click("#stab-chat")
    page.fill("#chat-id", B)
    page.fill("#chat-name","두 번째")
    page.click("#chat-add button")
    page.click('#chat-channels button:has-text("수집 시작")')
    page.wait_for_selector('#chat-channels button:has-text("수집 중지")')
    assert page.locator("#chat-key").count() == 1
    page.set_viewport_size({"width":390, "height":840})
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-lines p")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_key_toggle(chat_dirs, browser_site):
    page = open_page(browser_site)
    page.set_default_timeout(6000)
    page.click(".tab[data-view=settings]")
    page.click("#stab-account")
    page.click("#astab-keys")
    page.fill("#apikeys-form input[name=name]", "기존 키")
    page.click("#apikeys-form button[type=submit]")
    page.click(".inline-confirm button:has-text('발급')")
    for label in ("채팅 읽기 허용", "채팅 읽기 회수"):
        page.click(f"#apikeys-table button:has-text('{label}')")
        page.click(f".inline-confirm button:has-text('{label}')")
    page.wait_for_selector("#apikeys-table button:has-text('채팅 읽기 허용')")
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_failing_checks_are_shown(chat_dirs, browser_site):
    queue, root = chat_dirs
    seed(root)
    page = open_page(browser_site)
    page.set_default_timeout(6000)
    page.click(".tab[data-view=settings]")
    page.click("#stab-chat")
    page.fill("#chat-id", B)
    page.fill("#chat-name", "두 번째")
    page.click("#chat-add button")
    page.click('#chat-channels button:has-text("수집 시작")')
    page.wait_for_selector('#chat-channels button:has-text("수집 중지")')
    assert not page.locator("#chat-channels .badge.warn").count()
    protocol.publish(queue, "status.json", state="running", at=int(time.time()), waiting=[], idle=[],
                     channels={B: dict(state="connected", recorded=3, last=0, kind="live", failing=1925)})
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-health .badge.warn")
    assert "연결 1" in page.inner_text("#chat-health") and "방송 상태 확인 실패 1곳" in page.inner_text("#chat-health")
    assert "두 번째 방송 상태 확인 32분째 실패" in page.get_attribute("#chat-health .badge.warn", "title")
    page.click(".tab[data-view=settings]")
    page.click("#stab-chat")
    page.wait_for_selector("#chat-channels .badge.warn")
    row = page.inner_text("#chat-channels .row")
    assert "연결됨 · 3건" in row and "방송 상태 확인 32분째 실패" in row
    assert not page.errors


def test_history_screen_names_no_platform():
    """ 기록 화면은 플랫폼을 이름으로 가리지 않고 채팅 화면의 판정을 따른다."""
    js = (Path(__file__).resolve().parents[2] / "live_recorder/webui/views/history.js").read_text(encoding="utf-8").lower()
    assert not [name for name in ("chzzk", "youtube", "cime") if name in js]
    assert "views.chat.canopensession?.(s)" in js


def seed_sessions(h):
    now = datetime.now(UTC).isoformat()
    for platform, live_id in (("chzzk", "11"), ("youtube", "22")):
        h.store.create_session(channel_id=platform, platform=platform, live_id=live_id, title=platform,
                               started_at=now, ended_at=now)


def history_buttons(site):
    page = open_page(site)
    page.set_default_timeout(6000)
    page.click(".tab[data-view=history]")
    ids = {r["platform"]: r["id"] for r in site["store"].list_sessions()}
    for sid in ids.values():
        page.wait_for_selector(f"#sess-{sid}")
    return page, ids, {platform: page.locator(f'#sess-{sid} button:has-text("이 방송의 채팅")').count() for platform, sid in ids.items()}


def enable_with_sessions(h):
    enable(h)
    seed_sessions(h)


@pytest.mark.parametrize("browser_site", [enable_with_sessions], indirect=True)
def test_history_chat_button(chat_dirs, browser_site):
    page, ids, buttons = history_buttons(browser_site)
    assert buttons == {"chzzk": 1, "youtube": 0}
    # 저장소는 플랫폼 값을 늘 채우므로 값 없는 옛 세션은 판정 함수로 본다
    assert page.evaluate("""[{live_id: "1"}, {live_id: "1", platform: ""}, {platform: "chzzk"}, {live_id: "1", platform: "cime"}]
        .map(s => VIEWS.chat.canOpenSession(s))""") == [True, True, False, False]
    page.click(f"#sess-{ids['chzzk']} summary")
    page.click(f'#sess-{ids["chzzk"]} button:has-text("이 방송의 채팅")')
    page.wait_for_selector("#view-chat:not([hidden])")
    assert not page.errors


@pytest.mark.parametrize("browser_site", [seed_sessions], indirect=True)
def test_history_without_chat_has_no_button(browser_site):
    page, _, buttons = history_buttons(browser_site)
    assert buttons == {"chzzk": 0, "youtube": 0}
    assert not page.errors
