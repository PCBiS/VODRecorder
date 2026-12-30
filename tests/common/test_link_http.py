"""제어 요청은 넘김과 다른 입구에서 끝나야 한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import secrets
import socket
import threading
import time
import uuid

import pytest

from live_recorder.core import link, link_http
from live_recorder.web import hubgate


def press():
    return dict(press_id="p1", extension="demo", value="button", pressed_at=1)


def secret():
    return link.Secret(secrets.token_bytes(32))


async def unreachable(scope, receive, send):
    raise AssertionError("내부 요청이 앱에 닿았다")


def make_gate(key):
    endpoint = link_http.LinkEndpoint(link.HUB_TO_PLATFORM, {"demo": key})
    gate = hubgate.HubGate(unreachable, secret=key, platform="demo", limit=1024, endpoint=endpoint)
    return gate, endpoint


def envelope(key, *, platform="demo", version=1, reply=False):
    now, number = int(time.time()), uuid.uuid4().hex
    body = json.dumps(press()).encode()
    signature = link.sign(key, direction=link.HUB_TO_PLATFORM, method="POST", path=link.BUTTON_PATH,
                          platform=platform, ts=now, request_id=number, body=body, version=version, reply=reply)
    headers = {"content-type": "application/json", "content-length": str(len(body)),
               link.HEADER_PLATFORM: platform, link.HEADER_VERSION: str(version), link.HEADER_REQUEST: number,
               link.HEADER_SIGNATURE: signature, link.HEADER_TIME: str(now)}
    return [(name.lower().encode(), value.encode()) for name, value in headers.items()], body


def call(gate, envelope, *, read=True, slow=False, **over):
    headers, body = envelope
    scope = dict(type="http", method="POST", path=link.BUTTON_PATH, headers=headers)
    sent = []

    async def receive():
        assert read
        if slow:
            await asyncio.Event().wait()
        return dict(type="http.request", body=body)

    async def send(message):
        sent.append(message)

    asyncio.run(gate({**scope, **over}, receive, send))
    return sent[0]["status"], dict(sent[0]["headers"])


def test_control_is_authenticated_once_and_isolated_from_forwarding(monkeypatch):
    key = secret()
    gate, endpoint = make_gate(key)
    seen = []
    assert call(gate, envelope(key))[0] == 501
    endpoint.register("button_press", lambda platform, body: seen.append((platform, body))
                      or dict(press_id=body["press_id"], handled=True))
    request = envelope(key)
    for over in (dict(method="GET"), dict(query_string=b"x=1"), dict(raw_path=b"/internal/link/%62utton")):
        assert call(gate, request, read=False, **over)[0] == 404
    headers, body = request
    for pair in headers:
        status, _ = call(gate, (headers + [pair], body), read=False)
        assert status == (413 if pair[0] == b"content-length" else 400)
    assert call(gate, envelope(key, platform="other"), read=False)[0] == 401
    assert call(gate, envelope(secret()))[0] == 401
    assert call(gate, envelope(key, version=2))[0] == 409
    assert call(gate, envelope(key, reply=True))[0] == 401
    monkeypatch.setattr(hubgate, "BODY_TIMEOUT", 0.01)
    status, headers = call(gate, request, slow=True)
    assert status == 408 and headers[b"connection"] == b"close"
    assert seen == []
    assert call(gate, request)[0] == 200
    assert call(gate, request)[0] == 401
    assert seen == [("demo", press())]


def test_handler_errors_and_oversize_replies_are_private(monkeypatch, caplog):
    key = secret()
    gate, endpoint = make_gate(key)
    monkeypatch.setattr(link_http, "MAX_BODY", 160)

    def handle(platform, data):
        if mode == "refusal":
            raise link_http.Refused(409, "conflict")
        if mode == "exception":
            raise RuntimeError("hidden-message")
        return dict(press_id=data["press_id"], handled=True, answer="가" * 140)

    endpoint.register("button_press", handle)
    for mode, expected in (("exception", 500), ("size", 500), ("refusal", 409)):
        assert call(gate, envelope(key))[0] == expected
    errors = [r for r in caplog.records if getattr(r, "event", "") == "link_handler_failed"]
    assert [r.reason for r in errors] == ["RuntimeError", "LinkError"]
    assert all(not r.exc_info and r.levelname == "ERROR" for r in errors)
    assert "hidden-message" not in caplog.text and "가" * 140 not in caplog.text


def test_endpoint_rejects_opposite_direction_before_reading_body():
    key = secret()
    _, endpoint = make_gate(key)
    assert call(endpoint.serve, envelope(key), path=link.STATE_PATH, read=False)[0] == 404


@pytest.mark.parametrize("case", ["refused", "dns", "tls", "tls_timeout", "headers", "body", "partial", "http", "timeout", "version"])
def test_only_connection_failures_are_unsent(case, monkeypatch):
    done = threading.Event()
    key = secret()

    def serve():
        server.settimeout(5)
        with server.accept()[0] as conn:
            conn.settimeout(5)
            if case in ("tls", "tls_timeout"):
                assert conn.recv(4096)
                if case == "tls_timeout":
                    assert done.wait(5)
                else:
                    conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            with conn.makefile("rb", buffering=0) as stream:
                assert stream.readline().startswith(b"POST ")
                headers = http.client.parse_headers(stream)
                if case == "headers":
                    return
                assert json.loads(stream.read(int(headers["Content-Length"]))) == press()
                if case == "partial":
                    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 20\r\n"
                    for field in link_http._SIGNED:
                        head += f"{field}: {headers[field]}\r\n".encode()
                    conn.sendall(head + b"\r\n{")
                if case == "version":
                    version = link.LINK_VERSION + 1
                    reply = {field: headers[field] for field in link_http._SIGNED}
                    reply[link.HEADER_VERSION] = str(version)
                    reply[link.HEADER_SIGNATURE] = link.sign(
                        key, direction=link.PLATFORM_TO_HUB, platform="demo", method="POST", path=link.BUTTON_PATH,
                        ts=int(headers[link.HEADER_TIME]), request_id=headers[link.HEADER_REQUEST], body=b"{}",
                        version=version, reply=True)
                    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n"
                    conn.sendall(head + b"".join(f"{k}: {v}\r\n".encode() for k, v in reply.items()) + b"\r\n{}")
                if case == "http":
                    conn.sendall(b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\n\r\n")
                if case == "timeout":
                    assert done.wait(5)

    with socket.socket() as server, ThreadPoolExecutor(1) as pool:
        server.bind(("127.0.0.1", 0))
        host, port = server.getsockname()
        task = None
        if case == "dns":
            host = "missing.invalid"
        elif case != "refused":
            server.listen()
            task = pool.submit(serve)
        if case.endswith("timeout"):
            monkeypatch.setattr(link_http, "HTTP_TIMEOUT", 0.5)
        client = link_http.LinkClient("demo", key, "https" if case.startswith("tls") else "http",
                                      host, port, link.HUB_TO_PLATFORM)
        try:
            with pytest.raises(link.LinkError) as exc:
                client.send(link.BUTTON_PATH, press())
        finally:
            done.set()
            if task:
                task.result()
        assert exc.value.reason == {"http": "http_reply", "version": "link_version"}.get(case, "transport")
        assert exc.value.unsent is (case in ("refused", "dns", "tls", "tls_timeout"))


def test_connection_is_not_reopened_during_request(monkeypatch):
    def interrupted(conn, *args, **kwargs):
        assert conn.sock is not None and not conn.auto_open
        raise ConnectionResetError

    monkeypatch.setattr(http.client.HTTPConnection, "request", interrupted)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        client = link_http.LinkClient("demo", secret(), "http", *server.getsockname(), link.HUB_TO_PLATFORM)
        with pytest.raises(link.LinkError) as exc:
            client.send(link.BUTTON_PATH, press())
        assert exc.value.reason == "transport" and not exc.value.unsent
