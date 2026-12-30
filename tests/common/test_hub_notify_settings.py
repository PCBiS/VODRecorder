"""허브 설정(알림 15·로그인 3·파일 관리자 6·격리 1)과 알림 비밀·시험 전송."""

from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from live_recorder.core import secretstore
from live_recorder.core.config import HUB_SETTING_TYPES, HUB_STORED_SETTING_TYPES, Settings
from live_recorder.hub.store import SEED_IMPORTED, SEED_NAME, HubStore
from test_hub_web import SITE, Site, issue

TOKEN = "123456:HUB-TEST-TOKEN-sentinel"
CHAT = "-10099887766"


@pytest.fixture
def hub_site(tmp_path, server, monkeypatch):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    made = []

    def make(**kwargs):
        s = Site(tmp_path, **kwargs)
        s.cfg = type(s.cfg)(
            **{**s.cfg.__dict__, "telegram_api_base": server.base + "/tg", "allow_http": True},
        )
        s.ctx.cfg = s.cfg
        if s.ctx.notifier is not None:
            s.ctx.notifier.cfg = s.cfg
        made.append(s)
        return s

    yield make
    for s in made:
        s.store.close()


def test_hub_setting_types_has_all_25_keys():
    assert len(HUB_SETTING_TYPES) == 25
    expected = {
        "notify_enabled", "notify_dedupe_seconds", "notify_start_failed", "notify_abnormal_end",
        "notify_timemachine_fallback", "notify_codec_changed", "notify_finalize_failed", "notify_disk_low",
        "notify_cookie_expired", "notify_record_start", "notify_record_end", "notify_user_stop",
        "notify_finalize_done", "notify_merge_done", "notify_merge_failed",
        "trusted_proxies", "session_minutes", "login_limit_enabled",
        "fm_enabled", "fm_roots", "fm_readonly", "fm_trash", "fm_show_hidden", "fm_zip_max_gib",
        "dotdir_quarantine_enabled",
    }
    assert set(HUB_SETTING_TYPES) == expected
    assert expected <= set(Settings.keys())


def test_old_three_key_seed_and_full_seed_are_both_accepted(tmp_path):
    old_seed = {"trusted_proxies": ["192.0.2.0/24"], "session_minutes": 90, "login_limit_enabled": False}
    seed_path = tmp_path / "old" / SEED_NAME
    seed_path.parent.mkdir(parents=True)
    seed_path.write_text(json.dumps({"settings": old_seed}), encoding="utf-8")
    store = HubStore(tmp_path / "old" / "hub.sqlite3")
    try:
        assert store.import_seed(seed_path) == SEED_IMPORTED
        got = store.settings()
        assert got["session_minutes"] == 90 and got["login_limit_enabled"] is False
        assert got["trusted_proxies"] == ["192.0.2.0/24"]
        assert got["notify_enabled"] is False and got["fm_enabled"] is False
        assert got["dotdir_quarantine_enabled"] is True
    finally:
        store.close()

    full_seed = {
        **old_seed,
        "notify_enabled": True, "notify_dedupe_seconds": 120, "notify_record_start": False,
        "fm_enabled": True, "fm_roots": ["/srv/videos"], "fm_readonly": True, "fm_trash": True,
        "fm_show_hidden": True, "fm_zip_max_gib": 50, "dotdir_quarantine_enabled": False,
    }
    full_path = tmp_path / "full" / SEED_NAME
    full_path.parent.mkdir(parents=True)
    full_path.write_text(json.dumps({"settings": full_seed}), encoding="utf-8")
    store2 = HubStore(tmp_path / "full" / "hub.sqlite3")
    try:
        assert store2.import_seed(full_path) == SEED_IMPORTED
        got2 = store2.settings()
        assert got2["notify_enabled"] is True and got2["notify_dedupe_seconds"] == 120
        assert got2["notify_record_start"] is False and got2["fm_enabled"] is True
        assert got2["fm_roots"] == ["/srv/videos"] and got2["fm_zip_max_gib"] == 50
        assert got2["dotdir_quarantine_enabled"] is False
    finally:
        store2.close()


def test_hub_settings_routes_require_login_csrf_and_reject_api_keys(hub_site):
    s = hub_site()
    with TestClient(s.app, follow_redirects=False) as client:
        assert client.get("/api/settings").status_code == 401
        assert client.patch("/api/settings", json={"session_minutes": 10}, headers={"Origin": SITE}).status_code == 401
        assert client.put("/api/notify/secret", json={"bot_token": TOKEN}, headers={"Origin": SITE}).status_code == 401
        assert client.post("/api/notify/test", headers={"Origin": SITE}).status_code == 401

        s.login(client)
        # CSRF 없는 변경은 거부
        assert client.patch("/api/settings", json={"session_minutes": 10}, headers={"Origin": SITE}).status_code == 403
        assert client.put("/api/notify/secret", json={"bot_token": TOKEN}, headers={"Origin": SITE}).status_code == 403
        assert client.post("/api/notify/test", headers={"Origin": SITE}).status_code == 403

        # 접근 키로는 허브 설정·비밀·시험 알림이 열리지 않는다
        op_key, _ = issue(s, client, scope="operate")
        for method, path, body in (
            ("GET", "/api/settings", None),
            ("PATCH", "/api/settings", {"session_minutes": 10}),
            ("PUT", "/api/notify/secret", {"bot_token": TOKEN, "chat_id": CHAT}),
            ("POST", "/api/notify/test", None),
        ):
            r = client.request(method, path, json=body, headers={"Authorization": f"Bearer {op_key}", "Origin": SITE})
            assert r.status_code == 403, (method, path, r.status_code, r.text)


def test_hub_settings_validation_notify_secret_and_test_send(hub_site, server, caplog):
    s = hub_site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        got = client.get("/api/settings")
        assert got.status_code == 200
        data = got.json()
        assert set(data["settings"]) == set(HUB_STORED_SETTING_TYPES)
        assert data["telegram"] == {"bot_token": False, "chat_id": False}
        assert len(data["events"]) == 13

        # 모르는 키나 틀린 값이 하나라도 있으면 아무것도 바꾸지 않는다
        bad1 = s.change(client, "PATCH", "/api/settings", json={"session_minutes": 30, "check_interval": 15})
        assert bad1.status_code == 400
        assert client.get("/api/settings").json()["settings"]["session_minutes"] == 60

        bad2 = s.change(client, "PATCH", "/api/settings", json={"session_minutes": 30, "fm_zip_max_gib": 0})
        assert bad2.status_code == 400
        assert client.get("/api/settings").json()["settings"]["session_minutes"] == 60

        # 비밀이 없으면 notify_enabled를 켤 수 없다
        no_secret = s.change(client, "PATCH", "/api/settings", json={"notify_enabled": True, "session_minutes": 25})
        assert no_secret.status_code == 400
        assert client.get("/api/settings").json()["settings"]["notify_enabled"] is False
        assert client.get("/api/settings").json()["settings"]["session_minutes"] == 60

        # 비밀 저장 후에는 켤 수 있고 응답·로그에 비밀 값이 나오지 않는다
        with caplog.at_level(logging.INFO, logger="live_recorder"):
            saved = s.change(client, "PUT", "/api/notify/secret", json={"bot_token": TOKEN, "chat_id": CHAT})
            assert saved.status_code == 200
            assert saved.json() == {"telegram": {"bot_token": True, "chat_id": True}}
            assert TOKEN not in saved.text and CHAT not in saved.text

            enabled = s.change(client, "PATCH", "/api/settings", json={
                "notify_enabled": True, "notify_dedupe_seconds": 60, "fm_enabled": True,
                "fm_roots": ["/srv/archive"], "dotdir_quarantine_enabled": False,
            })
            assert enabled.status_code == 200
            assert enabled.json()["settings"]["notify_enabled"] is True
            assert enabled.json()["settings"]["fm_roots"] == ["/srv/archive"]
            assert enabled.json()["settings"]["dotdir_quarantine_enabled"] is False

            # 알림이 켜진 동안에는 비밀을 비울 수 없다
            clear_fail = s.change(client, "PUT", "/api/notify/secret", json={"bot_token": ""})
            assert clear_fail.status_code == 400
            assert secretstore.telegram_load(s.cfg.telegram_path)["bot_token"] == TOKEN

            # 시험 전송
            tested = s.change(client, "POST", "/api/notify/test")
            assert tested.status_code == 200 and tested.json()["ok"] is True
            assert TOKEN not in tested.text and CHAT not in tested.text

        assert TOKEN not in caplog.text and CHAT not in caplog.text
        assert len(server.tg_messages) == 1
        assert "테스트 알림" in server.tg_messages[0]["text"]


def test_state_reply_carries_notify_fm_and_quarantine_and_updates_next_report(hub_site):
    s = hub_site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        r1 = s.report(client, "chzzk")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["notify_enabled"] is False
        assert d1["dotdir_quarantine_enabled"] is True
        assert d1["fm_enabled"] is False
        assert d1["fm_roots"] == []
        assert d1["fm_readonly"] is False
        assert d1["fm_trash"] is False
        assert d1["fm_show_hidden"] is False
        assert d1["fm_zip_max_gib"] == 100

        # 비밀만 있고 notify_enabled=False면 notify_enabled 답은 거짓
        s.change(client, "PUT", "/api/notify/secret", json={"bot_token": TOKEN, "chat_id": CHAT})
        assert s.report(client, "chzzk", seq=2).json()["notify_enabled"] is False

        # 허브 설정을 바꾸면 다음 상태 보고에 바로 반영된다
        s.change(client, "PATCH", "/api/settings", json={
            "notify_enabled": True, "fm_enabled": True, "fm_roots": ["/srv/rec"],
            "fm_readonly": True, "fm_trash": True, "fm_show_hidden": True, "fm_zip_max_gib": 42,
            "dotdir_quarantine_enabled": False,
        })
        d2 = s.report(client, "chzzk", seq=3).json()
        assert d2["notify_enabled"] is True
        assert d2["dotdir_quarantine_enabled"] is False
        assert d2["fm_enabled"] is True
        assert d2["fm_roots"] == ["/srv/rec"]
        assert d2["fm_readonly"] is True
        assert d2["fm_trash"] is True
        assert d2["fm_show_hidden"] is True
        assert d2["fm_zip_max_gib"] == 42

        # notify_enabled가 켜져 있어도 비밀 파일이 사라지면 알림 불가(False)로 답한다
        s.cfg.telegram_path.unlink()
        assert s.report(client, "chzzk", seq=4).json()["notify_enabled"] is False


def test_broken_telegram_secret_keeps_state_reporting_alive_and_gives_coded_error_in_api(hub_site):
    s = hub_site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        s.change(client, "PUT", "/api/notify/secret", json={"bot_token": TOKEN, "chat_id": CHAT})
        s.change(client, "PATCH", "/api/settings", json={"notify_enabled": True, "fm_enabled": True})
        # 비밀 파일이 깨져도 상태 보고는 500이 되지 않고 알림 불가(False)와 나머지 허브 설정을 정상 답한다
        s.cfg.telegram_path.write_text("{broken", encoding="utf-8")
        rep = s.report(client, "chzzk", seq=1)
        assert rep.status_code == 200, rep.text
        data = rep.json()
        assert data["notify_enabled"] is False
        assert data["fm_enabled"] is True

        # 허브 설정·비밀 경로는 단독 실행과 같이 secret_file_broken 까닭을 담아 답한다
        r_get = client.get("/api/settings")
        assert r_get.status_code == 500 and r_get.json()["code"] == "secret_file_broken"
        assert "깨졌습니다" in r_get.json()["error"]
        r_put = s.change(client, "PUT", "/api/notify/secret", json={"bot_token": TOKEN, "chat_id": CHAT})
        assert r_put.status_code == 500 and r_put.json()["code"] == "secret_file_broken"
        assert "깨졌습니다" in r_put.json()["error"]
