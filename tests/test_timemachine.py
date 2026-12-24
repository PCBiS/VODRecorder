"""타임머신 (늦은 감지, 재생 주소 만료, 타임머신 API 실패)."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from conftest import CHANNEL, Harness, duration, parse_iso
from live_recorder.recording import receiver


def _record(harness, server, b, seconds=0.8):
    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화")
            await asyncio.sleep(seconds)
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
    return harness.sessions()[0]


def test_late_detection_starts_before_detection(harness, server, tools):
    """방송 시작 뒤 한참 지나 감시를 켠다. 파일이 감지 시점보다 앞에서 시작한다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 60})
    b = server.go_live(initial=150, rate=5)  # 이미 150초가 지난 방송
    s = _record(harness, server, b)
    detected = server.tm_calls[0]
    start = parse_iso(s["first_media_time"])
    assert s["source"] == "timemachine"
    # 감지 시점에서 60초 앞. API 응답과 재생목록 요청 사이에 나온 조각 몇 개만큼은 늦을 수 있다
    assert b.pdt(detected - 61) <= start <= b.pdt(detected - 54), (detected, start)
    assert start < b.pdt(detected)
    out = Path(s["output_path"])
    assert duration(tools, out) >= 60.0  # 감지 전 60초가 파일에 들어 있다
    assert abs(duration(tools, out) - (b.pdt(b.published()) - start).total_seconds()) <= 2.0


def test_rewind_longer_than_broadcast_starts_at_beginning(harness, server, tools):
    """되감기가 방송 길이보다 길면 방송 처음부터 받는다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 3600})
    b = server.go_live(initial=40, rate=5)
    s = _record(harness, server, b)
    assert parse_iso(s["first_media_time"]) == b.pdt(0)
    assert abs(duration(tools, Path(s["output_path"])) - b.published()) <= 2.0


def test_rewind_zero_and_timemachine_off_start_at_live_edge(harness, server):
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 0})
    b = server.go_live(initial=100, rate=5)
    s = _record(harness, server, b)
    assert parse_iso(s["first_media_time"]) >= b.pdt(server.tm_calls[0] - 4)
    assert s["source"] == "timemachine"


def test_timemachine_disabled_uses_live(harness, server):
    harness.add_channel()
    harness.store.set_settings({"timemachine_enabled": False})
    b = server.go_live(initial=100, rate=5)
    s = _record(harness, server, b)
    assert s["source"] == "live" and s["note"] is None and server.tm_calls == []
    assert parse_iso(s["first_media_time"]) >= b.pdt(96)


def test_playback_url_expiry_is_refreshed_without_splitting(harness, server, tools):
    """재생목록이 403을 낸다. 새 주소로 바뀌고 같은 파일에 빈틈 없이 이어진다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 10})
    b = server.go_live(initial=30, rate=10)

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화")
            await asyncio.sleep(0.6)
            server.expire_tokens()  # 지금 쓰는 주소의 재생목록과 조각이 전부 403
            calls = len(server.tm_calls)
            await harness.until(lambda: len(server.tm_calls) > calls, what="주소 갱신 호출")
            await asyncio.sleep(1.0)
            server.expire_tokens()  # 한 번 더
            await asyncio.sleep(1.0)
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
    sessions = harness.sessions()
    assert len(sessions) == 1, harness.brief()  # 파일이 나뉘지 않는다
    s = sessions[0]
    assert s["end_reason"] == "broadcast_end" and s["finalize_status"] == "done", harness.brief()
    span = (parse_iso(s["last_media_time"]) - parse_iso(s["first_media_time"])).total_seconds()
    assert span == s["media_seconds"]  # 받은 조각 길이의 합 = 처음부터 끝까지의 시간. 빠진 구간이 없다
    assert parse_iso(s["last_media_time"]) == b.pdt(b.published())  # 방송 끝까지 받았다
    assert abs(duration(tools, Path(s["output_path"])) - span) <= 2.0
    log = harness.log_text()
    assert log.count('"event": "url_refresh"') >= 2 and "segment_gap" not in log


def test_scheduled_refresh_keeps_same_file(harness, server):
    """정해진 시간이 지나면 끊기기 전에 주소를 바꾼다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 0})
    b = server.go_live(rate=10)

    async def scenario():
        async with harness:
            # 설정 하한(60초)보다 짧게 시험하려고 수신기에 넘기는 값을 직접 줄인다
            real = harness.store.get_settings

            def patched():
                import dataclasses
                return dataclasses.replace(real(), url_refresh_seconds=1)

            harness.engine.store.get_settings = patched
            await harness.until(harness.recording, what="녹화")
            await harness.until(lambda: len(server.tm_calls) >= 3, what="주기 갱신")
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
    s = harness.sessions()
    assert len(s) == 1 and s[0]["finalize_status"] == "done"
    span = (parse_iso(s[0]["last_media_time"]) - parse_iso(s[0]["first_media_time"])).total_seconds()
    assert span == s[0]["media_seconds"]


def test_timemachine_api_failure_falls_back_to_live(harness, server, tools):
    """타임머신 API가 오류를 낸다. 일반 수신으로 녹화를 시작하고 세션에 남긴다."""
    harness.add_channel()
    server.tm_fail = True
    b = server.go_live(initial=100, rate=5)
    s = _record(harness, server, b)
    assert s["source"] == "live" and "타임머신 실패" in s["note"], s
    assert s["end_reason"] == "broadcast_end" and s["finalize_status"] == "done"
    assert Path(s["output_path"]).exists() and duration(tools, Path(s["output_path"])) > 2
    assert "timemachine_fallback" in harness.log_text()


def test_timemachine_tmp_false_falls_back_to_live(harness, server, tools):
    """이용권 없음·타임머신 꺼짐으로 tmp=false가 오면 일반 수신으로 전환한다."""
    harness.add_channel()
    server.tm_tmp = False
    b = server.go_live(initial=100, rate=5)
    s = _record(harness, server, b)
    assert s["source"] == "live" and "타임머신 실패" in s["note"], s
    assert s["end_reason"] == "broadcast_end" and s["finalize_status"] == "done"
    assert Path(s["output_path"]).exists() and duration(tools, Path(s["output_path"])) > 2
    assert "timemachine_fallback" in harness.log_text()


@pytest.mark.parametrize("reject_status", [403, 400])
def test_timemachine_segment_token_attached_on_reject(harness, server, tools, reject_status):
    """조각 요청이 403·400으로 거부되면 마스터의 hdnts를 __bgda__로 붙여 수신하고 갱신 뒤에도 이어받는다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 15})
    server.tm_require_token = reject_status
    b = server.go_live(initial=30, rate=10)

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화")
            await asyncio.sleep(0.5)
            server.expire_tokens()
            calls = len(server.tm_calls)
            await harness.until(lambda: len(server.tm_calls) > calls, what="주소 갱신 호출")
            await asyncio.sleep(0.5)
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
    sessions = harness.sessions()
    assert len(sessions) == 1, harness.brief()
    s = sessions[0]
    assert s["source"] == "timemachine" and s["end_reason"] == "broadcast_end" and s["finalize_status"] == "done"
    assert abs(duration(tools, Path(s["output_path"])) - s["media_seconds"]) <= 2.0
    assert "segment_gap" not in harness.log_text()


@pytest.mark.parametrize("tm", [True, False])
def test_refresh_splits_on_broadcast_change(harness, server, tm):
    """채널 기준 주소 갱신에서 방송 ID가 바뀌면 현재 파일을 끝내고 새 방송을 따로 받는다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 0})
    harness.store.set_settings({"timemachine_enabled": tm})
    b1 = server.go_live(live_id="1001", initial=10, rate=10)

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="첫 방송 녹화")
            await asyncio.sleep(0.5)
            # 같은 채널에 새 방송으로 교체하고 기존 토큰 만료
            b2 = server.go_live(live_id="2002", initial=10, rate=10)
            b1.tokens.clear()
            await harness.until(lambda: len(harness.sessions()) >= 2, timeout=8, what="새 방송 세션")
            await asyncio.sleep(0.5)
            b2.end()
            await harness.until(lambda: harness.finalized(2), timeout=10, what="두 방송 마무리")

    asyncio.run(scenario())
    sessions = harness.sessions()
    assert [s["live_id"] for s in sessions] == ["1001", "2002"]
    assert sessions[0]["end_detail"] == "broadcast_changed" and sessions[0]["exit_code"] == 0
    assert all(s["source"] == ("timemachine" if tm else "live") and s["finalize_status"] == "done" for s in sessions)


@pytest.mark.parametrize("manual,repeat", [(False, False), (True, False), (False, True)])
def test_change_at_start(harness, server, monkeypatch, manual, repeat):
    harness.add_channel(auto_record=not manual)
    server.go_live(live_id="1001", initial=10)
    original = server.time_machine

    def change(channel_id, query):
        if not server.tm_calls:
            server.go_live(live_id="2002", initial=10)
        status, body = original(channel_id, query)
        if repeat and len(server.tm_calls) >= 2:
            content = body["content"]
            playback = json.loads(content["playbackJson"])
            playback["meta"]["liveId"] = "3003"
            content["playbackJson"] = json.dumps(playback)
        return status, body

    monkeypatch.setattr(server, "time_machine", change)

    async def scenario():
        async with harness:
            if manual:
                await harness.engine.manual_start(CHANNEL)
            await harness.until(harness.recording, timeout=6)
            await asyncio.sleep(0.5)
            server.broadcasts[CHANNEL].end()
            await harness.until(lambda: harness.finalized(1), timeout=8)

    asyncio.run(scenario())
    session, = harness.sessions()
    assert session["live_id"] == "2002" and len(server.tm_calls) == 2
    assert session["source"] == ("live" if repeat else "timemachine")
    assert ("timemachine_fallback" in harness.log_text()) == repeat


def test_failures_add_up_while_change_repeats(tmp_path, server, tools, monkeypatch):
    """타임머신의 방송 ID가 계속 어긋나고 일반 수신도 받지 못하면, 다시 확인해도 연속 실패를 이어 센다."""
    h = Harness(tmp_path, server, tools, receiver_cmd=(sys.executable, "-c", "raise SystemExit(1)"))
    h.add_channel()
    server.go_live(live_id="1001", initial=10)
    original = server.time_machine

    def other(channel_id, query):
        status, body = original(channel_id, query)
        content = body["content"]
        playback = json.loads(content["playbackJson"])
        playback["meta"]["liveId"] = "3003"
        content["playbackJson"] = json.dumps(playback)
        return status, body

    monkeypatch.setattr(server, "time_machine", other)

    async def scenario():
        async with h:
            await h.until(lambda: h.state()["state"] == "backoff" and h.state()["error_count"] >= 4, timeout=12,
                          what="연속 실패 네 번")
            return h.state()

    state = asyncio.run(scenario())
    assert state["error_flag"] == 1
    assert all(s["live_id"] == "1001" and s["source"] == "live" for s in h.sessions()), h.brief()
    assert len(server.tm_calls) == len(h.sessions()) + 1  # 다시 확인은 처음 한 번뿐이다


def _receive(tmp_path, server, media, *, split=False, interrupt=False, ended=False):
    """마스터와 갱신 응답은 가짜 서버에서 만들고 조각·목록의 응답만 시험마다 바꾼다."""
    b = server.go_live(initial=10)
    master = server._playback(b, "tm")["media"][0]["path"]
    r = receiver.Receiver(dict(output=str(tmp_path / "part"), master_url=master,
                               allowed_hosts=["127.0.0.1"], allow_http=True,
                               refresh={"kind": "timemachine", "url": server.base + "/refresh"},
                               rewind_seconds=100, stream_timeout=0.12, refresh_delay=0.04, segment_attempts=2))
    r.use_segment_token = True
    waits = []
    wait = r.stop.wait

    def pause(seconds):
        waits.append(seconds)
        if interrupt:
            r.stop.set()
        return wait(seconds)

    def respond(request):
        path = request.url.path
        if path == "/refresh":
            assert len(server.tm_calls) < 8
            server.tm_fail = ended
            status, body = server.time_machine(CHANNEL, "tm=true")
            text = json.dumps(body)
        elif path.endswith("master.m3u8"):
            status = 200
            text = server.SPLIT_MASTER if split else "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvideo.m3u8\n"
        else:
            status, text = media(request)
        return httpx.Response(status, stream=httpx.ByteStream(text.encode()))

    events = []
    r.emit = lambda event, **data: events.append((event, data))
    r.stop.wait = pause
    r.client.close()
    r.client = httpx.Client(transport=httpx.MockTransport(respond))
    code = r.run()
    return code, events[-1][1]["reason"], waits, r


@pytest.mark.parametrize("failure", ["playlist", "audio", "init", 403, 400])
def test_repeated_refresh(tmp_path, server, failure):
    def media(request):
        path = request.url.path
        if failure == "playlist" or ("/aud/" in path and len(server.tm_calls) > 0):
            return 403, ""
        if path.endswith(".m3u8"):
            init = '#EXT-X-MAP:URI="init.mp4"\n' if failure == "init" else ""
            seq = len(server.tm_calls) if failure == "audio" else 0
            return 200, f"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:{seq}\n" + init + "".join(
                f"#EXTINF:1,\n{i}.ts\n" for i in range(15))
        if failure == "audio":
            return (403, "") if "/aud/" in path else (200, "video")
        assert "__bgda__" in request.url.params
        return (400 if failure == "init" else failure), ""

    code, reason, waits, r = _receive(tmp_path, server, media, split=failure == "audio")
    assert (code, reason) == (receiver.EXIT_STREAM_TIMEOUT, "stream_timeout")
    assert waits and 1 <= len(server.tm_calls) <= 4
    if failure == "audio":
        assert r.video.segments > 0
    if failure == "init":
        assert r.gaps == 0 and r.video.last_seq is None


def test_refresh_after_each_saved_segment(tmp_path, server):
    def media(request):
        if request.url.path.endswith(".m3u8"):
            return 200, "#EXTM3U\n#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"
        assert "__bgda__" in request.url.params
        if len(server.tm_calls) < (1 if request.url.path.endswith("a.ts") else 2):
            return 400, ""
        return 200, "segment"

    code, reason, waits, r = _receive(tmp_path, server, media)
    assert (code, reason, waits) == (0, "endlist", [])
    assert r.video.segments == len(server.tm_calls) == 2


def test_refresh_other_host_400(tmp_path, server):
    def media(request):
        if request.url.path.endswith(".m3u8"):
            return 200, "#EXTM3U\n#EXTINF:1,\nhttps://other.example/a.ts\n#EXT-X-ENDLIST\n"
        assert "__bgda__" not in request.url.params
        return 400, ""

    code, reason, waits, r = _receive(tmp_path, server, media)
    assert (code, reason, waits) == (0, "endlist", [0.5])
    assert not server.tm_calls and r.gaps == 1


def test_stop_during_refresh_wait(tmp_path, server):
    code, reason, waits, _ = _receive(tmp_path, server, lambda req: (403, ""), interrupt=True)
    assert (code, reason, waits) == (0, "signal", [0.04])


def test_refresh_at_end(tmp_path, server):
    code, reason, waits, _ = _receive(tmp_path, server, lambda req: (404, ""), ended=True)
    assert (code, reason, waits) == (receiver.EXIT_PLAYLIST, "playlist_unavailable", [0.04, 0.04])
    assert len(server.tm_calls) == 3
