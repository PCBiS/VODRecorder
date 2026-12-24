"""시청 확장: 진단·정보·로그 묶음."""

import io
import json
import threading
import time
import zipfile

from live_recorder.ext.chzzk_log_ssalmuk import store as ST
from ssalmuk_fixtures import fresh_watch_probe, rec_login, watch_site  # noqa: F401

CH = "d4" * 16
FILES = ("ext/chzzk_log_ssalmuk/watch-events.jsonl", "ext/chzzk_log_ssalmuk/watch-daily.jsonl",
         "ext/chzzk_log_ssalmuk/worker-status.jsonl")


def export(s):
    r = s.call("POST", "/api/logs/export", json={"range": "1"})
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        return {n: z.read(n) for n in z.namelist()}


def test_diagnostics_shape_and_bundle(watch_site):
    with watch_site() as s:
        rec_login(s, "COOKIEVALUE")  # 작업기로 넘기는 녹화기 로그인(원문은 묶음에 없다)
        s.live()
        s.w.events([s.w.line("watch", ch=CH, amount=3)])
        s.w.daily("2026-12-10")
        s.beat()
        d = s.ext.diagnostics(None)
        assert set(d) == {"link", "hello", "status", "ext"}
        assert set(d["link"]) == {"state", "code", "since", "last_codes"}
        assert {"busy_seq", "rest", "config_rev", "config_broken", "cookie_written_at", "pending_cmds", "notify_counts",
                "dropped", "ingest_blocked", "ignored_names", "rows", "guard_boots", "login", "group", "follow"} <= set(d["ext"])
        assert d["ext"]["queue"] == "(설정됨)" and str(s.q) not in json.dumps(d, ensure_ascii=False)
        assert {"boot", "seq", "phase", "config", "busy", "cookie", "export"} <= set(d["status"])
        files = export(s)
        for name in FILES:
            assert name in files, name
        assert not any(n.startswith("watch-") for n in files)
        events = [json.loads(x) for x in files[FILES[0]].splitlines()]
        assert any(e.get("type") == "watch" for e in events)
        ext_diag = json.loads(files["diagnostics/extensions.json"])
        assert "chzzk_log_ssalmuk" in ext_diag
        manifest = json.loads(files["manifest.json"])
        assert any("watch.sqlite3" in x for x in manifest["not_included"])
        assert b"COOKIEVALUE" not in b"".join(files.values())
        about = s.client.get("/api/about").json()["extensions"]
        rows = [r for r in about if r.get("ext", r.get("name")) == "chzzk_log_ssalmuk" or "시청" in json.dumps(r, ensure_ascii=False)]
        assert rows


def test_about_two_lines(watch_site):
    with watch_site() as s:
        s.live()
        lines = s.ext.about(None)
        assert [k for k, _ in lines] == ["시청 작업기", "시청 작업기 판"] and lines[0][1] == "연결됨"


def test_diag_and_export_do_not_wait_for_lock(watch_site):
    with watch_site() as s:
        s.live()
        s.w.events([s.w.line("watch", ch=CH, amount=3)])
        s.beat()
        held, release = threading.Event(), threading.Event()

        def hold():
            with s.svc.lock:
                held.set()
                release.wait(10)

        t = threading.Thread(target=hold)
        t.start()
        try:
            assert held.wait(5)
            t0 = time.monotonic()
            s.ext.diagnostics(None)
            assert s.client.get("/api/watch/state").status_code == 200
            files = export(s)
            assert time.monotonic() - t0 < 1.5
            manifest = json.loads(files["manifest.json"])
            assert FILES[0] in files or any("바빠서 넣지 못함" in x for x in manifest["not_included"])
        finally:
            release.set()
            t.join()


def test_export_reports_busy_database(watch_site, monkeypatch):
    with watch_site() as s:
        s.live()

        def busy(*a, **k):
            import sqlite3

            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(ST, "ro_connect", busy)
        files = export(s)
        manifest = json.loads(files["manifest.json"])
        assert any("바빠서 넣지 못함" in x for x in manifest["not_included"])
        assert FILES[2] in files and FILES[0] not in files


def test_queries_run_on_watch_threads(watch_site, monkeypatch):
    seen = []
    real = ST.query_events

    def spy(*a, **k):
        seen.append(threading.current_thread().name)
        return real(*a, **k)

    monkeypatch.setattr(ST, "query_events", spy)
    with watch_site() as s:
        s.live()
        assert s.client.get("/api/watch/events").status_code == 200
        assert seen and all(n.startswith("watch") for n in seen)


def test_sandbox_warning_only_when_known_off(watch_site):
    """Chrome을 아직 띄우지 않은 작업기(active=null)를 샌드박스가 꺼진 것으로 알리지 않는다. 꺼진 것(false)만 알린다."""
    text = "작업기 샌드박스가 켜져 있지 않습니다"
    with watch_site() as s:
        s.live()
        for active, shown in ((None, False), (False, True), (True, False)):
            s.w.status(sandbox={"requested": True, "active": active, "detail": ""})
            s.step(sec=2.1)
            assert (text in json.dumps(s.state(), ensure_ascii=False)) is shown, active
