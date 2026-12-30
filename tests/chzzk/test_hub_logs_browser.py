"""실제 허브와 물린 플랫폼의 로그 화면을 브라우저로 확인한다."""

from __future__ import annotations

import json
from typing import Any

import pytest

from test_hub_forward_browser import live_hub_platform  # noqa: F401
from test_hub_settings_browser import PLATFORM, PREFIX, _until, fits, screen  # noqa: F401
from test_logview import rec, write


def put_logs(cfg, rows) -> None:
    cfg.instance_log_dir.mkdir(parents=True, exist_ok=True)
    write(cfg.instance_log_dir / cfg.log_filename, rows)


def test_hub_merges_filters_pages_and_updates_open_sources(screen: Any) -> None:  # noqa: F811
    hub, platform, page = screen
    put_logs(hub.cfg, [rec(i, msg=f"허브 줄 {i}", platform=PLATFORM) for i in range(205)])
    put_logs(platform.app.state.engine.cfg, [rec(i, msg=f"플랫폼 줄 {i}") for i in range(205)])
    hub.store.choose(PLATFORM, True)

    assert page.locator('.tab[data-view="logs"]').count() == 1
    page.click('.tab[data-view="logs"]')
    rows = page.locator("#logs-body .logline")
    page.wait_for_selector(f'#logs-body [data-source="{PLATFORM}"]')
    page.locator(f'#platform-tabs a[href="{PREFIX}/"]').wait_for()
    assert ("GET", f"{PREFIX}/api/sessions?limit=3") not in page.paths
    assert rows.count() == 398
    assert rows.last.locator(".lm").inner_text() == "플랫폼 줄 204"
    assert not page.locator("#logs-body .lm").get_by_text("허브 줄 0", exact=True).count()
    assert page.locator(f'#logs-body [data-source="{PLATFORM}"] .lso').first.inner_text()

    page.click("#logs-older")
    page.wait_for_selector('#logs-body .lm:text-is("허브 줄 0")')
    assert rows.count() == 410
    assert rows.first.locator(".lm").inner_text() == "허브 줄 0"
    fits(page, "logs")
    assert page.locator("#logs-body").evaluate("(n) => n.scrollHeight > n.clientHeight")

    page.select_option("#logs-source", PLATFORM)
    _until(page, """!document.querySelector('#logs-body [data-source="@hub"]')""")
    assert page.locator(f'#logs-body [data-source="{PLATFORM}"]').count() == 205
    page.select_option("#logs-source", "")
    page.wait_for_selector('#logs-body [data-source="@hub"]')

    failed = f"**{PREFIX}/api/logs?*"
    page.route(failed, lambda route: route.fulfill(status=503, json={"error": "응답이 없습니다"}))
    page.click("#logs-refresh")
    _until(page, 'document.getElementById("logs-status").textContent.includes("받지 못함")')
    assert page.locator("#logs-body .lm").get_by_text("허브 줄 204", exact=True).count() == 1
    assert not page.locator(f'#logs-body [data-source="{PLATFORM}"]').count()
    page.unroute(failed)

    def relabel(route: Any) -> None:
        reply = route.fetch()
        data = reply.json()
        for source in data["platforms"]:
            if source["id"] == PLATFORM:
                source["name"] = "시험 플랫폼"
        route.fulfill(response=reply, json=data)

    page.route("**/api/platforms", relabel)
    page.evaluate("newerLogs()")
    _until(page, 'Array.from(document.querySelector("#logs-source").options).some(o => o.text === "시험 플랫폼")')
    page.unroute("**/api/platforms")

    hub.store.choose(PLATFORM, False)
    page.evaluate("newerLogs()")
    _until(page, f'!Array.from(document.querySelector("#logs-source").options).some(o => o.value === "{PLATFORM}")')
    assert page.locator("#logs-body .lm").get_by_text("허브 줄 204", exact=True).count() == 1
    hub.store.choose(PLATFORM, True)
    page.evaluate("newerLogs()")
    page.wait_for_selector(f'#logs-body [data-source="{PLATFORM}"]')


@pytest.mark.parametrize("signal", ["reset", "more"])
def test_hub_log_poll_reloads_all_sources_after_rotation_or_overflow(screen: Any, signal: str) -> None:  # noqa: F811
    hub, platform, page = screen
    put_logs(hub.cfg, [rec(1, msg="허브 첫 줄")])
    put_logs(platform.app.state.engine.cfg, [rec(2, msg="플랫폼 첫 줄")])
    hub.store.choose(PLATFORM, True)
    assert page.locator('.tab[data-view="logs"]').count() == 1
    page.click('.tab[data-view="logs"]')
    page.wait_for_selector(f'#logs-body [data-source="{PLATFORM}"]')

    def answer(route: Any) -> None:
        if "after=" in route.request.url:
            route.fulfill(status=200, json={signal: True, "entries": []})
        else:
            route.continue_()

    page.route(f"**{PREFIX}/api/logs?*", answer)
    put_logs(hub.cfg, [rec(3, msg="허브 새 로그")])
    page.evaluate("newerLogs()")
    page.wait_for_selector('#logs-body .lm:text-is("허브 새 로그")')
    assert not page.locator('#logs-body .lm:text-is("허브 첫 줄")').count()


def test_hub_log_filter_discards_late_answers(screen: Any) -> None:  # noqa: F811
    hub, _platform, page = screen
    put_logs(hub.cfg, [rec(1, msg="지난 질의"), rec(2, msg="현재 질의")])
    assert page.locator('.tab[data-view="logs"]').count() == 1
    page.click('.tab[data-view="logs"]')
    page.wait_for_selector("#logs-body .logline")
    page.evaluate("""() => {
      const read = window.fetch;
      window.fetch = async (url, settings) => {
        const response = await read(url, settings);
        if (new URL(url, location.origin).searchParams.get("q") === "지난") {
          await new Promise(resolve => { window.releaseOldLog = resolve; });
        }
        return response;
      };
    }""")
    page.fill("#logs-q", "지난")
    _until(page, "typeof window.releaseOldLog === 'function'")
    page.fill("#logs-q", "현재")
    page.wait_for_selector('#logs-body .lm:text-is("현재 질의")')
    page.evaluate("window.releaseOldLog()")
    _until(page, 'document.querySelectorAll("#logs-body .logline").length === 1')
    assert page.locator("#logs-body .lm").all_inner_texts() == ["현재 질의"]


def test_hub_settings_downloads_a_log_bundle(screen: Any) -> None:  # noqa: F811
    import zipfile

    hub, platform, page = screen
    put_logs(hub.cfg, [rec(1, msg="허브 로그")])
    put_logs(platform.app.state.engine.cfg, [rec(2, msg="플랫폼 로그")])
    hub.store.choose(PLATFORM, True)
    page.click('.tab[data-view="settings"]')
    page.click("#stab-about")
    assert page.locator("#about-subtabs").count() == 1
    page.click("#abstab-export")
    page.select_option("#export-range", "all")
    with page.expect_download() as download:
        page.click("#export-button")
    with zipfile.ZipFile(download.value.path()) as archive:
        assert "허브 로그".encode() in archive.read("logs/hub.jsonl")
        assert archive.read(f"platforms/{PLATFORM}.zip").startswith(b"PK")
        assert archive.namelist()[-1] == "manifest.json"


def test_hub_logs_keeps_other_sources_when_a_successful_reply_is_unreadable(screen: Any) -> None:  # noqa: F811
    hub, platform, page = screen
    put_logs(hub.cfg, [rec(1, msg="허브 정상 로그")])
    put_logs(platform.app.state.engine.cfg, [rec(2, msg="플랫폼 로그")])
    hub.store.choose(PLATFORM, True)
    page.route(f"**{PREFIX}/api/logs?*", lambda route: route.fulfill(status=200, json={"entries": None}))
    page.click('.tab[data-view="logs"]')
    _until(page, '["에 읽음", "읽지 못했습니다"].some(s => document.getElementById("logs-note").textContent.includes(s))')
    assert "받지 못함" in page.locator("#logs-status").inner_text()
    assert page.locator("#logs-body .lm").all_inner_texts() == ["허브 정상 로그"]


def test_hub_logs_recover_a_source_that_failed_for_a_while(screen: Any) -> None:  # noqa: F811
    hub, platform, page = screen
    put_logs(hub.cfg, [rec(1, msg="허브 줄")])
    put_logs(platform.app.state.engine.cfg, [rec(i, msg=f"플랫폼 줄 {i}") for i in range(2, 4)])
    hub.store.choose(PLATFORM, True)
    page.click('.tab[data-view="logs"]')
    page.wait_for_selector(f'#logs-body [data-source="{PLATFORM}"]')
    texts = page.locator("#logs-body .lm")
    assert texts.all_inner_texts() == ["허브 줄", "플랫폼 줄 2", "플랫폼 줄 3"]
    url = f"**{PREFIX}/api/logs?*"
    missed = 'document.getElementById("logs-status").textContent.includes("받지 못함")'

    # 새 줄 조회 실패: 보던 줄은 남고, 다시 답하면 같은 자리부터 이어진다
    page.route(url, lambda route: route.fulfill(status=503, json={"error": "응답이 없습니다"}))
    page.evaluate("newerLogs()")
    _until(page, missed)
    assert texts.all_inner_texts() == ["허브 줄", "플랫폼 줄 2", "플랫폼 줄 3"]
    path = platform.app.state.engine.cfg.instance_log_dir / platform.app.state.engine.cfg.log_filename
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec(4, msg="플랫폼 줄 4"), ensure_ascii=False) + "\n")
    page.unroute(url)
    page.evaluate("newerLogs()")
    page.wait_for_selector('#logs-body .lm:text-is("플랫폼 줄 4")')
    _until(page, "!" + missed)
    assert texts.all_inner_texts() == ["허브 줄", "플랫폼 줄 2", "플랫폼 줄 3", "플랫폼 줄 4"]

    # 첫 쪽 실패: 다시 답하기 전에는 허브 줄만 두고, 답하면 그 출처까지 다시 읽는다
    page.route(url, lambda route: route.fulfill(status=503, json={"error": "응답이 없습니다"}))
    page.click("#logs-refresh")
    _until(page, missed)
    page.evaluate("newerLogs()")
    assert texts.all_inner_texts() == ["허브 줄"]
    page.unroute(url)
    page.evaluate("newerLogs()")
    page.wait_for_selector('#logs-body .lm:text-is("플랫폼 줄 4")')
    _until(page, "!" + missed)
