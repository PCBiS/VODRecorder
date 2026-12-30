"""플랫폼 켜기·끄기 카드 안 확인(C)과 앱 전체 페이지 안 확인 줄(D) 시험."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from live_recorder.core import store as st

from conftest import CHANNEL, REPLAY_EXTENSIONS
from test_replay_menu import fake_catalog, open_list
from test_settings_tabs import PASSWORD, browser_site, open_page, until
from test_web import Web

import datetime as _dt

# 기록 화면은 최근 며칠만 보인다. 날짜를 고정하면 며칠 뒤 목록에서 빠져 시험이 깨진다. 어제(한국 시각)로 둔다
RECENT_DAY = (_dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))) - _dt.timedelta(days=1)).strftime("%Y-%m-%d")


ROOT = Path(__file__).resolve().parents[2]


def _install_popup_spy(page) -> None:
    script = """(() => {
      window.__nativePopups = window.__nativePopups || [];
      window.confirm = (m) => { window.__nativePopups.push('confirm:' + m); return true; };
      window.alert = (m) => { window.__nativePopups.push('alert:' + m); };
    })();"""
    page.add_init_script(script)
    page.evaluate(script)


def test_no_native_confirm_or_alert_in_webui_and_extensions_js():
    """앱의 모든 JS(beforeunload 제외)에 window confirm()/alert() 호출이 남아 있지 않다."""
    pat = re.compile(r"\b(?:confirm|alert)\(")
    found = []
    import ext_dirs

    bases = [ROOT / "live_recorder" / "webui"] + ext_dirs.asset_dirs()
    assert sum(1 for base in bases[1:] for _ in base.rglob("*.js")) >= 4  # 확장의 화면 파일까지 본다
    for base in bases:
        for path in sorted(base.rglob("*.js")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("//", 1)[0]
                if pat.search(code):
                    found.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    assert found == [], "\n".join(found)
    settings_js = (ROOT / "live_recorder" / "webui" / "views" / "settings.js").read_text(encoding="utf-8")
    assert "beforeunload" in settings_js


def test_api_platforms_disable_blocked_field(tmp_path, server, tools):
    """GET /api/platforms가 지금 끌 수 없는 까닭(disable_blocked)을 내려준다."""
    # 1) replay 확장이 켜져 있으면 chzzk에 disable_blocked가 채워진다
    with Web(tmp_path / "ext", server, tools, extensions=REPLAY_EXTENSIONS) as w:
        w.login()
        items = {p["id"]: p for p in w.client.get("/api/platforms").json()["platforms"]}
        blocked = items["chzzk"]["disable_blocked"]
        assert blocked and "확장" in blocked
        r = w.call("POST", "/api/platforms/chzzk/disable")
        err_msg = r.json().get("error") or r.json().get("detail")
        assert r.status_code == 409 and err_msg == blocked

    # 2) replay 확장이 꺼져 있고 열린 세션이 없으면 None, 열린 세션이 생기면 녹화 중 사유
    with Web(tmp_path / "idle", server, tools, extensions=()) as w:
        w.login()
        items = {p["id"]: p for p in w.client.get("/api/platforms").json()["platforms"]}
        assert items["chzzk"]["disable_blocked"] is None
        w.h.store.add_channel(CHANNEL, "시험", output_dir="ch1")
        sid = w.h.store.create_session(channel_id=CHANNEL, live_id="L1", part_path=str(w.h.root / "ch1" / "a.part"))
        items2 = {p["id"]: p for p in w.client.get("/api/platforms").json()["platforms"]}
        assert items2["chzzk"]["disable_blocked"] and "녹화 중" in items2["chzzk"]["disable_blocked"]
        w.h.store.update_session(sid, ended_at=st.now_iso(), finalize_status="done")
        items3 = {p["id"]: p for p in w.client.get("/api/platforms").json()["platforms"]}
        assert items3["chzzk"]["disable_blocked"] is None


def _downloads_only(h):
    h.store.set_extra({"ext:enabled": ["downloads"]})


@pytest.mark.parametrize("browser_site", [_downloads_only], indirect=True)
def test_platform_inline_confirm_focus_esc_cancel_and_rejection_in_card(browser_site):
    """Part C: 카드 안 확인 줄(초점·Esc·취소·중복 클릭 무시), 거절 까닭 카드 표시, disable_blocked 막기."""
    store = browser_site["store"]
    store.add_channel(CHANNEL, "치지직채널", output_dir="ch1")
    page = open_page(browser_site, width=1280)
    _install_popup_spy(page)

    page.goto(browser_site["url"] + "/#settings/general/platform")
    page.wait_for_selector("[data-optin=chzzk] button")

    btn = page.locator("[data-optin=chzzk] > .form-actions > button")
    assert not btn.is_disabled()

    # 1) 클릭 -> 카드 안에 확인 줄 표시, role=alert, 확인 버튼 초점, 같은 버튼 재클릭 시 1개만 유지
    btn.click()
    bar = page.locator("[data-optin=chzzk] .inline-confirm")
    bar.wait_for(state="visible")
    assert page.locator("[data-optin=chzzk] .inline-confirm [role=alert]").count() == 1
    assert page.evaluate("() => document.activeElement === document.querySelector('[data-optin=chzzk] .inline-confirm button.danger')")
    btn.click()
    assert page.locator(".inline-confirm").count() == 1

    # 2) Esc -> 취소되고 켜짐 상태 유지
    page.keyboard.press("Escape")
    assert page.locator(".inline-confirm").count() == 0
    assert page.inner_text("[data-optin=chzzk] .badge") == "켜짐"

    # 3) 취소 버튼 클릭 -> 닫힘
    btn.click()
    bar.wait_for(state="visible")
    bar.locator("button:has-text('취소')").click()
    assert page.locator(".inline-confirm").count() == 0

    # 4) 열린 뒤 서버에서 녹화가 시작돼 409로 거절되면 카드 안에 까닭이 보인다
    sid = store.create_session(channel_id=CHANNEL, live_id="L_LIVE", part_path=str(store.record_root / "ch1" / "live.part"))
    btn.click()
    bar.wait_for(state="visible")
    bar.locator("button.danger").click()
    card_alert = page.locator("[data-optin=chzzk] p.form-error[role=alert]")
    card_alert.wait_for(state="visible")
    assert "녹화 중" in card_alert.inner_text()

    # 5) 새 조회 시 disable_blocked가 있으면 끄기 버튼이 막히고 까닭이 카드에 보인다
    page.reload()
    page.wait_for_selector("[data-optin=chzzk] button")
    assert page.is_disabled("[data-optin=chzzk] button")
    assert "녹화 중" in page.inner_text("[data-optin=chzzk] p.platform-note")

    # 6) 세션 종료 후 정상 끄기
    store.update_session(sid, ended_at=st.now_iso(), finalize_status="done")
    page.reload()
    page.wait_for_selector("[data-optin=chzzk] > .form-actions > button")
    btn = page.locator("[data-optin=chzzk] > .form-actions > button")
    btn.click()
    bar = page.locator("[data-optin=chzzk] .inline-confirm")
    bar.wait_for(state="visible")
    bar.locator("button.danger").click()
    until(page, "document.querySelector('[data-optin=chzzk] .badge')?.textContent === '꺼짐'", timeout=15)

    assert page.evaluate("window.__nativePopups") == []
    assert page.dialogs == [] and page.errors == []


def test_core_views_inline_confirms_and_password_alert(browser_site, tools):
    """Part D(코어): settings(키·감시주기·확장·비번), channels, cookies, files, history 합치기 확인 줄."""
    store = browser_site["store"]
    store.add_channel(CHANNEL, "시험채널", output_dir="ch1")
    store.add_channel("22" * 16, "지울채널", output_dir="ch_del")
    ch_dir = store.record_root / "ch1"
    ch_dir.mkdir(parents=True, exist_ok=True)

    # history 합치기 + files 조각 삭제용 준비
    frag_a = ch_dir / "seg1.mp4"
    frag_b = ch_dir / "seg2.mp4"
    for p in (frag_a, frag_b):
        subprocess.run(
            [tools[0], "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=22050", "-t", "1",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "24k", str(p)],
            check=True,
        )
    s1 = store.create_session(channel_id=CHANNEL, live_id="L_M", title="합치기",
                              started_at=f"{RECENT_DAY}T09:00:00+09:00", ended_at=f"{RECENT_DAY}T09:00:01+09:00",
                              first_media_time=f"{RECENT_DAY}T09:00:00+09:00",
                              final_path=str(frag_a), finalize_status="done", bytes=frag_a.stat().st_size)
    s2 = store.create_session(channel_id=CHANNEL, live_id="L_M", title="합치기",
                              started_at=f"{RECENT_DAY}T09:00:01+09:00", ended_at=f"{RECENT_DAY}T09:00:02+09:00",
                              first_media_time=f"{RECENT_DAY}T09:00:01+09:00",
                              final_path=str(frag_b), finalize_status="done", bytes=frag_b.stat().st_size)
    frag_dir = ch_dir / "fragment" / "sample_bundle"
    frag_dir.mkdir(parents=True, exist_ok=True)
    (frag_dir / "part1.mp4").write_bytes(b"frag")

    page = open_page(browser_site, width=1280)
    _install_popup_spy(page)

    # 1) channels.js: 채널 삭제 인라인 확인 (Esc는 모달을 닫지 않고 확인 줄만 닫음, 확인 시 삭제)
    page.wait_for_selector("#view-channels button[data-action=edit]")
    page.locator("#view-channels button[data-action=edit]").nth(1).click()
    page.wait_for_selector("#channel-dialog[open]")
    page.click("#channel-delete")
    page.wait_for_selector("#channel-dialog .inline-confirm")
    page.keyboard.press("Escape")
    assert page.locator("#channel-dialog .inline-confirm").count() == 0
    assert page.evaluate("document.getElementById('channel-dialog').open") is True
    page.click("#channel-delete")
    page.wait_for_selector("#channel-dialog .inline-confirm")
    page.click("#channel-dialog .inline-confirm button.danger")
    until(page, "!document.getElementById('channel-dialog').open")

    # 2) history.js: 합치기 실행 확인 줄(취소 -> 확인)
    page.goto(browser_site["url"] + "/#history")
    page.wait_for_selector("#view-history:not([hidden])")
    until(page, "document.querySelectorAll('.merge-runs-strip .merge-btn').length >= 1")
    page.click(".merge-runs-strip .merge-btn")
    page.wait_for_selector(".merge-runs-strip .inline-confirm")
    assert "나뉜 녹화 2개" in page.inner_text(".merge-runs-strip .inline-confirm")
    page.click(".merge-runs-strip .inline-confirm button:has-text('취소')")
    assert page.locator(".inline-confirm").count() == 0

    # 3) fragments.js: 조각 삭제 확인 줄
    page.goto(browser_site["url"] + "/#files")
    page.wait_for_selector("#view-files:not([hidden])")
    page.select_option("#frag-scope", "all")
    until(page, "document.querySelectorAll('#frag-body tr').length >= 1")
    page.click("#frag-all")
    page.click("#frag-delete-sel")
    page.wait_for_selector("#merge-fragments-panel .inline-confirm")
    page.click("#merge-fragments-panel .inline-confirm button.danger")
    until(page, "document.getElementById('frag-body').textContent.includes('정리할 조각이 없습니다')")
    assert not frag_dir.exists()

    # 4) cookies.js: 쿠키 지우기 확인 줄
    page.goto(browser_site["url"] + "/#cookies")
    page.wait_for_selector("#view-cookies:not([hidden])")
    page.click("#cookie-clear")
    page.wait_for_selector("#view-cookies .inline-confirm")
    page.click("#view-cookies .inline-confirm button.danger")
    page.wait_for_selector("#toast:has-text('쿠키를 지웠습니다')")

    # 5) settings.js: 접근 키 발급·폐기 확인 줄
    page.goto(browser_site["url"] + "/#settings/account/keys")
    page.wait_for_selector("#apikeys-form")
    page.fill("#apikeys-form [name=name]", "ci-key")
    page.click("#apikeys-form button[type=submit]")
    page.wait_for_selector("#apikeys-group .inline-confirm")
    page.click("#apikeys-group .inline-confirm button.primary")
    page.wait_for_selector("#apikeys-new:not([hidden])")
    until(page, "document.querySelectorAll('#apikeys-table tbody tr').length === 1")
    page.click("#apikeys-table tbody button:has-text('폐기')")
    page.wait_for_selector("#apikeys-table .inline-confirm-row .inline-confirm")
    page.click("#apikeys-table .inline-confirm button.danger")
    until(page, "document.querySelectorAll('#apikeys-table tbody tr').length === 0")

    # 6) settings.js: 플랫폼 탭 disable_blocked 확인(새 위치 문구 포함) + 치지직 탭 감시 주기 경고 범위 저장 확인 줄
    page.goto(browser_site["url"] + "/#settings/general/platform")
    page.wait_for_selector("[data-optin=chzzk] button")
    assert page.is_disabled("[data-optin=chzzk] > .form-actions > button")
    note = page.inner_text("[data-optin=chzzk] p.platform-note")
    assert "확장" in note and "을(를)" not in note and "치지직을 쓰고" in note
    assert "치지직 탭에서" in note
    page.click("#gstab-chzzk")
    page.wait_for_selector("[data-gate=chzzk] button")
    page.fill("[data-gate=chzzk] input[aria-label*='스캔 주기']", "15")
    page.click("[data-gate=chzzk] button")
    page.wait_for_selector("[data-gate=chzzk] .inline-confirm")

    # 7) settings.js: 공통 탭으로 옮겨 의존 확장(치지직 › 다시보기) 함께 끄기 확인 줄 테스트 + 한 화면 1개 규칙
    page.click("#gstab-common")
    page.wait_for_selector("#gspanel-common:not([hidden])")
    assert page.locator(".inline-confirm").count() == 0  # 서브탭 이동 시 이전 확인 줄 정리
    dl_box = page.locator("#gspanel-common .extensions-list input[name=downloads]")
    assert dl_box.is_checked()
    dl_box.uncheck()
    page.wait_for_selector("#gspanel-common .inline-confirm")
    assert page.locator(".inline-confirm").count() == 1
    assert "치지직 › 다시보기" in page.inner_text("#gspanel-common .inline-confirm")
    # 취소 시 체크 복원, 확인 시 의존 확장도 함께 꺼짐
    page.click("#gspanel-common .inline-confirm button:has-text('취소')")
    assert dl_box.is_checked()
    page.click("#gstab-chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    assert page.is_checked("#gspanel-chzzk .extensions-list input[name=replay]")
    page.click("#gstab-common")
    page.wait_for_selector("#gspanel-common:not([hidden])")
    dl_box = page.locator("#gspanel-common .extensions-list input[name=downloads]")
    dl_box.uncheck()
    page.wait_for_selector("#gspanel-common .inline-confirm")
    page.click("#gspanel-common .inline-confirm button.danger")
    assert not dl_box.is_checked()
    page.click("#gstab-chzzk")
    page.wait_for_selector("#gspanel-chzzk:not([hidden])")
    assert not page.is_checked("#gspanel-chzzk .extensions-list input[name=replay]")

    # 8) settings.js: 미저장 확장 변경 후 계정 탭 이동 확인 줄 거쳐 비밀번호 변경 시 alert() 없이 폼 안 알림 후 /login 이동
    page.click("#stab-account")
    page.wait_for_selector("#settings-tabs + .inline-confirm")
    page.click("#settings-tabs + .inline-confirm button.danger")
    page.wait_for_selector("#astab-password")
    page.click("#astab-password")
    page.wait_for_selector("#password-form")
    page.fill("#password-form [name=current]", PASSWORD)
    page.fill("#password-form [name=new]", "new password value 123")
    page.fill("#password-form [name=confirm]", "new password value 123")
    page.click("#password-form button[type=submit]")
    until(page, "document.getElementById('password-result')?.textContent.includes('다시 로그인')")
    page.wait_for_url("**/login", timeout=5000)

    assert page.evaluate("window.__nativePopups") == []
    assert page.dialogs == [] and page.errors == []


def test_replay_downloads_and_catalog_inline_confirms(browser_site):
    """Part D(downloads·catalog): 중복 409 목록 줄바꿈 확인 줄, 작업 내역/전체 취소, 전체 수집/채널 삭제."""
    page = open_page(browser_site, width=1280)
    _install_popup_spy(page)
    fake_catalog(page)

    # /api/replay/status, cancel-active, remove-unfinished, analyze, jobs 목업
    page.route("**/api/replay/status", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"ready": True, "folder": "/rec", "connections": 2, "active": 2, "paused_jobs": 1, "admission": {"open": True}}),
    ))
    page.route("**/api/replay/jobs/remove-unfinished", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps({"removed": 1}),
    ))
    page.route("**/api/replay/cancel-active", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps({"cancelled": 2}),
    ))
    page.route("**/api/replay/analyze", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"id": "an1"}),
    ))
    page.route("**/api/replay/analyses/*", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({
            "id": "an1",
            "status": "completed",
            "items": [{
                "url": "https://example.com/v/1",
                "title": "중복테스트",
                "supports": {"section": False},
                "qualities": [{"id": "best", "label": "최고"}],
            }],
        }),
    ))

    dup_calls = []

    def handle_jobs(route):
        if route.request.method == "POST":
            body = json.loads(route.request.post_data)
            dup_calls.append(body)
            if not body.get("confirm"):
                route.fulfill(
                    status=409, content_type="application/json",
                    body=json.dumps({"error": "중복", "duplicates": ["첫번째 중복 영상", "두번째 중복 영상"]}),
                )
                return
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobs": [{"id": 1}]}))
            return
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobs": [], "counts": {"attention": 0, "active": 2, "failed": 1, "completed": 0}}))

    page.route("**/api/replay/jobs*", handle_jobs)

    open_list(page)
    # 1) catalog.js: 전체 다시 수집 vs 채널 삭제 한 화면 1개 규칙
    page.click("#vl-full")
    page.wait_for_selector("#replay-list-pane .inline-confirm")
    page.click("#vl-manage")  # 채널 지우기는 "채널 관리"를 펼쳐야 보인다
    page.click("#vl-remove")
    assert page.locator(".inline-confirm").count() == 1
    assert "삭제" in page.inner_text("#replay-list-pane .inline-confirm")
    page.click("#replay-list-pane .inline-confirm button:has-text('취소')")

    # 2) downloads.js: 실패·취소 내역 지우기 / 대기·진행 전체 취소 / 주소 받기 409 중복 목록 확인 줄
    page.click("#replay-mode-jobs")  # 작업은 작업 서브탭에 있다
    page.wait_for_selector("#jobs-remove-unfinished:not([disabled])")
    page.click("#jobs-remove-unfinished")
    page.wait_for_selector("#view-replay .inline-confirm")
    page.click("#view-replay .inline-confirm button.primary")
    until(page, "document.querySelector('#view-replay .inline-confirm') === null")

    page.click("#jobs-cancel-all")
    page.wait_for_selector("#view-replay .inline-confirm")
    assert "2개" in page.inner_text("#view-replay .inline-confirm")
    page.click("#view-replay .inline-confirm button.danger")
    until(page, "document.querySelector('#view-replay .inline-confirm') === null")

    page.click("#replay-mode-url")
    page.fill("#analyze-form [name=urls]", "https://example.com/v/1")
    page.click("#analyze-form button[type=submit]")
    page.wait_for_selector("#enqueue-row:not([hidden])")
    page.click("#enqueue")
    page.wait_for_selector("#view-replay .inline-confirm-list")
    items_text = page.eval_on_selector_all("#view-replay .inline-confirm-list li", "els => els.map(e => e.textContent)")
    assert items_text == ["첫번째 중복 영상", "두번째 중복 영상"]
    page.click("#view-replay .inline-confirm button.primary")
    page.wait_for_selector("#toast:has-text('1개를 대기열에 넣었습니다')")
    assert len(dup_calls) == 2 and dup_calls[-1].get("confirm") is True

    assert page.evaluate("window.__nativePopups") == []
    assert page.dialogs == [] and page.errors == []
