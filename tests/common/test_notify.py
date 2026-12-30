"""텔레그램 알림. 가짜 서버로만 보낸다. 알림 지연, 알림 로그."""

import asyncio
import dataclasses
import threading
import time
from pathlib import Path

import httpx
import pytest

from live_recorder import notify
from live_recorder.core import secretstore
from live_recorder.core.config import AppConfig, ConfigError, Settings

from conftest import CHANNEL, Harness, fast_timings

TOKEN = "123456:TEST-TOKEN-sentinel"


def texts(server) -> list[str]:
    return [m["text"] for m in server.tg_messages]


def test_events_are_delivered_with_safe_content(harness, server):
    """녹화 시작·종료·마무리 알림. 쿠키·토큰·재생 주소는 들어가지 않는다."""
    harness.add_channel()
    harness.enable_telegram(TOKEN, rewind_seconds=0)
    b = server.go_live(title="알림 방송")

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화")
            await asyncio.sleep(0.6)
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")
            await harness.until(lambda: len(server.tg_messages) >= 3, what="알림 3건")

    asyncio.run(scenario())
    got = texts(server)
    assert any("녹화 시작" in t for t in got) and any("녹화 종료" in t and "녹화 시간" in t for t in got)
    assert any("마무리 완료" in t for t in got)
    for t in got:
        assert "채널: 시험채널" in t
        assert "http" not in t and "hdnts" not in t and "tok" not in t.split("파일:")[0] and TOKEN not in t
    assert any("파일: " in t and "알림 방송 1080p60.mp4" in t for t in got)
    assert all(m["chat_id"] == "-1009999" for m in server.tg_messages)
    assert all(p == f"/tg/bot{TOKEN}/sendMessage" for p in server.tg_paths)


def test_slow_telegram_does_not_delay_recording(harness, server):
    """응답하지 않는 텔레그램 서버. 그동안 녹화 시작과 마무리가 늦어지지 않는다."""
    harness.add_channel()
    harness.enable_telegram(rewind_seconds=0)
    server.tg_hold.clear()  # 응답을 붙잡는다(시험이 끝날 때까지. 30초짜리 지연과 같다)
    b = server.go_live()
    marks = {}

    async def scenario():
        async with harness:
            t0 = time.monotonic()
            await harness.until(harness.recording, timeout=5, what="알림이 막혀도 녹화 시작")
            marks["start"] = time.monotonic() - t0
            await asyncio.sleep(0.5)
            assert len(server.tg_paths) >= 1 and server.tg_messages == []  # 첫 알림이 붙잡혀 있다
            b.end()
            t1 = time.monotonic()
            await harness.until(lambda: harness.finalized(1), timeout=8, what="알림이 막혀도 마무리")
            marks["finalize"] = time.monotonic() - t1
            # 마무리는 세션을 먼저 적고 알림을 그 뒤에 넣는다. 마무리 알림이 대기열에 들어올 때까지 기다린다
            await harness.until(lambda: any(m.event == "finalize_done" for m in harness.engine.notifier._queue._queue),
                                timeout=5, what="마무리 알림이 대기열에 들어옴")
            marks["queued"] = harness.engine.notifier._queue.qsize()
            t2 = time.monotonic()
        marks["stop"] = time.monotonic() - t2

    asyncio.run(scenario())
    assert marks["start"] < 3.0 and marks["finalize"] < 6.0, marks
    assert marks["queued"] >= 1  # 뒤따르는 알림은 대기열에서 기다린다
    assert marks["stop"] < 8.0, marks  # 종료도 전송을 기다리지 않는다
    assert harness.sessions()[0]["finalize_status"] == "done"


def test_failed_send_is_logged_without_token(harness, server, monkeypatch):
    """전송 실패는 로그에 남고, 로그에 토큰이 든 주소가 없다."""
    harness.add_channel()
    harness.enable_telegram(TOKEN, rewind_seconds=0)
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0, 0, 0, 0))
    server.tg_status = 500
    b = server.go_live()

    async def scenario():
        async with harness:
            await harness.until(harness.recording, what="녹화")
            await harness.until(lambda: harness.engine.notifier.failed >= 1, what="전송 실패")
            # 연결조차 안 되는 경우
            harness.engine.notifier.cfg = dataclasses.replace(harness.cfg, telegram_api_base="http://127.0.0.1:9/tg")
            ok, detail = await harness.engine.notifier.send_test()
            assert not ok and TOKEN not in detail and "127.0.0.1" not in detail
            b.end()
            await harness.until(lambda: harness.finalized(1), what="마무리")
            await harness.until(lambda: harness.engine.notifier.failed >= 2, what="두 번째 실패")

    asyncio.run(scenario())
    log = harness.log_text()
    assert '"event": "notify_failed"' in log and "HTTP 500" in log
    assert TOKEN not in log and "TEST-TOKEN" not in log and "/bot" not in log and "sendMessage" not in log
    for path in harness.data.rglob("*"):
        if path.is_file() and path != harness.cfg.telegram_path:
            assert TOKEN.encode() not in path.read_bytes(), path
    assert oct(harness.cfg.telegram_path.stat().st_mode & 0o777) == "0o600"


def test_switches_and_dedupe(tmp_path, server):
    """이벤트마다 켜고 끌 수 있고, 같은 이벤트·같은 채널은 정한 시간 안에 다시 보내지 않는다."""
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base=server.base + "/tg", allow_http=True)
    secretstore.telegram_save(cfg.telegram_path, TOKEN, "1")

    async def scenario():
        n = notify.Notifier(cfg)
        n.start()
        on = Settings(notify_enabled=True, notify_dedupe_seconds=300)
        assert n.notify(on, "record_start", "ch1", "채널1") is True
        assert n.notify(on, "record_start", "ch1", "채널1") is False  # 중복 억제
        assert n.notify(on, "record_start", "ch2", "채널2") is True  # 다른 채널
        assert n.notify(on, "record_end", "ch1", "채널1") is True  # 다른 이벤트
        assert n.notify(Settings(notify_enabled=True, notify_dedupe_seconds=0), "record_start", "ch1", "채널1") is True  # 0이면 끔
        assert n.notify(Settings(notify_enabled=False), "start_failed", "ch3", "x") is False  # 전체 끔
        assert n.notify(Settings(notify_enabled=True, notify_start_failed=False), "start_failed", "ch3", "x") is False
        assert n.notify(on, "no_such_event", "ch3", "x") is False
        for _ in range(100):
            if len(server.tg_messages) >= 4:
                break
            await asyncio.sleep(0.05)
        # 테스트 전송은 스위치와 중복 억제를 무시한다
        for _ in range(2):
            ok, detail = await n.send_test()
            assert ok, detail
        await n.stop()

    asyncio.run(scenario())
    assert len(server.tg_messages) == 6
    assert sum("테스트 알림" in t for t in texts(server)) == 2


def test_enable_requires_token_and_chat_id(tmp_path, server, tools):
    """사용을 켰는데 둘 중 하나가 비면 저장을 거부한다."""
    h = Harness(tmp_path, server, tools)
    with pytest.raises(ConfigError):
        h.store.set_settings({"notify_enabled": True})
    secretstore.telegram_save(h.cfg.telegram_path, TOKEN, None)
    with pytest.raises(ConfigError):
        h.store.set_settings({"notify_enabled": True})
    assert h.store.get_settings().notify_enabled is False
    secretstore.telegram_save(h.cfg.telegram_path, None, "42")
    assert h.store.set_settings({"notify_enabled": True}).notify_enabled is True
    with pytest.raises(ValueError):
        secretstore.telegram_save(h.cfg.telegram_path, "bad/../token", None)


def test_only_telegram_host_is_contacted(tmp_path, server):
    """알림은 정해진 호스트로만 보낸다."""
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base=server.base + "/tg", allow_http=False)
    secretstore.telegram_save(cfg.telegram_path, TOKEN, "1")

    async def scenario():
        out = []
        for base in (server.base + "/tg", "https://evil.example", "http://api.telegram.org"):
            n = notify.Notifier(dataclasses.replace(cfg, telegram_api_base=base))
            n.start()
            out.append(await n.send_test())
            await n.stop()
        return out

    results = asyncio.run(scenario())
    assert all(not ok and "허용하지 않는" in detail for ok, detail in results)
    assert server.tg_paths == []


def test_failures_notify(tmp_path, server, tools):
    """시작 실패, 지원하지 않는 형식, 타임머신 전환, 디스크 부족, 연속 실패, 마무리 실패."""
    free = {"bytes": 1000}
    fake_ffmpeg = tmp_path / "ffmpeg-fail"
    fake_ffmpeg.write_text('#!/bin/sh\ncase "$1" in -version) echo ffmpeg fake; exit 0;; esac\nexit 1\n')
    fake_ffmpeg.chmod(0o755)
    h = Harness(tmp_path, server, tools, disk_free=lambda p: free["bytes"], ffmpeg=str(fake_ffmpeg))
    h.add_channel()
    h.enable_telegram(rewind_seconds=0, notify_dedupe_seconds=0)
    b = server.go_live()

    async def scenario():
        async with h:
            await h.until(lambda: any("디스크 부족" in t for t in texts(server)), what="디스크 부족 알림")
            free["bytes"] = 10**12
            server.encrypted = True
            await h.until(lambda: any("녹화 시작 실패" in t and "지원하지 않는 스트림 형식" in t for t in texts(server)),
                          what="지원하지 않는 형식 알림")
            await h.until(lambda: any("연속 실패 3회" in t for t in texts(server)), what="연속 실패 알림")
            server.encrypted = False
            server.tm_fail = True
            await h.until(lambda: any("타임머신 실패" in t for t in texts(server)), what="타임머신 전환 알림")
            await h.until(h.recording, what="일반 수신 녹화")
            await asyncio.sleep(0.5)
            b.end()
            await h.until(lambda: any("마무리 실패" in t and "원본 보존" in t for t in texts(server)), what="마무리 실패 알림")

    asyncio.run(scenario())
    assert not any("http://" in t or "hdnts" in t for t in texts(server))


# ---- 확장 알림 ----
def test_build_ext_text_trims_title_control_chars_and_length():
    """첫 줄은 [프로그램 이름] 제목(80자), 제어 문자는 빼고 줄바꿈은 남기며 3500자에서 자른다."""
    from live_recorder import PROGRAM_NAME

    assert notify.build_ext_text("제목", "") == f"[{PROGRAM_NAME}] 제목"
    assert notify.build_ext_text("제\x00목\t", "가\r\n나\x7f\x1b") == f"[{PROGRAM_NAME}] 제목\n가\n나"
    head = notify.build_ext_text("ㄱ" * 200, "").split("] ", 1)[1]
    assert head == "ㄱ" * notify.EXT_TITLE_MAX
    text = notify.build_ext_text("제목", "x" * 5000)
    assert len(text) == notify.EXT_TEXT_MAX and text.endswith("…")
    assert len(notify.build_ext_text("제목", "x" * 100)) < notify.EXT_TEXT_MAX


def _ext_notifier(tmp_path) -> notify.Notifier:
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base="http://127.0.0.1:9/tg", allow_http=True)
    return notify.Notifier(cfg)


ON = Settings(notify_enabled=True)


def test_notify_ext_before_start_is_off_and_leaves_no_dedupe(tmp_path):
    """시작 전·멈춘 뒤에는 off이고, 그 부름이 억제 시각을 남기지 않는다."""
    n = _ext_notifier(tmp_path)
    assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 60) == "off"
    assert n.notify_ext(Settings(notify_enabled=False), "ext1", "제목") == "off"
    assert n._ext_last == {}

    async def scenario():
        n._loop = asyncio.get_running_loop()  # 보내는 작업 없이 대기열만 본다
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 60) == "queued"
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 60) == "repeat"
        assert n.notify_ext(ON, "ext2", "제목", "본문", "k", 60) == "queued"  # 확장이 다르면 다른 키
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k2", 60) == "queued"
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 0) == "queued"  # 0이면 억제하지 않는다
        for bad in (-1, 86401, True, 1.5, "60"):
            assert n.notify_ext(ON, "ext1", "제목", "본문", "k", bad) == "error"
        msgs = [n._queue.get_nowait() for _ in range(n._queue.qsize())]
        assert [m.event for m in msgs] == ["ext:ext1", "ext:ext2", "ext:ext1", "ext:ext1"]
        assert msgs[0].ext_key == ("ext1", "k") and msgs[-1].ext_key is None

    asyncio.run(scenario())


def test_notify_ext_respects_core_share_of_the_queue(tmp_path):
    """대기열이 절반 넘게 차 있으면 full이고 억제 시각을 남기지 않는다. 중심부 알림은 그래도 들어간다."""
    n = _ext_notifier(tmp_path)

    async def scenario():
        n._loop = asyncio.get_running_loop()
        for i in range(notify.EXT_QUEUE_SHARE):
            n._queue.put_nowait(notify.Message("record_start", f"중심부 {i}"))
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 60) == "full"
        assert n._ext_last == {} and not n._ext_sent["ext1"]
        assert n.notify(Settings(notify_enabled=True, notify_record_start=True), "record_start", "ch", "채널") is True
        while not n._queue.empty():
            n._queue.get_nowait()
        assert n.notify_ext(ON, "ext1", "제목", "본문", "k", 60) == "queued"  # 앞선 full이 억제를 걸지 않았다

    asyncio.run(scenario())


def test_put_ext_reverts_dedupe_when_the_queue_is_full(tmp_path):
    """다른 스레드에서 넣으려다 대기열이 가득 차면 억제 시각을 되돌린다(다음 같은 key가 막히지 않게)."""
    n = _ext_notifier(tmp_path)
    while not n._queue.full():
        n._queue.put_nowait(notify.Message("record_start", "x"))
    msg = notify.Message("ext:ext1", "x", ext_key=("ext1", "k"))
    n._ext_last[("ext1", "k")] = msg.queued_at
    n._ext_last[("ext1", "other")] = time.monotonic()
    assert n._put_ext(msg) == "full"
    assert ("ext1", "k") not in n._ext_last and ("ext1", "other") in n._ext_last
    n._ext_last[("ext1", "k")] = msg.queued_at + 1
    assert n._put_ext(msg) == "full"
    assert n._ext_last[("ext1", "k")] == msg.queued_at + 1
    assert n._put_ext(notify.Message("ext:ext1", "x")) == "full"  # 억제 없는 알림도 예외 없이 full


def test_notify_ext_from_another_thread_reaches_the_loop(tmp_path):
    """다른 스레드에서 부르면 루프에 넘겨 넣는다(asyncio.Queue는 스레드 안전하지 않다)."""
    n = _ext_notifier(tmp_path)

    async def scenario():
        n._loop = asyncio.get_running_loop()
        out = []
        t = threading.Thread(target=lambda: out.append(n.notify_ext(ON, "ext1", "스레드", "본문")))
        t.start()
        await asyncio.to_thread(t.join, 5)
        assert out == ["queued"]
        msg = await asyncio.wait_for(n._queue.get(), 2)
        assert msg.text.endswith("스레드\n본문")

    asyncio.run(scenario())


def test_notify_ext_rate_windows(tmp_path, monkeypatch, caplog):
    """확장 하나는 600초에 20건, 3600초에 60건까지. 넘으면 limited이고 창마다 로그를 한 번 남긴다."""
    clock = [1000.0]
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock[0])
    n = _ext_notifier(tmp_path)

    async def scenario():
        n._loop = asyncio.get_running_loop()
        got = []
        for _ in range(21):
            got.append(n.notify_ext(ON, "ext1", "제목"))
        assert got == ["queued"] * 20 + ["limited"]
        assert n.notify_ext(ON, "ext2", "제목") == "queued"  # 다른 확장은 따로 센다
        assert n.notify_ext(ON, "ext1", "제목") == "limited"
        assert n.ext_limited["ext1"] == 2
        limited_logs = [r for r in caplog.records if getattr(r, "event", "") == "notify_limited"]
        assert len(limited_logs) == 1  # 같은 창에서는 한 번만
        # 10분이 지나면 다시 20건. 3600초 창(60건)이 다음 한계다
        for step in (1, 2):
            clock[0] += 600
            got = [n.notify_ext(ON, "ext1", "제목") for _ in range(21)]
            assert got == ["queued"] * 20 + ["limited"], (step, got)
        clock[0] += 600  # 1800초: 60건을 이미 보냈다(1시간 창)
        assert n.notify_ext(ON, "ext1", "제목") == "limited"
        clock[0] += 1800  # 첫 20건이 1시간 밖으로 나갔다
        assert n.notify_ext(ON, "ext1", "제목") == "queued"
        while not n._queue.empty():
            n._queue.get_nowait()

    asyncio.run(scenario())


@pytest.mark.parametrize(("responses", "waits", "ok", "old"), [
    ([httpx.ConnectError, 200], [2], True, False),
    ([httpx.ConnectTimeout, httpx.PoolTimeout, 200], [2, 5], True, False),
    ([503, 200], [2], True, False),
    ([(429, 7), (429, 99), 200], [7, 60], True, False),
    ([(429, "7"), 200], [2], True, False),
    ([400], [], False, False),
    ([httpx.ReadTimeout, httpx.ReadTimeout], [2], False, False),
    ([503], [], False, True),
])
def test_queue_retry_results(tmp_path, monkeypatch, caplog, responses, waits, ok, old):
    n = _ext_notifier(tmp_path)
    secretstore.telegram_save(n.cfg.telegram_path, TOKEN, "-1009999")
    remaining = iter(responses)
    calls, slept = [], []

    async def fake_request(*args, **kwargs):
        outcome = next(remaining)
        calls.append(outcome)
        if isinstance(outcome, type):
            raise outcome(f"https://example.invalid/bot{TOKEN}/sendMessage")
        if isinstance(outcome, tuple):
            status, seconds = outcome
            return httpx.Response(status, json={"parameters": {"retry_after": seconds}})
        return httpx.Response(outcome)

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(notify.httpread, "aget", fake_request)
    monkeypatch.setattr(notify.asyncio, "sleep", fake_sleep)
    caplog.set_level("INFO", logger=notify.log.name)

    async def scenario():
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        results = []

        def callback(result):
            results.append((result, threading.get_ident()))
            if len(results) == 1:
                loop.call_soon_threadsafe(done.set_result, None)

        n.start()
        try:
            assert n.notify_ext(ON, "ext1", "제목", key="k", dedupe_seconds=60, on_result=callback) == "queued"
            if old:
                msg = n._queue.get_nowait()
                n._queue.put_nowait(dataclasses.replace(msg, queued_at=msg.queued_at - 121))
            await asyncio.wait_for(done, 2)
            assert results == [("sent" if ok else "failed", results[0][1])]
            assert results[0][1] != threading.get_ident()
            assert (n.sent, n.failed) == (int(ok), int(not ok))
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert calls == responses
    assert slept == waits
    assert TOKEN not in caplog.text and "example.invalid" not in caplog.text
    events = [getattr(record, "event", None) for record in caplog.records]
    assert events.count("notify_retry") == len(waits)
    assert events.count("notify_failed") == int(not ok)


def test_final_failure_releases_both_dedupe_keys(tmp_path, monkeypatch):
    n = _ext_notifier(tmp_path)
    settings = Settings(notify_enabled=True, notify_record_start=True, notify_dedupe_seconds=60)

    async def fail(*args):
        return notify.SendResult(False, "HTTP 400")

    monkeypatch.setattr(n, "_send_once", fail)

    async def scenario():
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        n.start()
        try:
            assert n.notify(settings, "record_start", "ch")
            assert n.notify_ext(settings, "ext1", "제목", key="k", dedupe_seconds=60,
                                on_result=lambda res: loop.call_soon_threadsafe(done.set_result, res)) == "queued"
            assert await asyncio.wait_for(done, 2) == "failed"
            assert n.notify(settings, "record_start", "ch")
            assert n.notify_ext(settings, "ext1", "제목", key="k", dedupe_seconds=60) == "queued"
        finally:
            await n.stop()

    asyncio.run(scenario())


def test_late_full_reports_once_but_immediate_full_does_not(tmp_path):
    n = _ext_notifier(tmp_path)

    async def scenario():
        loop = asyncio.get_running_loop()
        n._loop = loop
        done = loop.create_future()
        accepted, results = [], []

        def callback(ok):
            results.append((ok, threading.get_ident()))
            if len(results) == 1:
                loop.call_soon_threadsafe(done.set_result, None)

        thread = threading.Thread(target=lambda: accepted.append(
            n.notify_ext(ON, "ext1", "제목", key="k", dedupe_seconds=60, on_result=callback)))
        thread.start()
        thread.join(2)
        assert accepted == ["queued"]
        while not n._queue.full():
            n._queue.put_nowait(notify.Message("record_start", "x"))
        assert n.notify_ext(ON, "ext1", "제목", on_result=callback) == "full"
        await asyncio.wait_for(done, 2)
        assert results == [("failed", results[0][1])] and results[0][1] != threading.get_ident()
        assert not n._ext_last

    asyncio.run(scenario())


def test_stop_discards_pending_results(tmp_path, monkeypatch):
    n = _ext_notifier(tmp_path)
    results = []

    async def scenario():
        started = asyncio.Event()

        async def pending(*args):
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(n, "_send_once", pending)
        n.start()
        assert n.notify_ext(ON, "ext1", "전송 중", on_result=results.append) == "queued"
        assert n.notify_ext(ON, "ext1", "대기 중", on_result=results.append) == "queued"
        await asyncio.wait_for(started.wait(), 2)
        await n.stop()
        assert n._queue.empty()

    asyncio.run(scenario())
    assert results == []


@pytest.mark.parametrize(("raw", "label"), [
    (None, ""),
    ("시험-표시", "시험-표시"),
    ("가" * 25, "가" * 20),
    ("  시험\n-\r표시\x1b\t  ", "시험-표시"),
    ("\r\n\t  ", ""),
])
def test_notify_label_in_all_messages(tmp_path, monkeypatch, raw, label):
    if raw is None:
        monkeypatch.delenv("LIVE_RECORDER_NOTIFY_LABEL", raising=False)
    else:
        monkeypatch.setenv("LIVE_RECORDER_NOTIFY_LABEL", raw)
    cfg = AppConfig.from_env(data_dir=str(tmp_path), record_root=str(tmp_path))
    n = notify.Notifier(cfg)
    monkeypatch.setattr(n, "_target", lambda: (TOKEN, "1", None))
    sent = []

    async def fake_request(*args, **kwargs):
        sent.append(kwargs["json"]["text"])
        return httpx.Response(200)

    monkeypatch.setattr(notify.httpread, "aget", fake_request)

    async def scenario():
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        n.start()
        try:
            assert n.notify(Settings(notify_enabled=True, notify_record_start=True), "record_start", "ch")
            assert n.notify_ext(ON, "ext1", "제목", "본문",
                                on_result=lambda res: loop.call_soon_threadsafe(done.set_result, res)) == "queued"
            assert await asyncio.wait_for(done, 2) == "sent"
            assert (await n.send_test())[0]
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert cfg.notify_label == label
    head = f"[VOD Recorder · {label}]" if label else "[VOD Recorder]"
    assert sent == [f"{head} 녹화 시작", f"{head} 제목\n본문", f"{head} 테스트 알림\n알림 설정이 동작합니다"]


def test_worker_survives_unreadable_settings_file(tmp_path, monkeypatch, caplog):
    """비밀 파일을 읽지 못해도 대기열 작업이 끝나지 않고, 다시 읽히면 그 알림부터 나간다."""
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0, 0))
    n, reads, sent = _ext_notifier(tmp_path), [], []

    def target():
        reads.append(1)
        if len(reads) <= 4:  # 첫 알림은 끝내 실패(3번), 다음 알림은 두 번째 시도에 성공
            raise ValueError("깨진 파일 /secret/path")
        return TOKEN, "1", None

    async def request(client, url, limit, method="GET", json=None):
        sent.append(json["text"])
        return httpx.Response(200)

    monkeypatch.setattr(n, "_target", target)
    monkeypatch.setattr(notify.httpread, "aget", request)

    async def main():
        n.start()
        assert n.notify_ext(Settings(notify_enabled=True), "x", "하나") == "queued"
        assert n.notify_ext(Settings(notify_enabled=True), "x", "둘") == "queued"
        for _ in range(200):
            if n.sent:
                break
            await asyncio.sleep(0.01)
        assert not n._task.done()
        await n.stop()

    with caplog.at_level("INFO"):
        asyncio.run(main())
    assert n.failed == 1 and n.sent == 1 and [t.splitlines()[0] for t in sent] == ["[VOD Recorder] 둘"]
    assert "내부 오류 ValueError" in caplog.text and "/secret/path" not in caplog.text
