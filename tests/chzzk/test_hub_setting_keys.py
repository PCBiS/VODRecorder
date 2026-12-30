"""허브에 물린 플랫폼은 허브 몫 설정을 바꾸지 않는다. 그 값은 허브만 읽는다."""

from __future__ import annotations

import json

import pytest

from live_recorder.core.config import HUB_SETTING_TYPES, HUB_STORED_SETTING_TYPES, Settings
from live_recorder.hub import store as hub_store
from live_recorder.splitmigrate import convert
from ssalmuk_fixtures import fresh_watch_probe  # noqa: F401
from test_chat_integration import chat_dirs  # noqa: F401
from test_hub_gate import EXTENSIONS, attached_env, make_rig  # noqa: F401
from test_web import Web

STORED = {"trusted_proxies": ["198.51.100.0/24", "192.0.2.1"], "session_minutes": 30, "login_limit_enabled": True}


@pytest.fixture
def held(tmp_path, server, tools, attached_env, chat_dirs, fresh_watch_probe, monkeypatch):  # noqa: F811
    yield from make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, EXTENSIONS,
                        prepare=lambda h: h.store.set_settings(dict(STORED)))


def _patch(rig, body):
    return rig.send("PATCH", "/api/settings", body=json.dumps(body).encode(), extra={"Content-Type": "application/json"})


def _stored(rig):
    return rig.send("GET", "/api/settings").json()["settings"]


@pytest.mark.parametrize("key, value", [
    ("session_minutes", 31),
    ("login_limit_enabled", False),
    ("trusted_proxies", ["198.51.100.0/24"]),
    ("trusted_proxies", []),
    ("trusted_proxies", ["198.51.100.0/24", "192.0.2.1", "203.0.113.0/24"]),
])
def test_a_changed_hub_setting_is_refused_and_nothing_is_saved(held, key, value):
    before = _stored(held)
    response = _patch(held, {"display_date_format": "YYYY.MM.DD", key: value})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "hub_setting" and "허브에서" in response.json()["error"]
    assert _stored(held) == before


def test_unchanged_hub_settings_are_ignored_and_the_rest_is_saved(held):
    # 화면이 계정 탭의 칸을 모두 보내는 꼴. 목록의 순서·공백·표기가 달라도 같은 값이다
    form = {"session_minutes": 30, "login_limit_enabled": True,
            "trusted_proxies": [" 192.0.2.1/32 ", "198.51.100.7/24"], "display_date_format": "YYYY.MM.DD"}
    response = _patch(held, form)
    assert response.status_code == 200, response.text
    saved = _stored(held)
    assert saved["display_date_format"] == "YYYY.MM.DD"
    assert saved["trusted_proxies"] == ["198.51.100.0/24", "192.0.2.1/32"]       # 저장된 목록은 다시 쓰지 않는다
    assert (saved["session_minutes"], saved["login_limit_enabled"]) == (30, True)


def test_a_patch_without_hub_settings_is_unchanged(held):
    assert _patch(held, {"display_time_format": "HH:MM:SS"}).status_code == 200
    assert _stored(held)["display_time_format"] == "HH:MM:SS"


def test_a_bad_hub_value_is_a_plain_input_error_and_saves_nothing(held):
    before = _stored(held)
    response = _patch(held, {"display_date_format": "YYYY.MM.DD", "session_minutes": -1})
    assert response.status_code == 400, response.text
    assert _stored(held) == before


def test_an_app_without_a_role_still_saves_these_settings(tmp_path, server, tools):
    with Web(tmp_path, server, tools) as w:
        w.login()
        response = w.call("PATCH", "/api/settings", json={"session_minutes": 31, "trusted_proxies": ["192.0.2.1"]})
        assert response.status_code == 200, response.text
        settings = w.client.get("/api/settings").json()["settings"]
        assert (settings["session_minutes"], settings["trusted_proxies"]) == (31, ["192.0.2.1/32"])


def test_the_hub_and_the_converter_take_the_same_list_of_keys():
    assert hub_store._SEED_TYPES == HUB_STORED_SETTING_TYPES == convert.HUB_SETTINGS_SEED_TYPES
    assert set(hub_store.SETTING_DEFAULTS) == set(HUB_STORED_SETTING_TYPES)
    # 화면 모양은 허브와 플랫폼이 저마다 갖는다: 물린 플랫폼이 거절하는 목록에는 없다
    assert set(HUB_STORED_SETTING_TYPES) - set(HUB_SETTING_TYPES) == {"display_date_format", "display_time_format"}
    assert len(HUB_SETTING_TYPES) == 25
    assert hub_store.SETTING_DEFAULTS["trusted_proxies"] == []
    assert hub_store.SETTING_DEFAULTS["session_minutes"] == 60
    assert hub_store.SETTING_DEFAULTS["login_limit_enabled"] is True
    assert hub_store.SETTING_DEFAULTS["notify_enabled"] is False
    assert hub_store.SETTING_DEFAULTS["fm_enabled"] is False
    assert hub_store.SETTING_DEFAULTS["dotdir_quarantine_enabled"] is True
    assert set(HUB_STORED_SETTING_TYPES) <= set(Settings.keys())
