"""알림 결과 콜백의 까닭 문자열화: 단독 알림기와 시청 확장 상한."""

from __future__ import annotations

import asyncio

import httpx

from live_recorder import notify
from live_recorder.core import secretstore
from live_recorder.core.config import AppConfig, Settings
from live_recorder.platforms.chzzk.watch import alerts as watch_alerts


def test_standalone_notifier_passes_sent_and_failed_strings(tmp_path, monkeypatch):
    cfg = AppConfig(data_dir=tmp_path, record_root=tmp_path, telegram_api_base="http://127.0.0.1:9/tg", allow_http=True)
    secretstore.telegram_save(cfg.telegram_path, "123456:TOKEN-sentinel", "-1001")
    n = notify.Notifier(cfg)
    outcomes = [httpx.Response(200), httpx.Response(400)]

    async def fake_request(*args, **kwargs):
        return outcomes.pop(0)

    monkeypatch.setattr(notify.httpread, "aget", fake_request)

    async def run():
        loop = asyncio.get_running_loop()
        got = {}   # 결과는 서로 다른 스레드에서 와 도착 순서가 바뀔 수 있다
        done = loop.create_future()

        def cb(name):
            def result_of(result):
                got[name] = result
                if len(got) == 2:
                    loop.call_soon_threadsafe(lambda: done.done() or done.set_result(None))
            return result_of

        n.start()
        try:
            on = Settings(notify_enabled=True)
            assert n.notify_ext(on, "ext1", "성공", on_result=cb("성공")) == "queued"
            assert n.notify_ext(on, "ext1", "실패", on_result=cb("실패")) == "queued"
            await asyncio.wait_for(done, 2)
        finally:
            await n.stop()
        return got

    assert asyncio.run(run()) == {"성공": "sent", "실패": "failed"}


def test_watch_hourly_cap_is_not_reduced_by_unsent_alerts():
    now = [1000.0]
    callbacks = []

    def fake_notify(title, body="", *, key="", dedupe_seconds=0, on_result=None):
        callbacks.append(on_result)
        return "queued"

    a = watch_alerts.Alerts(fake_notify, clock=lambda: now[0], mono=lambda: now[0])
    # 5건 접수 후 모두 나가지 못함(off·repeat·limited·failed·expired) -> 상한이 줄지 않아야 한다
    for i in range(5):
        assert a.send("hour_elsewhere", f"unsent-{i}") == "queued"
    for cb, reason in zip(callbacks, ("off", "repeat", "limited", "failed", "expired")):
        assert cb is not None
        cb(reason)

    # 이제 실제 발송되는 5건이 모두 들어가고 6번째만 limited가 된다
    callbacks.clear()
    for i in range(5):
        assert a.send("hour_elsewhere", f"sent-{i}") == "queued"
        callbacks[-1]("sent")
    assert a.send("hour_elsewhere", "sixth") == "limited"
