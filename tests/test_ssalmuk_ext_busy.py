"""시청 확장: busy.json과 쉬기."""

import time

import pytest

from ssalmuk_fixtures import Clock, fresh_watch_probe, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P

CH = "ef" * 16


def busy_ok(s):
    doc = s.w.busy()
    assert set(doc) == {"version", "seq", "recording", "policy", "user_hold"}
    P.check_busy(doc)
    return doc


def test_busy_shape_recording_filter_and_seq(watch_site):
    with watch_site() as s:
        s.live()
        first = busy_ok(s)["seq"]
        s.svc.recording_source = lambda: (
            [{"platform": "youtube", "channel_id": "UC" + "a" * 22}, {"platform": "cime", "channel_id": "x"},
             {"platform": "chzzk", "channel_id": "AB" * 16}]
            + [{"platform": "chzzk", "channel_id": f"{i:032x}"} for i in range(40)])
        s.svc.rec_at = None
        s.step(sec=5.1)
        doc = busy_ok(s)
        assert len(doc["recording"]) == 32 and doc["recording"] == sorted(doc["recording"])
        assert all(P.HEX32.fullmatch(c) for c in doc["recording"])
        assert doc["policy"] == "watch" and doc["seq"] > first
        seqs = []
        for _ in range(3):
            s.step(sec=5.1)
            seqs.append(busy_ok(s)["seq"])
        assert seqs == sorted(seqs) and len(set(seqs)) == 3


def test_seq_continues_after_restart(tmp_path, server, tools, fresh_watch_probe):
    from ssalmuk_fixtures import WatchSite

    with WatchSite(tmp_path, server, tools, fresh_watch_probe) as s:
        s.step(n=3, sec=5.1)
        last = s.w.busy()["seq"]
    with WatchSite(tmp_path, server, tools, fresh_watch_probe) as s2:
        assert s2.w.busy()["seq"] > last


@pytest.mark.parametrize("hours", [1, 2, 4])
def test_rest_sets_until_and_clear(watch_site, hours):
    with watch_site() as s:
        s.live()
        r = s.call("POST", "/api/watch/rest", json={"hours": hours})
        assert r.status_code == 200, r.text
        doc = busy_ok(s)
        assert doc["user_hold"] == {"until": int(s.clock()) + hours * 3600, "reason": "user"}
        assert type(doc["user_hold"]["until"]) is int
        st = s.state()
        assert st["rest"]["source"] == "button" and "분 남음" in st["rest"]["until_text"]
        s.clock.advance(60)
        r = s.call("POST", "/api/watch/rest", json={"hours": 1})
        assert busy_ok(s)["user_hold"]["until"] == int(s.clock()) + 3600
        before = busy_ok(s)["seq"]
        r = s.call("POST", "/api/watch/rest/clear")
        assert r.status_code == 200 and r.json() == {"rest": None}
        doc = busy_ok(s)
        assert doc["user_hold"] is None and doc["seq"] != before
        assert s.state()["rest"] is None


@pytest.mark.parametrize("body", [{"hours": 3}, {"hours": True}, {"hours": "1"}, {"hours": 1.0}, {}, {"hours": 1, "x": 1}])
def test_rest_bad_input(watch_site, body):
    with watch_site() as s:
        assert s.call("POST", "/api/watch/rest", json=body).status_code == 400


def test_rest_accepted_while_absent_and_reloaded_after_restart(tmp_path, server, tools, fresh_watch_probe):
    from ssalmuk_fixtures import WatchSite

    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        assert s.svc.state == "absent"
        assert s.call("POST", "/api/watch/rest", json={"hours": 2}).status_code == 200
        until = s.w.busy()["user_hold"]["until"]
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        assert s2.w.busy()["user_hold"] == {"until": until, "reason": "user"}
        assert s2.svc.hold_source == "button"


def _worker_hold(until, active=True):
    return {"seen_seq": 1, "user_hold": {"until": "x", "until_epoch": until, "reason": "user", "source": "busy",
                                         "active": active, "released": None}}


def test_inherit_from_status_only_when_no_record(tmp_path, server, tools, fresh_watch_probe):
    from ssalmuk_fixtures import WatchSite

    clock = Clock()
    until = int(clock()) + 3000

    def prepare(s):
        s.w.hello()
        s.w.status(busy=_worker_hold(until, active=False))

    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock, prepare=prepare) as s:
        assert s.svc.hold_source == "worker" and s.w.busy()["user_hold"]["until"] == until


@pytest.mark.parametrize("how", ["clear", "expired"])
def test_no_inherit_after_clear_or_expiry(tmp_path, server, tools, fresh_watch_probe, how):
    """작업기 정지 → 풀기(또는 만료) → 녹화기 재시작: 남은 status.json의 user_hold를 이어받지 않는다."""
    from ssalmuk_fixtures import WatchSite

    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        s.live()
        s.call("POST", "/api/watch/rest", json={"hours": 1})
        until = s.w.busy()["user_hold"]["until"]
        s.w.status(busy=_worker_hold(until))  # 작업기는 이 상태로 멈췄다
        if how == "clear":
            s.call("POST", "/api/watch/rest/clear")
        else:
            s.clock.advance(3601)
            s.step()
            assert s.svc.hold_source == "expired"
        assert s.w.busy()["user_hold"] is None
    if how == "expired":
        clock.t -= 3601 - 600  # 작업기 status의 until은 아직 미래가 되게 시계를 돌린다
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        assert s2.w.busy()["user_hold"] is None
        assert s2.svc.hold_source == how


def test_expiry_writes_null(watch_site):
    with watch_site() as s:
        s.live()
        s.call("POST", "/api/watch/rest", json={"hours": 1})
        s.clock.advance(3600)
        s.step()
        assert s.w.busy()["user_hold"] is None and s.state()["rest"] is None


def test_stop_does_not_write_null(watch_site):
    with watch_site() as s:
        s.live()
        s.call("POST", "/api/watch/rest", json={"hours": 1})
        hold = s.w.busy()["user_hold"]
    assert hold is not None
    assert s.w.busy()["user_hold"] == hold


def test_hold_error_shown_only_after_conditions(watch_site):
    with watch_site() as s:
        s.live()
        s.call("POST", "/api/watch/rest", json={"hours": 1})
        seq = s.w.busy()["seq"]
        s.w.status_over["busy"] = {"seen_seq": seq, "user_hold": None, "hold_error": "range"}
        s.beat()
        assert s.state()["rest"]["hold_error_text"] == ""
        for _ in range(6):
            s.beat()
        text = s.state()["rest"]["hold_error_text"]
        assert "쉬기 값을 받지 않았습니다" in text and "4시간 5분보다 깁니다" in text
        until = s.w.busy()["user_hold"]["until"]
        s.w.status_over["busy"] = {"seen_seq": seq, "hold_error": "range",
                                   "user_hold": {"until_epoch": until, "active": True, "released": True}}
        s.beat()
        assert s.state()["rest"]["hold_error_text"] == ""
        assert "Chrome" not in s.state()["rest"]["hold_error_text"]


def _race(writer, reader, seconds=1.5):
    """두 스레드를 함께 돌려 reader에서 난 예외를 모은다."""
    import threading

    stop, errors = threading.Event(), []

    def run_writer():
        i = 0
        while not stop.is_set():
            writer(i)
            i += 1

    def run_reader():
        while not stop.is_set():
            try:
                reader()
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")
                stop.set()

    threads = [threading.Thread(target=run_writer), threading.Thread(target=run_reader)]
    for t in threads:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in threads:
        t.join(10)
    return errors


def test_recording_events_from_loop_thread_do_not_break_executor(watch_site):
    """note_recording(녹화 루프 스레드)과 _refresh_recording(확장 실행기 스레드)이 함께 돌아도 순회 오류가 없다."""
    with watch_site() as s:
        s.live()
        svc = s.svc

        def reader():
            svc.rec_at = None
            svc._refresh_recording(svc.mono())

        errors = _race(lambda i: svc.note_recording("chzzk", f"{i:032x}", i % 2 == 0), reader)
        assert errors == []


def test_alert_counts_are_safe_to_read_while_counting(watch_site):
    """알림 수 갱신(1초 루프)과 스냅숏의 public()(API 스레드)이 함께 돌아도 순회 오류가 없다."""
    with watch_site() as s:
        alerts = s.svc.alerts
        errors = _race(lambda i: alerts._count(f"k{i}", f"r{i % 7}"), alerts.public)
        assert errors == []


def test_live_hints_conditional_on_hello_feature_and_size_capped(watch_site):
    """hello에 features=['live_hint']가 있을 때만 busy.json에 live를 싣고(최대 32·BUSY_MAX 이내), 녹화 중은 강제 open."""
    with watch_site() as s:
        # 1. 옛 hello(features 없음)에서는 live 키가 아예 나가지 않는다
        s.svc.live_source = lambda: {f"{i:032x}": (i % 2 == 0, s.clock()) for i in range(5)}
        s.live()
        assert "live" not in s.w.busy()

        # 2. hello에 features=['live_hint']를 주면 live가 실리고 32개·BUSY_MAX 제한을 지킨다
        s.w.hello(features=["live_hint"])
        s.svc.hello_at = None
        s.svc.recording_source = lambda: [{"platform": "chzzk", "channel_id": CH}]
        s.svc.rec_at = None
        s.svc.live_source = lambda: {
            CH: (False, s.clock() - 10),  # 녹화 중이면 open=True, at=now로 덮인다
            **{f"{i + 1:032x}": (i % 2 == 0, int(s.clock() - i)) for i in range(40)},
        }
        s.step(sec=5.1)
        raw = (s.q / "busy.json").read_bytes()
        assert len(raw) <= P.BUSY_MAX
        doc = s.w.busy()
        P.check_busy(doc)
        assert "live" in doc and len(doc["live"]) == 32
        assert doc["live"][CH]["open"] is True and doc["live"][CH]["at"] == int(s.clock())


def test_chzzk_disable_refused_while_watch_extension_active(watch_site):
    """시청 확장이 켜져 있으면 치지직 끄기 API가 409로 거부한다."""
    with watch_site() as s:
        r = s.call("POST", "/api/platforms/chzzk/disable")
        assert r.status_code == 409
        assert "시청" in r.json()["detail"] and "치지직 탭에서" in r.json()["detail"] and "확장을 끄고" in r.json()["detail"]
