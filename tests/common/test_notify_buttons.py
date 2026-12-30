"""확장 알림 상한 지정과 알림 단추. 가짜 텔레그램 서버로만 주고받는다."""
import asyncio
import dataclasses
import json
import logging
import time

import pytest

from live_recorder import notify
from live_recorder.core import secretstore
from live_recorder.core.config import AppConfig, Settings

TOKEN = "123456:TEST-TOKEN-sentinel"
ON = Settings(notify_enabled=True)
HIGH = ((600, 60), (3600, 300))


def test_extension_can_raise_its_own_limit_within_bounds(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock[0])
    n = notify.Notifier(AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base="http://127.0.0.1:9/tg",
                                  allow_http=True))

    def drain():  # 대기열 절반 규칙과 떼어 상한만 본다
        while not n._queue.empty():
            n._queue.get_nowait()

    async def scenario():
        n._loop = asyncio.get_running_loop()
        got = [n.notify_ext(ON, "ext1", "제목", rate=HIGH) for _ in range(61)]
        assert got == ["queued"] * 60 + ["limited"]
        drain()
        for _ in range(4):  # 10분마다 60건씩, 1시간 300건에서 멈춘다
            clock[0] += 600
            got = []
            for _ in range(60):
                got.append(n.notify_ext(ON, "ext1", "제목", rate=HIGH))
                drain()
            assert got == ["queued"] * 60
        clock[0] += 600
        assert n.notify_ext(ON, "ext1", "제목", rate=HIGH) == "limited"
        assert n.notify_ext(ON, "ext2", "제목") == "queued"  # 정하지 않은 확장은 기본
        for bad in (((600, 10), (3600, 60)), ((600, 121), (3600, 300)), ((60, 20), (3600, 60)), ((600, 60),)):
            assert n.notify_ext(ON, "ext3", "제목", rate=bad) == "error"

    asyncio.run(scenario())


def _cfg(tmp_path, server):
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base=server.base + "/tg", allow_http=True)
    secretstore.telegram_save(cfg.telegram_path, TOKEN, "-1009999")
    return cfg


def _until(pred, timeout=8.0):
    async def wait():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return
            await asyncio.sleep(0.05)
        raise AssertionError("기다린 조건이 오지 않았다")
    return wait()


def test_button_is_attached_only_while_the_extension_receives(tmp_path, server):
    n = notify.Notifier(_cfg(tmp_path, server))
    server.extra_post = lambda path, headers, raw: (200, {}, b'{"ok":true,"result":[]}') if path.endswith("/getUpdates") else None

    async def scenario():
        n.start()
        assert n.notify_ext(ON, "ext1", "단추 없음", button=("확인", "abc")) == "queued"  # 받지 않으면 글만
        n.set_button_handler("ext1", lambda value: "ok")
        assert n.notify_ext(ON, "ext1", "단추 있음", button=("확인\n", "abc_-1")) == "queued"
        assert n.notify_ext(ON, "ext1", "틀린 값", button=("확인", "a|b")) == "error"
        assert n.notify_ext(ON, "ext1", "틀린 값", button=("확인", "x" * 41)) == "error"
        await _until(lambda: len(server.tg_messages) >= 2)
        n.set_button_handler("ext1", None)
        await n.stop()

    asyncio.run(scenario())
    plain, with_button = server.tg_messages
    assert "reply_markup" not in plain
    assert with_button["reply_markup"] == {"inline_keyboard": [[{"text": "확인", "callback_data": "ext1|abc_-1"}]]}


def test_attached_notifier_does_not_touch_telegram_secret_or_poll(tmp_path, server):
    """허브에 물린 플랫폼의 단독 알림기는 허브 비밀 파일을 열지 않고 직접 보내거나 갱신을 받지도 않는다."""
    n = notify.Notifier(dataclasses.replace(_cfg(tmp_path, server), attached=True))
    polled = []

    def post(path, headers, raw):
        if path.endswith("/getUpdates"):
            polled.append(path)
            return (200, {}, b'{"ok":true,"result":[]}')
        return None

    server.extra_post = post

    async def scenario():
        n.start()
        n.set_button_handler("ext1", lambda value: "ok")
        assert n.button_owners() == () and n._poll_task is None
        assert n.configured() == {"bot_token": False, "chat_id": False}
        assert n.notify_ext(ON, "ext1", "단추를 청한 알림", button=("확인", "abc")) == "queued"
        await _until(lambda: n.failed >= 1)
        n.set_button_handler("ext1", None)
        assert n._poll_task is None
        await n.stop()

    asyncio.run(scenario())
    assert server.tg_messages == []
    assert polled == []
    assert notify.Notifier(_cfg(tmp_path, server)).buttons_off is False   # 물리지 않은 실행은 그대로 받는다


def test_presses_are_routed_answered_and_buttons_removed(tmp_path, server, caplog):
    n = notify.Notifier(_cfg(tmp_path, server))
    calls, got = [], []
    updates = [
        {"update_id": 7, "callback_query": {"id": "q1", "data": "ext1|tok1",
                                            "message": {"message_id": 41, "chat": {"id": -1009999}}}},
        {"update_id": 8, "callback_query": {"id": "q2", "data": "ext1|tok2",
                                            "message": {"message_id": 42, "chat": {"id": 555}}}},  # 다른 대화
        {"update_id": 9, "callback_query": {"id": "q3", "data": "other|tok3",
                                            "message": {"message_id": 43, "chat": {"id": -1009999}}}},  # 받지 않는 확장
        {"update_id": 10, "message": {"text": "글"}},  # 단추가 아닌 갱신
    ]

    def post(path, headers, raw):
        body = json.loads(raw or b"{}")
        if TOKEN not in path:
            return (404, {}, b"{}")
        name = path.rsplit("/", 1)[1]
        calls.append((name, body))
        if name == "getUpdates":
            if body.get("offset") is None:
                return (200, {}, json.dumps({"ok": True, "result": updates}).encode())
            time.sleep(0.05)
            return (200, {}, b'{"ok":true,"result":[]}')
        return (200, {}, b'{"ok":true,"result":true}')

    server.extra_post = post

    def handler(value):
        got.append(value)
        return "30분 멈춤"

    async def scenario():
        n.start()
        n.set_button_handler("ext1", handler)
        await _until(lambda: sum(c[0] == "answerCallbackQuery" for c in calls) >= 3)
        await _until(lambda: any(c[0] == "getUpdates" and c[1].get("offset") == 11 for c in calls))
        n.set_button_handler("ext1", None)
        await n.stop()

    with caplog.at_level(logging.INFO, logger="live_recorder.notify"):
        asyncio.run(scenario())
    assert got == ["tok1"]  # 설정한 대화에서 온, 받는 확장의 누름만 처리한다
    first = next(c[1] for c in calls if c[0] == "getUpdates")
    assert first["allowed_updates"] == ["callback_query"] and first["timeout"] == notify.POLL_TIMEOUT
    answers = {c[1]["callback_query_id"]: c[1]["text"] for c in calls if c[0] == "answerCallbackQuery"}
    assert answers["q1"] == "30분 멈춤" and answers["q3"] == "처리할 수 없는 단추입니다"
    edits = [c[1] for c in calls if c[0] == "editMessageReplyMarkup"]
    assert edits == [{"chat_id": "-1009999", "message_id": 41, "reply_markup": {"inline_keyboard": []}}]
    results = [r.result for r in caplog.records if getattr(r, "event", "") == "notify_button"]
    assert sorted(results) == ["handled", "other_chat", "unknown"]
    assert all(TOKEN not in r.getMessage() and "tok1" not in r.getMessage() for r in caplog.records)


def test_conflict_is_logged_once_and_polling_stops_without_handlers(tmp_path, server, caplog, monkeypatch):
    monkeypatch.setattr(notify, "POLL_CONFLICT", 0.05)
    n = notify.Notifier(_cfg(tmp_path, server))
    count = [0]

    def post(path, headers, raw):
        if path.endswith("/getUpdates"):
            count[0] += 1
            return (409, {}, b'{"ok":false,"error_code":409}')
        return None

    server.extra_post = post

    async def scenario():
        n.start()
        assert n._poll_task is None  # 받는 확장이 없으면 묻지 않는다
        n.set_button_handler("ext1", lambda v: None)
        await _until(lambda: count[0] >= 3)
        n.set_button_handler("ext1", None)
        await asyncio.sleep(0.3)
        before = count[0]
        await asyncio.sleep(0.3)
        assert count[0] == before and n._poll_task.done()
        await n.stop()

    with caplog.at_level(logging.INFO, logger="live_recorder.notify"):
        asyncio.run(scenario())
    states = [r.result for r in caplog.records if getattr(r, "event", "") == "notify_buttons"]
    assert states == ["conflict"]
