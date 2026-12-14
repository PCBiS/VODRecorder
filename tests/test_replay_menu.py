"""다운로드 탭 "채널 목록"의 줄 메뉴. 헤드리스 Chromium(playwright)으로 실제 화면을 눌러 본다.

목록 API(채널·달·영상·수집)는 가짜 응답으로 채우고, 받기 요청(/api/replay/select)은 보낸 내용만 확인한다.
- 오른쪽 클릭 메뉴: 고르기(해제), 이 영상 받기, 고른 N개 받기(고른 것이 있을 때), 화질·구간 정해서 받기
- 메뉴는 고른 줄(체크)을 바꾸지 않는다. 한 개 받기는 고른 것을 그대로 둔다
- 대기·받는 중인 영상은 받기가 막혀 있고 까닭이 보인다
- 휴대폰 폭에서는 길게 누르면 아래에서 메뉴가 올라온다
"""

import json
import re

from test_settings_tabs import browser_site, open_page, until  # noqa: F401 - 같은 시험 서버를 쓴다

CID = "0123456789abcdef0123456789abcdef"
VIDEOS = [
    {"video_no": 101, "title": "첫 영상", "publish_date": "2026-12-01", "duration": 3600, "video_type": "replay", "state": None,
     "thumbnail": None, "adult": False, "month": "2026-12", "url": "https://chzzk.naver.com/video/101"},
    {"video_no": 102, "title": "둘째 영상", "publish_date": "2026-12-02", "duration": 1800, "video_type": "replay", "state": None,
     "thumbnail": None, "adult": False, "month": "2026-12", "url": "https://chzzk.naver.com/video/102"},
    {"video_no": 103, "title": "받는 중 영상", "publish_date": "2026-12-03", "duration": 600, "video_type": "upload", "state": "running",
     "thumbnail": None, "adult": False, "month": "2026-12", "url": "https://chzzk.naver.com/video/103"},
]
COLLECT = {"status": "done", "count": 3, "checked_at": "2026-12-04T00:00:00+00:00", "status_label": "완료", "pages_done": 1, "total_pages": 1}


def fake_catalog(page):
    sent = []

    def reply(route, body):
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route(re.compile(r".*/api/replay/channels$"), lambda r: reply(r, {
        "providers": [{"platform": "chzzk", "name": "치지직", "add_hint": "채널 주소", "video_types": True}],
        "channels": [{"platform": "chzzk", "platform_name": "치지직", "channel_id": CID, "name": "시험 채널", "recording": False,
                      "collect": COLLECT}]}))
    page.route(re.compile(rf".*/api/replay/channels/{CID}/collect\?.*"), lambda r: reply(r, {"ok": True}))
    page.route(re.compile(rf".*/api/replay/channels/{CID}/months\?.*"), lambda r: reply(r, {
        "months": [{"month": "2026-12", "count": 3}], "collect": COLLECT}))
    page.route(re.compile(rf".*/api/replay/channels/{CID}/videos\?.*"), lambda r: reply(r, {"videos": VIDEOS}))

    def select(route):
        sent.append(json.loads(route.request.post_data))
        reply(route, {"queued": len(sent[-1]["items"])})

    page.route(re.compile(r".*/api/replay/select$"), select)
    return sent


def open_list(page):
    page.click(".tab[data-view=replay]")
    page.wait_for_selector("#view-replay:not([hidden])")
    until(page, "document.querySelectorAll('#vl-body tr[data-video]').length === 3")


def row(page, no):
    return page.locator(f'#vl-body tr[data-video="{no}"]')


def menu_items(page):
    return page.evaluate("""[...document.querySelectorAll('#vl-menu button')].map((b) => ({
        id: b.dataset.action, label: b.children[1].textContent, sub: b.children[2] ? b.children[2].textContent : '', off: b.disabled }))""")


def test_row_menu_pick_and_download(browser_site):
    page = open_page(browser_site)
    sent = fake_catalog(page)
    open_list(page)
    row(page, 101).locator("td").nth(1).click(button="right")
    assert page.is_visible("#vl-menu") and page.inner_text("#vl-menu .hd") == "첫 영상"
    assert [(x["id"], x["label"]) for x in menu_items(page)] == [
        ("pick", "고르기"), ("download", "이 영상 받기"), ("options", "화질·구간 정해서 받기…")]
    assert "ctx" in row(page, 101).get_attribute("class")
    page.click('#vl-menu button[data-action="pick"]')
    assert not page.is_visible("#vl-menu")
    until(page, "document.querySelector('#vl-body tr[data-video=\"101\"] input[type=checkbox]').checked")
    assert page.inner_text("#vl-selected").startswith("1개 선택")
    # 다른 줄의 메뉴: 고른 것 받기가 보이고, 오른쪽 클릭은 고른 것을 바꾸지 않는다
    row(page, 102).locator("td").nth(2).click(button="right")
    items = {x["id"]: x for x in menu_items(page)}
    assert items["pick"]["label"] == "고르기" and items["download-selected"]["label"] == "고른 1개 받기"
    assert page.inner_text("#vl-selected").startswith("1개 선택")
    page.click('#vl-menu button[data-action="download"]')  # 이 영상 하나만 받는다(페이지 안 확인 줄)
    page.wait_for_selector("#vl-body .inline-confirm")
    confirm_msg = page.inner_text("#vl-body .inline-confirm")
    assert "둘째 영상" in confirm_msg and "기본 화질" in confirm_msg
    page.click("#vl-body .inline-confirm button.primary")
    until(page, "document.querySelectorAll('#vl-body tr[data-video]').length === 3")
    assert len(sent) == 1 and [i["video_no"] for i in sent[0]["items"]] == [102]
    until(page, "document.querySelector('#vl-body tr[data-video=\"101\"] input[type=checkbox]').checked")
    assert page.inner_text("#vl-selected").startswith("1개 선택")  # 고른 것은 그대로
    # 고른 줄의 메뉴는 고르기 해제. 고른 것이 그 줄 하나뿐이면 "고른 N개 받기"는 없다
    row(page, 101).locator("td").nth(1).click(button="right")
    items = {x["id"]: x for x in menu_items(page)}
    assert items["pick"]["label"] == "고르기 해제" and "download-selected" not in items
    page.keyboard.press("Escape")
    assert not page.is_visible("#vl-menu")
    # 받는 중인 영상은 받기가 막혀 있다
    row(page, 103).locator("td").nth(1).click(button="right")
    items = {x["id"]: x for x in menu_items(page)}
    assert items["download"]["off"] and items["download"]["sub"] == "받는 중입니다"
    page.mouse.click(5, 5)  # 바깥을 누르면 닫힌다
    assert not page.is_visible("#vl-menu")
    # 고른 것 받기는 기존 "선택 다운로드"와 같은 길이다
    row(page, 102).locator("td").nth(1).click(button="right")
    page.click('#vl-menu button[data-action="download-selected"]')
    page.wait_for_selector("#replay-list-pane .inline-confirm")
    page.click("#replay-list-pane .inline-confirm button.primary")
    until(page, "document.getElementById('vl-selected').textContent.startsWith('0개')")
    assert [i["video_no"] for i in sent[-1]["items"]] == [101]
    assert page.dialogs == [] and page.errors == []


def test_row_menu_long_press_on_phone(browser_site):
    ctx = browser_site["browser"].new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True, locale="ko-KR")
    page = ctx.new_page()
    page.errors, page.dialogs, page.answer = [], [], True
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    from test_web import PASSWORD, USER

    page.goto(browser_site["url"] + "/login")
    page.fill("#username", USER)
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector("#view-channels:not([hidden])")
    fake_catalog(page)
    open_list(page)
    box = row(page, 101).locator("td").nth(1).bounding_box()
    row(page, 101).locator("td").nth(1).dispatch_event("touchstart", {"touches": [{"identifier": 1, "clientX": box["x"] + 20, "clientY": box["y"] + 10}]})
    page.wait_for_timeout(800)
    assert page.is_visible("#vl-menu") and "sheet" in page.get_attribute("#vl-menu", "class")
    assert page.evaluate("[...document.querySelectorAll('.fm-sheetbg')].some((b) => !b.hidden)")  # 뒤를 덮는 막
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.click('#vl-menu button[data-action="pick"]')
    until(page, "document.querySelector('#vl-body tr[data-video=\"101\"] input[type=checkbox]').checked")
    assert page.errors == []
    ctx.close()
