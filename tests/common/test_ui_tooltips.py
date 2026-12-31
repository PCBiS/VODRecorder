"""채널 목록 게시 날짜 고정 모양과 말줄임 글자 풍선 도움말."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEBUI = ROOT / "live_recorder" / "webui"
CATALOG_JS = ROOT / "live_recorder" / "downloads" / "static" / "catalog.js"
APP_JS = WEBUI / "app.js"
STYLE_CSS = WEBUI / "style.css"
PW_WORK = Path(os.environ.get("LIVE_RECORDER_TEST_WORK", "/nonexistent"))


def _playwright(monkeypatch):
    libs = [PW_WORK / "syslibs/usr/lib/x86_64-linux-gnu", PW_WORK / "syslibs/lib/x86_64-linux-gnu"]
    libs = [p for p in libs if p.exists()]
    if libs:
        monkeypatch.setenv("LD_LIBRARY_PATH", ":".join(str(p) for p in libs))
    if (PW_WORK / "fonts.conf").exists():
        monkeypatch.setenv("FONTCONFIG_FILE", str(PW_WORK / "fonts.conf"))
    if PW_WORK.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PW_WORK / "pw-browsers"))
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("Playwright가 없다")
    return sync_playwright


def _slice_function(source: str, signature: str) -> str:
    start = source.index(signature)
    end = source.index("\n}\n", start) + 3
    return source[start:end]


def _extract_app_helpers() -> str:
    js = APP_JS.read_text(encoding="utf-8")
    el_fn = _slice_function(js, "function el(")
    hms_fn = _slice_function(js, "function hms(")
    fmt_start = js.index("const DISPLAY_DATE_SHAPES")
    fmt_end = js.index("\n}\n", js.index("function formatWhen(")) + 3
    tip_start = js.index("const AUTO_TITLE_ATTR")
    tip_end = js.index("\n}\n", js.index("function bindEllipsisTitles(")) + 3
    return "\n".join([
        "const $ = (id) => document.getElementById(id);",
        el_fn,
        hms_fn,
        js[fmt_start:fmt_end],
        js[tip_start:tip_end],
    ])


def _extract_video_row() -> str:
    js = CATALOG_JS.read_text(encoding="utf-8")
    states_start = js.index("const VL_STATES")
    states_end = js.index("};\n", states_start) + 3
    row_fn = _slice_function(js, "function videoRow(")
    return "\n".join([
        js[states_start:states_end],
        "const vl = { selected: new Map(), platform: 'chzzk', channel: 'ch' };",
        "const vlMenu = { bindRow() {} };",
        "const vlPick = (v) => v.video_no;",
        "const videoDate = (v) => v.publish_date || '';",
        "const toggleVideo = () => {};",
        "const renderVideos = () => {};",
        "const videoOptions = () => {};",
        "const iconButton = (id, label) => el('button', { type: 'button', title: label, 'aria-label': label });",
        row_fn,
    ])


def test_shared_app_js_and_css_settings():
    assert '<script src="/static/app.js"></script>' in (WEBUI / "hub.html").read_text(encoding="utf-8")
    assert '<script src="/static/app.js"></script>' in (WEBUI / "index.html").read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"const DISPLAY_DATE_SHAPES = (\[[^\]]+\]);", app_js)
    assert m and "YY/MM/DD" not in json.loads(m.group(1))
    assert '"YY/MM/DD"' in app_js and "bindEllipsisTitles();" in app_js
    assert "innerHTML" not in app_js[app_js.index("const AUTO_TITLE_ATTR"):app_js.index("function bindCommon(")]
    catalog_js = CATALOG_JS.read_text(encoding="utf-8")
    assert 'shapes: { date: "YY/MM/DD", time: "HH:MM" }' in catalog_js
    assert "title: fullDate || null" in catalog_js
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert ".vl-table .vd-col { width: 5.6rem; }" in css
    assert ".vl-table td.vd-cell { font-size: .82rem; }" in css


def test_publish_date_and_ellipsis_tooltips_in_browser(monkeypatch):
    sync_playwright = _playwright(monkeypatch)
    css = STYLE_CSS.read_text(encoding="utf-8")
    helpers = _extract_app_helpers()
    video_row_js = _extract_video_row()
    html = """<!doctype html><html lang="ko"><head><meta charset="utf-8"></head>
<body data-view="replay"><main><section id="view-replay">
<div class="replay-pane">
<div class="table-wrap vl-wrap">
<table class="table vl-table">
<thead><tr>
  <th class="check-col"></th>
  <th>영상</th>
  <th class="vd-col">게시 날짜</th>
  <th class="vl-col">길이</th>
  <th class="vt-col">종류</th>
  <th class="vs-col">상태</th>
  <th class="vo-col"></th>
</tr></thead>
<tbody id="vl-body"></tbody>
</table>
</div>
<div id="custom-wrap" title="바깥 도움말" style="width: 120px;">
  <div id="child-in-titled" style="width: 120px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">아주 아주 긴 제목이라 말줄임으로 잘리는 글자입니다</div>
</div>
<div id="self-titled" title="원래 도움말" style="width: 120px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">아주 아주 긴 제목이라 말줄임으로 잘리는 글자입니다</div>
<div id="html-text" style="width: 80px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;"></div>
</div>
</section></main></body></html>"""

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
        try:
            page = browser.new_page(viewport={"width": 945, "height": 940}, locale="ko-KR")
            page.set_content(html)
            page.add_style_tag(content=css)
            page.add_script_tag(content=helpers + "\n" + video_row_js + "\nbindEllipsisTitles();")

            # 기본 설정과 다른 모양으로 설정해 title이 설정을 따르고 칸은 YY/MM/DD 고정인지 본다
            info = page.evaluate("""() => {
                setDisplay({ date: "YYYY.MM.DD", time: "오전/오후 H:MM" });
                const body = document.getElementById("vl-body");
                const longRow = videoRow({
                    video_no: "1",
                    title: "아주 아주 긴 다시보기 제목이라 목록 폭을 넘어가 말줄임으로 잘리는 제목 테스트 문자열입니다",
                    publish_date: "2025-01-31 09:30:00",
                    duration: 3661,
                    video_type: "replay",
                    state: "downloaded",
                });
                const shortRow = videoRow({
                    video_no: "2",
                    title: "짧은 제목",
                    publish_date: "",
                    duration: 60,
                    video_type: "upload",
                    state: "missing",
                });
                body.append(longRow, shortRow);
                document.getElementById("html-text").textContent = "<b>태그가 들어가도 안전해야 하는 긴 글자입니다</b>";
                const th = document.querySelector(".vl-table th.vd-col");
                const td1 = longRow.children[2];
                const td2 = shortRow.children[2];
                const title1 = longRow.querySelector(".vl-video > div > div");
                const title2 = shortRow.querySelector(".vl-video > div > div");
                return {
                    td1Text: td1.textContent,
                    td1Title: td1.getAttribute("title"),
                    td1FontPx: parseFloat(getComputedStyle(td1).fontSize),
                    rootFontPx: parseFloat(getComputedStyle(document.documentElement).fontSize),
                    td1Clipped: td1.scrollWidth > td1.clientWidth,
                    td2Text: td2.textContent,
                    td2HasTitle: td2.hasAttribute("title"),
                    headerText: th.textContent,
                    headerClipped: th.scrollWidth > th.clientWidth,
                    title1Truncated: title1.scrollWidth > title1.clientWidth,
                    title2Truncated: title2.scrollWidth > title2.clientWidth,
                };
            }""")
            assert info["td1Text"] == "25/01/31"
            assert info["td1Title"] == "2025.01.31 오전 9:30"
            assert info["td1FontPx"] == pytest.approx(0.82 * info["rootFontPx"], abs=0.2)
            assert not info["td1Clipped"]
            assert info["td2Text"] == "" and not info["td2HasTitle"]
            assert info["headerText"] == "게시 날짜" and not info["headerClipped"]
            assert info["title1Truncated"] and not info["title2Truncated"]

            # 기준 창(945×940)과 하한(750×750) 모두에서 머리글 "게시 날짜"와 셀 "25/01/31"이 잘리지 않는다
            for vw, vh in ((945, 940), (750, 750)):
                page.set_viewport_size({"width": vw, "height": vh})
                dims = page.evaluate("""() => {
                    const measure = (el) => {
                        const r = document.createRange();
                        r.selectNodeContents(el);
                        const cs = getComputedStyle(el);
                        const padX = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight);
                        return {
                            scroll: el.scrollWidth,
                            client: el.clientWidth,
                            fontPx: parseFloat(cs.fontSize),
                            textW: r.getBoundingClientRect().width,
                            contentW: el.clientWidth - padX,
                        };
                    };
                    return {
                        th: measure(document.querySelector(".vl-table th.vd-col")),
                        td: measure(document.querySelector('tr[data-video="1"] td.vd-cell')),
                    };
                }""")
                assert dims["th"]["scroll"] <= dims["th"]["client"], (vw, vh, dims)
                assert dims["td"]["scroll"] <= dims["td"]["client"], (vw, vh, dims)
                assert dims["th"]["textW"] <= dims["th"]["contentW"], (vw, vh, dims)
                assert dims["td"]["textW"] <= dims["td"]["contentW"], (vw, vh, dims)

            # mouseover로 잘린 제목·안 잘린 제목·갱신·제거·원래 title 보호·HTML 문자열 처리를 확인한다
            page.evaluate("""() => {
                const fire = (el) => el.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
                const t1 = document.querySelector('tr[data-video="1"] .vl-video > div > div');
                const t2 = document.querySelector('tr[data-video="2"] .vl-video > div > div');
                const selfTitled = document.getElementById("self-titled");
                const childInTitled = document.getElementById("child-in-titled");
                const htmlText = document.getElementById("html-text");
                fire(t1);
                fire(t2);
                fire(selfTitled);
                fire(childInTitled);
                fire(htmlText);
                window.__res = {
                    t1Title: t1.getAttribute("title"),
                    t1Auto: t1.getAttribute("data-auto-title"),
                    t2HasTitle: t2.hasAttribute("title"),
                    selfTitle: selfTitled.getAttribute("title"),
                    selfAuto: selfTitled.hasAttribute("data-auto-title"),
                    childHasTitle: childInTitled.hasAttribute("title"),
                    wrapTitle: document.getElementById("custom-wrap").getAttribute("title"),
                    htmlTitle: htmlText.getAttribute("title"),
                    htmlBoldCount: htmlText.querySelectorAll("b").length,
                };
                // 글자가 바뀌어도 여전히 잘리면 title 갱신
                t1.textContent = "바뀐 뒤에도 아주 아주 긴 다시보기 제목이라 목록 폭을 넘어가 말줄임으로 잘리는 제목입니다";
                fire(t1);
                window.__res.t1Updated = t1.getAttribute("title");
                // 더는 잘리지 않으면 title과 data-auto-title 제거
                t1.textContent = "짧음";
                fire(t1);
                window.__res.t1ClearedTitle = t1.hasAttribute("title");
                window.__res.t1ClearedAuto = t1.hasAttribute("data-auto-title");
            }""")
            res = page.evaluate("window.__res")
            assert res["t1Title"] == "아주 아주 긴 다시보기 제목이라 목록 폭을 넘어가 말줄임으로 잘리는 제목 테스트 문자열입니다"
            assert res["t1Auto"] == res["t1Title"]
            assert not res["t2HasTitle"]
            assert res["selfTitle"] == "원래 도움말" and not res["selfAuto"]
            assert not res["childHasTitle"] and res["wrapTitle"] == "바깥 도움말"
            assert res["htmlTitle"] == "<b>태그가 들어가도 안전해야 하는 긴 글자입니다</b>" and res["htmlBoldCount"] == 0
            assert res["t1Updated"] == "바뀐 뒤에도 아주 아주 긴 다시보기 제목이라 목록 폭을 넘어가 말줄임으로 잘리는 제목입니다"
            assert not res["t1ClearedTitle"] and not res["t1ClearedAuto"]
        finally:
            browser.close()
