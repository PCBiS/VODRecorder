"""허브의 API 문서와 접근 키 관문."""

from __future__ import annotations

import json
import re
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from live_recorder.hub import docs, filedesk, webapp
from live_recorder.hub.app import HubApp
from live_recorder.web import keyauth
from live_recorder.web.routes.apikeys import GUIDE
from test_hub_web import Site, issue

PLATFORMS = ("chzzk", "youtube", "cime")
NAMES = {p: f"표시이름-{n}" for p, n in zip(PLATFORMS, ("가", "나", "다"))}
ADDRESSES = ("/api/openapi.json", "/api/guide")
EXPECTED = {("GET", "/api/openapi.json"): "view", ("GET", "/api/guide"): "view",
            ("GET", "/api/archive/candidates"): "archive", ("POST", "/api/archive/delete"): "archive",
            ("POST", "/api/archive/notify"): "archive", ("GET", "/api/archive/recording"): "archive"}
BROWSER = {"Accept": "text/html,application/xhtml+xml"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    made = []

    def make(**kwargs):
        s = Site(tmp_path, platforms=PLATFORMS, **kwargs)
        made.append(s)
        return s

    yield make
    for s in made:
        s.store.close()


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


def arrange(s, client, *, on=(), pending_off=(), names=NAMES):
    """플랫폼마다 이름을 실은 보고를 한 번 보낸다. on은 켜기로 고른 것, pending_off는 끄기를 골랐지만 아직 일하는 것."""
    for platform in PLATFORMS:
        s.store.observe(platform, applied_number=0, applied_selected=None, opt_in=False)
        extra = {}
        if platform in on or platform in pending_off:
            s.store.choose(platform, True)
        if platform in pending_off:
            s.store.choose(platform, False)
            extra = {"applied_selection": 1, "applied_selected": True, "selected": True}
        assert s.report(client, platform, name=names[platform], **extra).status_code == 200


def section(text):
    return text.partition("\n## 플랫폼 주소\n")[2].partition("\n## 인증\n")[0]


# ---- 문서의 내용 ----

@pytest.mark.parametrize("on,pending_off", [((), ()), (("cime",), ()), (PLATFORMS, ()), ((), ("youtube",)),
                                            (("chzzk",), ("youtube",))])
def test_both_documents_name_only_the_open_platforms(site, on, pending_off):
    s = site()
    opened = [p for p in PLATFORMS if p in on or p in pending_off]
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        arrange(s, client, on=on, pending_off=pending_off)
        rows = client.get("/api/platforms").json()["platforms"]
        assert [r["id"] for r in rows if r["open"]] == opened
        doc = client.get("/api/openapi.json").json()
        assert doc["x-platforms"] == [{"id": p, "name": NAMES[p], "prefix": f"/p/{p}", "openapi": f"/p/{p}/api/openapi.json",
                                       "guide": f"/p/{p}/api/guide"} for p in opened]
        assert not [path for path in doc["paths"] if path.startswith("/p/")]     # 플랫폼 문서는 합치지 않는다
        raw = client.get("/api/guide").text
        page = client.get("/api/guide", headers=BROWSER).text
        part = section(raw)
        shown = page.partition(">플랫폼 주소</h2>")[2].partition("<h2 ")[0]
        assert shown
        for platform in PLATFORMS:
            for text in (part, shown):
                for mark in (NAMES[platform], f"/p/{platform}", f"/p/{platform}/api/openapi.json"):
                    assert (mark in text) is (platform in opened), (platform, mark)
        if opened:
            assert "접두 뒤에 붙여 부릅니다" in part and "열려 있는 플랫폼이 없습니다." not in part
            assert [line.split(" | ")[1] for line in part.splitlines() if line.startswith("| 표시")] == [f"/p/{p}" for p in opened]
        else:
            assert part.strip() == "열려 있는 플랫폼이 없습니다."


def test_the_platform_list_is_made_anew_for_every_request(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        arrange(s, client, on=("chzzk",))
        assert [p["id"] for p in client.get("/api/openapi.json").json()["x-platforms"]] == ["chzzk"]
        assert "/p/chzzk" in section(client.get("/api/guide").text)
        s.store.choose("chzzk", False)
        s.store.choose("cime", True)
        assert [p["id"] for p in client.get("/api/openapi.json").json()["x-platforms"]] == ["cime"]
        part = section(client.get("/api/guide").text)
        assert "/p/cime" in part and "/p/chzzk" not in part


def test_openapi_holds_exactly_the_hub_routes_a_key_can_open(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        doc = client.get("/api/openapi.json").json()
        found = {(method.upper(), path): op for path, ops in doc["paths"].items() for method, op in ops.items()}
        assert {key: op["x-permission"] for key, op in found.items()} == EXPECTED == docs.KEY_ROUTES
        for (method, path), op in found.items():
            assert op["description"].endswith("필요한 권한: " + {"view": "보기", "archive": "아카이브"}[op["x-permission"]])
            assert op["responses"]["429"] and not op.get("x-chat-read")
        assert doc["security"] == [{"bearer": []}] and "servers" not in doc
        # 세션 전용 경로의 스키마는 싣지 않는다
        assert set(doc["components"]["schemas"]) == {"Error", "DeleteBody", "NotifyBody", "HTTPValidationError",
                                                     "ValidationError"}
        assert not re.search(r"\b[A-Z]{2,3}-\d+", json.dumps(doc, ensure_ascii=False))


def test_the_guide_is_the_shared_text_with_the_platform_section_before_the_first_heading(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        arrange(s, client, on=("cime",))
        raw = client.get("/api/guide")
        assert raw.headers["content-type"] == "text/markdown; charset=utf-8"
        head, mark, rest = raw.text.partition("\n## 플랫폼 주소\n")
        tail = rest[rest.index("\n## 인증\n"):]
        assert mark and head + tail == GUIDE.read_text(encoding="utf-8")          # 아카이브 절까지 한 벌 그대로
        assert "\n## " not in head and "## 허브 전용 아카이브" in tail
        page = client.get("/api/guide", headers=BROWSER)
        assert page.headers["content-type"].startswith("text/html") and '<a href="/api/openapi.json">' not in page.text
        assert 'href="/api/openapi.json">OpenAPI</a>' in page.text and 'href="/static/style.css"' in page.text
        assert "<code>/p/cime/api/openapi.json</code>" in page.text
        forced = client.get("/api/guide?format=md", headers=BROWSER)
        assert forced.headers["content-type"].startswith("text/markdown") and forced.text == raw.text


HOSTILE = "a|b<b>`c`[d](/x)**e**\\"


def test_a_platform_name_cannot_break_the_table_or_the_page(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        arrange(s, client, on=("chzzk", "cime"), names={**NAMES, "chzzk": HOSTILE})
        assert client.get("/api/openapi.json").json()["x-platforms"][0]["name"] == HOSTILE   # 기계용 값은 그대로
        part = section(client.get("/api/guide").text)
        rows = [line for line in part.splitlines() if line.startswith("|")]
        assert len(rows) == 4 and all(line.count("|") == 4 for line in rows if line != "|---|---|---|"), rows
        assert not set("<>`[]*\\") & set(part.replace("/p/<플랫폼>", ""))
        assert "| a｜b＜b＞｀c｀［d］(/x)＊＊e＊＊＼ | /p/chzzk | /p/chzzk/api/openapi.json |" in rows
        page = client.get("/api/guide", headers=BROWSER).text
        shown = page.partition(">플랫폼 주소</h2>")[2].partition("<h2 ")[0]
        assert shown.count("<tr>") == 3 and shown.count("<th>") == 3 and shown.count("<td>") == 6
        assert "a｜b＜b＞｀c｀［d］(/x)＊＊e＊＊＼" in shown
        assert "<b>" not in page and '<a href="/x"' not in page


def test_line_breaks_in_a_name_stay_in_one_row():
    part = docs.platform_section([{"id": "cime", "name": "위\n아래\u2028끝", "prefix": "/p/cime", "openapi": "/o", "guide": "/g"}])
    assert "| 위 아래 끝 | /p/cime | /o |" in part.splitlines()


# ---- 권한과 셈 ----

def test_only_a_signed_in_session_reads_the_documents_without_a_key(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        for path in ADDRESSES:
            assert client.get(path).status_code == 401, path
            assert client.get(path, headers=BROWSER).status_code == 401, path
        s.login(client)
        for path in ADDRESSES:
            assert client.get(path).status_code == 200, path


def test_view_only_hub_refuses_the_documents(site):
    s = site(account=False)
    with TestClient(s.app, follow_redirects=False) as client:
        for path in ADDRESSES:
            got = client.get(path)
            assert got.status_code == 403 and got.json()["view_only"] is True, path


def test_with_the_key_feature_off_only_the_session_reads(site, monkeypatch):
    monkeypatch.setenv("LIVE_RECORDER_API_KEYS", "off")
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        for path in ADDRESSES:
            assert client.get(path, headers=bearer("vr_" + "0" * 43)).status_code == 401
        s.login(client)
        for path in ADDRESSES:
            assert client.get(path).status_code == 200


@pytest.mark.parametrize("scope,chat_read,status", [("view", False, 200), ("operate", False, 200), ("view", True, 200),
                                                    ("archive", False, 403)])
def test_which_keys_read_the_documents(site, scope, chat_read, status):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        if chat_read:                                       # 채팅 읽기는 플랫폼이 선언했을 때만 줄 수 있다
            assert s.report(client, "chzzk", key_extras=["chat_read"]).status_code == 200
        value, row = issue(s, client, scope, chat_read)
        assert row["chat_read"] is chat_read
        client.cookies.clear()
        for path in ADDRESSES:
            got = client.get(path, headers=bearer(value))
            assert got.status_code == status, (path, got.text)
            assert "set-cookie" not in got.headers
            if status == 403:
                assert got.json() == {"detail": keyauth.NOT_FOR_KEYS, "code": "forbidden"}
        wrong = client.get("/api/guide", headers=bearer("vr_" + "0" * 43))
        assert wrong.status_code == 401 and wrong.headers["www-authenticate"] == "Bearer"


def test_nearby_addresses_and_methods_stay_closed_to_keys(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        values = [issue(s, client, scope)[0] for scope in ("view", "operate")]
        client.cookies.clear()
        for value in values:
            for path in ADDRESSES:
                for method in ("HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
                    assert client.request(method, path, headers=bearer(value)).status_code == 403, (method, path)
            # 끝 빗금, 대소문자, 물음표를 경로에 인코딩한 꼴
            for path in ("/api/guide/", "/api/openapi.json/", "/API/guide", "/api/Guide", "/api/OpenAPI.json",
                         "/api/guide%3Fx", "//api/guide", "/api/platforms", "/api/keys", "/api/logs", "/api/settings", "/"):
                assert client.get(path, headers=bearer(value)).status_code == 403, path


def test_reading_counts_against_the_read_limit_and_is_recorded(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        value, row = issue(s, client, "view")
        other, _ = issue(s, client, "operate")

        def uses():
            return next(k for k in client.get("/api/keys").json()["keys"] if k["id"] == row["id"])["uses"]

        for index in range(keyauth.READ_LIMIT):
            assert client.get(ADDRESSES[index % 2], headers=bearer(value)).status_code == 200, index
        assert uses() == keyauth.READ_LIMIT
        for path in ADDRESSES:
            got = client.get(path, headers=bearer(value))
            assert got.status_code == 429 and got.json()["code"] == "rate_limited"
            assert 1 <= int(got.headers["retry-after"]) <= 61
        assert uses() == keyauth.READ_LIMIT + 2                                  # 막힌 요청도 사용 기록에 남는다
        assert s.ctx.key_rates.wait(row["id"], "write") == 0.0                   # 바꾸는 한도는 건드리지 않았다
        assert client.get("/api/guide", headers=bearer(other)).status_code == 200


def test_every_permission_in_the_document_matches_the_gate(site):
    """문서의 `x-permission`마다 그 권한의 키는 401·403이 아니고 다른 쪽 키는 403이다. 문서에 없는 허브 경로는 모두 403이다."""
    s = site()
    s.ctx.postproc = Mock(stop_loop=AsyncMock(), lock_targets=lambda: [])
    s.ctx.desk = filedesk.build(s.ctx)
    app = webapp.create_app(s.ctx)
    with TestClient(HubApp(s.receiver, app), follow_redirects=False) as client:
        s.login(client)
        doc = client.get("/api/openapi.json").json()
        values = {scope: issue(s, client, scope)[0] for scope in ("view", "operate", "archive")}
        client.cookies.clear()
        bodies = {"/api/archive/delete": {"ids": ["a1"]}, "/api/archive/notify": {"text": "시험"}}
        documented = set()
        for path, ops in doc["paths"].items():
            for method, op in ops.items():
                documented.add((method.upper(), path))
                for scope, value in values.items():
                    allowed = (scope == "archive") == (op["x-permission"] == "archive")
                    got = s.change(client, method.upper(), path, headers=bearer(value),
                                   **({"json": bodies[path]} if path in bodies else {}))
                    if allowed:
                        assert got.status_code not in (401, 403), (scope, method, path, got.text)
                    else:
                        assert got.status_code == 403, (scope, method, path)
        routes = set(keyauth.flat_routes(app))
        assert any(path.startswith("/api/files/") for _, path in routes)
        for method, shape in sorted(routes - documented):
            path = re.sub(r"\{[^}]+\}", "item", shape)
            for value in values.values():
                assert s.change(client, method, path, headers=bearer(value)).status_code == 403, (method, path)
