"""P3-1 묶음 2: 허브가 상태 보고를 받는 쪽.

수신기 단위 시험, 실제 소켓의 허브 서버와 플랫폼 접점(StateClient)의 왕복, 허브 역할의 명령줄 기동을 본다.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from live_recorder.core import link, roles, secretstore
from live_recorder.core.locks import InstanceLock
from live_recorder.hub import app as hub_app
from live_recorder.hub import peers as peer_config
from live_recorder.hub import statelink
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import CONSENT_AGREED, CONSENT_INHERITED, ConsentRequired, HubStore
from live_recorder.instance import scope, state_link
from live_recorder.platforms import registry
from live_recorder.recording.engine import Engine

ROOT = Path(__file__).resolve().parents[2]
PATH = statelink.STATE_PATH
NOW = 1_800_000_000
BASE_NS = time.time_ns()
G1 = link.new_boot(BASE_NS)
G2 = link.new_boot(BASE_NS + 1_000_000)
G3 = link.new_boot(BASE_NS + 2_000_000)


def peer(platform, raw=None):
    return Peer(platform, "http", platform, 8080, link.Secret.from_text(raw or secrets.token_urlsafe(36)))


def make_report(platform="chzzk", **over):
    values = dict(link_version=link.LINK_VERSION, features=["state"], platform=platform, generation=G1, seq=1,
                  applied_selection=0, selected=False, recording=0, live=0, unfinished=0, extensions=[],
                  enabled_extensions=[], roots=[], dot_dirs=[], opt_in=False)
    values.update(over)
    return values


def signed(who, report, *, now=NOW, version=None, request_id=None, body=None):
    """(머리글 dict, 본문)을 만든다. report는 dict이거나 이미 만든 바이트다."""
    wire = body if body is not None else json.dumps(report, ensure_ascii=False).encode("utf-8")
    version = link.LINK_VERSION if version is None else version
    request_id = request_id or uuid.uuid4().hex
    signature = link.sign(who.secret, direction=link.PLATFORM_TO_HUB, platform=who.platform, method="POST", path=PATH,
                          ts=now, request_id=request_id, body=wire, version=version)
    return {link.HEADER_VERSION: str(version), link.HEADER_PLATFORM: who.platform, link.HEADER_TIME: str(now),
            link.HEADER_REQUEST: request_id, link.HEADER_SIGNATURE: signature}, wire


def values_of(headers, extra=()):
    pairs = [(k.lower(), v) for k, v in headers.items()] + [(k.lower(), v) for k, v in extra]
    return lambda name: [v for k, v in pairs if k == name.lower()]


class Bench:
    """수신기 하나와 시계."""

    def __init__(self, tmp_path, *platforms):
        self.peers = {p: peer(p) for p in platforms or ("chzzk", "cime")}
        self.store = HubStore(tmp_path / "hub" / "hub.sqlite3")
        self.now = NOW
        self.mono = 100.0
        self.receiver = statelink.StateReceiver(self.peers, self.store, clock=lambda: self.now, monotonic=lambda: self.mono)

    def send(self, platform="chzzk", *, who=None, extra=(), drop=None, **over):
        headers, body = signed(who or self.peers[platform], make_report(platform, **over), now=self.now)
        if drop:
            del headers[drop]
        return self.raw(headers, body, extra)

    def raw(self, headers, body, extra=()):
        wire, out = self.receiver.handle(values_of(headers, extra), body)
        return json.loads(wire), out, wire

    def refused(self, *args, **kwargs):
        with pytest.raises(statelink.Refused) as caught:
            (self.raw if args else self.send)(*args, **kwargs)
        return caught.value.status, caught.value.reason


@pytest.fixture
def bench(tmp_path):
    b = Bench(tmp_path)
    yield b
    b.store.close()


# ---- 수신기 ----

def test_a_signed_report_gets_a_signed_reply_carrying_the_hubs_choice(bench):
    headers, body = signed(bench.peers["chzzk"], make_report())
    reply, out, wire = bench.raw(headers, body)
    assert (reply["selection"], reply["selected"]) == (0, False)            # 새 설치: 아무것도 고르지 않았다
    assert reply["features"] == ["state", "forward"] and reply["others_recording"] == "no" and reply["disk_ok"] is True
    assert out[link.HEADER_REQUEST] == headers[link.HEADER_REQUEST] and out[link.HEADER_PLATFORM] == "chzzk"
    # 플랫폼 쪽 검사 그대로: 허브→플랫폼 방향, 같은 요청 번호, 답 본문 바이트
    link.verify(bench.peers["chzzk"].secret, out[link.HEADER_SIGNATURE], direction=link.HUB_TO_PLATFORM, platform="chzzk",
                method="POST", path=PATH, ts=int(out[link.HEADER_TIME]), request_id=out[link.HEADER_REQUEST], body=wire,
                version=int(out[link.HEADER_VERSION]), now=NOW, guard=link.OnceGuard(), reply=True)
    assert link.STATE_REPLY.read(reply) == reply

    bench.store.choose("chzzk", True)
    reply, _, _ = bench.send(seq=2)
    assert (reply["selection"], reply["selected"]) == (1, True)
    shot = bench.receiver.snapshot("chzzk")
    assert (shot.generation, shot.seq, shot.version_ok, shot.features) == (G1, 2, True, ("state",))
    assert bench.receiver.snapshot("cime") is None


def test_headers_must_each_appear_exactly_once(bench):
    for name in (link.HEADER_VERSION, link.HEADER_PLATFORM, link.HEADER_TIME, link.HEADER_REQUEST, link.HEADER_SIGNATURE):
        assert bench.refused(drop=name) == (400, "headers"), name
        headers, body = signed(bench.peers["chzzk"], make_report())
        assert bench.refused(headers, body, [(name, headers[name])]) == (400, "headers"), name   # 같은 값이라도 둘이면 거부
    headers, body = signed(bench.peers["chzzk"], make_report())
    for name in (link.HEADER_VERSION, link.HEADER_TIME):
        assert bench.refused({**headers, name: "x"}, body) == (400, "headers")
    assert bench.receiver.snapshot("chzzk") is None


def test_unknown_platforms_and_wrong_signatures_get_the_same_answer_and_change_nothing(bench):
    stranger = peer("youtube")
    assert bench.refused(who=stranger, platform="youtube") == (401, "platform")
    # 다른 플랫폼의 비밀로는 그 플랫폼을 사칭할 수 없다
    headers, body = signed(peer("chzzk", None), make_report())
    assert bench.refused(headers, body) == (401, "signature")
    cime_as_chzzk = Peer("chzzk", "http", "x", 1, bench.peers["cime"].secret)
    assert bench.refused(who=cime_as_chzzk, applied_selection=5, applied_selected=True) == (401, "signature")
    # 본문·방향·경로가 서명에 묶인다
    headers, body = signed(bench.peers["chzzk"], make_report(applied_selection=5, applied_selected=True))
    assert bench.refused(headers, body.replace(b'"applied_selection": 5', b'"applied_selection": 6')) == (401, "signature")
    wrong_way = link.sign(bench.peers["chzzk"].secret, direction=link.HUB_TO_PLATFORM, platform="chzzk", method="POST",
                          path=PATH, ts=NOW, request_id=headers[link.HEADER_REQUEST], body=body)
    assert bench.refused({**headers, link.HEADER_SIGNATURE: wrong_way}, body) == (401, "signature")
    assert bench.store.selection("chzzk").number == 0 and bench.receiver.snapshot("chzzk") is None


def test_the_body_is_not_parsed_before_the_signature_passes(bench):
    headers, _ = signed(bench.peers["chzzk"], make_report())
    assert bench.refused(headers, b"{not json") == (401, "signature")       # 형식 오류(400)가 아니라 서명 거부다
    for bad in (b"{not json", b"[]", b'{"link_version": 1}', b"\xff\xfe",
                json.dumps(make_report()).encode()[:-1] + b', "selected": true}'):       # 같은 이름 둘
        headers, body = signed(bench.peers["chzzk"], None, body=bad)
        assert bench.refused(headers, body) == (400, "format"), bad
    headers, body = signed(bench.peers["chzzk"], None, body=b" " * (statelink.MAX_BODY + 1))
    assert bench.refused(headers, body) == (413, "too_long")
    assert bench.receiver.snapshot("chzzk") is None


def test_replays_and_stale_clocks_are_refused(bench):
    headers, body = signed(bench.peers["chzzk"], make_report())
    bench.raw(headers, body)
    assert bench.refused(headers, body) == (401, "reused")
    for off in (link.SKEW_SECONDS + 1, -link.SKEW_SECONDS - 1):
        headers, body = signed(bench.peers["chzzk"], make_report(seq=2), now=NOW + off)
        assert bench.refused(headers, body) == (401, "time")
    assert bench.receiver.snapshot("chzzk").seq == 1


def test_one_platform_filling_its_replay_memory_does_not_block_another(bench, monkeypatch):
    real = link.OnceGuard
    monkeypatch.setattr(link, "OnceGuard", lambda: real(capacity=2))
    bench.receiver = statelink.StateReceiver(bench.peers, bench.store, clock=lambda: bench.now)
    bench.send("chzzk", seq=1)
    bench.send("chzzk", seq=2)
    assert bench.refused(platform="chzzk", seq=3) == (401, "reused")                # 자리가 차면 받지 않는 쪽으로 실패한다
    reply, _, _ = bench.send("cime", seq=1)
    assert reply["selection"] == 0


def test_the_report_must_speak_for_the_platform_and_version_that_signed_it(bench):
    # 치지직의 비밀로 서명했지만 본문은 씨미의 보고다
    headers, body = signed(bench.peers["chzzk"], make_report("cime", applied_selection=3, applied_selected=True))
    assert bench.refused(headers, body) == (400, "mismatch")
    headers, body = signed(bench.peers["chzzk"], make_report(link_version=link.LINK_VERSION + 1))
    assert bench.refused(headers, body) == (400, "mismatch")
    assert bench.store.selection("cime").number == 0 and bench.receiver.snapshot("cime") is None
    assert bench.refused(applied_selection=2**63, applied_selected=True) == (400, "range")
    assert bench.receiver.snapshot("chzzk") is None                         # 거부한 보고는 스냅샷에도 남지 않는다


def test_a_peer_on_another_link_version_is_answered_but_cannot_move_the_selection(bench):
    other = link.LINK_VERSION + 1
    report = make_report(link_version=other, applied_selection=7, applied_selected=True)
    headers, body = signed(bench.peers["chzzk"], report, version=other)
    reply, out, _ = bench.raw(headers, body)
    assert (reply["selection"], reply["selected"], reply["link_version"]) == (0, False, link.LINK_VERSION)
    assert out[link.HEADER_VERSION] == str(link.LINK_VERSION)
    assert bench.store.selection("chzzk").number == 0                       # 잇지 않았다
    shot = bench.receiver.snapshot("chzzk")
    assert shot is not None and not shot.version_ok and shot.features == ()
    with pytest.raises(link.LinkError) as exc:
        bench.receiver.send("chzzk", link.BUTTON_PATH, {})
    assert exc.value.reason == "link_version" and exc.value.unsent
    # 기능에 state가 없는 상대도 같다
    reply, _, _ = bench.send(features=["handoff"], seq=2, applied_selection=7, applied_selected=True)
    assert reply["selection"] == 0 and bench.store.selection("chzzk").number == 0


def test_the_hub_continues_an_applied_selection_only_from_the_stored_value(bench):
    # 적용 번호만 있고 저장해 둔 선택을 알리지 않으면 잇지 않는다("지금 일하는 중"은 도구가 잠깐 없어도 거짓이 된다)
    reply, _, _ = bench.send(applied_selection=4, selected=True)
    assert reply["selection"] == 0 and bench.store.selection("chzzk").number == 0
    reply, _, _ = bench.send(seq=2, applied_selection=4, selected=False, applied_selected=True)
    assert (reply["selection"], reply["selected"]) == (4, True)
    assert bench.store.selection("chzzk").origin == "inherited"
    # 동의가 필요한 플랫폼의 이어받은 켜짐은 동의로 적히고, 꺼짐은 동의 없이 이어진다
    bench.send("cime", opt_in=True, applied_selection=1, applied_selected=True)
    assert bench.store.selection("cime").consent == CONSENT_INHERITED and bench.store.opt_in("cime") is True


def test_snapshots_keep_the_newest_report_and_go_stale(bench):
    assert not bench.receiver.responding("chzzk")
    bench.send(seq=5, recording=2)
    bench.send(seq=4, recording=9)                                          # 같은 세대의 늦게 온 보고
    assert bench.receiver.snapshot("chzzk").report["recording"] == 2
    bench.send(generation=G2, seq=1, recording=1)                           # 다시 뜬 인스턴스
    bench.send(generation=G1, seq=6, recording=9)                           # 앞 세대의 늦게 온 보고
    shot = bench.receiver.snapshot("chzzk")
    assert (shot.generation, shot.report["recording"]) == (G2, 1)
    assert bench.receiver.responding("chzzk")
    bench.mono += statelink.STALE_AFTER
    assert bench.receiver.responding("chzzk")
    bench.mono += 0.1
    assert not bench.receiver.responding("chzzk")


def test_late_older_generation_never_freezes_a_live_one(bench, caplog):
    # 스냅샷이 없을 때 새 세대가 먼저 닿고 옛 세대가 뒤에 닿아도 살아 있는 세대의 다음 보고를 받는다
    bench.send(generation=G2, seq=1, recording=2)
    bench.send(generation=G1, seq=5, recording=9)
    assert (bench.receiver.snapshot("chzzk").generation, bench.receiver.snapshot("chzzk").seq) == (G2, 1)
    bench.send(generation=G2, seq=2, recording=3)
    shot = bench.receiver.snapshot("chzzk")
    assert (shot.generation, shot.seq, shot.report["recording"]) == (G2, 2, 3)

    # 두 번 다시 뜬 뒤 첫 세대의 늦은 보고가 닿아도 현재 세대(G3)의 다음 보고를 받는다
    with caplog.at_level(logging.INFO, logger="live_recorder.hub.statelink"):
        bench.send("cime", generation=G1, seq=1, recording=1)
        bench.send("cime", generation=G2, seq=1, recording=2)
        bench.send("cime", generation=G3, seq=1, recording=3)
        bench.send("cime", generation=G1, seq=2, recording=9)
        assert (bench.receiver.snapshot("cime").generation, bench.receiver.snapshot("cime").seq) == (G3, 1)
        bench.send("cime", generation=G3, seq=2, recording=4)
    shot = bench.receiver.snapshot("cime")
    assert (shot.generation, shot.seq, shot.report["recording"]) == (G3, 2, 4)
    restarted = [r for r in caplog.records if getattr(r, "event", "") == "hub_platform_restarted" and r.platform == "cime"]
    assert len(restarted) == 2

    # 선택 답은 버린 보고에도 그대로 돌아온다
    bench.store.choose("chzzk", True)
    reply, _, _ = bench.send(generation=G1, seq=6, recording=9)
    assert (reply["selection"], reply["selected"]) == (1, True)
    assert bench.receiver.snapshot("chzzk").generation == G2


def test_older_generation_is_accepted_after_the_current_one_goes_stale(bench):
    same_ns = link.new_boot(BASE_NS + 1_000_000)
    bench.send(generation=G2, seq=1, recording=2)
    bench.mono += statelink.STALE_AFTER
    bench.send(generation=G1, seq=1, recording=5)                           # 응답 중 끝 시각까지는 버린다
    bench.send(generation=same_ns, seq=1, recording=6)                      # 같은 나노초 다른 난수도 응답 중에는 버린다
    assert bench.receiver.snapshot("chzzk").generation == G2
    bench.mono += 0.1
    assert not bench.receiver.responding("chzzk")
    bench.send(generation=G1, seq=1, recording=5)                           # 응답이 끊겼으면 더 옛 세대도 받아들인다
    assert (bench.receiver.snapshot("chzzk").generation, bench.receiver.snapshot("chzzk").report["recording"]) == (G1, 5)
    assert bench.receiver.responding("chzzk")


@pytest.mark.parametrize("bad_gen", ["g1", "", "0" * 32, "123.0123456789abcdef", f"{NOW * 10**9}.nothex"])
def test_malformed_generation_is_refused_without_reply(bench, bad_gen):
    assert bench.refused(generation=bad_gen) == (400, "format")
    assert bench.receiver.snapshot("chzzk") is None
    assert bench.store.selection("chzzk").number == 0


# ---- 실제 소켓: 허브 서버와 플랫폼 접점 ----

class Server:
    """실제 소켓의 허브. 같은 포트로 다시 띄울 수 있다(DB 유지·삭제 뒤 재기동)."""

    def __init__(self, tmp_path):
        import uvicorn

        self.uvicorn = uvicorn
        self.db = tmp_path / "hubdata" / "hub.sqlite3"
        self.peers: dict[str, Peer] = {}
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = None

    def start(self):
        self.store = HubStore(self.db)
        self.receiver = statelink.StateReceiver(self.peers, self.store)
        self.server = self.uvicorn.Server(self.uvicorn.Config(hub_app.HubApp(self.receiver), log_config=None, access_log=False))
        # 잡은 소켓을 닫지 않고 넘긴다. 다시 띄울 때는 복제한 소켓을 준다
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock.dup()]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self.server.started

    def stop(self, *, wipe=False):
        if self.thread is not None:
            self.server.should_exit = True
            self.thread.join(20)
            assert not self.thread.is_alive()
            self.store.close()
            self.thread = None
        if wipe:
            self.db.unlink()

    def request(self, method, path, body=None, headers=None):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request(method, path, body, headers or {})
            with conn.getresponse() as response:
                return response.status, dict(response.headers), response.read()


@pytest.fixture
def hub(tmp_path):
    server = Server(tmp_path)
    yield server
    server.stop()
    server.sock.close()


@pytest.fixture
def attach(monkeypatch, hub):
    """허브에 물린 플랫폼의 환경을 만들고 허브의 목록에 그 플랫폼을 넣는다."""

    def setup(platform):
        raw = secrets.token_urlsafe(36)
        hub.peers[platform] = peer(platform, raw)
        monkeypatch.setattr(scope, "_scope", scope.Scope(platform, attached=True))
        monkeypatch.setenv(state_link.URL_ENV, hub.url)
        monkeypatch.setenv(state_link.SECRET_ENV, raw)
        monkeypatch.delenv(state_link.SECRET_FILE_ENV, raising=False)
        monkeypatch.setenv(state_link.INTERVAL_ENV, "0.1")
        return raw

    return setup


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


def pick(hub, platform):
    chosen = hub.store.selection(platform)
    return chosen.number, chosen.selected


def connect(engine, platform):
    client = state_link.StateClient.from_env(engine, registry.get(platform))
    assert client is not None
    return client


def test_a_new_install_records_nothing_until_chosen_and_choices_arrive_in_order(engine, hub, attach):
    attach("chzzk")
    hub.start()
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine):
            await client.tick()
            # 치지직은 끌 수 있는 기본 플랫폼이지만, 허브가 고르기 전에는 녹화하지 않는다(새 설치는 선택 없음)
            assert client.applied_selection == 0 and not client.allows_recording()
            assert hub.store.selection("chzzk").number == 0
            shot = hub.receiver.snapshot("chzzk")
            assert shot.report["opt_in"] is False and "applied_selected" not in shot.report
            assert client.status.features == ("state",) and client.status.others_recording == "no"

            hub.store.choose("chzzk", True)
            await client.tick()
            assert (client.applied_selection, client.allows_recording()) == (1, True)
            hub.store.choose("chzzk", False)
            await client.tick()
            assert (client.applied_selection, client.allows_recording(), engine.platform_on("chzzk")) == (2, False, False)
            hub.store.choose("chzzk", True)
            await client.tick()
            await client.tick()
            assert (client.applied_selection, client.allows_recording(), engine.platform_on("chzzk")) == (3, True, True)
            report = hub.receiver.snapshot("chzzk").report
            assert (report["applied_selection"], report["applied_selected"], report["selected"]) == (3, True, True)

    asyncio.run(run())


def test_selection_survives_a_hub_restart_and_is_continued_after_the_hub_database_is_lost(engine, hub, attach):
    attach("chzzk")
    hub.start()
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine):
            await client.tick()
            hub.store.choose("chzzk", False)
            hub.store.choose("chzzk", True)
            await client.tick()
            assert client.applied_selection == 2 and client.allows_recording()

            hub.stop()                                                      # 허브가 없어도 하던 대로 한다
            with pytest.raises(link.LinkError) as caught:
                await client.tick()
            assert caught.value.reason == "transport" and client.allows_recording()
            hub.start()                                                     # 같은 DB로 다시 뜬 허브
            await client.tick()
            assert pick(hub, "chzzk") == (2, True) and client.applied_selection == 2

            hub.stop(wipe=True)                                             # 허브 DB를 잃었다
            hub.start()
            assert hub.store.selection("chzzk").number == 0
            await client.tick()
            kept = hub.store.selection("chzzk")
            assert (kept.number, kept.selected, kept.origin) == (2, True, "inherited")
            assert client.applied_selection == 2 and client.allows_recording()
            hub.store.choose("chzzk", False)                                # 이어받은 뒤의 고르기는 그 번호 다음이다
            await client.tick()
            assert (client.applied_selection, client.allows_recording()) == (3, False)

    asyncio.run(run())


def test_an_opt_in_platform_turns_on_only_with_consent_and_migrated_on_state_is_continued(engine, harness, hub, attach):
    attach("cime")
    hub.start()
    assert registry.get("cime").opt_in
    # 옮겨 온 자료: 변환 도구가 적어 둔 선택(번호 1, 켜짐)과 옛 체계의 "켠 플랫폼" 기록
    secretstore.write_json(engine.cfg.instance_dir / "link.json", {"selection": 1, "selected": True})
    harness.store.set_platform_enabled("cime", True)
    client = connect(engine, "cime")
    assert (client.applied_selection, client.selected) == (1, True)

    async def run():
        async with started(engine):
            await client.tick()
            kept = hub.store.selection("cime")
            assert (kept.number, kept.selected, kept.consent, kept.origin) == (1, True, CONSENT_INHERITED, "inherited")
            assert client.allows_recording() and engine.platform_on("cime")   # 화면에서 다시 동의하지 않아도 이어진다
            hub.store.choose("cime", False)
            await client.tick()
            assert not engine.platform_on("cime") and client.applied_selection == 2

    asyncio.run(run())


def test_an_opt_in_platform_without_a_consent_record_is_never_told_to_turn_on(engine, hub, attach):
    attach("cime")
    hub.start()
    client = connect(engine, "cime")

    async def run():
        async with started(engine):
            await client.tick()
            assert hub.store.opt_in("cime") is True
            with pytest.raises(ConsentRequired):
                hub.store.choose("cime", True)
            await client.tick()
            assert client.applied_selection == 0 and not engine.platform_on("cime") and not client.allows_recording()
            hub.store.choose("cime", True, agree=True)
            await client.tick()
            assert client.applied_selection == 1 and engine.platform_on("cime")
            assert hub.store.selection("cime").consent == CONSENT_AGREED

    asyncio.run(run())


def test_a_disable_held_back_by_an_open_session_shows_in_the_hubs_snapshot(engine, hub, attach):
    attach("cime")
    hub.start()
    client = connect(engine, "cime")

    async def run():
        async with started(engine):
            await client.tick()
            hub.store.choose("cime", True, agree=True)
            await client.tick()
            ch = await engine.add_channel(channel_id="1007346", name="시험 채널", platform="cime", auto_record=False)
            part = str(Path(ch.output_dir) / "받는 중.mp4.part")
            session = engine.store.create_session(platform="cime", channel_id=ch.channel_id, part_path=part)
            hub.store.choose("cime", False)
            await client.tick()
            await client.tick()
            report = hub.receiver.snapshot("cime").report
            assert (report["applied_selection"], report["selected"]) == (1, True)   # 허브는 2(꺼짐)를 바라고 플랫폼은 아직 1이다
            assert pick(hub, "cime") == (2, False) and engine.platform_on("cime")
            engine.store.update_session(session, ended_at="2026-12-25T00:00:00+00:00", finalize_status="pending")
            await client.tick()
            await client.tick()
            report = hub.receiver.snapshot("cime").report
            assert (report["applied_selection"], report["selected"], report["unfinished"]) == (2, False, 1)

    asyncio.run(run())


def test_a_platform_with_the_wrong_secret_is_turned_away_and_logs_carry_no_values(engine, hub, attach, caplog):
    raw = attach("chzzk")
    hub.peers["chzzk"] = peer("chzzk")                                      # 허브는 다른 비밀을 알고 있다
    hub.start()
    client = connect(engine, "chzzk")

    async def run():
        async with started(engine):
            with caplog.at_level(logging.WARNING, logger="live_recorder.hub.app"):
                with pytest.raises(link.LinkError) as caught:
                    await client.tick()
            assert caught.value.reason == "http_reply"

    asyncio.run(run())
    assert hub.receiver.snapshot("chzzk") is None and hub.store.opt_in("chzzk") is None
    refused = [r for r in caplog.records if getattr(r, "event", "") == "hub_state_refused"]
    assert [r.reason for r in refused] == ["signature"]
    assert raw not in caplog.text


def test_refusals_are_logged_once_a_minute_per_reason_so_bad_requests_cannot_fill_the_log(bench, caplog):
    clock = [1000.0]
    app = hub_app.HubApp(bench.receiver, monotonic=lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger="live_recorder.hub.app"):
        for _ in range(50):
            app._log_refusal("signature")
        app._log_refusal("headers")                                         # 다른 까닭은 따로 한 줄
        clock[0] += hub_app.REFUSAL_LOG_INTERVAL - 0.1
        app._log_refusal("signature")
        clock[0] += 0.1
        app._log_refusal("signature")                                       # 1분이 지나면 다시 적고, 건너뛴 수를 알린다
    lines = [(r.reason, r.args[1]) for r in caplog.records if getattr(r, "event", "") == "hub_state_refused"]
    assert lines == [("signature", 0), ("headers", 0), ("signature", 50)]


def test_the_hub_server_answers_only_its_two_paths(hub):
    hub.peers["chzzk"] = peer("chzzk")
    hub.start()
    status, headers, body = hub.request("GET", "/status/hub")
    assert status == 200 and json.loads(body) == {"ok": True, "role": "hub"}
    assert headers["cache-control"] == "no-store" and headers["x-content-type-options"] == "nosniff"
    status, _, body = hub.request("HEAD", "/status/hub")
    assert (status, body) == (200, b"")
    for method, path in (("GET", "/"), ("GET", PATH), ("PUT", PATH), ("POST", "/status/hub"), ("GET", "/api/status"),
                         ("POST", PATH + "/"), ("GET", "/internal/health")):
        assert hub.request(method, path)[0] == 404, (method, path)

    headers, body = signed(hub.peers["chzzk"], make_report(), now=int(time.time()))
    json_type = {"Content-Type": "application/json"}
    assert hub.request("POST", PATH, body, headers)[0] == 400               # Content-Type이 없다
    assert hub.request("POST", PATH, body, {**headers, "Content-Type": "text/plain"})[0] == 400
    assert hub.receiver.snapshot("chzzk") is None
    status, out, reply = hub.request("POST", PATH, body, {**headers, **json_type})
    assert status == 200 and out["content-type"] == "application/json" and json.loads(reply)["selection"] == 0
    assert hub.request("POST", PATH, body, {**headers, **json_type})[0] == 401      # 같은 요청을 다시 보냄
    assert hub.request("POST", PATH, body, {**json_type})[0] == 400                 # 서명 머리글이 없다


def test_the_hub_server_stops_reading_an_oversized_body(hub):
    hub.peers["chzzk"] = peer("chzzk")
    hub.start()
    headers, body = signed(hub.peers["chzzk"], None, body=b" " * (statelink.MAX_BODY + 1), now=int(time.time()))
    assert hub.request("POST", PATH, body, {**headers, "Content-Type": "application/json"})[0] == 413
    # 길이를 밝히지 않고 조각으로 보내도 한도에서 끊는다
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=5)) as conn:
        chunks = (b" " * 65536 for _ in range(statelink.MAX_BODY // 65536 + 2))
        conn.request("POST", PATH, chunks, {**headers, "Content-Type": "application/json"}, encode_chunked=True)
        with conn.getresponse() as response:
            assert response.status == 413
    assert hub.receiver.snapshot("chzzk") is None


def test_state_endpoint_checks_headers_before_reading_the_body(bench, caplog):
    app = hub_app.HubApp(bench.receiver)
    valid_headers, _ = signed(bench.peers["chzzk"], make_report(), now=bench.now)
    unknown_headers, _ = signed(peer("youtube"), make_report("youtube"), now=bench.now)

    def call(headers):
        sent = []
        called = False

        async def receive():
            nonlocal called
            called = True
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(msg):
            sent.append(msg)

        scope = {"type": "http", "method": "POST", "path": PATH,
                 "headers": [(b"content-type", b"application/json")] + [(k.lower().encode("latin-1"), v.encode("latin-1"))
                                                                       for k, v in headers]}
        asyncio.run(app(scope, receive, send))
        return sent[0]["status"], called

    with caplog.at_level(logging.WARNING, logger="live_recorder.hub.app"):
        # 머리글 누락
        for drop in (link.HEADER_VERSION, link.HEADER_PLATFORM, link.HEADER_TIME, link.HEADER_REQUEST, link.HEADER_SIGNATURE):
            h = [(k, v) for k, v in valid_headers.items() if k != drop]
            assert call(h) == (400, False), drop
        # 머리글 중복
        dup = list(valid_headers.items()) + [(link.HEADER_SIGNATURE, valid_headers[link.HEADER_SIGNATURE])]
        assert call(dup) == (400, False)
        # 숫자가 아닌 판·시각
        bad_ver = [(k, "x" if k == link.HEADER_VERSION else v) for k, v in valid_headers.items()]
        assert call(bad_ver) == (400, False)
        # 모르는 플랫폼
        assert call(list(unknown_headers.items())) == (401, False)
    reasons = [r.reason for r in caplog.records if getattr(r, "event", "") == "hub_state_refused"]
    assert reasons == ["headers", "platform"]


def test_state_endpoint_times_out_a_slow_body_and_closes_the_connection(hub, monkeypatch, caplog):
    assert hub_app.BODY_TIMEOUT == 10.0
    monkeypatch.setattr(hub_app, "BODY_TIMEOUT", 0.2)
    hub.peers["chzzk"] = peer("chzzk")
    hub.start()
    headers, body = signed(hub.peers["chzzk"], make_report(), now=int(time.time()))
    with socket.create_connection(("127.0.0.1", hub.port), timeout=5) as sock:
        lines = [f"POST {PATH} HTTP/1.1", f"Host: 127.0.0.1:{hub.port}",
                 "Content-Type: application/json", f"Content-Length: {len(body)}"]
        lines.extend(f"{k}: {v}" for k, v in headers.items())
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        # 본문을 일부만 보내고 멈춘다
        sock.sendall(body[:2])
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks).decode("latin-1")
    head = raw.split("\r\n\r\n", 1)[0]
    assert head.startswith("HTTP/1.1 408 "), head
    assert "connection: close" in head.lower(), head
    assert [r.reason for r in caplog.records if getattr(r, "event", "") == "hub_state_refused"] == ["body_timeout"]
    assert hub.receiver.snapshot("chzzk") is None


def test_reading_a_body_stops_at_the_limit_instead_of_draining_the_sender():
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        assert calls <= 4, "한도를 넘긴 뒤에도 계속 읽는다"
        return {"type": "http.request", "body": b"x" * 40, "more_body": True}

    assert asyncio.run(hub_app._read_body({"headers": []}, receive, 100)) is None
    assert calls == 3                                                       # 40·80·120: 넘는 순간 그만 읽는다

    async def exact():
        return {"type": "http.request", "body": b"x" * 100, "more_body": False}

    assert asyncio.run(hub_app._read_body({"headers": [(b"content-length", b"100")]}, exact, 100)) == b"x" * 100
    for declared in (b"101", b"x", b"-1", b"99"):
        got = asyncio.run(hub_app._read_body({"headers": [(b"content-length", declared)]}, exact, 100))
        assert got is None, declared              # 음수도 잘못된 길이다


def test_the_hub_package_loads_without_the_recorder_or_any_platform_folder():
    """허브 꾸러미를 불러와도 녹화 엔진·플랫폼 쪽 웹 앱·확장·플랫폼 폴더가 따라오지 않는다(직접 import 검사는 test_split_layers).
    웹 패키지에서는 엔진을 모르는 모듈(인증·접근 규칙·껍데기)만 함께 쓴다."""
    code = ("import sys, live_recorder.hub.app, live_recorder.hub.store, live_recorder.hub.statelink\n"
            "import live_recorder.hub.webapp, live_recorder.hub.context, live_recorder.hub.keygate\n"
            "import live_recorder.logview, live_recorder.logmask\n"
            "live_recorder.logmask.Masker(False, hub=True).secrets_only(\"log line\")\n"
            "import live_recorder.web.auth, live_recorder.web.authstate, live_recorder.web.keyauth, live_recorder.web.access\n"
            "import live_recorder.web.shell, live_recorder.web.routes.apikeys, live_recorder.hub.filedesk, live_recorder.hub.postproc\n"
            "bad = sorted(m for m in sys.modules if m.startswith(('live_recorder.recording', 'live_recorder.web.app', "
            "'live_recorder.web.context', 'live_recorder.web.hubgate', 'live_recorder.web.routes.channels', "
            "'live_recorder.web.routes.files', 'live_recorder.core.store', "
            "'live_recorder.ext', 'live_recorder.downloads', 'live_recorder.notify', 'live_recorder.platforms.chzzk', "
            "'live_recorder.platforms.youtube', 'live_recorder.platforms.cime')))\n"
            "print(','.join(bad))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=child_env(), capture_output=True, text=True,
                          timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == ""


# ---- 허브 역할의 명령줄 ----

def child_env(**values):
    import os

    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "VODRECORDER_"))}
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))), **values)
    return env


def hub_command(tmp_path, *args):
    return [sys.executable, "-m", "live_recorder", "--data-dir", str(tmp_path / "data"), "--record-root",
            str(tmp_path / "rec"), *args]


def test_hub_role_refuses_serve_and_bad_peer_settings_before_touching_the_data_folder(tmp_path):
    raw = secrets.token_urlsafe(36)
    good = {peer_config.ENV_PLATFORMS: "chzzk=http://127.0.0.1:9", "LIVE_RECORDER_LINK_SECRET_CHZZK": raw}
    cases = [(("serve", "--role", "hub"), good, "web으로"),
             (("web", "--role", "hub", "--port", "1"), {}, peer_config.ENV_PLATFORMS),
             (("web", "--role", "hub", "--port", "1"), {**good, "LIVE_RECORDER_LINK_SECRET_CHZZK": "짧음"}, "비밀")]
    for args, env, word in cases:
        done = subprocess.run(hub_command(tmp_path, *args), cwd=ROOT, env=child_env(**env), capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        assert done.returncode == 2 and done.stderr.startswith("기동 실패: ") and word in done.stderr, done.stderr
        assert raw not in done.stderr and "짧음" not in done.stderr
        assert not (tmp_path / "data").exists() and not (tmp_path / "rec").exists()


def test_hub_role_web_with_bad_login_settings_fails_cleanly_before_making_an_account(tmp_path):
    """프록시 비밀·동시 연결 한도가 틀리면 오류 추적 없이 끝나고, 잠금을 풀며, 환경변수의 계정을 만들지 않는다."""
    raw = secrets.token_urlsafe(36)
    good = {roles.ENV_ROLE: "hub", peer_config.ENV_PLATFORMS: "chzzk=http://127.0.0.1:9", "LIVE_RECORDER_LINK_SECRET_CHZZK": raw,
            "LIVE_RECORDER_ADMIN_USER": "admin", "LIVE_RECORDER_ADMIN_PASSWORD": "correct horse battery staple"}
    data = tmp_path / "data"
    for bad, word in (({"LIVE_RECORDER_PROXY_SECRET": "짧은 값"}, "LIVE_RECORDER_PROXY_SECRET"),
                      ({"LIVE_RECORDER_MAX_CONNECTIONS": "3"}, "LIVE_RECORDER_MAX_CONNECTIONS"),
                      ({"LIVE_RECORDER_TRUSTED_PROXIES": "주소 아님"}, "")):
        done = subprocess.run(hub_command(tmp_path, "web", "--quiet", "--port", "1"), cwd=ROOT, env=child_env(**good, **bad),
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert done.returncode == 2 and done.stderr.startswith("기동 실패: ") and word in done.stderr, done.stderr
        assert "Traceback" not in done.stderr and "짧은 값" not in done.stderr and "correct horse" not in done.stderr
        assert not InstanceLock.held(data / "hub" / "instance.lock")
        assert not (data / "hub" / "secrets" / "account.json").exists()


def test_the_running_hub_process_never_loads_the_recorder(tmp_path):
    """명령줄로 띄운 허브가 떠서 요청에 답하고 끝날 때까지 녹화 엔진·다운로드·플랫폼 폴더가 올라오지 않는다."""
    dump = tmp_path / "modules.json"
    code = ("import atexit, json, sys\n"
            "atexit.register(lambda: open(sys.argv[1], 'w').write(json.dumps(sorted(sys.modules))))\n"
            "from live_recorder.cli import main\n"
            "sys.exit(main(sys.argv[2:]))\n")
    env = child_env(**{roles.ENV_ROLE: "hub", peer_config.ENV_PLATFORMS: "chzzk=http://127.0.0.1:9",
                       "LIVE_RECORDER_LINK_SECRET_CHZZK": secrets.token_urlsafe(36)})
    for attempt in range(4):       # 고른 포트를 자식보다 먼저 남이 잡으면(종료 코드 1) 새 포트로 다시 띄운다
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen([sys.executable, "-c", code, str(dump), "--data-dir", str(tmp_path / "data"), "--record-root",
                                 str(tmp_path / "rec"), "web", "--quiet", "--port", str(port)], cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        answers = {}
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and proc.poll() is None and not answers:
                try:
                    for path in ("/status/hub", "/", "/api/platforms"):
                        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                            conn.request("GET", path)
                            answers[path] = conn.getresponse().status
                except OSError:
                    answers.clear()
                    time.sleep(0.1)
            if proc.poll() is None:
                proc.terminate()
            _, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        if answers or proc.returncode != 1:
            break
    assert answers == {"/status/hub": 200, "/": 303, "/api/platforms": 200} and proc.returncode == 0, (answers, err)
    loaded = json.loads(dump.read_text())
    assert "live_recorder.hub.webapp" in loaded
    assert [m for m in loaded if m.startswith((
        "live_recorder.recording", "live_recorder.downloads", "live_recorder.ext", "live_recorder.notify",
        "live_recorder.web.app", "live_recorder.web.context", "live_recorder.platforms.chzzk",
        "live_recorder.platforms.youtube", "live_recorder.platforms.cime"))] == []


def test_hub_role_web_starts_takes_only_its_own_lock_and_answers_a_real_report(tmp_path):
    raw = secrets.token_urlsafe(36)
    data = tmp_path / "data"
    # 허브는 녹화 도구 없이 뜬다(없는 경로를 준다)
    env = child_env(**{roles.ENV_ROLE: "hub", peer_config.ENV_PLATFORMS: "chzzk=http://127.0.0.1:9",
                       "LIVE_RECORDER_LINK_SECRET_CHZZK": raw, "LIVE_RECORDER_FFMPEG": str(tmp_path / "없는-ffmpeg"),
                       "LIVE_RECORDER_FFPROBE": str(tmp_path / "없는-ffprobe")})
    own = data / "hub" / "instance.lock"
    port = 0

    def get(path):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
            conn.request("GET", path)
            with conn.getresponse() as response:
                assert response.headers.get("server") is None      # 서버 종류를 밝히지 않는다
                return response.status

    # 고른 포트를 자식이 잡기 전에 병렬 시험이 가져갈 수 있다. 서버가 포트를 못 잡고 끝나면(종료 코드 1)
    # 새 포트로 다시 띄운다. 그 밖의 종료는 그대로 실패다
    for attempt in range(4):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen(hub_command(tmp_path, "web", "--quiet", "--port", str(port)), cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 40
        up = False
        while time.monotonic() < deadline and proc.poll() is None and not up:
            try:
                up = get("/status/hub") == 200
            except OSError:
                time.sleep(0.1)
        if up or proc.poll() != 1 or attempt == 3:
            break
        proc.communicate(timeout=5)
    try:
        assert up, proc.communicate(timeout=5)[1] if proc.poll() is not None else "허브가 뜨지 않음"
        assert InstanceLock.held(own) and not (data / "instance.lock").exists()
        assert (data / "hub" / "hub.sqlite3").is_file() and (data / "logs" / "hub" / "hub.log").is_file()
        assert not (data / "recorder.sqlite3").exists() and not list(data.glob("*.sqlite3"))
        # 진짜 서명 보고 하나: 허브에 물린 플랫폼이 쓰는 전송 그대로
        config = state_link.LinkConfig("http", "127.0.0.1", port, link.Secret.from_text(raw), 5.0)
        reply, status = state_link.StateTransport(config, "chzzk").exchange(make_report())
        assert (reply["selection"], reply["selected"]) == (0, False) and status.features == ("state", "handoff")
        # 같은 자료 폴더로 허브를 하나 더 띄울 수 없다
        second = subprocess.run(hub_command(tmp_path, "web", "--quiet", "--port", "1"), cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert second.returncode == 2 and "이미 실행 중" in second.stderr, second.stderr
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert not InstanceLock.held(own) and raw not in err
    assert raw not in (data / "logs" / "hub" / "hub.log").read_text(encoding="utf-8")


def test_reply_cannot_be_used_as_a_request(bench):
    _, headers, wire = bench.send()
    with pytest.raises(link.LinkError, match="signature"):
        link.verify(bench.peers["chzzk"].secret, headers[link.HEADER_SIGNATURE], direction=link.HUB_TO_PLATFORM,
                    platform="chzzk", method="POST", path=PATH, ts=NOW, request_id=headers[link.HEADER_REQUEST],
                    body=wire, version=link.LINK_VERSION, now=NOW, guard=link.OnceGuard())


def test_late_report_cannot_change_selection_consent_or_activity(bench):
    bench.send(generation=G2, seq=3, opt_in=False)
    wanted = bench.store.choose("chzzk", True)
    active = bench.receiver.snapshot("chzzk")
    bench.mono += 10
    for generation, seq in [(G2, 2), (G2, 3), (G1, 4)]:
        reply, _, _ = bench.send(generation=generation, seq=seq, opt_in=True,
                                 applied_selection=50, applied_selected=False)
        assert bench.store.selection("chzzk") == wanted
        assert bench.store.opt_in("chzzk") is False
        assert bench.receiver.snapshot("chzzk") is active
        assert (reply["selection"], reply["selected"]) == (wanted.number, True)


def test_hub_rejects_queries_and_encoded_aliases_before_authentication(bench):
    headers, body = signed(bench.peers["chzzk"], make_report())
    headers["content-type"] = "application/json"
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    app = hub_app.HubApp(bench.receiver)
    for path, query in ((PATH.encode(), b"x=1"), (b"/internal/link/%73tate", b"")):
        sent = []

        async def receive():
            return {"type": "http.request", "body": body}

        async def send(message):
            sent.append(message)

        asyncio.run(app(dict(type="http", path=PATH, raw_path=path, query_string=query,
                             method="POST", headers=raw), receive, send))
        assert sent[0]["status"] == 404
        assert bench.receiver.snapshot("chzzk") is None


def test_hub_control_requires_a_recent_report_and_a_registered_feature(bench):
    def blocked(reason):
        with pytest.raises(link.LinkError) as exc:
            bench.receiver.send("chzzk", link.BUTTON_PATH, {})
        assert exc.value.reason == reason and exc.value.unsent

    blocked("not_reported")
    bench.send(features=["state"])  # serve
    blocked("unsupported")
    bench.send(seq=2, features=["state", "button"])
    bench.mono += statelink.STALE_AFTER + 1
    blocked("stale")


def test_hub_calls_a_registered_platform_and_accepts_named_handlers(tmp_path):
    from test_hub_forward import Serve
    from test_link_http import make_gate, press, secret

    key = secret()
    gate, endpoint = make_gate(key)
    seen = []
    endpoint.register("button_press", lambda platform, data: seen.append(platform)
                      or dict(handled=True, press_id=data["press_id"]))
    server = Serve(gate, lifespan="off").start()
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        who = Peer("demo", "http", "127.0.0.1", server.port, key)
        receiver = statelink.StateReceiver({"demo": who}, store)
        receiver.endpoint.register("handoff", lambda platform, data: dict(key=data["key"], accepted=platform == "demo"))
        report = make_report("demo", generation=link.new_boot(time.time_ns()), features=["state", "button"])
        headers, body = signed(who, report, now=int(time.time()))
        wire, _ = receiver.handle(values_of(headers), body)
        assert "handoff" in json.loads(wire)["features"]
        assert receiver.send("demo", link.BUTTON_PATH, press()) == dict(handled=True, press_id="p1")
        assert seen == ["demo"]
        with pytest.raises(link.LinkError, match="path"):
            receiver.send("demo", PATH, report)
    finally:
        store.close()
        server.stop()


def test_slow_observe_does_not_block_snapshot_or_other_platform(bench, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    bench.send(seq=1)
    previous = bench.receiver.snapshot("chzzk")
    entered, release = threading.Event(), threading.Event()
    observe = bench.store.observe

    def paused(platform, **kwargs):
        if platform == "chzzk":
            entered.set()
            assert release.wait(10)
        return observe(platform, **kwargs)

    monkeypatch.setattr(bench.store, "observe", paused)
    with ThreadPoolExecutor(3) as pool:
        writer = pool.submit(bench.send, seq=2)
        try:
            assert entered.wait(5)
            snapshot = pool.submit(bench.receiver.snapshot, "chzzk")
            other = pool.submit(bench.send, "cime")
            assert snapshot.result(timeout=2) is previous
            assert other.result(timeout=2)[0]["selection"] == 0
        finally:
            release.set()
        writer.result(timeout=5)
    assert bench.receiver.snapshot("chzzk").seq == 2


def test_control_refusals_are_throttled_on_both_sides(bench, caplog, monkeypatch):
    from live_recorder.core import link_http
    from live_recorder.core.quietlog import Throttle
    from test_link_http import call, envelope, make_gate, secret

    now = [123.0]
    monkeypatch.setattr(link_http, "Throttle", lambda: Throttle(monotonic=lambda: now[0]))
    hub = hub_app.HubApp(statelink.StateReceiver(bench.peers, bench.store))
    gate, _ = make_gate(secret())
    for app, name, path in ((hub, "chzzk", link.NOTICE_PATH), (gate, "demo", link.BUTTON_PATH)):
        caplog.clear()
        for offset in (0, 59, 1):
            now[0] += offset
            assert call(app, envelope(secret(), platform=name), path=path)[0] == 401
            assert call(app, envelope(secret(), platform="foreign"), read=False, path=path)[0] == 401
        lines = [r for r in caplog.records if getattr(r, "event", "") == "link_control_refused"]
        assert [(r.reason, r.count) for r in lines] == [
            ("signature", 0), ("platform", 0), ("signature", 1), ("platform", 1)]
        assert all(not r.exc_info and "foreign" not in r.getMessage() for r in lines)


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("applied", [0, 1, 9])
@pytest.mark.parametrize("age,compatible,running,state,allows", [
    (None, True, False, "waiting", False),
    (30.01, True, True, "lost", False),
    (30.01, False, True, "lost", False),
    (30, False, True, "version", False),
    (30, True, True, "ok", True),
    (0, True, False, "ok", False),
])
def test_platform_open(tmp_path, selected, applied, age, compatible, running, state, allows):
    """희망과 마지막 보고로만 연다. 적용 번호나 마무리 수는 관계없다."""
    b = Bench(tmp_path)
    try:
        b.store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False)
        b.store.choose("chzzk", selected)
        if age is not None:
            version = link.LINK_VERSION if compatible else link.LINK_VERSION + 1
            report = make_report(selected=running, applied_selection=applied, unfinished=1,
                                 activity_count=2, link_version=version)
            b.raw(*signed(b.peers["chzzk"], report, version=version))
            b.mono += age
        access = b.receiver.platform_open("chzzk")
        assert access.state == state
        assert access.open is (selected or allows)
    finally:
        b.store.close()


def test_platform_open_reads_selection_and_report_once_under_report_lock(bench, monkeypatch):
    bench.send(selected=False)
    calls = []

    def watch(method):
        def read(platform):
            assert bench.receiver._report_locks[platform].locked()
            calls.append(method.__name__)
            return method(platform)
        return read

    monkeypatch.setattr(bench.receiver, "snapshot", watch(bench.receiver.snapshot))
    monkeypatch.setattr(bench.store, "selection", watch(bench.store.selection))
    assert not bench.receiver.platform_open("chzzk").open
    assert sorted(calls) == ["selection", "snapshot"]


@pytest.mark.parametrize("save_error", [False, True])
def test_kick_only_when_reported_selection_changes(engine, hub, attach, monkeypatch, save_error):
    attach("chzzk")
    hub.start()
    client = connect(engine, "chzzk")

    async def broken(*_):
        raise OSError

    async def tick(kick):
        client._kick.clear()
        await client.tick()
        assert client._kick.is_set() is kick

    async def run():
        async with started(engine):
            await tick(False)
            hub.store.choose("chzzk", True)
            await tick(True)
            await tick(False)
            assert hub.receiver.snapshot("chzzk").report["selected"]
            hub.store.choose("chzzk", True)
            await tick(False)  # 번호만 달라졌다
            if save_error:
                monkeypatch.setattr(client, "_save", broken)
            hub.store.choose("chzzk", False)
            await tick(True)
            assert client.selected is save_error
            assert not engine.platform_on("chzzk")
            await tick(False)
            assert not hub.receiver.snapshot("chzzk").report["selected"]
            await tick(False)  # 저장 재시도가 다시 깨우지 않는다

    asyncio.run(run())
