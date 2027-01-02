"""P3-1 묶음 3: 허브에 물린 플랫폼의 관문.

허브 없이 본다: 시험이 허브 자리에서 `link.sign_forward`로 직접 서명해 실제 앱(실제 경로 표)에 보낸다.
허브 몫 폴더(`<자료>/hub`)는 일부러 열 수 없게 만들어 둔다(물린 플랫폼은 그 안을 읽지도 쓰지도 않는다).
치지직의 확장(다시보기·클립·채팅·시청)을 모두 켠 앱으로 본다: 확장 경로도 같은 관문을 거친다.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import Harness
from ssalmuk_fixtures import fresh_watch_probe, make_queue  # noqa: F401
from test_chat_integration import chat_dirs  # noqa: F401
from live_recorder import healthcheck, web
from live_recorder.core import link, roles, secretstore
from live_recorder.core.extensions import KEY_NONE, KEY_OPERATE, KEY_VIEW, LOGIN, PUBLIC, VIEW
from live_recorder.instance import scope, state_link
from live_recorder.web import hubgate, keyauth, shell
from live_recorder.web.access import rule_matches
from live_recorder.web.context import WebContext

PLATFORM = "chzzk"
EXTENSIONS = ["downloads", "replay", "clips", "chzzk_chat", "chzzk_log_ssalmuk"]
REDIRECTS = (301, 302, 303, 307, 308)


class HubSide:
    """허브 자리. 넘기는 요청의 머리글을 만든다."""

    def __init__(self, raw: str, platform: str = PLATFORM):
        self.secret = link.Secret.from_text(raw)
        self.platform = platform
        self.boot = link.new_boot(time.time_ns())
        self.seq = 0
        self.earliest = int(time.time()) + 1   # 앱이 뜬 뒤에 만든다: 관문은 뜬 초의 다음 초부터 서명된 것을 받는다

    def identity(self, auth="session", **over):
        data = {"auth": auth, "prefix": f"/p/{self.platform}", "client": "192.0.2.10"}
        if auth == "key":
            data.update(key_id="k1", key_name="시험 키", key_prefix="vr_abcd1", key_scope="view", wait_read_ms=0,
                        wait_write_ms=0)
        data.update(over)
        return link.pack_identity(data)

    def headers(self, method, target, body=b"", *, identity=None, secret=None, platform=None, ts=None, seq=None,
                boot=None, version=link.LINK_VERSION, extra=None):
        """extra는 함께 보낼 요청 머리글이다. 허용 목록의 것은 서명에 묶이고, 돌려주는 머리글에 함께 담는다."""
        if seq is None:
            self.seq += 1
            seq = self.seq
        identity = identity or self.identity()
        ts = max(int(time.time()), self.earliest) if ts is None else ts
        target_bytes = target if isinstance(target, bytes) else target.encode("ascii")
        signature = link.sign_forward(secret or self.secret, platform=platform or self.platform, method=method,
                                      target=target_bytes, ts=ts, boot=boot or self.boot, seq=seq, identity=identity,
                                      body=body, version=version,
                                      headers=[(k.encode("latin-1"), v.encode("latin-1")) for k, v in (extra or {}).items()])
        return {**(extra or {}), link.HEADER_VERSION: str(version), link.HEADER_PLATFORM: platform or self.platform,
                link.HEADER_TIME: str(ts), link.HEADER_BOOT: boot or self.boot, link.HEADER_SEQ: str(seq),
                link.HEADER_IDENTITY: identity, link.HEADER_SIGNATURE: signature}


class Rig:
    def __init__(self, client, hub, harness, app, started):
        self.client, self.hub, self.harness, self.app, self.started = client, hub, harness, app, started

    def send(self, method, target, *, body=b"", extra=None, **sign):
        headers = self.hub.headers(method, target, body, extra=extra, **sign)
        return self.client.request(method, target, content=body, headers=headers)

    def raw(self, method, target, headers=None, body=b""):
        return self.client.request(method, target, content=body, headers=headers or {})


def refused(response, reason=None):
    ok = response.status_code in (403, 413) and link.HEADER_REFUSED in response.headers
    return ok and (reason is None or response.headers[link.HEADER_REFUSED] == reason)


def setup_attached_env(monkeypatch, platform: str = PLATFORM) -> str:
    raw = secrets.token_urlsafe(36)
    monkeypatch.setattr(scope, "_scope", scope.Scope(platform, attached=True))
    monkeypatch.setenv(state_link.URL_ENV, "http://127.0.0.1:9")       # 닿지 않는 허브: 상태 보고는 실패하고 화면은 그대로다
    monkeypatch.setenv(state_link.SECRET_ENV, raw)
    monkeypatch.delenv(state_link.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(state_link.INTERVAL_ENV, "60")
    # 허브 몫의 기동 값을 물린 플랫폼에 잘못 주어도 쓰지 않는다(계정을 만들거나 신뢰할 프록시를 바꾸지 않는다)
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_USER", "admin")
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", "correct horse battery staple")
    monkeypatch.setenv("LIVE_RECORDER_TRUSTED_PROXIES", "198.51.100.7")
    return raw


@pytest.fixture
def attached_env(monkeypatch):
    return setup_attached_env(monkeypatch, PLATFORM)


@pytest.fixture
def rig(tmp_path, server, tools, attached_env, chat_dirs, fresh_watch_probe, monkeypatch):  # noqa: F811
    yield from make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, EXTENSIONS)


def make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, extensions, *,  # noqa: F811
             hidden=(), prepare=None, platform: str = PLATFORM):
    """extensions는 켜져서 떠야 하는 확장, hidden은 켜 두었지만 물린 플랫폼에서는 뜨지 않아야 하는 확장이다."""
    if fresh_watch_probe is not None:
        fresh_watch_probe.setenv("SSALMUK_WORKER_QUEUE", str(make_queue(tmp_path)))
        fresh_watch_probe.setenv("SSALMUK_WORKER_TEST_NOMOUNT", "1")
    h = Harness(tmp_path, server, tools)
    assert h.cfg.platform == platform and h.cfg.attached
    h.store.set_extra({"ext:enabled": [*extensions, *hidden]})
    if prepare is not None:
        prepare(h)
    h.store.close()
    # 허브 몫 폴더를 열 수 없게 한다(시험은 root로 돌아 권한으로는 막히지 않는다): 그 안의 무엇이든 읽거나 쓰려 하면 실패한다
    (h.data / "hub").write_text("허브 폴더가 아니다")
    touched = []
    real_read = secretstore.read_json

    def read_json(path):
        touched.append(path)
        return real_read(path)

    async def no_account(self):
        raise AssertionError("허브에 물린 플랫폼이 계정 파일을 보려 했다")

    monkeypatch.setattr(secretstore, "read_json", read_json)
    monkeypatch.setattr(WebContext, "account_generation", no_account)
    started = int(time.time())
    app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    with TestClient(app, follow_redirects=False) as client:
        for name in ("accept", "accept-encoding"):     # 시험 클라이언트가 스스로 붙이는 값은 서명하지 않은 머리글이다
            del client.headers[name]
        assert {e.name for e in app.state.extensions.active} == set(extensions)  # 하나라도 안 켜지면 행렬이 그 경로를 빠뜨린다
        yield Rig(client, HubSide(attached_env, platform=platform), h, app, started)
    assert (h.data / "hub").is_file()
    # 허브에 물린 플랫폼은 허브 몫 비밀 파일(`telegram.json` 포함)을 열지 않는다
    assert {p.name for p in touched if h.data / "hub" in p.parents} == set()


def routes(app, *, min_routes: int = 100):
    """실제 앱의 경로 표에서 (방식, 꼴, 부를 주소)를 만든다. 경로 값 자리는 x로 채운다."""
    out = [(method, shape, re.sub(r"\{[^}]+\}", "x", shape)) for method, shape in keyauth.flat_routes(app)]
    assert len(out) > min_routes, len(out)
    return out + [("GET", "/static/*", "/static/app.js"), ("GET", "(없는 경로)", "/api/no-such-thing")]


# ---- 무서명 예외와 바깥 관문 ----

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
    check_refusals(rig)


def check_refusals(rig, *, min_routes: int = 100, foreign_platform: str | None = None):
    other = link.Secret.from_text(secrets.token_urlsafe(36))
    foreign = foreign_platform or ("cime" if rig.hub.platform == "youtube" else "youtube")
    for method, shape, target in routes(rig.app, min_routes=min_routes):
        where = (method, shape)
        assert refused(rig.raw(method, target), "headers"), where
        # 계정이 없어도(보기 전용 모드라도) 서명 없이는 읽기도 열리지 않는다. 쿠키·Bearer로도 열리지 않는다
        assert refused(rig.raw(method, target, {"Cookie": "vr_session=x", "Authorization": "Bearer vr_x"})), where
        assert refused(rig.send(method, target, secret=other), "signature"), where
        assert refused(rig.send(method, target, platform=foreign), "platform"), where
        headers = rig.hub.headers(method, target)
        first = rig.raw(method, target, headers)
        assert not refused(first), where
        assert refused(rig.raw(method, target, headers), "reused"), where


def test_what_is_signed_is_the_exact_request(rig):
    target = "/api/view/channels"
    assert rig.send("GET", target).status_code == 200
    stale = int(time.time()) - link.SKEW_SECONDS - 5
    checks = [
        (rig.raw("POST", target, rig.hub.headers("GET", target)), "signature"),                 # 다른 방식
        (rig.raw("GET", target + "?a=1", rig.hub.headers("GET", target)), "signature"),         # 질의를 덧붙임
        (rig.raw("GET", "/api/view/sessions", rig.hub.headers("GET", target)), "signature"),    # 다른 경로
        (rig.raw("GET", target, rig.hub.headers("GET", target), b"x"), "signature"),            # 본문을 덧붙임
        (rig.send("GET", target, ts=stale), "time"),
        # 이 프로세스가 뜨기 전에 서명된 요청(시각 허용 범위 안이라도): 다시 뜨며 잃은 순번 기억의 틈을 막는다
        (rig.send("GET", target, ts=rig.started), "time"),
        (rig.send("GET", target, version=link.LINK_VERSION + 1), "link_version"),
    ]
    for response, reason in checks:
        assert refused(response, reason), (reason, response.status_code, dict(response.headers))
    # 신원을 바꿔 끼우면(같은 서명에 다른 신원) 서명이 맞지 않는다
    headers = rig.hub.headers("GET", "/api/settings", identity=rig.hub.identity("view"))
    headers[link.HEADER_IDENTITY] = rig.hub.identity("session")
    assert refused(rig.raw("GET", "/api/settings", headers), "signature")
    # 같은 이름의 접점 머리글이 둘이면 받지 않는다
    headers = rig.hub.headers("GET", target)
    doubled = list(headers.items()) + [(link.HEADER_IDENTITY, headers[link.HEADER_IDENTITY])]
    assert refused(rig.client.request("GET", target, headers=doubled), "headers")


def test_the_signature_covers_the_raw_path_and_query_bytes(rig):
    """퍼센트 인코딩을 풀기 전의 바이트에 서명을 건다: 한글 파일 이름과 인코딩된 빗금이 든 질의도 그대로 맞는다."""
    name = quote("채널/방송 제목 #1.mp4", safe="")
    target = f"/api/files/list?root=0&path={name}&x=a%2Fb"
    assert "%2F" in target and "%EC" in target
    assert not refused(rig.send("GET", target))
    # 경로 마디가 인코딩돼 있어도 같다(풀어 쓴 경로로 서명을 다시 만들면 허브가 건 서명과 어긋난다)
    encoded = "/api/channels/" + quote("채널 값", safe="") + "/stop"
    response = rig.send("POST", encoded)
    assert not refused(response) and response.status_code in (400, 404, 409)
    # 같은 뜻이지만 바이트가 다른 주소(인코딩을 풀어 쓴 것)로는 그 서명이 맞지 않는다
    headers = rig.hub.headers("GET", target)
    assert refused(rig.raw("GET", target.replace("a%2Fb", "a/b"), headers), "signature")


def test_bodies_are_limited_before_the_signature_and_replayed_to_the_route(rig):
    big = b"x" * (web.app.MAX_BODY + 1)
    response = rig.send("POST", "/api/channels/resolve", body=big)
    assert response.status_code == 413 and refused(response, "too_large")
    # 한도 안의 본문은 서명을 통과한 뒤 경로가 그대로 읽는다(저장까지 된다)
    body = json.dumps({"rewind_seconds": 123}).encode()
    response = rig.send("PATCH", "/api/settings", body=body, extra={"Content-Type": "application/json"})
    assert response.status_code == 200 and rig.send("GET", "/api/settings").json()["settings"]["rewind_seconds"] == 123
    # 쿠키 올리기만 더 큰 한도를 쓴다
    mid = json.dumps({"text": "x" * (web.app.MAX_BODY + 10)}).encode()
    response = rig.send("POST", "/api/cookies/upload", body=mid, extra={"Content-Type": "application/json"})
    assert not refused(response)


def test_body_timeout_refuses_an_incomplete_request_before_it_reaches_the_app(monkeypatch):
    import asyncio

    assert hubgate.BODY_TIMEOUT == 10.0
    monkeypatch.setattr(hubgate, "BODY_TIMEOUT", 0.02)
    hub = HubSide("s" * 40)
    path = "/api/x"
    headers = [(name.lower().encode(), value.encode()) for name, value in hub.headers("POST", path, body=b"ab").items()]
    sent = []

    async def app(scope, receive, send):
        pytest.fail("본문을 다 받기 전에 앱이 실행됐습니다")

    async def send(message):
        sent.append(message)

    async def check():
        waiting = asyncio.Event()
        chunks = iter([{"type": "http.request", "body": b"a", "more_body": True}])

        async def receive():
            chunk = next(chunks, None)
            if chunk is None:
                await waiting.wait()
            return chunk

        gate = hubgate.HubGate(app, secret=hub.secret, platform=PLATFORM, limit=100)
        scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
        await asyncio.wait_for(gate(scope, receive, send), timeout=1)

    asyncio.run(check())
    assert sent[0]["status"] == 408
    response_headers = dict(sent[0]["headers"])
    assert response_headers[b"connection"] == b"close"
    assert response_headers[link.HEADER_REFUSED.lower().encode()] == b"body_timeout"


def test_a_request_taken_before_a_restart_is_not_run_again_within_the_same_second():
    """서명의 시각은 초 단위다. 같은 초 안에서 다시 뜬 관문은 순번을 잊었으므로, 앞서 받은 요청을 또 받으면 안 된다."""
    import asyncio

    ran = []

    async def app(scope, receive, send):
        ran.append(scope["path"])

    second = 1_800_000_000
    clock = [second - 5.0]
    hub = HubSide("s" * 40)

    def boot():
        return hubgate.HubGate(app, secret=link.Secret.from_text("s" * 40), platform=PLATFORM, limit=100, clock=lambda: clock[0])

    def ask(gate, headers):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        asyncio.run(gate({"type": "http", "method": "POST", "path": "/api/x", "raw_path": b"/api/x", "query_string": b"",
                          "headers": raw}, receive, send))
        return dict(sent[0]["headers"])[link.HEADER_REFUSED.lower().encode()].decode() if sent else None

    gate = boot()
    clock[0] = second + 0.05
    taken = hub.headers("POST", "/api/x", ts=second)
    assert ask(gate, taken) is None and ran == ["/api/x"]
    clock[0] = second + 0.40
    gate = boot()                                      # 순번 기억을 잃는다
    assert ask(gate, taken) == "time" and ran == ["/api/x"]
    clock[0] = second + 1.0                            # 다음 초에 서명한 것부터 받는다. 잡아 둔 것은 그 뒤에도 받지 않는다
    assert ask(gate, hub.headers("POST", "/api/x", ts=second + 1)) is None and len(ran) == 2
    assert ask(gate, taken) == "time" and len(ran) == 2


def test_the_gate_stops_reading_a_chunked_body_at_the_limit_and_refuses_other_connection_kinds():
    import asyncio

    reached, sent = [], []

    async def app(scope, receive, send):
        reached.append(scope["type"])

    gate = hubgate.HubGate(app, secret=link.Secret.from_text("s" * 40), platform=PLATFORM, limit=100)
    hub = HubSide("s" * 40)
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        assert calls <= 4, "한도를 넘긴 뒤에도 계속 읽는다"
        return {"type": "http.request", "body": b"x" * 40, "more_body": True}

    async def send(message):
        sent.append(message)

    headers = [(k.lower().encode(), v.encode()) for k, v in hub.headers("POST", "/api/x").items()]
    http = {"type": "http", "method": "POST", "path": "/api/x", "raw_path": b"/api/x", "query_string": b"", "headers": headers}
    asyncio.run(gate(http, receive, send))
    assert calls == 3 and sent[0]["status"] == 413 and reached == []
    # 밝힌 길이가 둘이거나 숫자가 아니면 본문을 읽지 않고 거부한다
    for extra in ([(b"content-length", b"1"), (b"content-length", b"1")], [(b"content-length", b"x")]):
        sent.clear()
        calls = 0
        asyncio.run(gate({**http, "headers": headers + extra}, receive, send))
        assert calls == 0 and sent[0]["status"] in (403, 413) and reached == []
    # 웹소켓은 서명을 실을 자리가 없다: 앱에 닿지 않는다. 기동·종료 알림(lifespan)만 그대로 지나간다
    sent.clear()
    asyncio.run(gate({"type": "websocket", "path": "/ws", "headers": []}, receive, send))
    assert reached == [] and sent == [{"type": "websocket.close", "code": 1008}]
    asyncio.run(gate({"type": "lifespan"}, receive, send))
    assert reached == ["lifespan"]


# ---- 신원에 따른 판정: 실제 경로 표 전부 ----

def test_the_auth_matrix_over_the_real_route_table(rig):
    check_matrix(rig)


def check_matrix(rig, *, min_routes: int = 100):
    access = rig.app.state.access
    view_key = rig.hub.identity("key")
    operate_key = rig.hub.identity("key", key_scope="operate")
    chat_keys = {name: rig.hub.identity("key", key_extras=[name]) for name in ("chat_read", "chat_export")}
    seen = {"session": 0, "view_open": 0, "view_shut": 0, "key_none": 0, "key_view": 0, "key_operate": 0}
    for method, shape, target in routes(rig.app, min_routes=min_routes):
        where = (method, shape)
        level = access.level(method, target)
        perm = access.key(method, target)
        missing = shape == "(없는 경로)"

        def ask(identity):
            response = rig.send(method, target, identity=identity)
            assert not refused(response), where
            assert response.status_code not in REDIRECTS and response.status_code != 401, (where, response.status_code)
            assert "set-cookie" not in response.headers and "location" not in response.headers, where
            assert response.status_code != 500, (where, response.status_code, response.text[:200])   # 경로가 스스로 내는 503은 있다
            return response

        # 세션: 관문이 막지 않는다(경로가 스스로 내는 4xx는 있을 수 있다)
        response = ask(rig.hub.identity("session"))
        assert not (response.status_code == 403 and "view_only" in response.text), where
        seen["session"] += 1
        # 보기 전용(허브에 계정이 없다): PUBLIC·VIEW만 열린다
        response = ask(rig.hub.identity("view"))
        if level in (PUBLIC, VIEW):
            assert not (response.status_code == 403 and "view_only" in response.text), where
            seen["view_open"] += 1
        else:
            assert level == LOGIN and response.status_code == 403 and response.json()["view_only"] is True, where
            seen["view_shut"] += 1
        # 접근 키: 권한 표대로. 실행한 요청에만 차감 표시가 붙는다
        for identity, scope_name in ((view_key, "view"), (operate_key, "operate")):
            response = ask(identity)
            ran = link.HEADER_CHARGE in response.headers
            needs_chat = target.startswith("/api/chat/")
            if missing:
                assert response.status_code == 404 and not ran and link.HEADER_ROUTE not in response.headers, where
            elif perm == KEY_NONE or needs_chat or (perm == KEY_OPERATE and scope_name == "view"):
                assert response.status_code == 403 and response.json()["code"] == "forbidden" and not ran, where
                seen["key_none"] += perm == KEY_NONE
            else:
                assert perm in (KEY_VIEW, KEY_OPERATE) and ran, (where, response.status_code, response.text[:120])
                expected = "write" if method not in ("GET", "HEAD") and target != "/api/chat/mcp" else "read"
                assert response.headers[link.HEADER_CHARGE] == expected, where
                # 경로 꼴은 값을 가린 것이다(같은 주소에 맞는 꼴이 둘이면 표의 앞쪽 것이 나온다)
                told = response.headers[link.HEADER_ROUTE]
                assert told == shape or rule_matches(told, target), (where, told)
                seen["key_view" if perm == KEY_VIEW else "key_operate"] += 1
            if response.status_code >= 400:
                assert set(response.json()) >= {"detail", "code"}, where         # 키 요청의 오류 꼴
        if target.startswith("/api/chat/") and perm != KEY_NONE:
            # 원본 내보내기는 채팅 읽기와 다른 권한이다. 어느 하나가 다른 하나의 경로를 열지 않는다
            needed = "chat_export" if target.startswith("/api/chat/exports") else "chat_read"
            for name, identity in chat_keys.items():
                response = ask(identity)
                assert (link.HEADER_CHARGE in response.headers) is (name == needed), (where, name)
                assert name == needed or response.status_code == 403, (where, name)
    assert all(count > 0 for count in seen.values()), seen


def test_trailing_slash_variants_never_redirect(rig):
    for method, shape, target in routes(rig.app):
        if method != "GET" or target.endswith("/") or shape.startswith("("):
            continue
        response = rig.send("GET", target + "/")
        assert response.status_code not in REDIRECTS and "location" not in response.headers, (shape, response.status_code)
        assert response.status_code != 500, shape      # 넘김이 남아 있으면 관문이 500으로 바꿔 낸다


def test_login_setup_account_and_key_routes_are_not_served(rig):
    shapes = {(method, shape) for method, shape in keyauth.flat_routes(rig.app)}
    roots = shell.hub_root_paths()
    assert "/api/keys" in roots and "/login" in roots and len(roots) == 9
    # 허브 뿌리의 주소 목록(화면 스크립트와 같은 한 줄)에 드는 경로는 물린 플랫폼의 경로 표에 하나도 없다
    assert [(m, s) for m, s in shapes if shell.is_hub_root(s, roots)] == []
    for gone in (("GET", "/login"), ("GET", "/setup"), ("POST", "/api/setup"), ("POST", "/api/login"),
                 ("POST", "/api/logout"), ("GET", "/api/session"), ("POST", "/api/account/password"), ("GET", "/api/mode"),
                 ("GET", "/api/keys"), ("POST", "/api/keys")):
        assert gone not in shapes, gone
        assert rig.send(gone[0], gone[1]).status_code in (404, 405), gone
    assert ("GET", "/") in shapes and rig.send("GET", "/").status_code == 200
    assert rig.send("GET", "/api/settings").json()["settings"]["trusted_proxies"] == []       # 환경변수의 프록시 값은 허브의 것이다
    # 계정이 없는 보기 전용이어도 첫 화면을 첫 설정으로 넘기지 않는다(그 일은 허브가 한다)
    assert rig.send("GET", "/", identity=rig.hub.identity("view")).status_code == 200
    assert rig.app.state.keys is None


def test_log_export_and_views_work_without_reading_hub_owned_files(rig):
    """로그 내보내기와 로그 보기는 계정 이름·설정 코드(허브 몫)를 읽지 않고도 된다(읽으려 하면 끝날 때의 감시에 걸린다)."""
    body = json.dumps({"range": "1", "strict": True}).encode()
    response = rig.send("POST", "/api/logs/export", body=body, extra={"Content-Type": "application/json"})
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip", response.text[:200]
    assert response.content[:2] == b"PK"
    assert rig.send("GET", "/api/logs").status_code == 200


# ---- 키 한도의 세 동작 ----

def test_key_rate_limit_keeps_its_three_behaviours(rig):
    wait_read = rig.hub.identity("key", wait_read_ms=2500)
    wait_write = rig.hub.identity("key", key_scope="operate", wait_write_ms=700, wait_read_ms=0)
    # ① 한도를 넘었으면 실행 전에 429(차감하지 않는다)
    response = rig.send("GET", "/api/channels", identity=wait_read)
    assert response.status_code == 429 and response.headers["retry-after"] == "3"
    assert response.json()["code"] == "rate_limited" and link.HEADER_CHARGE not in response.headers
    assert response.headers[link.HEADER_ROUTE] == "/api/channels"
    response = rig.send("POST", "/api/channels/x/stop", identity=wait_write)
    assert response.status_code == 429 and response.headers["retry-after"] == "1"
    assert link.HEADER_CHARGE not in response.headers
    # 읽기 대기는 쓰기를 막지 않고, 그 반대도 같다
    assert rig.send("GET", "/api/channels", identity=wait_write).headers[link.HEADER_CHARGE] == "read"
    # ② 403·404는 한도와 무관하게 먼저 나가고 차감하지 않는다
    response = rig.send("GET", "/api/settings", identity=wait_read)
    assert response.status_code == 403 and link.HEADER_CHARGE not in response.headers
    response = rig.send("GET", "/api/no-such-thing", identity=wait_read)
    assert response.status_code == 404 and link.HEADER_CHARGE not in response.headers
    response = rig.send("POST", "/api/channels/x/stop", identity=rig.hub.identity("key", wait_write_ms=9000))
    assert response.status_code == 403                                      # 보기 키: 한도보다 권한이 먼저다
    # ③ 채팅 MCP의 POST는 읽기로 센다
    chat = rig.hub.identity("key", key_extras=["chat_read"], wait_write_ms=9000)
    response = rig.send("POST", "/api/chat/mcp", identity=chat, body=b"{}", extra={"Content-Type": "application/json"})
    assert response.status_code != 429 and response.headers[link.HEADER_CHARGE] == "read"
    response = rig.send("POST", "/api/chat/mcp", identity=rig.hub.identity("key", key_extras=["chat_read"], wait_read_ms=1),
                        body=b"{}", extra={"Content-Type": "application/json"})
    assert response.status_code == 429


def test_api_documents_stay_here_and_carry_the_outer_prefix(rig):
    """API 문서 둘은 이 앱의 경로 표로 만들므로 물린 플랫폼이 낸다. 바깥 주소의 접두를 싣는다(키 파일은 읽지 않는다)."""
    doc = rig.send("GET", "/api/openapi.json").json()
    assert doc["servers"] == [{"url": f"/p/{PLATFORM}"}] and "/api/channels" in doc["paths"]
    assert not [p for p in doc["paths"] if p.startswith("/api/keys")]
    page = rig.send("GET", "/api/guide", extra={"Accept": "text/html"})
    assert page.status_code == 200 and f'href="/p/{PLATFORM}/api/openapi.json"' in page.text
    assert f'href="/p/{PLATFORM}/static/style.css"' in page.text
    raw = rig.send("GET", "/api/guide?format=md")
    assert raw.status_code == 200 and raw.headers["content-type"].startswith("text/markdown")
    for name in ("candidates", "delete", "notify"):
        assert f"/api/archive/{name}" in raw.text and f"/api/archive/{name}" in page.text
    by_key = rig.send("GET", "/api/openapi.json", identity=rig.hub.identity("key"))
    assert by_key.status_code == 200 and by_key.headers[link.HEADER_CHARGE] == "read"
    assert rig.send("GET", "/api/openapi.json", identity=rig.hub.identity("view")).status_code == 403


# ---- 켜기·끄기는 허브에서만 ----

def test_local_enable_and_disable_are_refused_and_change_nothing(rig):
    before = rig.send("GET", "/api/platforms").json()
    for action in ("enable", "disable"):
        response = rig.send("POST", f"/api/platforms/{PLATFORM}/{action}", body=b'{"agree": true}',
                            extra={"Content-Type": "application/json"})
        assert response.status_code == 409 and "허브" in response.json()["detail"], action
    assert rig.send("GET", "/api/platforms").json() == before
    assert rig.send("POST", "/api/platforms/nope/enable").status_code in (400, 404)     # 없는(또는 남의) 플랫폼


# ---- 헬스체크가 부를 주소 ----

def test_healthcheck_picks_the_address_for_its_role():
    link_values = {roles.ENV_HUB_URL: "http://hub:8080", roles.ENV_LINK_SECRET_FILE: "/run/secrets/link"}
    assert healthcheck.target({}) == "/status/hub"
    assert healthcheck.target({roles.ENV_ROLE: "all"}) == "/status"
    assert healthcheck.target({roles.ENV_ROLE: "hub"}) == "/status/hub"
    assert healthcheck.target({roles.ENV_ROLE: "platform", roles.ENV_PLATFORM: "chzzk"}) == "/status"
    assert healthcheck.target({roles.ENV_ROLE: "platform", **link_values}) == hubgate.HEALTH_PATH
    assert healthcheck.target({roles.ENV_ROLE: "platform", roles.ENV_LINK_SECRET: " "}) == "/status"   # 빈 값은 주지 않은 것
    assert healthcheck.target({roles.ENV_ROLE: " platform ", roles.ENV_HUB_URL: "http://hub"}) == hubgate.HEALTH_PATH


# ---- 넘기는 요청의 허용 머리글은 서명에 묶인다 ----

# 구현의 상수가 아니라 여기에 따로 적어 둔다: 목록이 바뀌면 시험이 잡는다
SIGNED_HEADERS = ("accept", "accept-language", "accept-encoding", "content-type", "if-none-match", "if-modified-since",
                  "range", "if-range")


@pytest.mark.parametrize("name", SIGNED_HEADERS)
def test_an_allowed_request_header_cannot_be_added_changed_or_removed(rig, name):
    target = "/api/view/channels"

    def status(signed, sent):
        headers = rig.hub.headers("GET", target, extra=signed)
        for key in signed:
            del headers[key]
        return rig.raw("GET", target, {**headers, **sent})

    assert not refused(status({name: "a1"}, {name: "a1"})) and not refused(status({name: ""}, {name: ""}))
    for signed, sent in (({}, {name: "a1"}), ({}, {name: ""}), ({name: ""}, {}), ({name: "a1"}, {}), ({name: "a1"}, {name: "a2"}),
                         ({name: "a1"}, {name: ""})):
        assert refused(status(signed, sent), "signature"), (signed, sent)
    headers = rig.hub.headers("GET", target, extra={name: "a1"})
    assert refused(rig.raw("GET", target, [*headers.items(), (name, "a1")]), "headers")


def test_a_header_that_is_not_allowed_is_not_part_of_the_signature(rig):
    target = "/api/view/channels"
    headers = rig.hub.headers("GET", target)
    assert not refused(rig.raw("GET", target, {**headers, "X-Something": "1", "User-Agent": "other"}))


# ---- 신원의 접두는 자기 플랫폼의 것 ----

@pytest.mark.parametrize("prefix", ["/p/youtube", "/p/chzzk2", "/p/chzz"])
def test_an_identity_with_another_platforms_prefix_is_refused(rig, prefix):
    for auth in ("session", "view", "key"):
        identity = rig.hub.identity(auth, prefix=prefix)
        assert refused(rig.send("GET", "/api/view/channels", identity=identity), "prefix"), (auth, prefix)
    assert not refused(rig.send("GET", "/api/view/channels", identity=rig.hub.identity("session")))


def test_valid_forward_cannot_enter_internal_namespace(rig):
    for path in ("/internal", "/internal/unknown", link.STATE_PATH):
        assert refused(rig.send("POST", path), "headers")
    # 등록된 방향의 경로는 제어 입구가 맡는다. 넘김 머리글로는 제어 요청이 되지 않는다.
    assert rig.send("POST", link.FILE_PATH).status_code == 400
