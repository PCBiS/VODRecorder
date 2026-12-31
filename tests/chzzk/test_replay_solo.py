"""전체 일시정지 중 고른 작업만 받기."""

import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from live_recorder import web
from live_recorder.downloads import admission, resume
from live_recorder.downloads.manager import OWNER, RESUME_SOLO, RESUME_WAIT
from conftest import CHANNEL, REPLAY_EXTENSIONS
from replay_fake import FakeVod
from test_replay import DASH, analyze, enqueue, job, replay_dir, vod_media, wait_job  # noqa: F401
from test_replay_pause import FILE_Q, logs, pause, resume_job, start_slow_file_job, work_of
from test_web import PASSWORD, USER, Web

KST = timezone(timedelta(hours=9))


@pytest.fixture
def rp(tmp_path, server, tools, vod_media):  # noqa: F811
    fake = FakeVod(server, vod_media)
    with Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS) as w:
        w.fake = fake
        w.login()
        yield w


def at(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=KST)


def status(w):
    r = w.client.get("/api/replay/status")
    assert r.status_code == 200, r.text
    return r.json()


def control(w, paused):
    r = w.call("PUT", "/api/replay/control", json={"paused": paused})
    assert r.status_code == 200, r.text
    return r.json()


def test_without_global_is_pure():
    """global만 빼고 남은 이유로 open·reason·suspend·reason_label을 다시 정한다. 입력은 바꾸지 않는다."""
    only_global = {
        "open": False, "reason": "global", "suspend": True, "paused": True,
        "end_action": "pause", "reasons": ["global"], "reason_label": "전체 일시정지",
    }
    snap = dict(only_global, reasons=list(only_global["reasons"]))
    got = admission.without_global(only_global)
    assert got["open"] is True and got["reason"] is None and got["suspend"] is False
    assert got["reasons"] == [] and got["reason_label"] is None and got["paused"] is True
    assert only_global == snap

    all_reasons = {
        "open": False, "reason": "global", "suspend": True, "paused": True,
        "end_action": "pause", "reasons": ["global", "space", "recording", "window"],
        "reason_label": "전체 일시정지",
    }
    got = admission.without_global(all_reasons)
    assert got["open"] is False and got["reason"] == "space" and got["suspend"] is True
    assert got["reasons"] == ["space", "recording", "window"]
    assert got["reason_label"] == admission.REASON_LABELS["space"]
    assert all_reasons["reasons"] == ["global", "space", "recording", "window"]

    others = {
        "open": False, "reason": "global", "suspend": True, "paused": True,
        "others_recording": True, "end_action": "pause",
        "reasons": ["global", "recording"], "reason_label": "전체 일시정지",
    }
    got = admission.without_global(others)
    assert got["reason"] == "recording" and got["suspend"] is True
    assert got["reason_label"] == admission.OTHERS_LABEL

    win_finish = {
        "open": False, "reason": "global", "suspend": True, "paused": True,
        "end_action": "finish", "reasons": ["global", "window"], "reason_label": "전체 일시정지",
    }
    got = admission.without_global(win_finish)
    assert got["open"] is False and got["reason"] == "window" and got["suspend"] is False
    assert got["reasons"] == ["window"]

    win_pause = dict(win_finish, end_action="pause")
    got = admission.without_global(win_pause)
    assert got["open"] is False and got["reason"] == "window" and got["suspend"] is True

    net = {
        "open": False, "reason": "global", "suspend": True, "paused": True,
        "end_action": "pause", "reasons": ["global", "network"], "reason_label": "전체 일시정지",
    }
    got = admission.without_global(net)
    assert got["open"] is False and got["reason"] == "network" and got["suspend"] is False
    assert got["reasons"] == ["network"]

    no_global = {
        "open": False, "reason": "space", "suspend": True, "paused": False,
        "reasons": ["space"], "reason_label": "여유 공간 부족",
    }
    assert admission.without_global(no_global) == no_global
    assert admission.without_global(admission.open_state()) == admission.open_state()

    # gate() 예외 대체값(reasons=[], error 있음)은 열리지 않는다
    err_state = dict(admission.open_state(), open=False, reason="global", suspend=False, error="입장 상태를 읽지 못했습니다")
    assert admission.without_global(err_state) == err_state


def test_solo_resume_runs_only_selected_job_past_monitor(rp):
    """전체 일시정지 중 하나만 재개하면 monitor()가 다시 멈추지 않고 그것만 끝까지 받는다. 나머지는 그대로다."""
    first = start_slow_file_job(rp, key="solo-run-0001")
    a = analyze(rp, [DASH])
    queued_other = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-run-0002", confirm=True)[0]["id"]
    paused_other = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-run-0003", confirm=True)[0]["id"]
    pause(rp, paused_other)
    control(rp, True)
    held = rp.wait(lambda: (j := job(rp, first))["status"] == "paused" and j, timeout=15, what="전체 정지")
    assert held["pause_reason"] == "global" and held["run_while_paused"] is False
    before = job(rp, first)["partial_bytes"]
    assert before > 0

    rp.fake.delay = 0.25
    resumed = resume_job(rp, first)
    assert resumed["run_while_paused"] is True
    assert resumed["resume_wait"] is None
    assert resumed["notice"] == RESUME_SOLO
    assert f"재개를 요청했습니다. {RESUME_SOLO}" in logs(rp, first)
    assert status(rp)["solo_jobs"] == 1

    # monitor_interval(0.5초)을 여러 번 지나도 다시 멈추지 않아야 한다
    rp.wait(lambda: job(rp, first)["status"] == "running", timeout=15, what="단독 실행 시작")
    started = job(rp, first)["downloaded_bytes"]
    time.sleep(1.8)
    mid = job(rp, first)
    assert mid["status"] == "running" and mid["run_while_paused"] is True, mid
    assert mid["downloaded_bytes"] >= started
    assert job(rp, queued_other)["status"] == "queued"
    assert job(rp, paused_other)["status"] == "paused"

    rp.fake.delay = 0
    done = wait_job(rp, first)
    assert done["status"] == "completed" and done["run_while_paused"] is False
    assert (replay_dir(rp) / done["filename"]).read_bytes() == rp.fake.file_bytes
    assert "이어받습니다" in done["resume_note"]
    time.sleep(1.0)
    st = status(rp)
    assert st["admission"]["paused"] is True and st["solo_jobs"] == 0
    assert job(rp, queued_other)["status"] == "queued" and job(rp, queued_other)["run_while_paused"] is False
    assert job(rp, paused_other)["status"] == "paused" and job(rp, paused_other)["run_while_paused"] is False


def test_resume_queued_allowed_only_while_global_paused(rp):
    """전체 일시정지가 아니면 queued 재개는 409이고, 전체 일시정지 중에는 허용되어 그 작업만 받는다."""
    service = rp.app.state.extensions.contexts["downloads"].service
    now = {"t": at(2026, 11, 13, 20, 0)}
    service.clock = lambda: now["t"]
    rp.call("PATCH", "/api/settings", json={
        "replay_window_rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "09:00", "end": "19:00"}],
        "replay_window_enabled": True,
    })
    a = analyze(rp, [DASH])
    ident = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-q-0001")[0]["id"]
    other = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-q-0002", confirm=True)[0]["id"]
    assert job(rp, ident)["status"] == "queued"
    assert rp.call("POST", f"/api/replay/jobs/{ident}/resume").status_code == 409

    now["t"] = at(2026, 11, 13, 10, 0)
    control(rp, True)
    service.poke()
    resumed = resume_job(rp, ident)
    assert resumed["status"] in ("queued", "running", "completed")
    assert resumed["run_while_paused"] is True
    assert resumed["notice"] == RESUME_SOLO
    done = wait_job(rp, ident)
    assert done["status"] == "completed" and done["run_while_paused"] is False
    time.sleep(1.0)
    assert job(rp, other)["status"] == "queued" and job(rp, other)["run_while_paused"] is False
    assert status(rp)["admission"]["paused"] is True and status(rp)["solo_jobs"] == 0


def test_two_solo_jobs_run_sequentially_in_queue_order(rp):
    """둘을 고르면 대기열 순서대로 동시에 하나씩만 받는다. 고르지 않은 앞 작업은 건너뛴다."""
    service = rp.app.state.extensions.contexts["downloads"].service
    now = {"t": at(2026, 11, 13, 20, 0)}  # 시간대 밖으로 두어 둘 다 표시한 뒤 연다
    service.clock = lambda: now["t"]
    rp.call("PATCH", "/api/settings", json={
        "replay_window_rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "09:00", "end": "19:00"}],
        "replay_window_enabled": True, "replay_connections": 2,
    })
    control(rp, True)
    a = analyze(rp, [DASH])
    skip = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-ord-0001")[0]["id"]
    second = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-ord-0002", confirm=True)[0]["id"]
    third = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-ord-0003", confirm=True)[0]["id"]
    # 뒤에 있는 third를 먼저 눌러도 대기열 순서(second → third)대로 받는다
    r3 = resume_job(rp, third)
    r2 = resume_job(rp, second)
    assert r3["notice"] == RESUME_WAIT["window"] and r2["notice"] == RESUME_WAIT["window"]
    assert status(rp)["solo_jobs"] == 2

    rp.fake.delay = 0.08
    now["t"] = at(2026, 11, 13, 10, 0)
    service.poke()
    seen_order = []
    max_running = 0
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        states = {i: job(rp, i)["status"] for i in (skip, second, third)}
        running = [i for i, st in states.items() if st == "running"]
        max_running = max(max_running, len(running))
        for i in running:
            if i not in seen_order:
                seen_order.append(i)
        if states[second] == "completed" and states[third] == "completed":
            break
        if states[second] == "running":
            assert states[third] == "queued", states
        time.sleep(0.05)
    assert job(rp, second)["status"] == "completed"
    assert job(rp, third)["status"] == "completed"
    assert job(rp, skip)["status"] == "queued"
    assert max_running <= 1
    if len(seen_order) == 2:
        assert seen_order == [second, third]
    # 로그상 second 완료 시각이 third 시작 시각보다 빠르다
    s_done = job(rp, second)["completed_at"]
    t_start = next(e["at"] for e in rp.client.get(f"/api/replay/jobs/{third}/logs").json()["logs"] if "전용 작업 프로세스" in e["message"])
    assert s_done <= t_start, (s_done, t_start)
    assert status(rp)["solo_jobs"] == 0 and status(rp)["admission"]["paused"] is True


def test_global_pause_repress_and_resume_clear_solo_including_hub_settings_path(rp):
    """전체 일시정지 다시 누르기(PUT true), 전체 재개(PUT false), 허브의 모두 멈춤 경로(PATCH /api/settings) 모두 표시를 지운다."""
    # (a) PUT /api/replay/control paused=true 다시 누르기: 받는 중인 작업도 멈추고 표시를 지운다
    ident = start_slow_file_job(rp, key="solo-clr-0001")
    a = analyze(rp, [DASH])
    queued = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-clr-0002", confirm=True)[0]["id"]
    control(rp, True)
    rp.wait(lambda: job(rp, ident)["status"] == "paused", timeout=15, what="첫 정지")
    rp.fake.delay = 0.25
    resume_job(rp, ident)
    resume_job(rp, queued)
    rp.wait(lambda: job(rp, ident)["status"] == "running", timeout=15, what="단독 실행")
    assert status(rp)["solo_jobs"] == 2
    st = control(rp, True)
    assert st["solo_jobs"] == 0
    held = rp.wait(lambda: (j := job(rp, ident))["status"] == "paused" and j, timeout=15, what="재정지")
    assert held["pause_reason"] == "global" and held["run_while_paused"] is False and held["partial_bytes"] > 0
    assert job(rp, queued)["run_while_paused"] is False and job(rp, queued)["status"] == "queued"

    # (b) 허브의 "모두 멈춤" 경로: PATCH /api/settings {"replay_paused": true} (이미 true여도)
    resume_job(rp, ident)
    resume_job(rp, queued)
    rp.wait(lambda: job(rp, ident)["status"] == "running", timeout=15, what="허브 경로 전 단독 실행")
    # 관련 없는 설정 변경은 표시를 지우지 않는다
    assert rp.call("PATCH", "/api/settings", json={"replay_connections": 2}).status_code == 200
    assert status(rp)["solo_jobs"] == 2
    r = rp.call("PATCH", "/api/settings", json={"replay_paused": True})
    assert r.status_code == 200, r.text
    assert status(rp)["solo_jobs"] == 0
    held = rp.wait(lambda: (j := job(rp, ident))["status"] == "paused" and j, timeout=15, what="허브 모두 멈춤")
    assert held["pause_reason"] == "global" and held["run_while_paused"] is False
    assert job(rp, queued)["run_while_paused"] is False

    # (c) 허브의 "모두 이어서" 경로: PATCH /api/settings {"replay_paused": false}
    resume_job(rp, queued)
    assert job(rp, queued)["run_while_paused"] is True
    assert rp.call("PATCH", "/api/settings", json={"replay_paused": False}).status_code == 200
    assert job(rp, queued)["run_while_paused"] is False and status(rp)["solo_jobs"] == 0

    # (d) 전체 재개(PUT /api/replay/control paused=false)도 표시를 지우고 대기열을 정상으로 돌린다
    rp.fake.delay = 0
    control(rp, True)
    rp.wait(lambda: job(rp, ident)["status"] == "paused", timeout=15, what="d 정지")
    resume_job(rp, ident)
    assert status(rp)["solo_jobs"] >= 1
    st = control(rp, False)
    assert st["solo_jobs"] == 0 and st["admission"]["open"] is True
    assert wait_job(rp, ident)["status"] == "completed"
    assert wait_job(rp, queued)["status"] == "completed"


def test_solo_respects_recording_and_suspends_with_flag_kept(rp, server):
    """녹화 중에는 표시가 있어도 시작하지 않고, 받는 중에 녹화가 시작되면 멈추되 표시는 남아 녹화 뒤 이어받는다."""
    rp.h.store.set_settings({"rewind_seconds": 0})
    ident = start_slow_file_job(rp, key="solo-rec-0001")
    a = analyze(rp, [DASH])
    other = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-rec-0002", confirm=True)[0]["id"]
    control(rp, True)
    rp.wait(lambda: job(rp, ident)["status"] == "paused", timeout=15, what="전체 정지")

    assert rp.call("POST", "/api/channels", json={"channel_id": CHANNEL, "name": "녹화", "output_dir": "a"}).status_code == 201
    b = server.go_live(title="녹화 중 단독 실행 차단")
    rp.wait(rp.h.recording, what="녹화 시작")
    # _admission은 1초 동안 캐시된다(record_started는 poke를 부르지 않음)
    rp.wait(lambda: "recording" in status(rp)["admission"]["reasons"], timeout=10, what="입장 상태 녹화 반영")
    resumed = resume_job(rp, ident)
    assert resumed["run_while_paused"] is True and resumed["resume_wait"] == "recording"
    assert resumed["notice"] == RESUME_WAIT["recording"]
    time.sleep(1.2)
    assert job(rp, ident)["status"] == "paused" and job(rp, ident)["pause_reason"] == "queue"
    b.end()
    rp.wait(lambda: rp.h.finalized(1), timeout=30, what="마무리")
    rp.wait(lambda: job(rp, ident)["status"] == "running", timeout=30, what="녹화 후 시작")
    b2 = server.go_live(title="받는 중 녹화 재시작")
    rp.wait(lambda: rp.h.recording(), timeout=15, what="둘째 녹화")
    held = rp.wait(lambda: (j := job(rp, ident))["status"] == "paused" and j, timeout=15, what="녹화로 일시정지")
    assert held["pause_reason"] == "recording" and held["run_while_paused"] is True
    rp.fake.delay = 0
    b2.end()
    rp.wait(lambda: rp.h.finalized(2), timeout=30, what="둘째 마무리")
    done = wait_job(rp, ident)
    assert done["status"] == "completed" and done["run_while_paused"] is False
    time.sleep(1.0)
    assert job(rp, other)["status"] == "queued" and status(rp)["admission"]["paused"] is True


def test_solo_respects_window_and_space(tmp_path, server, tools, vod_media):  # noqa: F811
    """시간대 밖과 여유 공간 부족은 표시가 있어도 막는다."""
    fake = FakeVod(server, vod_media)
    free = {"bytes": 0}
    with Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS, disk_free=lambda path: free["bytes"]) as w:
        w.fake = fake
        w.login()
        w.call("PATCH", "/api/settings", json={"replay_min_free_bytes": 1024})
        service = w.app.state.extensions.contexts["downloads"].service
        now = {"t": at(2026, 11, 13, 20, 0)}
        service.clock = lambda: now["t"]
        w.call("PATCH", "/api/settings", json={
            "replay_window_rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "09:00", "end": "19:00"}],
            "replay_window_enabled": True,
        })
        control(w, True)
        a = analyze(w, [DASH])
        ident = enqueue(w, a, [{"url": DASH, "quality": FILE_Q}], key="solo-sp-0001")[0]["id"]
        other = enqueue(w, a, [{"url": DASH, "quality": FILE_Q}], key="solo-sp-0002", confirm=True)[0]["id"]

        # 여유 공간 부족(우선순위가 시간대보다 앞)
        resumed = resume_job(w, ident)
        assert resumed["run_while_paused"] is True and resumed["resume_wait"] == "space"
        assert resumed["notice"] == RESUME_WAIT["space"]
        time.sleep(1.2)
        assert job(w, ident)["status"] == "queued"

        # 공간을 늘리면 이번엔 시간대가 막는다
        free["bytes"] = 10**12
        service.poke()
        time.sleep(1.2)
        assert job(w, ident)["status"] == "queued"
        resumed = resume_job(w, ident)
        assert resumed["resume_wait"] == "window" and resumed["notice"] == RESUME_WAIT["window"]

        # 시간대를 열면 전체 일시정지 중에도 이 작업만 끝난다
        now["t"] = at(2026, 11, 13, 10, 0)
        service.poke()
        assert wait_job(w, ident)["status"] == "completed"
        time.sleep(1.0)
        assert job(w, other)["status"] == "queued" and status(w)["admission"]["paused"] is True


def test_user_pause_clears_solo(rp):
    """사용자 일시정지는 받는 중·대기 중·재개 대기 중인 작업의 표시를 모두 지운다."""
    service = rp.app.state.extensions.contexts["downloads"].service
    now = {"t": at(2026, 11, 13, 20, 0)}
    service.clock = lambda: now["t"]
    rp.call("PATCH", "/api/settings", json={
        "replay_window_rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "09:00", "end": "19:00"}],
        "replay_window_enabled": True,
    })
    a = analyze(rp, [DASH])
    queued = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-up-0001")[0]["id"]
    control(rp, True)
    resume_job(rp, queued)
    assert job(rp, queued)["run_while_paused"] is True
    p_q = pause(rp, queued)
    assert p_q["status"] == "paused" and p_q["pause_reason"] == "user" and p_q["run_while_paused"] is False

    # 받는 중 → 사용자 일시정지
    now["t"] = at(2026, 11, 13, 10, 0)
    service.poke()
    rp.fake.delay = 0.25
    running = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-up-0002", confirm=True)[0]["id"]
    resume_job(rp, running)
    rp.wait(lambda: job(rp, running)["status"] == "running", timeout=15, what="받는 중")
    rp.wait(lambda: (st_ := resume.load(work_of(rp, running))) and resume.covered(st_.get("done", [])) > 0, timeout=15, what="기록")
    p_r = pause(rp, running)
    assert p_r["status"] == "paused" and p_r["pause_reason"] == "user" and p_r["run_while_paused"] is False

    # 부분 파일 있는 작업이 재개 대기(pause_reason='queue', run_while_paused=True)일 때 사용자 일시정지
    now["t"] = at(2026, 11, 13, 20, 0)
    service.poke()
    w_job = resume_job(rp, running)
    assert w_job["status"] == "paused" and w_job["pause_reason"] == "queue" and w_job["run_while_paused"] is True
    p_w = pause(rp, running)
    assert p_w["status"] == "paused" and p_w["pause_reason"] == "user" and p_w["run_while_paused"] is False
    assert status(rp)["solo_jobs"] == 0


def test_solo_survives_restart_for_paused_job(tmp_path, server, tools, vod_media):  # noqa: F811
    """재시작해도 멈춘 작업의 표시가 남고, 전체 일시정지가 유지된 채 그 작업만 이어받는다."""
    fake = FakeVod(server, vod_media)
    closed_day = (datetime.now(KST).weekday() + 1) % 7
    w = Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS)
    with w:
        w.fake = fake
        w.login()
        first = start_slow_file_job(w, key="solo-rs-0001")
        a = analyze(w, [DASH])
        queued = enqueue(w, a, [{"url": DASH, "quality": FILE_Q}], key="solo-rs-0002", confirm=True)[0]["id"]
        other = enqueue(w, a, [{"url": DASH, "quality": FILE_Q}], key="solo-rs-0003", confirm=True)[0]["id"]
        control(w, True)
        w.wait(lambda: job(w, first)["status"] == "paused", timeout=15, what="정지")
        # 현재 요일에 닫힌 시간대로 막아 둔 채 first(부분 파일 있음)·queued(대기 중)에 표시를 단다
        w.call("PATCH", "/api/settings", json={
            "replay_window_rules": [{"days": [closed_day], "start": "09:00", "end": "19:00"}],
            "replay_window_enabled": True,
        })
        assert resume_job(w, first)["run_while_paused"] is True
        assert resume_job(w, queued)["run_while_paused"] is True
        assert status(w)["solo_jobs"] == 2
        # 재시작 직전까지 first는 paused(solo=True), queued는 queued(solo=True)로 유지된다
    fake.delay = 0
    app = web.create_app(w.h.cfg, w.h.timings)
    with TestClient(app, base_url="http://testserver") as c:
        c.post("/api/login", json={"username": USER, "password": PASSWORD})
        csrf = c.get("/api/session").json()["csrf"]
        st = c.get("/api/replay/status").json()
        assert st["admission"]["paused"] is True and st["solo_jobs"] == 1
        jf = c.get(f"/api/replay/jobs/{first}").json()
        assert jf["status"] == "paused" and jf["pause_reason"] == "queue" and jf["run_while_paused"] is True
        jq = c.get(f"/api/replay/jobs/{queued}").json()
        assert jq["status"] == "interrupted" and jq["run_while_paused"] is False
        jo = c.get(f"/api/replay/jobs/{other}").json()
        assert jo["status"] == "interrupted" and jo["run_while_paused"] is False
        # 시간대를 풀어도 전체 일시정지는 그대로 켜져 있고, 표시가 남은 first만 자동으로 이어받는다
        assert c.patch("/api/settings", json={"replay_window_enabled": False}, headers={"X-CSRF-Token": csrf}).status_code == 200
        deadline = time.monotonic() + 60
        while c.get(f"/api/replay/jobs/{first}").json()["status"] != "completed" and time.monotonic() < deadline:
            time.sleep(0.1)
        done = c.get(f"/api/replay/jobs/{first}").json()
        assert done["status"] == "completed" and done["run_while_paused"] is False
        assert (w.h.root / "replay" / done["filename"]).read_bytes() == fake.file_bytes
        assert "이어받습니다" in (done["resume_note"] or "")
        assert c.get("/api/replay/status").json()["admission"]["paused"] is True
        assert c.get("/api/replay/status").json()["solo_jobs"] == 0


def test_cancel_retry_and_old_record_default(rp):
    """취소·재시도는 표시를 지우고, 이전 저장소의 작업 기록도 run_while_paused를 bool로 보인다."""
    control(rp, True)
    a = analyze(rp, [DASH])
    ident = enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key="solo-cr-0001")[0]["id"]
    resume_job(rp, ident)
    assert status(rp)["solo_jobs"] == 1
    cancelled = rp.call("POST", f"/api/replay/jobs/{ident}/cancel").json()
    assert cancelled["status"] == "cancelled" and cancelled["run_while_paused"] is False
    assert status(rp)["solo_jobs"] == 0

    # 저장소에 run_while_paused가 True로 남아 있는 실패 작업도 재시도하면 False로 지워진다
    manager = rp.app.state.extensions.contexts["downloads"].service.manager
    def mark_solo():
        data = manager._get("job", OWNER, ident)
        data["run_while_paused"] = True
        manager._save("job", OWNER, data)
    rp.on_loop(mark_solo)
    retried = rp.call("POST", f"/api/replay/jobs/{ident}/retry").json()["jobs"][0]
    assert retried["status"] == "queued" and retried["run_while_paused"] is False

    # 이전 저장소처럼 키가 없는 작업도 공개 응답은 False다
    def drop_key():
        data = manager._get("job", OWNER, ident)
        data.pop("run_while_paused", None)
        manager._save("job", OWNER, data)
    rp.on_loop(drop_key)
    assert job(rp, ident)["run_while_paused"] is False
    listed = rp.client.get("/api/replay/jobs").json()["jobs"]
    assert next(j for j in listed if j["id"] == ident)["run_while_paused"] is False
