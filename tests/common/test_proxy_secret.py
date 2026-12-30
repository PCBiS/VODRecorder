"""프록시 비밀 헤더: 신뢰할 프록시 주소에서 와도 비밀 헤더가 맞아야 전달 헤더(X-Forwarded-*)를 믿는다.

같은 컴퓨터의 다른 프로세스가 프록시와 같은 주소로 붙어 X-Forwarded-For를 지어내면 로그인 실패 제한(접속자마다)을 피할 수 있었다.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from live_recorder import logmask
from live_recorder import web
from live_recorder.core import childenv
from live_recorder.core.config import ConfigError
from live_recorder.web import auth

from conftest import CHANNEL
from test_web import PASSWORD, USER, Web

SECRET = "s3cr3t-Proxy-Value-0123456789abcdefXYZ"


@pytest.fixture
def site(tmp_path, server, tools):
    with Web(tmp_path, server, tools) as w:
        yield w


def test_read_proxy_secret_rules():
    assert auth.read_proxy_secret({}) is None
    assert auth.read_proxy_secret({auth.PROXY_SECRET_ENV: "   "}) is None
    assert auth.read_proxy_secret({auth.PROXY_SECRET_ENV: f"  {SECRET}\n"}) == SECRET.encode()
    for bad in ("short", "x" * 31, "x" * 20 + " " + "y" * 20, "한글" * 20):
        with pytest.raises(ConfigError):
            auth.read_proxy_secret({auth.PROXY_SECRET_ENV: bad})


def test_secret_is_not_passed_to_children_and_is_masked():
    env = childenv.child_env(source={"PATH": "/bin", auth.PROXY_SECRET_ENV: SECRET, "LIVE_RECORDER_PORT": "8080"})
    assert auth.PROXY_SECRET_ENV not in env and env["LIVE_RECORDER_PORT"] == "8080"
    masked = logmask.Masker(False).text(f"X-Proxy-Secret: {SECRET}")
    assert SECRET not in masked


def test_app_reads_secret_and_forgets_it(tmp_path, server, tools, monkeypatch):
    monkeypatch.setenv(auth.PROXY_SECRET_ENV, SECRET)
    with Web(tmp_path, server, tools) as w:
        assert w.app.state.proxy_secret == SECRET.encode()
        assert auth.PROXY_SECRET_ENV not in os.environ  # 하위 프로세스·진단에 남지 않게 지운다
        assert "proxy_secret_on" in w.h.log_text() and SECRET not in w.h.log_text()


def test_app_refuses_bad_secret(tmp_path, server, tools, monkeypatch):
    monkeypatch.setenv(auth.PROXY_SECRET_ENV, "too-short")
    with pytest.raises(ConfigError):
        with Web(tmp_path, server, tools):
            pass


def test_without_secret_behaviour_is_unchanged(site):
    """비밀 값을 정하지 않으면 예전과 같다(신뢰할 프록시 주소만 본다)."""
    assert site.app.state.proxy_secret is None
    site.h.store.set_settings({"trusted_proxies": ["127.0.0.1"]})

    async def scenario():
        await asyncio.sleep(1.1)
        transport = httpx.ASGITransport(app=site.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            for i in range(5):
                r = await c.post("/api/login", json={"username": USER, "password": "wrong"},
                                 headers={"X-Forwarded-For": f"203.0.113.{i}"})
                assert r.status_code == 401
            r = await c.post("/api/login", json={"username": USER, "password": PASSWORD},
                             headers={"X-Forwarded-For": "203.0.113.200"})
            assert r.status_code == 200  # 비밀 값이 없으면 지어낸 주소로도 제한을 피한다(이 시험이 막으려는 것)

    asyncio.run(scenario())


def test_secret_closes_forwarded_for_bypass(site):
    """비밀 값을 정하면, 비밀 헤더 없이 지어낸 X-Forwarded-For는 무시하고 연결 주소로 센다."""
    site.app.state.proxy_secret = SECRET.encode()
    site.h.store.set_settings({"trusted_proxies": ["127.0.0.1"]})
    auth._mismatch_logged["at"] = None

    async def call(xff: str, password: str, secret: str | None) -> int:
        transport = httpx.ASGITransport(app=site.app, client=("127.0.0.1", 50000))
        headers = {"X-Forwarded-For": xff}
        if secret is not None:
            headers["X-Proxy-Secret"] = secret
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            r = await c.post("/api/login", json={"username": USER, "password": password}, headers=headers)
            return r.status_code

    async def scenario():
        await asyncio.sleep(1.1)
        # 비밀 헤더가 맞는 요청(진짜 프록시): 접속자마다 센다
        for _ in range(5):
            assert await call("198.51.100.7", "wrong", SECRET) == 401
        assert await call("198.51.100.7", PASSWORD, SECRET) == 429
        assert await call("198.51.100.8", PASSWORD, SECRET) == 200
        # 비밀 헤더가 없거나 틀린 요청: 지어낸 주소를 바꿔 가며 보내도 연결 주소(127.0.0.1) 하나로 센다
        for i in range(3):
            assert await call(f"203.0.113.{i}", "wrong", None) == 401
        for i in range(3, 5):
            assert await call(f"203.0.113.{i}", "wrong", "wrong-secret-" + "x" * 30) == 401
        assert await call("203.0.113.99", PASSWORD, None) == 429
        assert await call("203.0.113.98", PASSWORD, SECRET[:-1] + "Q") == 429
        # 진짜 프록시를 거친 다른 접속자는 여전히 된다
        assert await call("198.51.100.9", PASSWORD, SECRET) == 200

    asyncio.run(scenario())
    log = site.h.log_text()
    assert "proxy_secret_mismatch" in log and SECRET not in log
    assert log.count("proxy_secret_mismatch") == 1  # 경고는 10분에 한 번만


def test_secret_gates_secure_cookie_and_forwarded_host(site):
    """Secure 쿠키(X-Forwarded-Proto)와 출처 검사(X-Forwarded-Host)도 비밀 헤더가 맞을 때만 전달 헤더를 본다."""
    site.login()
    csrf = site.csrf
    cookie = site.client.cookies.get(web.SESSION_COOKIE)
    site.app.state.proxy_secret = SECRET.encode()
    site.h.store.set_settings({"trusted_proxies": ["127.0.0.1"]})

    def transport():
        return httpx.ASGITransport(app=site.app, client=("127.0.0.1", 50000))

    async def start(secret: str | None) -> int:
        headers = {"X-CSRF-Token": csrf, "Origin": "https://rec.example.lan", "X-Forwarded-Host": "rec.example.lan"}
        if secret:
            headers["X-Proxy-Secret"] = secret
        async with httpx.AsyncClient(transport=transport(), base_url="http://recorder:8080") as c:
            c.cookies.set(web.SESSION_COOKIE, cookie)
            return (await c.post("/api/channels/" + CHANNEL + "/start", headers=headers)).status_code

    async def login_cookie(secret: str | None) -> str:
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.20"}
        if secret:
            headers["X-Proxy-Secret"] = secret
        async with httpx.AsyncClient(transport=transport(), base_url="http://testserver") as c:
            r = await c.post("/api/login", json={"username": USER, "password": PASSWORD}, headers=headers)
            assert r.status_code == 200
            return r.headers["set-cookie"].lower()

    async def scenario():
        await asyncio.sleep(1.1)
        assert await start(SECRET) == 200
        assert await start(None) == 403          # X-Forwarded-Host를 읽지 않아 Host(recorder:8080)와 Origin이 다르다
        assert await start("nope-" + "y" * 40) == 403
        assert "secure" in await login_cookie(SECRET)
        assert "secure" not in await login_cookie(None)

    asyncio.run(scenario())
    time.sleep(0)


def test_direct_calls_without_forwarded_headers_do_not_warn(site):
    """같은 컴퓨터의 연동 프로그램(예: 아카이브 스크립트)이 전달 헤더 없이 직접 부르면 연결 주소로 보고 경고하지 않는다."""
    site.app.state.proxy_secret = SECRET.encode()
    site.h.store.set_settings({"trusted_proxies": ["127.0.0.1"]})
    auth._mismatch_logged["at"] = None

    async def scenario():
        await asyncio.sleep(1.1)
        transport = httpx.ASGITransport(app=site.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            r = await c.post("/api/login", json={"username": USER, "password": "wrong"})
            assert r.status_code == 401
        assert "proxy_secret_mismatch" not in site.h.log_text()
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            r = await c.post("/api/login", json={"username": USER, "password": "wrong"},
                             headers={"X-Forwarded-Proto": "https"})
            assert r.status_code == 401
        assert site.h.log_text().count("proxy_secret_mismatch") == 1  # 무시한 헤더가 있으면 경고한다

    asyncio.run(scenario())
