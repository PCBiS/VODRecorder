"""허브 설정 화면의 문서와 API."""

from __future__ import annotations

import hashlib
import re

import pytest
from fastapi.testclient import TestClient

from live_recorder import about
from live_recorder.core.config import HUB_STORED_SETTING_TYPES
from live_recorder.hub import filedesk, webapp
from live_recorder.postproc import ASSET_DIR
from live_recorder.web import UI_DIR
from live_recorder.web import app as web_app
from live_recorder.web.page import IndexPage, include_parts, pick_parts
from test_hub_web import SITE, issue, site  # noqa: F401  (fixture)

HUB_TABS = ["platforms", "notify", "files", "general", "account", "about"]


def document(role):
    if role == "hub":
        return webapp.HubPages()().body.decode()
    return IndexPage(UI_DIR, list(web_app.CORE_SCRIPTS), [], role=role)().body.decode()


@pytest.mark.parametrize("role", ["all", "attached", "hub"])
def test_a_document_is_whole_in_every_role(role):
    text = document(role)
    assert "lr-part" not in text and "lr-include" not in text and "/lr-part" not in text
    ids = re.findall(r'\sid="([^"]+)"', text)
    assert len(ids) == len(set(ids))
    for target in re.findall(r'\saria-(?:controls|labelledby)="([^"]+)"', text):
        assert target in ids, target






def test_hub_document_has_no_fragment_cleanup():
    assert 'id="merge-fragments-panel"' not in document("hub")
    assert '/static/views/fragments.js' not in document("hub")


def test_each_screen_has_only_its_own_settings():
    every, attached, hub = (document(role) for role in ("all", "attached", "hub"))
    hub_only = ['id="settings-notify-form"', 'id="telegram-form"', 'id="settings-account-form"', 'id="password-form"',
                'id="apikeys-form"', 'name="fm_roots"', 'name="dotdir_quarantine_enabled"']
    platform_only = ['id="settings-form"', 'id="gstab-common"', 'id="view-channels"']
    shared = ['name="display_date_format"', 'id="about-list"', 'id="export-form"']
    for mark in hub_only:
        assert mark in every and mark in hub and mark not in attached, mark
    for mark in platform_only:
        assert mark in every and mark in attached and mark not in hub, mark
    for mark in shared:
        assert mark in every and mark in attached and mark in hub, mark
    # 플랫폼 켜고 끄기와 파일 탭은 허브로 간다
    for mark in ('id="stab-platforms"', 'id="spanel-platforms"', 'id="platform-switches"'):
        assert mark in hub and mark not in attached and mark not in every, mark
    assert 'id="gstab-platform"' in every and 'id="gstab-platform"' not in attached and 'id="gstab-platform"' not in hub
    for mark in ('id="view-files"', 'data-view="files"'):
        assert mark in every and mark not in attached and mark in hub, mark
    assert re.findall(r'data-view="(\w+)"', hub)[:4] == ["platforms", "files", "logs", "settings"]
    assert re.findall(r'data-stab="(\w+)"', hub) == HUB_TABS


def test_links_to_the_hub_keep_their_address_behind_a_prefix():
    text = IndexPage(UI_DIR, [], [], role="attached")("/p/chzzk").body.decode()
    assert re.findall(r'href="(/#[^"]*)"', text) == ["/#files", "/#settings/notify", "/#settings/files", "/#settings/account"]
    assert 'aria-label="전역설정"><span>전역설정</span>' in text
    assert "/p/chzzk/#" not in text
    assert "/#" not in document("all")


def test_a_missing_part_is_an_error():
    source = "<!-- lr-part:one all,hub -->\nA\n<!-- /lr-part -->\n<!-- lr-part:two attached -->\nB\n<!-- /lr-part -->\n"
    assert pick_parts(source, "all") == "A\n" and pick_parts(source, "attached") == "B\n"
    assert include_parts("x\n  <!-- lr-include:two -->\ny\n", source) == "x\nB\ny\n"
    with pytest.raises(KeyError):
        include_parts("<!-- lr-include:three -->", source)


def test_the_hub_saves_only_the_sent_settings_and_shows_its_own_format(site):  # noqa: F811
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        before = client.get("/api/settings").json()["settings"]
        assert set(before) == set(HUB_STORED_SETTING_TYPES)
        assert client.get("/api/mode").json()["display"] == {"date": "YYYY-MM-DD", "time": "HH:MM"}
        change = {"display_date_format": "M월 D일", "display_time_format": "HH:MM:SS"}
        saved = s.change(client, "PATCH", "/api/settings", json=change)
        assert saved.status_code == 200 and saved.json()["settings"] == {**before, **change}
        assert client.get("/api/mode").json()["display"] == {"date": "M월 D일", "time": "HH:MM:SS"}
        wrong = s.change(client, "PATCH", "/api/settings", json={"session_minutes": 5, "display_date_format": "YYYY"})
        assert wrong.status_code == 400
        assert client.get("/api/settings").json()["settings"] == {**before, **change}
        assert s.change(client, "PUT", "/api/settings", json=change).status_code == 405


def test_the_hub_refuses_a_folder_the_file_manager_would_not_show(site, tmp_path):  # noqa: F811
    s = site()
    s.ctx.desk = filedesk.FileDesk(s.cfg, s.store, s.receiver)
    good, inside = tmp_path / "shared", s.cfg.record_root / "chzzk" / "old"
    good.mkdir()
    inside.mkdir(parents=True)
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        for bad in (tmp_path / "none", s.cfg.data_dir, inside, s.cfg.record_root):
            refused = s.change(client, "PATCH", "/api/settings", json={"fm_enabled": True, "fm_roots": [str(good), str(bad)]})
            assert refused.status_code == 400 and str(bad) in refused.json()["error"], refused.text
        assert client.get("/api/settings").json()["settings"]["fm_enabled"] is False
        saved = s.change(client, "PATCH", "/api/settings", json={"fm_enabled": True, "fm_roots": [str(good)]})
        assert saved.status_code == 200 and saved.json()["settings"]["fm_roots"] == [str(good)]


def test_the_hub_tells_its_versions(site, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(about, "_tool_version", lambda exe: asked.append(exe) or "ffprobe version 9.0.3 Copyright")
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        assert client.get("/api/about").status_code == 401
        s.login(client)
        key, _ = issue(s, client, scope="operate")
        assert client.get("/api/about", headers={"Authorization": f"Bearer {key}", "Origin": SITE}).status_code == 403
        plain = client.get("/api/about").json()
        assert [g["title"] for g in plain["groups"]] == ["프로그램", "실행 환경", "웹 서버 묶음"] and asked == []
        s.ctx.postproc = object()
        with_tools = client.get("/api/about").json()
        s.ctx.postproc = None
        assert {"title": "영상 도구", "rows": [{"label": "FFprobe", "value": "9.0.3"}]} in with_tools["groups"]
        assert asked == [s.cfg.ffprobe]
