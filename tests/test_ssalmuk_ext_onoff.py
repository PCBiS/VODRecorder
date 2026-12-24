"""시청 확장: 켜고 끄기와 고장 격리."""

import sqlite3
import sys
import time

import pytest

from live_recorder.ext.chzzk_log_ssalmuk import config as C
from live_recorder.ext.chzzk_log_ssalmuk import link as L
from live_recorder.ext.chzzk_log_ssalmuk import store as ST
from conftest import CHANNEL
from ssalmuk_fixtures import NAME, fresh_watch_probe, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P

CH = "ab" * 16


def owners(s):
    return {o for _, _, o in s.app.state.extensions.events._listeners}


def wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def emit_recording(s):
    bus = s.app.state.extensions.events
    bus.emit("record_started", "chzzk", CH, session_id=1)
    bus.emit("record_ended", "chzzk", CH, session_id=1)
    assert s.client.get("/status").status_code == 200
    assert s.client.get("/api/channels").status_code == 200


def test_on_has_routes_fragments_storage_and_busy(watch_site):
    with watch_site() as s:
        assert s.client.get("/api/watch/state").status_code == 200
        page = s.client.get("/").text
        for frag in ('data-view="watch"', 'id="view-watch"', 'id="stab-watch"', 'id="spanel-watch"',
                     "/static/ext/chzzk_log_ssalmuk/watch.js"):
            assert frag in page, frag
        assert s.client.get("/static/ext/chzzk_log_ssalmuk/watch.js").status_code == 200
        assert s.client.get("/static/ext/chzzk_log_ssalmuk/watch.css").status_code == 200
        assert (s.data_dir / "watch.sqlite3").exists() and (s.data_dir / "config.json").exists()
        assert (s.data_dir.stat().st_mode & 0o777) == 0o700
        assert (s.q / P.BUSY).exists()
        assert NAME in owners(s)
        s.live()
        bus = s.app.state.extensions.events
        bus.emit("record_started", "chzzk", CH, session_id=1)
        assert wait(lambda: CH in s.svc.rec_events)
        s.step(sec=1)
        assert s.w.busy()["recording"] == [CH]
        bus.emit("record_ended", "chzzk", CH, session_id=1)
        assert wait(lambda: s.svc.rec_events.get(CH, (True,))[0] is False)
        s.step(sec=1)
        assert s.w.busy()["recording"] == []


def test_off_has_nothing(watch_site):
    with watch_site(enabled=False) as s:
        assert s.client.get("/api/watch/state").status_code == 404
        page = s.client.get("/").text
        assert 'id="view-watch"' not in page and "watch.js" not in page
        assert s.client.get("/static/ext/chzzk_log_ssalmuk/watch.js").status_code == 404
        assert not s.data_dir.exists()
        assert not (s.q / P.BUSY).exists() and not (s.q / P.CONFIG).exists()
        assert NAME not in owners(s)
        emit_recording(s)
        assert not s.data_dir.exists()
        assert not (s.q / P.BUSY).exists() and not (s.q / P.CONFIG).exists()


def test_real_recording_reaches_busy_and_finishes(watch_site, server):
    """확장이 켜져 있어도 실제 녹화가 끝까지 정상이고, 녹화 중인 채널은 녹화기 저장소(open_sessions)에서 busy.json에 들어간다."""
    with watch_site() as s:
        s.live()
        r = s.call("POST", "/api/channels", json={"channel_id": CHANNEL, "name": "시험채널", "output_dir": "w"})
        assert r.status_code == 201, r.text
        b = server.go_live(initial=20, rate=10)
        assert wait(s.h.recording, timeout=30), s.h.brief()
        assert wait(lambda: CHANNEL in s.svc.rec_events)
        # 사건 길이 아니라 저장소 길을 본다: 사건 기록을 지우고 녹화 중 채널 읽기 주기(5초)를 넘긴다
        s.svc.rec_events.clear()
        s.step(sec=5.1)
        assert s.w.busy()["recording"] == [CHANNEL]
        b.end()
        assert wait(lambda: s.h.finalized(1), timeout=60), s.h.brief()
        session = s.h.sessions()[0]
        assert session["finalize_status"] == "done" and session["end_reason"] == "broadcast_end"
        s.step(sec=5.1)
        assert s.w.busy()["recording"] == []


def test_broken_store_keeps_extension_running(watch_site):
    """watch.sqlite3가 깨져도 확장은 뜬다. busy·쉬기는 메모리로 돌고 띠를 보이며, 파일은 지우지 않는다."""
    junk = b"not a database " * 64

    def prepare(s):
        s.data_dir.mkdir(parents=True, mode=0o700)
        (s.data_dir / "watch.sqlite3").write_bytes(junk)

    with watch_site(prepare=prepare) as s:
        assert s.ext.broken is None and s.svc is not None and s.svc.store is None
        st = s.state()
        assert st["link"]["state"] != "broken"
        assert "시청 저장소를 열 수 없습니다" in st["alerts"]
        assert (s.q / P.BUSY).exists()
        s.live()
        r = s.call("POST", "/api/watch/rest", json={"hours": 1})
        assert r.status_code == 200, r.text
        s.step(sec=1)
        assert s.w.busy()["user_hold"] is not None
        assert s.client.get("/api/watch/events").json() == {"rows": [], "more": False, "total": 0}
        assert s.ext.diagnostics(None)["ext"]["store_broken"] is True
        assert s.call("POST", "/api/logs/export", json={"range": "1"}).status_code == 200
        assert (s.data_dir / "watch.sqlite3").read_bytes() == junk
        assert "watch_store" in s.log_text()


def assert_broken(s, *, config_written=False):
    st = s.state()
    assert st["link"]["state"] == "broken" and "시작하지 못했습니다" in st["link"]["text"]
    for method, path, body in (("GET", "/api/watch/config", None), ("GET", "/api/watch/channels", None),
                               ("POST", "/api/watch/rest", {"hours": 1}), ("POST", "/api/watch/cmd", {"name": "reload"}),
                               ("POST", "/api/watch/collect", {"id": "a" * 32, "collect": False}), ("GET", "/api/watch/events", None)):
        assert s.call(method, path, json=body).status_code == 503, path
    assert not (s.q / P.BUSY).exists()
    if not config_written:
        assert not (s.q / P.CONFIG).exists()
    emit_recording(s)
    assert "watch_broken" in s.log_text()


def test_service_import_failure_is_isolated(watch_site, monkeypatch):
    def prepare(s):
        import live_recorder.ext.chzzk_log_ssalmuk as pkg

        monkeypatch.setitem(sys.modules, "live_recorder.ext.chzzk_log_ssalmuk.service", None)
        monkeypatch.delattr(pkg, "service", raising=False)

    with watch_site(prepare=prepare) as s:
        assert_broken(s)


@pytest.mark.parametrize("target,exc", [
    ("store", PermissionError), ("chmod", PermissionError), ("cleanup_tmp", OSError), ("cookie_present", OSError),
    ("read_status", OSError), ("config_save", OSError), ("write_config", P.ProtocolError), ("write_busy", PermissionError),
    ("store_meta", sqlite3.OperationalError),
])
def test_startup_failures_are_isolated(watch_site, monkeypatch, target, exc):
    def boom(*a, **k):
        raise exc("주입한 오류")

    def prepare(s):
        if target == "store":
            monkeypatch.setattr(ST.WatchStore, "__init__", boom)
        elif target == "chmod":
            import os

            real = os.chmod
            monkeypatch.setattr(os, "chmod", lambda p, *a, **k: boom() if str(p).endswith(NAME) else real(p, *a, **k))
        elif target == "config_save":
            monkeypatch.setattr(C.WatchConfig, "save", boom)
        elif target == "store_meta":
            monkeypatch.setattr(ST.WatchStore, "meta", boom)
        else:
            monkeypatch.setattr(L.QueueLink, target, boom)

    with watch_site(prepare=prepare) as s:
        assert_broken(s, config_written=target == "write_busy")


def test_broken_data_config_keeps_queue_config_and_bad_copy(watch_site):
    def prepare(s):
        s.data_dir.mkdir(parents=True, mode=0o700)
        (s.data_dir / "config.json").write_text("{깨짐")
        P.write_json(s.w.root, P.CONFIG, {"rev": 5, "account": "main", "paused": True}, P.CONFIG_MAX)

    with watch_site(prepare=prepare) as s:
        before = (s.q / P.CONFIG).stat()
        s.live()
        s.step(n=3, sec=5.1)
        after = (s.q / P.CONFIG).stat()
        assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
        c = s.client.get("/api/watch/config").json()
        assert c["broken"] is True and "다시 저장하면 새로 만듭니다" in c["broken_text"]
        assert any("설정 파일을 읽지 못했습니다" in a for a in s.state()["alerts"])
        r = s.call("PUT", "/api/watch/config", json={"queue": {"quality": "lowest"}})
        assert r.status_code == 200, r.text
        assert (s.data_dir / "config.json.bad").read_text() == "{깨짐"
        assert (s.data_dir / "config.json.bad").stat().st_mode & 0o777 == 0o600
        saved = s.w.config()
        assert saved["rev"] >= 1 and P.check_config(saved)
        assert r.json()["broken"] is False
