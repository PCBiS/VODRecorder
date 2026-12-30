"""치지직 켜기·끄기(opt_out), 활성 확장·녹화 중 거부, 감시 중단·재개, 채널·쿠키 기본 플랫폼."""

import json
import time
from pathlib import Path

import pytest

from conftest import CHANNEL, fast_timings
from live_recorder.core import store as st
from live_recorder.platforms import registry
from test_settings_tabs import browser_site, open_page, until  # noqa: F401
from test_youtube_enable import web

ROOT = Path(__file__).resolve().parents[2]
CH2 = "ab" * 16


def _b12_db(tmp_path: Path) -> Path:
    from test_platform_module import load_fixture

    rec = tmp_path / "rec"
    rec.mkdir(exist_ok=True)
    db = tmp_path / "b12" / "recorder.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    load_fixture("b12_recorder.sql", db, rec)
    return db


def test_existing_db_keeps_chzzk_enabled(tmp_path):
    """기존 DB(platform:disabled 키 없음)를 열면 치지직은 기본 켜짐 상태를 유지한다."""
    db = _b12_db(tmp_path)
    store = st.Store(db, tmp_path / "rec")
    assert store.disabled_platforms() == []
    chzzk = registry.get("chzzk")
    assert chzzk.opt_in is False and chzzk.opt_out is True


def test_chzzk_disable_refused_while_recording(tmp_path, server, tools):
    """녹화 중인 치지직 채널(열린 세션)이 있으면 409로 끄기를 거절한다."""
    with web(tmp_path, server, tools) as site:
        site.login()
        site.h.add_channel(CHANNEL, "녹화중채널", platform="chzzk")
        site.h.store.create_session(channel_id=CHANNEL, live_id="live1", title="방송", output_path="/tmp/a.mp4",
                                    platform="chzzk")
        r = site.call("POST", "/api/platforms/chzzk/disable")
        assert r.status_code == 409
        assert "녹화 중인" in r.json()["detail"]


@pytest.mark.parametrize("exts,label", [
    (("downloads", "clips"), "클립"),
    (("downloads", "replay"), "다시보기"),
])
def test_chzzk_disable_refused_when_required_extension_active(tmp_path, server, tools, exts, label):
    """치지직이 필요한 확장이 켜져 있으면 끄기를 거절하고 확장 이름과 안내를 돌려준다."""
    from test_web import Web

    with Web(tmp_path, server, tools, extensions=exts, timings=fast_timings(min_interval_override=0.0)) as site:
        site.login()
        r = site.call("POST", "/api/platforms/chzzk/disable")
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert label in detail and "확장을 끄고" in detail and "을(를)" not in detail
        assert "치지직 탭에서" in detail


def test_chzzk_disable_keeps_data_stops_polling_blocks_api_and_enable_wakes(tmp_path, server, tools):
    """끄면 채널·쿠키·설정을 남긴 채 감시·API를 멈추고, 켜면 재기동 없이 즉시 감시를 재개한다."""
    with web(tmp_path, server, tools) as site:
        site.login()
        site.h.add_channel(CHANNEL, "치지직채널", platform="chzzk")
        assert site.call("PUT", "/api/cookies?platform=chzzk",
                         json={"NID_AUT": "aut-val", "NID_SES": "ses-val"}).status_code == 200
        site.call("PUT", "/api/platforms/chzzk/gate", json={"scan": 60, "gap": 15})
        # 엔진 루프가 적어도 한 번 이상 감시 요청을 보내게 둔다
        site.wait(lambda: len(server.calls) >= 1, timeout=10, what="초기 치지직 감시 요청")

        r = site.call("POST", "/api/platforms/chzzk/disable")
        assert r.status_code == 200 and r.json()["enabled"] is False

        # 채널·쿠키·게이트 설정은 남아 있다
        assert site.h.store.get_channel(CHANNEL, "chzzk") is not None
        assert site.call("GET", "/api/channels").json()["channels"][0]["channel_id"] == CHANNEL
        assert site.h.store.gate_settings("chzzk") == {"scan": 60.0, "gap": 15.0}
        assert site.call("GET", "/api/cookies?platform=chzzk").status_code == 409
        assert site.call("PUT", "/api/cookies?platform=chzzk",
                         json={"NID_AUT": "a", "NID_SES": "b"}).status_code == 409
        add_r = site.call("POST", "/api/channels", json={"channel_id": CH2, "name": "새", "output_dir": "new",
                                                         "platform": "chzzk"})
        assert add_r.status_code == 409 and "먼저 켜 주십시오" in add_r.json()["detail"]

        # 꺼진 동안 추가 치지직 API 호출이 멈춘다
        settled = len(server.calls)
        time.sleep(0.35)
        assert len(server.calls) == settled

        # 다시 켜면(고지 동의 없이) 즉시 감시 워커를 깨운다
        before_enable = len(server.calls)
        en = site.call("POST", "/api/platforms/chzzk/enable")
        assert en.status_code == 200 and en.json()["enabled"] is True
        site.wait(lambda: len(server.calls) > before_enable, timeout=10, what="다시 켠 뒤 즉시 감시 재개")
        ck = site.call("GET", "/api/cookies?platform=chzzk").json()
        assert ck["NID_AUT"] is True and ck["NID_SES"] is True


def test_channel_add_and_cookie_defaults_when_chzzk_disabled(browser_site):
    """치지직을 끄면 채널 추가·쿠키 화면의 기본 플랫폼이 꺼진 치지직으로 고정되지 않는다."""

    store = browser_site["store"]
    store.set_platform_disabled("chzzk", True)
    page = open_page(browser_site)
    # 0개 켜짐: 채널 추가 버튼이 막히고 안내가 나온다
    page.wait_for_selector("#add-channel")
    page.click("#add-channel")
    page.wait_for_selector("#channel-dialog[open]")
    until(page, "document.querySelector('#channel-form select[name=platform]').value === ''")
    assert page.is_disabled("#channel-form button[type=submit]")
    assert "켜 주십시오" in page.text_content("#channel-error")
    page.click("#channel-cancel")
    # 0개 켜짐: 쿠키 탭은 GET /api/cookies를 부르지 않고 안내를 보인다
    cookie_gets = []
    page.on("request", lambda r: cookie_gets.append(r.url) if "/api/cookies" in r.url else None)
    page.goto(browser_site["url"] + "/#cookies")
    page.wait_for_selector("#view-cookies:not([hidden])")
    until(page, "document.getElementById('cookie-title').textContent.includes('켜진 플랫폼')")
    assert "켜 주십시오" in page.text_content("#cookie-help")
    assert cookie_gets == []
    # 유튜브를 켜면 채널 추가·쿠키 기본 플랫폼이 youtube로 잡힌다
    store.set_platform_enabled("youtube", True)
    page.reload()
    page.goto(browser_site["url"] + "/#channels")
    page.wait_for_selector("#view-channels:not([hidden])")
    page.wait_for_selector("#add-channel")
    page.click("#add-channel")
    page.wait_for_selector("#channel-dialog[open]")
    until(page, "document.querySelector('#channel-form select[name=platform]').value === 'youtube'")
    page.click("#channel-cancel")
    page.goto(browser_site["url"] + "/#cookies")
    page.wait_for_selector("#view-cookies:not([hidden])")
    until(page, "document.getElementById('cookie-platform').value === 'youtube'")
    assert page.errors == []


def test_chzzk_cannot_be_toggled(tmp_path, server, tools):
    with web(tmp_path, server, tools) as site:
        site.login()
        chzzk = [p for p in site.call("GET", "/api/platforms").json()["platforms"] if p["id"] == "chzzk"][0]
        assert chzzk["opt_in"] is False and chzzk["opt_out"] is True and chzzk["enabled"] is True
        r = site.call("POST", "/api/platforms/chzzk/disable")
        assert r.status_code == 200 and r.json()["enabled"] is False
        r = site.call("POST", "/api/platforms/chzzk/enable")
        assert r.status_code == 200 and r.json()["enabled"] is True
        assert site.call("POST", "/api/platforms/nope/enable", json={"agree": True}).status_code == 404
