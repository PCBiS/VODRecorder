"""실제 루프백 HTTP를 쓰는 플랫폼 접점 시험과 시험용 허브."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from live_recorder import logmask, web
from live_recorder.core import childenv, link
from live_recorder.core.extensions import AccessRule, Extension, ExtensionHost
from live_recorder.instance import scope, state_link
from live_recorder.platforms import registry
from live_recorder.recording.engine import Engine

PATH = "/internal/link/state"


class Hub:
    """요청 바이트를 검사하고 주어진 선택을 응답에 싣는 시험용 상대."""

    def __init__(self, platform, secret):
        self.platform = platform
        self.secret = secret
        self.guard = link.OnceGuard()
        self.reports = []
        self.requests = []
        self.reply = link.STATE_REPLY.build(link_version=link.LINK_VERSION, features=["state", "handoff"],
                                            selection=1, selected=False, others_recording="unknown",
                                            held_paths=["잡은 파일.mp4"], disk_ok=False, disk_free_bytes=1234)
        self.mode = ""
        self.last_reply = None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    size = int(self.headers["Content-Length"])
                    if self.path != PATH or self.headers.get_content_type() != "application/json" or not 0 < size <= 1024**2:
                        raise ValueError
                    body = self.rfile.read(size)
                    response, headers = hub.handle(body, self.headers)
                except (TypeError, ValueError):
                    self.send_error(400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(response)

        hub = self
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def handle(self, body, headers):
        version = int(headers[link.HEADER_VERSION])
        request_id = headers[link.HEADER_REQUEST]
        if headers[link.HEADER_PLATFORM] != self.platform:
            raise ValueError
        link.verify(self.secret, headers[link.HEADER_SIGNATURE], direction=link.PLATFORM_TO_HUB,
                    platform=self.platform, method="POST", path=PATH, ts=int(headers[link.HEADER_TIME]),
                    request_id=request_id, body=body, version=version, now=int(time.time()), guard=self.guard)
        data = json.loads(body)
        report = link.STATE_REPORT.read(data)
        if report != data or self.platform != report["platform"] or version != report["link_version"]:
            raise ValueError
        link.check_peer(version, report["features"], ("state",))
        self.reports.append(report)
        self.requests.append((body, dict(headers)))

        if self.mode == "replay":
            return self.last_reply
        reply = self.reply.copy()
        if self.mode == "version":
            reply["link_version"] += 1
        elif self.mode == "unknown":
            reply["future_field"] = True
        elif self.mode == "oversize":
            reply["held_paths"] = ["x" * (link.MAX_TEXT + 1)]
        elif self.mode == "integer":
            reply["disk_free_bytes"] = 2**63
        elif self.mode == "feature":
            reply["features"] = ["handoff"]
        ts = int(time.time()) - (link.SKEW_SECONDS + 2 if self.mode == "clock" else 0)
        reply_id = uuid.uuid4().hex if self.mode == "request" else request_id
        wire = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        if self.mode == "duplicate":
            wire = wire[:-1] + b', "selected": true}'
        if self.mode == "body":
            wire += b" " * (1024**2 + 1)
        version = reply["link_version"]
        signature = link.sign(self.secret, direction=link.HUB_TO_PLATFORM, platform=self.platform,
                              method="POST", path=PATH, ts=ts, request_id=reply_id, body=wire, version=version, reply=True)
        if self.mode == "signature":
            wire = wire + b" "
        self.last_reply = (wire, {link.HEADER_VERSION: str(version), link.HEADER_PLATFORM: self.platform,
                                 link.HEADER_TIME: str(ts), link.HEADER_REQUEST: reply_id,
                                 link.HEADER_SIGNATURE: signature})
        return self.last_reply


@pytest.fixture
def setup_link(monkeypatch):
    created = []

    def setup(platform="cime", *, file=None):
        monkeypatch.setattr(scope, "_scope", scope.Scope(platform, attached=True))
        raw = secrets.token_urlsafe(36)
        hub = Hub(platform, link.Secret.from_text(raw))
        created.append(hub)
        monkeypatch.setenv(state_link.URL_ENV, hub.url)
        monkeypatch.delenv(state_link.SECRET_ENV, raising=False)
        monkeypatch.delenv(state_link.SECRET_FILE_ENV, raising=False)
        if file is not None:
            file.write_text(raw + "\n")
            monkeypatch.setenv(state_link.SECRET_FILE_ENV, str(file))
        else:
            monkeypatch.setenv(state_link.SECRET_ENV, raw)
        monkeypatch.setenv(state_link.INTERVAL_ENV, "0.1")
        return hub, raw

    yield setup
    for hub in created:
        if hub.thread.is_alive():
            hub.close()


@pytest.fixture
def engine(harness):
    return Engine(harness.cfg, harness.timings)


@contextlib.asynccontextmanager
async def started(engine):
    await engine.start()
    try:
        yield
    finally:
        await engine.stop()


def test_signed_round_trip_selection_order_and_persistence(engine, setup_link, tmp_path):
    """실제 씨미 켜기·끄기, 적용 번호, 받는 쪽 재전송 거부, 재시작에 남긴 선택."""
    hub, raw = setup_link(file=tmp_path / "link-secret")
    platform = registry.get("cime")
    client = state_link.StateClient.from_env(engine, platform)
    assert client is not None and not client.allows_recording()
    assert state_link.SECRET_FILE_ENV not in os.environ
    assert raw not in repr(client.config)

    async def run():
        async with started(engine):
            client.seq += 1
            sent = client.report()
            reply, status = await asyncio.to_thread(client.transport.exchange, sent)
            assert hub.reports == [sent]
            assert reply == hub.reply
            assert status == state_link.HubStatus(("state", "handoff"), "unknown", ("잡은 파일.mp4",), False, 1234)
            assert sent["roots"] == [str(engine.cfg.record_root / "cime")]
            assert sent["recording"] == sent["live"] == sent["unfinished"] == 0
            assert {"ffmpeg", "ffprobe", "receiver"} <= set(sent["tools"])
            assert sent["extensions"] and sent["dot_dirs"]
            assert sent["enabled_extensions"] == sent["busy_paths"] == sent["button_extensions"] == []
            assert sent["activity_count"] == sent["reserved_bytes"] == 0
            assert not sent["selected"] and sent["applied_selection"] == 0

            await client.tick()
            assert (client.applied_selection, engine.platform_on("cime")) == (1, False)
            hub.reply.update(selection=2, selected=True)
            await client.tick()
            assert (client.applied_selection, engine.platform_on("cime")) == (2, True)
            for number in (2, 1):
                hub.reply.update(selection=number, selected=False)
                await client.tick()
                assert client.applied_selection == 2 and engine.platform_on("cime")
                assert hub.reports[-1]["selected"] and hub.reports[-1]["applied_selection"] == 2
            hub.reply.update(selection=3, selected=False)
            await client.tick()
            assert client.applied_selection == 3 and not engine.platform_on("cime")
            await client.tick()
            assert not hub.reports[-1]["selected"] and hub.reports[-1]["applied_selection"] == 3
            assert [r["seq"] for r in hub.reports] == list(range(1, 8))
            assert {r["generation"] for r in hub.reports} == {client.generation}
            assert link.boot_start(client.generation) is not None

            body, headers = hub.requests[0]
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=2)) as conn:
                conn.request("POST", PATH, body, headers)
                with conn.getresponse() as response:
                    assert response.status == 400
            assert len(hub.reports) == 7

    asyncio.run(run())
    restored = state_link.StateClient(client.config, engine, platform, None)
    assert (restored.applied_selection, restored.selected) == (3, False)
    assert restored.generation != client.generation and restored.seq == 0



def test_reports_active_extension_and_buttons(engine, setup_link, monkeypatch):
    hub, _ = setup_link()
    folder = engine.cfg.record_root / "확장 자료"
    busy = folder / "작업 중.part"
    extension = Extension()
    extension.name = "test_state"
    extension.access_rules = (AccessRule("GET", "/notes", "login", "view", key_extra="notes"),)
    host = ExtensionHost(engine.cfg, engine.events, [extension])
    monkeypatch.setattr(host, "file_roots", lambda: [(str(folder), extension.name, "test")])
    monkeypatch.setattr(host, "lock_targets", lambda: [busy])
    engine.ext_dot_dirs = lambda: (".test-state",)
    client = state_link.StateClient.from_env(engine, registry.get("cime"), host)

    async def run():
        async with started(engine):
            engine.notifier.set_button_handler(extension.name, lambda ref: None)
            await client.tick()
            report = hub.reports[-1]
            assert report["enabled_extensions"] == report["button_extensions"] == [extension.name]
            assert extension.name in report["extensions"]
            assert report["key_extras"] == ["notes"]
            assert str(folder) in report["roots"] and str(busy) in report["busy_paths"]
            assert ".test-state" in report["dot_dirs"]

    asyncio.run(run())


def test_existing_session_defers_disable(engine, setup_link, caplog):
    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    hub.reply.update(selected=True)

    async def run():
        async with started(engine):
            await client.tick()
            ch = await engine.add_channel(channel_id="1007346", name="시험 채널", platform="cime", auto_record=False)
            part = str(Path(ch.output_dir) / "받는 중.mp4.part")
            session = engine.store.create_session(platform="cime", channel_id=ch.channel_id, part_path=part)
            hub.reply.update(selection=2, selected=False)
            await client.tick()
            await client.tick()
            assert client.applied_selection == 1 and engine.platform_on("cime") and client.allows_recording()
            assert part in hub.reports[-1]["busy_paths"] and ch.output_dir in hub.reports[-1]["roots"]
            assert [r.reason for r in caplog.records if getattr(r, "event", "") == "link_selection_pending"] == ["disable_refused"]
            engine.store.update_session(session, ended_at="2026-12-25T00:00:00+00:00", finalize_status="pending")
            await client.tick()
            assert hub.reports[-1]["unfinished"] == 1
            assert client.applied_selection == 2 and not engine.platform_on("cime")

    asyncio.run(run())


def test_hub_turns_on_an_opt_in_platform_and_the_platforms_own_block_still_holds(engine, setup_link, monkeypatch, caplog):
    """고지 동의는 허브가 지킨다(동의 기록이 있을 때만 켜짐을 보낸다). 플랫폼은 따로 묻지 않고,
    자기 점검(환경변수로 막은 플랫폼)은 그대로 지킨다."""
    from live_recorder.platforms.cime.platform import ENV_FORBID

    hub, _ = setup_link()
    monkeypatch.delenv("LIVE_RECORDER_LINK_OPT_IN_AGREED", raising=False)   # 옛 임시 값은 이제 읽지 않는다
    platform = registry.get("cime")
    assert platform.opt_in
    client = state_link.StateClient.from_env(engine, platform)
    hub.reply.update(selected=True)

    async def run():
        async with started(engine):
            monkeypatch.setenv(ENV_FORBID, "off")
            await client.tick()
            assert client.applied_selection == 0 and not engine.platform_on("cime")
            assert "enable_refused" in [getattr(r, "reason", "") for r in caplog.records]
            assert "consent_required" not in [getattr(r, "reason", "") for r in caplog.records]
            monkeypatch.delenv(ENV_FORBID)
            await client.tick()
            assert client.applied_selection == 1 and engine.platform_on("cime")

    asyncio.run(run())


def test_bad_replies_do_not_change_state(engine, setup_link):
    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))

    async def run():
        async with started(engine):
            await client.tick()
            saved = client.status
            hub.reply.update(selection=2, selected=True)
            errors = {"replay": "reused", "signature": "signature", "clock": "time", "version": "link_version",
                      "oversize": "too_long", "integer": "range", "duplicate": "duplicate",
                      "request": "reply_id", "body": "too_long", "feature": "feature"}
            for mode, reason in errors.items():
                hub.mode = mode
                with pytest.raises(link.LinkError) as caught:
                    await client.tick()
                assert caught.value.reason == reason
                assert client.status is saved and client.applied_selection == 1 and not engine.platform_on("cime")

    asyncio.run(run())


def test_unknown_reply_fields_are_ignored(engine, setup_link):
    """허브가 새 필드를 더해도 아는 필드만 읽고 그대로 적용한다(같은 이름이 둘이면 거부는 그대로)."""
    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    hub.mode = "unknown"
    hub.reply.update(selection=2, selected=True)

    async def run():
        async with started(engine):
            await client.tick()
            assert client.applied_selection == 2 and engine.platform_on("cime")
            assert "future_field" not in vars(client.status)

    asyncio.run(run())


def test_recording_continues_with_hub_offline(engine, harness, server, setup_link):
    hub, _ = setup_link("chzzk")
    hub.reply.update(selected=True)
    harness.add_channel(output_dir="chzzk/ch1")
    broadcast = server.go_live(title="허브 단절 시험")
    client = state_link.StateClient.from_env(engine, registry.get("chzzk"))

    async def run():
        async with started(engine), state_link.reporting(client):
            recording = await harness.until(harness.recording, what="허브 선택 뒤 녹화")
            assert client.applied_selection == 1
            await harness.until(lambda: any(r["recording"] and r["live"] for r in hub.reports), what="녹화 보고")
            await asyncio.to_thread(hub.close)
            seq = client.seq
            await harness.until(lambda: client.seq > seq, what="허브가 끊긴 뒤 재시도")
            assert engine.started and client.allows_recording()
            assert harness.recording()["id"] == recording["id"]
            broadcast.end()
            assert (await harness.until(harness.finalized, what="허브 없이 녹화 마무리"))[0]["finalize_status"] == "done"

    asyncio.run(run())


@pytest.mark.parametrize("have_url, have_secret, secret_file, why", [
    (False, True, None, "주소 없음"),
    (True, False, None, "비밀 없음"),
    (True, True, "same", "비밀을 값과 파일 둘 다로 줌"),
    (True, False, "missing", "비밀 파일을 읽을 수 없음"),
    (True, False, "short", "비밀이 짧음"),
    (True, False, "huge", "비밀 파일이 너무 큼"),
    ("ftp://hub", True, None, "주소 방식"),
    ("http://hub/path", True, None, "주소에 경로"),
    ("http://user@hub", True, None, "주소에 사용자"),
])
def test_an_attached_platform_with_incomplete_link_settings_does_not_start(harness, setup_link, monkeypatch, tmp_path, caplog,
                                                                             have_url, have_secret, secret_file, why):
    """접점 값을 하나라도 주었으면 허브에 물린 플랫폼이다. 모자라거나 틀리면 혼자 뜨는 방식으로 풀리지 않고
    기동을 거부한다. 알림에는 값을 싣지 않고, 비밀은 실패해도 환경에서 지운다."""
    from live_recorder.core.config import ConfigError

    hub, raw = setup_link()
    if have_url is False:
        monkeypatch.delenv(state_link.URL_ENV)
    elif isinstance(have_url, str):
        monkeypatch.setenv(state_link.URL_ENV, have_url)
    if not have_secret:
        monkeypatch.delenv(state_link.SECRET_ENV)
    if secret_file:
        path = tmp_path / "link-secret"
        if secret_file != "missing":
            path.write_text({"same": raw, "short": "k" * 31, "huge": "k" * 5000}[secret_file])
        monkeypatch.setenv(state_link.SECRET_FILE_ENV, str(path))
    exchanges = []
    monkeypatch.setattr(state_link.StateTransport, "exchange", lambda *args: exchanges.append(args))
    with pytest.raises(ConfigError) as e:
        web.create_app(harness.cfg)
    text = str(e.value) + caplog.text
    assert state_link.URL_ENV in str(e.value) and state_link.SECRET_ENV in str(e.value), why
    assert raw not in text and "user@hub" not in text and str(tmp_path) not in text
    assert any(getattr(r, "event", "") == "link_config_invalid" for r in caplog.records)
    assert not exchanges and not hub.reports
    assert state_link.SECRET_ENV not in os.environ and state_link.SECRET_FILE_ENV not in os.environ
    with pytest.raises(ConfigError):           # 웹 없는 serve도 같다(엔진을 시작하기 전에 거부한다)
        monkeypatch.setenv(state_link.SECRET_FILE_ENV, str(tmp_path / "missing-again"))
        refused = Engine(harness.cfg, harness.timings)
        asyncio.run(refused.serve())
    assert refused.store is None               # 저장소를 열지도 잠금을 쥐지도 않았다


@pytest.mark.parametrize("attached_scope, have_env", [(False, True), (True, False)])
def test_scope_and_link_settings_must_agree(harness, setup_link, monkeypatch, attached_scope, have_env):
    """잠금·관문이 보는 범위와 접점이 읽은 값이 어긋나면 뜨지 않는다(어느 한쪽만 "허브에 물림"이 되지 않게)."""
    from live_recorder.core.config import ConfigError

    setup_link()
    monkeypatch.setattr(scope, "_scope", scope.Scope("cime", attached=attached_scope))
    if not have_env:
        monkeypatch.delenv(state_link.URL_ENV)
        monkeypatch.delenv(state_link.SECRET_ENV)
    with pytest.raises(ConfigError) as e:
        web.create_app(harness.cfg)
    assert "범위" in str(e.value)


@pytest.mark.parametrize("role, have_url, have_secret", [("cime", False, False), (None, True, True), (None, False, True)])
def test_standalone_web_does_not_contact_hub(harness, setup_link, monkeypatch, role, have_url, have_secret):
    from fastapi.testclient import TestClient

    hub, _ = setup_link()
    monkeypatch.setattr(scope, "_scope", scope.Scope(role))
    if not have_url:
        monkeypatch.delenv(state_link.URL_ENV)
    if not have_secret:
        monkeypatch.delenv(state_link.SECRET_ENV)
    monkeypatch.setenv(state_link.INTERVAL_ENV, "0.1")   # 주기만 준 것은 물린 것이 아니다
    exchanges = []
    monkeypatch.setattr(state_link.StateTransport, "exchange", lambda *args: exchanges.append(args))
    with TestClient(web.create_app(harness.cfg)) as app:
        assert app.get("/status").status_code == 200
    assert not exchanges and not hub.reports
    assert state_link.SECRET_ENV not in os.environ


def test_web_reports_and_logs_only_safe_errors(harness, setup_link, caplog, monkeypatch):
    from fastapi.testclient import TestClient

    hub, raw = setup_link()
    hub.mode = "signature"
    monkeypatch.setenv("LIVE_RECORDER_SETUP_CODE", "off")
    assert state_link.SECRET_ENV not in childenv.child_env(source={state_link.SECRET_ENV: raw})
    with TestClient(web.create_app(harness.cfg)) as app:
        # 허브에 물린 플랫폼은 서명 없는 요청을 받지 않는다. 살아 있는지만 알려 준다
        assert app.get("/internal/health").status_code == 200 and app.get("/status").status_code == 403
        assert state_link.SECRET_ENV not in os.environ
        for _ in range(100):
            if any(getattr(r, "event", "") == "link_exchange_failed" for r in caplog.records):
                break
            time.sleep(0.02)
        assert any(getattr(r, "reason", "") == "signature" for r in caplog.records)
    assert hub.reports and raw not in caplog.text
    signature = hub.last_reply[1][link.HEADER_SIGNATURE]
    assert signature not in caplog.text
    for strict in (False, True):
        masker = logmask.Masker(strict)
        for label, value in ((state_link.SECRET_ENV, "가" * 32), (state_link.SECRET_FILE_ENV, "/가나다/접점"),
                             (link.HEADER_SIGNATURE, "v1=" + "f" * 64)):
            assert value not in masker.secrets_only(f"{label}: {value}")


def test_serve_reports(engine, harness, setup_link):
    hub, _ = setup_link()

    async def run():
        task = asyncio.create_task(engine.serve())
        try:
            await harness.until(lambda: bool(hub.reports), what="serve 상태 보고")
            assert hub.reports[0]["platform"] == "cime"
        finally:
            engine.request_stop()
            await task

    asyncio.run(run())


def test_backoff_is_capped_resets_on_success_and_logs_only_on_reason_change(engine, setup_link, monkeypatch, caplog):
    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    assert state_link.MAX_BACKOFF == 15.0

    waits = []
    outcomes = ["transport", "transport", "signature", "signature", "ok", "signature", "stop"]
    stop = asyncio.Event()

    async def fake_tick():
        outcome = outcomes.pop(0)
        if outcome == "ok":
            return
        if outcome == "stop":
            stop.set()
            return
        raise link.LinkError(outcome)

    async def fake_pause(_, delay):
        waits.append(delay)

    monkeypatch.setattr(client, "tick", fake_tick)
    monkeypatch.setattr(client, "_pause", fake_pause)
    client.config = state_link.LinkConfig(client.config.scheme, client.config.host, client.config.port,
                                          client.config.secret, 5.0)
    with caplog.at_level(logging.WARNING, logger="live_recorder.instance.state_link"):
        asyncio.run(client._run(stop))

    assert waits == [10.0, 15.0, 15.0, 15.0, 5.0, 10.0, 5.0]
    reasons = [r.reason for r in caplog.records if getattr(r, "event", "") == "link_exchange_failed"]
    assert reasons == ["transport", "signature", "signature"]


@pytest.mark.parametrize("width", [12, 600])
def test_large_display_lists_do_not_break_state(engine, setup_link, monkeypatch, width):
    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    busy = [f"{i:05d}-" + "가" * width for i in range(link.MAX_ITEMS + 1)]
    monkeypatch.setattr(engine, "locked_paths", lambda: busy)
    if width == 600:
        engine.ext_dot_dirs = lambda: [f".dir{i}" for i in range(65)]

    async def run():
        async with started(engine):
            return client.report()

    report = asyncio.run(run())
    assert report["busy_paths_truncated"] is True and 0 < len(report["busy_paths"]) <= link.MAX_ITEMS
    assert report["busy_paths"] == busy[:len(report["busy_paths"])]
    if width == 12:
        assert len(report["busy_paths"]) == link.MAX_ITEMS
    assert report["truncated_fields"] == ["busy_paths"]
    if width == 600:
        assert report["dot_dirs"] == [] and report["dot_dirs_complete"] is False
    else:
        assert report["dot_dirs"] and report["dot_dirs_complete"] is True
    client.transport.exchange(report)
    assert hub.reports == [report]


def test_features_follow_installed_handlers(engine, setup_link):
    setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    assert client.features == ("state",)
    endpoint = client.web_endpoint()
    assert client.features == ("state", "forward")
    endpoint.register("button_press", lambda platform, data: {})
    assert client.features == ("state", "forward", "button")
    with pytest.raises(link.LinkError, match="path"):
        endpoint.register("notice", lambda platform, data: {})


def test_startup_recovers_before_reporting_and_opening_the_gate(engine, setup_link):
    from live_recorder.instance.link_journal import LinkJournal

    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    with LinkJournal(engine.cfg.instance_dir, link.new_boot(time.time_ns())) as journal:
        journal.begin("test", "1", {}, {"step": 2})
    calls = []

    def recover(job):
        calls.append((job.intent, len(hub.reports)))
        return {"ok": True}

    client.recoveries["test"] = recover

    async def run():
        async with started(engine), state_link.reporting(client):
            assert calls == [({"step": 2}, 0)]
            assert client.journal.begin("test", "1", {}, {}).status == "done"
        assert client.journal is None

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["broken", "empty", "recover", "none"])
def test_journal_failure_keeps_reporting_but_blocks_changes(engine, setup_link, monkeypatch, caplog, failure):
    from live_recorder.core.link_http import Refused

    hub, _ = setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))
    endpoint = client.web_endpoint()
    seen = []
    endpoint.register("file_change", lambda p, data: seen.append(p) or dict(request_id="work", ok=True, reason=""))
    endpoint.register("button_press", lambda p, data: {})
    path = engine.cfg.instance_dir / "link.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    if failure in ("broken", "empty"):
        original = b"broken database" if failure == "broken" else b""
        path.write_bytes(original)
        ino = path.stat().st_ino
    if failure == "recover":
        def disk_full(*args):
            raise OSError("sensitive-message")

        monkeypatch.setattr(state_link.LinkJournal, "recover", disk_full)

    def request():
        ts, number = int(time.time()), uuid.uuid4().hex
        body = json.dumps(dict(request_id="work", op="delete", actor="user", path="cime/x")).encode()
        signature = link.sign(client.config.secret, direction=link.HUB_TO_PLATFORM, platform="cime", method="POST",
                              path=link.FILE_PATH, ts=ts, request_id=number, body=body)
        headers = {link.HEADER_TIME: str(ts), link.HEADER_REQUEST: number, link.HEADER_VERSION: "1",
                   link.HEADER_PLATFORM: "cime", link.HEADER_SIGNATURE: signature}
        return endpoint.handle(link.FILE_PATH, lambda name: [headers[name]], body)

    async def run():
        async with started(engine), state_link.reporting(client):
            await client.tick()
            assert hub.reports and "button" in hub.reports[-1]["features"]
            if failure == "none":
                assert "file_change" in hub.reports[-1]["features"]
                assert json.loads(request()[0])["ok"]
            else:
                assert client.journal is None
                assert "file_change" not in hub.reports[-1]["features"]
                with pytest.raises(Refused, match="unsupported"):
                    request()
                assert not seen

    asyncio.run(run())
    if failure in ("broken", "empty"):
        assert path.stat().st_ino == ino and path.read_bytes() == original
    errors = [r for r in caplog.records if getattr(r, "event", "") == "link_journal_unavailable"]
    assert len(errors) == int(failure != "none")
    for r in errors:
        assert r.levelno == logging.ERROR and not r.exc_info
        assert str(path) not in r.getMessage() and "sensitive-message" not in r.getMessage()


@pytest.mark.parametrize("broken", [False, True])
def test_file_change_web(harness, setup_link, broken):
    from fastapi.testclient import TestClient
    from live_recorder import files
    from live_recorder.core.pathguard import guard

    hub, _ = setup_link()
    own = harness.cfg.record_root / hub.platform
    own.mkdir(exist_ok=True)
    src = own / "a"
    src.write_bytes(b"source")
    st = src.stat()
    directory = harness.cfg.instance_dir
    directory.mkdir(parents=True, exist_ok=True)
    if broken:
        (directory / "link.sqlite3").write_bytes(b"broken")
    payload = link.FILE_CHANGE.build(request_id="work", op="reserve", actor="reencode", path="cime/a",
                                     dest="cime/b", reservation_id="one",
                                     expected=dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns))
    body = json.dumps(payload).encode()

    def request():
        ts, number = int(time.time()), uuid.uuid4().hex
        signature = link.sign(hub.secret, direction=link.HUB_TO_PLATFORM, platform=hub.platform, method="POST",
                              path=link.FILE_PATH, ts=ts, request_id=number, body=body)
        headers = {link.HEADER_TIME: str(ts), link.HEADER_REQUEST: number, link.HEADER_VERSION: "1",
                   link.HEADER_PLATFORM: hub.platform, link.HEADER_SIGNATURE: signature,
                   "Content-Type": "application/json"}
        return app.post(link.FILE_PATH, headers=headers, content=body)

    api = web.create_app(harness.cfg)
    with TestClient(api) as app:
        for _ in range(100):
            if hub.reports:
                break
            time.sleep(0.02)
        assert hub.reports and ("file_change" in hub.reports[0]["features"]) == (not broken)
        assert "archive" in hub.reports[0]["features"]
        video = own / "test.mp4"
        video.write_bytes(b"file")
        os.utime(video, (1, 1))
        query = json.dumps({"limit": 2}).encode()
        ts, number = int(time.time()), uuid.uuid4().hex
        signature = link.sign(hub.secret, direction=link.HUB_TO_PLATFORM, platform=hub.platform, method="POST",
                              path=link.ARCHIVE_PATH, ts=ts, request_id=number, body=query)
        headers = {link.HEADER_TIME: str(ts), link.HEADER_REQUEST: number, link.HEADER_VERSION: "1",
                   link.HEADER_PLATFORM: hub.platform, link.HEADER_SIGNATURE: signature, "Content-Type": "application/json"}
        reply = app.post(link.ARCHIVE_PATH, headers=headers, content=query)
        assert reply.status_code == 200
        assert [x["path"] for x in reply.json()["items"]] == [f"{hub.platform}/test.mp4"]
        if broken:
            assert request().status_code == 501
            assert app.get("/internal/health").status_code == 200
            assert (directory / "link.sqlite3").read_bytes() == b"broken"
        else:
            assert request().json()["ok"] and request().json()["ok"]
            assert src in guard.paths()
            inbox = own / ".reencode-inbox"
            assert inbox.is_dir() and ".reencode-inbox" in hub.reports[0]["dot_dirs"]
            (inbox / "result").touch()
            fm = api.state.files
            key = next(r.key for r in fm.roots() if r.path == str(own))
            for change in (lambda: fm.delete(key, [".reencode-inbox/result"], "permanent", False),
                           lambda: fm.rename(key, ".reencode-inbox/result", "other"),
                           lambda: fm.mkdir(key, ".reencode-inbox", "folder"),
                           lambda: fm.move(key, ["a"], key, ".reencode-inbox"),
                           lambda: fm.delete(key, [".reencode-inbox"], "permanent", False)):
                with pytest.raises(files.FileError) as refused:
                    change()
                assert refused.value.status == 423
            assert sorted(p.name for p in inbox.iterdir()) == ["result"] and src.exists()
    assert not guard.paths()
