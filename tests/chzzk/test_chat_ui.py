import base64
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from chat_worker import badges, catalog, emoji, protocol
from chat_worker.archive import Archive, Broadcast
from live_recorder.platforms.chzzk.chat import reader
from test_chat_integration import A, NAME, B, chat_dirs, seed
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
    page.wait_for_selector("#chat-lines li.chat-line")
    assert "테스트 메시지" in page.inner_text("#chat-lines")
    assert page.locator("#chat-lines img").count() == page.locator("#chat-lines li.chat-line").count()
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
    assert page.locator("#chat-key").count() == 1 and page.locator("#chat-export-key").count() == 1
    page.set_viewport_size({"width":390, "height":840})
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-lines li.chat-line")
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
    keys = browser_site["app"].state.keys
    read, export = "채팅 읽기", "채팅 원본 내보내기"
    for label, extras in ((read + " 허용", ["chat_read"]), (export + " 허용", ["chat_export", "chat_read"]),
                          (read + " 회수", ["chat_export"]), (export + " 회수", [])):
        page.click(f"#apikeys-table button:has-text('{label}')")
        page.click(f".inline-confirm button:has-text('{label}')")
        page.wait_for_selector(f"#apikeys-table button:has-text('{label[:-2] + ('회수' if label.endswith('허용') else '허용')}')")
        assert keys.list()[0]["extras"] == extras
    ident = keys.list()[0]["id"]
    keys.set_extras(ident, None, ["chat_read"])
    page.evaluate("loadApiKeys()")
    page.wait_for_selector("#apikeys-table button:has-text('채팅 읽기 회수')")
    keys.set_extras(ident, None, [])                                 # 다른 화면에서 회수했고 이 화면은 모른다
    page.click("#apikeys-table button:has-text('채팅 원본 내보내기 허용')")
    page.click(".inline-confirm button:has-text('채팅 원본 내보내기 허용')")
    page.wait_for_selector("#apikeys-table button:has-text('채팅 원본 내보내기 회수')")
    assert keys.list()[0]["extras"] == ["chat_export"]
    page.fill("#apikeys-form input[name=name]", "내보내기 키")
    page.check("#chat-export-key")
    page.click("#apikeys-form button[type=submit]")
    assert "원문" in page.inner_text(".inline-confirm")
    page.click(".inline-confirm button:has-text('발급')")
    page.wait_for_selector("#apikeys-table tr:has-text('내보내기 키') button:has-text('채팅 원본 내보내기 회수')")
    assert keys.list()[1]["extras"] == ["chat_export"]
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


KEYS = [c * 32 for c in "1234"]
DOT = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
LIGHT = ["#e0334b", "#eb8140", "#4c9f11", "#098b16", "#05d771", "#4da5f5", "#2269d0", "#d47fff", "#c1449d", "#de355c", "#1c8b13", "#15978b"]
DARK = ["#e16490", "#eaa35f", "#abd373", "#94c994", "#6be5aa", "#5da8ec", "#628dcc", "#d581ff", "#d66cb4", "#e481ae", "#9fce8e", "#91cbc6"]
PASTEL = ["#ffb3ba", "#ffcc99", "#ffe08a", "#b8f0b8", "#9ee7d8", "#9fd8ff", "#b8c8ff", "#d2b8ff", "#f5b8e8", "#ffad99", "#d9ed92", "#c7f0ff"]


def chat_row(at, message, nickname="시청자", event="chat", **extra):
    return dict(path="x", at=at, nickname=nickname, message=message, event=event, icons={}) | extra


def rgb(color):
    return f"rgb({int(color[1:3], 16)}, {int(color[3:5], 16)}, {int(color[5:7], 16)})"


def open_chat(site, root, rows, width=1280):
    """채팅 응답을 rows로 바꾸고 채팅 기록 화면을 연다. 응답은 offset부터 150건씩 준다."""
    seed(root)
    page = open_page(site, width=width)
    page.set_default_timeout(6000)
    page.offsets = []

    def reply(route):
        offset = int(parse_qs(urlsplit(route.request.url).query)["offset"][0])
        page.offsets.append(offset)
        route.fulfill(json={"total": len(rows), "rows": rows[offset:offset + 150]})

    page.route("**/api/chat/messages?*", reply)
    page.route("**/api/chat/image/*", lambda route: route.fulfill(body=DOT, content_type="image/png"))
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-lines li.chat-line")
    return page


LOOK_ROWS = [
    chat_row("2026-12-30T03:00:00.500Z", "배지 채팅", color=5,
             look={"badges": [KEYS[0], "not-a-key", KEYS[1]], "marks": [KEYS[2], "../bad", None, KEYS[3].upper() + "A"]}),
    chat_row("2026-12-30T03:00:01Z", "이모티콘 {:e1:}{:none:}", color=5, icons={"e1": KEYS[3], "none": "bad"},
             look={"badges": [KEYS[0]], "marks": [KEYS[2]]}),
    chat_row("2026-12-30T03:00:02Z", "감사합니다", event="donation", color=12),
    chat_row("2026-12-30T03:00:03Z", "", event="subscription", look={"badges": [], "marks": []}),
    chat_row("2026-12-30T03:00:04Z", "", nickname="abc"),
    chat_row("2026-12-30T03:00:05Z", "<b>굵게</b>", event="system"),
]


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_badges_and_row_text(chat_dirs, browser_site):
    """앞 배지, 닉네임, 뒤 마크, 본문 차례로 나오고 잘못된 키는 빠진다."""
    page = open_chat(browser_site, chat_dirs[1], LOOK_ROWS)
    rows = page.locator("#chat-lines li.chat-line")
    children = "e => [...e.children].map(c => c.classList[0])"
    assert rows.nth(0).evaluate(children) == ["chat-badges", "chat-nick", "chat-marks", "chat-msg"]
    images = "e => [...e.querySelectorAll('img')].map(i => [i.className, i.getAttribute('src'), i.getAttribute('alt')])"
    assert rows.nth(0).evaluate(images) == [
        ["chat-badge-img", f"/api/chat/image/{KEYS[0]}", ""], ["chat-badge-img", f"/api/chat/image/{KEYS[1]}", ""],
        ["chat-mark-img", f"/api/chat/image/{KEYS[2]}", ""]]
    assert rows.nth(1).evaluate(images)[-1] == ["", f"/api/chat/image/{KEYS[3]}", "{:e1:}"]
    assert rows.nth(1).locator(".chat-msg img").get_attribute("title") == "{:e1:}"
    for i in (2, 3, 4, 5):
        assert rows.nth(i).evaluate(children) == ["chat-nick", "chat-msg"]
    assert page.locator("#chat-lines .chat-msg").all_text_contents() == [
        "배지 채팅", "이모티콘 {:none:}", "후원 감사합니다", "구독", "(내용 없음)", "시스템 <b>굵게</b>"]
    # 서버가 준 색을 쓰고, 없거나 범위 밖이면 닉네임으로 정한다(같은 닉네임은 늘 같은 색)
    slots = [int(re.search(r"chat-nc(\d+)", c)[1]) for c in page.eval_on_selector_all(".chat-nick", "els => els.map(e => e.className)")]
    hashed = 0
    for c in "시청자":
        hashed = (hashed * 31 + ord(c)) & 0xFFFFFFFF
    assert slots[:2] == [5, 5] and slots[2] == slots[3] == slots[5] == hashed % 12
    assert slots[4] == (97 * 31 * 31 + 98 * 31 + 99) % 12

    until(page, "[...document.querySelectorAll('#chat-lines img')].every(i => i.complete && i.naturalWidth)")
    sizes = """e => { const px = n => Math.round(n * 100) / 100;  // 소수점 계산 오차를 없앤다
        const box = s => { const r = e.querySelector(s).getBoundingClientRect(); return [px(r.width), px(r.height)]; };
        const style = s => getComputedStyle(e.querySelector(s)).marginTop;
        return {badge: box('.chat-badge-img'), mark: box('.chat-mark-img'), badgeTop: style('.chat-badge-img'), markTop: style('.chat-mark-img'),
                line: getComputedStyle(e).lineHeight, height: px(e.getBoundingClientRect().height)}; }"""
    assert rows.nth(0).evaluate(sizes) == {"badge": [18, 18], "mark": [14, 14], "badgeTop": "1px", "markTop": "3px", "line": "20px", "height": 28}
    assert rows.nth(1).evaluate(sizes) == {"badge": [18, 18], "mark": [14, 14], "badgeTop": "3.5px", "markTop": "5.5px", "line": "25px", "height": 33}
    assert round(rows.nth(1).locator(".chat-msg img").bounding_box()["height"], 2) == 24
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_day_lines(chat_dirs, browser_site):
    """한국 날짜가 바뀌는 곳에만 구분 줄이 있고, 이어 읽어도 같은 날짜가 겹치지 않는다."""
    rows = ([chat_row("2026-12-31T14:59:59Z", "자정 앞")] + [chat_row("2026-12-31T15:00:00Z", f"자정 뒤 {i}") for i in range(200)]
            + [chat_row("2027-01-01T15:00:00Z", "다음 날")])
    page = open_chat(browser_site, chat_dirs[1], rows)
    separators = page.locator("#chat-lines li.chat-sep-line")
    assert separators.all_inner_texts() == ["12월 31일 (목)", "1월 1일 (금)"]
    assert separators.first.get_attribute("role") == "separator"
    assert page.eval_on_selector_all("#chat-lines > li", "els => els.slice(0, 4).map(e => e.classList[0])") == [
        "chat-sep-line", "chat-line", "chat-sep-line", "chat-line"]
    page.evaluate("(e => { e.scrollTop = e.scrollHeight; })(document.querySelector('#chat-lines'))")  # 스크롤로 이어 읽는다
    until(page, "document.querySelectorAll('#chat-lines li.chat-line').length === 202")
    assert page.offsets == [0, 150]
    assert separators.all_inner_texts() == ["12월 31일 (목)", "1월 1일 (금)", "1월 2일 (토)"]
    assert page.locator("#chat-more").is_disabled()
    # 다시 검색하면 구분 줄도 처음부터 다시 넣는다
    page.click("#chat-search button")
    until(page, "document.querySelectorAll('#chat-lines li.chat-line').length === 150")
    assert separators.all_inner_texts() == ["12월 31일 (목)", "1월 1일 (금)"]
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_time_and_copy_menu(chat_dirs, browser_site):
    """시각은 줄 앞에 없고 title, aria-label, 줄 메뉴 제목에 초까지 나온다."""
    page = open_chat(browser_site, chat_dirs[1], LOOK_ROWS)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    row = page.locator("#chat-lines li.chat-line").nth(2)
    assert page.locator("#chat-lines time").count() == 0
    assert "12:00" not in page.inner_text("#chat-lines")
    assert row.get_attribute("title") == "2026-12-30 12:00:02 · 후원"
    assert row.get_attribute("aria-label") == "시청자 후원 감사합니다 · 2026-12-30 12:00:02 · 후원"
    assert row.get_attribute("tabindex") == "0" and row.get_attribute("aria-haspopup") == "menu"
    for i in (3, 4):  # 내용이 없으면 메뉴도 없다
        empty = page.locator("#chat-lines li.chat-line").nth(i)
        assert empty.get_attribute("tabindex") is None and empty.get_attribute("aria-haspopup") is None

    row.click(button="right")
    assert page.inner_text("#chat-menu .hd") == "2026-12-30 12:00:02 · 후원"
    assert "ctx" in row.get_attribute("class").split()
    page.click('#chat-menu button:has-text("채팅 내용 복사")')
    until(page, "document.querySelector('#toast').textContent === '복사했습니다'")
    assert page.evaluate("navigator.clipboard.readText()") == "감사합니다"
    assert page.is_hidden("#chat-menu")
    for key in ("ContextMenu", "Shift+F10"):
        row.focus()
        page.keyboard.press(key)
        assert page.is_visible("#chat-menu")
        page.keyboard.press("Escape")
        assert page.is_hidden("#chat-menu")
    # 휴대폰의 길게 누르기
    row.evaluate("""e => { const r = e.getBoundingClientRect();
        const touch = new Touch({identifier: 1, target: e, clientX: r.left + 5, clientY: r.top + 5});
        e.dispatchEvent(new TouchEvent('touchstart', {touches: [touch], bubbles: true})); }""")
    page.wait_for_selector("#chat-menu:not([hidden])")
    # 화면을 떠나면 메뉴가 닫힌다
    page.evaluate("show('history')")
    page.wait_for_selector("#view-history:not([hidden])")
    assert page.is_hidden("#chat-menu")
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_colors_follow_theme_and_width(chat_dirs, browser_site):
    """밝은 색은 폭과 상관없이 같고, 어두운 색과 간격은 900px을 기준으로 바뀐다."""
    page = open_chat(browser_site, chat_dirs[1], [chat_row("2026-12-30T03:00:00Z", f"색 {i}", color=i) for i in range(12)])
    read = """() => { const box = document.querySelector('#chat-lines'), row = box.querySelector('.chat-line');
        const b = getComputedStyle(box), r = getComputedStyle(row), n = getComputedStyle(row.querySelector('.chat-nick'));
        const m = getComputedStyle(row.querySelector('.chat-msg'));
        return {bg: b.backgroundColor, pad: b.padding, gap: b.rowGap, ink: m.color, left: m.marginLeft, radius: r.borderTopLeftRadius,
                pads: r.padding, font: [r.fontSize, r.fontWeight, n.fontWeight], start: n.marginLeft, family: b.fontFamily.includes('맑은 고딕'),
                nicks: [...box.querySelectorAll('.chat-nick')].map(e => getComputedStyle(e).color)}; }"""
    wide = dict(pad="5px 12px", gap="3px", left="8px", radius="8px", pads="4px 6px", font=["14px", "400", "500"], start="2px", family=True)
    narrow = dict(pad="5px", gap="2px", left="6px", radius="6px", pads="4px 6px", font=["14px", "400", "600"], start="0px", family=False)
    light = dict(bg=rgb("#ffffff"), ink=rgb("#202224"), nicks=[rgb(c) for c in LIGHT])
    cases = [(1280, "light", wide | light, "rgba(0, 0, 0, 0.05)"), (901, "light", wide | light, "rgba(0, 0, 0, 0.05)"),
             (900, "light", narrow | light, "rgba(0, 0, 0, 0.05)"),
             (1280, "dark", wide | dict(bg=rgb("#141517"), ink=rgb("#dfe2ea"), nicks=[rgb(c) for c in DARK]), "rgba(255, 255, 255, 0.05)"),
             (900, "dark", narrow | dict(bg=rgb("#2e2f32"), ink=rgb("#f2f3f5"), nicks=[rgb(c) for c in PASTEL]), "rgba(255, 255, 255, 0.1)")]
    row = page.locator("#chat-lines li.chat-line").nth(3)
    background = "e => getComputedStyle(e).backgroundColor"
    for width, theme, want, hover in cases:
        page.set_viewport_size({"width": width, "height": 900})
        page.evaluate("t => { document.documentElement.dataset.theme = t; }", theme)
        page.mouse.move(0, 0)
        assert page.evaluate(read) == want, (width, theme)
        assert row.evaluate(background) == "rgba(0, 0, 0, 0)"
        row.hover()
        assert row.evaluate(background) == hover, (width, theme)
        page.mouse.move(0, 0)
        row.focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        assert row.evaluate("e => e === document.activeElement && getComputedStyle(e).outlineStyle") == "solid"
        assert row.evaluate(background) == hover, (width, theme)
        row.evaluate("e => e.blur()")
        row.click(button="right")
        page.mouse.move(0, 0)
        assert row.evaluate(background) == hover, (width, theme)
        page.keyboard.press("Escape")
        page.evaluate("document.activeElement.blur()")
    # 고른 테마가 없으면 브라우저 설정을 따른다
    page.evaluate("delete document.documentElement.dataset.theme")
    for system, color in (("light", "#ffffff"), ("dark", "#2e2f32")):
        page.emulate_media(color_scheme=system)
        assert page.evaluate("getComputedStyle(document.querySelector('#chat-lines')).backgroundColor") == rgb(color)
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_layout_fills_window(chat_dirs, browser_site):
    """데스크톱은 창 높이를 채워 목록과 채팅창만 스크롤하고, 휴대폰은 위아래로 쌓는다."""
    rows = [chat_row("2026-12-30T03:00:00Z", "가로로 아주 긴 채팅 " * 8 + "A" * 200, color=i % 12) for i in range(150)]
    page = open_chat(browser_site, chat_dirs[1], rows)
    page.evaluate("""() => { const list = document.querySelector('#chat-list');
        for (let i = 0; i < 40; i++) list.append(list.firstElementChild.cloneNode(true)); }""")
    measure = """() => { const root = document.documentElement, q = s => document.querySelector(s), box = s => q(s).getBoundingClientRect();
        const search = ['#chat-field', '#chat-query', '#chat-search button'].map(s => box(s));
        return {over: root.scrollHeight - innerHeight, wide: root.scrollWidth - innerWidth,
                list: q('#chat-list').scrollHeight > q('#chat-list').clientHeight, lines: q('#chat-lines').scrollHeight > q('#chat-lines').clientHeight,
                linesWide: q('#chat-lines').scrollWidth - q('#chat-lines').clientWidth, linesHeight: box('#chat-lines').height,
                oneRow: search.every((r, i) => Math.abs(r.top + r.height / 2 - search[0].top - search[0].height / 2) < 1 && (!i || r.left >= search[i - 1].right)),
                field: search[0].width < search[1].width, stacked: box('.chat-reader').top >= box('.chat-grid aside').bottom,
                order: box('.chat-ops').top >= box('.chat-grid').bottom && box('.chat-grid').bottom >= box('.chat-reader').bottom
                    && box('.chat-reader').bottom >= box('#chat-actions').bottom && box('#chat-actions').top >= box('#chat-lines').bottom}; }"""
    for width, height in ((1280, 900), (945, 940), (901, 700), (700, 800)):
        page.set_viewport_size({"width": width, "height": height})
        got = page.evaluate(measure)
        assert got["over"] <= 0 and got["wide"] <= 0 and got["linesWide"] <= 0, (width, got)
        assert got["list"] and got["lines"] and got["oneRow"] and got["order"] and not got["stacked"], (width, got)
    page.set_viewport_size({"width": 1280, "height": 900})
    before = page.evaluate(measure)
    assert before["field"] and before["linesHeight"] > 400, before
    # 운영 기록과 참여자를 열어도 칸이 겹치거나 페이지가 넘치지 않는다
    page.evaluate("""() => { document.querySelector('#chat-events').replaceChildren(...Array.from({length: 60}, (_, i) => {
        const li = document.createElement('li'); li.textContent = '기록 ' + i; return li; })); }""")
    page.click(".chat-ops summary")
    page.click("#chat-people")
    page.wait_for_selector("#chat-ranking li")
    opened = page.evaluate(measure)
    assert opened["over"] <= 0 and opened["order"] and opened["lines"] and opened["linesHeight"] < before["linesHeight"], opened
    assert round(page.locator("#chat-events").bounding_box()["height"], 2) == 256  # 16rem
    # 휴대폰: 한 줄로 쌓고 페이지가 스크롤된다
    page.set_viewport_size({"width": 390, "height": 840})
    phone = page.evaluate(measure)
    assert phone["stacked"] and phone["order"] and phone["oneRow"] and phone["over"] > 0, phone
    assert phone["wide"] <= 0 and phone["linesWide"] <= 0 and round(phone["linesHeight"], 2) == 448, phone  # 28rem
    # 다른 화면은 이 화면의 높이 채움을 받지 않는다
    page.click(".tab[data-view=channels]")
    assert page.evaluate("getComputedStyle(document.body).display") == "block"
    assert not page.errors


class FakeImage:
    """emoji.download가 읽는 응답. 본문은 1픽셀 PNG다."""
    headers = {"Content-Length": str(len(DOT))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return DOT[:limit]


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_badges_end_to_end(chat_dirs, browser_site, monkeypatch):
    """수집 기록부터 화면까지 화면 쪽 응답을 바꾸지 않고 잇는다. 바깥 주소로 나가는 요청만 가짜다."""
    root = chat_dirs[1]
    uid, nickname = "viewer-hash-1", "배지 시청자"
    assert reader.nick_color(uid) != reader.nick_color(nickname)  # 서버가 준 색인지 닉네임으로 정한 색인지 가린다
    image = "https://nng-phinf.pstatic.net/{}.png".format
    fronts, face, medal = [image("role"), image("subscription")], image("face"), image("medal")
    now = datetime.now(UTC)
    show = Broadcast("room", "1234", now.isoformat(), "제목", "live", now)
    profile = dict(nickname=nickname, userIdHash=uid, badge=dict(imageUrl=fronts[0]), verifiedMarkType="PARTNER",
                   streamingProperty=dict(subscription=dict(badge=dict(imageUrl=fronts[1])), activatedAchievementBadgeIds=["medal_128"]))
    Archive(root, protocol.Channel(A, "시험")).write(
        show, dict(msgTime=int(now.timestamp() * 1000), msg="안녕하세요 {:e1:}", msgTypeCode=1, profile=profile,
                   extras=dict(emojis=dict(e1=face))), False, now)
    opened = []
    monkeypatch.setattr(emoji, "build_opener", lambda *args: SimpleNamespace(open=lambda url, timeout: opened.append(url) or FakeImage()))
    db = catalog.connect(root)
    try:
        assert catalog.scan(db, root) == 0
        assert emoji.resolve_channel_badges(db, fetch_fn=lambda url: dict(data=[dict(badgeId="medal_128", imageUrl=medal)])) == 1
        while emoji.fetch_one(db, root, time.time()):
            assert len(opened) <= 5
    finally:
        db.close()
    marks = [badges.mark_url("PARTNER"), medal]
    assert sorted(opened) == sorted([*fronts, face, *marks])
    assert {f.name for f in (root / ".chzzk-emoji/files").iterdir()} == {emoji.key_for(url) for url in opened}

    page = open_page(browser_site)
    page.set_default_timeout(6000)
    page.on("console", lambda m: page.errors.append(m.text) if m.type == "error" else None)
    page.click(".tab[data-view=chat]")
    page.wait_for_selector("#chat-lines li.chat-line")
    rows = page.locator("#chat-lines li.chat-line")
    assert rows.count() == 1
    assert rows.evaluate("e => [...e.children].map(c => c.classList[0])") == ["chat-badges", "chat-nick", "chat-marks", "chat-msg"]
    until(page, "(x => x.length === 5 && x.every(i => i.complete && i.naturalWidth > 0))([...document.querySelectorAll('#chat-lines img')])")
    for box, urls in ((".chat-badges", fronts), (".chat-marks", marks), (".chat-msg", [face])):
        found = rows.locator(box + " img").evaluate_all("els => els.map(e => e.getAttribute('src'))")
        assert found == ["/api/chat/image/" + emoji.key_for(url) for url in urls], box
    assert rows.locator(".chat-nick").get_attribute("class").split() == ["chat-nick", f"chat-nc{reader.nick_color(uid)}"]
    assert rows.locator(".chat-nick").inner_text() == nickname and rows.locator(".chat-msg").text_content() == "안녕하세요 "
    assert not page.errors


@pytest.mark.parametrize("browser_site", [enable], indirect=True)
def test_chat_layout_on_sideways_phone(chat_dirs, browser_site):
    """낮은 가로 창에서는 두 단을 지키고 페이지를 내려 채팅창과 아래 단추에 닿는다."""
    rows = [chat_row("2026-12-30T03:00:00Z", f"채팅 {i} " + "A" * 120, color=i % 12) for i in range(100)]
    page = open_chat(browser_site, chat_dirs[1], rows)
    page.set_viewport_size({"width": 844, "height": 390})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    boxes = {s: page.locator(s).bounding_box() for s in (".chat-grid aside", "#chat-list", ".chat-reader", "#chat-lines", "#chat-actions", ".chat-ops")}
    right = {s: b["x"] + b["width"] for s, b in boxes.items()}
    bottom = {s: b["y"] + b["height"] for s, b in boxes.items()}
    assert right[".chat-grid aside"] <= boxes[".chat-reader"]["x"] and right["#chat-list"] <= boxes["#chat-lines"]["x"], boxes
    assert bottom["#chat-list"] <= bottom[".chat-grid aside"] and bottom["#chat-lines"] <= boxes["#chat-actions"]["y"], boxes
    assert bottom["#chat-actions"] <= bottom[".chat-reader"] <= boxes[".chat-ops"]["y"], boxes
    assert boxes["#chat-lines"]["height"] >= 100 and boxes["#chat-list"]["height"] >= 60, boxes

    # 요소를 화면에 들인 뒤 그 가운데를 눌렀을 때 정말 그 요소가 받는지 본다(다른 칸이나 위쪽 줄에 가리지 않는다).
    # 스크롤은 정수 픽셀에서 멈추므로 1px 미만은 넘칠 수 있다
    reachable = """e => { const r = e.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
        return r.top > -1 && r.bottom < innerHeight + 1 && e.contains(document.elementFromPoint(x, y)); }"""
    for selector in ("#chat-lines", "#chat-people", "#chat-download"):
        target = page.locator(selector)
        target.scroll_into_view_if_needed()
        assert target.evaluate(reachable), selector
    page.locator("#chat-lines").hover()
    page.mouse.wheel(0, 300)
    until(page, "document.querySelector('#chat-lines').scrollTop > 0")
    with page.expect_download() as download:
        page.click("#chat-download")
    assert download.value.suggested_filename.endswith(".jsonl")
    page.click("#chat-people")
    page.wait_for_selector("#chat-ranking li")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not page.errors
