"""0.3.0-r5 남은 긴 화면 6개(녹화 3·계정 3·정보 2·쿠키·로그·기록) 및 기정비 화면 회귀 Playwright 시험."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_settings_tabs import browser_site, open_page, until  # noqa: F401

CH = "9f" * 16
CH2 = "8e" * 16
VIEWPORTS = ((945, 940), (1265, 1300), (1905, 940), (750, 750))


def prepare_r5(h):
    h.store.set_extra({
        "ext:enabled": ["downloads", "replay", "clips", "youtube_video", "cime_media"],
    })
    h.store.set_platform_enabled("youtube", True)
    h.store.set_platform_enabled("cime", True)
    h.store.set_settings({"fm_enabled": True})
    h.add_channel(CH, "모으는채널", output_dir="ch1", auto_record=True, platform="chzzk")
    h.add_channel(CH2, "둘째채널", output_dir="ch2", auto_record=True, platform="chzzk")
    now = datetime.now(timezone.utc)
    for i in range(25):
        start = now - timedelta(hours=36 - i)
        sid = h.store.create_session(
            channel_id=CH if i % 2 == 0 else CH2,
            live_id=f"L{1000 + i}",
            title=f"긴 녹화 목록 시험 방송 {i + 1}",
            started_at=start.isoformat(),
        )
        h.store.update_session(
            sid,
            ended_at=(start + timedelta(minutes=35)).isoformat(),
            end_reason="broadcast_end",
            bytes=1024 * 1024 * (10 + i),
        )


def _measure(page):
    return page.evaluate("""() => ({
      innerW: window.innerWidth, innerH: window.innerHeight,
      scrollW: document.documentElement.scrollWidth,
      scrollH: document.documentElement.scrollHeight,
    })""")


@pytest.mark.parametrize("browser_site", [prepare_r5], indirect=True)
def test_r5_six_screens_four_viewports_and_regression(browser_site):
    log = logging.getLogger("live_recorder.web")
    for i in range(250):
        log.info("r5 로그 스크롤 시험 줄 %s", i, extra={"event": "r5_layout"})
    for i in range(10):
        browser_site["app"].state.keys.create(f"r5key-{i:02d}", "view", "none")

    page = open_page(browser_site, width=945)

    target_routes = [
        ("settings/record", "#settings/record", "#rspanel-main:not([hidden])", None),
        ("settings/record/merge", "#settings/record/merge", "#rspanel-merge:not([hidden])", None),
        ("settings/record/name", "#settings/record/name", "#rspanel-name:not([hidden])",
         "document.querySelectorAll('#token-rows .token-row').length === 11"),
        ("settings/account", "#settings/account", "#akpanel-main:not([hidden])", None),
        ("settings/account/password", "#settings/account/password", "#akpanel-password:not([hidden])", None),
        ("settings/account/keys", "#settings/account/keys", "#akpanel-keys:not([hidden])",
         "document.querySelectorAll('#apikeys-table tbody tr').length >= 10"),
        ("settings/about", "#settings/about", "#abspanel-main:not([hidden])",
         "document.querySelectorAll('#about-list .about-col').length === 2"),
        ("settings/about/export", "#settings/about/export", "#abspanel-export:not([hidden])", None),
        ("cookies", "#cookies", "#view-cookies:not([hidden])",
         "document.getElementById('cookie-title').textContent.includes('쿠키')"),
        ("logs", "#logs", "#view-logs:not([hidden])",
         "document.querySelectorAll('#logs-body .logline').length >= 200"),
        ("history", "#history", "#view-history:not([hidden])",
         "document.querySelectorAll('#session-list .srow').length >= 25"),
    ]

    measured = []
    for name, h, sel, ready in target_routes:
        for vw, vh in VIEWPORTS:
            page.set_viewport_size({"width": vw, "height": vh})
            page.goto(browser_site["url"] + "/" + h)
            page.wait_for_selector(sel)
            if ready:
                until(page, ready, timeout=15)
            page.wait_for_timeout(80)
            m = _measure(page)
            measured.append({"route": name, "viewport": f"{vw}x{vh}", **m})
            assert m["scrollW"] <= m["innerW"] + 1, (name, vw, vh, m)
            if (vw, vh) == (945, 940):
                assert m["scrollH"] <= m["innerH"] + 1, (name, vw, vh, m)

    # 쿠키 화면: 플랫폼 고르기(cookie-platform-field) 보임 + 유튜브 전환, 900px 이상 2열 / 900px 미만 위아래
    page.set_viewport_size({"width": 945, "height": 940})
    page.goto(browser_site["url"] + "/#cookies")
    page.wait_for_selector("#view-cookies:not([hidden])")
    assert page.is_visible("#cookie-platform-field")
    cookies_2col = page.evaluate("""() => {
      const a = document.querySelector('.cookies-grid > .panel').getBoundingClientRect();
      const b = document.getElementById('cookie-upload-form').getBoundingClientRect();
      return { ax: a.x, ay: a.y, bx: b.x, by: b.y };
    }""")
    assert cookies_2col["bx"] > cookies_2col["ax"] and abs(cookies_2col["by"] - cookies_2col["ay"]) <= 2, cookies_2col
    page.select_option("#cookie-platform", "youtube")
    until(page, "document.getElementById('cookie-title').textContent.includes('유튜브')")
    yt_m = _measure(page)
    measured.append({"route": "cookies(youtube)", "viewport": "945x940", **yt_m})
    assert yt_m["scrollW"] <= yt_m["innerW"] + 1 and yt_m["scrollH"] <= yt_m["innerH"] + 1, yt_m

    page.set_viewport_size({"width": 750, "height": 750})
    cookies_1col = page.evaluate("""() => {
      const a = document.querySelector('.cookies-grid > .panel').getBoundingClientRect();
      const b = document.getElementById('cookie-upload-form').getBoundingClientRect();
      return { ay: a.y, ah: a.height, by: b.y };
    }""")
    assert cookies_1col["by"] >= cookies_1col["ay"] + cookies_1col["ah"], cookies_1col

    # 945×940 세부 동작 검증: 정보 2열·서브탭 뒤로 가기, 로그 거르기 <= 2줄 & 칸 안 스크롤, 기록 칸 안 스크롤
    page.set_viewport_size({"width": 945, "height": 940})
    page.goto(browser_site["url"] + "/#settings/about")
    page.wait_for_selector("#abspanel-main:not([hidden])")
    until(page, "document.querySelectorAll('#about-list .about-col').length === 2")
    about_cols = page.evaluate("""() => {
      const [c1, c2] = [...document.querySelectorAll('#about-list .about-col')].map(c => c.getBoundingClientRect());
      return { x1: c1.x, y1: c1.y, x2: c2.x, y2: c2.y };
    }""")
    assert about_cols["x2"] > about_cols["x1"] and abs(about_cols["y2"] - about_cols["y1"]) <= 2, about_cols
    page.focus("#abstab-main")
    page.keyboard.press("ArrowRight")
    page.wait_for_selector("#abspanel-export:not([hidden])")
    assert page.evaluate("location.hash") == "#settings/about/export"
    page.go_back()
    page.wait_for_selector("#abspanel-main:not([hidden])")
    assert page.evaluate("location.hash") == "#settings/about"

    page.goto(browser_site["url"] + "/#logs")
    page.wait_for_selector("#view-logs:not([hidden])")
    until(page, "document.querySelectorAll('#logs-body .logline').length >= 200")
    logs_info = page.evaluate("""() => {
      const items = [...document.querySelectorAll('#logs-filter .logs-filter > *')];
      const tops = [];
      for (const el of items) {
        const t = Math.round(el.getBoundingClientRect().top);
        if (!tops.some(y => Math.abs(y - t) <= 4)) tops.push(t);
      }
      const box = document.getElementById('logs-body');
      return { rows: tops.length, overflows: box.scrollHeight > box.clientHeight };
    }""")
    assert logs_info["rows"] <= 2 and logs_info["overflows"], logs_info

    page.goto(browser_site["url"] + "/#history")
    page.wait_for_selector("#view-history:not([hidden])")
    until(page, "document.querySelectorAll('#session-list .srow').length >= 25")
    hist_info = page.evaluate("""() => {
      const list = document.getElementById('session-list');
      const tl = document.querySelector('#view-history .timeline-panel');
      return {
        listOverflows: list.scrollHeight > list.clientHeight,
        tlNoScroll: tl.scrollHeight <= tl.clientHeight + 1,
      };
    }""")
    assert hist_info["listOverflows"] and hist_info["tlNoScroll"], hist_info

    # 이미 맞춘 화면 945×940 회귀 단언 (채널, 파일, 설정 알림·일반 6개; 시청 계열은 test_watch_layout.py에서 단언)
    regression_routes = [
        ("channels", "#channels", "#view-channels:not([hidden])"),
        ("files", "#files", "#view-files:not([hidden])"),
        ("settings/notify", "#settings/notify", "#spanel-notify:not([hidden])"),
        ("settings/general", "#settings/general", "#gspanel-main:not([hidden])"),
        ("settings/general/platform", "#settings/general/platform", "#gspanel-platform:not([hidden])"),
        ("settings/general/common", "#settings/general/common", "#gspanel-common:not([hidden])"),
        ("settings/general/chzzk", "#settings/general/chzzk", "#gspanel-chzzk:not([hidden])"),
        ("settings/general/youtube", "#settings/general/youtube", "#gspanel-youtube:not([hidden])"),
        ("settings/general/cime", "#settings/general/cime", "#gspanel-cime:not([hidden])"),
    ]
    for name, h, sel in regression_routes:
        page.goto(browser_site["url"] + "/" + h)
        page.wait_for_selector(sel)
        page.wait_for_timeout(80)
        m = _measure(page)
        measured.append({"route": name, "viewport": "945x940", **m})
        assert m["scrollW"] <= m["innerW"] + 1, (name, m)
        assert m["scrollH"] <= m["innerH"] + 1, (name, m)

    out_path = os.environ.get("LR_R5_MEASURE_OUT")
    if out_path:
        Path(out_path).write_text(json.dumps(measured, ensure_ascii=False, indent=2), encoding="utf-8")
    assert page.errors == []


def test_fragment_keep_days_zero_and_ten_year_confirm(browser_site):
    """조각 보관 기간: 0(무제한)은 그대로 저장, 3650일을 넘으면 페이지 안 확인 줄로 묻고 취소하면 저장하지 않는다."""
    store = browser_site["store"]
    page = open_page(browser_site, width=945)
    page.goto(browser_site["url"] + "/#settings/record/merge")
    page.wait_for_selector("input[name=merge_fragment_delete_days]")
    page.evaluate("window.__dlg = 0; window.confirm = () => { window.__dlg++; return true; }; 0")  # 식의 끝을 함수가 아닌 값으로(Playwright가 함수 결과를 실행하지 않게)
    page.fill("input[name=merge_fragment_delete_days]", "0")
    page.click("#settings-form button[type=submit]")
    until(page, "true")
    for _ in range(50):
        if store.get_settings().merge_fragment_delete_days == 0:
            break
        page.wait_for_timeout(100)
    assert store.get_settings().merge_fragment_delete_days == 0
    until(page, "((document.querySelector('#toast')||{}).textContent||'').includes('저장했습니다')")  # 저장 응답이 칸을 다시 채운 뒤에 고친다
    page.fill("input[name=merge_fragment_delete_days]", "4000")
    page.click("#settings-form button[type=submit]")
    bar = page.locator("#settings-form .inline-confirm")
    bar.wait_for(state="visible")
    assert "10년" in bar.inner_text()
    bar.locator("button", has_text="취소").click()
    page.wait_for_timeout(300)
    assert store.get_settings().merge_fragment_delete_days == 0
    page.click("#settings-form button[type=submit]")
    bar.wait_for(state="visible")
    bar.locator("button", has_text="이대로 저장").click()
    for _ in range(50):
        if store.get_settings().merge_fragment_delete_days == 4000:
            break
        page.wait_for_timeout(100)
    assert store.get_settings().merge_fragment_delete_days == 4000
    assert page.evaluate("window.__dlg") == 0


@pytest.mark.parametrize("browser_site", [prepare_r5], indirect=True)
def test_settings_subtabs_keep_same_page_frame(browser_site):
    """높이를 채우는 탭(파일 이름 토큰 표·접근 키)도 넓은 창에서 다른 설정 탭과 같은 위치·폭이어야 한다."""
    for i in range(3):
        browser_site["app"].state.keys.create(f"frame-{i}", "view", "none")
    page = open_page(browser_site, width=1905)
    page.set_viewport_size({"width": 1905, "height": 940})
    frames = {}
    for route in ("settings/record", "settings/record/merge", "settings/record/name",
                  "settings/account", "settings/account/keys", "settings/general", "settings/about"):
        page.goto(browser_site["url"] + "/#" + route)
        page.wait_for_timeout(400)
        frames[route] = page.evaluate("""() => {
          const r = e => { const b = e.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.width)]; };
          return {main: r(document.querySelector('main')), tabsLeft: r(document.querySelector('#settings-tabs'))[0]};  // 탭 줄 폭은 고른 탭 굵기로 1px 달라질 수 있다
        }""")
    base = frames["settings/record"]
    for route, f in frames.items():
        assert f == base, (route, f, base)
