"""시청 확장: 채널 카드 펼친 창의 데이터. 요약 API(2초 캐시), 채널별 마지막 그림(ETag), shot 전역 30초, 카드 표지."""

from datetime import datetime

from ssalmuk_fake_worker import PNG
from ssalmuk_fixtures import Clock, fresh_watch_probe, rec_channel, rec_login, rec_logout, watch_site  # noqa: F401

CH = "a1" * 16
CH2 = "b2" * 16
CH3 = "c3" * 16


def watching(s, ch=CH):
    s.w.status_over.update({
        "current": ch, "watching": True, "session": {"minutes": 20},
        "hour": {"anchor": s.w.iso(s.clock() - 25 * 60), "eta": s.w.iso(s.clock() + 35 * 60)},
        "info": {"quality": {"height": 360, "mode": "lowest"}, "balance": 3410},
        "candidates": [{"id": ch, "live": True}, {"id": CH3, "live": True}], "accrual": {"state": "ok"},
    })


def summary(s, cid=CH):
    r = s.client.get(f"/api/watch/channel/{cid}")
    assert r.status_code == 200, r.text
    return r.json()


def watch_events(s):
    s.w.events([s.w.line("watch", ch=CH, amount=10, ts=s.w.iso(s.clock() - minutes * 60))
                for minutes in (20, 5)])


def test_summary_states_slots_and_cache(watch_site):
    clock = Clock(datetime.fromisoformat("2026-01-15T12:00:00+09:00").timestamp())
    with watch_site(clock=clock) as s:
        rec_login(s)
        rec_channel(s, CH, "모으는채널")
        rec_channel(s, CH2, "자동꺼짐", auto=False)
        rec_channel(s, CH3, "대기채널")
        s.live()
        watching(s)
        watch_events(s)
        s.beat(sec=5.1)
        d = summary(s)
        assert d["state"] == "watching" and d["state_text"] == "모으는 중" and d["tier"] == "group" and d["collect"] is True
        w = d["watch"]
        assert w["hour_minutes"] == 25 and w["quality"] == "360p" and w["minutes"] == 20 and w["accrual"] == "ok"
        assert w["slots"] == [0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0] and w["slot_now"] == 5
        assert d["balance"] == 3410 and d["today"]["watch"] == 20 and d["today"]["total"] == 20
        q = summary(s, CH3)
        assert q["state"] == "queued" and q["position"] == 2 and q["current"]["id"] == CH and q["watch"] is None
        n = summary(s, CH2)
        assert n["state"] == "not_candidate" and "자동 녹화가 꺼진" in n["hint"] and n["auto_record"] is False
        # 2초 캐시: 바로 바꿔도 같은 값, 2초가 지나면 새 값
        assert s.call("POST", "/api/watch/collect", json={"id": CH3, "collect": False}).status_code == 200
        s.w.status_over["candidates"] = [{"id": CH, "live": True}]
        s.beat(sec=0.5)
        assert summary(s, CH3)["state"] == "off"  # 설정을 바꾸면 캐시를 비운다
        s.clock.advance(2.1)
        assert summary(s)["watch"]["accrual"] == "ok"  # 캐시에 담는다
        s.w.status_over["accrual"] = {"state": "stopped"}
        s.beat(sec=0.5)  # 작업기 status는 바뀌었지만 2초 안이다
        assert summary(s)["watch"]["accrual"] == "ok"
        s.beat(sec=2.1)
        assert summary(s)["watch"]["accrual"] == "stopped"
        off = summary(s, CH3)
        assert off["state"] == "off" and "켤 수 있습니다" in off["hint"]
        rec_logout(s)
        s.step(sec=5.1)
        s.clock.advance(2.1)
        assert summary(s)["state"] == "no_login"
        assert s.client.get("/api/watch/channel/XYZ").status_code == 400
        assert s.client.get(f"/api/watch/channel/{'g' * 32}").status_code == 400


def test_summary_today_excludes_watch_before_kst_midnight(watch_site):
    clock = Clock(datetime.fromisoformat("2026-01-15T00:10:00+09:00").timestamp())
    with watch_site(clock=clock) as s:
        rec_login(s)
        rec_channel(s, CH, "모으는채널")
        s.live()
        watching(s)
        watch_events(s)
        s.beat(sec=5.1)
        assert summary(s)["today"]["watch"] == 10


def test_shot_global_cooldown_and_channel_picture_etag(watch_site):
    with watch_site() as s:
        rec_login(s)
        rec_channel(s, CH, "모으는채널")
        s.live()
        watching(s)
        s.beat()
        assert s.client.get(f"/api/watch/channel/{CH}/shot").status_code == 404
        r = s.call("POST", "/api/watch/cmd", json={"name": "shot"})
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        r2 = s.call("POST", "/api/watch/cmd", json={"name": "shot"})
        assert r2.status_code == 429 and r2.json()["code"] == "cooldown" and 1 <= r2.json()["left"] <= 30
        assert "30초에 한 번" in r2.json()["error"]
        s.step()
        assert s.state()["shot_left"] >= 29
        # 다른 명령은 막지 않는다
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 200
        s.w.shot()
        s.w.done(cid)
        watching(s, CH2)  # 결과를 받을 때 바뀌었어도 보낼 때의 채널에 둔다
        s.beat()
        r = s.client.get(f"/api/watch/channel/{CH}/shot")
        assert r.status_code == 200 and r.content == PNG and r.headers["cache-control"] == "no-store"
        tag = r.headers["etag"]
        assert tag.startswith('"') and len(tag) == 34
        r = s.client.get(f"/api/watch/channel/{CH}/shot", headers={"If-None-Match": tag})
        assert r.status_code == 304 and r.content == b""
        assert s.client.get(f"/api/watch/channel/{CH2}/shot").status_code == 404
        s.clock.advance(2.1)
        assert summary(s)["shot"]["at"] and summary(s)["shot"]["kind"] == "last"
        s.clock.advance(30)
        assert s.call("POST", "/api/watch/cmd", json={"name": "shot"}).status_code == 200


def test_channel_info_on_channel_cards(watch_site):
    with watch_site() as s:
        rec_login(s)
        rec_channel(s, CH, "모으는채널")
        rec_channel(s, CH2, "다른채널")
        s.live()
        watching(s)
        s.beat()
        rows = {r["channel_id"]: r for r in s.client.get("/api/channels").json()["channels"]}
        ext = rows[CH]["ext"]["chzzk_log_ssalmuk"]
        assert ext == {"collect": True, "badge": "통나무 모으는 중"}
        assert rows[CH2]["ext"]["chzzk_log_ssalmuk"] == {"collect": True}
        s.call("POST", "/api/watch/collect", json={"id": CH2, "collect": False})
        rows = {r["channel_id"]: r for r in s.client.get("/api/channels").json()["channels"]}
        assert rows[CH2]["ext"]["chzzk_log_ssalmuk"] == {"collect": False}
