"""시청 확장: 접근 등급. 모든 경로는 로그인한 세션만 쓰고 접근 키·보기 전용 모드로는 열리지 않는다."""

from fastapi.testclient import TestClient

from live_recorder.core.extensions import LOGIN
from live_recorder.ext.chzzk_log_ssalmuk import extension as watch_ext
from live_recorder.web import keyauth
from ssalmuk_fixtures import NAME, WatchSite, fresh_watch_probe, watch_site  # noqa: F401
from test_api_keys import issue

ROUTES = [(r.method, r.path) for r in watch_ext.EXTENSION.access_rules]
SAMPLE = {"/api/watch/rest": {"hours": 1}, "/api/watch/cmd": {"name": "reload"}, "/api/watch/collect": {"id": "a" * 32, "collect": True},
          "/api/watch/config": {"queue": {}}}


def test_rules_are_login_only_without_keys():
    assert len(ROUTES) == 14  # 쿠키 넣기·지우기를 빼고 통나무 모으기·채널 요약·채널 그림을 더했다
    assert not any("cookie" in p for _, p in ROUTES)
    assert all(r.level == LOGIN and r.key == "none" for r in watch_ext.EXTENSION.access_rules)
    assert all(p.startswith("/api/watch/") for _, p in ROUTES)


def test_registered_routes_match_rules(watch_site):
    with watch_site() as s:
        found = {(m, p) for m, p in keyauth.flat_routes(s.app) if p.startswith("/api/watch/")}
        assert found == set(ROUTES)


def test_no_session_no_key_no_csrf(watch_site):
    with watch_site() as s:
        s.live()
        bare = TestClient(s.app, base_url="http://testserver", follow_redirects=False)
        key = issue(type("W", (), {"call": s.call})(), scope="operate")["value"]
        for method, path in ROUTES:
            body = SAMPLE.get(path)
            assert bare.request(method, path, json=body).status_code == 401, (method, path)
            r = bare.request(method, path, json=body, headers={"Authorization": f"Bearer {key}"})
            assert r.status_code == 403 and r.json()["detail"] == keyauth.NOT_FOR_KEYS, (method, path)
            if method != "GET":
                assert s.client.request(method, path, json=body).status_code == 403, (method, path)  # CSRF 없음


def test_view_only_mode_refuses_everything(tmp_path, server, tools, fresh_watch_probe):
    from live_recorder.core import secretstore

    site = WatchSite(tmp_path, server, tools, fresh_watch_probe)
    site.h.cfg.account_path.unlink()  # 관리자 계정이 없는 보기 전용 모드
    assert not secretstore.account_exists(site.h.cfg.account_path)
    with site.client as c:
        for method, path in ROUTES:
            r = c.request(method, path, json=SAMPLE.get(path))
            assert r.status_code == 403 and r.json().get("view_only") is True, (method, path, r.status_code)
    from live_recorder.core import logs

    logs.setup(None, console=False)
    site.w.close()
