"""서명된 플랫폼 로그 ZIP과 허브의 스트리밍 묶음을 실제 소켓으로 확인한다."""

import asyncio
import io
import json
import secrets
import threading
import time
import zipfile
from dataclasses import replace

import pytest

from live_recorder.core import link, secretstore
from live_recorder.hub.peers import Peer
from live_recorder.web.hubgate import IDENTITY_KEY
from test_hub_forward import Hub, Platform, one
from test_hub_logs import EXPORT, PROXY, export_headers, export_logs
from test_logview import rec, write


def make_zip():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("known.txt", "플랫폼 ZIP")
    return out.getvalue()


CHILD_ZIP = make_zip()


class ExportPeer(Platform):
    def __init__(self, name, mode):
        super().__init__(name, secrets.token_urlsafe(36))
        self.mode = mode
        self.started = threading.Event()
        self.gone = threading.Event()

    async def asgi(self, scope, receive, send):
        if scope["path"] != EXPORT:
            return await super().asgi(scope, receive, send)
        body = (await receive())["body"]
        record = {"headers": [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope["headers"]],
                  "method": scope["method"], "body": body, "identity": scope["state"][IDENTITY_KEY],
                  "raw_path": scope["raw_path"], "query": scope["query_string"]}
        self.seen.append(record)
        self.started.set()
        if self.mode == "http":
            return await self._reply(send, 503, [], b"not available")
        if self.mode == "invalid":
            return await self._reply(send, 200, [("Content-Type", "application/zip")], b"not a zip")
        if self.mode == "declared":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"33554433")]})
            while (await receive())["type"] != "http.disconnect":
                pass
            self.gone.set()
            return
        if self.mode == "chunked":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x" * 4095, "more_body": True})
            return await send({"type": "http.response.body", "body": b"yy"})
        if self.mode == "cut":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"40")]})
            await send({"type": "http.response.body", "body": CHILD_ZIP[:20], "more_body": True})
            raise RuntimeError("응답을 보내다 끊었습니다")
        if self.mode in ("wait", "wait_body"):
            if self.mode == "wait_body":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": CHILD_ZIP[:20], "more_body": True})
            try:
                while not self.release.is_set():
                    try:
                        message = await asyncio.wait_for(receive(), 0.05)
                    except TimeoutError:
                        continue
                    if message["type"] == "http.disconnect":
                        self.gone.set()
                        return
                if self.mode == "wait_body":
                    return await send({"type": "http.response.body", "body": CHILD_ZIP[20:]})
                return await self._reply(send, 200, [], CHILD_ZIP)
            finally:
                self.gone.set()
        return await self._reply(send, 200, [("Content-Type", "application/zip")], CHILD_ZIP)


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    from live_recorder.web.auth import PROXY_SECRET_ENV

    monkeypatch.setenv(PROXY_SECRET_ENV, PROXY)
    platforms = [ExportPeer("first", "ok"), ExportPeer("last", "ok"), ExportPeer("off", "ok")]
    try:
        for platform in platforms:
            platform.serve.start()
        peers = {p.name: Peer(p.name, "http", "127.0.0.1", p.port, link.Secret.from_text(p.secret)) for p in platforms}
        hub = Hub(tmp_path, peers).start()
        try:
            hub.login()
            for platform in platforms:
                hub.report(platform.name)
                if platform.name != "off":
                    hub.store.choose(platform.name, True)
            yield hub, platforms
        finally:
            for platform in platforms:
                platform.release.set()
            hub.stop()
    finally:
        for platform in platforms:
            platform.serve.stop()


def open_zip(reply):
    assert reply.status == 200
    assert reply.all("content-type") == ["application/zip"]
    assert reply.all("cache-control") == ["no-store"]
    assert "logs-hub-" in reply.all("content-disposition")[0]
    return zipfile.ZipFile(io.BytesIO(reply.body))


def test_hub_bundle_keeps_platform_zip_bytes_and_reuses_forwarder(bundle):
    hub, (first, last, off) = bundle
    cfg = hub.cfg
    cfg.instance_log_dir.mkdir(parents=True, exist_ok=True)
    bot, chat, setup = "sample-bot", "-907", "sample-setup"
    secretstore.telegram_save(cfg.telegram_path, bot, chat)
    cfg.setup_code_path.write_text(setup)
    key, _ = hub.make_key("view")
    tokens = (hub.cookie, hub.csrf, bot, chat, setup, PROXY, key)
    write(cfg.instance_log_dir / cfg.log_filename, [
        rec(i, level="WARNING", msg=f"가리기 시험 {token}", tmpl=token, exc=token) for i, token in enumerate(tokens)
    ])
    assert hub.get("/p/first/echo").status == 200
    reply = export_logs(hub, payload={"range": "all", "strict": True}, path=EXPORT + "?target=ignored",
                        headers=(("X-VR-Link-Identity", "forged"), ("Accept", "application/example")))
    with open_zip(reply) as archive:
        assert archive.namelist() == ["logs/hub.jsonl", "diagnostics/summary.json", "diagnostics/log_summary.json",
                                      "platforms/first.zip", "platforms/last.zip", "manifest.json"]
        assert archive.read("platforms/first.zip") == archive.read("platforms/last.zip") == CHILD_ZIP
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["range"]["key"] == "all" and manifest["level"] == "strict"
        assert {p["platform"]: p["status"] for p in manifest["sources"]} == {
            "first": "included", "last": "included", "off": "off",
        }
        for name in archive.namelist():
            assert all(token.encode() not in archive.read(name) for token in tokens)

    assert hub.get("/p/first/echo").status == 200
    before, zipped, after = first.seen
    assert {one(record, link.HEADER_BOOT.lower()) for record in (before, zipped, after)} == {hub.forwarder.boot}
    assert [int(one(record, link.HEADER_SEQ.lower())) for record in (before, zipped, after)] == [1, 2, 3]
    assert zipped["method"] == "POST" and zipped["raw_path"] == EXPORT.encode() and not zipped["query"]
    assert json.loads(zipped["body"]) == {"range": "all", "strict": True}
    assert zipped["identity"]["auth"] == "session" and zipped["identity"]["prefix"] == "/p/first"
    assert not {"authorization", "cookie", "x-csrf-token", "accept"} & {k for k, _ in zipped["headers"]}
    assert len(last.seen) == 1 and not off.seen


@pytest.mark.parametrize("mode,reason", [
    ("http", "http_503"), ("invalid", "invalid_zip"), ("declared", "too_large"),
    ("chunked", "too_large"), ("cut", "incomplete"), ("wait", "timeout"), ("wait_body", "timeout"),
    ("stale", "lost"),
])
def test_hub_bundle_skips_one_failed_source_and_keeps_the_next(bundle, monkeypatch, mode, reason):
    from live_recorder.hub import logs

    hub, (first, last, off) = bundle
    first.mode = mode
    if mode == "chunked":
        monkeypatch.setattr(logs, "PLATFORM_ZIP_MAX", 4096)
    monkeypatch.setattr(logs, "PLATFORM_ZIP_SECONDS", 0.4)
    if mode == "stale":
        shot = hub.receiver.snapshot(first.name)
        hub.receiver._snapshots[first.name] = replace(shot, received=shot.received - 60)
    with open_zip(export_logs(hub)) as archive:
        assert "platforms/first.zip" not in archive.namelist()
        assert archive.read("platforms/last.zip") == CHILD_ZIP
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["sources"][0] == {"platform": "first", "status": "failed", "reason": reason}
    assert last.started.is_set() and not off.started.is_set()
    if mode == "stale":
        assert not first.started.is_set()
    if mode in ("declared", "wait", "wait_body"):
        assert first.gone.wait(5)


@pytest.mark.parametrize("mode", ["wait", "wait_body"])
def test_hub_bundle_disconnect_releases_upstream_and_export_slot(bundle, mode):
    hub, (first, last, _off) = bundle
    first.mode = mode
    conn, response = hub.open("POST", EXPORT, export_headers(hub), b"{}")
    try:
        assert response.status == 200
        assert first.started.wait(5)
        assert not last.started.is_set()
        assert export_logs(hub).status == 409
    finally:
        response.close()
        conn.close()

    assert first.gone.wait(5)
    assert not last.started.is_set()
    first.mode = "ok"
    deadline = time.monotonic() + 5
    again = export_logs(hub)
    while again.status == 409 and time.monotonic() < deadline:
        time.sleep(0.02)
        again = export_logs(hub)
    with open_zip(again) as archive:
        assert archive.read("platforms/last.zip") == CHILD_ZIP
