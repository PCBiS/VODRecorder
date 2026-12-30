"""텔레그램 수신처를 바꾼 뒤 1분 쉬기.

시각은 가짜다. 알림기의 `asyncio.sleep`은 시계를 `advance`로 밀어야 깨어난다. 텔레그램은 가짜 요청 함수다.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from live_recorder import notify
from live_recorder.core import secretstore
from live_recorder.core.config import AppConfig, Settings
from test_hub_web import SITE, Site

OLD, NEW = "111:OLD-TOKEN-sentinel", "222:NEW-TOKEN-sentinel"
OLD_CHAT, NEW_CHAT = "-100111000", "-100222000"
SETTINGS = Settings(notify_enabled=True, notify_record_start=True, notify_record_end=True, notify_dedupe_seconds=300)
real_sleep = asyncio.sleep


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.naps: list[tuple[float, asyncio.Future]] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        nap = asyncio.get_running_loop().create_future()
        self.naps.append((self.now + delay, nap))
        await nap

    async def advance(self, seconds: float) -> None:
        await settle()
        self.now += seconds
        for due, nap in self.naps:
            if due <= self.now and not nap.done():
                nap.set_result(None)
        await settle()


async def settle() -> None:
    for _ in range(30):
        await real_sleep(0.002)


class Telegram:
    """보낸 글을 (토큰, chat_id, 첫 줄)로 적는다. `replies`에 상태를 넣어 두면 차례로 쓴다."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.replies: list[int] = []
        self.hold: asyncio.Event | None = None

    async def request(self, client, url, limit, method="GET", json=None) -> httpx.Response:
        token = url.split("/bot", 1)[1].split("/", 1)[0]
        self.sent.append((token, json["chat_id"], json["text"].splitlines()[0]))
        if self.hold is not None:
            await self.hold.wait()
        return httpx.Response(self.replies.pop(0) if self.replies else 200)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    # `time.monotonic`을 통째로 바꾸면 이벤트 루프의 타이머도 멈춘다. 알림기가 보는 `time`만 바꾼다
    monkeypatch.setattr(notify, "time", SimpleNamespace(monotonic=c.monotonic))
    monkeypatch.setattr(notify.asyncio, "sleep", c.sleep)
    return c


@pytest.fixture
def tg(monkeypatch):
    t = Telegram()
    monkeypatch.setattr(notify.httpread, "aget", t.request)
    return t


def _notifier(tmp_path, token: str | None = OLD, chat: str | None = OLD_CHAT) -> notify.Notifier:
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base="http://127.0.0.1:9/tg", allow_http=True)
    if token or chat:
        secretstore.telegram_save(cfg.telegram_path, token, chat)
    return notify.Notifier(cfg)


def _save(n, token: str | None = None, chat: str | None = None) -> None:
    """저장 경로가 하는 일: 저장하고 알림기에 앞뒤 값을 넘긴다."""
    before = secretstore.telegram_load(n.cfg.telegram_path)
    after = secretstore.telegram_save(n.cfg.telegram_path, token, chat)
    n.target_saved(before, after)


def _results(loop):
    got: list[tuple[str, str]] = []

    def on(name):
        return lambda result: loop.call_soon_threadsafe(got.append, (name, result))

    return got, on


def _titles(tg) -> list[str]:
    return [t for _, _, t in tg.sent]


def test_retry_waiting_and_queued_are_dropped_and_dedupe_released(tmp_path, clock, tg, caplog):
    n = _notifier(tmp_path)
    tg.replies = [503]

    async def scenario():
        got, on = _results(asyncio.get_running_loop())
        n.start()
        try:
            assert n.notify_ext(SETTINGS, "x", "재시도", key="a", dedupe_seconds=600, on_result=on("a")) == "queued"
            assert n.notify_ext(SETTINGS, "x", "대기", key="b", dedupe_seconds=600, on_result=on("b")) == "queued"
            assert n.notify(SETTINGS, "record_start", "ch")
            await settle()
            assert len(tg.sent) == 1 and clock.naps  # 첫 알림이 재시도를 기다린다

            caplog.set_level(logging.INFO, logger="live_recorder")
            _save(n, NEW, NEW_CHAT)
            await settle()
            # 쉬는 시간이 다 되기 전에도 버린 알림의 결과와 억제 해제는 바로다
            assert sorted(got) == [("a", "failed"), ("b", "failed")]
            assert n.failed == 3 and n._queue.empty()
            assert not n._ext_last and not n._last
            await clock.advance(200)
            assert _titles(tg) == ["[VOD Recorder] 재시도"]  # 버린 알림은 어느 쪽으로도 다시 가지 않는다
        finally:
            await n.stop()

    asyncio.run(scenario())
    lines = [r for r in caplog.records if getattr(r, "event", "") == "notify_target_changed"]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    assert (lines[0].quiet_seconds, lines[0].count) == (60, 3)
    assert not [r for r in caplog.records if getattr(r, "event", "") == "notify_failed"]
    for secret in (OLD, NEW, OLD_CHAT, NEW_CHAT):
        assert secret not in caplog.text and all(secret not in str(v) for r in lines for v in r.__dict__.values())


def test_new_notices_wait_sixty_seconds_then_go_in_order_with_full_retries(tmp_path, clock, tg):
    n = _notifier(tmp_path)

    async def scenario():
        n.start()
        try:
            _save(n, chat=NEW_CHAT)
            await settle()
            assert n.notify(SETTINGS, "record_start", "ch")
            assert n.notify(SETTINGS, "record_end", "ch")
            await clock.advance(59)
            assert tg.sent == []
            # 늦어서가 아니라 쉬느라 나이를 먹은 알림은 재시도 몫이 줄지 않는다(RETRY_MAX_AGE)
            tg.replies = [429]
            await clock.advance(1)
            assert _titles(tg) == ["[VOD Recorder] 녹화 시작"]
            for _ in range(4):
                await clock.advance(30)
            assert _titles(tg) == ["[VOD Recorder] 녹화 시작"] * 2 + ["[VOD Recorder] 녹화 종료"]
            assert {(t, c) for t, c, _ in tg.sent} == {(OLD, NEW_CHAT)}
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert (n.sent, n.failed) == (2, 0)


def test_notice_older_than_retry_age_at_the_end_of_the_rest_still_retries(tmp_path, clock, tg, monkeypatch):
    monkeypatch.setattr(notify, "TARGET_QUIET", 200)
    n = _notifier(tmp_path)
    tg.replies = [503]

    async def scenario():
        n.start()
        try:
            _save(n, NEW)
            await settle()
            assert n.notify(SETTINGS, "record_start", "ch")
            await clock.advance(200)
            await clock.advance(2)
            assert len(tg.sent) == 2
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert (n.sent, n.failed) == (1, 0)


def test_second_change_drops_what_waited_and_rests_again(tmp_path, clock, tg):
    n = _notifier(tmp_path)

    async def scenario():
        got, on = _results(asyncio.get_running_loop())
        n.start()
        try:
            _save(n, chat=NEW_CHAT)
            await settle()
            n.notify_ext(SETTINGS, "x", "하나", on_result=on("1"))
            await clock.advance(30)
            _save(n, NEW)
            await settle()
            assert got == [("1", "failed")]
            n.notify_ext(SETTINGS, "x", "둘", on_result=on("2"))
            await clock.advance(59)
            assert tg.sent == []
            await clock.advance(1)
            assert tg.sent == [(NEW, NEW_CHAT, "[VOD Recorder] 둘")]
        finally:
            await n.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(("status", "sent", "failed"), [(503, 0, 1), (200, 1, 0)])
def test_request_already_sent_finishes_but_is_not_retried(tmp_path, clock, tg, status, sent, failed):
    n = _notifier(tmp_path)
    tg.replies = [status]

    async def scenario():
        tg.hold = asyncio.Event()
        n.start()
        try:
            assert n.notify(SETTINGS, "record_start", "ch")
            await settle()
            assert len(tg.sent) == 1
            _save(n, NEW)
            await settle()
            assert (n.sent, n.failed) == (0, 0)
            tg.hold.set()
            await clock.advance(200)
            assert len(tg.sent) == 1
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert (n.sent, n.failed) == (sent, failed)


@pytest.mark.parametrize(("start", "saves", "rests"), [
    ((OLD, OLD_CHAT), [(OLD, OLD_CHAT)], False),                         # 같은 값
    ((OLD, OLD_CHAT), [(f" {OLD} ", None)], False),                      # 앞뒤 공백만 다른 같은 값
    ((None, None), [(OLD, OLD_CHAT)], False),                            # 첫 설정
    ((None, None), [(OLD, None), (None, OLD_CHAT)], False),              # 하나씩 넣는 첫 설정
    ((OLD, OLD_CHAT), [("", None)], False),                              # 지우기만
    ((OLD, OLD_CHAT), [("", None), (OLD, None)], False),                 # 지운 뒤 같은 값
    ((OLD, OLD_CHAT), [("", None), (NEW, None)], True),                  # 지운 뒤 다른 값
    ((OLD, OLD_CHAT), [("", ""), (None, OLD_CHAT), (NEW, None)], True),
    ((OLD, OLD_CHAT), [(None, NEW_CHAT)], True),
])
def test_only_a_real_change_rests(tmp_path, clock, tg, caplog, start, saves, rests):
    n = _notifier(tmp_path, *start)

    async def scenario():
        n.start()
        try:
            caplog.set_level(logging.INFO, logger="live_recorder")
            for token, chat in saves:
                _save(n, token, chat)
                await settle()
            if not secretstore.telegram_load(n.cfg.telegram_path):
                return
            assert n.notify_ext(SETTINGS, "x", "하나") == "queued"
            await settle()
            complete = len(secretstore.telegram_load(n.cfg.telegram_path)) == 2
            if complete:
                assert bool(tg.sent) is not rests
        finally:
            await n.stop()

    asyncio.run(scenario())
    assert any(getattr(r, "event", "") == "notify_target_changed" for r in caplog.records) is rests


def test_test_send_and_stop_do_not_wait(tmp_path, clock, tg):
    n = _notifier(tmp_path)

    async def scenario():
        got, on = _results(asyncio.get_running_loop())
        n.start()
        _save(n, NEW)
        await settle()
        n.notify_ext(SETTINGS, "x", "하나", on_result=on("1"))
        await settle()
        assert (await n.send_test())[0]
        assert _titles(tg) == ["[VOD Recorder] 테스트 알림"]
        await asyncio.wait_for(n.stop(), 2)
        await settle()
        assert got == []  # 멈추면서 버린 알림에는 결과를 넘기지 않는다
        assert all(nap.done() for _, nap in clock.naps)

    asyncio.run(scenario())


def test_saving_from_a_worker_thread_reaches_the_loop(tmp_path, clock, tg):
    n = _notifier(tmp_path)

    async def scenario():
        n.start()
        try:
            thread = threading.Thread(target=_save, args=(n, NEW))
            thread.start()
            thread.join(5)
            await settle()
            assert n.notify(SETTINGS, "record_start", "ch")
            await settle()
            assert tg.sent == []
        finally:
            await n.stop()

    asyncio.run(scenario())


# ---- 저장 경로 ----
def test_web_save_route_drops_waiting_notice(tmp_path, server, tools, monkeypatch):
    """화면에서 chat_id를 바꾸면 재시도를 기다리던 알림이 새 대화로 가지 않는다."""
    from test_web import Web

    monkeypatch.setattr(notify, "RETRY_DELAYS", (1,))
    server.tg_status = 503
    with Web(tmp_path, server, tools) as site:
        site.login()
        assert site.call("PUT", "/api/notify/secret", json={"bot_token": OLD, "chat_id": OLD_CHAT}).status_code == 200
        notifier = site.app.state.engine.notifier
        assert site.on_loop(lambda: notifier.notify(SETTINGS, "record_start", "ch"))
        site.wait(lambda: len(server.tg_paths) == 1, what="첫 시도")
        assert site.call("PUT", "/api/notify/secret", json={"chat_id": NEW_CHAT}).status_code == 200
        server.tg_status = 200
        time.sleep(1.5)
        assert server.tg_messages == [] and len(server.tg_paths) == 1
        assert notifier.failed == 1


# ---- 허브 ----
@pytest.fixture
def hub(tmp_path, monkeypatch):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    from live_recorder.hub.notify import HubNotifier

    now = [1_700_000_000.0]
    s = Site(tmp_path)
    s.cfg = type(s.cfg)(**{**s.cfg.__dict__, "telegram_api_base": "http://127.0.0.1:9/tg", "allow_http": True})
    s.ctx.cfg = s.cfg
    tg = Telegram()
    s.ctx.notifier = HubNotifier(s.cfg, s.store, s.receiver, clock=lambda: now[0], request_fn=tg.request)
    s.cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    secretstore.telegram_save(s.cfg.telegram_path, OLD, OLD_CHAT)
    s.store.set_settings({"notify_enabled": True, "notify_dedupe_seconds": 300}, telegram_path=s.cfg.telegram_path)
    yield s, s.ctx.notifier, tg, now
    s.store.close()


def _notice(now, notice_id: str, *, remaining_ms: int = 120_000, event: str = "record_start", channel: str = "ch1"):
    return {"notice_id": notice_id, "event": event, "channel_id": channel, "title": notice_id, "body": "",
            "remaining_ms": remaining_ms, "age_ms": 0, "expires_at": int(now[0] + remaining_ms / 1000)}


def _outcomes(notifier, *ids) -> list[str]:
    return [notifier.outcome("chzzk", {"notice_id": i})["outcome"] for i in ids]


def _drain(notifier) -> None:
    async def run():
        while await notifier.process_one():
            pass

    asyncio.run(run())


def test_hub_drops_pending_and_retry_waiting_then_rests(hub, caplog):
    s, notifier, tg, now = hub
    tg.replies = [503]
    assert notifier.accept("chzzk", _notice(now, "retry"))["result"] == "queued"
    assert notifier.accept("chzzk", _notice(now, "queued", channel="ch2"))["result"] == "queued"
    asyncio.run(notifier.process_one())
    assert len(tg.sent) == 1 and _outcomes(notifier, "retry", "queued") == ["pending", "pending"]

    caplog.set_level(logging.INFO, logger="live_recorder")
    _save(notifier, NEW, NEW_CHAT)
    assert _outcomes(notifier, "retry", "queued") == ["failed", "failed"]
    assert notifier.failed == 2
    line, = [r for r in caplog.records if getattr(r, "event", "") == "notify_target_changed"]
    assert (line.levelno, line.quiet_seconds, line.count) == (logging.INFO, 60, 2)
    assert not any(x in caplog.text for x in (OLD, NEW, OLD_CHAT, NEW_CHAT))

    # 억제가 풀려 같은 사건·채널을 다시 받는다. 첫 전송 전 만료가 쉬는 시간 안이어도 버리지 않는다
    assert notifier.accept("chzzk", _notice(now, "after", remaining_ms=20_000))["result"] == "queued"
    now[0] += 59
    _drain(notifier)
    assert len(tg.sent) == 1
    now[0] += 1
    _drain(notifier)
    assert tg.sent[1][:2] == (NEW, NEW_CHAT) and _outcomes(notifier, "after") == ["sent"]


def test_hub_expired_on_arrival_stays_expired_during_rest(hub):
    s, notifier, tg, now = hub
    _save(notifier, NEW)
    assert notifier.accept("chzzk", _notice(now, "late", remaining_ms=0))["result"] == "queued"
    now[0] += 60
    _drain(notifier)
    assert tg.sent == [] and _outcomes(notifier, "late") == ["expired"]


@pytest.mark.parametrize(("status", "outcome"), [(503, "failed"), (200, "sent")])
def test_hub_request_already_sent_finishes_but_is_not_retried(hub, status, outcome):
    s, notifier, tg, now = hub
    tg.replies = [status]
    notifier.accept("chzzk", _notice(now, "one"))

    async def scenario():
        tg.hold = asyncio.Event()
        task = asyncio.create_task(notifier.process_one())
        while not tg.sent:
            await real_sleep(0.01)
        await asyncio.to_thread(_save, notifier, NEW)
        tg.hold.set()
        await task

    asyncio.run(scenario())
    assert _outcomes(notifier, "one") == [outcome]
    now[0] += 200
    _drain(notifier)
    assert len(tg.sent) == 1


def test_hub_change_between_pick_and_send_does_not_send(hub, monkeypatch):
    s, notifier, tg, now = hub
    notifier.accept("chzzk", _notice(now, "one"))
    begin = s.store.begin_notice_attempt

    def change_first(*args):
        _save(notifier, NEW)
        return begin(*args)

    monkeypatch.setattr(s.store, "begin_notice_attempt", change_first)
    _drain(notifier)
    assert tg.sent == [] and _outcomes(notifier, "one") == ["failed"]


def test_hub_same_value_does_not_rest(hub, caplog):
    s, notifier, tg, now = hub
    caplog.set_level(logging.INFO, logger="live_recorder")
    _save(notifier, OLD, OLD_CHAT)
    notifier.accept("chzzk", _notice(now, "one"))
    _drain(notifier)
    assert len(tg.sent) == 1
    assert not [r for r in caplog.records if getattr(r, "event", "") == "notify_target_changed"]


def test_hub_send_loop_sleeps_through_the_rest_and_stop_and_test_send_do_not_wait(hub):
    s, notifier, tg, now = hub
    calls = []
    due = s.store.next_due_notice

    def counted(at):
        calls.append(at)
        return due(at)

    async def scenario():
        s.store.next_due_notice = counted
        notifier.start()
        try:
            _save(notifier, NEW)
            notifier.accept("chzzk", _notice(now, "one"))
            await real_sleep(0.5)
            assert tg.sent == [] and len(calls) < 8  # 쉬는 동안 바쁘게 돌지 않는다
            assert (await notifier.send_test())[0]
            assert len(tg.sent) == 1
        finally:
            await asyncio.wait_for(notifier.stop(), 2)

    asyncio.run(scenario())


def test_hub_save_route_drops_waiting_notice(hub):
    """허브 화면에서 chat_id를 바꾸면 재시도를 기다리던 알림이 새 대화로 가지 않는다."""
    s, notifier, tg, now = hub
    tg.replies = [503]
    with TestClient(s.inner, follow_redirects=False) as client:  # 앱 시작이 발송 작업을 띄운다
        s.login(client)
        notifier.accept("chzzk", _notice(now, "one"))
        deadline = time.monotonic() + 5
        while s.store.next_due_notice(now[0] + 10)[0] is None or not tg.sent:  # 첫 전송이 실패해 재시도를 기다린다
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert client.put("/api/notify/secret", json={"chat_id": NEW_CHAT},
                          headers={"Origin": SITE, "X-CSRF-Token": s.csrf}).status_code == 200
        now[0] += 100
        notifier._wake_sender()
        time.sleep(0.5)
    assert [chat for _, chat, _ in tg.sent] == [OLD_CHAT]
    assert _outcomes(notifier, "one") == ["failed"]
