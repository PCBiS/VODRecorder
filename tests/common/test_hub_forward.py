"""P3-1 묶음 4: 허브가 `/p/<플랫폼>/…`을 플랫폼으로 넘기기.

신뢰 경계(허브가 플랫폼으로 보내는 요청의 서명과 머리글 허용 목록)라서 실제 소켓으로 본다. 허브(바깥 `HubApp` + 안쪽 앱)와
플랫폼 자리의 작은 ASGI 앱(진짜 `HubGate`로 감쌌다)을 각각 uvicorn으로 스레드에 띄운다. TestClient로는 흘리기·끊김·연결 반납이
드러나지 않는다. 키 요청의 한도는 실제로 물린 플랫폼 앱과의 왕복 시험 하나로 본다.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import http.client
import json
import logging
import re
import secrets
import socket
import threading
import time
import tracemalloc
import zlib
from typing import Any, Iterable
from urllib.parse import parse_qs, quote

import httpx
import pytest
import uvicorn
from starlette.requests import ClientDisconnect, Request

from live_recorder.core import link, secretstore
from live_recorder.core.config import AppConfig
from live_recorder.core.extensions import PUBLIC, VIEW
from live_recorder.core.quietlog import Throttle
from live_recorder.hub import forward, keygate, statelink, webapp
from live_recorder.hub.app import HubApp
from live_recorder.hub.context import HubContext
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import HubStore
from live_recorder.instance import state_link
from live_recorder import web
from live_recorder.recording.engine import Engine
from live_recorder.web import auth, hubgate, keyauth, shell
from conftest import Harness  # noqa: F401
from ssalmuk_fixtures import fresh_watch_probe  # noqa: F401
from test_chat_integration import chat_dirs  # noqa: F401
from test_hub_gate import attached_env, rig  # noqa: F401
from test_hub_statelink import make_report, signed

USER, PASSWORD = "admin", "correct horse battery staple"
MIB = 1024 * 1024
BLOCK = bytes(range(256)) * 256                      # 64 KiB. 큰 응답의 한 조각
CONTACT = {name.lower() for name in (link.HEADER_VERSION, link.HEADER_PLATFORM, link.HEADER_TIME, link.HEADER_BOOT,
                                     link.HEADER_SEQ, link.HEADER_IDENTITY, link.HEADER_SIGNATURE)}
# 요청 머리글 허용 목록(구현의 상수가 아니라 여기에 따로 적어 둔다: 상수가 바뀌면 시험이 잡는다)
ALLOWED_REQUEST = {"accept", "accept-language", "accept-encoding", "content-type", "if-none-match", "if-modified-since",
                   "range", "if-range"}
ALLOWED_RESPONSE = {"content-type", "content-length", "content-encoding", "content-disposition", "content-range",
                    "content-language", "etag", "last-modified", "cache-control", "accept-ranges", "retry-after"}
HARDENING = {"content-security-policy", "x-content-type-options", "referrer-policy", "x-frame-options",
             "permissions-policy", "cross-origin-opener-policy"}
SAFE = ("GET", "HEAD", "OPTIONS")
LOGGER = "live_recorder.hub.forward"


# ---- 실제 소켓의 서버 ----

class Serve:
    """uvicorn 서버 하나를 스레드에서 띄운다. 잡은 소켓을 넘기므로 포트 경쟁이 없다. 포트는 0으로 묶어 얻는다."""

    def __init__(self, app: Any, **config: Any) -> None:
        self.app, self.config = app, config
        self.thread: threading.Thread | None = None

    def start(self) -> "Serve":
        # 띄우지 못하면(소켓이 막힌 경우) 새 포트로 다시 띄운다(상태 보고 시험과 같은 방식의 재시도)
        for attempt in range(4):
            self.sock = socket.socket()
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", 0))
            self.port = self.sock.getsockname()[1]
            self.server = uvicorn.Server(uvicorn.Config(self.app, log_config=None, access_log=False, server_header=False,
                                                        date_header=False, proxy_headers=False, **self.config))
            self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock.dup()]}, daemon=True)
            self.thread.start()
            deadline = time.monotonic() + 20
            while not self.server.started and self.thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            if self.server.started:
                return self
            self.thread.join(5)
            self.sock.close()
        raise AssertionError("서버가 뜨지 않았다")

    def stop(self) -> None:
        if self.thread is not None:
            self.server.should_exit = True
            self.thread.join(20)
            assert not self.thread.is_alive()
            self.thread = None
        self.sock.close()


def dead_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Platform:
    """플랫폼 자리. 진짜 `HubGate`로 감싼 작은 앱이다. 받은 요청을 `seen`에 적어 둔다."""

    def __init__(self, name: str, secret: str, *, limit: int = shell.MAX_BODY) -> None:
        self.name, self.secret = name, secret
        self.seen: list[dict[str, Any]] = []
        self.release = threading.Event()          # 흘리다 멈춘 응답을 이어 가게 한다
        # 관문은 뜬 초의 다음 초부터 서명된 것을 받는다. 시계를 1초 늦춰 띄우자마자 부를 수 있게 한다
        self.serve = Serve(hubgate.HubGate(self.asgi, secret=link.Secret.from_text(secret), platform=name, limit=limit,
                                           clock=lambda: time.time() - 1), lifespan="off")

    @property
    def port(self) -> int:
        return self.serve.port

    async def _reply(self, send: Any, status: int, headers: Iterable[tuple[str, str]], body: bytes = b"") -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.lower().encode(), v.encode("latin-1")) for k, v in headers]})
        await send({"type": "http.response.body", "body": body})

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        message = await receive()
        body = message.get("body", b"")
        path, query = scope["path"], parse_qs(scope["query_string"].decode("latin-1"))
        identity = scope["state"][hubgate.IDENTITY_KEY]
        charge = [(link.HEADER_CHARGE, "read")] if identity["auth"] == "key" else []
        record = {"headers": [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope["headers"]],
                  "raw_path": scope["raw_path"], "query": scope["query_string"], "method": scope["method"], "body": body,
                  "identity": identity, "path": path}
        self.seen.append(record)
        if path == "/big":
            return await self._big(send, int(query["mb"][0]) * MIB)
        if path == "/trickle":
            return await self._trickle(receive, send, record, charge)
        if path == "/hold":
            return await self._hold(receive, send, record, charge)
        if path == "/delay" or (path == "/api/chat/mcp" and "s" in query):
            await asyncio.sleep(float(query["s"][0]))
            return await self._reply(send, 200, [("Content-Type", "text/plain"), ("Content-Length", "4"), *charge], b"late")
        if path == "/setcookie":                          # 쿠키를 심으려는 응답: 보통 답, 넘김, 거부 표지
            kind = query["kind"][0]
            head = [("Set-Cookie", f"plat_{kind}=1; Path=/"), ("Content-Length", "0")]
            if kind == "redirect":
                return await self._reply(send, 302, [*head, ("Location", "/elsewhere")])
            if kind == "refused":
                return await self._reply(send, 403, [*head, (link.HEADER_REFUSED, "signature")])
            return await self._reply(send, 200, head)
        if path == "/unauthorized":
            return await self._reply(send, 401, [("WWW-Authenticate", 'Basic realm="p"'), ("Content-Length", "0")])
        if path == "/shape":                              # 접근 키 요청에 플랫폼이 알려 주는 경로 꼴
            return await self._reply(send, 200, [("Content-Length", "0"), (link.HEADER_CHARGE, "write"),
                                                 (link.HEADER_ROUTE, query["v"][0])])
        if path == "/keycut":                             # 답 머리글을 내기 전 또는 낸 뒤에 끊는다
            if query["after"][0] == "1":
                await send({"type": "http.response.start", "status": 200, "headers": [
                    (b"content-length", b"1000000"), (link.HEADER_CHARGE.lower().encode(), b"read")]})
                await send({"type": "http.response.body", "body": BLOCK, "more_body": True})
            raise RuntimeError("끊김")
        if path == "/cut":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/octet-stream"), (b"content-length", b"1000000")]})
            await send({"type": "http.response.body", "body": BLOCK, "more_body": True})
            raise RuntimeError("흘리다 끊김")               # 연결이 끊긴다
        if path == "/range":
            return await self._range(scope, send)
        if path == "/etag":
            tag = [v for k, v in record["headers"] if k == "if-none-match"]
            if tag == ['"v1"']:
                return await self._reply(send, 304, [("ETag", '"v1"'), ("Cache-Control", "max-age=60")])
            return await self._reply(send, 200, [("ETag", '"v1"'), ("Content-Type", "text/plain"), ("Content-Length", "9")],
                                     b"etag-body")
        if path == "/gz":
            packed = gzip.compress(b"hello " * 1000, mtime=0)
            return await self._reply(send, 200, [("Content-Type", "text/plain"), ("Content-Encoding", "gzip"),
                                                 ("Content-Length", str(len(packed)))], packed)
        if path == "/redirect":
            return await self._reply(send, 302, [("Location", "/elsewhere"), ("Set-Cookie", "r=1")])
        if path == "/cookie":
            data = b'{"ok": true}'
            return await self._reply(send, 200, [
                ("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("Set-Cookie", "plat=secret; Path=/"),
                ("Location", "/inside"), ("X-Internal", "1"), ("X-Powered-By", "x"), ("Cache-Control", "max-age=5"),
                ("ETag", '"e1"'), ("Last-Modified", "Wed, 21 Oct 2015 07:28:00 GMT"), ("Content-Language", "ko"),
                ("Content-Disposition", 'attachment; filename="a.txt"'), ("Accept-Ranges", "bytes"), ("Retry-After", "7"),
                ("Content-Encoding", "identity"), ("Content-Range", "bytes 0-11/12"),
                ("X-VR-Link-Seq", "9"), ("X-VR-Link-Identity", "forged"), ("X-VR-Link-Route", "/api/leak"),
                ("X-VR-Link-Charge", "read")], data)
        return await self._echo(send, scope, record, body, identity)

    async def _echo(self, send: Any, scope: dict[str, Any], record: dict[str, Any], body: bytes, identity: dict[str, Any]) -> None:
        data = json.dumps({"headers": record["headers"], "raw_path": record["raw_path"].decode("latin-1"),
                           "query": record["query"].decode("latin-1"), "method": record["method"],
                           "body_len": len(body), "body_sha": hashlib.sha256(body).hexdigest(),
                           "body": body.decode("latin-1") if len(body) <= 4096 else None,
                           "identity": identity}).encode()
        headers = [("Content-Type", "application/json"), ("Content-Length", str(len(data)))]
        if identity["auth"] == "key":                                  # 플랫폼이 허브에게만 알리는 것: 차감 종류와 경로 꼴
            kind = "read" if scope["method"] in SAFE else "write"
            headers += [(link.HEADER_CHARGE, kind), (link.HEADER_ROUTE, "/api/x/{id}")]
        await self._reply(send, 200, headers, data)

    async def _big(self, send: Any, total: int) -> None:
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/octet-stream"), (b"content-length", str(total).encode())]})
        sent = 0
        while sent < total:
            size = min(len(BLOCK), total - sent)
            sent += size
            await send({"type": "http.response.body", "body": BLOCK[:size], "more_body": sent < total})

    async def _trickle(self, receive: Any, send: Any, record: dict[str, Any], charge: list[tuple[str, str]]) -> None:
        """첫 조각을 보내고, 시험이 풀어 줄 때까지(또는 받는 쪽이 끊을 때까지) 멈춘다."""
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/plain"), *((k.lower().encode(), v.encode()) for k, v in charge)]})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        gone = asyncio.ensure_future(receive())
        deadline = time.monotonic() + 30
        while not self.release.is_set() and not gone.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        if gone.done():
            record["disconnected"] = True
            return
        gone.cancel()
        await send({"type": "http.response.body", "body": b"second", "more_body": False})

    async def _hold(self, receive: Any, send: Any, record: dict[str, Any], charge: list[tuple[str, str]]) -> None:
        """응답 머리글을 시험이 풀어 줄 때까지 붙든다. 그 전에 받는 쪽이 끊으면 적어 둔다."""
        gone = asyncio.ensure_future(receive())
        deadline = time.monotonic() + 30
        while not self.release.is_set() and not gone.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        if gone.done():
            record["disconnected"] = True
            return
        gone.cancel()
        await self._reply(send, 200, [("Content-Length", "4"), *charge], b"held")

    async def _range(self, scope: dict[str, Any], send: Any) -> None:
        data = bytes(i % 251 for i in range(1000))
        want = [v.decode() for k, v in scope["headers"] if k == b"range"]
        head = [("Accept-Ranges", "bytes"), ("Content-Type", "application/octet-stream")]
        if not want:
            return await self._reply(send, 200, [*head, ("Content-Length", "1000")], data)
        start, _, end = want[0].removeprefix("bytes=").partition("-")
        first, last = int(start), min(int(end or 999), 999)
        if first > 999:
            return await self._reply(send, 416, [*head, ("Content-Range", "bytes */1000"), ("Content-Length", "0")])
        part = data[first:last + 1]
        await self._reply(send, 206, [*head, ("Content-Range", f"bytes {first}-{last}/1000"), ("Content-Length", str(len(part)))], part)


# ---- 허브와 그 클라이언트 ----

class Reply:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status, self.headers, self.body = status, headers, body

    def all(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k == name.lower()]

    def one(self, name: str) -> str | None:
        values = self.all(name)
        assert len(values) <= 1, name
        return values[0] if values else None

    @property
    def names(self) -> set[str]:
        return {k for k, _ in self.headers}

    def json(self) -> Any:
        return json.loads(self.body)


class Hub:
    """실제 소켓의 허브(바깥 `HubApp` + 안쪽 앱)와 넘기기. 로그인한 세션으로 요청하는 클라이언트를 겸한다."""

    def __init__(self, tmp_path: Any, peers: dict[str, Peer], *, max_connections: int = 2, rates: Any = None,
                 transport: httpx.AsyncBaseTransport | None = None, account: bool = True) -> None:
        self.peers = peers
        self.cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False)
        self.cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
        if account:
            secretstore.create_account(self.cfg.account_path, USER, PASSWORD)
        self.store = HubStore(self.cfg.hub_db_path)
        self.receiver = statelink.StateReceiver(peers, self.store)
        self.ctx = HubContext(cfg=self.cfg, store=self.store, peers=peers, receiver=self.receiver)
        if rates is not None:
            self.ctx.key_rates = rates
        self.forwarder = forward.Forwarder(self.ctx, max_connections=max_connections, transport=transport)
        self.ctx.forward = self.forwarder
        self.serve = Serve(HubApp(self.receiver, webapp.create_app(self.ctx)), timeout_graceful_shutdown=5)
        self.cookie = ""
        self.csrf = ""
        self._seq: dict[str, int] = {}
        self._made: list[str] = []
        self.clients: list[httpx.AsyncClient] = []

    def start(self) -> "Hub":
        self.serve.start()
        self.url = f"http://127.0.0.1:{self.serve.port}"
        return self

    def stop(self) -> None:
        self.clients = list(self.forwarder._clients.values())
        self.serve.stop()
        self.store.close()

    # 요청
    def open(self, method: str, target: str, headers: Iterable[tuple[str, str]] = (), body: bytes = b"", *,
             auth: Any = "session", csrf: bool = True, chunked: bool = False, wait: bool = True,
             timeout: float = 30.0) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse | None]:
        conn = http.client.HTTPConnection("127.0.0.1", self.serve.port, timeout=timeout)
        conn.putrequest(method, target, skip_accept_encoding=True)
        pairs = list(headers)
        sent = {k.lower() for k, _ in pairs}
        for name, value in pairs:
            conn.putheader(name, value)
        if auth == "session":
            conn.putheader("Cookie", f"{auth_module_cookie()}={self.cookie}")
            if method not in SAFE:
                conn.putheader("Origin", self.url)
                if csrf and "x-csrf-token" not in sent:
                    conn.putheader("X-CSRF-Token", self.csrf)
        elif isinstance(auth, tuple):
            conn.putheader("Authorization", f"Bearer {auth[1]}")
        if chunked:
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders(iter([body[:len(body) // 2], body[len(body) // 2:]]), encode_chunked=True)
        else:
            if body or method in ("POST", "PUT", "PATCH"):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body or None)
        return conn, (conn.getresponse() if wait else None)

    def request(self, method: str, target: str, headers: Iterable[tuple[str, str]] = (), body: bytes = b"", **kw: Any) -> Reply:
        conn, response = self.open(method, target, headers, body, **kw)
        assert response is not None
        try:
            return Reply(response.status, [(k.lower(), v) for k, v in response.getheaders()], response.read())
        finally:
            conn.close()

    def get(self, target: str, headers: Iterable[tuple[str, str]] = (), **kw: Any) -> Reply:
        return self.request("GET", target, headers, **kw)

    def login(self) -> None:
        reply = self.request("POST", "/api/login", [("Content-Type", "application/json"), ("Origin", self.url)],
                             json.dumps({"username": USER, "password": PASSWORD}).encode(), auth="none")
        assert reply.status == 200, reply.body
        cookie = reply.all("set-cookie")[0]
        assert cookie.startswith(auth_module_cookie() + "=")
        self.cookie = cookie.split(";", 1)[0].split("=", 1)[1]
        self.csrf = self.request("GET", "/api/session").json()["csrf"]

    def report(self, platform: str, *, extras: tuple[str, ...] = (), features: Iterable[str] = ("state", link.FORWARD), version: int | None = None) -> None:
        """허브에 실제 서명 보고를 넣는다."""
        self._seq[platform] = self._seq.get(platform, 0) + 1
        version = link.LINK_VERSION if version is None else version
        report = make_report(platform, key_extras=list(extras), features=list(features), link_version=version, seq=self._seq[platform])
        headers, body = signed(self.peers[platform], report, now=int(time.time()), version=version)
        reply = self.request("POST", statelink.STATE_PATH, [*headers.items(), ("Content-Type", "application/json")], body,
                             auth="none")
        assert reply.status == 200, reply.body

    def make_key(self, scope: str = "view", chat_read: bool = False) -> tuple[str, dict[str, Any]]:
        # 여러 시험이 한 허브를 함께 쓴다. 키 수 한도에 닿으면 가장 먼저 만든 것부터 폐기한다
        listed = self.request("GET", "/api/keys").json()
        if len(listed["keys"]) >= listed["max"]:
            oldest = min(listed["keys"], key=lambda k: self._made.index(k["id"]))
            assert self.request("DELETE", f"/api/keys/{oldest['id']}").status == 200
        reply = self.request("POST", "/api/keys", [("Content-Type", "application/json")],
                             json.dumps({"name": f"시험 {scope}", "scope": scope, "chat_read": chat_read}).encode())
        assert reply.status == 201, reply.body
        self._made.append(reply.json()["key"]["id"])
        return reply.json()["value"], reply.json()["key"]


def auth_module_cookie() -> str:
    return str(auth.SESSION_COOKIE)


@pytest.fixture(scope="module")
def world(tmp_path_factory: Any) -> Any:
    """플랫폼 셋(chzzk·cime은 맞는 비밀, youtube는 허브와 다른 비밀)과 허브. 허브의 연결 한도는 2로 줄여 둔다."""
    tmp = tmp_path_factory.mktemp("forward")
    with pytest.MonkeyPatch.context() as mp:
        for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                     "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
            mp.delenv(name, raising=False)
        raw = {name: secrets.token_urlsafe(36) for name in ("chzzk", "cime", "youtube", "youtube_other")}
        chzzk = Platform("chzzk", raw["chzzk"])
        cime = Platform("cime", raw["cime"], limit=2 * MIB)
        youtube = Platform("youtube", raw["youtube_other"])
        for p in (chzzk, cime, youtube):
            p.serve.start()

        def peer(name: str, secret: str, port: int) -> Peer:
            return Peer(name, "http", "127.0.0.1", port, link.Secret.from_text(secret))

        peers = {"chzzk": peer("chzzk", raw["chzzk"], chzzk.port), "cime": peer("cime", raw["cime"], cime.port),
                 "youtube": peer("youtube", raw["youtube"], youtube.port),
                 "dead": peer("dead", secrets.token_urlsafe(36), dead_port())}
        for name in ("alpha", "beta", "gamma"):
            peers[name] = peer(name, secrets.token_urlsafe(36), 9)
        hub = Hub(tmp, peers).start()
        hub.login()
        for name in ("chzzk", "cime", "youtube", "dead"):
            hub.report(name)
        for name in peers:
            # 보고가 없는 상대와 판이 다른 상대도 켜기로 고른 상태에서 넘기기 오류를 본다.
            hub.store.observe(name, applied_number=0, applied_selected=None, opt_in=False)
            hub.store.choose(name, True)
        hub.report("beta", features=("state",))                      # 넘기기 기능이 없는 상대
        hub.report("gamma", version=link.LINK_VERSION + 1)            # 접점 판이 다른 상대
        yield type("World", (), {"hub": hub, "chzzk": chzzk, "cime": cime, "youtube": youtube,
                                 "secrets": tuple(raw.values())})()
        hub.stop()
        for p in (chzzk, cime, youtube):
            p.serve.stop()


def raw_header(record: dict[str, Any], name: str) -> list[str]:
    return [v for k, v in record["headers"] if k == name]


def one(record: dict[str, Any], name: str) -> str:
    values = raw_header(record, name)
    assert len(values) == 1, (name, values)
    return values[0]


def busy_connections(hub: Hub, platform: str) -> int:
    """그 플랫폼으로 가는 연결 가운데 쉬지 않는(응답을 쥔) 것의 수. httpx의 내부를 읽는다."""
    client = hub.forwarder._clients.get(platform)
    if client is None:
        return 0
    return sum(1 for conn in client._transport._pool.connections if not conn.is_idle())     # type: ignore[attr-defined]


def settle(hub: Hub, platform: str = "chzzk", timeout: float = 5.0) -> int:
    """연결이 풀에 돌아올 때까지 기다린 뒤 쥐고 있는 연결 수를 돌려준다."""
    deadline = time.monotonic() + timeout
    while busy_connections(hub, platform) and time.monotonic() < deadline:
        time.sleep(0.05)
    return busy_connections(hub, platform)


def no_store(reply: Reply) -> bool:
    return reply.one("cache-control") == "no-store"


# ---- 서명: 경로와 질의 문자열의 바이트 ----

TARGETS = ["/echo/%ea%b0%80", "/echo/%EA%B0%80?q=%EA%B0%80", "/echo/a'b", "/echo/a;b", "/echo/a+b",
           "/echo/x?", "/echo/x?a=1%2F2&b=../c&d=%2e%2e", "/echo/x?q=%7e+%20&z", "/echo/a%25b?x=%25", "/echo/",
           "/echo/a%7Cb?p=%3A%3B", "/echo/x?q={1}&r=a\\b&s=^&t=`|[]", "/echo/a^b|c[d]?%zz=%&u=?"]


@pytest.mark.parametrize("target", TARGETS)
def test_the_platform_gets_the_bytes_the_requester_sent_and_accepts_the_signature(world, target):
    reply = world.hub.get("/p/chzzk" + target)
    assert reply.status == 200, reply.body                    # 진짜 관문이 서명을 받아들였다
    got = world.chzzk.seen[-1]
    path, _, query = target.partition("?")
    assert got["raw_path"] == path.encode() and got["query"] == query.encode()
    assert reply.json()["raw_path"] == path and reply.json()["query"] == query
    assert got["identity"] == {"auth": "session", "prefix": "/p/chzzk", "client": "127.0.0.1"}


def test_an_address_httpx_would_rewrite_is_not_sent(world):
    """보낼 바이트가 기대한 것과 다르면 보내지 않는다(허브와 플랫폼이 경로를 다르게 읽는 일을 막는다)."""
    seen = len(world.chzzk.seen)
    for target in ('/echo?q="x"', "/echo?q=<a>", "/echo?q=a#b", '/echo/a"b', "/echo/a<b>", "/echo/a#b", "/echo/a{b}",
                   "/echo/a`b"):
        reply = world.hub.get("/p/chzzk" + target)
        assert reply.status == 502 and reply.json()["code"] == "bad_target" and no_store(reply), target
    assert len(world.chzzk.seen) == seen


def test_the_sequence_counts_per_platform_and_never_repeats(world):
    boots = set()
    seqs: dict[str, list[int]] = {"chzzk": [], "cime": []}
    for name in ("chzzk", "cime", "chzzk", "chzzk", "cime"):
        assert world.hub.get(f"/p/{name}/echo").status == 200
        record = (world.chzzk if name == "chzzk" else world.cime).seen[-1]
        seqs[name].append(int(one(record, link.HEADER_SEQ.lower())))
        boots.add(one(record, link.HEADER_BOOT.lower()))
        assert one(record, link.HEADER_VERSION.lower()) == str(link.LINK_VERSION)
        assert one(record, link.HEADER_PLATFORM.lower()) == name
        assert abs(int(one(record, link.HEADER_TIME.lower())) - time.time()) < 30
    assert boots == {world.hub.forwarder.boot}                  # 기동 번호는 허브 프로세스에 하나
    assert seqs["chzzk"] == list(range(seqs["chzzk"][0], seqs["chzzk"][0] + 3))      # 다른 플랫폼의 요청이 순번을 올리지 않는다
    assert seqs["cime"][1] == seqs["cime"][0] + 1


# ---- 머리글 ----

def test_the_platform_receives_only_allowed_headers_plus_the_contact_headers(world):
    hub = world.hub
    sent = [("Accept", "text/html"), ("Accept-Language", "ko"), ("Accept-Encoding", "gzip"), ("Content-Type", "text/plain"),
            ("If-None-Match", '"a"'), ("If-Modified-Since", "Wed, 21 Oct 2015 07:28:00 GMT"), ("Range", "bytes=0-1"),
            ("If-Range", '"a"'),
            ("Authorization", "Basic dXNlcjpwdw=="), ("X-Forwarded-For", "203.0.113.9"), ("X-Forwarded-Host", "evil.example"),
            ("X-Forwarded-Proto", "https"), ("X-Real-IP", "203.0.113.9"), ("Forwarded", "for=203.0.113.9"),
            (link.HEADER_IDENTITY, "forged"), (link.HEADER_SIGNATURE, "v1=00"), (link.HEADER_SEQ, "1"),
            (link.HEADER_PLATFORM, "cime"), (link.HEADER_BOOT, "x"), ("X-Proxy-Secret", "shh"),
            ("Referer", "http://evil.example/"), ("User-Agent", "curl/8"), ("Cache-Control", "no-cache"), ("Pragma", "no-cache"),
            ("X-Custom", "1"), ("TE", "trailers")]
    body = b"hello=world"
    reply = hub.request("POST", "/p/chzzk/echo?x=1", sent, body)         # 세션 쿠키·CSRF 머리글·Origin은 클라이언트가 덧붙인다
    assert reply.status == 200, reply.body
    got = world.chzzk.seen[-1]
    names = [k for k, _ in got["headers"]]
    assert len(names) == len(set(names))                                   # 같은 이름이 둘 없다
    assert set(names) == ALLOWED_REQUEST | CONTACT | {"host", "content-length"}, sorted(set(names) ^ (ALLOWED_REQUEST | CONTACT | {"host", "content-length"}))
    assert one(got, "content-length") == str(len(body)) and got["body"] == body
    assert one(got, "host") == f"127.0.0.1:{world.chzzk.port}"
    assert one(got, "accept") == "text/html" and one(got, "range") == "bytes=0-1" and one(got, "if-range") == '"a"'
    assert one(got, link.HEADER_IDENTITY.lower()) != "forged" and got["identity"]["auth"] == "session"
    assert hub.cookie not in json.dumps(got["headers"]) and hub.csrf not in json.dumps(got["headers"])


def test_a_chunked_request_reaches_the_platform_with_one_computed_length(world):
    reply = world.hub.request("POST", "/p/chzzk/echo", [("Content-Type", "text/plain")], b"abcdefgh", chunked=True)
    assert reply.status == 200, reply.body
    got = world.chzzk.seen[-1]
    assert got["body"] == b"abcdefgh" and one(got, "content-length") == "8" and not raw_header(got, "transfer-encoding")


def test_a_repeated_allowed_header_is_refused_without_forwarding(world):
    seen = len(world.chzzk.seen)
    reply = world.hub.get("/p/chzzk/echo", [("Accept", "a/b"), ("Accept", "c/d")])
    assert reply.status == 400 and reply.json()["code"] == "duplicate_header" and no_store(reply)
    assert len(world.chzzk.seen) == seen


def test_the_response_carries_allowed_headers_only(world):
    reply = world.hub.get("/p/chzzk/cookie")
    assert reply.status == 200 and reply.json() == {"ok": True}
    assert reply.names == ALLOWED_RESPONSE | HARDENING, sorted(reply.names ^ (ALLOWED_RESPONSE | HARDENING))
    assert reply.one("cache-control") == "max-age=5" and reply.one("etag") == '"e1"' and reply.one("retry-after") == "7"
    assert reply.one("content-language") == "ko" and reply.one("accept-ranges") == "bytes"
    assert not [n for n in reply.names if n.startswith("x-vr-link")] and "set-cookie" not in reply.names
    assert "location" not in reply.names and "x-internal" not in reply.names


def test_unlisted_methods_are_refused(world):
    seen = len(world.chzzk.seen)
    reply = world.hub.request("OPTIONS", "/p/chzzk/echo")
    assert reply.status == 405 and reply.json()["code"] == "method_not_allowed" and no_store(reply)
    assert "GET" in reply.one("allow")
    assert len(world.chzzk.seen) == seen
    for method in ("PUT", "PATCH", "DELETE", "POST"):
        assert world.hub.request(method, "/p/chzzk/echo", body=b"x").status == 200, method
        assert world.chzzk.seen[-1]["method"] == method


# ---- 흘리기와 조건부·범위 요청 ----

def test_a_64_mib_response_streams_without_the_hub_holding_it(world):
    expected, total = 0, 64 * MIB
    for _ in range(total // len(BLOCK)):
        expected = zlib.crc32(BLOCK, expected)
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        conn, response = world.hub.open("GET", "/p/chzzk/big?mb=64")
        assert response.status == 200 and response.getheader("Content-Length") == str(total)
        crc, size = 0, 0
        while True:
            piece = response.read(len(BLOCK))
            if not piece:
                break
            crc, size = zlib.crc32(piece, crc), size + len(piece)
        conn.close()
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()
    assert size == total and crc == expected
    assert peak < 16 * MIB, f"허브가 응답을 쥐고 있다: 최대 {peak // MIB} MiB"        # 응답 크기(64 MiB)만큼 늘지 않는다


def test_pieces_arrive_before_the_platform_has_finished(world):
    p = world.chzzk
    p.release.clear()
    conn, response = world.hub.open("GET", "/p/chzzk/trickle")
    try:
        assert response.status == 200 and response.read(5) == b"first"            # 플랫폼은 아직 끝나지 않았다
        assert not p.release.is_set()
        world.hub.store.choose("chzzk", False)
        assert world.hub.get("/p/chzzk/echo").status == 409
        p.release.set()
        assert response.read() == b"second"
    finally:
        world.hub.store.choose("chzzk", True)
        p.release.set()
        conn.close()
    assert settle(world.hub) == 0


def test_ranges_conditionals_and_head_pass_through(world):
    full = world.hub.get("/p/chzzk/range")
    assert full.status == 200 and len(full.body) == 1000 and full.one("accept-ranges") == "bytes"
    part = world.hub.get("/p/chzzk/range", [("Range", "bytes=500-599")])
    assert part.status == 206 and part.one("content-range") == "bytes 500-599/1000" and part.body == full.body[500:600]
    assert part.one("content-length") == "100"
    assert world.hub.get("/p/chzzk/range", [("Range", "bytes=5000-")]).status == 416
    first = world.hub.get("/p/chzzk/etag")
    assert first.status == 200 and first.one("etag") == '"v1"' and first.body == b"etag-body"
    cached = world.hub.get("/p/chzzk/etag", [("If-None-Match", '"v1"')])
    assert cached.status == 304 and cached.body == b"" and cached.one("etag") == '"v1"'
    assert cached.one("cache-control") == "max-age=60"                          # 플랫폼이 정한 값 그대로
    head = world.hub.request("HEAD", "/p/chzzk/range")
    assert head.status == 200 and head.body == b"" and head.one("content-length") == "1000"
    assert world.chzzk.seen[-1]["method"] == "HEAD"


def test_the_response_is_passed_on_without_decompressing(world):
    packed = world.hub.get("/p/chzzk/gz", [("Accept-Encoding", "gzip")])
    assert packed.one("content-encoding") == "gzip" and packed.one("content-length") == str(len(packed.body))
    assert gzip.decompress(packed.body) == b"hello " * 1000


# ---- 연결 반납 ----

def _abort_midway(hub: Hub) -> None:
    conn, response = hub.open("GET", "/p/chzzk/big?mb=32")
    assert response is not None and response.status == 200
    response.read(65536)
    conn.close()                                                              # 받는 쪽이 도중에 끊는다


def _slow_receiver(hub: Hub) -> None:
    conn, response = hub.open("GET", "/p/chzzk/big?mb=4")
    assert response is not None
    time.sleep(0.15)                                                          # 받지 않는 동안 버퍼가 찬다
    assert len(response.read()) == 4 * MIB
    conn.close()


def _platform_cuts(hub: Hub) -> None:
    conn, response = hub.open("GET", "/p/chzzk/cut")
    assert response is not None
    with pytest.raises((http.client.HTTPException, OSError)):
        response.read()                                                       # 플랫폼이 흘리다 끊었다: 끝난 척하지 않는다
    conn.close()


def _head(hub: Hub) -> None:
    assert hub.request("HEAD", "/p/chzzk/range").status == 200


def _not_modified(hub: Hub) -> None:
    assert hub.get("/p/chzzk/etag", [("If-None-Match", '"v1"')]).status == 304


def _gone_before_the_response(hub: Hub) -> None:
    """응답 머리글을 기다리는 동안의 끊김. 플랫폼 요청은 취소되고 연결이 돌아온다."""
    conn, _ = hub.open("GET", "/p/chzzk/delay?s=0.4", wait=False)
    time.sleep(0.05)
    conn.close()                                                              # 응답이 시작되기 전에 끊는다
    time.sleep(0.5)


@pytest.mark.parametrize("scenario", [_abort_midway, _slow_receiver, _platform_cuts, _head, _not_modified,
                                      _gone_before_the_response], ids=lambda f: f.__name__.strip("_"))
def test_connections_return_to_the_pool_so_a_two_slot_hub_never_runs_dry(world, scenario):
    hub = world.hub
    assert hub.forwarder.max_connections == 2
    for _ in range(10):
        scenario(hub)
        ok = hub.get("/p/chzzk/echo")
        assert ok.status == 200, (ok.status, ok.body)                         # 503 `platform_busy`가 아니다
    assert settle(hub) == 0


class FakeUpstream:
    closed = 0

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("fails_on", ["http.response.start", "http.response.body"])
def test_the_relayed_response_closes_the_platforms_answer_even_if_it_cannot_be_sent(fails_on):
    """제너레이터가 한 번도 돌지 않으면 그 `finally`도 돌지 않는다. 응답 객체가 직접 닫는다(쓰레기 수거에 맡기지 않는다)."""
    upstream = FakeUpstream()

    async def body() -> Any:
        yield b"x"

    held = body()                                          # 시험이 쥐고 있어 수거되지 않는다
    response = forward.RelayResponse(held, 200, [], upstream)             # type: ignore[arg-type]

    async def send(message: Any) -> None:
        if message["type"] == fails_on:
            raise OSError("받는 쪽이 끊었다")

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": "GET", "headers": []}
    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))
    assert upstream.closed == 1 and held.ag_frame is None
    asyncio.run(forward.discard(response))                 # 다시 닫으려 해도 한 번만 닫는다
    assert upstream.closed == 1


def test_a_response_that_cannot_be_recorded_gives_its_connection_back(world, monkeypatch):
    """접근 키 요청은 전하기 전에 기록한다. 기록이 실패하면 전하지 못할 응답이 쥔 연결을 돌려준다."""
    hub = world.hub
    value, _ = hub.make_key("view")
    kept: list[Any] = []                                    # 응답을 쥐고 있어 수거에 기대지 않는다
    real = forward.discard

    async def spy(response: Any) -> None:
        kept.append(response)
        await real(response)

    async def broken(*args: Any) -> None:
        raise RuntimeError("기록 실패")

    monkeypatch.setattr(forward, "discard", spy)
    monkeypatch.setattr(keygate, "record", broken)
    reply = hub.get("/p/chzzk/big?mb=4", auth=("bearer", value))
    assert reply.status == 500
    assert len(kept) == 1 and kept[0]._upstream is None
    assert settle(hub) == 0 and hub.ctx.key_pending == {}


def test_a_full_pool_answers_busy_and_recovers_when_slots_free(world):
    hub, p = world.hub, world.chzzk
    p.release.clear()
    held = [hub.open("GET", "/p/chzzk/trickle") for _ in range(2)]
    try:
        for _, response in held:
            assert response is not None and response.read(5) == b"first"
        assert settle(hub, timeout=0.2) == 2
        busy = hub.get("/p/chzzk/echo")
        assert busy.status == 503 and busy.json()["code"] == "platform_busy" and busy.one("retry-after") == "2"
        assert no_store(busy)
    finally:
        p.release.set()
        for conn, response in held:
            if response is not None:
                with contextlib.suppress(Exception):
                    response.read()
            conn.close()
    assert settle(hub) == 0
    assert hub.get("/p/chzzk/echo").status == 200


# ---- 실패 ----

def test_failures_are_hub_made_answers_that_are_never_stored(world, caplog):
    hub = world.hub
    hub.forwarder._failures = Throttle(60.0)
    seen = {name: len(p.seen) for name, p in (("chzzk", world.chzzk), ("youtube", world.youtube))}
    with caplog.at_level(logging.INFO):
        down = hub.get("/p/dead/echo")
        assert down.status == 502 and down.json()["code"] == "platform_unreachable" and no_store(down)
        hub.get("/p/dead/echo")
    waiting = hub.get("/p/alpha/echo")                       # 한 번도 보고하지 않았다
    assert waiting.status == 503 and waiting.json()["code"] == "platform_waiting" and waiting.one("retry-after") == "2"
    assert no_store(waiting)
    for name in ("beta", "gamma"):                           # 기능이 없다 / 판이 다르다
        wrong = hub.get(f"/p/{name}/echo")
        assert wrong.status == 502 and wrong.json()["code"] == "link_version" and no_store(wrong), name
        assert "판이 맞지 않습니다" in wrong.json()["error"]
    redirected = hub.get("/p/chzzk/redirect")
    assert redirected.status == 502 and redirected.json()["code"] == "redirect_blocked" and no_store(redirected)
    assert "location" not in redirected.names and "set-cookie" not in redirected.names
    failed = [r for r in caplog.records if getattr(r, "event", "") == "hub_forward_failed"]
    assert len(failed) == 1                                  # 같은 까닭은 1분에 한 줄
    assert failed[0].platform == "dead" and failed[0].reason == "ConnectError"
    own = [r for r in caplog.records if r.name == LOGGER]          # 서버의 접근 기록은 요청자 주소를 적는다
    assert own == failed and failed[0].exc_info is None
    written = own[0].getMessage()
    assert "127.0.0.1" not in written and str(world.hub.peers["dead"].port) not in written
    assert len(world.chzzk.seen) == seen["chzzk"] + 1        # 넘기지 못한 요청은 플랫폼에 닿지 않았다(3xx는 닿았다)


def test_a_platform_that_refuses_the_signature_is_a_502_and_not_a_login_prompt(world, caplog):
    hub = world.hub
    hub.forwarder._refusals = Throttle(60.0)
    key, _ = hub.make_key("view")
    with caplog.at_level(logging.INFO):
        assert hub.get("/p/youtube/echo", auth=("bearer", key)).status == 502
        for _ in range(3):
            reply = hub.get("/p/youtube/echo")
            assert reply.status == 502 and reply.json()["code"] == "link_refused" and no_store(reply)
            assert link.HEADER_REFUSED.lower() not in reply.names and "location" not in reply.names
        assert hub.get("/p/youtube/api/channels", [("Accept", "text/html")]).status == 502   # 화면 문서도 로그인으로 넘기지 않는다
    refused = [r for r in caplog.records if getattr(r, "event", "") == "hub_forward_refused"]
    assert len(refused) == 1 and refused[0].platform == "youtube" and refused[0].reason == "signature"
    written = " ".join(r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert "127.0.0.1" not in written and str(world.youtube.port) not in written and "v1=" not in written
    for value in (*world.secrets, hub.cookie, hub.csrf, key):
        assert value and value not in caplog.text
    assert world.youtube.seen == []


def _declaring(hub: Hub, target: str, length: int) -> Reply:
    """본문 길이만 알리고 본문은 보내지 않는다. 허브는 알린 길이로 바로 거부하고 연결을 닫으므로, 본문을 보내며 읽으면 깨질 수 있다."""
    conn = http.client.HTTPConnection("127.0.0.1", hub.serve.port, timeout=30)
    try:
        conn.putrequest("POST", target)
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        response = conn.getresponse()
        return Reply(response.status, [(k.lower(), v) for k, v in response.getheaders()], response.read())
    finally:
        conn.close()


def test_an_oversized_body_is_refused_by_the_hub_and_a_platform_413_is_passed_on(world):
    hub = world.hub
    too_big = _declaring(hub, "/p/chzzk/echo", 2 * MIB + 1)
    assert too_big.status == 413 and too_big.json()["code"] == "too_large" and no_store(too_big)
    # 허브의 다른 경로는 지금처럼 1 MiB
    login = _declaring(hub, "/api/login", MIB + 1)
    assert login.status == 413 and no_store(login)
    # 1 MiB를 넘고 2 MiB 안이면 허브는 넘기고, 본문 한도가 1 MiB인 플랫폼이 413(`too_large`)으로 거부한다
    seen = len(world.chzzk.seen)
    refused = hub.request("POST", "/p/chzzk/echo", [("Content-Type", "application/octet-stream")], b"y" * (MIB + 1024))
    assert refused.status == 413 and refused.json()["code"] == "too_large" and no_store(refused)
    assert link.HEADER_REFUSED.lower() not in refused.names and len(world.chzzk.seen) == seen
    # 본문 한도가 2 MiB인 플랫폼은 받는다(서명은 받은 본문 전체에 걸린다)
    body = bytes(range(256)) * (MIB // 256 + 4000)
    assert MIB < len(body) < 2 * MIB
    ok = hub.request("POST", "/p/cime/echo", [("Content-Type", "application/octet-stream")], body)
    assert ok.status == 200 and ok.json()["body_len"] == len(body)
    assert ok.json()["body_sha"] == hashlib.sha256(body).hexdigest()


def test_the_body_limit_only_changes_for_platform_paths():
    plain = shell.BodyLimit(None, limit=shell.MAX_BODY, per_path={"/api/cookies": 2 * MIB})
    assert plain.limit_for("/api/cookies") == 2 * MIB and plain.limit_for("/p/chzzk/x") == shell.MAX_BODY
    hub = forward.PlatformBodyLimit(None, limit=shell.MAX_BODY)
    assert hub.limit_for("/p/chzzk/api/x") == 2 * MIB == forward.BODY_LIMIT
    assert hub.limit_for("/api/login") == shell.MAX_BODY and hub.limit_for("/p") == shell.MAX_BODY
    assert hub.limit_for("/static/p/x") == shell.MAX_BODY


def test_the_address_without_a_trailing_slash_redirects_and_unknown_ones_are_missing(world):
    hub = world.hub
    for method in ("GET", "HEAD"):
        got = hub.request(method, "/p/chzzk", auth="none")
        assert got.status == 308 and got.one("location") == "/p/chzzk/" and no_store(got)
    assert hub.get("/p/cime?a=1%2F2&b=%7e", auth="none").one("location") == "/p/cime/?a=1%2F2&b=%7e"
    assert hub.get("/p/nope", auth="none").status == 404 and hub.get("/p/chzzk/", auth="none").status in (303, 401)


# ---- 묶음 ZIP 폼 ----

def test_the_zip_form_goes_without_the_csrf_field_and_the_rest_unchanged(world):
    hub, p = world.hub, world.cime
    form = [("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")]
    for body in (f"root=a&csrf_token={hub.csrf}&x=%7E+y&b=&root=%EA%B0%80", f"csrf_token={hub.csrf}&root=a",
                 f"root=a&x=1&csrf%5Ftoken={hub.csrf}", f"a=1&csrf_token={hub.csrf}&&z"):
        reply = hub.request("POST", "/p/cime/api/files/download-zip", form, body.encode(), csrf=False)
        assert reply.status == 200, (body, reply.body)
        got = p.seen[-1]
        rest = "&".join(part for part in body.split("&") if not part.lower().startswith("csrf"))
        assert got["body"].decode() == rest, body
        assert hub.csrf.encode() not in got["body"] and hub.csrf not in json.dumps(got["headers"])
        assert one(got, "content-length") == str(len(got["body"])) and len(raw_header(got, "content-length")) == 1
        assert one(got, "content-type") == form[0][1]
    # 다른 경로의 폼과 접근 키 요청의 폼은 그대로 둔다
    other = hub.request("POST", "/p/cime/echo", form, f"csrf_token={hub.csrf}&root=a".encode())
    assert other.status == 200 and p.seen[-1]["body"] == f"csrf_token={hub.csrf}&root=a".encode()
    value, _ = hub.make_key("view")
    keyed = hub.request("POST", "/p/cime/api/files/download-zip", form, b"csrf_token=keep&root=a", auth=("bearer", value))
    assert keyed.status == 200 and p.seen[-1]["body"] == b"csrf_token=keep&root=a"


def test_strip_form_token_keeps_every_other_byte():
    assert forward.strip_form_token(b"a=1&csrf_token=x&b=%7E+%7e&&c") == b"a=1&b=%7E+%7e&&c"
    assert forward.strip_form_token(b"csrf_token=x") == b""
    assert forward.strip_form_token(b"x_csrf_token=1&csrf_tokens=2&CSRF_TOKEN=3") == b"x_csrf_token=1&csrf_tokens=2&CSRF_TOKEN=3"
    assert forward.strip_form_token(b"csrf%5Ftoken=1&csrf+token=2&a") == b"csrf+token=2&a"


# ---- 접근 키 요청 ----

def test_key_requests_are_charged_and_recorded_from_the_headers_the_platform_set(world, caplog):
    hub = world.hub
    value, row = hub.make_key("operate")
    rates = hub.ctx.key_rates
    count = lambda kind: len(rates._seen.get((row["id"], kind), ()))        # noqa: E731
    with caplog.at_level(logging.INFO):
        write = hub.request("POST", "/p/chzzk/api/x/1", [("Content-Type", "application/json")], b"{}", auth=("bearer", value))
        assert write.status == 200, write.body
        assert (count("write"), count("read")) == (1, 0)
        read = hub.get("/p/chzzk/api/x/1", auth=("bearer", value))
        assert read.status == 200 and (count("write"), count("read")) == (1, 1)
        # 플랫폼이 낸 접점 머리글은 요청자에게 가지 않는다
        for reply in (write, read):
            assert not [n for n in reply.names if n.startswith("x-vr-link")]
        # 플랫폼에는 신원이 간다
        identity = world.chzzk.seen[-1]["identity"]
        assert identity["auth"] == "key" and identity["key_id"] == row["id"] and identity["key_scope"] == "operate"
        assert "authorization" not in {k for k, _ in world.chzzk.seen[-1]["headers"]}
        # 넘기지 못한 요청과 플랫폼이 실행하지 않은 요청은 차감하지 않는다
        down = hub.get("/p/dead/api/x/1", auth=("bearer", value))
        assert down.status == 502 and (count("write"), count("read")) == (1, 1)
    audit = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
    assert len(audit) == 1 and audit[0].route == "/api/x/{id}" and audit[0].method == "POST" and audit[0].status == 200
    assert value not in caplog.text and hub.ctx.key_pending == {}


class PortalTransport(httpx.AsyncBaseTransport):
    """허브의 넘기기를 실제 물린 플랫폼 앱(TestClient가 쥔 것)에 잇는다."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = b"".join([part async for part in request.stream])             # type: ignore[union-attr]
        headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in request.headers.raw]

        def call() -> Any:
            return self.client.request(request.method, request.url.raw_path.decode("ascii"), headers=headers, content=body)

        got = await asyncio.to_thread(call)
        return httpx.Response(got.status_code, headers=got.headers.raw, stream=httpx.ByteStream(got.content), request=request)


def test_a_real_attached_platform_enforces_the_hubs_key_limits_before_running(tmp_path, rig, attached_env):  # noqa: F811
    """한도를 넘으면 실행 전에 429, 403·404는 차감하지 않음, 채팅 도구 경로의 POST는 읽기로 셈."""
    peers = {"chzzk": Peer("chzzk", "http", "127.0.0.1", 9, link.Secret.from_text(attached_env))}
    with pytest.MonkeyPatch.context() as mp:
        for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                     "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS", "LIVE_RECORDER_TRUSTED_PROXIES"):
            mp.delenv(name, raising=False)
        hub = Hub(tmp_path / "hubside", peers, rates=keyauth.RateLimiter(read=2, write=1),
                  transport=PortalTransport(rig.client)).start()
    time.sleep(max(0.0, rig.hub.earliest - time.time()))     # 플랫폼의 관문이 허브의 서명을 받기 시작하는 초
    try:
        hub.login()
        hub.report("chzzk", extras=("chat_read",))
        hub.store.choose("chzzk", True)
        view, view_row = hub.make_key("view")
        chat, chat_row = hub.make_key("view", chat_read=True)
        rates = hub.ctx.key_rates
        count = lambda row, kind: len(rates._seen.get((row["id"], kind), ()))   # noqa: E731
        as_view = ("bearer", view)
        for _ in range(2):
            ok = hub.get("/p/chzzk/api/channels", auth=as_view)
            assert ok.status == 200, ok.body
            assert not [n for n in ok.names if n.startswith("x-vr-link")]
        assert count(view_row, "read") == 2
        limited = hub.get("/p/chzzk/api/channels", auth=as_view)               # 허브가 센 한도를 넘었다: 플랫폼이 실행 전에 거부한다
        assert limited.status == 429 and limited.json()["code"] == "rate_limited" and int(limited.one("retry-after")) >= 1
        assert count(view_row, "read") == 2                                      # 429는 차감하지 않는다
        for path, status in (("/api/settings", 403), ("/api/no-such-thing", 404)):
            reply = hub.get(f"/p/chzzk{path}", auth=as_view)
            assert reply.status == status, path
        assert count(view_row, "read") == 2                                      # 403·404는 차감하지 않는다
        posted = hub.request("POST", "/p/chzzk/api/chat/mcp", [("Content-Type", "application/json")], b"{}", auth=("bearer", chat))
        assert posted.status != 429, posted.body
        assert (count(chat_row, "read"), count(chat_row, "write")) == (1, 0)     # 채팅 도구의 POST는 읽기로 센다
        assert hub.ctx.key_pending == {}
    finally:
        hub.stop()


# ---- 상태 보고의 기능 ----

@pytest.fixture
def reported(monkeypatch):
    """플랫폼이 허브로 보내려는 상태 보고의 기능 목록. `rig`보다 먼저 받아야 첫 보고부터 잡는다."""
    out: list[list[str]] = []

    def spy(self: Any, report: dict[str, Any]) -> Any:
        out.append(report["features"])
        raise link.LinkError("transport")

    monkeypatch.setattr(state_link.StateTransport, "exchange", spy)
    return out


def test_an_attached_web_process_reports_the_forward_feature(reported, rig):            # noqa: F811
    assert state_link.FEATURES == ("state",) and statelink.FEATURES == ("state", link.FORWARD)
    deadline = time.monotonic() + 20
    while not reported and time.monotonic() < deadline:
        time.sleep(0.02)
    assert reported and reported[0] == ["state", link.FORWARD, "file_change", "button", "archive"]


def test_a_platform_that_only_serves_reports_no_forward_feature(tmp_path, server, tools, attached_env, reported):  # noqa: F811
    harness = Harness(tmp_path, server, tools)
    assert harness.cfg.attached
    harness.store.close()
    engine = Engine(harness.cfg, harness.timings)

    async def run() -> None:
        task = asyncio.create_task(engine.serve())
        try:
            await harness.until(lambda: bool(reported), what="serve 상태 보고")
        finally:
            engine.request_stop()
            await task

    asyncio.run(run())
    assert reported[0] == ["state"]


def test_closing_the_hub_closes_every_platform_client(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                     "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
            mp.delenv(name, raising=False)
        platform = Platform("chzzk", secrets.token_urlsafe(36))
        platform.serve.start()
        peers = {"chzzk": Peer("chzzk", "http", "127.0.0.1", platform.port, link.Secret.from_text(platform.secret))}
        hub = Hub(tmp_path, peers).start()
        try:
            hub.login()
            hub.report("chzzk")
            hub.store.choose("chzzk", True)
            assert hub.get("/p/chzzk/echo").status == 200
            assert hub.get("/p/chzzk/echo?again=1").status == 200
        finally:
            hub.stop()
            platform.serve.stop()
    assert hub.clients and all(client.is_closed for client in hub.clients)
    assert hub.forwarder._clients == {}


# ---- 순번이 뒤바뀌어 닿는 동시 요청 ----

class Held:
    """실제 물린 플랫폼 앱의 앞에 두고, 큰 POST의 본문을 관문에 늦게 건넨다. 관문은 본문을 다 받은 뒤에 순번을 본다."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.post_arrived, self.release = threading.Event(), threading.Event()
        self.answered: list[tuple[str, int, int, bool]] = []        # (방식, 순번, 상태, 거부 표지)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        seq = int(headers.get(link.HEADER_SEQ.lower().encode(), b"0"))
        held = scope["method"] == "POST"

        async def slow() -> Any:
            nonlocal held
            if held:
                held = False
                self.post_arrived.set()
                await asyncio.to_thread(self.release.wait, 20)
            return await receive()

        async def noted(message: Any) -> None:
            if message["type"] == "http.response.start":
                refused = any(name.lower() == link.HEADER_REFUSED.lower().encode() for name, _ in message["headers"])
                self.answered.append((scope["method"], seq, message["status"], refused))
            await send(message)

        await self.app(scope, slow, noted)


def test_requests_that_arrive_out_of_sequence_are_all_accepted(tmp_path, server, tools, attached_env, caplog):  # noqa: F811
    """순번은 서명할 때 매기므로 큰 본문 뒤의 작은 요청이 먼저 검사된다. 받은 순번 창 안이면 모두 처리된다."""
    harness = Harness(tmp_path / "platform", server, tools)
    harness.store.close()
    held = Held(web.create_app(harness.cfg, harness.timings, disk_free=harness.disk_free))
    platform = Serve(held)
    peers: dict[str, Peer] = {}
    with pytest.MonkeyPatch.context() as mp:
        for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                     "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS", "LIVE_RECORDER_TRUSTED_PROXIES"):
            mp.delenv(name, raising=False)
        time.sleep(max(0.0, 1.05 - (time.time() % 1)))       # 관문이 뜬 초보다 앞선 서명은 받지 않는다
        platform.start()
        peers["chzzk"] = Peer("chzzk", "http", "127.0.0.1", platform.port, link.Secret.from_text(attached_env))
        hub = Hub(tmp_path / "hubside", peers, max_connections=forward.MAX_CONNECTIONS).start()
    try:
        hub.login()
        hub.report("chzzk")
        hub.store.choose("chzzk", True)
        time.sleep(1.0)
        body = json.dumps({"text": "x" * (2 * MIB - 64)}).encode()
        assert MIB < len(body) <= 2 * MIB
        results: dict[str, list[Reply]] = {"post": [], "get": []}

        def post() -> None:
            results["post"].append(hub.request("POST", "/p/chzzk/api/cookies/upload", [("Content-Type", "application/json")],
                                               body))

        def get() -> None:
            results["get"].append(hub.get("/p/chzzk/api/channels"))

        with caplog.at_level(logging.INFO):
            first = threading.Thread(target=post)
            first.start()
            assert held.post_arrived.wait(20)                    # 큰 요청은 이미 서명되어 순번을 받았다
            gets = [threading.Thread(target=get) for _ in range(24)]
            for thread in gets:
                thread.start()
            for thread in gets:
                thread.join(30)
            held.release.set()
            first.join(30)
        assert len(results["get"]) == 24 and len(results["post"]) == 1
        assert [r.status for r in results["get"]] == [200] * 24
        answered = held.answered
        assert len(answered) == 25 and not [a for a in answered if a[3]], answered
        # 뒤바뀜이 실제로 있었다: 먼저 서명한 POST가 순번이 더 큰 GET들 뒤에 처리됐다
        assert answered[-1][0] == "POST" and all(a[1] > answered[-1][1] for a in answered[:-1]), answered
        post_reply = results["post"][0]
        assert post_reply.status < 500 and post_reply.status != 413, post_reply.body     # 관문을 지나 앱이 답했다
        assert not [r for r in caplog.records if getattr(r, "event", "") in ("hub_forward_refused", "hub_gate_refused")]
    finally:
        held.release.set()
        hub.stop()
        platform.stop()


# ---- 흘리다 끊긴 때의 허브 로그 ----

def test_a_cut_stream_leaves_no_address_identity_or_header_values_in_the_hubs_log(world, caplog):
    """허브는 예외를 올리지 않고 응답을 끝내지 않은 채 돌아온다. 서버의 오류 추적(예외 문장 포함)이 남지 않는다."""
    hub = world.hub
    hub.forwarder._failures = Throttle(60.0)

    def unfinished() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.name == "uvicorn.error" and "without completing response" in r.getMessage()]

    with caplog.at_level(logging.DEBUG, logger="live_recorder"), caplog.at_level(logging.INFO):
        conn, response = hub.open("GET", "/p/chzzk/cut?mark=zz-query-mark")
        assert response is not None
        with pytest.raises((http.client.HTTPException, OSError)):
            response.read()                                        # 잘린 응답은 끝난 척하지 않는다
        conn.close()
        deadline = time.monotonic() + 5
        while not unfinished() and time.monotonic() < deadline:
            time.sleep(0.02)
    own = [r for r in caplog.records if r.name == LOGGER]
    assert len(own) == 1 and own[0].event == "hub_forward_failed" and own[0].reason == "RemoteProtocolError"
    assert len(unfinished()) == 1
    server = [logging.Formatter().format(r) for r in caplog.records if r.name == "uvicorn.error"]
    assert not [t for t in server if "hub/forward.py" in t or "peer closed connection" in t]     # 플랫폼 자리 서버의 추적은 따로다
    written = "\n".join([logging.Formatter().format(r) for r in [*own, *unfinished()]])
    identity = link.pack_identity({"auth": "session", "prefix": "/p/chzzk", "client": "127.0.0.1"})
    for value in ("zz-query-mark", "127.0.0.1", str(world.chzzk.port), hub.cookie, hub.csrf, identity, "v1=", *world.secrets):
        assert value not in written

# ---- 쿠키 저장 ----

@pytest.mark.parametrize("kind", ["plain", "redirect", "refused"])
def test_a_cookie_the_platform_sets_is_never_sent_back(world, kind):
    hub = world.hub
    value, _ = hub.make_key("view")
    hub.get(f"/p/chzzk/setcookie?kind={kind}")
    for auth_kind in ("session", ("bearer", value)):
        assert hub.get("/p/chzzk/echo", auth=auth_kind).status == 200
        assert not raw_header(world.chzzk.seen[-1], "cookie"), world.chzzk.seen[-1]["headers"]


def test_a_request_that_somehow_carries_a_cookie_is_not_sent(world):
    """저장소가 바뀌어 쿠키가 붙더라도 서명하기 전에 막는다."""
    hub = world.hub
    assert hub.get("/p/chzzk/echo").status == 200
    client = hub.forwarder._clients["chzzk"]
    original, seen = client.build_request, len(world.chzzk.seen)

    def with_cookie(*args: Any, **kwargs: Any) -> Any:
        built = original(*args, **kwargs)
        built.headers["Cookie"] = "plat=1"
        return built

    client.build_request = with_cookie                        # type: ignore[method-assign]
    try:
        reply = hub.get("/p/chzzk/echo")
    finally:
        client.build_request = original                       # type: ignore[method-assign]
    assert reply.status == 502 and reply.json()["code"] == "cookie_blocked" and no_store(reply)
    assert len(world.chzzk.seen) == seen


# ---- 인코딩한 경로와 넘기지 않는 주소 ----

FORM = [("Content-Type", "application/x-www-form-urlencoded")]
NEEDLESS = ["download-%7Aip", "download-z%69p", "%41", "%5A", "%61", "%7A", "%30", "%39", "%2D", "%2d", "%5F", "%7E", "%4F", "%50"]


@pytest.mark.parametrize("piece", NEEDLESS)
def test_a_needlessly_encoded_character_in_the_path_is_not_forwarded(world, piece):
    seen = len(world.chzzk.seen)
    reply = world.hub.get(f"/p/chzzk/echo/{piece}")
    assert reply.status == 404 and no_store(reply) and len(world.chzzk.seen) == seen


def test_the_zip_form_cannot_slip_through_under_an_encoded_address(world):
    hub = world.hub
    seen = len(world.cime.seen)
    for target in ("/p/cime/api/files/download-%7Aip", "/p/cime/%61pi/files/download-zip"):
        reply = hub.request("POST", target, FORM, f"csrf_token={hub.csrf}&root=a".encode(), csrf=False)
        assert reply.status == 404, (target, reply.status)
    assert len(world.cime.seen) == seen


def test_the_form_field_csrf_value_counts_only_for_the_exact_zip_address(world, monkeypatch):
    """경로 검사가 느슨해지더라도 폼 필드의 CSRF 값은 받은 그대로가 ZIP 주소일 때만 받는다."""
    hub = world.hub
    monkeypatch.setattr(webapp, "_BAD_INNER", re.compile(r"%2f"))
    seen = len(world.cime.seen)
    reply = hub.request("POST", "/p/cime/api/files/download-%7Aip", FORM, f"csrf_token={hub.csrf}&root=a".encode(), csrf=False)
    assert reply.status == 403 and len(world.cime.seen) == seen


def test_other_encoded_characters_and_the_query_still_pass(world):
    for target in ("/echo/%40%60%5B%7B%7C%25%20", "/echo/x?a=%61%7E%41"):
        assert world.hub.get("/p/chzzk" + target).status == 200, target


def test_internal_addresses_are_not_forwarded(world):
    seen = len(world.chzzk.seen)
    for target in ("/internal", "/internal/", "/internal/health", "/internal/link/state"):
        for method in ("GET", "HEAD"):
            reply = world.hub.request(method, "/p/chzzk" + target)
            assert reply.status == 404 and no_store(reply), target
    assert len(world.chzzk.seen) == seen
    assert world.hub.get("/p/chzzk/internalx/echo").status == 200


RAW_PATHS = [b"/a#b", b"/\xea\xb0\x80", b"/a\x01b", b"/a\x7fb", b"/%2F", b"/a%2fb", b"/%2E%2E", b"/%5C", b"/%00", b"/..",
             b"/a/../b"]


def test_paths_the_two_sides_could_read_differently_never_reach_the_platform(world):
    hub = world.hub
    seen = len(world.chzzk.seen)
    cookie = f"{auth_module_cookie()}={hub.cookie}".encode()
    for path in RAW_PATHS:
        with socket.create_connection(("127.0.0.1", hub.serve.port), timeout=10) as sock:
            sock.sendall(b"GET /p/chzzk/echo" + path + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: " + cookie
                         + b"\r\nConnection: close\r\n\r\n")
            status = sock.recv(4096).split(b" ", 2)[1]
        assert status in (b"400", b"404", b"502"), (path, status)
    assert len(world.chzzk.seen) == seen


# ---- 닫기·응답의 꼴 ----

def test_the_platforms_answer_is_closed_even_if_closing_the_body_fails():
    upstream = FakeUpstream()

    class Body:
        def __aiter__(self) -> Any:
            return self

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            raise RuntimeError("닫기 실패")

    response = forward.RelayResponse(Body(), 200, [], upstream)            # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        asyncio.run(response.aclose())
    assert upstream.closed == 1


def test_a_401_from_the_platform_does_not_reach_the_browser(world):
    reply = world.hub.get("/p/chzzk/unauthorized")
    assert reply.status == 502 and reply.json()["code"] == "platform_unauthorized" and no_store(reply)
    assert "www-authenticate" not in reply.names


def direct(tmp_path: Any, handler: Any, *, method: str = "GET", receive: Any = None) -> tuple[Any, Any]:
    """넘기기를 직접 부른다. 플랫폼 서버가 낼 수 없는 답은 가짜 전송으로 만든다."""
    peers = {"chzzk": Peer("chzzk", "http", "127.0.0.1", 9, link.Secret.from_text(secrets.token_urlsafe(36)))}
    ready = type("Shot", (), {"version_ok": True, "features": ("state", link.FORWARD)})()
    ctx = type("Ctx", (), {"peers": peers, "receiver": type("R", (), {"snapshot": lambda self, name: ready})()})()
    forwarder = forward.Forwarder(ctx, transport=httpx.MockTransport(handler))           # type: ignore[arg-type]

    async def empty() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": method, "path": "/p/chzzk/x", "query_string": b"", "headers": []}
    request = Request(scope, receive(forwarder) if receive else empty)

    async def run() -> Any:
        return await forwarder(request, "chzzk", "/x", {"auth": "session", "prefix": "/p/chzzk", "client": "192.0.2.1"}, None)

    return asyncio.run(run()), forwarder


def test_a_204_carries_no_length_and_an_informational_status_is_refused(tmp_path):
    empty, _ = direct(tmp_path, lambda request: httpx.Response(204, headers={"content-length": "5", "etag": '"e"'}))
    assert empty.status_code == 204 and "content-length" not in empty.headers and empty.headers["etag"] == '"e"'
    early, _ = direct(tmp_path, lambda request: httpx.Response(101))
    assert early.status_code == 502 and json.loads(early.body)["code"] == "bad_status"


def test_nothing_is_sent_once_the_hub_started_closing_while_the_body_was_read(tmp_path):
    sent: list[Any] = []

    def receive(forwarder: Any) -> Any:
        async def body() -> Any:
            await forwarder.aclose()
            return {"type": "http.request", "body": b"{}", "more_body": False}

        return body

    reply, forwarder = direct(tmp_path, lambda request: sent.append(request) or httpx.Response(200), method="POST",
                              receive=receive)
    assert reply.status_code == 503 and json.loads(reply.body)["code"] == "shutting_down"
    assert not sent and not forwarder._clients


def test_the_slash_redirect_refuses_bytes_outside_printable_ascii():
    def ask(query: bytes) -> Any:
        scope = {"type": "http", "method": "GET", "raw_path": b"/p/chzzk", "path": "/p/chzzk", "query_string": query,
                 "headers": []}
        return forward.slash_redirect(Request(scope), {"chzzk": None})

    assert ask(b"a=1").status_code == 308
    for query in (b"a\x7f", b"a\x80", b"a\xff", b"a b", b"a\r\n"):
        assert ask(query) is None, query


def test_answers_without_cache_control_are_not_stored(world):
    reply = world.hub.get("/p/chzzk/echo")                     # 플랫폼이 Cache-Control을 내지 않는다
    assert reply.status == 200 and no_store(reply)


def test_the_hubs_own_errors_are_never_stored_wherever_they_are(world, monkeypatch):
    hub = world.hub
    missing = hub.get("/static/no-such-file.js", auth="none")
    assert missing.status == 404 and no_store(missing)
    found = hub.get("/static/style.css", auth="none")
    assert found.status == 200 and not no_store(found)


def test_a_wrong_host_answer_carries_the_security_headers(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                     "LIVE_RECORDER_API_KEYS"):
            mp.delenv(name, raising=False)
        mp.setenv("LIVE_RECORDER_ALLOWED_WEB_HOSTS", "hub.example")
        hub = Hub(tmp_path, {}).start()
    try:
        for target in ("/api/mode", "/static/style.css", "/p/chzzk/x"):
            conn = http.client.HTTPConnection("127.0.0.1", hub.serve.port, timeout=10)
            conn.putrequest("GET", target, skip_host=True)
            conn.putheader("Host", "evil.example")
            conn.endheaders()
            response = conn.getresponse()
            reply = Reply(response.status, [(k.lower(), v) for k, v in response.getheaders()], response.read())
            conn.close()
            assert reply.status == 400 and reply.json()["code"] == "bad_host" and no_store(reply), target
            assert HARDENING <= reply.names, target
        big = _declaring(hub, "/api/login", MIB + 1)
        assert big.status == 413 and big.one("x-content-type-options") == "nosniff"
    finally:
        hub.stop()


def test_a_key_request_whose_chunked_body_is_too_long_is_audited_as_413(world, caplog):
    """길이를 밝히지 않은 본문이 상한을 넘으면 요청자는 413을 받는다. 기록도 같은 값이다."""
    hub = world.hub
    value, row = hub.make_key("operate")
    seen = len(world.chzzk.seen)
    with caplog.at_level(logging.INFO):
        reply = hub.request("POST", "/p/chzzk/echo", body=b"x" * (forward.BODY_LIMIT + 1), auth=("bearer", value), chunked=True)
        assert reply.status == 413 and reply.json()["code"] == "too_large"
        lines = until_audited(caplog)
    assert [(r.key_name, r.status) for r in lines] == [(row["name"], 413)]
    assert len(world.chzzk.seen) == seen and hub.ctx.key_pending == {}


def until_audited(caplog):
    """기록은 응답을 보낸 뒤에 적힐 수 있다."""
    for _ in range(100):
        lines = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
        if lines:
            return lines
        time.sleep(0.05)
    return []


def test_a_route_shape_the_platform_sends_is_kept_out_of_the_audit_line_when_it_is_odd(world, caplog):
    hub = world.hub
    value, row = hub.make_key("operate")
    for shape, kept in (("/api/x/{id}", True), ("/static/*", True), ("/" + "a" * 127, True), ("/" + "a" * 128, False),
                        ("api/x", False), ("/api/x?q=1", False), ("/api/x y", False), ("/api/%41", False)):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            reply = hub.request("POST", "/p/chzzk/shape?v=" + quote(shape, safe=""), body=b"{}", auth=("bearer", value))
        assert reply.status == 200, (shape, reply.body)
        line = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
        assert len(line) == 1 and line[0].route == (shape if kept else keyauth.NO_ROUTE), (shape, line[0].route)
    assert len(hub.ctx.key_rates._seen[(row["id"], "write")]) == 8             # 버려도 차감은 그대로다


# ---- 읽지 않는 받는 쪽과 도중에 끊긴 흘리기 ----

def test_a_receiver_that_stops_reading_is_cut_and_the_slot_comes_back(world, monkeypatch, caplog):
    hub = world.hub
    hub.forwarder._failures = Throttle(60.0)
    monkeypatch.setattr(forward, "SEND_TIMEOUT", 0.5, raising=False)
    with caplog.at_level(logging.INFO):
        conn, response = hub.open("GET", "/p/chzzk/big?mb=64&mark=zz-query-mark")
        assert response is not None and response.status == 200
        response.read(65536)                                  # 그 뒤로 읽지 않는다
        try:
            assert settle(hub, timeout=8) == 0
            with pytest.raises((http.client.HTTPException, OSError)):
                response.read()                               # 잘린 응답은 끝난 척하지 않는다
        finally:
            conn.close()
    own = [r for r in caplog.records if r.name == LOGGER]
    assert [r.reason for r in own] == ["SendTimeout"]
    written = "\n".join(logging.Formatter().format(r) for r in caplog.records if r.name in (LOGGER, "uvicorn.error"))
    assert "zz-query-mark" not in written and str(world.chzzk.port) not in written


def test_a_slow_but_reading_receiver_gets_the_whole_download(world, monkeypatch):
    monkeypatch.setattr(forward, "SEND_TIMEOUT", 0.5, raising=False)
    conn, response = world.hub.open("GET", "/p/chzzk/big?mb=32")
    assert response is not None
    size, started = 0, time.monotonic()
    while True:
        piece = response.read(MIB)
        if not piece:
            break
        size += len(piece)
        time.sleep(0.05)
    conn.close()
    assert size == 32 * MIB and time.monotonic() - started > 0.5


# ---- 접근 키 요청이 도중에 끝날 때 ----

def test_a_key_request_that_ends_early_frees_its_slot_and_charges_what_the_platform_said(world):
    hub = world.hub
    value, row = hub.make_key("view")
    count = lambda: len(hub.ctx.key_rates._seen.get((row["id"], "read"), ()))      # noqa: E731
    before_headers = hub.get("/p/chzzk/keycut?after=0", auth=("bearer", value))      # 플랫폼 서버가 500을 낸다
    assert before_headers.status == 500 and count() == 0 and hub.ctx.key_pending == {}
    unreachable = hub.get("/p/dead/echo", auth=("bearer", value))                    # 답 머리글 없이 연결이 안 된다
    assert unreachable.status == 502 and count() == 0 and hub.ctx.key_pending == {}
    conn, response = hub.open("GET", "/p/chzzk/keycut?after=1", auth=("bearer", value))
    assert response is not None and response.status == 200
    with pytest.raises((http.client.HTTPException, OSError)):
        response.read()
    conn.close()
    assert count() == 1 and hub.ctx.key_pending == {}          # 플랫폼은 이미 실행했고 답 머리글로 알렸다


@pytest.mark.parametrize("method, path, kind", [("GET", "/delay?s=0.4", "read"), ("GET", "/trickle", "read"),
                                                ("POST", "/delay?s=0.4", "write"), ("POST", "/api/chat/mcp?s=0.4", "read")])
def test_a_key_request_the_receiver_abandons_frees_its_slot(world, method, path, kind):
    """받는 쪽이 답 머리글 전이나 흘리는 중에 끊어도 자리와 연결이 돌아온다. 답 머리글 전이면 업스트림 요청을 취소하지만
    플랫폼은 끝까지 실행할 수 있으므로 방식과 경로로 정한 종류를 한 번 차감한다(끊어서 한도를 피하지 못한다).
    흘리는 중이면 이미 받은 머리글대로 한 번 차감한다."""
    hub = world.hub
    value, row = hub.make_key("operate" if method == "POST" else "view")
    world.chzzk.release.clear()
    conn, response = hub.open(method, "/p/chzzk" + path, auth=("bearer", value), wait=path == "/trickle")
    try:
        if response is not None:
            assert response.read(5) == b"first"
        else:
            time.sleep(0.05)
    finally:
        conn.close()
    try:
        assert settle(hub) == 0
        count = lambda k: len(hub.ctx.key_rates._seen.get((row["id"], k), ()))      # noqa: E731
        deadline = time.monotonic() + 5
        while (hub.ctx.key_pending or count(kind) < 1) and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.6)            # 플랫폼의 지연(0.4초)이 지난 뒤에도 차감이 늘지 않는다
        assert hub.ctx.key_pending == {}
        assert {k: count(k) for k in ("read", "write")} == {"read": int(kind == "read"), "write": int(kind == "write")}
    finally:
        world.chzzk.release.set()


# ---- 계정 없는 허브(보기 전용) ----

@pytest.fixture
def own_platform(monkeypatch):
    """허브를 따로 띄우는 시험의 플랫폼. 관문은 더 새 기동의 허브를 보면 옛 기동을 받지 않으므로 함께 쓰는 것과 섞지 않는다."""
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    platform = Platform("cime", secrets.token_urlsafe(36))
    platform.serve.start()
    yield platform, {"cime": Peer("cime", "http", "127.0.0.1", platform.port, link.Secret.from_text(platform.secret))}
    platform.serve.stop()

def test_a_view_only_hub_forwards_reads_and_refuses_changes_before_reading_the_body(tmp_path, own_platform):
    platform, peers = own_platform
    hub = Hub(tmp_path, peers, account=False).start()
    try:
        hub.report("cime")
        hub.store.choose("cime", True)
        assert hub.get("/p/cime/echo", auth="none").status == 200
        assert platform.seen[-1]["identity"]["auth"] == "view"
        seen = len(platform.seen)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            reply = hub.request(method, "/p/cime/api/channels", body=b"{}", auth="none")
            assert reply.status == 403 and reply.json() == {"error": auth.view_only_guide(), "view_only": True}, method
            assert no_store(reply)
        conn = http.client.HTTPConnection("127.0.0.1", hub.serve.port, timeout=5)
        conn.putrequest("POST", "/p/cime/api/channels")
        conn.putheader("Content-Length", "1000")              # 본문은 보내지 않는다
        conn.endheaders()
        assert conn.getresponse().status == 403
        conn.close()
        assert len(platform.seen) == seen
    finally:
        hub.stop()


def test_a_restarted_hub_is_accepted_by_a_running_platform(tmp_path, own_platform):
    platform, peers = own_platform
    boots = []
    for _ in range(2):
        hub = Hub(tmp_path / str(len(boots)), peers).start()
        try:
            hub.login()
            hub.report("cime")
            hub.store.choose("cime", True)
            reply = hub.get("/p/cime/echo")
            assert reply.status == 200, reply.body
            boots.append(one(platform.seen[-1], link.HEADER_BOOT.lower()))
        finally:
            hub.stop()
        time.sleep(1.1)                                       # 새 기동 번호는 더 늦은 시각이어야 한다
    assert boots[0] != boots[1]


# ---- 실제 물린 플랫폼 앱의 표 ----

def test_the_attached_platform_opens_no_changing_route_to_a_view_only_visitor(rig):    # noqa: F811
    changing = [(m, shape) for m, shape in keyauth.flat_routes(rig.app) if m not in ("GET", "HEAD", "OPTIONS")]
    assert len(changing) > 30
    for method, shape in changing:
        path = re.sub(r"\{[^}]+\}", "x", shape)
        assert rig.app.state.access.level(method, path) not in (PUBLIC, VIEW), (method, shape)
    platform = rig.send("POST", "/api/channels", identity=rig.hub.identity("view"))
    assert platform.status_code == 403 and platform.json() == {"error": auth.view_only_guide(), "view_only": True}


def test_every_route_shape_of_the_platform_fits_the_audit_limit(rig):    # noqa: F811
    for _, shape in keyauth.flat_routes(rig.app):
        assert webapp.ROUTE_SHAPE.match(shape), shape


def test_a_case_variant_of_an_internal_address_is_not_found_on_the_platform(rig):    # noqa: F811
    assert rig.send("GET", "/Internal/health").status_code == 404


# ---- 본문 수신 시간 제한 ----

def stalled_body(hub: Hub, target: str, *, length: int = 10, part: bytes = b"abc", auth: Any = "session",
                 content_type: str = "text/plain", chunked: bool = False, csrf: bool = True) -> http.client.HTTPConnection:
    """머리글과 본문의 앞부분만 보내고 멈춘 요청. 답은 `getresponse()`로 읽는다."""
    conn = http.client.HTTPConnection("127.0.0.1", hub.serve.port, timeout=15)
    conn.putrequest("POST", target, skip_accept_encoding=True)
    conn.putheader("Content-Type", content_type)
    if auth == "session":
        conn.putheader("Cookie", f"{auth_module_cookie()}={hub.cookie}")
        conn.putheader("Origin", hub.url)
        if csrf:
            conn.putheader("X-CSRF-Token", hub.csrf)
    else:
        conn.putheader("Authorization", f"Bearer {auth[1]}")
    if chunked:
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"%x\r\n%s\r\n" % (len(part), part))
    else:
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        conn.send(part)
    return conn


def answer(conn: http.client.HTTPConnection) -> Reply:
    try:
        response = conn.getresponse()
        return Reply(response.status, [(k.lower(), v) for k, v in response.getheaders()], response.read())
    finally:
        conn.close()


@pytest.mark.parametrize("case", ["length", "chunked", "zip_form"])
def test_a_body_that_does_not_arrive_in_time_is_a_408_and_is_not_forwarded(world, monkeypatch, case):
    hub = world.hub
    assert forward.BODY_TIMEOUT == 30.0
    monkeypatch.setattr(forward, "BODY_TIMEOUT", 0.5)
    before = len(world.chzzk.seen)
    started = time.monotonic()
    if case == "zip_form":            # 폼의 CSRF 값은 넘기기보다 먼저 읽는다
        conn = stalled_body(hub, "/p/chzzk/api/files/download-zip", content_type=forward.FORM_TYPE, csrf=False)
    else:
        conn = stalled_body(hub, "/p/chzzk/echo", chunked=case == "chunked")
    reply = answer(conn)
    assert reply.status == 408 and reply.json()["code"] == "body_timeout" and no_store(reply)
    assert 0.4 < time.monotonic() - started < 10
    assert len(world.chzzk.seen) == before and reply.one("connection") == "close"
    assert hub.get("/p/chzzk/echo").status == 200


def test_a_body_that_arrives_in_pieces_within_the_time_is_forwarded(world, monkeypatch):
    monkeypatch.setattr(forward, "BODY_TIMEOUT", 5.0)
    conn = stalled_body(world.hub, "/p/chzzk/echo")
    time.sleep(0.2)
    conn.send(b"defghij")
    reply = answer(conn)
    assert reply.status == 200 and reply.json()["body"] == "abcdefghij"


# ---- 키의 진행 중 자리는 본문을 다 받은 뒤에 잡는다 ----

def test_a_key_request_holds_no_slot_until_its_body_has_arrived(world):
    hub = world.hub
    value, row = hub.make_key("operate")
    conn = stalled_body(hub, "/p/chzzk/echo", auth=("bearer", value))
    try:
        time.sleep(0.5)                                             # 허브가 본문을 기다리는 중이다
        assert hub.ctx.key_pending == {}
        conn.send(b"defghij")
        reply = answer(conn)
    finally:
        conn.close()
    assert reply.status == 200 and reply.json()["body"] == "abcdefghij" and hub.ctx.key_pending == {}
    assert reply.json()["identity"]["wait_write_ms"] == 0


def test_a_key_request_that_never_gets_its_body_leaves_other_slots_alone(world, monkeypatch, caplog):
    """본문을 못 받고 끝난 요청은 자리를 잡은 적이 없으므로 풀지도 않는다. 같은 키의 다른 요청의 자리가 남는다."""
    hub, p = world.hub, world.chzzk
    value, row = hub.make_key("operate")
    p.release.clear()
    held, response = hub.open("GET", "/p/chzzk/trickle", auth=("bearer", value))
    try:
        assert response is not None and response.read(5) == b"first"
        # 흘리는 중인 요청은 이미 답 머리글까지 받아 자리를 풀었다. 그래서 자리를 손으로 하나 잡아 둔다
        hub.ctx.key_pending[(row["id"], "read")] = 1
        monkeypatch.setattr(forward, "BODY_TIMEOUT", 0.5)
        with caplog.at_level(logging.INFO):
            reply = answer(stalled_body(hub, "/p/chzzk/echo", auth=("bearer", value)))
        assert reply.status == 408
        assert hub.ctx.key_pending == {(row["id"], "read"): 1}
        lines = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
        assert [(r.method, r.status) for r in lines] == [("POST", 408)]     # 넘기지 못한 요청도 감사 기록은 남는다
    finally:
        hub.ctx.key_pending.clear()
        p.release.set()
        held.close()


# ---- 응답 머리글을 기다리는 동안 받는 쪽이 끊으면 ----

def abandon_held(hub: Hub, platform: Platform, auth: Any = "session") -> http.client.HTTPConnection:
    """플랫폼이 응답 머리글을 붙들 요청을 보내고, 플랫폼에 닿은 뒤의 연결을 돌려준다(아직 끊지 않았다)."""
    before = len(platform.seen)
    conn, _ = hub.open("GET", "/p/chzzk/hold", auth=auth, wait=False)
    deadline = time.monotonic() + 5
    while len(platform.seen) == before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(platform.seen) == before + 1
    return conn


def wait_for(check: Any, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while not check() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(check())


@pytest.mark.parametrize("who", ["session", "key"])
def test_abandoning_a_request_before_the_answer_cancels_it_upstream(world, caplog, who):
    hub, p = world.hub, world.chzzk
    assert hub.forwarder.max_connections == 2
    p.release.clear()
    auth: Any = "session"
    if who == "key":
        value, row = hub.make_key("operate")
        auth = ("bearer", value)
    first, second = abandon_held(hub, p, auth), abandon_held(hub, p, auth)
    records = p.seen[-2:]
    try:
        assert settle(hub, timeout=0.2) == 2
        with caplog.at_level(logging.INFO):
            first.close()
            second.close()
            assert wait_for(lambda: all(r.get("disconnected") for r in records)), records      # 1초 안에 취소한다
            assert wait_for(lambda: busy_connections(hub, "chzzk") == 0 and hub.ctx.key_pending == {})
        assert hub.get("/p/chzzk/echo").status == 200                                         # 자리가 돌아왔다
        if who == "key":
            # 플랫폼이 실행했는지 알 수 없으므로 끊은 요청마다 한 번씩 차감한다(GET은 읽기)
            assert (len(hub.ctx.key_rates._seen.get((row["id"], "read"), ())),
                    len(hub.ctx.key_rates._seen.get((row["id"], "write"), ()))) == (2, 0)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    finally:
        p.release.set()


def test_an_answer_that_arrives_together_with_the_disconnect_is_dropped(world):
    """답이 온 것과 받는 쪽의 끊김이 겹치면 그 답은 전하지 않고 연결을 돌려준다(전할 곳이 없다). 접근 키 요청은 차감한다."""
    closed: list[bool] = []

    class Upstream:
        status_code = 200
        headers = httpx.Headers({"content-length": "0"})

        async def aclose(self) -> None:
            closed.append(True)

    class Client:
        async def send(self, built: Any, stream: bool) -> Any:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                pass                      # 취소가 닿은 그 순간에 답이 와 있었다
            return Upstream()

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def run() -> Any:
        built = httpx.Request("POST", "http://127.0.0.1:9/x")
        return await world.hub.forwarder._send(Client(), built, "chzzk", True, receive, "write")

    answer = asyncio.run(run())
    assert (answer.status_code, json.loads(answer.body)["code"]) == (502, "disconnected")
    assert answer.headers[link.HEADER_CHARGE] == "write" and closed == [True]


def test_a_request_that_is_not_abandoned_is_answered_while_another_one_is(world):
    hub, p = world.hub, world.chzzk
    p.release.clear()
    gone = abandon_held(hub, p)
    stays = abandon_held(hub, p)
    records = p.seen[-2:]
    try:
        gone.close()
        assert wait_for(lambda: bool(records[0].get("disconnected")))
        assert not records[1].get("disconnected")
        p.release.set()
        reply = answer(stays)
        assert reply.status == 200 and reply.body == b"held"
    finally:
        p.release.set()
    assert settle(hub) == 0


@pytest.mark.parametrize("leaves", [True, False])
def test_the_disconnect_watcher_never_outlives_the_wait_for_the_answer(tmp_path, leaves):
    cancelled: list[bool] = []
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def handler(request: Any) -> httpx.Response:
        try:
            await asyncio.sleep(30 if leaves else 0.05)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return httpx.Response(200)

    async def receive() -> Any:
        if messages:
            return messages.pop()
        await asyncio.sleep(0.05 if leaves else 30)
        return {"type": "http.disconnect"}

    peers = {"chzzk": Peer("chzzk", "http", "127.0.0.1", 9, link.Secret.from_text(secrets.token_urlsafe(36)))}
    ready = type("Shot", (), {"version_ok": True, "features": ("state", link.FORWARD)})()
    ctx = type("Ctx", (), {"peers": peers, "receiver": type("R", (), {"snapshot": lambda self, name: ready})()})()
    forwarder = forward.Forwarder(ctx, transport=httpx.MockTransport(handler))          # type: ignore[arg-type]
    scope = {"type": "http", "method": "GET", "path": "/p/chzzk/x", "query_string": b"", "headers": []}

    async def run() -> tuple[int, set[Any]]:
        response = await asyncio.wait_for(forwarder(Request(scope, receive), "chzzk", "/x",
                                                    {"auth": "session", "prefix": "/p/chzzk", "client": "192.0.2.1"}, None), 5)
        left = asyncio.all_tasks() - {asyncio.current_task()}
        if isinstance(response, forward.RelayResponse):
            await response.aclose()
        return response.status_code, left

    status, left = asyncio.run(run())
    assert (status, cancelled) == ((502, [True]) if leaves else (200, []))
    assert not left


# ---- 접근 키 요청에 허브가 스스로 만드는 오류의 꼴 ----

def key_shaped(reply: Reply, status: int, code: str) -> None:
    body = reply.json()
    assert reply.status == status and body["code"] == code, (reply.status, reply.body)
    assert set(body) == {"detail", "code"} and isinstance(body["detail"], str) and body["detail"], body
    assert no_store(reply) and "set-cookie" not in reply.names


HUB_ERRORS = [("GET", "/p/alpha/echo", 503, "platform_waiting"), ("GET", "/p/beta/echo", 502, "link_version"),
              ("GET", "/p/gamma/echo", 502, "link_version"), ("GET", "/p/dead/echo", 502, "platform_unreachable"),
              ("GET", "/p/youtube/echo", 502, "link_refused"), ("GET", "/p/chzzk/redirect", 502, "redirect_blocked"),
              ("GET", "/p/chzzk/unauthorized", 502, "platform_unauthorized"), ("OPTIONS", "/p/chzzk/echo", 405, "method_not_allowed"),
              ("GET", "/p/chzzk/a\"b", 502, "bad_target"),
              ("GET", "/p/nothing/echo", 404, "not_found"), ("GET", "/p/chzzk/internal/x", 404, "not_found"),
              ("POST", "/p/chzzk", 404, "not_found")]


@pytest.mark.parametrize("method,target,status,code", HUB_ERRORS)
def test_the_hubs_own_errors_for_a_key_request_carry_detail_and_code(world, method, target, status, code):
    value, _ = world.hub.make_key("operate")
    key_shaped(world.hub.request(method, target, auth=("bearer", value)), status, code)


def test_the_other_hub_errors_for_a_key_request_have_the_same_shape(world, monkeypatch):
    hub, p = world.hub, world.chzzk
    value, _ = hub.make_key("operate")
    auth = ("bearer", value)
    key_shaped(hub.get("/p/chzzk/echo", [("Accept", "a"), ("Accept", "b")], auth=auth), 400, "duplicate_header")
    p.release.clear()
    held = [hub.open("GET", "/p/chzzk/trickle") for _ in range(2)]
    try:
        for _, response in held:
            assert response is not None and response.read(5) == b"first"
        key_shaped(hub.get("/p/chzzk/echo", auth=auth), 503, "platform_busy")
    finally:
        p.release.set()
        for conn, response in held:
            if response is not None:
                with contextlib.suppress(Exception):
                    response.read()
            conn.close()
    assert settle(hub) == 0
    monkeypatch.setattr(forward, "BODY_TIMEOUT", 0.3)
    key_shaped(answer(stalled_body(hub, "/p/chzzk/echo", auth=auth)), 408, "body_timeout")
    monkeypatch.setattr(forward, "BODY_TIMEOUT", 30.0)
    monkeypatch.setattr(hub.ctx, "forward", None)
    key_shaped(hub.get("/p/chzzk/echo", auth=auth), 503, "not_ready")


def test_session_answers_keep_their_shape(world, monkeypatch):
    hub = world.hub
    for target, status, code in (("/p/alpha/echo", 503, "platform_waiting"), ("/p/dead/echo", 502, "platform_unreachable")):
        reply = hub.get(target)
        assert reply.status == status and set(reply.json()) == {"error", "code"} and reply.json()["code"] == code
    for target in ("/p/nothing/echo", "/p/chzzk/internal/x"):
        reply = hub.get(target)
        assert reply.status == 404 and set(reply.json()) == {"error"}, reply.body


def test_a_missing_address_says_nothing_about_whether_the_key_is_right(world, monkeypatch):
    hub = world.hub
    value, _ = hub.make_key("view")
    failed: list[Any] = []
    monkeypatch.setattr(hub.ctx.key_limiter, "fail", lambda *a: failed.append(a))
    for target in ("/p/nothing/echo", "/p/chzzk/internal/x"):
        right, wrong = (hub.get(target, auth=("bearer", v)) for v in (value, "vr_" + "0" * 43))
        assert (right.status, right.body) == (wrong.status, wrong.body) == (404, right.body)
    assert not failed


# ---- 허용 머리글의 서명: 허브는 실제로 나가는 요청의 값을 묶는다 ----

def tamper(hub: Hub, monkeypatch: Any, method: str, change: Any) -> None:
    """넘기기의 HTTP 클라이언트의 `build_request`(서명 전)나 `send`(서명 뒤)에서 요청을 고친다."""
    client = hub.forwarder._client("chzzk")
    real = getattr(client, method)

    def build(*args: Any, **kwargs: Any) -> Any:
        built = real(*args, **kwargs)
        change(built)
        return built

    async def send(built: Any, **kwargs: Any) -> Any:
        change(built)
        return await real(built, **kwargs)

    monkeypatch.setattr(client, method, build if method == "build_request" else send)


def test_the_hub_signs_the_headers_of_the_request_that_actually_leaves(world, monkeypatch):
    hub = world.hub
    tamper(hub, monkeypatch, "build_request", lambda built: built.headers.update({"Accept-Language": "added"}))
    reply = hub.get("/p/chzzk/echo")
    assert reply.status == 200 and ["accept-language", "added"] in reply.json()["headers"]


@pytest.mark.parametrize("change", [{"Content-Type": "text/other"}, {"Range": "bytes=5-6"}, {"Accept": ""}])
def test_a_header_changed_on_the_way_is_refused_by_the_platform(world, monkeypatch, change):
    hub = world.hub
    tamper(hub, monkeypatch, "send", lambda built: built.headers.update(change))
    reply = hub.request("POST", "/p/chzzk/echo", [("Content-Type", "text/plain")], b"x")
    assert reply.status == 502 and reply.json()["code"] == "link_refused"


@pytest.mark.parametrize("method,body", [("GET", None), ("HEAD", None), ("POST", b""), ("POST", b"x"), ("DELETE", None)])
def test_the_client_adds_none_of_the_allowed_headers_by_itself(world, method, body):
    built = world.hub.forwarder._client("chzzk").build_request(method, "http://127.0.0.1:9/x", content=body)
    assert not {name.lower() for name in built.headers} & ALLOWED_REQUEST


def test_every_reason_the_platform_gate_gives_is_one_the_hub_logs_by_name():
    """허브가 모르는 까닭은 `other`로 적힌다. 관문이 내는 이름이 빠지지 않게 한다."""
    assert {"headers", "platform", "signature", "time", "reused", "boot", "too_large", "link_version", "prefix"} <= forward.REFUSAL_REASONS


def test_off_key_records_without_body_budget_or_slot(tmp_path, own_platform, caplog, monkeypatch):
    platform, peers = own_platform
    hub = Hub(tmp_path, peers).start()
    try:
        hub.login()
        value, row = hub.make_key("operate")
        from live_recorder.hub import keygate
        monkeypatch.setattr(keygate, "open_request", lambda *args: pytest.fail("진행 중 자리를 잡았다"))
        with caplog.at_level(logging.INFO):
            reply = answer(stalled_body(hub, "/p/cime/api/channels", auth=("bearer", value)))
        assert reply.status == 409 and reply.json()["state"] == "waiting"
        assert hub.ctx.key_pending == {} and not platform.seen
        assert all(not hub.ctx.key_rates._seen.get((row["id"], kind)) for kind in ("write", "read"))
        used = next(k for k in hub.get("/api/keys").json()["keys"] if k["id"] == row["id"])
        assert used["uses"] == 1 and used["last_used_at"]
        audit = [r for r in caplog.records if getattr(r, "event", "") == "api_key_request"]
        assert [(r.method, r.status) for r in audit] == [("POST", 409)]
    finally:
        hub.stop()
