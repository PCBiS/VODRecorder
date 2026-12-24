"""다운로드 화면 개편: 안쪽 서브탭(채널 목록 | 주소로 받기 | 작업), 창 높이 채움, 표만 칸 안 스크롤.

큰 목록을 흉내 낸 가짜 응답을 쓴다: 채널 하나에 3년치 34달·983개, 한 달 최대 38개, 작업 72개(받는 중 1·대기 71).
- 다섯 창 크기(휴대폰 포함)에서 가로 넘침 없음, 945×940과 750×750에서 페이지 스크롤 없음(세 서브탭 모두)
- 영상 표·작업 표는 머리줄을 고정한 채 칸 안에서 스크롤한다
- #replay/list·url·jobs 주소, 뒤로 가기, 화살표 키
- 연도를 고르면 그 해 1~12월 단추가 한 줄에 나오고 영상 없는 달은 누를 수 없다
- 작업 줄은 한 줄이고, 눌러 펼치면 상세와 로그가 보인다. 대기 줄마다 "기다리는 이유"를 되풀이하지 않는다
- 채널 추가·지우기는 "채널 관리"를 눌러야 보인다
"""

import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from test_settings_tabs import browser_site, open_page, until  # noqa: F401 - 같은 시험 서버를 쓴다

CID = "0123456789abcdef0123456789abcdef"
VIEWPORTS = ((945, 940), (1265, 1300), (1905, 940), (750, 750), (390, 844))  # 마지막은 휴대폰(가로 넘침 없음)
NO_SCROLL = ((945, 940), (750, 750))
SHOTS = os.environ.get("DLUI_SHOTS")  # 주면 화면을 찍어 둔다(사람이 보는 용도)


def months():
    out = []
    for y in (2026, 2025, 2024):
        for m in range(12, 0, -1):
            if y == 2024 and m < 3:
                continue
            out.append({"month": f"{y}-{m:02d}", "count": 38 if (y, m) == (2026, 12) else 18 + (m * 7 + y) % 16})
    out.append({"month": "none", "count": 2})
    return out


MONTHS = months()
TOTAL = sum(m["count"] for m in MONTHS)
COLLECT = {"status": "done", "count": TOTAL, "checked_at": "2026-12-19T05:02:00+00:00", "status_label": "완료", "pages_done": 33, "total_pages": 33}


def videos_of(month, query=None):
    entry = next((m for m in MONTHS if m["month"] == month), None)
    if query:
        return [{"video_no": 9000 + i, "title": f"검색 결과 영상 {i}", "publish_date": f"2026-{12 - i // 5:02d}-01", "duration": 3600,
                 "video_type": "replay", "state": None, "thumbnail": None, "adult": False, "month": f"2026-{12 - i // 5:02d}",
                 "url": f"https://chzzk.naver.com/video/{9000 + i}"} for i in range(12)]
    if not entry:
        return []
    out = []
    for i in range(entry["count"]):
        day = 28 - (i * 27 // max(1, entry["count"]))
        no = abs(hash((month, i))) % 900000 + 100000
        out.append({"video_no": no, "title": f"{month} {day}일 다시보기 방송 제목이 조금 긴 경우 {i}", "duration": 3600 + i * 97,
                    "publish_date": None if month == "none" else f"{month}-{day:02d}", "video_type": "upload" if i % 9 == 0 else "replay",
                    "state": ("running" if i == 0 else "queued" if i < 20 else "downloaded" if i < 25 else "missing" if i == 25 else None)
                    if month == "2026-12" else None,
                    "thumbnail": None, "adult": i == 3, "month": None if month == "none" else month, "url": f"https://chzzk.naver.com/video/{no}"})
    return out


def job(i, status, **extra):
    base = {"id": f"job{i:03d}", "status": status, "kind": "video", "url": f"https://chzzk.naver.com/video/{500000 + i}",
            "title": f"작업 영상 {i} 제목이 아주 길어서 한 줄에 다 들어가지 않을 수도 있는 다시보기", "filename": None,
            "quality": "1080p", "quality_label": "1080p60", "section": None, "progress": None, "can_download": False, "attempt": 1}
    base.update(extra)
    return base


JOBS_ATTENTION = [job(0, "running", stage="downloading", progress=42.3, downloaded_bytes=3_300_000_000, total_bytes=7_900_000_000,
                     speed_bps=40_000_000, eta_seconds=6850, filename="[261218_200000] 채널 작업 영상 0.mp4")]
JOBS_ATTENTION += [job(i, "queued") for i in range(1, 71)]
# 시간대 밖에 재개해 차례를 기다리는 줄(대기 이유를 한 줄로 보인다)
JOBS_ATTENTION[2] = job(2, "paused", pause_reason="queue", resume_wait="window", partial_bytes=2_400_000_000, progress=30.5)
JOBS_ATTENTION += [job(71, "paused", pause_reason="window", partial_bytes=1_200_000_000, progress=12.0,
                       resume_note="12-19 03:00 시간대가 끝나 멈춤, 부분 파일 남김")]
JOBS_COMPLETED = [job(100 + i, "completed", progress=100, downloaded_bytes=6_800_000_000, can_download=True,
                      filename=f"[2612{i:02d}_200000] 채널 완료 영상 {i}.mp4") for i in range(8)]
COUNTS = {"attention": 72, "active": 72, "failed": 0, "completed": 8}
GATE = {"open": False, "reason": "window", "reason_label": "다운로드 시간대 밖", "next_open_at": "2026-12-20T00:00:00+00:00",
        "end_action": "finish", "paused": False}


def fake_replay(page):
    def reply(route, body):
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    def query(route):
        return {k: v[0] for k, v in parse_qs(urlparse(route.request.url).query).items()}

    page.route(re.compile(r".*/api/replay/status$"), lambda r: reply(r, {
        "enabled": True, "ready": True, "error": None, "folder": "replay", "connections": 4, "busy": True, "active": 72,
        "paused_jobs": 1, "admission": GATE}))
    page.route(re.compile(r".*/api/replay/channels$"), lambda r: reply(r, {
        "providers": [{"platform": "chzzk", "name": "치지직", "add_hint": "채널 주소", "video_types": True}],
        "channels": [{"platform": "chzzk", "platform_name": "치지직", "channel_id": CID, "name": "시험 채널", "recording": True,
                      "collect": COLLECT}]}))
    page.route(re.compile(rf".*/api/replay/channels/{CID}/collect\?.*"), lambda r: reply(r, {"ok": True}))

    def months_reply(route):
        t = query(route).get("type", "")
        rows = [dict(m, count=max(1, m["count"] - 3)) for m in MONTHS] if t == "replay" else MONTHS
        reply(route, {"months": rows, "collect": COLLECT})

    page.route(re.compile(rf".*/api/replay/channels/{CID}/months\?.*"), months_reply)

    def videos_reply(route):
        q = query(route)
        rows = videos_of(q.get("month"), q.get("q"))
        reply(route, {"videos": rows, "truncated": False, "limit": 200})

    page.route(re.compile(rf".*/api/replay/channels/{CID}/videos\?.*"), videos_reply)

    def jobs_reply(route):
        f = query(route).get("status")
        rows = JOBS_COMPLETED if f == "completed" else [] if f == "failed" else JOBS_ATTENTION
        reply(route, {"jobs": rows, "counts": COUNTS})

    page.route(re.compile(r".*/api/replay/jobs\?.*"), jobs_reply)
    page.route(re.compile(r".*/api/replay/jobs/[^/]+/logs.*"), lambda r: reply(r, {"logs": [
        {"seq": n, "at": "2026-12-19T05:20:00+00:00", "level": "info", "message": f"로그 줄 {n}"} for n in range(1, 31)]}))


def measure(page):
    return page.evaluate("""() => ({
      innerW: window.innerWidth, innerH: window.innerHeight,
      scrollW: document.documentElement.scrollWidth, scrollH: document.documentElement.scrollHeight,
    })""")


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def visible_pane(page):
    shown = [p for p in ("list", "url", "jobs") if page.is_visible(f"#replay-{p}-pane")]
    selected = [p for p in ("list", "url", "jobs") if page.get_attribute(f"#replay-mode-{p}", "aria-selected") == "true"]
    assert len(shown) == 1 and shown == selected, (shown, selected)
    return shown[0]


def open_replay(page, site, hash_="#replay"):
    fake_replay(page)
    page.goto(site["url"] + "/" + hash_)
    page.wait_for_selector("#view-replay:not([hidden])")
    until(page, "document.querySelectorAll('#vl-body tr[data-video]').length === 38")
    until(page, "document.querySelectorAll('#jobs-body tr.job-row').length === 72")


def test_three_panes_fit_window_and_scroll_inside(browser_site):
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site)
    assert visible_pane(page) == "list" and page.evaluate("location.hash") == "#replay/list"
    measured = []
    for pane in ("list", "url", "jobs"):
        page.click(f"#replay-mode-{pane}")
        assert visible_pane(page) == pane
        for vw, vh in VIEWPORTS:
            page.set_viewport_size({"width": vw, "height": vh})
            page.wait_for_timeout(80)
            m = measure(page)
            assert m["scrollW"] <= m["innerW"] + 1, (pane, vw, vh, m)
            if (vw, vh) in NO_SCROLL:
                assert m["scrollH"] <= m["innerH"] + 1, (pane, vw, vh, m)
            rows = page.evaluate("""(pane) => {
              const w = document.querySelector(`#replay-${pane}-pane .table-wrap`); if (!w) return null;
              const r = w.querySelector('tbody tr'); const h = w.querySelector('thead').getBoundingClientRect().height;
              const first = w.querySelector('tbody td:nth-child(2), tbody td.file');
              return { wrap: Math.round(w.clientHeight), rows: r ? Math.floor((w.clientHeight - h) / r.getBoundingClientRect().height) : 0,
                       nameW: Math.round((pane === 'jobs' ? w.querySelector('tbody td.file') : w.querySelector('tbody td:nth-child(2)')).getBoundingClientRect().width) };
            }""", pane)
            measured.append({"pane": pane, "viewport": f"{vw}x{vh}", **m, **(rows or {})})
            if rows and vw < 640:
                assert rows["nameW"] >= 150, (pane, rows)  # 휴대폰에서도 이름·제목 칸이 읽을 만한 너비다
            shot(page, f"{pane}-{vw}x{vh}")
        page.set_viewport_size({"width": 945, "height": 940})
    if SHOTS:
        (Path(SHOTS) / "measured.json").write_text(json.dumps(measured, ensure_ascii=False, indent=1))
    # 표만 칸 안에서 스크롤하고 머리줄은 고정이다. 945×940에서 영상 줄은 8줄 넘게, 작업 줄은 10줄 넘게 보인다
    for pane, wrap, rows in (("list", ".vl-wrap", "#vl-body tr"), ("jobs", ".jobs-wrap", "#jobs-body tr")):
        page.click(f"#replay-mode-{pane}")
        info = page.evaluate(f"""() => {{
          const w = document.querySelector('{wrap}'); const r = document.querySelector('{rows}');
          const th = w.querySelector('th');
          w.scrollTop = 400;
          return {{ sh: w.scrollHeight, ch: w.clientHeight, row: r.getBoundingClientRect().height,
                   thTop: th.getBoundingClientRect().top - w.getBoundingClientRect().top, pos: getComputedStyle(th).position }};
        }}""")
        assert info["sh"] > info["ch"] and info["pos"] == "sticky" and abs(info["thTop"]) <= 2, (pane, info)
        assert info["ch"] / info["row"] > (8 if pane == "list" else 10), (pane, info)
    assert not page.errors, page.errors


def test_hash_back_and_arrow_keys(browser_site):
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site, "#replay/jobs")
    assert visible_pane(page) == "jobs"  # 공급자를 받은 뒤에도 주소로 고른 칸을 덮지 않는다
    page.click("#replay-mode-url")
    assert visible_pane(page) == "url" and page.evaluate("location.hash") == "#replay/url"
    page.go_back()
    until(page, "!document.getElementById('replay-jobs-pane').hidden")
    assert visible_pane(page) == "jobs" and page.evaluate("location.hash") == "#replay/jobs"
    page.focus("#replay-mode-jobs")
    page.keyboard.press("ArrowRight")  # 끝에서 처음으로 돈다
    assert visible_pane(page) == "list" and page.evaluate("document.activeElement.id") == "replay-mode-list"
    page.keyboard.press("ArrowLeft")
    assert visible_pane(page) == "jobs"
    assert [page.get_attribute(f"#replay-mode-{p}", "tabindex") for p in ("list", "url", "jobs")] == ["-1", "-1", "0"]
    page.goto(browser_site["url"] + "/#channels")
    page.wait_for_selector("#view-channels:not([hidden])")
    page.goto(browser_site["url"] + "/#replay/url")
    page.wait_for_selector("#view-replay:not([hidden])")
    until(page, "!document.getElementById('replay-url-pane').hidden")
    assert visible_pane(page) == "url"
    assert not page.errors, page.errors


def test_year_and_month_chips(browser_site):
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site)
    chips = page.evaluate("[...document.querySelectorAll('#vl-month-chips .month-chip')].map(b => [b.textContent, b.disabled, b.getAttribute('aria-current')])")
    assert [c[0] for c in chips] == [f"{m}월" for m in range(1, 13)]  # 945에서는 "월"까지 보인다 and chips[11] == ["12월", False, "true"]
    assert page.inner_text("#vl-month-label") == "2026년 12월 · 38개"
    assert page.evaluate("[...document.getElementById('vl-year').options].map(o => o.value)") == ["2026", "2025", "2024", "none"]
    # 한 줄: 단추 12개의 위쪽이 같다
    tops = page.evaluate("[...document.querySelectorAll('#vl-month-chips .month-chip')].map(b => Math.round(b.getBoundingClientRect().top))")
    assert len(set(tops)) == 1, tops
    page.select_option("#vl-year", "2024")
    until(page, "document.getElementById('vl-month-label').textContent.startsWith('2024년 12월')")
    chips = page.evaluate("[...document.querySelectorAll('#vl-month-chips .month-chip')].map(b => b.disabled)")
    assert chips[:2] == [True, True] and not any(chips[2:])  # 2024년 1·2월은 영상이 없다
    page.click("#vl-month-chips .month-chip >> nth=2")
    until(page, "document.getElementById('vl-month-label').textContent.startsWith('2024년 3월')")
    page.click("#vl-month-next")  # 해 안에서 다음 달
    until(page, "document.getElementById('vl-month-label').textContent.startsWith('2024년 4월')")
    page.click("#vl-month-prev")
    page.click("#vl-month-prev")  # 가장 오래된 달 다음은 "날짜 없음"(목록 끝)
    until(page, "document.getElementById('vl-month-label').textContent.startsWith('날짜 없음')")
    assert page.evaluate("[...document.querySelectorAll('#vl-month-chips .month-chip')].map(b => b.textContent)") == ["날짜 없음"]
    assert page.input_value("#vl-year") == "none" and page.is_disabled("#vl-month-prev")
    page.click("#vl-month-next")  # 해를 넘어 돌아온다
    until(page, "document.getElementById('vl-month-label').textContent.startsWith('2024년 3월')")
    assert page.input_value("#vl-year") == "2024"
    # 검색하면 달 줄을 감추고, 지우면 돌아온다
    page.fill("#vl-search", "검색")
    until(page, "document.getElementById('vl-months').hidden && document.querySelectorAll('#vl-body tr.month-row').length > 0")
    page.fill("#vl-search", "")
    until(page, "!document.getElementById('vl-months').hidden")
    assert not page.errors, page.errors


def test_job_rows_expand_with_log_and_no_repeated_wait_reason(browser_site):
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site, "#replay/jobs")
    body = page.inner_text("#jobs-body")
    assert "기다리는 이유" not in body  # 위쪽 안내에 한 번만 있다
    assert "시간대 밖" in page.inner_text("#replay-admission")
    assert page.inner_text("#replay-jobs-count") == "72"
    heights = page.evaluate("[...document.querySelectorAll('#jobs-body tr.job-row')].slice(0, 20).map(r => Math.round(r.getBoundingClientRect().height))")
    assert max(heights) - min(heights) <= 2, heights  # 받는 중·대기·멈춤 줄이 같은 높이
    assert "멈춘 이유: 시간대 밖" in page.inner_text('#jobs-body tr[data-job="job071"]')
    # 재개 대기 줄은 짧게(상태 칸이 "재개 대기"), 945px에서 잘리지 않는다. 긴 문장은 펼친 상세에
    row002 = page.inner_text('#jobs-body tr[data-job="job002"]')
    assert "시간대 열리면 이어받음" in row002 and "풀리면 자동으로" not in row002, row002
    fit = page.evaluate("""() => {
      const n = document.querySelector('#jobs-body tr[data-job="job002"] .job-note');
      const probe = n.cloneNode(false); probe.textContent = '시간대 열리면 이어받음';
      probe.style.cssText = 'position:absolute;visibility:hidden;width:auto;max-width:none;white-space:nowrap';
      n.parentElement.append(probe); const w = probe.getBoundingClientRect().width; probe.remove();
      return { need: Math.ceil(w), have: Math.floor(n.clientWidth) };
    }""")
    assert fit["need"] <= fit["have"], fit  # 이유 부분은 잘리지 않는다
    page.click('#jobs-body tr[data-job="job002"] .job-toggle')
    page.wait_for_selector('#jobs-body tr[data-detail="job002"]')
    assert "시간대 밖 · 풀리면 자동으로 이어받습니다" in page.inner_text('#jobs-body tr[data-detail="job002"]')
    page.click('#jobs-body tr[data-job="job002"] .job-toggle')
    until(page, "!document.querySelector('#jobs-body tr.job-detail')")
    page.click('#jobs-body tr[data-job="job000"] .jq')  # 줄의 빈 곳을 눌러도 펼친다
    page.wait_for_selector('#jobs-body tr[data-detail="job000"]')
    until(page, "document.querySelector('#jobs-body .job-log').textContent.includes('로그 줄 30')")
    assert page.get_attribute('#jobs-body tr[data-job="job000"] .job-toggle', "aria-expanded") == "true"
    detail = page.inner_text('#jobs-body tr[data-detail="job000"]')
    assert "https://chzzk.naver.com/video/500000" in detail and "받는 중" in detail
    shot(page, "jobs-open-945x940")
    page.click('#jobs-body tr[data-job="job000"] .job-toggle')
    until(page, "!document.querySelector('#jobs-body tr.job-detail')")
    # 단추는 줄을 펼치지 않는다
    page.click("[data-filter=completed]")
    until(page, "document.querySelectorAll('#jobs-body tr.job-row').length === 8")
    assert page.locator('#jobs-body tr[data-job="job100"] a[aria-label="내려받기"]').count() == 1
    assert not page.errors, page.errors


def test_channel_manage_row(browser_site):
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site)
    assert not page.is_visible("#vl-remove") and not page.is_visible("#vl-add-input")
    page.click("#vl-manage")
    assert page.is_visible("#vl-remove") and page.is_visible("#vl-add-input")
    assert page.get_attribute("#vl-manage", "aria-expanded") == "true"
    assert page.evaluate("document.activeElement.id") == "vl-add-input"
    m = measure(page)
    assert m["scrollH"] <= m["innerH"] + 1, m  # 펼쳐도 표가 줄어들 뿐 페이지는 스크롤하지 않는다
    page.click("#vl-manage")
    assert not page.is_visible("#vl-remove")
    assert not page.errors, page.errors


def test_icon_buttons(browser_site):
    """작업 줄·영상 줄 단추는 아이콘만, 이름은 aria-label과 풍선 도움말. 재개는 재생(▶)이 아닌 이어받기 아이콘."""
    page = open_page(browser_site, width=945)
    open_replay(page, browser_site, "#replay/jobs")
    rows = {
        "job000": ["pause", "cancel"], "job001": ["pause", "cancel"], "job071": ["resume", "cancel"],
    }
    for job, actions in rows.items():
        got = page.eval_on_selector_all(f'#jobs-body tr[data-job="{job}"] .actions > *', "els => els.map(e => e.dataset.action)")
        assert got == actions, (job, got)
    btns = page.eval_on_selector_all("#jobs-body .actions .ico-btn", """els => els.map(e => ({ label: e.getAttribute('aria-label'), tip: e.dataset.tip,
        text: e.textContent.trim(), svg: !!e.querySelector('svg.dl-icon'), w: Math.round(e.getBoundingClientRect().width) }))""")
    assert btns and all(b["label"] and b["tip"] == b["label"] and b["text"] == "" and b["svg"] and 30 <= b["w"] <= 34 for b in btns), btns[:3]
    assert {b["label"] for b in btns} >= {"일시정지", "취소", "재개(이어받기)"}
    # 재개 아이콘은 끊긴 원(호) + 화살표다. 채운 삼각형(재생) 모양이 아니다
    resume = page.inner_html('#jobs-body tr[data-job="job071"] [data-action="resume"]')
    assert "a8.5 8.5" in resume and "M8 5.5v13" not in resume
    # 풍선 도움말은 마우스를 올리면 뜬다
    page.hover('#jobs-body tr[data-job="job001"] [data-action="cancel"]')
    tip = page.evaluate("""() => getComputedStyle(document.querySelector('#jobs-body tr[data-job="job001"] [data-action="cancel"]'), '::after').content""")
    assert "취소" in tip, tip
    # 전체 일시정지는 아이콘 + 글자, 눌린 상태에서는 재개 아이콘과 "전체 재개"
    assert page.inner_text("#replay-pause-all") == "전체 일시정지" and page.is_visible("#replay-pause-all .i-pause")
    assert not page.is_visible("#replay-pause-all .i-resume")
    page.evaluate("showAdmission({ admission: { open: false, reason: 'global', paused: true } })")
    assert page.inner_text("#replay-pause-all") == "전체 재개" and page.is_visible("#replay-pause-all .i-resume")
    # 영상 줄의 옵션도 아이콘, 선택 다운로드는 아이콘 + 글자
    page.click("#replay-mode-list")
    opt = page.locator("#vl-body tr[data-video] [data-action=options]").first
    assert opt.get_attribute("aria-label") == "화질·구간 정해서 받기" and opt.inner_text().strip() == ""
    assert page.inner_text("#vl-download").strip() == "선택 다운로드" and page.locator("#vl-download svg.dl-icon").count() == 1
    shot(page, "icons-list-945x940")
    page.click("#replay-mode-jobs")
    page.hover('#jobs-body tr[data-job="job071"] [data-action="resume"]')
    shot(page, "icons-jobs-945x940")
    assert not page.errors, page.errors
