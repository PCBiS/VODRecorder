"""좁은 화면(641~945px)의 상단 탭 줄 접근성.

확장을 여러 개 켜 탭이 길어져도 모든 탭을 스크롤해 누를 수 있고, 고른 탭이 보이는 곳으로 오며,
가려진 탭이 있을 때만 표시가 나온다. 공개되는 시험이므로 확장 이름은 가짜 긴 탭으로 대신한다.
"""

from test_settings_tabs import browser_site, open_page  # noqa: F401  (fixture)

WIDTHS = (641, 700, 750, 800, 900, 945)
FAKE_EXT_TABS = ("다운로드", "채팅", "X.X.X.X.X.X.X.X")


def _inject_fake_tabs(page):
    """기록 탭 뒤에 가짜 확장 탭을 끼워 넣어 확장을 모두 켠 폭을 만든다.

    진짜 확장 탭은 지우지 않고 탭 줄 밖의 숨긴 칸으로 옮긴다. 확장의 화면 스크립트는 늦게 온 응답으로도 자기 탭의
    제목·배지에 글을 쓰므로, 지워 버리면 응답이 늦은 날에만 없는 요소에 쓰는 페이지 오류가 난다(화면은 탭을 지우지 않는다).
    """
    page.evaluate("""(labels) => {
      const nav = document.querySelector('.topbar .tabs');
      const aside = document.createElement('div');
      aside.hidden = true;
      document.body.append(aside);
      for (const tab of [...nav.querySelectorAll('.tab')]) {
        if (!['channels', 'history', 'files', 'cookies', 'logs', 'settings'].includes(tab.dataset.view)) aside.append(tab);
      }
      const files = nav.querySelector('.tab[data-view="files"]');
      for (const [i, label] of labels.entries()) {
        const b = document.createElement('button');
        b.className = 'tab';
        b.type = 'button';
        b.setAttribute('role', 'tab');
        b.dataset.view = `fake-${i}`;
        b.textContent = label;
        nav.insertBefore(b, files);
      }
      window.dispatchEvent(new Event('resize'));
    }""", list(FAKE_EXT_TABS))


def _check_tabs(page, width, height=750):
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_timeout(60)
    return page.evaluate("""() => {
      const nav = document.querySelector('.topbar .tabs');
      const wrap = nav.parentElement;
      const prev = wrap.querySelector('.tabs-scroll.prev');
      const next = wrap.querySelector('.tabs-scroll.next');
      const bar = document.querySelector('.topbar');
      const scrollOverflowX = document.documentElement.scrollWidth > window.innerWidth;
      const tabsOverflow = nav.scrollWidth > wrap.clientWidth + 1;
      const barRect = bar.getBoundingClientRect();
      const who = bar.querySelector('.who').getBoundingClientRect();
      const wrapRect = wrap.getBoundingClientRect();
      nav.scrollLeft = 0;
      nav.dispatchEvent(new Event('scroll'));
      const prevAtStart = Boolean(prev && !prev.hidden);
      const nextAtStart = Boolean(next && !next.hidden);
      const tabs = [...nav.querySelectorAll('.tab')].map((el) => {
        el.scrollIntoView({ inline: 'nearest', block: 'nearest' });
        nav.dispatchEvent(new Event('scroll'));
        el.scrollIntoView({ inline: 'nearest', block: 'nearest' });
        const r = el.getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const hit = document.elementFromPoint(cx, cy);
        return {
          view: el.dataset.view,
          text: el.textContent,
          hitOk: Boolean(hit && el.contains(hit)),
          hitTag: hit ? (hit.id || hit.className || hit.tagName) : null,
        };
      });
      const maxScroll = Math.max(0, nav.scrollWidth - nav.clientWidth);
      nav.scrollLeft = maxScroll;
      nav.dispatchEvent(new Event('scroll'));
      const prevAtEnd = Boolean(prev && !prev.hidden);
      const nextAtEnd = Boolean(next && !next.hidden);
      nav.scrollLeft = 0;
      nav.dispatchEvent(new Event('scroll'));
      return {
        scrollOverflowX,
        tabsOverflow,
        barHeight: Math.round(barRect.height),
        wrapRight: Math.round(wrapRect.right),
        whoLeft: Math.round(who.left),
        scrollWidth: Math.round(nav.scrollWidth),
        wrapWidth: Math.round(wrap.clientWidth),
        prevAtStart,
        nextAtStart,
        prevAtEnd,
        nextAtEnd,
        tabs,
      };
    }""")


def test_narrow_topbar_all_tabs_clickable_and_overflow_hints(browser_site):
    """641·700·750·800·900·945에서 가짜 긴 탭을 넣어도 모든 탭이 눌리고, 가로 넘침이 없고, 넘칠 때만 표시가 나온다."""
    page = open_page(browser_site, width=1280)
    page.wait_for_selector(".topbar .tab")
    _inject_fake_tabs(page)
    for w in WIDTHS:
        res = _check_tabs(page, w, 940 if w == 945 else 750)
        assert not res["scrollOverflowX"], (w, res)
        assert res["barHeight"] <= 56, (w, res)
        assert res["wrapRight"] <= res["whoLeft"] + 1, (w, res)
        bad = [t for t in res["tabs"] if not t["hitOk"]]
        assert not bad, (w, bad, res)
        if res["tabsOverflow"]:
            assert res["nextAtStart"] and not res["prevAtStart"], (w, res)
            assert res["prevAtEnd"] and not res["nextAtEnd"], (w, res)
        else:
            assert not res["prevAtStart"] and not res["nextAtStart"], (w, res)
    assert page.errors == []


def test_narrow_topbar_scroll_buttons_and_active_tab_follows_hash(browser_site):
    """750px에서 좌우 단추로 탭 줄이 움직이고, 주소로 고른 탭이 가려지지 않는 자리로 온다."""
    page = open_page(browser_site, width=750)
    page.wait_for_selector(".topbar .tab")
    _inject_fake_tabs(page)
    page.wait_for_timeout(60)

    assert page.is_visible(".tabs-scroll.next") and not page.is_visible(".tabs-scroll.prev")
    before = page.evaluate("document.querySelector('.topbar .tabs').scrollLeft")
    page.click(".tabs-scroll.next")
    page.wait_for_timeout(300)
    after = page.evaluate("document.querySelector('.topbar .tabs').scrollLeft")
    assert after > before, (before, after)

    # 주소로 설정 탭을 열면 탭 줄이 끝까지 옮겨져 설정 탭의 가운데가 눌린다
    page.evaluate("location.hash = '#settings'")
    page.wait_for_selector("#view-settings:not([hidden])")
    page.wait_for_timeout(60)
    info = page.evaluate("""() => {
      const nav = document.querySelector('.topbar .tabs');
      const tab = nav.querySelector('.tab[data-view="settings"]');
      const nr = nav.getBoundingClientRect();
      const tr = tab.getBoundingClientRect();
      const hit = document.elementFromPoint(tr.left + tr.width / 2, tr.top + tr.height / 2);
      return { leftOk: tr.left >= nr.left - 1, rightOk: tr.right <= nr.right + 1, hitOk: Boolean(hit && tab.contains(hit)) };
    }""")
    assert info == {"leftOk": True, "rightOk": True, "hitOk": True}, info

    # 넓은 창에서 고른 끝 탭도 창을 줄이면 가려지지 않는 자리로 온다
    page.set_viewport_size({"width": 1300, "height": 750})
    page.wait_for_timeout(60)
    page.set_viewport_size({"width": 750, "height": 750})
    page.wait_for_timeout(100)
    assert page.evaluate("""() => {
      const nr = document.querySelector('.topbar .tabs').getBoundingClientRect();
      const tr = document.querySelector('.topbar .tab[data-view="settings"]').getBoundingClientRect();
      return tr.left >= nr.left - 1 && tr.right <= nr.right + 1;
    }""")

    # 다시 채널 탭으로 돌아가면 처음으로 스크롤된다
    page.evaluate("location.hash = '#channels'")
    page.wait_for_selector("#view-channels:not([hidden])")
    page.wait_for_timeout(60)
    assert page.evaluate("document.querySelector('.topbar .tabs').scrollLeft") == 0
    assert page.errors == []


def test_mobile_and_desktop_topbar_unchanged(browser_site):
    """640px 이하 휴대폰 배치는 좌우 단추를 숨기고, 넘치지 않는 945×940에서도 단추를 숨긴다."""
    page = open_page(browser_site, width=945)
    page.set_viewport_size({"width": 945, "height": 940})
    page.wait_for_timeout(60)
    assert page.locator(".topbar").bounding_box()["height"] <= 56
    assert not page.is_visible(".tabs-scroll.prev") and not page.is_visible(".tabs-scroll.next")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    _inject_fake_tabs(page)
    for w in (640, 390):
        page.set_viewport_size({"width": w, "height": 844})
        page.wait_for_timeout(60)
        assert not page.is_visible(".tabs-scroll.prev") and not page.is_visible(".tabs-scroll.next")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.errors == []
