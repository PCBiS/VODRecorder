"""판 보이기와 설정 > 정보.

- 로그인한 화면만 판을 받는다(/api/session). 로그인 없이 열리는 /status·/api/mode에는 판이 없다
- /api/about은 로그인이 필요하고 접근 키로는 열리지 않는다. 프로그램·실행 환경·영상 도구·웹 서버 묶음과 켜진 확장의 판을 준다
- 확장 하나가 정보 줄에서 오류를 내도 나머지는 보인다
"""

import pytest
from fastapi.testclient import TestClient

from live_recorder import __version__
from live_recorder.core import apikeys, extensions
from live_recorder.web import keyauth
from test_api_keys import issue, kcall
from test_web import Web

EXTS = ("downloads", "replay")


@pytest.fixture
def site(tmp_path, server, tools, monkeypatch):
    monkeypatch.delenv(apikeys.ENV_SWITCH, raising=False)
    with Web(tmp_path, server, tools, extensions=EXTS) as w:
        w.login()
        w.bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        yield w


def test_session_has_version_but_public_routes_do_not(site):
    assert site.client.get("/api/session").json()["version"] == __version__
    for path in ("/status", "/api/mode"):
        r = site.bare.get(path)
        assert r.status_code == 200 and __version__ not in r.text, path


def test_about_needs_login_and_not_keys(site):
    assert site.bare.get("/api/about").status_code == 401
    view = issue(site, "view")["value"]
    r = kcall(site, view, "GET", "/api/about")
    assert r.status_code == 403 and r.json()["detail"] == keyauth.NOT_FOR_KEYS


def test_about_lists_main_parts(site):
    r = site.client.get("/api/about")
    assert r.status_code == 200
    data = r.json()
    groups = {g["title"]: {row["label"]: row["value"] for row in g["rows"]} for g in data["groups"]}
    assert list(groups)[:3] == ["프로그램", "실행 환경", "영상 도구"]
    assert __version__ in groups["프로그램"].values()
    env = groups["실행 환경"]
    assert env["Python"][0].isdigit() and env["SQLite"][0].isdigit() and env["OpenSSL"] and env["운영체제"]
    media = groups["영상 도구"]
    assert set(media) == {"FFmpeg", "FFprobe"} and all(media.values())
    assert set(groups["웹 서버 묶음"]) == {"fastapi", "starlette", "uvicorn", "pydantic", "httpx"}
    assert groups["웹 서버 묶음"]["fastapi"][0].isdigit()
    names = [x["name"] for x in data["extensions"]]
    assert names == [n for n in extensions.BUILTIN if n in EXTS]
    assert all(x["title"] and x["version"] for x in data["extensions"])
    # 비밀값·경로는 들어가지 않는다
    text = r.text
    assert str(site.h.cfg.data_dir) not in text and str(site.h.cfg.record_root) not in text


def test_one_extension_error_does_not_hide_the_rest(site, monkeypatch):
    host = site.app.state.extensions
    bad = host.active[0]
    monkeypatch.setattr(type(bad), "about", lambda self, ctx: 1 / 0)
    data = site.client.get("/api/about").json()
    rows = {x["name"]: x["rows"] for x in data["extensions"]}
    assert rows[bad.name] == [] and len(rows) == len(EXTS)
    assert data["groups"][0]["title"] == "프로그램"
