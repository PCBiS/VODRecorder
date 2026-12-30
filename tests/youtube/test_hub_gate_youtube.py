"""허브에 물린 유튜브 플랫폼의 관문과 인증 행렬 시험.

유튜브의 확장(downloads·youtube_video)을 모두 켠 앱을 허브 없이 직접 서명해 점검한다.
허브 몫 폴더(`<자료>/hub`)는 일반 파일로 만들어 두어 읽거나 쓰려 하면 실패한다.
"""

from __future__ import annotations

import json

import pytest

from test_hub_gate import (
    REDIRECTS,
    check_matrix,
    check_refusals,
    make_rig,
    refused,
    routes,
    setup_attached_env,
)
from live_recorder.core import extensions, link
from live_recorder.platforms import registry
from live_recorder.platforms.youtube import platform as yt
from live_recorder.web import hubgate, keyauth, shell

PLATFORM = "youtube"
EXTENSIONS = ["downloads", "youtube_video"]
MIN_ROUTES = 78  # 중심부(허브 몫 제외) + downloads = 79개
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def attached_env(monkeypatch):
    monkeypatch.delenv(yt.ENV_FORBID, raising=False)
    return setup_attached_env(monkeypatch, PLATFORM)


@pytest.fixture
def rig(tmp_path, server, tools, attached_env, monkeypatch):
    yield from make_rig(tmp_path, server, tools, attached_env, None, monkeypatch, EXTENSIONS, platform=PLATFORM)


def test_extensions_match_platform_registry(rig):
    expected = (set(extensions.COMMON) - extensions.HUB_EXTENSIONS) | {
        name for name, (_, _, owner) in registry.EXTENSIONS.items() if owner == PLATFORM
    }
    assert set(EXTENSIONS) == expected
    assert set(extensions.builtin_modules()) - extensions.HUB_EXTENSIONS == expected
    assert {e.name for e in rig.app.state.extensions.active} == expected
    assert registry.get(PLATFORM).opt_in is True


def test_only_the_health_address_answers_without_a_signature(rig):
    for method in ("GET", "HEAD"):
        response = rig.raw(method, hubgate.HEALTH_PATH)
        assert response.status_code == 200 and link.HEADER_REFUSED not in response.headers
    assert rig.raw("GET", hubgate.HEALTH_PATH).json() == {"ok": True}
    for method, target in (("POST", hubgate.HEALTH_PATH), ("GET", hubgate.HEALTH_PATH + "/"), ("GET", "/internal/health2"),
                           ("GET", "/status"), ("GET", "/"), ("GET", "/static/app.js"), ("GET", "/api/mode"),
                           ("GET", "/login"), ("GET", "/api/view/channels")):
        assert refused(rig.raw(method, target), "headers"), (method, target)


def test_every_route_refuses_unsigned_missigned_foreign_and_replayed_requests(rig):
    check_refusals(rig, min_routes=MIN_ROUTES, foreign_platform="cime")


def test_the_auth_matrix_over_the_real_route_table(rig):
    check_matrix(rig, min_routes=MIN_ROUTES)


def test_trailing_slash_variants_never_redirect(rig):
    for method, shape, target in routes(rig.app, min_routes=MIN_ROUTES):
        if method != "GET" or target.endswith("/") or shape.startswith("("):
            continue
        response = rig.send("GET", target + "/")
        assert response.status_code not in REDIRECTS and "location" not in response.headers, (shape, response.status_code)
        assert response.status_code != 500, shape


def test_login_setup_account_and_key_routes_are_not_served(rig):
    shapes = {(method, shape) for method, shape in keyauth.flat_routes(rig.app)}
    roots = shell.hub_root_paths()
    assert [(m, s) for m, s in shapes if shell.is_hub_root(s, roots)] == []
    for gone in (("GET", "/login"), ("GET", "/setup"), ("POST", "/api/setup"), ("POST", "/api/login"),
                 ("POST", "/api/logout"), ("GET", "/api/session"), ("POST", "/api/account/password"), ("GET", "/api/mode"),
                 ("GET", "/api/keys"), ("POST", "/api/keys")):
        assert gone not in shapes, gone
        assert rig.send(gone[0], gone[1]).status_code in (404, 405), gone
    assert ("GET", "/") in shapes and rig.send("GET", "/").status_code == 200
    assert rig.send("GET", "/api/settings").json()["settings"]["trusted_proxies"] == []
    assert rig.send("GET", "/", identity=rig.hub.identity("view")).status_code == 200
    assert rig.app.state.keys is None


def test_log_export_and_views_work_without_reading_hub_owned_files(rig):
    body = json.dumps({"range": "1", "strict": True}).encode()
    response = rig.send("POST", "/api/logs/export", body=body, extra=JSON)
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip", response.text[:200]
    assert response.content[:2] == b"PK"
    assert rig.send("GET", "/api/logs").status_code == 200


def test_api_documents_stay_here_and_carry_the_outer_prefix(rig):
    doc = rig.send("GET", "/api/openapi.json").json()
    assert doc["servers"] == [{"url": f"/p/{PLATFORM}"}] and "/api/channels" in doc["paths"]
    assert not [p for p in doc["paths"] if p.startswith("/api/keys")]
    page = rig.send("GET", "/api/guide", extra={"Accept": "text/html"})
    assert page.status_code == 200 and f'href="/p/{PLATFORM}/api/openapi.json"' in page.text
    assert f'href="/p/{PLATFORM}/static/style.css"' in page.text
    raw = rig.send("GET", "/api/guide?format=md")
    assert raw.status_code == 200 and raw.headers["content-type"].startswith("text/markdown")
    by_key = rig.send("GET", "/api/openapi.json", identity=rig.hub.identity("key"))
    assert by_key.status_code == 200 and by_key.headers[link.HEADER_CHARGE] == "read"
    assert rig.send("GET", "/api/openapi.json", identity=rig.hub.identity("view")).status_code == 403


def test_local_enable_and_disable_are_refused_and_change_nothing(rig):
    before = rig.send("GET", "/api/platforms").json()
    for action in ("enable", "disable"):
        response = rig.send("POST", f"/api/platforms/{PLATFORM}/{action}", body=b'{"agree": true}', extra=JSON)
        assert response.status_code == 409 and "허브" in response.json()["detail"], (action, response.status_code, response.text)
    assert rig.send("GET", "/api/platforms").json() == before
    assert rig.send("POST", "/api/platforms/chzzk/enable").status_code in (400, 404)
    assert rig.send("POST", "/api/platforms/nope/enable").status_code in (400, 404)


def test_without_link_json_opt_in_routes_return_defined_non_500_responses(rig):
    assert not (rig.harness.cfg.instance_dir / "link.json").exists()
    platforms = rig.send("GET", "/api/platforms")
    assert platforms.status_code == 200
    items = platforms.json()["platforms"]
    assert [p["id"] for p in items] == [PLATFORM]
    assert items[0]["opt_in"] is True and items[0]["enabled"] is False
    assert rig.send("GET", "/api/channels").status_code == 200
    assert rig.send("GET", f"/api/cookies?platform={PLATFORM}").status_code == 409
    assert rig.send("POST", "/api/channels/resolve", body=json.dumps({"text": "@someone", "platform": PLATFORM}).encode(),
                    extra=JSON).status_code == 409
    assert rig.send("POST", "/api/channels", body=json.dumps(
        {"channel_id": "UCabcdefghijklmnopqrstuv", "platform": PLATFORM, "name": "시험"}).encode(),
        extra=JSON).status_code == 409
    assert rig.send("PUT", f"/api/platforms/{PLATFORM}/gate", body=json.dumps({"scan": 60, "gap": 5}).encode(),
                    extra=JSON).status_code == 409
    assert rig.send("GET", "/api/replay/kinds").status_code == 200
    assert rig.send("GET", "/api/replay/status").status_code == 200
    assert rig.send("GET", "/api/tools").status_code == 200
    assert rig.send("GET", "/api/extensions").status_code == 200
    jobs = rig.send("POST", "/api/replay/jobs",
                    body=json.dumps({"kind": "youtube", "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"}).encode(),
                    extra=JSON)
    assert jobs.status_code in (400, 409, 422), (jobs.status_code, jobs.text[:200])
