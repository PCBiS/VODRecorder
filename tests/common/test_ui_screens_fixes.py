"""화면 스크립트 재검토 결함(1~14번) 회귀 시험."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from live_recorder.core import store as st
from test_hub_files import file_site, rig  # noqa: F401 (fixture)
from test_hub_files_browser import enable_postproc, file_page  # noqa: F401 (fixture)
from test_settings_tabs import PASSWORD, USER, browser_site, open_page, until  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[2]
CHAT_JS = ROOT / "live_recorder/platforms/chzzk/chat/static/chat.js"
WATCH_JS = ROOT / "live_recorder/platforms/chzzk/watch/static/watch.js"
DOWNLOADS_JS = ROOT / "live_recorder/downloads/static/downloads.js"


def login_with_routes(site, setup_routes, width=1280):
    ctx = site["browser"].new_context(viewport={"width": width, "height": 900}, locale="ko-KR")
    page = ctx.new_page()
    page.errors = []
    page.console_errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on("console", lambda m: page.console_errors.append(m.text) if m.type == "error" else None)
    page.set_default_timeout(5000)
    setup_routes(page)
    page.goto(site["url"] + "/login")
    page.fill("#username", USER)
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_selector("#view-channels:not([hidden])")
    return page


def enable_files(h):
    h.store.set_settings({"fm_enabled": True})


def wait_count(page, items, expected, timeout_ms=5000):
    for _ in range(timeout_ms // 20):
        if len(items) >= expected:
            return
        page.wait_for_timeout(20)
    raise AssertionError(f"요청 수가 부족합니다: {len(items)} < {expected}")


# ---- 1번: 유튜브/씨미 단독 화면 되감기 설정 표시 ----
@pytest.mark.parametrize(("platform", "expect_box", "expect_tm", "expect_heading"), [
    ({"id": "youtube", "name": "유튜브", "enabled": True, "features": {"timemachine": False, "rewind": True, "live_rewind": True}}, True, False, "되감기"),
    ({"id": "cime", "name": "씨미", "enabled": True, "features": {"timemachine": False, "rewind": False, "live_rewind": False}}, False, False, None),
], ids=["youtube_only", "cime_only"])
def test_rewind_section_visibility_by_platform_features(browser_site, platform, expect_box, expect_tm, expect_heading):  # noqa: F811
    def routes(page):
        page.route("**/api/platforms", lambda r: r.fulfill(json={
            "default": platform["id"],
            "platforms": [{
                **platform,
                "credentials": {"title": "쿠키", "help": "", "names": ["CK"], "kind": "values", "checkable": False},
                "channel_hint": "", "channel_id_error": "", "channel_rule": {"id_pattern": "^.+$", "hosts": [], "path_prefix": ""},
            }],
        }))

    page = login_with_routes(browser_site, routes)
    page.click(".tab[data-view=settings]")
    page.wait_for_selector("#spanel-record:not([hidden])")
    assert page.is_visible("#settings-timemachine") is expect_box
    if expect_box:
        assert page.is_visible('#settings-form [name="rewind_seconds"]')
        assert page.is_visible('#settings-form [name="timemachine_enabled"]') is expect_tm
        assert page.text_content("#settings-timemachine h2") == expect_heading
        assert page.is_hidden("#rewind-note")
    assert page.errors == []


# ---- 2번: 조각 정리 범위 전환 응답 역전 ----
@pytest.mark.parametrize("browser_site", [enable_files], indirect=True)
def test_fragments_late_response_does_not_overwrite_or_delete_wrong_scope(browser_site):  # noqa: F811
    held = {}
    deleted = []

    def bundle(key, name):
        return {"key": key, "id": None, "recorded": False, "channel_name": name, "title": "", "bundle": key,
                "fragment_count": 2, "bytes": 1024, "merged_at": None, "output_exists": False, "verified": False, "locked": False}

    def handle_list(route):
        scope = parse_qs(urlparse(route.request.url).query).get("scope", ["merged"])[0]
        held.setdefault(scope, []).append(route)

    def handle_delete(route):
        deleted.append(json.loads(route.request.post_data))
        route.fulfill(json={"deleted": 2, "freed_bytes": 2048})

    page = open_page(browser_site)
    page.route("**/api/merges/fragments?*", handle_list)
    page.route("**/api/merges/fragments/delete", handle_delete)
    page.click(".tab[data-view=files]")
    wait_count(page, held.setdefault("merged", []), 1)
    held["merged"].pop(0).fulfill(json={"scope": "merged", "total_bytes": 1024, "bundles": [bundle("m0", "초기조각")]})
    page.locator("#frag-scope").wait_for(state="visible")

    # merged 새로고침 응답을 늦추고 all로 전환한 뒤 all 응답을 먼저 끝내고 늦은 merged 응답을 뒤늦게 돌려준다
    page.click("#frag-refresh")
    wait_count(page, held["merged"], 1)
    first_merged = held["merged"].pop(0)
    page.select_option("#frag-scope", "all")
    assert page.is_disabled("#frag-delete-all")
    wait_count(page, held.setdefault("all", []), 1)
    first_all = held["all"].pop(0)
    first_all.fulfill(json={"scope": "all", "total_bytes": 2048, "bundles": [bundle("a1", "전체조각1"), bundle("a2", "전체조각2")]})
    page.locator("#frag-body").get_by_text("전체조각1").wait_for()
    assert not page.is_disabled("#frag-delete-all")

    first_merged.fulfill(json={"scope": "merged", "total_bytes": 1024, "bundles": [bundle("m1", "옛병합조각")]})
    page.wait_for_timeout(150)
    assert page.locator("#frag-body").get_by_text("전체조각1").count() == 1
    assert page.locator("#frag-body").get_by_text("옛병합조각").count() == 0

    # 확인창을 연 뒤 드롭다운을 merged로 바꿔도, 실제 삭제는 화면에 그려진 scope("all")로 보내야 한다
    page.click("#frag-delete-all")
    page.wait_for_selector("#merge-fragments-panel .inline-confirm")
    assert "2개" in page.inner_text("#merge-fragments-panel .inline-confirm")
    page.select_option("#frag-scope", "merged")
    wait_count(page, held["merged"], 1)
    page.click("#merge-fragments-panel .inline-confirm button.danger")
    wait_count(page, deleted, 1)
    assert deleted[0]["scope"] == "all" and deleted[0]["all"] is True
    held["merged"].pop(0).fulfill(json={"scope": "merged", "total_bytes": 0, "bundles": []})
    assert page.errors == []


# ---- 3번: 파일 관리자 루트 전환·이동 대화상자 응답 역전 및 표시 루트 기준 변경 요청 ----
@pytest.mark.parametrize("browser_site", [enable_files], indirect=True)
def test_files_list_and_move_dialog_ignore_late_responses_and_delete_shown_root(browser_site):  # noqa: F811
    held = {}
    deleted = []
    moved = []

    def handle_roots(route):
        route.fulfill(json={"readonly": False, "delete_mode": "trash", "roots": [
            {"key": "rootA", "label": "루트A", "usage": {"free": 1000, "total": 2000}},
            {"key": "rootB", "label": "루트B", "usage": {"free": 1000, "total": 2000}},
        ]})

    def handle_list(route):
        q = parse_qs(urlparse(route.request.url).query)
        key = (q.get("root", [""])[0], q.get("path", [""])[0])
        held.setdefault(key, []).append(route)

    def handle_delete(route):
        deleted.append(json.loads(route.request.post_data))
        route.fulfill(json={"deleted": 1})

    def handle_move(route):
        moved.append(json.loads(route.request.post_data))
        route.fulfill(json={"moved": 1})

    def entry(name, etype="file", path=None):
        return {"name": name, "path": path or name, "type": etype, "size": 10, "mtime": 1700000000, "locked": False, "symlink": False}

    page = open_page(browser_site)
    page.route("**/api/files/roots", handle_roots)
    page.route("**/api/files/list?*", handle_list)
    page.route("**/api/files/delete", handle_delete)
    page.route("**/api/files/move", handle_move)
    page.click(".tab[data-view=files]")
    wait_count(page, held.setdefault(("rootA", ""), []), 1)
    r_a1 = held[("rootA", "")].pop(0)

    # rootA를 기다리는 동안 rootB로 바꾸고 rootB 응답을 먼저 처리
    page.select_option("#fm-root", "rootB")
    wait_count(page, held.setdefault(("rootB", ""), []), 1)
    r_b1 = held[("rootB", "")].pop(0)
    r_b1.fulfill(json={"root": "rootB", "path": "", "entries": [entry("b-only.mp4")]})
    page.get_by_text("b-only.mp4", exact=True).wait_for()

    r_a1.fulfill(json={"root": "rootA", "path": "", "entries": [entry("a-only.mp4")]})
    page.wait_for_timeout(150)
    assert page.locator("#fm-body").get_by_text("b-only.mp4").count() == 1
    assert page.locator("#fm-body").get_by_text("a-only.mp4").count() == 0

    # 이동 대화상자에서 rootA(늦음) → rootB/sub(빠름) 전환 시 늦은 응답 무시
    page.get_by_role("button", name="b-only.mp4 메뉴").click()
    page.locator('#fm-menu [data-action="move"]').click()
    page.wait_for_selector(".fm-dlg[open]")
    wait_count(page, held[("rootB", "")], 1)
    held[("rootB", "")].pop(0).fulfill(json={"root": "rootB", "path": "", "entries": [entry("sub", "dir")]})
    page.locator(".fm-dlg select").select_option("rootA")
    wait_count(page, held[("rootA", "")], 1)
    mv_a = held[("rootA", "")].pop(0)
    page.locator(".fm-dlg select").select_option("rootB")
    wait_count(page, held[("rootB", "")], 1)
    mv_b = held[("rootB", "")].pop(0)
    mv_b.fulfill(json={"root": "rootB", "path": "", "entries": [entry("b-dest", "dir")]})
    page.locator(".fm-dlg").get_by_text("b-dest/", exact=True).wait_for()
    mv_a.fulfill(json={"root": "rootA", "path": "", "entries": [entry("a-dest", "dir")]})
    page.wait_for_timeout(150)
    assert page.locator(".fm-dlg").get_by_text("b-dest/").count() == 1
    assert page.locator(".fm-dlg").get_by_text("a-dest/").count() == 0
    page.locator(".fm-dlg").get_by_role("button", name="취소", exact=True).click()

    # rootB 목록이 화면에 있는 채 rootA로 전환(아직 응답 전)하고 b-only.mp4 삭제 시 rootB로 보내야 한다
    page.select_option("#fm-root", "rootA")
    wait_count(page, held[("rootA", "")], 1)
    page.get_by_role("button", name="b-only.mp4 메뉴").click()
    page.locator('#fm-menu [data-action="delete"]').click()
    page.locator(".fm-dlg[open] button[type=submit]").click()
    wait_count(page, deleted, 1)
    assert deleted[0]["root"] == "rootB" and deleted[0]["paths"] == ["b-only.mp4"]
    held[("rootA", "")].pop(0).fulfill(json={"root": "rootA", "path": "", "entries": []})
    assert page.errors == []


# ---- 4번: 다시보기 주소 분석 순서 역전, 오류 안내, 대기 상한(>180초) ----
def test_replay_analysis_ignores_stale_result_and_reports_errors(browser_site):  # noqa: F811
    held = {}
    calls = []

    def handle_analyze(route):
        body = json.loads(route.request.post_data)
        calls.append(body["urls"][0])
        ident = "anA" if "url-a" in body["urls"][0] else "anB" if "url-b" in body["urls"][0] else "anC"
        route.fulfill(json={"id": ident})

    def handle_poll(route):
        ident = route.request.url.rstrip("/").split("/")[-1]
        if ident == "anC":
            route.fulfill(status=500, json={"error": "일시 오류"})
            return
        held.setdefault(ident, []).append(route)

    def completed(ident, title):
        return {"id": ident, "status": "completed", "items": [
            {"url": f"https://example.com/{ident}", "title": title, "supports": {"section": False}, "qualities": [{"id": "best", "label": "최고"}]}
        ]}

    page = open_page(browser_site)
    page.route("**/api/replay/analyze", handle_analyze)
    page.route("**/api/replay/analyses/*", handle_poll)
    page.click(".tab[data-view=replay]")
    page.click("#replay-mode-url")

    page.fill("#analyze-form [name=urls]", "https://example.com/url-a")
    page.click("#analyze-form button[type=submit]")
    wait_count(page, held.setdefault("anA", []), 1)
    poll_a = held["anA"].pop(0)

    page.fill("#analyze-form [name=urls]", "https://example.com/url-b")
    page.click("#analyze-form button[type=submit]")
    wait_count(page, held.setdefault("anB", []), 1)
    held["anB"].pop(0).fulfill(json=completed("anB", "새 영상 B"))
    page.locator("#analysis").get_by_text("새 영상 B").wait_for()

    poll_a.fulfill(json=completed("anA", "옛 영상 A"))
    page.wait_for_timeout(150)
    assert page.locator("#analysis").get_by_text("새 영상 B").count() == 1
    assert page.locator("#analysis").get_by_text("옛 영상 A").count() == 0

    page.fill("#analyze-form [name=urls]", "https://example.com/url-c")
    page.click("#analyze-form button[type=submit]")
    until(page, "document.getElementById('analyze-result').textContent !== '분석 중…'", timeout=5.0)
    assert page.text_content("#analyze-result").strip() != ""

    js = DOWNLOADS_JS.read_text(encoding="utf-8")
    assert "ANALYZE_WAIT_SECONDS = 210" in js
    assert "i < 120" not in js
    assert page.errors == []


# ---- 5번: 대기·진행 전체 취소 단추는 /api/replay/status의 active 기준 ----
@pytest.mark.parametrize(("status_active", "counts_active", "expect_disabled"), [
    (3, 0, False),  # _pending_auto 분석 대기만 있음
    (0, 2, True),   # 일시정지 작업만 있음
], ids=["pending_auto_enabled", "paused_only_disabled"])
def test_jobs_cancel_all_button_follows_status_active(browser_site, status_active, counts_active, expect_disabled):  # noqa: F811
    def routes(page):
        page.route("**/api/replay/status", lambda r: r.fulfill(json={
            "ready": True, "folder": "/rec", "connections": 2, "active": status_active,
            "paused_jobs": counts_active if status_active == 0 else 0, "admission": {"open": True},
        }))
        page.route("**/api/replay/jobs?*", lambda r: r.fulfill(json={
            "jobs": [], "counts": {"attention": counts_active, "active": counts_active, "failed": 0, "completed": 0},
        }))

    page = login_with_routes(browser_site, routes)
    page.click(".tab[data-view=replay]")
    page.click("#replay-mode-jobs")
    page.wait_for_selector("#replay-jobs-pane:not([hidden])")
    page.wait_for_timeout(200)
    assert page.is_disabled("#jobs-cancel-all") is expect_disabled
    assert page.errors == []


# ---- 6번: 다시보기 채널 목록 응답 역전 및 영상별 플랫폼·채널 묶기 ----
def test_catalog_ignores_late_channel_and_search_responses_and_binds_item_owner(browser_site):  # noqa: F811
    held_months = {}
    held_videos = {}

    def handle_channels(route):
        route.fulfill(json={
            "providers": [
                {"platform": "chzzk", "name": "치지직", "add_hint": "", "video_types": False, "resolve": False},
                {"platform": "cime", "name": "씨미", "add_hint": "", "video_types": False, "resolve": True},
            ],
            "channels": [
                {"platform": "chzzk", "platform_name": "치지직", "channel_id": "chA", "name": "채널A", "recording": False, "collect": {"count": 1, "status": "done", "status_label": "완료"}},
                {"platform": "cime", "platform_name": "씨미", "channel_id": "chB", "name": "채널B", "recording": False, "collect": {"count": 1, "status": "done", "status_label": "완료"}},
            ],
        })

    def handle_collect(route):
        route.fulfill(json={"started": False, "collect": {"count": 1, "status": "done", "status_label": "완료"}})

    def handle_months(route):
        cid = urlparse(route.request.url).path.split("/")[4]
        held_months.setdefault(cid, []).append(route)

    def handle_videos(route):
        url = urlparse(route.request.url)
        cid = url.path.split("/")[4]
        q = parse_qs(url.query).get("q", [""])[0]
        held_videos.setdefault((cid, q), []).append(route)

    def video(vno, title):
        return {"video_no": vno, "title": title, "publish_date": "2026-12-01", "duration": 60, "video_type": "replay", "state": None, "url": f"https://example.com/{vno}"}

    page = open_page(browser_site)
    page.route("**/api/replay/channels", handle_channels)
    page.route("**/api/replay/channels/*/collect?*", handle_collect)
    page.route("**/api/replay/channels/*/months?*", handle_months)
    page.route("**/api/replay/channels/*/videos?*", handle_videos)

    page.click(".tab[data-view=replay]")
    wait_count(page, held_months.setdefault("chA", []), 1)
    m_a = held_months["chA"].pop(0)

    page.select_option("#vl-channel", "cime/chB")
    wait_count(page, held_months.setdefault("chB", []), 1)
    held_months["chB"].pop(0).fulfill(json={"months": [{"month": "2026-12", "count": 1}], "collect": {"count": 1, "status": "done", "status_label": "완료"}})
    wait_count(page, held_videos.setdefault(("chB", ""), []), 1)
    held_videos[("chB", "")].pop(0).fulfill(json={"videos": [video("222", "채널B 영상")], "truncated": False})
    page.locator("#vl-body").get_by_text("채널B 영상").wait_for()

    # 늦게 도착한 채널A의 months 응답과 videos 응답은 버려야 한다
    m_a.fulfill(json={"months": [{"month": "2026-12", "count": 1}], "collect": {"count": 1, "status": "done", "status_label": "완료"}})
    page.wait_for_timeout(150)
    assert len(held_videos.get(("chA", ""), [])) == 0
    assert page.locator("#vl-body").get_by_text("채널B 영상").count() == 1
    assert page.locator("#vl-body").get_by_text("채널A 영상").count() == 0

    # 검색 응답 역전: 첫 검색("old") 응답이 둘째 검색("new") 뒤에 와도 덮어쓰지 않아야 한다
    page.fill("#vl-search", "old")
    wait_count(page, held_videos.setdefault(("chB", "old"), []), 1)
    v_old = held_videos[("chB", "old")].pop(0)
    page.fill("#vl-search", "new")
    wait_count(page, held_videos.setdefault(("chB", "new"), []), 1)
    held_videos[("chB", "new")].pop(0).fulfill(json={"videos": [video("333", "새검색 영상")], "truncated": False})
    page.locator("#vl-body").get_by_text("새검색 영상").wait_for()
    v_old.fulfill(json={"videos": [video("444", "옛검색 영상")], "truncated": False})
    page.wait_for_timeout(150)
    assert page.locator("#vl-body").get_by_text("새검색 영상").count() == 1
    assert page.locator("#vl-body").get_by_text("옛검색 영상").count() == 0

    # 저장된 영상 항목은 전역 vl.platform/vl.channel이 바뀌어도 읽을 때의 플랫폼·채널을 유지해야 한다
    item = page.evaluate("""() => {
      const v = vl.videos[0];
      vl.platform = 'chzzk';
      vl.channel = 'other';
      return { item: vlItem(v), pick: vlPick(v) };
    }""")
    assert item["item"]["platform"] == "cime" and item["item"]["channel_id"] == "chB"
    assert item["pick"] == "cime/333"
    assert page.errors == []


# ---- 7번: 설정 > 후처리 폴링 중단 및 재진입 갱신(미저장 입력 보존) ----
@pytest.mark.parametrize("file_site", [enable_postproc], indirect=True)
def test_postproc_polling_stops_outside_settings_and_keeps_unsaved_edits(file_page):  # noqa: F811
    _site, page = file_page
    page.set_default_timeout(5000)
    worker_calls = []
    config_calls = []
    waiting = {"n": 0}

    def handle_worker(route):
        worker_calls.append(1)
        route.fulfill(json={"state": "ok", "current": None, "waiting": waiting["n"], "user_paused": False})

    def handle_config(route):
        config_calls.append(1)
        route.continue_()

    page.route("**/api/reencode/worker", handle_worker)
    page.route("**/api/reencode/config", handle_config)

    page.locator('.tab[data-view="settings"]').click()
    page.locator("#stab-postprocess").click()
    page.locator("#postprocess-root form [name=quality]").wait_for()
    page.locator("#postprocess-root form [name=quality]").fill("33")

    # 설정 화면을 벗어나면 3초 주기 폴링이 멈춰야 한다
    page.locator('.tab[data-view="files"]').click()
    page.wait_for_selector("#view-files:not([hidden])")
    worker_before = len(worker_calls)
    config_before = len(config_calls)
    page.wait_for_timeout(3600)
    assert len(worker_calls) == worker_before

    # 돌아오면 다시 읽되, 저장하지 않은 입력(33)은 덮지 않고 상태 줄만 갱신해야 한다
    waiting["n"] = 5
    page.locator('.tab[data-view="settings"]').click()
    wait_count(page, worker_calls, worker_before + 1)
    page.locator("#postprocess-root .re-nowline").filter(has_text="기다리는 작업 5개").wait_for(timeout=5000)
    assert page.locator("#postprocess-root form [name=quality]").input_value() == "33"
    assert len(config_calls) == config_before  # 미저장 입력 중에는 설정을 덮어쓰려고 재렌더하지 않는다
    assert page.errors == []


# ---- 8번: 허브 로그 변경 없음 생략, 출처 실패·복구 표시, LOG_MAX_ROWS 상한 ----
def test_hub_logs_skip_noop_render_show_failure_recovery_and_cap_rows(file_page):  # noqa: F811
    _site, page = file_page
    page.set_default_timeout(5000)
    mode = {"fail": False, "rows": []}
    calls = []

    def handle_platforms(route):
        route.fulfill(json={"platforms": []})

    def handle_logs(route):
        q = parse_qs(urlparse(route.request.url).query)
        calls.append(q)
        if mode["fail"]:
            route.fulfill(status=500, json={"error": "오류"})
            return
        if "after" in q:
            rows = list(mode["rows"])
            mode["rows"].clear()
            route.fulfill(json={"entries": rows, "older": None, "newer": "n2", "stopped": False, "bad_lines": 0, "files": 1})
            return
        route.fulfill(json={
            "entries": [{"ts": "2026-12-31T00:00:00Z", "level": "INFO", "logger": "hub", "msg": "첫 줄"}],
            "older": None, "newer": "n1", "stopped": False, "bad_lines": 0, "files": 1, "horizon_ts": "2026-12-31T00:00:00Z",
        })

    page.route("**/api/platforms", handle_platforms)
    page.route("**/api/logs?*", handle_logs)
    page.locator('.tab[data-view="logs"]').click()
    page.wait_for_selector('#logs-body .logline')

    page.evaluate("""() => {
      document.querySelector('#logs-body .logline').__keep = true;
      document.querySelector('#logs-source option').__keep = true;
    }""")
    page.evaluate("() => readHubLogPages('newer', logState.generation)")
    assert page.evaluate("document.querySelector('#logs-body .logline').__keep === true")
    assert page.evaluate("document.querySelector('#logs-source option').__keep === true")

    # 새 줄이 없어도 실패/복구 상태는 즉시 반영된다
    mode["fail"] = True
    page.evaluate("() => readHubLogPages('newer', logState.generation)")
    assert "받지 못함" in page.text_content("#logs-status")
    mode["fail"] = False
    page.evaluate("() => readHubLogPages('newer', logState.generation)")
    assert "받지 못함" not in page.text_content("#logs-status")

    # LOG_MAX_ROWS 초과 시 전체 재로드(after 없는 요청)
    before = len(calls)
    mode["rows"] = [{"ts": "2026-12-31T00:01:00Z", "level": "INFO", "logger": "hub", "msg": f"줄{i}"} for i in range(2005)]
    page.evaluate("() => readHubLogPages('newer', logState.generation)")
    assert any("after" not in q for q in calls[before + 1:])
    assert page.errors == []


# ---- 9번: 씨미 lookup_only 채널 추가 실패 시 @핸들 유지 ----
def test_cime_lookup_only_keeps_handle_when_create_fails(browser_site):  # noqa: F811
    def routes(page):
        page.route("**/api/platforms", lambda r: r.fulfill(json={
            "default": "cime",
            "platforms": [{
                "id": "cime", "name": "씨미", "enabled": True,
                "features": {"timemachine": False, "rewind": False, "live_rewind": False},
                "credentials": {"title": "씨미 쿠키", "help": "", "names": ["CK"], "kind": "values", "checkable": False},
                "channel_hint": "@핸들", "channel_id_error": "오류",
                "channel_rule": {"id_pattern": "^(?!)$", "hosts": ["ci.me"], "path_prefix": "", "case_sensitive": True,
                                 "lookup_pattern": "^@[A-Za-z0-9_.-]{1,64}$", "lookup_only": True, "lookup_only_error": "주소나 @핸들 필요"},
            }],
        }))
        page.route("**/api/channels/resolve", lambda r: r.fulfill(json={"channel_id": "123456", "name": "씨미채널"}))
        page.route("**/api/channels", lambda r: r.fulfill(status=400, json={"error": "폴더 오류"}) if r.request.method == "POST" else r.continue_())

    page = login_with_routes(browser_site, routes)
    page.click("#add-channel")
    page.wait_for_selector("#channel-dialog[open]")
    page.fill('#channel-form [name="channel_id"]', "@myhandle")
    page.fill('#channel-form [name="output_dir"]', "bad/dir")
    page.click('#channel-form button[type="submit"]')
    page.locator("#channel-error:not([hidden])").wait_for()
    assert page.input_value('#channel-form [name="channel_id"]') == "@myhandle"
    assert page.errors == []


# ---- 10번: chat.js 메시지 추가 읽기 실패 시 다음 150건 단추 복구 ----
def test_chat_more_button_reenabled_after_failed_read():
    if not shutil.which("node"):
        pytest.skip("node가 없습니다")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const nodes = new Map();
function makeNode(id) {
  return {
    id, value: "", textContent: "", hidden: false, disabled: false, scrollTop: 0, scrollHeight: 0, clientHeight: 0,
    children: [], dataset: {},
    setAttribute() {}, append(...xs) { this.children.push(...xs); }, replaceChildren(...xs) { this.children = xs; },
    addEventListener() {}, querySelector() { return null; }, closest() { return null; },
  };
}
const $ = (id) => { if (!nodes.has(id)) nodes.set(id, makeNode(id)); return nodes.get(id); };
let fail = false;
let resolvePending = null;
const views = {};
const sandbox = {
  $, document: { querySelectorAll: () => [], dispatchEvent() {}, createTextNode: (t) => t },
  el: (tag, props, ...children) => ({ tag, ...(props || {}), children, append() {}, setAttribute() {} }),
  formatWhen: () => "00:00:00",
  lrUrl: (x) => x,
  api: (_m, url) => {
    if (url.startsWith("/api/chat/state")) return Promise.resolve({ channels: {}, rows: [], waiting: [], events: [], follows: [], storage: {}, settings: { recording: true, delete: false, limit: 1, gap: 15, channels: [], excluded: [] }, online: true });
    if (url.startsWith("/api/chat/broadcasts")) return Promise.resolve([{ id: "b1", streamer: "s", kind: "live", messages: 300, participants: 1, started: 1, sealed: false }]);
    if (url.startsWith("/api/chat/messages")) {
      if (fail) return Promise.reject(new Error("boom"));
      if (resolvePending) return new Promise((res) => { resolvePending.push(res); });
      return Promise.resolve({ total: 300, rows: [{ at: 1, nickname: "u", message: "m", icons: {} }] });
    }
    return Promise.resolve({});
  },
  act: (fn) => fn().catch(() => null),
  settingsReadOrder: { start: () => () => true, invalidate() {} },
  registerSettingsPart() {},
  createRowMenu: () => ({ open() {}, close() {}, bindRow() {} }),
  registerView: (name, spec) => { views[name] = spec; },
  MutationObserver: class { observe() {} },
  CustomEvent: class {},
  show() {}, toast() {}, inlineConfirm: async () => false,
  URLSearchParams, Promise, Date, Math, Object, Array, String, Number, Boolean, structuredClone, setTimeout,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
(async () => {
  views.chat.bind();
  await views.chat.load();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal($("chat-more").disabled, false);
  fail = true;
  await $("chat-more").onclick();
  assert.equal($("chat-more").disabled, false, "실패 뒤 다시 누를 수 있어야 한다");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    run = subprocess.run(["node", "-e", script, str(CHAT_JS)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr


# ---- 11번: /api/replay/kinds 시작 실패 시 부팅 유지 및 탭 재진입 시 재조회 ----
def test_replay_kinds_failure_does_not_break_boot_and_retries_on_open(browser_site):  # noqa: F811
    attempts = {"n": 0}

    def handle_kinds(route):
        attempts["n"] += 1
        if attempts["n"] == 1:
            route.fulfill(status=500, json={"error": "일시 오류"})
            return
        route.fulfill(json={"kinds": [{"kind": "video", "title": "다시보기", "platform": "chzzk", "example": "https://example.com/v/1"}]})

    page = login_with_routes(browser_site, lambda p: p.route("**/api/replay/kinds", handle_kinds))
    assert page.is_hidden("#boot-failed")
    assert page.errors == []
    assert attempts["n"] >= 1
    page.click(".tab[data-view=replay]")
    until(page, "document.getElementById('replay-title').textContent === '다시보기'", timeout=5.0)
    assert attempts["n"] >= 2


# ---- 12번: 기록 화면 주 이동 역전 및 merges/check 완료 시 열린 확인 줄 유지 ----
def test_history_ignores_stale_week_and_merge_check_keeps_inline_confirm(browser_site):  # noqa: F811
    held = []

    def handle_sessions(route):
        held.append(route)

    def payload():
        return {"disk": {"free": 1000, "total": 2000}, "earliest": "2026-01-01T00:00:00Z", "sessions": [], "merges": []}

    page = open_page(browser_site)
    page.route("**/api/sessions?*", handle_sessions)
    page.click(".tab[data-view=history]")
    wait_count(page, held, 1)
    first_week = held.pop(0)

    # 첫 주 응답을 대기시킨 채 이전 주로 이동해 둘째 응답을 먼저 반영
    page.click("#tl-prev")
    wait_count(page, held, 1)
    second_week = held.pop(0)
    second_week.fulfill(json=payload())
    until(page, "document.getElementById('tl-label').textContent !== ''")
    label_prev = page.text_content("#tl-label")

    first_week.fulfill(json=payload())
    page.wait_for_timeout(150)
    assert page.text_content("#tl-label") == label_prev

    # merges/check 응답이 끝나도 열린 확인 줄은 지워지지 않아야 한다
    page.unroute("**/api/sessions?*")
    store = browser_site["store"]
    ch = "a" * 32
    store.add_channel(ch, "병합채널", "m", auto_record=False)
    for i, (s, e) in enumerate([
        ("2026-12-30T10:00:00.000+00:00", "2026-12-30T11:00:00.000+00:00"),
        ("2026-12-30T11:01:00.000+00:00", "2026-12-30T12:00:00.000+00:00"),
    ]):
        store.create_session(channel_id=ch, live_id="55", title=f"조각{i}", started_at=s, ended_at=e, end_reason=st.END_ERROR)

    held_checks = []
    page.route("**/api/merges/check", lambda r: held_checks.append(r))
    page.evaluate("() => { weekOffset = 0; return loadHistory(); }")
    wait_count(page, held_checks, 1)
    page.evaluate("() => { inlineConfirm(document.getElementById('session-list'), '열린 확인', '확인', { place: 'append' }); }")
    page.wait_for_selector("#session-list .inline-confirm")
    held_checks.pop(0).fulfill(json={"runs": [], "excluded": [{"reason": "불가"}]})
    page.wait_for_timeout(150)
    assert page.locator("#session-list .inline-confirm").count() == 1
    assert page.errors == []


# ---- 13번: 쿠키·작업 필터·시청 기록 응답 역전 ----
def test_cookies_and_jobs_ignore_late_responses_and_clear_cookie_result(browser_site):  # noqa: F811
    held_check = []
    held_cookies = {}
    held_jobs = {}

    def handle_platforms(route):
        route.fulfill(json={
            "default": "chzzk",
            "platforms": [
                {"id": "chzzk", "name": "치지직", "enabled": True, "features": {"timemachine": True, "rewind": True, "live_rewind": True},
                 "credentials": {"title": "치지직 쿠키", "help": "", "names": ["NID_AUT"], "kind": "values", "checkable": True},
                 "channel_hint": "", "channel_id_error": "", "channel_rule": {"id_pattern": "^[0-9a-f]{32}$", "hosts": [], "path_prefix": ""}},
                {"id": "youtube", "name": "유튜브", "enabled": True, "features": {"timemachine": False, "rewind": True, "live_rewind": True},
                 "credentials": {"title": "유튜브 쿠키", "help": "", "names": ["YT"], "kind": "file", "checkable": False},
                 "channel_hint": "", "channel_id_error": "", "channel_rule": {"id_pattern": "^UC.{22}$", "hosts": [], "path_prefix": ""}},
            ],
        })

    def handle_cookies(route):
        plat = parse_qs(urlparse(route.request.url).query).get("platform", ["chzzk"])[0]
        held_cookies.setdefault(plat, []).append(route)

    def handle_jobs(route):
        status = parse_qs(urlparse(route.request.url).query).get("status", ["attention"])[0]
        held_jobs.setdefault(status, []).append(route)

    def setup(page):
        handle_platforms_fn = handle_platforms
        page.route("**/api/platforms", handle_platforms_fn)
        page.route("**/api/cookies/check*", lambda r: held_check.append(r))
        page.route("**/api/cookies?*", handle_cookies)
        page.route("**/api/cookies", handle_cookies)
        page.route("**/api/replay/jobs?*", handle_jobs)

    page = login_with_routes(browser_site, setup)
    page.click(".tab[data-view=cookies]")
    wait_count(page, held_cookies.setdefault("chzzk", []), 1)
    held_cookies["chzzk"].pop(0).fulfill(json={"NID_AUT": True, "last_check": None})
    page.click("#cookie-check")
    wait_count(page, held_check, 1)
    page.select_option("#cookie-platform", "youtube")
    wait_count(page, held_cookies.setdefault("youtube", []), 1)
    held_cookies["youtube"].pop(0).fulfill(json={"YT": False, "last_check": None})
    assert page.text_content("#cookie-result") == ""
    held_check.pop(0).fulfill(json={"label": "치지직 정상"})
    page.wait_for_timeout(150)
    assert page.text_content("#cookie-result") == ""

    # 다운로드 작업 목록 필터 역전
    page.click(".tab[data-view=replay]")
    page.click("#replay-mode-jobs")
    wait_count(page, held_jobs.setdefault("attention", []), 1)
    j_att = held_jobs["attention"].pop(0)
    page.click('[data-filter="completed"]')
    wait_count(page, held_jobs.setdefault("completed", []), 1)
    held_jobs["completed"].pop(0).fulfill(json={
        "jobs": [{"id": "j2", "title": "완료영상", "url": "https://e/2", "status": "completed", "progress": 100, "quality": "best", "kind": "video"}],
        "counts": {"attention": 0, "active": 0, "failed": 0, "completed": 1},
    })
    page.locator("#jobs-body").get_by_text("완료영상").wait_for()
    j_att.fulfill(json={
        "jobs": [{"id": "j1", "title": "대기영상", "url": "https://e/1", "status": "queued", "progress": 0, "quality": "best", "kind": "video"}],
        "counts": {"attention": 1, "active": 1, "failed": 0, "completed": 0},
    })
    page.wait_for_timeout(150)
    assert page.locator("#jobs-body").get_by_text("완료영상").count() == 1
    assert page.locator("#jobs-body").get_by_text("대기영상").count() == 0
    assert page.errors == []


def test_watch_lists_ignore_late_responses():
    if not shutil.which("node"):
        pytest.skip("node가 없습니다")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const nodes = new Map();
function makeNode(id) {
  const listeners = new Map();
  return {
    id, value: "", textContent: "", hidden: false, disabled: false, scrollTop: 0,
    children: [], dataset: {},
    setAttribute() {}, append(...xs) { this.children.push(...xs); }, replaceChildren(...xs) { this.children = xs; },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
    fire(type) { return Promise.all((listeners.get(type) || []).map((fn) => fn({ currentTarget: this, target: this }))); },
    querySelector() { return null; }, closest() { return null; },
  };
}
const $ = (id) => { if (!nodes.has(id)) nodes.set(id, makeNode(id)); return nodes.get(id); };
const pending = [];
const views = {};
const sandbox = {
  $, document: { querySelectorAll: () => [], dispatchEvent() {}, addEventListener() {} },
  el: (tag, props, ...children) => ({ tag, ...(props || {}), children, append() {}, setAttribute() {} }),
  formatWhen: () => "00:00",
  api: (_m, url) => new Promise((resolve) => pending.push({ url, resolve })),
  act: (fn) => fn().catch(() => null),
  settingsReadOrder: { start: () => () => true, invalidate() {} },
  registerSettingsPart() {}, registerChannelPart() {}, registerBackground() {},
  registerView: (name, spec) => { views[name] = spec; },
  MutationObserver: class { observe() {} },
  currentView: "watch",
  setInterval() {}, URLSearchParams, Promise, Date, Math, Object, Array, String, Number, Boolean, encodeURIComponent,
};
$("view-watch");
$("watch-log-group").value = "a";
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
(async () => {
  views.watch.bind();
  const c1 = $("watch-log-group").fire("change");
  $("watch-log-group").value = "b";
  const c2 = $("watch-log-group").fire("change");
  assert.equal(pending.length, 2);
  pending[1].resolve({ rows: [{ ts: 2, type_text: "B", ch: "b", amount: 2, summary: "새로그" }], more: false, total: 1 });
  await c2;
  pending[0].resolve({ rows: [{ ts: 1, type_text: "A", ch: "a", amount: 1, summary: "옛로그" }], more: false, total: 1 });
  await c1;
  assert.equal(JSON.stringify($("watch-log-body").children).includes("새로그"), true);
  assert.equal(JSON.stringify($("watch-log-body").children).includes("옛로그"), false);

  pending.length = 0;
  const d1 = $("watch-daily-day").fire("change");
  $("watch-daily-day").value = "2026-12-30";
  const d2 = $("watch-daily-day").fire("change");
  pending[1].resolve({ days: ["2026-12-30"], day: "2026-12-30", text: "새요약" });
  await d2;
  pending[0].resolve({ days: ["2026-12-29"], day: "2026-12-29", text: "옛요약" });
  await d1;
  assert.equal($("watch-daily-text").textContent, "새요약");

  pending.length = 0;
  const g1 = $("watch-gain-prev").fire("click");
  const g2 = $("watch-gain-latest").fire("click");
  pending[1].resolve({ rows: [{ ts: 2, ch_name: "새적립", type_text: "적립", amount: 10, balance: 20 }], more: false, total: 1 });
  await g2;
  pending[0].resolve({ rows: [{ ts: 1, ch_name: "옛적립", type_text: "적립", amount: 5, balance: 10 }], more: false, total: 1 });
  await g1;
  assert.equal(JSON.stringify($("watch-gain-body").children).includes("새적립"), true);
  assert.equal(JSON.stringify($("watch-gain-body").children).includes("옛적립"), false);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    run = subprocess.run(["node", "-e", script, str(WATCH_JS)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr


# ---- 14번: 숨은 안쪽 서브탭 입력 오류 시 해당 탭으로 전환 ----
def test_record_settings_reveals_hidden_inner_subpanel_on_invalid_submit(browser_site):  # noqa: F811
    page = open_page(browser_site, hash_="#settings/record")
    page.fill('#settings-form [name="min_free_gib"]', "-1")
    page.click("#rstab-merge")
    page.wait_for_selector("#rspanel-merge:not([hidden])")
    assert page.is_hidden("#rspanel-main")
    page.click('#settings-form button[type="submit"]')
    page.wait_for_selector("#rspanel-main:not([hidden])")
    until(page, "document.activeElement && document.activeElement.name === 'min_free_gib'", timeout=5.0)
    assert page.errors == []
