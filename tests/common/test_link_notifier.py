"""물린 플랫폼의 LinkNotifier: 대기열, 만료(1시간/2분), 같은 번호 재시도, NOTICE_QUERY 결과 콜백."""

from __future__ import annotations

import asyncio
import builtins
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from live_recorder.core import link, secretstore, telegram
from live_recorder.core.config import AppConfig, Settings
from live_recorder.hub import statelink, webapp
from live_recorder.hub.app import HubApp
from live_recorder.hub.context import HubContext
from live_recorder.hub.notify import HubNotifier
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import HubStore
from live_recorder.instance.state_link import HubStatus

TOKEN = "123456:LINK-NOTIFIER-TOKEN-sentinel"
CHAT = "-100333444"


def _dummy_client(status: HubStatus | None = None, send_fn=None):
    return SimpleNamespace(
        status=status,
        transport=SimpleNamespace(client=SimpleNamespace(send=send_fn)),
    )


def test_hub_down_failure_retries_1h_and_normal_expires_2m_with_same_id(tmp_path):
    from live_recorder.instance.link_notify import LinkNotifier

    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, platform="chzzk", hub=False, attached=True)
    mono = [1000.0]
    wall = [1_700_000_000.0]
    sent_payloads: list[tuple[str, dict]] = []
    hub_up = [False]

    def fake_send(path: str, data: dict) -> dict:
        sent_payloads.append((path, dict(data)))
        if not hub_up[0]:
            raise link.LinkError("transport")
        return {"notice_id": data["notice_id"], "result": "queued"}

    client = _dummy_client(status=None, send_fn=fake_send)
    ln = LinkNotifier(cfg, client, clock=lambda: wall[0], monotonic=lambda: mono[0],
                      retry_interval=0.01, poll_interval=0.01)

    async def scenario():
        loop = asyncio.get_running_loop()
        ln._loop = loop
        ext_results: list[str] = []
        done = loop.create_future()

        def on_ext(res: str):
            ext_results.append(res)
            loop.call_soon_threadsafe(done.set_result, None)

        s = Settings(notify_enabled=True, notify_start_failed=True, notify_record_start=True)
        # 실패 알림(필수 8개 중 하나)과 일반 알림·확장 알림을 넣는다
        assert ln.notify(s, "start_failed", "ch1", "채널A", "실패 사유") is True
        assert ln.notify(s, "record_start", "ch1", "채널A") is True
        assert ln.notify_ext(s, "ext1", "확장 알림", "본문", on_result=on_ext) == "queued"

        # 첫 시도 실패(허브 다운)
        await ln.submit_once()
        first_id = sent_payloads[0][1]["notice_id"]
        assert sent_payloads[0][1]["event"] == "start_failed"

        # 3분 경과: 일반 알림(record_start)과 확장 알림은 2분 만료(expired), 실패 알림은 살아 있음
        mono[0] += 180.0
        wall[0] += 180.0
        await ln.submit_once()
        await asyncio.wait_for(done, 2.0)
        assert ext_results == ["expired"]
        # 실패 알림은 같은 번호로 재시도되고 age_ms·remaining_ms가 실린다
        assert sent_payloads[-1][1]["notice_id"] == first_id
        assert sent_payloads[-1][1]["age_ms"] == 180_000
        assert sent_payloads[-1][1]["remaining_ms"] == (3600 - 180) * 1000

        # 50분 경과 후 허브 복구 -> 같은 번호로 접수 성공
        mono[0] += 47 * 60.0
        wall[0] += 47 * 60.0
        hub_up[0] = True
        await ln.submit_once()
        assert sent_payloads[-1][1]["notice_id"] == first_id
        assert sent_payloads[-1][1]["age_ms"] == 50 * 60 * 1000
        assert sent_payloads[-1][1]["remaining_ms"] == 10 * 60 * 1000

        # 새 실패 알림은 1시간 넘게 허브가 다운이면 만료된다
        hub_up[0] = False
        assert ln.notify(s, "disk_low", "ch1", "채널A", "공간 부족") is True
        mono[0] += 3601.0
        wall[0] += 3601.0
        before_calls = len(sent_payloads)
        await ln.submit_once()
        assert len(sent_payloads) == before_calls  # 만료된 것은 보내지 않는다
        assert ln.expired >= 3

    asyncio.run(scenario())


def test_hub_off_returns_off_and_ext_flood_reserves_core_half_and_nonblocking(tmp_path):
    from live_recorder.instance.link_notify import LinkNotifier

    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, platform="chzzk", hub=False, attached=True)
    off_status = HubStatus(("state",), "no", None, True, None, notify_enabled=False)
    client = _dummy_client(status=off_status, send_fn=lambda *a: (_ for _ in ()).throw(AssertionError("should not send")))
    ln = LinkNotifier(cfg, client)

    async def scenario():
        ln._loop = asyncio.get_running_loop()
        s = Settings(notify_enabled=True, notify_disk_low=True)
        # 허브가 알림 불가라고 알린 상태면 즉시 off/False
        assert ln.notify(s, "disk_low", "ch1") is False
        assert ln.notify_ext(s, "ext1", "제목") == "off"
        assert ln.configured() == {"bot_token": False, "chat_id": False}

        # 허브가 알림 가능으로 바뀜
        client.status = HubStatus(("state",), "no", None, True, None, notify_enabled=True)
        assert ln.configured() == {"bot_token": True, "chat_id": True}

        # 작업 스레드에서 호출해도 기다리지 않고 100칸 절반 규칙을 지킨다
        got: list[str] = []

        def worker():
            for i in range(telegram.EXT_QUEUE_SHARE + 5):
                got.append(ln.notify_ext(s, "ext1", f"확장 {i}"))

        t = threading.Thread(target=worker)
        t.start()
        t.join(2.0)
        assert not t.is_alive()
        assert got[:telegram.EXT_QUEUE_SHARE] == ["queued"] * telegram.EXT_QUEUE_SHARE
        assert got[telegram.EXT_QUEUE_SHARE:] == ["full"] * 5

        # 중심부 알림은 나머지 100칸에 들어간다
        assert all(ln.notify(s, "disk_low", f"ch-{i}") is True for i in range(telegram.QUEUE_MAX - telegram.EXT_QUEUE_SHARE))
        assert ln.notify(s, "disk_low", "overflow") is False

    asyncio.run(scenario())


def test_link_notifier_end_to_end_with_hub_and_notice_query_callbacks(tmp_path, server, monkeypatch):
    from live_recorder.instance.link_notify import LinkNotifier

    hub_cfg = AppConfig(data_dir=tmp_path / "hubdata", record_root=tmp_path / "rec", platform=None, hub=True,
                        attached=False, telegram_api_base=server.base + "/tg", allow_http=True)
    hub_cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    secretstore.telegram_save(hub_cfg.telegram_path, TOKEN, CHAT)
    secret = link.Secret.from_text("k" * 40)
    peers = {"chzzk": Peer("chzzk", "http", "chzzk", 8080, secret)}
    store = HubStore(hub_cfg.hub_db_path)
    store.set_settings({"notify_enabled": True, "notify_dedupe_seconds": 300}, telegram_path=hub_cfg.telegram_path)
    receiver = statelink.StateReceiver(peers, store)
    ctx = HubContext(cfg=hub_cfg, store=store, peers=peers, receiver=receiver)
    ctx.notifier = HubNotifier(hub_cfg, store, receiver, platform_names={"chzzk": "치지직"})
    app = HubApp(receiver, webapp.create_app(ctx))

    # 플랫폼 쪽은 허브 비밀 파일을 절대 열지 않는다
    plat_cfg = AppConfig(data_dir=tmp_path / "platdata", record_root=tmp_path / "rec", platform="chzzk", hub=False,
                         attached=True)
    plat_hub_dir = str(plat_cfg.data_dir / "hub")
    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        path_str = os.fspath(file) if isinstance(file, (str, os.PathLike)) else ""
        if path_str.startswith(plat_hub_dir):
            raise AssertionError("LinkNotifier가 플랫폼 쪽 허브 비밀 파일을 열려 했습니다")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    try:
        with TestClient(app, follow_redirects=False) as http:
            def send_to_hub(path: str, data: dict) -> dict:
                import json as _json
                import secrets as _sec
                ts = int(time.time())
                req_id = _sec.token_hex(16)
                body = _json.dumps(data, ensure_ascii=False).encode("utf-8")
                sig = link.sign(secret, direction=link.PLATFORM_TO_HUB, platform="chzzk", method="POST",
                                path=path, ts=ts, request_id=req_id, body=body)
                resp = http.post(path, content=body, headers={
                    "Content-Type": "application/json",
                    link.HEADER_VERSION: str(link.LINK_VERSION),
                    link.HEADER_PLATFORM: "chzzk",
                    link.HEADER_TIME: str(ts),
                    link.HEADER_REQUEST: req_id,
                    link.HEADER_SIGNATURE: sig,
                })
                assert resp.status_code == 200, resp.text
                return resp.json()

            client = _dummy_client(
                status=HubStatus(("state",), "no", None, True, None, notify_enabled=True),
                send_fn=send_to_hub,
            )
            ln = LinkNotifier(plat_cfg, client, retry_interval=0.05, poll_interval=0.05)

            async def run():
                loop = asyncio.get_running_loop()
                got: list[tuple[str, str, int]] = []
                done = loop.create_future()

                def mk_cb(tag: str):
                    def cb(outcome: str):
                        got.append((tag, outcome, threading.get_ident()))
                        if len(got) == 2:
                            loop.call_soon_threadsafe(done.set_result, None)
                    return cb

                ln.start()
                try:
                    s = Settings(notify_enabled=True)
                    # 첫 번째는 허브에서 발송되어 NOTICE_QUERY로 sent가 돌아온다
                    assert ln.notify_ext(s, "ext1", "발견 1", "내용", key="k1", dedupe_seconds=60,
                                         on_result=mk_cb("first")) == "queued"
                    # 두 번째는 같은 억제 키라 허브에서 repeat로 거절되고 콜백에 repeat가 전달된다
                    assert ln.notify_ext(s, "ext1", "발견 2", "내용", key="k1", dedupe_seconds=60,
                                         on_result=mk_cb("second")) == "queued"
                    await asyncio.wait_for(done, 5.0)
                    main_tid = threading.get_ident()
                    return got, main_tid
                finally:
                    await ln.stop()

            got, main_tid = asyncio.run(run())
            results = {tag: outcome for tag, outcome, _ in got}
            assert results == {"first": "sent", "second": "repeat"}
            assert all(tid != main_tid for _, _, tid in got)
            assert len(server.tg_messages) == 1
            assert "[치지직]" in server.tg_messages[0]["text"]
    finally:
        store.close()


def test_http_reply_rotates_to_back_without_blocking_next_or_spinning_alone(tmp_path):
    from live_recorder.instance.link_notify import LinkNotifier

    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, platform="chzzk", hub=False, attached=True)
    mono = [1000.0]
    wall = [1_700_000_000.0]
    seen: list[str] = []

    def fake_send(path: str, data: dict) -> dict:
        seen.append(data["title"])
        if data["title"] == "거절됨":
            raise link.LinkError("http_reply")
        if data["title"] == "연결실패":
            raise link.LinkError("transport")
        return {"notice_id": data["notice_id"], "result": "queued"}

    client = _dummy_client(status=None, send_fn=fake_send)
    ln = LinkNotifier(cfg, client, clock=lambda: wall[0], monotonic=lambda: mono[0],
                      retry_interval=0.05, poll_interval=0.05)

    async def scenario():
        ln._loop = asyncio.get_running_loop()
        s = Settings(notify_enabled=True, notify_start_failed=True, notify_record_start=True)
        # 1) 앞의 알림이 http_reply로 거절되면 맨 뒤로 보내고 뒤의 알림이 바로 나간다
        assert ln.notify_ext(s, "ext1", "거절됨") == "queued"
        assert ln.notify_ext(s, "ext1", "정상알림") == "queued"
        await ln.submit_once()  # 거절됨 -> 뒤로 이동
        await ln.submit_once()  # 정상알림 -> 접수 성공
        assert seen == ["거절됨", "정상알림"]
        assert len(ln._pending) == 1 and ln._pending[0].title == "거절됨"

        # 2) 거절된 알림은 버리지 않고 만료 규칙을 따른다
        mono[0] += 121.0
        wall[0] += 121.0
        await ln.submit_once()
        assert len(ln._pending) == 0

        # 3) transport 오류는 앞자리를 유지한다
        seen.clear()
        assert ln.notify_ext(s, "ext1", "연결실패") == "queued"
        assert ln.notify_ext(s, "ext1", "뒤알림") == "queued"
        await ln.submit_once()
        assert seen == ["연결실패"]
        assert [item.title for item in ln._pending] == ["연결실패", "뒤알림"]

    asyncio.run(scenario())

    # 4) 거절되는 알림 하나뿐일 때 _submit_loop가 쉬지 않고 되풀이하지 않는다(기다림 간격 적용)
    calls = [0]

    def always_refuse(path: str, data: dict) -> dict:
        calls[0] += 1
        raise link.LinkError("http_reply")

    ln2 = LinkNotifier(cfg, _dummy_client(status=None, send_fn=always_refuse),
                       retry_interval=0.06, poll_interval=0.05)

    async def spin_check():
        ln2.start()
        try:
            assert ln2.notify_ext(Settings(notify_enabled=True), "ext1", "거절됨") == "queued"
            await asyncio.sleep(0.22)
        finally:
            await ln2.stop()

    asyncio.run(spin_check())
    assert 1 <= calls[0] <= 4, f"기다림 없이 너무 많이 재시도했습니다: {calls[0]}"
