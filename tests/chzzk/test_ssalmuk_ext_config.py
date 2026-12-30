"""시청 확장: 설정. 1순위는 녹화 채널에서 만든다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from ssalmuk_fixtures import Clock, WatchSite, fresh_watch_probe, rec_channel, rec_login, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P

CH = "12" * 16
CH2 = "34" * 16


def stat_key(path):
    st = path.stat()
    return st.st_ino, st.st_mtime_ns


def test_first_start_writes_defaults(watch_site):
    with watch_site() as s:
        doc = s.w.config()
        clean = P.check_config(doc)
        assert clean["rev"] == 1 and clean["include_followings"] is True and clean["quality"] == "lowest"
        assert not any(clean[k] for k in ("notify_hourly", "notify_hour_lost", "notify_hour_elsewhere", "notify_accrual"))
        c = s.client.get("/api/watch/config").json()
        assert c["rev"] == 1 and c["ext"] == {"daily_notify": True, "exclude_ids": []} and c["queue"]["include_followings"] is True
        assert c["queue"]["channels"] == [] and c["group"] == [] and c["group_max"] == P.MAX_CHANNELS


def test_data_lost_inherits_queue_config(watch_site):
    def prepare(s):
        P.write_json(s.w.root, P.CONFIG, {"rev": 7, "account": "main", "paused": True,
                                          "channels": [{"id": CH, "name": "하나"}]}, P.CONFIG_MAX)
        s.before = stat_key(s.q / P.CONFIG)

    with watch_site(prepare=prepare) as s:
        c = s.client.get("/api/watch/config").json()
        # 큐의 값은 이어받되 시청 채널은 녹화 채널(여기서는 없음)로 다시 만든다
        assert c["rev"] >= 7 and c["queue"]["paused"] is True and c["queue"]["channels"] == []
        s.live()
        s.step(n=2, sec=5.1)
        key = stat_key(s.q / P.CONFIG)
        assert s.w.config()["channels"] == []
        s.step(n=2, sec=5.1)
        assert stat_key(s.q / P.CONFIG) == key


def test_restart_with_same_content_does_not_rewrite(tmp_path, server, tools, fresh_watch_probe):
    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        assert s.call("PUT", "/api/watch/config", json={"queue": {"paused": True}}).status_code == 200
        key = stat_key(s.q / P.CONFIG)
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        s2.step(n=2, sec=5.1)
        assert stat_key(s2.q / P.CONFIG) == key


@pytest.mark.parametrize("body", [
    {"queue": {"paused": 0}}, {"queue": {"paused": 1}}, {"queue": {"paused": "true"}}, {"queue": {"nope": 1}},
    {"other": {}}, {"queue": {"channels": [{"id": f"{i:032x}"} for i in range(21)]}},
    {"queue": {"channels": [{"id": "xyz"}]}}, {"queue": {"volume": 2}}, {"queue": {"quality": "best"}},
    {"ext": {"daily_notify": "yes"}}, {"queue": {"pin": "abc"}}, [], "x",
])
def test_bad_input_400(watch_site, body):
    with watch_site() as s:
        r = s.call("PUT", "/api/watch/config", json=body)
        assert r.status_code == 400, r.text
        assert r.json()["error"]


def test_save_lowercases_bumps_rev_and_passes_check(watch_site):
    with watch_site() as s:
        s.live()
        r = s.call("PUT", "/api/watch/config", json={"queue": {"pin": CH.upper()}, "ext": {"exclude_ids": [CH2.upper()]}})
        assert r.status_code == 200, r.text
        assert r.json()["queue"]["pin"] == CH and r.json()["ext"]["exclude_ids"] == [CH2]
        doc = s.w.config()
        assert P.check_config(doc)["rev"] == 2
        r = s.call("PUT", "/api/watch/config", json={"ext": {"daily_notify": False}})
        assert r.json()["rev"] == 3 and r.json()["ext"]["daily_notify"] is False
        # 반영 표시
        assert r.json()["applied_rev"] is None
        s.w.status_over["config"] = {"rev": 3, "source": "busy", "applied_at": s.w.iso()}
        s.beat()
        assert s.client.get("/api/watch/config").json()["applied_rev"] == 3
        s.w.status_over["config"] = {"rev": 3, "error": "range:quality"}
        s.beat()
        c = s.client.get("/api/watch/config").json()
        assert c["error"] == "range:quality" and "화질" in c["error_text"]



def test_concurrent_collect_changes_are_saved(watch_site, monkeypatch):
    with watch_site() as s:
        svc = s.svc
        lock = svc.lock
        first_released, second_done = Event(), Event()

        class PauseAfterFirstRelease:
            def __enter__(self):
                return lock.__enter__()

            def __exit__(self, *exc):
                lock.__exit__(*exc)
                if not first_released.is_set():
                    first_released.set()
                    assert second_done.wait(5)

        def second():
            try:
                return svc.set_collect(CH2, False)
            finally:
                second_done.set()

        with monkeypatch.context() as patch:
            patch.setattr(svc, "lock", PauseAfterFirstRelease())
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(svc.set_collect, CH, False)
                assert first_released.wait(5)
                later = pool.submit(second)
                assert later.result(timeout=5)["collect"] is False
                assert first.result(timeout=5)["collect"] is False

        config = s.client.get("/api/watch/config").json()
        assert config["ext"]["exclude_ids"] == [CH, CH2]


def test_rev_floor_from_status(tmp_path, server, tools, fresh_watch_probe):
    """데이터 폴더를 잃고 큐 설정도 없으면 처음 값을 쓰되 rev는 작업기가 본 값보다 크게."""
    def prepare(s):
        s.w.hello()
        s.w.status(config={"rev": 40})

    with WatchSite(tmp_path, server, tools, fresh_watch_probe, prepare=prepare) as s:
        assert s.w.config()["rev"] == 41


def test_group_follows_recorder_channels_order_auto_and_exclude(watch_site):
    """1순위 = 치지직 녹화 채널 중 자동 녹화가 켜진 것, 녹화기 순서, exclude_ids로 뺀다. 이름은 녹화기 이름."""
    ids = [f"{i:02x}" * 16 for i in range(1, 6)]
    with watch_site() as s:
        rec_login(s)
        rec_channel(s, ids[0], "하나")
        rec_channel(s, ids[1], "둘", auto=False)
        rec_channel(s, ids[2], "셋")
        s.live()
        s.step(sec=5.1)
        assert [c["id"] for c in s.w.config()["channels"]] == [ids[0], ids[2]]
        assert s.w.config()["channels"][0]["name"] == "하나"
        c = s.client.get("/api/watch/config").json()
        rows = {r["id"]: r for r in c["group"]}
        assert rows[ids[1]]["auto_record"] is False and rows[ids[0]]["collect"] is True and c["group_eligible"] == 2
        # 통나무 모으기 끄기(수정 창·설정 > 시청이 쓰는 경로)
        r = s.call("POST", "/api/watch/collect", json={"id": ids[0], "collect": False})
        assert r.status_code == 200 and r.json()["collect"] is False
        assert [c["id"] for c in s.w.config()["channels"]] == [ids[2]]
        assert s.client.get("/api/watch/config").json()["ext"]["exclude_ids"] == [ids[0]]
        # 채널 사건이 없어도 5초마다 다시 본다
        rec_channel(s, ids[3], "넷")
        s.step(sec=5.1)
        assert [c["id"] for c in s.w.config()["channels"]] == [ids[2], ids[3]]
        assert s.call("POST", "/api/watch/collect", json={"id": ids[0], "collect": True}).status_code == 200
        assert [c["id"] for c in s.w.config()["channels"]] == [ids[0], ids[2], ids[3]]
        for bad in ({"id": "x", "collect": True}, {"id": ids[0], "collect": 1}, {"id": ids[0]}):
            assert s.call("POST", "/api/watch/collect", json=bad).status_code == 400


def test_group_cap_and_channel_events(watch_site):
    ids = [f"{i:032x}" for i in range(1, P.MAX_CHANNELS + 3)]
    with watch_site() as s:
        rec_login(s)
        for i, cid in enumerate(ids):
            rec_channel(s, cid, f"채널{i}")
        s.live()
        s.step(sec=5.1)
        assert [c["id"] for c in s.w.config()["channels"]] == ids[:P.MAX_CHANNELS]
        c = s.client.get("/api/watch/config").json()
        assert c["group_eligible"] == len(ids) and [r["over"] for r in c["group"]].count(True) == 2
        # 채널 API로 지우면 사건으로 곧바로(5초를 기다리지 않고) 다시 만든다
        r = s.call("DELETE", f"/api/channels/{ids[0]}")
        assert r.status_code in (200, 204), r.text
        s.step()
        assert [c["id"] for c in s.w.config()["channels"]] == ids[1:P.MAX_CHANNELS + 1]


def test_legacy_manual_channels_are_dropped(tmp_path, server, tools, fresh_watch_probe):
    """옛 판의 손으로 넣은 시청 채널(설정 파일)은 버리고 녹화 채널로 다시 만든다(이주). 다른 값은 그대로."""
    import json

    def prepare(s):
        d = s.data_dir
        d.mkdir(parents=True, exist_ok=True)
        old = {"rev": 5, "queue": {**P.CONFIG_DEFAULTS, "channels": [{"id": CH, "name": "직접"}], "paused": True},
               "ext": {"daily_notify": False}}
        (d / "config.json").write_text(json.dumps(old, ensure_ascii=False))
        rec_channel(s, CH2, "녹화 채널")

    with WatchSite(tmp_path, server, tools, fresh_watch_probe, prepare=prepare) as s:
        rec_login(s)
        s.live()
        s.step(sec=5.1)
        c = s.client.get("/api/watch/config").json()
        assert c["queue"]["paused"] is True and c["ext"] == {"daily_notify": False, "exclude_ids": []}
        assert [x["id"] for x in c["queue"]["channels"]] == [CH2]
        assert "옛 시청 채널 1개를 버리고" in s.log_text()


def test_mismatch_saves_only(watch_site):
    import json

    def prepare(s):
        P.write_bytes(s.w.root, P.HELLO, json.dumps({"version": P.VERSION + 1}).encode(), P.HELLO_MAX)

    with watch_site(prepare=prepare) as s:
        r = s.call("PUT", "/api/watch/config", json={"queue": {"paused": True}})
        assert r.status_code == 200 and r.json()["queue"]["paused"] is True
        assert not (s.q / P.CONFIG).exists()
        assert (s.data_dir / "config.json").exists()
