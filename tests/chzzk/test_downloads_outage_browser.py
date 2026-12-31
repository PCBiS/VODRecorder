"""실제 화면과 실제 서버로 일시정지 → 회선 단절 → 재개 → 회복, 전체 정지 중 하나만 받기를 눌러 본다."""

import os
from pathlib import Path

from replay_fake import FakeVod
from test_replay import DASH, vod_media  # noqa: F401
from test_replay_outage import Line
from test_replay_pause import FILE_Q
from test_settings_tabs import browser_site, open_page, until  # noqa: F401

SHOTS = os.environ.get("DLUI_SHOTS")


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def call(page, method, path, body=None):
    return page.evaluate("""async ([method, path, body]) => {
      const csrf = (await (await fetch('/api/session')).json()).csrf;
      const r = await fetch(path, { method, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: body ? JSON.stringify(body) : undefined });
      return [r.status, await r.json()];
    }""", [method, path, body])


def job(page, ident):
    return call(page, "GET", f"/api/replay/jobs/{ident}")[1]


def wait_for(page, check, what, timeout=40):
    for _ in range(timeout * 5):
        if value := check():
            return value
        page.wait_for_timeout(200)
    raise AssertionError(what)


def row(ident):
    return f'#jobs-body tr[data-job="{ident}"]'


def test_pause_outage_resume_and_solo_through_the_screen(browser_site, server, vod_media):  # noqa: F811
    fake = FakeVod(server, vod_media)
    line = Line(fake)
    page = open_page(browser_site, width=1149)
    page.set_viewport_size({"width": 1149, "height": 900})
    try:
        call(page, "PATCH", "/api/settings", {"replay_connections": 4})
        fake.delay = 0.3
        analysis = call(page, "POST", "/api/replay/analyze", {"urls": [DASH]})[1]["id"]
        wait_for(page, lambda: call(page, "GET", f"/api/replay/analyses/{analysis}")[1]["status"] == "completed", "분석")
        ids = []
        for i in range(4):
            status, made = call(page, "POST", "/api/replay/jobs", {"analysis_id": analysis, "key": f"browser-out-{i:04d}", "confirm": True,
                                                                   "items": [{"url": DASH, "quality": FILE_Q}]})
            assert status == 200, made
            ids.append(made["jobs"][0]["id"])
        first, second, third, fourth = ids
        page.goto(browser_site["url"] + "/#replay/jobs")
        page.wait_for_selector("#replay-now-pause:visible")
        wait_for(page, lambda: (job(page, first)["downloaded_bytes"] or 0) > 250_000, "받는 중")
        page.wait_for_timeout(1500)
        assert page.get_attribute("#jobs-body tr.job-row", "data-job") == first  # 받는 작업이 표의 맨 위다
        shot(page, "e2e-1-running")

        fake.delay = 3  # 뒤의 작업이 전체 일시정지를 누르기 전에 다 받지 않게 한다
        page.click("#replay-now-pause")
        wait_for(page, lambda: job(page, first)["status"] == "paused", "일시정지")
        have = job(page, first)["partial_bytes"]
        assert have > 0
        wait_for(page, lambda: job(page, second)["status"] == "running", "다음 작업이 이어서 시작")
        page.click("#replay-pause-all")  # 뒤의 작업도 세운다
        until(page, "document.getElementById('replay-pause-all').getAttribute('aria-pressed') === 'true'")
        wait_for(page, lambda: job(page, second)["status"] == "paused", "전체 일시정지")
        until(page, "document.getElementById('replay-now-title').textContent === '멈춘 작업'")
        page.wait_for_selector(row(first) + ' [data-action="resume"]')
        shot(page, "e2e-2-paused")

        line.cut()
        page.wait_for_timeout(1500)
        assert job(page, first)["status"] == "paused" and job(page, first)["partial_bytes"] == have
        page.click(row(first) + ' [data-action="resume"]')  # 단절 중에 하나만 고른다
        wait_for(page, lambda: job(page, first)["pause_reason"] == "network", "회선 대기")
        asked, hits = line.asked, line.hits
        assert asked > 0
        page.wait_for_timeout(4000)
        assert line.asked == asked  # 전체 정지 중에 고른 작업도 간격을 두고 다시 시도한다
        assert job(page, first)["partial_bytes"] == have and job(page, second)["status"] != "failed"
        until(page, "document.getElementById('replay-now-note').textContent.includes('다시 시도')")
        banner = page.inner_text("#replay-admission")
        assert "고른 1개만" in banner and "외부 회선에 연결하지 못했습니다" in banner, banner
        assert page.inner_text(row(first) + " .badge") == "회선 대기"
        assert page.is_visible("#replay-now-pause") and page.is_visible("#replay-now-resume")
        shot(page, "e2e-3-outage")

        line.restore()
        fake.delay = 0
        page.click("#replay-now-resume")
        done = wait_for(page, lambda: (j := job(page, first))["status"] == "completed" and j, "이어받아 완료", timeout=15)  # 자동 재시도(30초)가 아니라 재개로 바로 잇는다
        assert "이어받습니다" in done["resume_note"]

        page.wait_for_selector(row(third) + ' [data-action="resume"]')
        page.click(row(third) + ' [data-action="resume"]')
        wait_for(page, lambda: job(page, third)["status"] == "completed", "고른 작업만 완료")
        page.wait_for_timeout(1500)
        assert job(page, fourth)["status"] in ("queued", "paused") and job(page, second)["status"] in ("queued", "paused")
        shot(page, "e2e-4-solo-done")
        assert not page.errors, page.errors
    finally:
        line.restore()
