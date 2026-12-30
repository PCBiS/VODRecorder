"""실제 허브와 물린 플랫폼 앱으로 허브 첫 화면의 최근 녹화와 다운로드 모두 멈춤·이어서를 한 번 밟는다."""

from __future__ import annotations

from typing import Any

from test_hub_forward_browser import PLATFORM, PREFIX, live_hub_platform  # noqa: F401  (fixture)
from test_hub_screens import _until, enable_from_settings
from test_hub_settings_browser import screen  # noqa: F401  (fixture)


def paused(page: Any) -> bool:
    return page.evaluate(f"rawApi('GET', '{PREFIX}/api/replay/status').then((d) => d.admission.paused)")


def test_hub_home_reads_and_pauses_a_real_platform(screen: Any) -> None:  # noqa: F811
    _hub, platform, page = screen
    engine = platform.app.state.state_client.engine
    engine.store.create_session(channel_id="c" * 32, platform=PLATFORM, title="실제 녹화",
                                started_at="2026-01-02T03:04:00.000+00:00", ended_at="2026-01-02T03:05:05.000+00:00")
    row = page.locator(f'.hub-row[data-platform="{PLATFORM}"]')
    enable_from_settings(page, PLATFORM)
    row.locator(".hub-recent li").first.wait_for()
    assert row.locator(".hub-recent-title").all_inner_texts() == ["실제 녹화"]
    assert row.locator(".hub-recent-len").inner_text() == "0:01:05"
    page.locator("#hub-downloads").wait_for()

    assert paused(page) is False
    page.click("#hub-pause-all")
    _until(page, "document.querySelectorAll('#hub-download-result li').length === 1")
    assert page.locator("#hub-download-result li").inner_text() == f"{PLATFORM}: 멈췄습니다"
    assert paused(page) is True
    page.click("#hub-resume-all")
    page.locator(".inline-confirm").get_by_text("모두 이어서").click()
    _until(page, "document.getElementById('hub-download-result').textContent.includes('이어서 받습니다')")
    assert paused(page) is False

    row.get_by_role("link", name="기록").click()
    page.wait_for_selector("#view-history:not([hidden])")
    assert page.url == f"{_hub.url}{PREFIX}/#history"
