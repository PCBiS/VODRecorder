"""타임머신 (늦은 감지, 재생 주소 만료, 타임머신 API 실패)."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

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
    """타임머신을 끄면 일반 재생목록의 창(시험은 6초) 안에서 되감는다."""
    harness.add_channel()
    harness.store.set_settings({"timemachine_enabled": False})
    b = server.go_live(initial=100, rate=5)
    s = _record(harness, server, b)
    assert s["source"] == "live" and s["note"] is None and server.tm_calls == []
    assert parse_iso(s["first_media_time"]) >= b.pdt(94)


@pytest.mark.parametrize("off", ["setting", "api", "tmp"])
@pytest.mark.parametrize("rewind, back", [(3600, 60), (20, 20), (0, 3)])
def test_live_playlist_is_received_from_its_head(harness, server, tools, off, rewind, back):
    """타임머신을 못 쓰면 일반 재생목록에 남은 앞부분부터 받는다. 되감기 초를 넘지 않는다."""
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": rewind, "timemachine_enabled": off != "setting"})
    server.live_window, server.tm_fail, server.tm_tmp = 60, off == "api", off != "tmp"
    b = server.go_live(initial=100, rate=4)
    lists = []
    real = server.media_playlist

    def media_playlist(broadcast, kind, variant=""):
        lists.append((kind, broadcast.published()))
        return real(broadcast, kind, variant)

    server.media_playlist = media_playlist
    s = _record(harness, server, b)
    seen = next(n for kind, n in lists if kind == "live")  # 수신기가 처음 읽은 목록의 끝
    start = parse_iso(s["first_media_time"])
    assert s["source"] == "live" and s["finalize_status"] == "done", harness.brief()
    assert b.pdt(seen - back - 1) <= start <= b.pdt(seen - back + 2), (seen, start)
    span = (parse_iso(s["last_media_time"]) - start).total_seconds()
    assert span == s["media_seconds"] and "segment_gap" not in harness.log_text()
    assert abs(duration(tools, Path(s["output_path"])) - span) <= 2.0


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


def _receive(tmp_path, server, media, *, split=False, interrupt=False, ended=False, events=None, stream_timeout=0.12):
    """마스터와 갱신 응답은 가짜 서버에서 만들고 조각·목록의 응답만 시험마다 바꾼다.

    수신기의 시계는 수신기가 쉰 만큼만 흐른다. 느린 기계에서 요청에 걸린 시간이 stream_timeout을 넘기지 않는다."""
    b = server.go_live(initial=10)
    master = server._playback(b, "tm")["media"][0]["path"]
    waits = []
    clock = SimpleNamespace(monotonic=lambda: sum(waits))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(receiver, "time", clock)
        r = receiver.Receiver(dict(output=str(tmp_path / "part"), master_url=master,
                                   allowed_hosts=["127.0.0.1"], allow_http=True,
                                   refresh={"kind": "timemachine", "url": server.base + "/refresh"},
                                   rewind_seconds=100, stream_timeout=stream_timeout, refresh_delay=0.04, segment_attempts=2))
    r.use_segment_token = True

    def pause(seconds):
        waits.append(seconds)
        if interrupt:
            r.stop.set()
        return r.stop.is_set()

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

    if events is None:
        events = []
    r.emit = lambda event, **data: events.append((event, data))
    r.stop.wait = pause
    r.client.close()
    r.client = httpx.Client(transport=httpx.MockTransport(respond))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(receiver, "time", clock)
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


@pytest.mark.parametrize("tm", [False, True])
def test_playback_id_mismatch(harness, server, monkeypatch, tm):
    harness.add_channel()
    harness.store.set_settings({"timemachine_enabled": tm})
    b = server.go_live(live_id="1001", initial=10)
    original = server._playback
    calls = []

    def playback(broadcast, kind):
        body = original(broadcast, kind)
        if kind == "live":
            calls.append(kind)
            body["meta"]["liveId"] = "2002"
        return body

    monkeypatch.setattr(server, "_playback", playback)
    session = _record(harness, server, b)
    assert session["source"] == ("timemachine" if tm else "live")
    assert ("playback_id_mismatch" in harness.log_text()) == (not tm)
    assert ("재생 ID" in (session["note"] or "")) == (not tm)
    assert len(calls) >= 1 + harness.timings.meta_retry_max + int(not tm)


def _old_playback(monkeypatch, server, wrong):
    """방송 확인 응답의 재생 ID를 바꾼다. wrong(몇 번째 확인)이 돌려준 ID를 쓰고, None이면 그대로, ""면 빈 응답이다."""
    original, calls = server.live_detail, []

    def detail(channel_id, *args):
        status, body = original(channel_id, *args)
        calls.append(1)
        value = wrong(len(calls))
        if value == "":
            return 200, {"code": 200, "content": {}}
        if value:
            playback = json.loads(body["content"]["livePlaybackJson"])
            playback["meta"]["liveId"] = value
            body["content"]["livePlaybackJson"] = json.dumps(playback)
        return status, body

    monkeypatch.setattr(server, "live_detail", detail)
    return calls


def test_manual_start_survives_unknown_recheck(harness, server, monkeypatch):
    """재확인이 판정 불가여도 앞에서 본 방송으로 녹화한다. 직접 누른 시작이 사라지지 않는다."""
    harness.add_channel(auto_record=False)
    harness.store.set_settings({"timemachine_enabled": False})
    b = server.go_live(live_id="1001", initial=10)
    recheck = 2 + harness.timings.meta_retry_max
    _old_playback(monkeypatch, server, lambda n: "" if n == recheck else "2002")

    async def scenario():
        async with harness:
            await harness.engine.manual_start(CHANNEL)
            await harness.until(harness.recording, timeout=6, what="녹화")
            await asyncio.sleep(0.5)
            b.end()
            await harness.until(lambda: harness.finalized(1), timeout=8)

    asyncio.run(scenario())
    assert harness.sessions()[0]["live_id"] == "1001"
    assert "playback_id_mismatch" in harness.log_text()


def test_new_broadcast_still_waits_for_its_playback(harness, server, monkeypatch):
    """방송이 막 바뀐 뒤 재생 정보가 늦게 따라오면 짧은 재조회로 맞는 주소를 기다린다."""
    harness.add_channel()
    server.go_live(live_id="1001", initial=10)
    original, seen = server.time_machine, []

    def change(channel_id, query):
        if not server.tm_calls:
            server.go_live(live_id="2002", initial=10)
            return original(channel_id, query)
        original(channel_id, query)
        return 404, {}

    def wrong(n):
        if server.tm_calls:
            seen.append(n)
            return "1001" if len(seen) <= 2 else None

    monkeypatch.setattr(server, "time_machine", change)
    _old_playback(monkeypatch, server, wrong)

    async def scenario():
        async with harness:
            await harness.until(harness.recording, timeout=6, what="새 방송 녹화")
            await asyncio.sleep(0.5)
            server.broadcasts[CHANNEL].end()
            await harness.until(lambda: harness.finalized(1), timeout=8)

    asyncio.run(scenario())
    session, = harness.sessions()
    assert session["live_id"] == "2002" and session["source"] == "live"
    assert "playback_id_mismatch" not in harness.log_text()


def test_refresh_playback_id(tmp_path, server):
    from live_recorder.platforms.chzzk import api

    server.go_live(live_id="1001", initial=10)
    status, body = server.live_detail(CHANNEL)
    info = api.parse_live_detail(status, body).info
    info.playback_live_id = "2002"
    client = api.ChzzkClient(server.base + "/api", ("127.0.0.1",), True)
    pb = asyncio.run(client.playback(CHANNEL, info, None, timemachine=False))
    asyncio.run(client.aclose())
    r = receiver.Receiver(dict(output=str(tmp_path / "part"), master_url=pb.master_url,
                               refresh=pb.refresh, allowed_hosts=["127.0.0.1"], allow_http=True))
    events = []
    r.emit = lambda event, **data: events.append((event, data))
    with r.client:
        assert not r._refresh("scheduled", once=True)
        assert not r.changed and r.master_url == pb.master_url
        assert events[-1][1]["error"] == "playback_id_mismatch"


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("missing,change", [(False, False), (False, True), (True, True)])
def test_init_with_media(tmp_path, server, split, missing, change):
    def media(request):
        path = request.url.path
        if path.endswith(".m3u8"):
            return 200, ('#EXTM3U\n#EXT-X-MAP:URI="first"\n#EXTINF:1,\none\n#EXTINF:1,\ntwo\n'
                         + ('#EXT-X-MAP:URI="second"\n' if change else '') + '#EXTINF:1,\nthree\n#EXT-X-ENDLIST\n')
        name = path.rsplit("/", 1)[1]
        if missing and name in ("one", "three"):
            return 404, ""
        return 200, ("A" if "/aud/" in path else "V") + name

    code, reason, _, r = _receive(tmp_path, server, media, split=split)
    assert (code, reason) == (0, "endlist")
    names = ["first", "two"] if missing else ["first", "one", "two", "second", "three"]
    if not change:
        names.remove("second")
    assert Path(r.output).read_bytes() == b"".join(b"V" + n.encode() for n in names)
    if split:
        assert Path(r.audio_output).read_bytes() == b"".join(b"A" + n.encode() for n in names)
    if missing:
        assert r._snapshot()["init_dropped"] == 1 + int(split)


@pytest.mark.parametrize("split", [False, True])
def test_init_without_video(tmp_path, server, split):
    def media(request):
        path = request.url.path
        if path.endswith(".m3u8"):
            return 200, '#EXTM3U\n#EXT-X-MAP:URI="init"\n#EXTINF:1,\none\n#EXT-X-ENDLIST\n'
        if path.endswith("init") or "/aud/" in path:
            return 200, "bytes"
        return 410, ""

    _, _, _, r = _receive(tmp_path, server, media, split=split)
    assert r.bytes == 0 and Path(r.output).read_bytes() == b""
    if split:
        assert Path(r.audio_output).read_bytes() == b""
    assert r._snapshot()["init_dropped"] == 1 + int(split)


def test_init_does_not_prefix_unmapped_media(tmp_path, server):
    playlists = iter(['#EXTM3U\n#EXT-X-MAP:URI="init"\n#EXTINF:1,\nmissing\n',
                      '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:1,\nplain\n#EXT-X-ENDLIST\n'])

    def media(request):
        path = request.url.path
        if path.endswith(".m3u8"):
            return 200, next(playlists)
        if path.endswith("missing"):
            return 403, ""
        return 200, path.rsplit("/", 1)[1]

    _, reason, _, r = _receive(tmp_path, server, media)
    assert reason == "endlist"
    assert Path(r.output).read_bytes() == b"plain"
    assert r._snapshot()["init_dropped"] == 1


def test_segment_status_counts(tmp_path, server):
    def media(request):
        path = request.url.path
        if path.endswith(".m3u8"):
            return 200, "#EXTM3U\n" + "".join(f"#EXTINF:1,\n{i}\n" for i in (404, 410, 429, 503, 200)) + "#EXT-X-ENDLIST\n"
        return int(path.rsplit("/", 1)[1]), "data"

    events = []
    _, reason, waits, r = _receive(tmp_path, server, media, events=events)
    assert reason == "endlist" and waits == [0.5] * 4 and r.gaps == 4
    reports = [data for event, data in events if event in ("progress", "exit")]
    assert len(reports) == 2
    for report in reports:
        assert report["segment_token_400"] == 0
        assert report["segment_4xx"] == 6 and report["segment_5xx"] == 2
        assert report["segment_gone"] == 2


def test_segment_token_400_per_track(tmp_path, server):
    refused = set()

    def media(request):
        path = request.url.path
        if path.endswith(".m3u8"):
            return 200, '#EXTM3U\n#EXT-X-MAP:URI="init"\n#EXTINF:1,\none\n#EXTINF:1,\ntwo\n#EXT-X-ENDLIST\n'
        key = ("/aud/" in path, path.rsplit("/", 1)[1])
        if key not in refused and ("/aud/" in path or not path.endswith("init")):
            refused.add(key)
            return 400, ""
        return 200, "data"

    events = []
    _, reason, _, r = _receive(tmp_path, server, media, split=True, events=events)
    assert reason == "endlist" and r.gaps == 0
    first = [data for event, data in events if event == "segment_token_400"]
    assert sorted(first, key=lambda item: item["track"]) == [
        {"track": "audio", "init": True}, {"track": "video", "init": False}]
    assert events[-1][1]["segment_token_400"] == 5
    assert events[-1][1]["segment_4xx"] == 0


def test_bad_sequence_is_read_again(tmp_path, server):
    """번호가 깨진 재생목록이 한 번 와도 수신기가 끝나지 않고, 다음 목록에서 이어 받는다."""
    lists = []

    def media(request):
        name = request.url.path.rsplit("/", 1)[1]
        if not name.endswith(".m3u8"):
            return 200, name + " "
        lists.append(name)
        if len(lists) == 1:
            return 200, "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXTINF:1,\ns7\n"
        if len(lists) == 2:
            return 200, "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:?\n#EXTINF:1,\ns7\n#EXTINF:1,\ns8\n"
        return 200, "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXTINF:1,\ns7\n#EXTINF:x,\ns8\n#EXT-X-ENDLIST\n"

    code, reason, _, r = _receive(tmp_path, server, media, stream_timeout=30)
    assert (code, reason, len(lists)) == (0, "endlist", 3)
    assert Path(r.output).read_text() == "s7 s8 "


@pytest.mark.parametrize("where", ["master", "media"])
def test_redirected_playlist_base(tmp_path, where):
    """다른 주소로 넘겨진 재생목록의 상대 주소는 넘겨진 주소에 붙인다. 처음 호스트의 쿠키는 넘겨진 곳에 가지 않는다."""
    seen = []

    def respond(request):
        url = str(request.url)
        seen.append(url)
        host, path = request.url.host, request.url.path
        assert ("cookie" in request.headers) == (host == "a.example")
        if path == f"/in/{where}.m3u8":
            return httpx.Response(302, headers={"location": f"https://1.1.1.1/moved/{where}.m3u8"})
        text = {"master.m3u8": "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia.m3u8\n",
                "media.m3u8": '#EXTM3U\n#EXT-X-MAP:URI="i"\n#EXTINF:1,\ns1\n#EXT-X-ENDLIST\n'}.get(path.rsplit("/", 1)[1], "x")
        return httpx.Response(200, stream=httpx.ByteStream(text.encode()))

    r = receiver.Receiver(dict(output=str(tmp_path / "part"), master_url="https://a.example/in/master.m3u8",
                               allowed_hosts=["a.example"], cookies={}))
    r.client.close()
    r.client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True,
                            event_hooks={"request": [r._check_host]})
    r.client.cookies.set("sid", "secret", domain="a.example")
    assert r.run() == 0
    assert seen[-2:] == ["https://1.1.1.1/moved/i", "https://1.1.1.1/moved/s1"]


def test_redirect_to_private_address_is_refused(tmp_path):
    """넘겨진 주소가 내부망이면 요청하지 않는다."""
    seen = []

    def respond(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://10.0.0.1/x.m3u8"})

    r = receiver.Receiver(dict(output=str(tmp_path / "part"), master_url="https://a.example/m.m3u8", allowed_hosts=["a.example"]))
    r.client.close()
    r.client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True, event_hooks={"request": [r._check_host]})
    with pytest.raises(httpx.HTTPError):
        r._get_list(r.master_url)
    assert seen == ["a.example"]
