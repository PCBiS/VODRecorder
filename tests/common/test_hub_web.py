"""P3-1 묶음 3: 허브의 웹 앱.

로그인·첫 설정·세션·접근 키 관리, 플랫폼 목록·고르기·동의, `/p/<플랫폼>/…`에서 보낸 이를 정하는 관문을 본다.
넘기기는 아직 없다: 시험은 넘기는 자리에 "받은 신원을 그대로 돌려주는" 가짜를 끼워, 허브가 정한 신원이 접점 형식에 맞는지 본다.
"""

from __future__ import annotations

import json
import logging
import secrets

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from live_recorder.core import link, secretstore
from live_recorder.core.config import AppConfig
from live_recorder.hub import forward, keygate, statelink, webapp
from live_recorder.hub.app import HEALTH_PATH, HubApp
from live_recorder.hub.context import HubContext
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import HubStore
from live_recorder.web import auth, keyauth, shell
from test_hub_statelink import make_report, signed

USER, PASSWORD = "admin", "correct horse battery staple"
SITE = "http://testserver"


def peer(platform):
    return Peer(platform, "http", platform, 8080, link.Secret.from_text(secrets.token_urlsafe(36)))


class Site:
    def __init__(self, tmp_path, *, account=True, forward=True, platforms=("chzzk", "cime")):
        self.cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False)
        self.cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
        if account:
            secretstore.create_account(self.cfg.account_path, USER, PASSWORD)
        self.peers = {p: peer(p) for p in platforms}
        self.store = HubStore(self.cfg.hub_db_path)
        self.mono = 100.0
        self.receiver = statelink.StateReceiver(self.peers, self.store, monotonic=lambda: self.mono)
        self.ctx = HubContext(cfg=self.cfg, store=self.store, peers=self.peers, receiver=self.receiver)
        self.seen = []
        self.fail = None
        self.pending_seen = {}
        self.plain = False        # 참이면 넘기기가 전한 응답이 아닌(허브가 만든 것과 같은 종류의) 응답을 돌려준다
        if forward:
            self.ctx.forward = self.echo
        self.inner = webapp.create_app(self.ctx)
        self.app = HubApp(self.receiver, self.inner)
        self.csrf = None

    async def echo(self, request, platform, inner, identity, key):
        """넘기는 자리의 가짜. 허브가 정한 신원을 접점 형식으로 싸 보고(틀리면 여기서 깨진다) 그대로 돌려준다."""
        packed = link.unpack_identity(link.pack_identity(dict(identity)))
        self.seen.append((platform, inner, packed))
        self.pending_seen = dict(self.ctx.key_pending)
        if self.fail is not None:
            raise self.fail
        headers = {"Cache-Control": "max-age=5", link.HEADER_REFUSED: "x"}
        if key is not None:                                     # 플랫폼이 허브에게만 알리는 것: 차감할 종류와 경로 꼴
            headers.update({link.HEADER_CHARGE: "read", link.HEADER_ROUTE: "/api/x"})
        payload = {"platform": platform, "inner": inner, "identity": packed}
        if self.plain:
            return JSONResponse(payload, headers=headers)
        data = json.dumps(payload).encode()
        raw = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
        raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return forward.RelayResponse(iter([data]), 200, raw)      # 넘기기가 전한 플랫폼의 응답

    def select(self, *platforms):
        for platform in platforms:
            self.store.observe(platform, applied_number=0, applied_selected=None, opt_in=False)
            self.store.choose(platform, True)

    def login(self, client):
        response = client.post("/api/login", json={"username": USER, "password": PASSWORD}, headers={"Origin": SITE})
        assert response.status_code == 200, response.text
        self.csrf = client.get("/api/session").json()["csrf"]
        return client

    def report(self, client, platform, **over):
        headers, body = signed(self.peers[platform], make_report(platform, **over), now=int(self.receiver.clock()))
        return client.post(statelink.STATE_PATH, content=body, headers={**headers, "Content-Type": "application/json"})

    def change(self, client, method, path, **kwargs):
        headers = {"Origin": SITE, "X-CSRF-Token": self.csrf or "", **kwargs.pop("headers", {})}
        return client.request(method, path, headers=headers, **kwargs)


@pytest.fixture
def site(tmp_path, monkeypatch):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    made = []

    def make(**kwargs):
        s = Site(tmp_path, **kwargs)
        made.append(s)
        return s

    yield make
    for s in made:
        s.store.close()


def issue(s, client, scope="view", chat_read=False):
    response = s.change(client, "POST", "/api/keys", json={"name": f"시험 {scope}", "scope": scope, "chat_read": chat_read})
    assert response.status_code == 201, response.text
    return response.json()["value"], response.json()["key"]


# ---- 로그인·첫 설정·세션 ----

def test_login_session_logout_and_default_deny(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        assert client.get(HEALTH_PATH).json() == {"ok": True, "role": "hub"}
        assert client.get("/api/mode").json()["mode"] == "login"
        assert client.get("/login").status_code == 200 and client.get("/static/login.js").status_code == 200
        for path in ("/api/session", "/api/keys", "/api/platforms", "/api/no-such-thing"):
            assert client.get(path).status_code == 401, path                       # 기본 거부
        first = client.get("/")
        assert first.status_code == 303 and first.headers["location"] == "/login"
        wrong = client.post("/api/login", json={"username": USER, "password": "x" * 12}, headers={"Origin": SITE})
        assert wrong.status_code == 401 and "set-cookie" not in wrong.headers
        s.login(client)
        assert client.get("/api/session").json()["username"] == USER
        page = client.get("/")
        assert page.status_code == 200 and 'src="/static/app.js"' in page.text and 'id="hub-list"' in page.text
        for name, value in (("Content-Security-Policy", shell.content_security_policy()), ("X-Frame-Options", "DENY"),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")):
            assert page.headers[name] == value
        assert client.post("/api/logout", headers={"Origin": SITE}).status_code == 403       # CSRF 값이 없다
        assert client.post("/api/logout", headers={"X-CSRF-Token": s.csrf, "Origin": "http://evil.example"}).status_code == 403
        assert s.change(client, "POST", "/api/logout").status_code == 200
        assert client.get("/api/session").status_code == 401


def test_first_setup_creates_the_account_in_the_hub_folder(site, capsys):
    s = site(account=False)
    with TestClient(s.app, follow_redirects=False) as client:
        code = s.cfg.setup_code_path.read_text(encoding="utf-8").strip()            # 뜰 때 준비해 알린다
        assert code and s.cfg.setup_code_path.parent == s.cfg.data_dir / "hub" / "secrets"
        mode = client.get("/api/mode").json()
        assert mode["mode"] == "view" and mode["setup"] == "/setup" and mode["setup_code"] is True
        assert client.get("/").headers["location"] == "/setup" and client.get("/setup").status_code == 200
        assert client.get("/api/platforms").status_code == 200                      # 보기 전용: 목록은 보인다
        assert client.post("/api/platforms/chzzk/disable", headers={"Origin": SITE}).status_code == 403
        assert client.get("/api/keys").status_code == 403
        body = {"username": USER, "password": PASSWORD, "password_confirm": PASSWORD, "code": "틀린 코드"}
        assert client.post("/api/setup", json=body, headers={"Origin": SITE}).status_code == 403
        made = client.post("/api/setup", json={**body, "code": code}, headers={"Origin": SITE})
        assert made.status_code == 201 and auth.SESSION_COOKIE in made.headers["set-cookie"]
        assert s.cfg.account_path.is_file() and not s.cfg.setup_code_path.exists()
        assert client.get("/api/session").json()["username"] == USER
    assert code in capsys.readouterr().err


def test_startup_takes_the_account_and_proxy_values_from_the_environment(tmp_path, monkeypatch, site):
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_USER", USER)
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("LIVE_RECORDER_PROXY_SECRET", "p" * 40)
    monkeypatch.setenv("LIVE_RECORDER_ALLOWED_WEB_HOSTS", "rec.example.org")
    s = site(account=False)
    import os

    assert secretstore.account_exists(s.cfg.account_path)
    assert "LIVE_RECORDER_ADMIN_PASSWORD" not in os.environ and "LIVE_RECORDER_PROXY_SECRET" not in os.environ
    assert s.inner.state.proxy_secret is not None
    with TestClient(s.app, follow_redirects=False) as client:
        assert client.get("/api/mode").status_code == 400                           # 허용하지 않은 Host
        assert client.get("/api/mode", headers={"Host": "rec.example.org"}).json()["mode"] == "login"
        # 상태 보고는 안쪽 이름으로 온다: Host 검사·출처 검사·세션 없이 서명만 본다
        s.store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False)
        reply = s.report(client, "chzzk")
        assert reply.status_code == 200 and reply.json()["selection"] == 0
        assert client.get(HEALTH_PATH).status_code == 200
        assert client.post(HEALTH_PATH).status_code == 404 and client.get(statelink.STATE_PATH).status_code == 404


def test_hub_settings_drive_sessions_and_the_login_limit(site):
    s = site()
    s.store.set_settings({"login_limit_enabled": False, "session_minutes": 5, "trusted_proxies": ["198.51.100.7"]})
    with TestClient(s.app, follow_redirects=False) as client:
        for _ in range(8):                                                           # 제한을 끄면 잠기지 않는다
            bad = client.post("/api/login", json={"username": USER, "password": "x" * 12}, headers={"Origin": SITE})
            assert bad.status_code == 401
        s.store.set_settings({"login_limit_enabled": True})
        s.ctx.forget_settings()
        statuses = [client.post("/api/login", json={"username": USER, "password": "x" * 12},
                                headers={"Origin": SITE}).status_code for _ in range(7)]
        assert statuses[-1] == 429 and 401 in statuses                               # 켜면 다섯 번 뒤에 잠긴다


def test_trusted_proxies_and_session_length_come_from_the_hub_settings(site, monkeypatch):
    s = site()
    s.select("chzzk")
    proxy, stranger = "198.51.100.7", "203.0.113.9"
    s.store.set_settings({"trusted_proxies": [proxy], "session_minutes": 1})
    outside = {"Origin": "https://rec.example.org", "X-Forwarded-Host": "rec.example.org", "X-Forwarded-For": "192.0.2.44"}
    body = {"username": USER, "password": PASSWORD}
    with TestClient(s.app, follow_redirects=False, client=(stranger, 50000)) as other:
        # 목록에 없는 주소가 붙인 전달 머리글은 읽지 않는다: 출처가 Host와 달라 거부된다
        assert other.post("/api/login", json=body, headers=outside).status_code == 403
    with TestClient(s.app, follow_redirects=False, client=(proxy, 50000)) as client:
        assert client.post("/api/login", json=body, headers=outside).status_code == 200
        got = client.get("/p/chzzk/api/channels", headers={"X-Forwarded-For": "192.0.2.44"})
        assert got.json()["identity"]["client"] == "192.0.2.44"                    # 신원의 요청자 주소는 프록시가 알려 준 것
        clock = [auth.time.monotonic()]
        monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
        clock[0] += 50
        assert client.get("/api/session").status_code == 200                       # 쓰는 동안은 이어진다
        clock[0] += 61
        assert client.get("/api/session").status_code == 401                       # 1분 넘게 쓰지 않으면 끝난다
    with TestClient(s.app, follow_redirects=False, client=(stranger, 50000)) as other:
        s.store.set_settings({"session_minutes": 0, "trusted_proxies": []})
        s.ctx.forget_settings()
        s.login(other)
        got = other.get("/p/chzzk/api/channels", headers={"X-Forwarded-For": "192.0.2.44"})
        assert got.json()["identity"]["client"] == stranger
        clock[0] += 10 ** 6
        assert other.get("/api/session").status_code == 200                        # 0이면 제한이 없다


def test_every_hub_root_address_has_a_route_here(site):
    """화면 스크립트가 허브 뿌리로 부르는 주소 목록(정본 한 줄)의 항목마다 허브에 실제 경로가 있다."""
    s = site()
    shapes = [shape for _, shape in keyauth.flat_routes(s.inner)]
    roots = shell.hub_root_paths()
    assert len(roots) == 9
    for root in roots:
        assert [x for x in shapes if shell.is_hub_root(x, (root,))], root
    extra = [x for x in shapes if not shell.is_hub_root(x, roots)]
    assert sorted(set(extra)) == ["/", "/api/about", "/api/archive/candidates", "/api/archive/delete", "/api/archive/notify", "/api/archive/recording", "/api/guide", "/api/logs", "/api/logs/export", "/api/notify/secret", "/api/notify/test", "/api/openapi.json", "/api/platforms",
                                  "/api/platforms/{platform}/disable", "/api/platforms/{platform}/enable",
                                  "/api/settings", "/status", "/status/{platform}"]


# ---- 접근 키 ----

def test_keys_are_managed_here_but_open_no_session_route_at_the_hub_root(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        value, row = issue(s, client)
        assert [k["id"] for k in client.get("/api/keys").json()["keys"]] == [row["id"]]
        assert s.cfg.api_keys_path.parent == s.cfg.data_dir / "hub" / "secrets" and value not in s.cfg.api_keys_path.read_text()
        assert client.get("/api/guide").status_code == 200 and client.get("/api/openapi.json").status_code == 200
    with TestClient(s.app, follow_redirects=False) as fresh:                         # 쿠키 없는 프로그램
        bearer = {"Authorization": f"Bearer {value}"}
        for path in ("/api/keys", "/api/platforms", "/api/mode", "/"):
            denied = fresh.get(path, headers=bearer)
            assert denied.status_code == 403 and denied.json()["code"] == "forbidden", path
        wrong = fresh.get("/api/platforms", headers={"Authorization": "Bearer vr_" + "0" * 43})
        assert wrong.status_code == 401 and wrong.headers["www-authenticate"] == "Bearer"


def test_with_the_key_feature_off_bearer_values_mean_nothing(site, monkeypatch):
    monkeypatch.setenv("LIVE_RECORDER_API_KEYS", "off")
    s = site()
    s.select("chzzk")
    assert s.ctx.keys is None and not s.cfg.api_keys_path.exists()
    with TestClient(s.app, follow_redirects=False) as client:
        bearer = {"Authorization": "Bearer vr_" + "0" * 43}
        assert client.get("/api/platforms", headers=bearer).status_code == 401         # 키로 보지 않는다: 세션 없는 요청이다
        assert client.get("/p/chzzk/api/channels", headers=bearer).status_code == 401 and s.seen == []
        s.login(client)
        assert client.get("/api/keys").json()["enabled"] is False
        assert client.get("/p/chzzk/api/channels", headers=bearer).json()["identity"]["auth"] == "session"
    assert not s.cfg.api_keys_path.exists()


def test_a_key_request_to_a_platform_carries_the_key_and_its_waits(site, caplog):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        assert s.report(client, "chzzk", key_extras=["chat_read"]).status_code == 200
        s.store.choose("chzzk", True)
        value, row = issue(s, client, "operate", chat_read=True)
    bearer = {"Authorization": f"Bearer {value}"}
    with TestClient(s.app, follow_redirects=False) as fresh, caplog.at_level(logging.INFO):
        # 쿠키·CSRF·Origin 없이도 된다(브라우저 세션이 아니다)
        got = fresh.post("/p/chzzk/api/channels?x=1", headers=bearer, json={})
        assert got.status_code == 200, got.text
        identity = got.json()["identity"]
        assert identity == {"auth": "key", "prefix": "/p/chzzk", "client": "testclient", "key_id": row["id"],
                            "key_name": row["name"], "key_prefix": row["prefix"], "key_scope": "operate",
                            "key_extras": ["chat_read"], "wait_read_ms": 0, "wait_write_ms": 0}
        assert got.json()["inner"] == "/api/channels" and "set-cookie" not in fresh.cookies
        assert got.headers["cache-control"] == "max-age=5"                           # 넘긴 응답의 Cache-Control은 덮지 않는다
        assert got.headers["x-frame-options"] == "DENY"
        assert not [h for h in got.headers if h.lower().startswith("x-vr-link")]     # 허브에게만 알리는 머리글은 내보내지 않는다
        assert s.pending_seen == {(row["id"], "read"): 1, (row["id"], "write"): 1}   # 넘기는 동안 자리를 잡고 있었다
        assert s.ctx.key_rates.wait(row["id"], "read", pending=59) > 0 and s.ctx.key_rates.wait(row["id"], "write", pending=19) == 0
        # 넘기기가 예외로 끝나도 자리는 풀린다(풀리지 않으면 그 키는 허브를 다시 띄울 때까지 429다). 차감하지 않는다
        s.fail = RuntimeError("넘기다 끊김")
        with pytest.raises(RuntimeError):
            fresh.get("/p/chzzk/api/channels", headers=bearer)
        s.fail = None
        assert s.ctx.key_pending == {} and s.ctx.key_rates.wait(row["id"], "read", pending=58) == 0
        wrong = fresh.get("/p/chzzk/api/channels", headers={"Authorization": "Bearer vr_" + "0" * 43})
        assert wrong.status_code == 401 and len(s.seen) == 2                         # 틀린 키는 넘기지 않는다
        assert fresh.get("/p/nope/api/channels", headers=bearer).status_code == 404
    audit = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
    assert len(audit) == 1 and audit[0].key_prefix == row["prefix"] and audit[0].route == "/api/x" and value not in caplog.text
    assert s.ctx.key_pending == {}
    used = next(k for k in s.ctx.keys.list() if k["id"] == row["id"])
    assert used["uses"] == 1 and used["last_used_at"]                                # 끝까지 간 요청 하나만 사용으로 적는다


def test_key_budget_counts_requests_still_in_flight(site):
    """한도는 끝난 요청으로 차감하지만, 넘겨 놓고 끝나지 않은 요청도 자리를 차지한다(함께 들어온 요청이 한도를 넘지 못하게)."""
    s = site()
    clock = [1000.0]
    s.ctx.key_rates = keyauth.RateLimiter(read=3, write=2, clock=lambda: clock[0])
    key = {"id": "k1", "name": "시험", "prefix": "vr_abcd1", "scope": "view"}
    waits = lambda fields: (fields["wait_read_ms"], fields["wait_write_ms"])            # noqa: E731
    first = keygate.open_request(s.ctx, key, "GET")
    assert waits(first) == (0, 0) and "key_extras" not in first
    assert waits(keygate.open_request(s.ctx, key, "GET")) == (0, 0)
    assert waits(keygate.open_request(s.ctx, key, "POST")) == (0, 0)                  # 읽기 2 진행 중, 쓰기 0
    assert waits(keygate.open_request(s.ctx, key, "POST")) == (1000, 0)               # 바꾸는 요청은 읽기 자리도 잡는다: 읽기 3
    assert waits(keygate.open_request(s.ctx, key, "GET")) == (1000, 1000)             # 쓰기 2 진행 중
    assert s.ctx.key_pending == {("k1", "read"): 5, ("k1", "write"): 2}
    return_all = [("GET", "read"), ("GET", None), ("POST", "write"), ("POST", "read"), ("GET", None)]

    for method, charge in return_all:
        keygate.release(s.ctx, key, method, charge)
    assert s.ctx.key_pending == {}
    # 차감된 것: 읽기 2(채팅 도구 호출처럼 바꾸는 요청이 읽기로 셈해진 것 포함), 쓰기 1. 403·404·429는 차감하지 않는다
    assert s.ctx.key_rates.wait("k1", "read") == 0 and s.ctx.key_rates.wait("k1", "read", pending=1) > 0
    assert s.ctx.key_rates.wait("k1", "write") == 0 and s.ctx.key_rates.wait("k1", "write", pending=1) > 0
    clock[0] += 30
    s.ctx.key_rates.charge("k1", "read")
    assert s.ctx.key_rates.wait("k1", "read") == pytest.approx(30.0)                  # 가장 오래된 것이 창을 벗어날 때까지
    clock[0] += 31
    assert s.ctx.key_rates.wait("k1", "read") == 0


# ---- `/p/<플랫폼>/…`: 보낸 이를 정한다 ----

def test_platform_requests_need_a_session_and_carry_who_sent_them(site):
    s = site()
    s.select("chzzk", "cime")
    with TestClient(s.app, follow_redirects=False) as client:
        page = client.get("/p/chzzk/")
        assert page.status_code == 303 and page.headers["location"] == "/login"        # 화면 문서는 로그인으로
        api = client.get("/p/chzzk/api/channels")
        assert api.status_code == 401 and s.seen == []                                # API는 401(넘기지 않는다)
        for made_here in (page, api, client.get("/p/nope/")):                         # 허브가 스스로 낸 답은 저장하지 않는다
            assert made_here.headers["cache-control"] == "no-store", made_here.status_code
        assert client.get("/p/chzzk/static/app.js").status_code == 303                # 플랫폼의 공개 경로도 허브에서는 로그인 뒤에
        s.login(client)
        got = client.get("/p/chzzk/api/channels?platform=chzzk")
        assert got.json() == {"platform": "chzzk", "inner": "/api/channels",
                              "identity": {"auth": "session", "prefix": "/p/chzzk", "client": "testclient"}}
        assert not [h for h in got.headers if h.lower().startswith("x-vr-link")]     # 플랫폼이 허브에게만 알리는 머리글은 떼고 낸다
        assert client.get("/p/chzzk/").json()["inner"] == "/"
        assert client.get("/p/chzzk/api/files/list?path=a%2Fb/../c").json()["inner"] == "/api/files/list"     # 질의 문자열은 보지 않는다
        assert client.get("/p/chzzk/api/channels/%EA%B0%80").json()["inner"] == "/api/channels/%EA%B0%80"  # 풀지 않은 그대로
        seen = len(s.seen)
        for bad in ("/p/", "/p/CHZZK/", "/p/nope/", "/p/chzzk%2F/", "/p/chzzk/api%2Fkeys", "/p/chzzk/a%5Cb",
                    "/p/chzzk/%2e%2e/x", "/p/chzzk/a/%2E/b", "/p/chzzk/a%00", "/p/chzzk//api/channels", "/p/chzzk/a//b"):
            assert client.get(bad).status_code == 404, bad
        for raw in (b"/p/chzzk/../api/keys", b"/p/chzzk/a/./b", b"/p/chzzk/a/..", b"/p/chzzk/\xea\xb0\x80", b"/p/chzzk/a\\b"):
            assert webapp.split_platform_path(raw) is None, raw                   # 클라이언트가 미리 접어 보내는 꼴은 직접 본다
        assert webapp.split_platform_path(b"/p/chzzk/a/..b/.c") == ("chzzk", "/a/..b/.c")
        assert len(s.seen) == seen
        before = len(s.seen)
        assert client.post("/p/cime/api/channels", json={}, headers={"Origin": SITE}).status_code == 403          # CSRF 없음
        assert client.post("/p/cime/api/channels", json={}, headers={"X-CSRF-Token": s.csrf,
                                                                      "Origin": "http://evil.example"}).status_code == 403
        assert len(s.seen) == before
        assert s.change(client, "POST", "/p/cime/api/channels", json={}).json()["identity"]["prefix"] == "/p/cime"
        # 묶음 받기의 숨은 폼: CSRF 값을 폼 필드로 받는 것은 그 한 경로뿐이다
        form = {"Origin": SITE, "Content-Type": "application/x-www-form-urlencoded"}
        ok = client.post("/p/cime/api/files/download-zip", content=f"csrf_token={s.csrf}&root=a", headers=form)
        assert ok.status_code == 200
        assert client.post("/p/cime/api/files/delete", content=f"csrf_token={s.csrf}", headers=form).status_code == 403
        assert client.post("/p/cime/api/files/download-zip", content="csrf_token=x", headers=form).status_code == 403


def test_a_platform_address_without_the_trailing_slash_moves_permanently_to_the_one_with(site):
    """끝 빗금 없는 `/p/<플랫폼>`의 GET·HEAD는 308(질의 문자열 유지), 없는 플랫폼은 404."""
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        for method in ("GET", "HEAD"):
            got = client.request(method, "/p/chzzk")
            assert got.status_code == 308 and got.headers["location"] == "/p/chzzk/", method
            assert got.headers["cache-control"] == "no-store"
        assert client.get("/p/cime?a=1%2F2&b=%7e").headers["location"] == "/p/cime/?a=1%2F2&b=%7e"
        assert client.get("/p/nope").status_code == 404 and client.get("/p/CHZZK").status_code == 404
        assert client.get("/p/chzzk/x").status_code != 308
        assert client.post("/p/chzzk", headers={"Origin": SITE}).status_code == 404       # 바꾸는 요청은 옮기지 않는다
        assert s.seen == []


def test_only_a_response_the_forwarder_relayed_keeps_its_cache_control(site):
    """허브가 스스로 만든 답은 넘기기를 거친 것처럼 보여도 저장하지 않는다."""
    s = site()
    s.select("chzzk")
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        assert client.get("/p/chzzk/api/channels").headers["cache-control"] == "max-age=5"
        s.plain = True
        assert client.get("/p/chzzk/api/channels").headers["cache-control"] == "no-store"


def test_without_an_account_platform_requests_go_as_view_only(site):
    s = site(account=False)
    s.select("chzzk")
    with TestClient(s.app, follow_redirects=False) as client:
        got = client.get("/p/chzzk/api/view/channels")
        assert got.json()["identity"] == {"auth": "view", "prefix": "/p/chzzk", "client": "testclient"}
        # 바꾸는 요청은 허브가 플랫폼과 같은 꼴로 거부하고 넘기지 않는다(보기 전용에 열리는 바꾸는 경로는 플랫폼에 없다)
        assert client.post("/p/chzzk/api/channels", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
        seen = len(s.seen)
        refused = client.post("/p/chzzk/api/channels", json={}, headers={"Origin": SITE})
        assert refused.status_code == 403 and refused.json()["view_only"] is True and len(s.seen) == seen


def test_until_forwarding_exists_platform_addresses_say_not_ready(site):
    s = site(forward=False)
    s.select("chzzk")
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        got = client.get("/p/chzzk/api/channels")
        assert got.status_code == 503 and got.json()["code"] == "not_ready" and got.headers["cache-control"] == "no-store"
        assert client.get("/p/nope/api/channels").status_code == 404


# ---- 플랫폼 목록·고르기·동의 ----

def test_platform_list_choose_and_consent(site, caplog):
    s = site(platforms=("cime", "chzzk"))
    with TestClient(s.app, follow_redirects=False) as client, caplog.at_level(logging.INFO):
        s.login(client)
        rows = client.get("/api/platforms").json()["platforms"]
        assert [(r["id"], r["prefix"], r["state"], r["selected"], r["chosen"], r["needs_consent"]) for r in rows] == [
            ("cime", "/p/cime", "waiting", False, False, None), ("chzzk", "/p/chzzk", "waiting", False, False, None)]
        # 한 번도 연결되지 않은 플랫폼은 켜지 않는다(고지 동의가 필요한지 아직 모른다)
        early = s.change(client, "POST", "/api/platforms/cime/enable", json={"agree": True})
        assert early.status_code == 409 and early.json()["code"] == "not_reported"
        assert s.store.selection("cime").number == 0
        assert s.report(client, "chzzk", opt_in=False).status_code == 200
        assert s.report(client, "cime", opt_in=True).status_code == 200
        on = s.change(client, "POST", "/api/platforms/chzzk/enable")
        assert on.status_code == 200 and on.json()["platform"]["selected"] is True and on.json()["platform"]["state"] == "ok"
        # 상태: 접점 판이 다른 상대는 version, 보고가 끊기면 lost
        other = link.LINK_VERSION + 1
        headers, wire = signed(s.peers["cime"], make_report("cime", link_version=other, seq=5), now=int(s.receiver.clock()),
                               version=other)
        assert client.post(statelink.STATE_PATH, content=wire, headers={**headers, "Content-Type": "application/json"}).status_code == 200
        states = lambda: {r["id"]: r["state"] for r in client.get("/api/platforms").json()["platforms"]}      # noqa: E731
        assert states() == {"chzzk": "ok", "cime": "version"}
        s.mono += statelink.STALE_AFTER + 1
        assert states() == {"chzzk": "lost", "cime": "lost"}
        assert s.report(client, "chzzk", opt_in=False, seq=6).status_code == 200
        assert s.report(client, "cime", opt_in=True, seq=6).status_code == 200
        assert states() == {"chzzk": "ok", "cime": "ok"}
        need = s.change(client, "POST", "/api/platforms/cime/enable")
        assert need.status_code == 409 and need.json()["code"] == "consent_required"
        assert s.change(client, "POST", "/api/platforms/cime/enable", json={"agree": False}).status_code == 409
        assert s.store.selection("cime").number == 0
        agreed = s.change(client, "POST", "/api/platforms/cime/enable", json={"agree": True})
        assert agreed.status_code == 200 and agreed.json()["platform"]["consented"] is True
        off = s.change(client, "POST", "/api/platforms/cime/disable")
        assert off.json()["platform"]["selected"] is False and off.json()["platform"]["consented"] is True
        assert s.change(client, "POST", "/api/platforms/cime/enable").status_code == 200         # 한 번 한 동의는 남는다
        assert s.store.selection("cime").number == 3
        # 플랫폼은 다음 보고의 답에서 고른 것을 받는다
        assert s.report(client, "cime", opt_in=True, seq=7).json()["selected"] is True
        for bad in ("/api/platforms/nope/enable", "/api/platforms/nope/disable"):
            assert s.change(client, "POST", bad).status_code == 404
        assert s.change(client, "POST", "/api/platforms/chzzk/enable", json={"agree": True, "x": 1}).status_code == 422
        assert client.post("/api/platforms/chzzk/disable", headers={"Origin": SITE}).status_code == 403      # CSRF
    events = [getattr(r, "event", "") for r in caplog.records]
    assert events.count("hub_platform_selected") == 3 and events.count("hub_platform_unselected") == 1


@pytest.mark.parametrize("postproc", [False, True])
def test_hub_serves_postproc_assets_only_with_postproc(site, postproc):
    from unittest.mock import Mock

    from live_recorder.postproc import ASSET_DIR

    s = site()
    if postproc:
        s.ctx.postproc = Mock()
    client = TestClient(webapp.create_app(s.ctx))
    for name in ("reencode.js", "reencode.css"):
        resp = client.get(f"/static/ext/reencode/{name}")
        if postproc:
            assert resp.status_code == 200
            assert resp.content == (ASSET_DIR / "static" / name).read_bytes()
            assert resp.headers["cache-control"] == shell.STATIC_CACHE_CONTROL
        else:
            assert resp.status_code == 404


def test_off_reason_in_api_and_page(site):
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)

        def check(state, message):
            reply = client.get("/p/chzzk/api/channels")
            assert reply.status_code == 409 and reply.json()["state"] == state
            page = client.get("/p/chzzk/")
            assert page.status_code == 409 and message in page.text and "{{" not in page.text
            assert not s.seen

        check("waiting", "아직 플랫폼에서")
        version = link.LINK_VERSION + 1
        headers, wire = signed(s.peers["chzzk"], make_report(link_version=version, selected=True),
                               now=int(s.receiver.clock()), version=version)
        posted = client.post(statelink.STATE_PATH, content=wire, headers={**headers, "Content-Type": "application/json"})
        assert posted.status_code == 200
        check("version", "판이 맞지 않습니다")
        s.mono += statelink.STALE_AFTER + 1
        check("lost", "보고가 끊겼습니다")
        assert s.report(client, "chzzk", seq=2).status_code == 200
        check("off", "다시 켤 수 있습니다")
