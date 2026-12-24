"""시청 확장: 알림."""

import time
from datetime import datetime, timedelta

from live_recorder.ext.chzzk_log_ssalmuk import alerts as A
from ssalmuk_fixtures import fresh_watch_probe, rec_channel, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P

CH, CH2, CH3 = "a1" * 16, "b2" * 16, "c3" * 16


def note(s, kind, text="본문", **kw):
    return s.w.line("notify", d={"kind": kind, "text": text}, **kw)


def counts(s, kind):
    return s.svc.alerts.public().get(kind, {})


def texts(server):
    return [m.get("text", "") for m in server.tg_messages]


def wait_for(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_always_kinds_repeat_and_no_group(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        s.w.events([note(s, "login", "로그인이 풀렸습니다")])
        s.beat()
        assert counts(s, "login") == {"queued": 1}
        assert wait_for(lambda: any("시청: 치지직 로그인 갱신 필요" in t and "로그인이 풀렸습니다" in t and "성인 방송 녹화" in t for t in texts(server)))
        s.w.events([note(s, "login", "또")])
        s.beat()
        assert counts(s, "login") == {"queued": 1, "repeat": 1}
        s.w.events([note(s, "hour_elsewhere", "하나"), note(s, "hour_elsewhere", "둘")])
        s.beat()
        assert counts(s, "hour_elsewhere") == {"queued": 2}


def test_old_duplicate_dev_and_off(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        old = s.w.iso(s.clock() - 31 * 60)
        line = note(s, "recover_failed", ts=old)
        s.w.events([line])
        s.beat()
        assert counts(s, "recover_failed") == {"stale_skip": 1}
        dup = note(s, "selector_broken")
        name = s.w.events([dup])
        body = (s.q / P.EVENTS / name).read_bytes()
        s.beat()
        s.w.write_raw(P.EVENTS, name, body)
        s.beat()
        assert counts(s, "selector_broken") == {"queued": 1}
        s.w.events([note(s, "test")])
        s.beat()
        assert counts(s, "test") == {"dev_only": 1}
        s.h.store.set_settings({"notify_enabled": False})
        s.w.events([note(s, "accrual")])
        s.beat()
        assert counts(s, "accrual") == {"off": 1}


def test_flood_is_capped_and_core_alerts_still_go(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        s.w.events([note(s, "hour_elsewhere", f"줄 {i}") for i in range(100)])
        s.beat()
        c = counts(s, "hour_elsewhere")
        assert c["queued"] == 5 and c["limited"] == 95
        s.w.events([note(s, "login", "로그인 필요 알림")])
        s.beat()
        assert counts(s, "login") == {"queued": 1}
        n = s.app.state.engine.notifier
        settings = s.h.store.get_settings()
        assert s.client.portal.call(lambda: n.notify(settings, "start_failed", CH, "채널", "시험 사유")) is True
        assert wait_for(lambda: any("로그인 필요 알림" in t for t in texts(server)))
        assert wait_for(lambda: any("시험 사유" in t for t in texts(server)))


def kst_day(t):
    return datetime.fromtimestamp(t, P.KST).strftime("%Y-%m-%d")


def test_daily_text_head_channels_and_sessions_over_midnight(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        day = kst_day(s.clock())
        start = datetime.fromisoformat(day).replace(tzinfo=P.KST)
        prev23 = (start - timedelta(hours=1)).isoformat(timespec="seconds")
        at02 = (start + timedelta(hours=2)).isoformat(timespec="seconds")
        at03 = (start + timedelta(hours=3)).isoformat(timespec="seconds")
        s.w.events([s.w.line("session_end", ch=CH, ts=at02, d={"started_at": prev23, "session": 1}),
                    s.w.line("watch", ch=CH2, ts=at03, amount=1)])
        rec_channel(s, CH2, "둘째")  # 이름은 녹화 채널(1순위)에서 온다
        s.step(sec=5.1)
        s.w.daily(day, text=f"[chzzk-log-ssalmuk] {day} 요약\n합계 10\nbalances 대조: 그날 앞뒤 잔액 기록이 없어 하지 못함",
                  names={CH: "첫째"}, summary={"total": 10, "truncated": True})
        s.beat()
        row = s.svc.store.daily_row(day)
        assert row["total"] == 10 and row["truncated"] == 1
        assert wait_for(lambda: any("일일 요약" in t for t in texts(server)))
        msg = next(t for t in texts(server) if "일일 요약" in t)
        assert f"{day} 요약" in msg and "[chzzk-log-ssalmuk]" not in msg
        assert "그날 시청한 채널: 첫째, 둘째" in msg
        assert msg.count("대조") == 1
        d = s.client.get(f"/api/watch/daily?day={day}").json()
        assert [w["name"] for w in d["watched"]] == ["첫째", "둘째"] and d["truncated"] is True
        assert d["total"] == 10 and "그날 시청한 채널: 첫째, 둘째" in d["text"]


def test_daily_cut_off_and_age(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        day = kst_day(s.clock())
        many = {f"{i:032x}": "이름" * 30 for i in range(40)}
        s.w.events([s.w.line("watch", ch=k, amount=1) for k in many])
        s.w.daily(day, text="가" * 3300, names=many)
        s.beat()
        assert wait_for(lambda: any("일일 요약" in t for t in texts(server)))
        msg = next(t for t in texts(server) if "일일 요약" in t)
        assert len(msg) <= 3500 and A.MORE_NOTE in msg
        old = kst_day(s.clock() - 3 * 86400)
        s.w.daily(old)
        s.beat()
        assert counts(s, "daily") == {"queued": 1}


def test_daily_notify_off(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        s.call("PUT", "/api/watch/config", json={"ext": {"daily_notify": False}})
        s.w.daily(kst_day(s.clock()))
        s.beat()
        assert counts(s, "daily") == {}
        assert s.svc.store.counts()["daily"] == 1


def test_daily_text_helper():
    out = A.daily_text("2026-12-10", "[chzzk-log-ssalmuk] 2026-12-10 요약\n본문", ["a" * 32], [{"a" * 32: "가"}])
    assert out == "2026-12-10 요약\n본문\n그날 시청한 채널: 가"
    assert A.daily_text("2026-12-10", "", [], []) == "그날 시청한 채널: 없음"
