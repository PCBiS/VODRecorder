"""녹화·마무리 로그 보강 시험."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
import time
from pathlib import Path

import httpx
import pytest

from live_recorder.core import store as st
from live_recorder.core.config import AppConfig
from live_recorder.platforms.base import ApiError, BroadcastChanged
from live_recorder.platforms.chzzk.platform import PlaybackIdMismatch
from live_recorder.recording import finalize as fin
from live_recorder.recording.receiver import Receiver

from conftest import CHANNEL, Harness, fast_timings

COUNT_KEYS = (
    "segments", "audio_segments", "gaps", "refreshes",
    "segment_token_400", "segment_4xx", "segment_5xx", "segment_gone", "init_dropped",
)


def _logs(h: Harness) -> list[dict]:
    for handler in logging.getLogger("live_recorder").handlers:
        handler.flush()
    return [json.loads(line) for line in h.log_text().splitlines() if line.strip()]


def _events(h: Harness, name: str) -> list[dict]:
    return [row for row in _logs(h) if row.get("event") == name]


def _write_fake(path: Path, body: str) -> tuple[str, ...]:
    path.write_text(body, encoding="utf-8")
    return (sys.executable, str(path))


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_normal_end_logs_live_id_and_counts(harness, server):
    harness.add_channel()
    harness.store.set_settings({"rewind_seconds": 0})
    b = server.go_live(live_id="1001", title="정상 종료")

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화 시작")
            await asyncio.sleep(0.5)
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")

    asyncio.run(scenario())
    sid = harness.sessions()[0]["id"]
    start = next(r for r in _events(harness, "record_start") if r.get("session_id") == sid)
    assert start["live_id"] == "1001"
    end = next(r for r in _events(harness, "record_end") if r.get("session_id") == sid)
    assert end["live_id"] == "1001" and end["kind"] == "ended" and end["reason"] == "endlist"
    assert end["exit_reported"] is True and end["segments"] >= 1
    for key in ("gaps", "refreshes", "segment_token_400", "segment_4xx", "segment_5xx", "segment_gone", "init_dropped"):
        assert end[key] == 0
    assert "audio_segments" not in end and "stalled_track" not in end


def test_forced_kill_uses_progress_and_omits_unreported(tmp_path, server, tools):
    fake = _write_fake(
        tmp_path / "fake_kill.py",
        "import json, os, signal, sys\n"
        "job = json.loads(sys.stdin.read())\n"
        "open(job['output'], 'wb').write(b'x' * 2048)\n"
        "print(json.dumps({'event': 'start', 'codec': 'h264', 'first_media_time': '2026-12-29T00:00:00+00:00'}), flush=True)\n"
        "print(json.dumps({'event': 'progress', 'bytes': 2048, 'media_seconds': 4.0, 'segments': 7, "
        "'gaps': 2, 'refreshes': 1, 'segment_token_400': 1, 'segment_4xx': 3, 'segment_5xx': 4, "
        "'segment_gone': 1, 'init_dropped': 2}), flush=True)\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n",
    )
    h = Harness(tmp_path, server, tools, receiver_cmd=fake)
    h.add_channel()
    server.go_live(live_id="1002")

    async def scenario():
        async with h:
            await h.until(lambda: bool(_events(h, "record_end")), what="강제 종료 로그")

    asyncio.run(scenario())
    end = _events(h, "record_end")[0]
    assert end["live_id"] == "1002" and end["exit_reported"] is False
    assert end["segments"] == 7 and end["gaps"] == 2 and end["refreshes"] == 1
    assert end["segment_token_400"] == 1 and end["segment_4xx"] == 3 and end["segment_5xx"] == 4
    assert end["segment_gone"] == 1 and end["init_dropped"] == 2
    assert "audio_segments" not in end and "stalled_track" not in end and "reason" not in end


def test_immediate_crash_omits_all_unreported_counts(tmp_path, server, tools):
    fake = _write_fake(
        tmp_path / "fake_crash.py",
        "import sys\nsys.stdin.read()\nsys.exit(1)\n",
    )
    h = Harness(tmp_path, server, tools, receiver_cmd=fake)
    h.add_channel()
    server.go_live(live_id="1003")

    async def scenario():
        async with h:
            await h.until(lambda: bool(_events(h, "record_end")), what="즉시 실패 로그")

    asyncio.run(scenario())
    end = _events(h, "record_end")[0]
    assert end["live_id"] == "1003" and end["kind"] == "start_failed"
    assert end["reason"] == "no_data" and end["exit_reported"] is False
    for key in COUNT_KEYS:
        assert key not in end, key


@pytest.mark.parametrize("track", ["video", "audio"])
def test_stall_logs_stalled_track(tmp_path, server, tools, track):
    body = (
        "import json, sys, time\n"
        "job = json.loads(sys.stdin.read())\n"
        "open(job['output'], 'wb').write(b'v' * 1024)\n"
        "if " + repr(track == "audio") + ":\n"
        "    open(job['audio_output'], 'wb').write(b'a' * 1024)\n"
        "print(json.dumps({'event': 'start', 'codec': 'h264', 'first_media_time': '2026-12-29T00:00:00+00:00'}), flush=True)\n"
        "for _ in range(50):\n"
        "    if " + repr(track == "audio") + ":\n"
        "        open(job['output'], 'ab').write(b'v' * 64)\n"
        "    time.sleep(0.1)\n"
    )
    fake = _write_fake(tmp_path / f"fake_stall_{track}.py", body)
    h = Harness(tmp_path, server, tools, receiver_cmd=fake,
                timings=fast_timings(stall_override=0.6, monitor_poll=0.1, stop_grace=1.0))
    h.add_channel()
    server.go_live(live_id="1004")

    async def scenario():
        async with h:
            await h.until(lambda: any(r.get("kind") == "stalled" for r in _events(h, "record_end")), what="정체 로그")

    asyncio.run(scenario())
    end = next(r for r in _events(h, "record_end") if r.get("kind") == "stalled")
    assert end["live_id"] == "1004" and end["reason"] == "stalled" and end["stalled_track"] == track


def test_pre_spawn_failures_and_failure_live_id(tmp_path, server, tools):
    # 1) 재생 정보 없음 -> 수신기 실행 전 start_failed 한 줄 + failure에 live_id·session_id
    h1 = Harness(tmp_path / "no_pb", server, tools)
    h1.add_channel()
    server.go_live(live_id="1005")
    locked = {"code": 200, "content": {"status": "OPEN", "liveId": 1005, "liveTitle": "성인", "adult": True,
                                        "openDate": "2026-12-29 00:00:00", "livePlaybackJson": None}}
    server.detail_queue[:] = [(200, locked)] * 60
    server.tm_fail = True

    async def scenario1():
        async with h1:
            await h1.until(lambda: bool(_events(h1, "record_end")) and bool(_events(h1, "failure")), what="재생 정보 없음")

    asyncio.run(scenario1())
    end = _events(h1, "record_end")[0]
    fail = _events(h1, "failure")[0]
    assert end["kind"] == "start_failed" and end["reason"] == "no_playback"
    assert end["end_reason"] == "error" and end["live_id"] == "1005" and end["bytes"] == 0
    assert end["exit_reported"] is False and isinstance(end["session_id"], int)
    for key in COUNT_KEYS:
        assert key not in end, key
    assert fail["live_id"] == "1005" and fail["session_id"] == end["session_id"]

    # 2) 수신기 실행 실패(OSError) -> start_failed 한 줄, 예외 문장 없이 형식 이름만
    server.detail_queue.clear()
    server.tm_fail = False
    missing_bin = tmp_path / "spawn_err" / "gone-receiver"
    missing_bin.parent.mkdir(parents=True, exist_ok=True)
    missing_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    missing_bin.chmod(0o755)
    h2 = Harness(tmp_path / "spawn_err", server, tools, receiver_cmd=(str(missing_bin),))
    h2.add_channel()

    async def scenario2():
        async with h2:
            missing_bin.unlink()
            server.go_live(live_id="1006")
            await h2.until(lambda: bool(_events(h2, "record_end")), what="실행 실패")

    asyncio.run(scenario2())
    end2 = _events(h2, "record_end")[0]
    assert end2["kind"] == "start_failed" and end2["reason"] == "spawn_failed"
    assert end2["live_id"] == "1006" and end2["exit_reported"] is False and end2["bytes"] == 0
    assert "FileNotFoundError" in end2["msg"] and "No such file" not in end2["msg"]


def test_receiver_refresh_emits_error_type_and_kept(tmp_path, monkeypatch):
    def make(exc, reason="scheduled"):
        emitted = []
        r = Receiver({
            "output": str(tmp_path / "out.part"),
            "master_url": "https://cdn.example/master.m3u8",
            "refresh": {"channel_id": CHANNEL},
            "allowed_hosts": ["cdn.example"],
            "refresh_attempts": 1,
            "refresh_delay": 0.0,
        })
        monkeypatch.setattr(r, "emit", lambda ev, **kw: emitted.append({"event": ev, **kw}))

        def boom(*_a, **_kw):
            raise exc

        monkeypatch.setattr(r.platform, "refresh_stream", boom)
        try:
            assert r._refresh(reason, once=True) is False
        finally:
            r.client.close()
        return emitted[-1]

    ev_mismatch = make(PlaybackIdMismatch("secret detail"), "scheduled")
    assert ev_mismatch == {"event": "refresh", "reason": "scheduled", "ok": False, "kept": True,
                           "error": "playback_id_mismatch", "error_type": "PlaybackIdMismatch"}
    ev_timeout = make(httpx.ReadTimeout("timeout detail"), "scheduled")
    assert ev_timeout == {"event": "refresh", "reason": "scheduled", "ok": False, "kept": True,
                          "error_type": "ReadTimeout"}
    ev_changed = make(BroadcastChanged("changed"), "scheduled")
    assert ev_changed == {"event": "refresh", "reason": "scheduled", "ok": False, "kept": False,
                          "error_type": "BroadcastChanged"}
    ev_http = make(ApiError("boom"), "playlist_http_403")
    assert ev_http == {"event": "refresh", "reason": "playlist_http_403", "ok": False, "kept": False,
                       "error_type": "ApiError"}
    ev_past = make(ApiError("boom"), "past_auth")
    assert ev_past == {"event": "refresh", "reason": "past_auth", "ok": False, "kept": True,
                       "error_type": "ApiError"}


def test_engine_logs_url_refresh_and_segment_token_400(tmp_path, server, tools):
    fake = _write_fake(
        tmp_path / "fake_events.py",
        "import json, sys\n"
        "job = json.loads(sys.stdin.read())\n"
        "open(job['output'], 'wb').write(b'x' * 1024)\n"
        "print(json.dumps({'event': 'refresh', 'reason': 'scheduled', 'ok': True}), flush=True)\n"
        "print(json.dumps({'event': 'refresh', 'reason': 'scheduled', 'ok': False, 'kept': True, "
        "'error_type': 'PlaybackIdMismatch', 'error': 'playback_id_mismatch'}), flush=True)\n"
        "print(json.dumps({'event': 'segment_token_400', 'track': 'video', 'init': True}), flush=True)\n"
        "print(json.dumps({'event': 'segment_token_400', 'track': 'audio', 'init': False}), flush=True)\n"
        "print(json.dumps({'event': 'exit', 'code': 0, 'reason': 'endlist', 'segments': 2, 'audio_segments': 3, 'gaps': 0, "
        "'refreshes': 1, 'segment_token_400': 2, 'segment_4xx': 0, 'segment_5xx': 0, 'segment_gone': 0, 'init_dropped': 0}), flush=True)\n",
    )
    h = Harness(tmp_path, server, tools, receiver_cmd=fake)
    h.add_channel()
    server.go_live(live_id="1007")

    async def scenario():
        async with h:
            await h.until(lambda: bool(_events(h, "record_end")), what="이벤트 로그")

    asyncio.run(scenario())
    refreshes = _events(h, "url_refresh")
    assert refreshes[0]["reason"] == "scheduled" and refreshes[0]["ok"] is True
    assert "kept" not in refreshes[0] and "error_type" not in refreshes[0] and "error_code" not in refreshes[0]
    assert refreshes[1]["reason"] == "scheduled" and refreshes[1]["ok"] is False and refreshes[1]["kept"] is True
    assert refreshes[1]["error_type"] == "PlaybackIdMismatch" and refreshes[1]["error_code"] == "playback_id_mismatch"
    toks = _events(h, "segment_token_400")
    assert [(r["level"], r["track"], r["init"]) for r in toks] == [("INFO", "video", True), ("INFO", "audio", False)]
    assert all(isinstance(r["session_id"], int) for r in toks)
    end = _events(h, "record_end")[0]
    assert end["segments"] == 2 and end["audio_segments"] == 3 and end["segment_token_400"] == 2


def test_live_not_recorded_once_per_broadcast_and_reason(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools, timings=fast_timings(check_interval_override=0.1, idle_poll=0.1))
    h.add_channel()
    server.go_live(live_id="2001")

    async def scenario():
        async with h:
            worker = h.engine.worker(CHANNEL)
            orig, allow, checks = worker.check_live, {"ok": True}, {}
            h.engine.link_allows_recording = lambda: allow["ok"]

            async def wrapped_check(*args, **kwargs):
                res = await orig(*args, **kwargs)
                if res.info and res.info.live_id:
                    checks[res.info.live_id] = checks.get(res.info.live_id, 0) + 1
                    if res.info.live_id == "2004":
                        allow["ok"] = False
                return res

            worker.check_live = wrapped_check

            async def wait_logged_once(live_id: str, reason: str, extra: int = 2):
                await h.until(lambda: any((r.get("live_id"), r.get("reason")) == (live_id, reason) for r in _events(h, "live_not_recorded")), what=f"{live_id} {reason} 로그")
                if extra:
                    target = checks.get(live_id, 0) + extra
                    await h.until(lambda: checks.get(live_id, 0) >= target, what=f"{live_id} 재확인")

            await h.until(h.recording, what="첫 방송 녹화")
            await h.engine.manual_stop(CHANNEL)
            await wait_logged_once("2001", "user_stop")
            # 다음 방송으로 바뀌면 다시 한 번만 기록한다
            server.go_live(live_id="2002")
            await h.until(lambda: h.recording() and h.recording()["live_id"] == "2002", what="다음 방송 녹화")
            await h.engine.manual_stop(CHANNEL)
            await wait_logged_once("2002", "user_stop")
            # 종료 뒤 유예(suppressed)
            h.engine.suppress["2003"] = time.monotonic() + 30.0
            server.go_live(live_id="2003")
            await wait_logged_once("2003", "suppressed")
            # 허브 연결 규칙(link): 방송 확인 직후 막히는 경우
            server.go_live(live_id="2004")
            await wait_logged_once("2004", "link", extra=0)
            await h.until(lambda: h.state(CHANNEL)["state"] == st.STOPPED, what="link 중지 상태")

    asyncio.run(scenario())
    rows = _events(h, "live_not_recorded")
    pairs = [(r["live_id"], r["reason"]) for r in rows]
    assert pairs == [("2001", "user_stop"), ("2002", "user_stop"), ("2003", "suppressed"), ("2004", "link")], rows
    assert all(r["level"] == "INFO" for r in rows)


def test_finalize_exception_and_duration_scan_failed_fields(tmp_path, server, tools, monkeypatch):
    h = Harness(tmp_path, server, tools)
    h.add_channel(auto_record=False)
    part = h.root / "ch1" / "sample.mp4.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"0" * 1024)
    final = h.root / "ch1" / "sample.mp4"
    sid = h.store.create_session(channel_id=CHANNEL, live_id="3001", part_path=str(part), final_path=str(final))

    bad_probe = _script(tmp_path / "ffprobe-fail", "echo bad >&2\nexit 1\n")
    fz = fin.Finalizer(AppConfig(data_dir=tmp_path / "data", record_root=h.root, ffmpeg=tools[0], ffprobe=bad_probe), h.store)

    async def boom(*_a, **_kw):
        raise RuntimeError("secret-path-value")

    async def scenario():
        async with h:
            assert await fz.scan_duration(part, session_id=sid, channel_id=CHANNEL, platform_id="chzzk") is None
            monkeypatch.setattr(h.engine.finalizer, "_finalize", boom)
            assert await h.engine.finalizer.finalize_session(sid) == "failed"

            async def task_boom():
                raise RuntimeError("secret-task-path")

            t = asyncio.create_task(task_boom(), name=f"finalize-{sid}")
            with pytest.raises(RuntimeError):
                await t
            h.engine._finalize_done(t)

    asyncio.run(scenario())
    scan_ev = _events(h, "duration_scan_failed")[0]
    assert (scan_ev["session_id"], scan_ev["channel_id"], scan_ev["platform"]) == (sid, CHANNEL, "chzzk")
    exc_evs = _events(h, "finalize_exception")
    assert len(exc_evs) == 2
    for row in exc_evs:
        assert (row["session_id"], row["channel_id"], row["platform"]) == (sid, CHANNEL, "chzzk")
    assert "secret-task-path" not in json.dumps(exc_evs[1], ensure_ascii=False)
    assert "RuntimeError" in exc_evs[1]["msg"]


def test_malformed_receiver_events_and_log_failure_do_not_stop_recording(tmp_path, server, tools):
    secret = "https://cdn.secret/live?token=SUPERSECRET"
    fake = _write_fake(
        tmp_path / "fake_weird.py",
        "import json, sys\n"
        "job = json.loads(sys.stdin.read())\n"
        "open(job['output'], 'wb').write(b'x' * 1024)\n"
        "for ev in [\n"
        "    {'event': ['unhashable'], 'x': 1},\n"
        f"    {{'event': 'refresh', 'reason': {secret!r}, 'ok': 'yes', 'error': ['bad'], 'error_type': 'bad type', 'kept': 1}},\n"
        "    {'event': 'segment_token_400', 'track': 123, 'init': 'yes'},\n"
        "    {'event': 'gap', 'missing': 'oops'},\n"
        "    {'event': 'progress', 'segments': True, 'gaps': -1, 'refreshes': 'x', 'segment_4xx': 1.5},\n"
        f"    {{'event': 'exit', 'code': 0, 'reason': {secret!r}, 'segments': 'bad'}},\n"
        "]:\n"
        "    print(json.dumps(ev), flush=True)\n",
    )
    h = Harness(tmp_path, server, tools, receiver_cmd=fake)
    h.add_channel()
    server.go_live(live_id="4001")

    class BrokenHandler(logging.Handler):
        def emit(self, record):
            raise RuntimeError("log disk full")

    broken = BrokenHandler()

    async def scenario():
        async with h:
            logging.getLogger("live_recorder.engine").addHandler(broken)
            try:
                await h.until(lambda: bool(h.sessions()) and bool(h.sessions()[0]["ended_at"]), what="이상 사건 종료")
            finally:
                logging.getLogger("live_recorder.engine").removeHandler(broken)

    asyncio.run(scenario())

    text = h.log_text()
    assert "SUPERSECRET" not in text and "cdn.secret" not in text
    assert h.sessions()[0]["exit_code"] == 0
