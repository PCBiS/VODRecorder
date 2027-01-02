"""허브 단추 참조·폴링·중복·지연 재시도·재기동과 플랫폼 BUTTON_PRESS 작업 기록."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from types import SimpleNamespace

from live_recorder.core import link, secretstore
from live_recorder.core.config import AppConfig
from live_recorder.hub import statelink
from live_recorder.hub.notify import HubNotifier
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import HubStore
from live_recorder.instance.link_journal import LinkJournal
from live_recorder.instance.link_notify import LinkNotifier

TOKEN = "123456:HUB-BTN-TOKEN-sentinel"
CHAT = "-100555666"


def _make_hub(tmp_path, server, *, clock=None, fast_timeout=0.15, retry_interval=0.05):
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False,
                    telegram_api_base=server.base + "/tg", allow_http=True)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    secretstore.telegram_save(cfg.telegram_path, TOKEN, CHAT)
    peers = {"chzzk": Peer("chzzk", "http", "chzzk", 8080, link.Secret.from_text(secrets.token_urlsafe(36)))}
    store = HubStore(cfg.hub_db_path)
    store.set_settings({"notify_enabled": True}, telegram_path=cfg.telegram_path)
    now_fn = clock or time.time
    receiver = statelink.StateReceiver(peers, store, clock=now_fn)
    hn = HubNotifier(cfg, store, receiver, clock=now_fn,
                     button_fast_timeout=fast_timeout, button_retry_interval=retry_interval)
    return cfg, peers, store, receiver, hn


def _tg_mock(server):
    calls: list[tuple[str, dict]] = []

    def post(path: str, headers, raw: bytes):
        body = json.loads(raw or b"{}")
        name = path.rsplit("/", 1)[1]
        calls.append((name, body))
        return (200, {}, b'{"ok":true,"result":true}')

    server.extra_post = post
    return calls


def test_opaque_button_ref_duplicate_other_chat_unknown_and_fast_reply(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0])
    calls = _tg_mock(server)
    delivered: list[tuple[str, str, dict]] = []

    def fake_send(platform: str, path: str, data: dict) -> dict:
        delivered.append((platform, path, dict(data)))
        return link.BUTTON_RESULT.build(press_id=data["press_id"], handled=True, reason="", answer="30분 동안 멈췄습니다")

    receiver.send = fake_send  # type: ignore[method-assign]
    try:
        # 1) 알림 접수 시 난수 참조만 callback_data에 실린다
        assert hn.accept("chzzk", {
            "notice_id": "btn-1", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "secret_val_42"}],
        })["result"] == "queued"
        asyncio.run(hn.process_one())
        send_calls = [b for name, b in calls if name == "sendMessage"]
        assert len(send_calls) == 1
        cb_data = send_calls[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert cb_data.startswith("b:")
        assert "chzzk" not in cb_data and "ext1" not in cb_data and "secret_val_42" not in cb_data

        # 2) 정상 누름: 플랫폼에 원래 값 전달, 답장 + 단추 제거, DB에 위치 저장
        upd1 = {"update_id": 100, "callback_query": {
            "id": "press-1", "data": cb_data, "message": {"message_id": 77, "chat": {"id": int(CHAT)}},
        }}
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd1)) == "handled"
        assert store.telegram_offset() == 101
        assert len(delivered) == 1 and delivered[0][2]["value"] == "secret_val_42"
        assert delivered[0][2]["extension"] == "ext1" and delivered[0][2]["press_id"] == "press-1"
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        edits = [b for name, b in calls if name == "editMessageReplyMarkup"]
        assert answers["press-1"] == "30분 동안 멈췄습니다"
        assert len(edits) == 1 and edits[0]["message_id"] == 77

        # 3) 같은 callback_query.id 중복 누름은 다시 실행하지 않는다
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, {**upd1, "update_id": 101})) == "duplicate"
        assert len(delivered) == 1 and store.telegram_offset() == 102

        # 4) 다른 대화의 누름은 답만 비운다
        upd_other = {"update_id": 102, "callback_query": {
            "id": "press-other", "data": cb_data, "message": {"message_id": 78, "chat": {"id": 999}},
        }}
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd_other)) == "other_chat"
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        assert answers["press-other"] == "" and len(delivered) == 1 and store.telegram_offset() == 103

        # 5) 허브가 모르는 단추(이전 전의 것)는 안내 문구로 답하고 단추는 지우지 않는다
        upd_old = {"update_id": 103, "callback_query": {
            "id": "press-old", "data": "oldext|legacytoken", "message": {"message_id": 79, "chat": {"id": int(CHAT)}},
        }}
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd_old)) == "unknown"
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        assert answers["press-old"] == "처리할 수 없는 단추입니다"
        assert len([b for name, b in calls if name == "editMessageReplyMarkup"]) == 1
        assert store.telegram_offset() == 104
    finally:
        store.close()


def test_unresponsive_platform_answers_fast_and_retries_across_hub_restart_up_to_10m(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0],
                                                fast_timeout=0.05, retry_interval=1.0)
    calls = _tg_mock(server)

    # 느린/무응답 플랫폼 시뮬레이션
    def down_send(platform: str, path: str, data: dict) -> dict:
        raise link.LinkError("stale")

    receiver.send = down_send  # type: ignore[method-assign]
    try:
        hn.accept("chzzk", {
            "notice_id": "btn-slow", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "val_slow"}],
        })
        asyncio.run(hn.process_one())
        cb_data = next(b for name, b in calls if name == "sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        upd = {"update_id": 200, "callback_query": {
            "id": "press-slow", "data": cb_data, "message": {"message_id": 88, "chat": {"id": int(CHAT)}},
        }}
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd)) == "pending"
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        assert answers["press-slow"] == "처리 중입니다"
        assert [b for name, b in calls if name == "editMessageReplyMarkup"] == []
        assert store.telegram_offset() == 201
    finally:
        store.close()

    # 허브 재기동 후 5분 뒤 플랫폼 복구 -> 같은 press_id로 전달되고 처리되면 단추를 지운다
    now[0] += 300.0
    cfg2, peers2, store2, receiver2, hn2 = _make_hub(tmp_path, server, clock=lambda: now[0],
                                                     fast_timeout=0.05, retry_interval=1.0)
    sent_ids: list[str] = []

    def ok_send(platform: str, path: str, data: dict) -> dict:
        sent_ids.append(data["press_id"])
        return link.BUTTON_RESULT.build(press_id=data["press_id"], handled=True, reason="", answer="완료")

    receiver2.send = ok_send  # type: ignore[method-assign]
    try:
        assert store2.telegram_offset() == 201
        assert asyncio.run(hn2.process_one_press()) is True
        assert sent_ids == ["press-slow"]
        edits = [b for name, b in calls if name == "editMessageReplyMarkup"]
        assert len(edits) == 1 and edits[0]["message_id"] == 88
    finally:
        store2.close()

    # 10분 초과 만료: 단추를 지우지 않는다
    now2 = [1_700_000_000.0]
    cfg3, peers3, store3, receiver3, hn3 = _make_hub(tmp_path / "exp", server, clock=lambda: now2[0],
                                                     fast_timeout=0.05, retry_interval=1.0)
    calls3 = _tg_mock(server)
    receiver3.send = down_send  # type: ignore[method-assign]
    try:
        hn3.accept("chzzk", {
            "notice_id": "btn-exp", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now2[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "val_exp"}],
        })
        asyncio.run(hn3.process_one())
        cb3 = next(b for name, b in calls3 if name == "sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert asyncio.run(hn3.handle_update(TOKEN, CHAT, {"update_id": 300, "callback_query": {
            "id": "press-exp", "data": cb3, "message": {"message_id": 99, "chat": {"id": int(CHAT)}},
        }})) == "pending"
        now2[0] += 601.0
        assert asyncio.run(hn3.process_one_press()) is True
        assert store3.get_button_press("press-exp").state == "expired"
        assert [b for name, b in calls3 if name == "editMessageReplyMarkup"] == []
    finally:
        store3.close()


def test_platform_button_press_handler_uses_journal_once_conflict_exception_and_recovery(tmp_path):
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, platform="chzzk", hub=False, attached=True)
    gen1 = link.new_boot(time.time_ns())
    journal = LinkJournal(cfg.instance_dir, gen1)
    client = SimpleNamespace(
        status=None, journal=journal, recoveries={},
        transport=SimpleNamespace(client=SimpleNamespace(send=lambda *a: {})),
    )
    ln = LinkNotifier(cfg, client, buttons_off=False)
    ran: list[str] = []

    def ok_handler(value: str) -> str:
        ran.append(value)
        return f"처리함:{value}"

    def bad_handler(value: str) -> str:
        ran.append("bad:" + value)
        raise RuntimeError("boom")

    ln.set_button_handler("ext1", ok_handler)
    ln.set_button_handler("ext_bad", bad_handler)

    try:
        # 1) 같은 누름 번호를 두 번 받아도 한 번만 실행하고 처음 결과를 돌려준다
        body = {"press_id": "p-1", "extension": "ext1", "value": "tok1", "pressed_at": 1700000000}
        r1 = ln.handle_button_press("chzzk", body)
        r2 = ln.handle_button_press("chzzk", body)
        assert r1 == r2 == {"press_id": "p-1", "handled": True, "reason": "", "answer": "처리함:tok1"}
        assert ran == ["tok1"]

        # 2) 같은 누름 번호에 다른 내용이면 conflict
        r_conflict = ln.handle_button_press("chzzk", {**body, "value": "tok2"})
        assert r_conflict["handled"] is False and r_conflict["reason"] == "conflict"
        assert ran == ["tok1"]

        # 3) 예외 경로에서도 journal.complete로 확정해 두 번째 호출이 busy가 되지 않는다
        body_err = {"press_id": "p-err", "extension": "ext_bad", "value": "tok3", "pressed_at": 1700000001}
        e1 = ln.handle_button_press("chzzk", body_err)
        e2 = ln.handle_button_press("chzzk", body_err)
        assert e1 == e2 and e1["handled"] is False and e1["reason"] == "error"
        assert ran == ["tok1", "bad:tok3"]

        # 4) 미완료 중단 뒤 재기동 복구 -> unknown으로 확정하고 재실행하지 않는다
        body_crash = {"press_id": "p-crash", "extension": "ext1", "value": "tok4", "pressed_at": 1700000002}
        journal.begin(link.BUTTON_PRESS.name, "p-crash", body_crash, {"extension": "ext1", "value": "tok4"})
    finally:
        journal.close()

    gen2 = link.new_boot(time.time_ns() + 1000)
    journal2 = LinkJournal(cfg.instance_dir, gen2)
    try:
        from live_recorder.instance.link_notify import recover_button_press

        journal2.recover({link.BUTTON_PRESS.name: recover_button_press})
        client.journal = journal2
        rc = ln.handle_button_press("chzzk", body_crash)
        assert rc["handled"] is False and rc["reason"] == "unknown"
        assert ran == ["tok1", "bad:tok3"]  # 재실행 없음
    finally:
        journal2.close()


def test_button_failure_does_not_affect_hub_state_or_forwarding_and_handled_false_keeps_markup(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0])
    calls = _tg_mock(server)

    def refuse_send(platform: str, path: str, data: dict) -> dict:
        return link.BUTTON_RESULT.build(press_id=data["press_id"], handled=False, reason="off", answer="받을 수 없습니다")

    receiver.send = refuse_send  # type: ignore[method-assign]
    try:
        hn.accept("chzzk", {
            "notice_id": "btn-refuse", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "val_refuse"}],
        })
        asyncio.run(hn.process_one())
        cb = next(b for name, b in calls if name == "sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        # handled=False면 단추를 지우지 않는다
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, {"update_id": 400, "callback_query": {
            "id": "press-refuse", "data": cb, "message": {"message_id": 55, "chat": {"id": int(CHAT)}},
        }})) == "failed"
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        assert answers["press-refuse"] == "받을 수 없습니다"
        assert [b for name, b in calls if name == "editMessageReplyMarkup"] == []
    finally:
        store.close()


def test_hub_does_not_poll_get_updates_without_buttons_and_still_polls_for_existing_refs(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0])
    calls = _tg_mock(server)
    try:
        # 1) notify_enabled=True여도 단추 참조·대기 누름·단추 확장이 없으면 getUpdates를 돌지 않는다
        assert store.settings()["notify_enabled"] is True
        assert hn._should_poll_buttons() is False

        async def check_idle():
            hn.start()
            try:
                await asyncio.sleep(0.15)
            finally:
                await hn.stop()

        asyncio.run(check_idle())
        assert [b for name, b in calls if name == "getUpdates"] == []

        # 2) 단추 참조가 생기면 알림을 꺼도 이미 보낸 단추는 계속 받는다
        hn.accept("chzzk", {
            "notice_id": "btn-keep", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "val_keep"}],
        })
        store.set_settings({"notify_enabled": False})
        assert hn._should_poll_buttons() is True

        # 3) 단추 참조가 정리되어도 단추를 쓰는 확장을 보고한 플랫폼이 있으면 돈다
        store.prune_notices(now[0] + 31 * 86400)
        assert store.count_button_refs() == 0 and hn._should_poll_buttons() is False
        receiver._snapshots["chzzk"] = statelink.Snapshot(
            generation=link.new_boot(time.time_ns()), seq=1, received=receiver.monotonic(),
            version_ok=True, features=("state", "button"), report={"button_extensions": ["ext1"]},
        )
        assert hn._should_poll_buttons() is True
    finally:
        store.close()


def test_telegram_offset_never_moves_backward_and_busy_button_press_does_not_reexecute(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        # 갱신 위치는 더 낮은 update_id가 와도 뒤로 가지 않는다
        assert store.advance_telegram_offset(100) == 101
        assert store.advance_telegram_offset(50) == 101
        assert store.telegram_offset() == 101
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, {"update_id": 40, "message": {"text": "old"}})) == "non_callback"
        assert store.telegram_offset() == 101
    finally:
        store.close()

    # 처리 중인(busy) 누름 번호는 확장 처리 함수를 다시 실행하지 않고 busy로 답한다
    plat_cfg = AppConfig(data_dir=tmp_path / "plat", record_root=tmp_path / "rec", platform="chzzk", hub=False, attached=True)
    journal = LinkJournal(plat_cfg.instance_dir, link.new_boot(time.time_ns()))
    client = SimpleNamespace(
        status=None, journal=journal, recoveries={},
        transport=SimpleNamespace(client=SimpleNamespace(send=lambda *a: {})),
    )
    ln = LinkNotifier(plat_cfg, client, buttons_off=False)
    ran: list[str] = []
    ln.set_button_handler("ext1", lambda val: (ran.append(val), "ok")[1])
    try:
        body = {"press_id": "p-busy", "extension": "ext1", "value": "tok_busy", "pressed_at": 1700000000}
        # 같은 세대에서 아직 완료되지 않은 실행 중 상태
        assert journal.begin(link.BUTTON_PRESS.name, "p-busy", body, {"extension": "ext1", "value": "tok_busy"}).status == "execute"
        res = ln.handle_button_press("chzzk", body)
        assert res["handled"] is False and res["reason"] == "busy"
        assert ran == []
    finally:
        journal.close()


def test_telegram_allowed_users_filters_callback_sender(tmp_path, server, monkeypatch, caplog):
    """INFO-01. LIVE_RECORDER_TELEGRAM_ALLOWED_USERS 설정 시 허용 목록 밖의 from.id는 무시·빈 응답·offset 전진."""
    import logging

    now = [1_700_000_000.0]
    cfg, peers, store, receiver, hn = _make_hub(tmp_path, server, clock=lambda: now[0])
    calls = _tg_mock(server)
    delivered: list[dict] = []

    def fake_send(platform: str, path: str, data: dict) -> dict:
        delivered.append(dict(data))
        return link.BUTTON_RESULT.build(press_id=data["press_id"], handled=True, reason="", answer="허용됨")

    receiver.send = fake_send  # type: ignore[method-assign]
    try:
        hn.accept("chzzk", {
            "notice_id": "btn-acl", "extension": "ext1", "title": "제목", "body": "본문",
            "expires_at": int(now[0]) + 120, "remaining_ms": 120_000, "age_ms": 0,
            "buttons": [{"label": "확인", "value": "val_acl"}],
        })
        asyncio.run(hn.process_one())
        cb_data = next(b for name, b in calls if name == "sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        monkeypatch.setenv("LIVE_RECORDER_TELEGRAM_ALLOWED_USERS", "111, 222")
        with caplog.at_level(logging.INFO, logger="live_recorder.hub.notify"):
            # 허용되지 않은 사용자
            upd_bad = {"update_id": 500, "callback_query": {
                "id": "press-bad-user", "data": cb_data, "from": {"id": 999},
                "message": {"message_id": 61, "chat": {"id": int(CHAT)}},
            }}
            assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd_bad)) == "other_user"
            # from 누락
            upd_no_from = {"update_id": 501, "callback_query": {
                "id": "press-no-from", "data": cb_data,
                "message": {"message_id": 62, "chat": {"id": int(CHAT)}},
            }}
            assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd_no_from)) == "other_user"
        assert store.telegram_offset() == 502 and delivered == []
        answers = {b["callback_query_id"]: b["text"] for name, b in calls if name == "answerCallbackQuery"}
        assert answers["press-bad-user"] == "" and answers["press-no-from"] == ""
        assert sum(1 for r in caplog.records if getattr(r, "result", None) == "other_user") == 2

        # 허용된 사용자
        upd_ok = {"update_id": 502, "callback_query": {
            "id": "press-ok-user", "data": cb_data, "from": {"id": 222},
            "message": {"message_id": 63, "chat": {"id": int(CHAT)}},
        }}
        assert asyncio.run(hn.handle_update(TOKEN, CHAT, upd_ok)) == "handled"
        assert store.telegram_offset() == 503 and len(delivered) == 1

        # 잘못된 설정값은 ConfigError
        import pytest
        from live_recorder.core.config import ConfigError
        for bad in ("abc", "111,xyz", ",,,"):
            monkeypatch.setenv("LIVE_RECORDER_TELEGRAM_ALLOWED_USERS", bad)
            with pytest.raises(ConfigError):
                asyncio.run(hn.handle_update(TOKEN, CHAT, upd_ok))
    finally:
        store.close()

