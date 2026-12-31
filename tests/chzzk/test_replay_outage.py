"""외부 회선이 끊긴 동안의 일시정지·재개·받기. 가짜 서버가 응답 없이 연결을 끊거나(drop) 아무것도 보내지 않는다(hang)."""

import threading
import time

import pytest

from live_recorder.downloads import resume
from conftest import REPLAY_EXTENSIONS
from replay_fake import FakeVod
from test_replay import DASH, FAST, analyze, enqueue, job, replay_dir, vod_media, wait_job  # noqa: F401
from test_replay_pause import FILE_Q, logs, pause, resume_job, start_slow_file_job, work_of
from test_web import Web


class Line:
    """회선. up이면 그대로, drop이면 응답 없이 끊고, hang이면 풀릴 때까지 한 바이트도 주지 않는다."""

    def __init__(self, fake):
        self.fake, self.mode, self.free = fake, "up", threading.Event()
        self.hits = 0  # 끊긴 동안 닿은 요청과 흘러나오던 응답
        self.asked = 0  # 끊긴 동안 새로 들어온 요청만
        self.free.set()
        handle, slow = fake.handle, fake._slow

        def gated(path, headers):
            self.asked += self.mode != "up"
            self._pass()
            return handle(path, headers)

        def body(data):
            for chunk in slow(data):
                self._pass()
                yield chunk

        fake._slow = body
        fake.server.extra_get = gated

    def _pass(self):
        if self.mode == "up":
            return
        self.hits += 1
        if self.mode == "hang":
            self.free.wait(120)
        raise ConnectionResetError("line down")

    def cut(self, mode="drop"):
        self.free.clear()
        self.mode = mode

    def restore(self):
        self.mode = "up"
        self.free.set()


@pytest.fixture
def rp(tmp_path, server, tools, vod_media):  # noqa: F811
    fake = FakeVod(server, vod_media)
    with Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS) as w:
        w.fake, w.line = fake, Line(fake)
        w.login()
        try:
            yield w
        finally:
            w.line.restore()


def covered(w, ident):
    state = resume.load(work_of(w, ident))
    return resume.covered(state["done"]) if state else 0


def finished_same(w, ident):
    w.fake.delay = 0
    done = wait_job(w, ident)
    assert done["status"] == "completed", (done, logs(w, ident))
    assert (replay_dir(w) / done["filename"]).read_bytes() == w.fake.file_bytes
    return done


@pytest.mark.parametrize("mode", ["drop", "hang"])
def test_outage_while_paused_is_harmless(rp, mode):
    ident = start_slow_file_job(rp)
    pause(rp, ident)
    have = covered(rp, ident)
    rp.line.cut(mode)
    time.sleep(1)  # 일시정지 직전에 서버가 보내던 응답이 끊기는 것은 새 요청이 아니다
    before = rp.line.hits
    time.sleep(3)
    assert job(rp, ident)["status"] == "paused" and rp.line.hits == before and covered(rp, ident) == have > 0
    rp.line.restore()
    resume_job(rp, ident)
    assert "이어받습니다" in finished_same(rp, ident)["resume_note"]


@pytest.mark.parametrize("mode", ["drop", "hang"])
def test_pause_during_outage_keeps_partial(rp, mode):
    ident = start_slow_file_job(rp)
    rp.line.cut(mode)
    time.sleep(2)
    began = time.monotonic()
    assert pause(rp, ident)["status"] == "paused"
    assert time.monotonic() - began < 8 and covered(rp, ident) > 0
    rp.line.restore()
    resume_job(rp, ident)
    assert "이어받습니다" in finished_same(rp, ident)["resume_note"]


def test_resume_during_outage_keeps_partial(rp):
    ident = start_slow_file_job(rp)
    pause(rp, ident)
    have = covered(rp, ident)
    rp.line.cut()
    resume_job(rp, ident)
    rp.wait(lambda: rp.line.hits > 0, timeout=20, what="끊긴 회선에 요청")
    time.sleep(3)
    print("단절 중 재개:", job(rp, ident)["status"], logs(rp, ident)[-3:])
    assert work_of(rp, ident).exists() and covered(rp, ident) >= have, (job(rp, ident), logs(rp, ident))


def test_short_outage_while_receiving_recovers(rp):
    ident = start_slow_file_job(rp)
    rp.line.cut()
    time.sleep(5)
    rp.line.restore()
    finished_same(rp, ident)


def test_long_outage_does_not_drain_queue(rp):
    rp.call("PATCH", "/api/settings", json={"replay_connections": 4})
    ident = start_slow_file_job(rp)
    a = analyze(rp, [DASH])
    rest = [enqueue(rp, a, [{"url": DASH, "quality": FILE_Q}], key=f"outage-rest-{i:04d}")[0]["id"] for i in range(3)]
    have = covered(rp, ident)
    rp.line.cut()
    time.sleep(60)
    states = [job(rp, i)["status"] for i in (ident, *rest)]
    print("60초 단절 뒤 상태:", states, logs(rp, ident)[-3:])
    assert "failed" not in states, states
    assert covered(rp, ident) >= have


def test_hls_fast_resume_during_outage_keeps_segments(rp):
    """HLS형(FAST): 단절 중 재개해도 받아 둔 조각이 그대로 남고, 복구 뒤 이어받아 원본과 같게 끝낸다."""
    a = analyze(rp, [FAST])
    q = a["items"][0]["qualities"][0]["id"]
    baseline = wait_job(rp, enqueue(rp, a, [{"url": FAST, "quality": q}], key="fast-outage-base")[0]["id"])
    assert baseline["status"] == "completed", baseline
    rp.fake.segments.clear()
    rp.fake.delay = 0.15
    ident = enqueue(rp, a, [{"url": FAST, "quality": q}], key="fast-outage-0001")[0]["id"]
    seg_dir = work_of(rp, ident) / "seg"
    rp.wait(lambda: seg_dir.is_dir() and len([p for p in seg_dir.iterdir() if p.suffix == ".ts"]) >= 8, timeout=30, what="조각")
    pause(rp, ident)
    have = sorted(p.name for p in seg_dir.iterdir() if p.suffix == ".ts")
    assert len(have) >= 8
    rp.line.cut()
    resume_job(rp, ident)
    rp.wait(lambda: rp.line.hits > 0, timeout=20, what="끊긴 회선에 요청")
    held = rp.wait(lambda: (j := job(rp, ident))["status"] == "paused" and j.get("pause_reason") == "network" and j,
                   timeout=20, what="회선 대기 일시정지")
    assert held["partial_bytes"] > 0
    assert sorted(p.name for p in seg_dir.iterdir() if p.suffix == ".ts") == have
    gate = rp.client.get("/api/replay/status").json()["admission"]
    assert gate["open"] is False and gate["reason"] == "network" and gate["suspend"] is False
    assert gate["reason_label"] == "회선 연결 대기" and gate["retry_at"]
    # 복구 뒤 재개를 누르면 30초를 기다리지 않고 바로 이어받아 끝낸다
    rp.line.restore()
    rp.fake.delay = 0
    began = time.monotonic()
    resume_job(rp, ident)
    done = wait_job(rp, ident)
    assert time.monotonic() - began < 20, "재개 시 회선 대기를 바로 풀고 다시 시도해야 한다"
    assert done["status"] == "completed", done
    assert "받아 둔 조각" in (done["resume_note"] or "")
    assert (replay_dir(rp) / done["filename"]).read_bytes() == (replay_dir(rp) / baseline["filename"]).read_bytes()


@pytest.mark.parametrize(("api_status", "expected_code"), [(503, "engine_operation_failed"), (401, "login_required")])
def test_resume_keeps_partial_when_analyze_fails_non_network(rp, api_status, expected_code):
    """분석이 5xx·로그인 필요로 실패할 때 failed로 알리되 부분 파일은 남기고, 복구 뒤 재시도로 이어받는다."""
    ident = start_slow_file_job(rp, key=f"analyze-fail-{api_status}")
    pause(rp, ident)
    have = covered(rp, ident)
    assert have > 0
    real_handle = rp.fake.server.extra_get
    fail_api = {"on": True}

    def gated(path, headers):
        if fail_api["on"] and path.startswith("/api/service/v2/videos/"):
            return api_status, {"Content-Type": "application/json"}, [b'{"code":500}']
        return real_handle(path, headers)

    rp.fake.server.extra_get = gated
    resume_job(rp, ident)
    failed = wait_job(rp, ident, statuses=("failed",))
    assert failed["status"] == "failed" and failed["error_code"] == expected_code, failed
    assert work_of(rp, ident).exists() and covered(rp, ident) >= have
    fail_api["on"] = False
    rp.fake.delay = 0
    assert rp.call("POST", f"/api/replay/jobs/{ident}/retry").status_code == 200
    done = finished_same(rp, ident)
    assert "이어받습니다" in (done["resume_note"] or "")


def test_admission_with_network_and_global_order():
    """with_network: 열려 있으면 닫고(suspend=False), 다른 이유로 닫혀 있으면 reasons 끝과 retry_at만 채운다. error 상태는 건드리지 않는다."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from live_recorder.downloads import admission
    from live_recorder.downloads.extension import SETTINGS

    def cfg(**kw):
        return SimpleNamespace(**{**{k: (s.default() if callable(s.default) else s.default) for k, s in SETTINGS.items()}, **kw})

    now = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
    retry = "2026-12-31T06:01:00+00:00"
    opened = admission.evaluate(cfg(), now)
    net = admission.with_network(opened, retry)
    assert net["open"] is False and net["reason"] == "network" and net["suspend"] is False
    assert net["reasons"] == ["network"] and net["reason_label"] == "회선 연결 대기" and net["retry_at"] == retry

    glob = admission.evaluate(cfg(replay_paused=True), now)
    both = admission.with_network(glob, retry)
    assert both["open"] is False and both["reason"] == "global" and both["suspend"] is True
    assert both["reasons"] == ["global", "network"] and both["reason_label"] == "전체 일시정지" and both["retry_at"] == retry

    spaced = admission.with_network(admission.with_space(glob, True), retry)
    assert spaced["reasons"] == ["global", "space", "network"] and spaced["reason"] == "global" and spaced["retry_at"] == retry

    errored = dict(admission.open_state(), open=False, reason="global", suspend=False, error="입장 상태를 읽지 못했습니다")
    assert admission.with_network(errored, retry) == errored


def _make_script_worker(tmp_path, media_file):
    """계획 JSON 파일에 따라 동작하는 시험용 수신 프로세스 스크립트."""
    import json
    import sys

    plan = tmp_path / "plan.json"
    calls = tmp_path / "calls.jsonl"
    script = tmp_path / "fake_worker.py"
    script.write_text(f"""
import json, shutil, sys, time
from pathlib import Path

task = json.loads(sys.stdin.read())
work = Path(sys.argv[sys.argv.index("--work-dir") + 1])
plan = json.loads(Path({str(plan)!r}).read_text())
url = task["url"]
with open({str(calls)!r}, "a") as f:
    f.write(json.dumps({{"t": time.monotonic(), "url": url, "had_prior": any(work.iterdir())}}) + "\\n")
spec = plan.get(url, plan.get("default", {{"action": "fail", "code": "network_down"}}))
if isinstance(spec, list):
    idx_file = Path({str(tmp_path / 'idx')!r} + "_" + url.rsplit("/", 1)[-1])
    i = int(idx_file.read_text()) if idx_file.exists() else 0
    idx_file.write_text(str(i + 1))
    spec = spec[min(i, len(spec) - 1)]
if spec.get("write_partial"):
    (work / "video.mp4").write_bytes(b"p" * int(spec["write_partial"]))
if spec.get("progress_bytes"):
    print(json.dumps({{"event": "progress", "bytes": int(spec["progress_bytes"]), "total": 100000}}), flush=True)
if spec.get("sleep"):
    time.sleep(float(spec["sleep"]))
action = spec["action"]
if action == "ok":
    shutil.copyfile({str(media_file)!r}, work / "video.mp4")
    print(json.dumps({{"event": "result", "data": {{"name": "video.mp4"}}}}), flush=True)
    sys.exit(0)
if action == "fail":
    ev = {{"event": "error", "code": spec["code"]}}
    if spec.get("keep_partial"):
        ev["keep_partial"] = True
    print(json.dumps(ev), flush=True)
    sys.exit(1)
sys.exit(1)
""", encoding="utf-8")
    return [sys.executable, str(script)], plan, calls


def _read_calls(calls_path):
    import json

    if not calls_path.exists():
        return []
    return [json.loads(line) for line in calls_path.read_text().splitlines() if line.strip()]


def _ensure_video_kind():
    from live_recorder.downloads import api
    from live_recorder.platforms.chzzk.replay.extension import VIDEO_KIND

    added = api.find_kind("video") is None
    if added:
        api.register_kind(VIDEO_KIND)
    return added


def _release_video_kind(added):
    from live_recorder.downloads import api

    if added:
        api.unregister_kind("video")


def _add_job(mgr, url, title="t"):
    from live_recorder.downloads.manager import OWNER

    j = mgr._new_job({"url": url, "platform": "chzzk", "kind": "video", "title": title, "quality": "q1",
                      "quality_label": "90p", "section": None, "duration_seconds": 120, "filename_hint": None})
    mgr._save("job", OWNER, j)
    mgr.wake["job"].set()
    return j["id"]


def test_network_backoff_grows_and_resets_on_progress_and_non_network(tmp_path, tools, vod_media):  # noqa: F811
    """기다림 간격이 단계대로 늘고, 바이트가 늘거나 네트워크가 아닌 결과로 끝나면 0으로 되돌아간다."""
    import asyncio
    import json
    from live_recorder.downloads.manager import OWNER, ReplayManager

    added = _ensure_video_kind()
    cmd, plan, calls = _make_script_worker(tmp_path, vod_media / "file.mp4")
    url1 = "https://chzzk.naver.com/video/1001"
    url2 = "https://chzzk.naver.com/video/1002"
    plan.write_text(json.dumps({
        url1: [
            {"action": "fail", "code": "network_down", "write_partial": 1000},
            {"action": "fail", "code": "network_down"},
            {"action": "fail", "code": "network_down"},
            {"action": "fail", "code": "network_down"},
            {"action": "fail", "code": "network_down", "progress_bytes": 5000},  # 바이트가 늘어 0으로 되돌린다
            {"action": "fail", "code": "network_down"},
            {"action": "ok"},
        ],
        url2: [
            {"action": "fail", "code": "network_down"},
            {"action": "fail", "code": "http_403"},  # 네트워크가 아닌 결과로 끝나 0으로 되돌린다
        ],
    }))

    async def run():
        m = ReplayManager(tmp_path / "state", tmp_path / "rec" / "replay", 0, worker_command=cmd,
                          download_base=tmp_path / "rec", ffprobe=tools[1], ffmpeg=tools[0],
                          poll=0.02, monitor_interval=0.05, network_backoff=(0.15, 0.35, 0.7, 1.0))
        await m.start()
        try:
            j1 = _add_job(m, url1)
            async with asyncio.timeout(20):
                while m.get_job(OWNER, j1)["status"] != "completed":
                    await asyncio.sleep(0.02)
            assert m._net_streak == 0 and m._net_fails == {}
            seen = [c for c in _read_calls(calls) if c["url"] == url1]
            assert len(seen) == 7
            gaps = [b["t"] - a["t"] for a, b in zip(seen, seen[1:])]
            # 1차(0.15) < 2차(0.35) < 3차(0.7) < 4차(1.0), 5차에서 바이트 증가로 리셋 → 5차 뒤 간격은 다시 1차(0.15) 수준
            assert gaps[0] < gaps[1] < gaps[2] < gaps[3], gaps
            assert gaps[3] >= 0.9, gaps
            assert gaps[4] < 0.45, gaps  # 바이트 증가 뒤 0.15s로 되돌아갔다
            # 네트워크가 아닌 결과(http_403)로 끝나면 연속 실패 수가 0으로 되돌아간다
            j2 = _add_job(m, url2)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, j2)["status"] != "failed":
                    await asyncio.sleep(0.02)
            assert m.get_job(OWNER, j2)["error_code"] == "http_403"
            assert m._net_streak == 0 and m._net_fails == {} and m.gate()["open"] is True
        finally:
            await m.close()

    try:
        asyncio.run(run())
    finally:
        _release_video_kind(added)


def test_dead_host_job_yields_to_next_job_after_five_failures(tmp_path, tools, vod_media):  # noqa: F811
    """한 작업의 호스트만 죽어 5번 연속 네트워크 실패하면 다음 작업을 먼저 보고 진행시킨다."""
    import asyncio
    import json
    from live_recorder.downloads.manager import OWNER, ReplayManager

    added = _ensure_video_kind()
    cmd, plan, calls = _make_script_worker(tmp_path, vod_media / "file.mp4")
    dead = "https://chzzk.naver.com/video/2001"
    alive = "https://chzzk.naver.com/video/2002"
    plan.write_text(json.dumps({
        dead: {"action": "fail", "code": "network_down"},
        alive: {"action": "ok", "progress_bytes": 1024},
    }))

    async def run():
        m = ReplayManager(tmp_path / "state", tmp_path / "rec" / "replay", 0, worker_command=cmd,
                          download_base=tmp_path / "rec", ffprobe=tools[1], ffmpeg=tools[0],
                          poll=0.02, monitor_interval=0.05, network_backoff=(0.05, 0.05, 0.05, 0.05))
        await m.start()
        try:
            j_dead = _add_job(m, dead, "dead")
            j_alive = _add_job(m, alive, "alive")
            async with asyncio.timeout(15):
                while m.get_job(OWNER, j_alive)["status"] != "completed":
                    await asyncio.sleep(0.02)
            order = [c["url"] for c in _read_calls(calls)]
            first_alive = order.index(alive)
            assert order[:first_alive] == [dead] * 5, order
            assert m.get_job(OWNER, j_dead)["status"] in ("paused", "running")
        finally:
            await m.close()

    try:
        asyncio.run(run())
    finally:
        _release_video_kind(added)


def test_user_pause_cancel_and_manual_resume_win_during_network_wait(tmp_path, tools, vod_media):  # noqa: F811
    """회선 대기 중에 사용자 일시정지·취소가 이기고, 재개를 누르면 기다림을 끝내고 바로 다시 시도한다."""
    import asyncio
    import json
    from live_recorder.downloads.manager import OWNER, ReplayManager

    added = _ensure_video_kind()
    cmd, plan, calls = _make_script_worker(tmp_path, vod_media / "file.mp4")
    u_pause = "https://chzzk.naver.com/video/3001"
    u_cancel = "https://chzzk.naver.com/video/3002"
    u_resume = "https://chzzk.naver.com/video/3003"
    plan.write_text(json.dumps({
        u_pause: {"action": "fail", "code": "network_down", "write_partial": 2048},
        u_cancel: {"action": "fail", "code": "network_down", "write_partial": 2048},
        u_resume: [{"action": "fail", "code": "network_down", "write_partial": 2048}, {"action": "ok"}],
    }))

    async def run():
        m = ReplayManager(tmp_path / "state", tmp_path / "rec" / "replay", 0, worker_command=cmd,
                          download_base=tmp_path / "rec", ffprobe=tools[1], ffmpeg=tools[0],
                          poll=0.02, monitor_interval=0.05, network_backoff=(0.3, 0.3))
        await m.start()
        try:
            # 1) 기다리는 중 사용자 일시정지: 간격이 지나도 다시 시작하지 않고 부분 파일은 남는다
            jp = _add_job(m, u_pause)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jp)["pause_reason"] != "network":
                    await asyncio.sleep(0.02)
            assert m.gate()["reason"] == "network" and m.gate()["retry_at"]
            paused = await m.pause(OWNER, jp)
            assert paused["status"] == "paused" and paused["pause_reason"] == "user"
            await asyncio.sleep(0.6)
            assert m.get_job(OWNER, jp)["pause_reason"] == "user"
            assert (m.work_root / jp / "video.mp4").exists()

            # 2) 기다리는 중 취소: 부분 파일까지 정리한다
            m._net_wake()
            jc = _add_job(m, u_cancel)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jc)["pause_reason"] != "network":
                    await asyncio.sleep(0.02)
            cancelled = await m.cancel(OWNER, jc)
            assert cancelled["status"] == "cancelled" and not (m.work_root / jc).exists()

            # 3) 긴 대기(300초) 중에 재개를 누르면 기다림을 끝내고 바로 다시 시도해 완료한다
            m.network_backoff = (300.0,)
            m._net_reset()
            jr = _add_job(m, u_resume)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jr)["pause_reason"] != "network":
                    await asyncio.sleep(0.02)
            assert m.gate()["reason"] == "network" and m.gate()["retry_at"]
            began = time.monotonic()
            await m.resume(OWNER, jr)
            assert m.gate()["open"] is True and m.gate()["retry_at"] is None
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jr)["status"] != "completed":
                    await asyncio.sleep(0.02)
            assert time.monotonic() - began < 5.0
            assert m.get_job(OWNER, jp)["pause_reason"] == "user"  # 사용자가 멈춘 작업은 그대로
        finally:
            await m.close()

    try:
        asyncio.run(run())
    finally:
        _release_video_kind(added)


def test_paused_network_survives_restart_and_shutdown_overlap(tmp_path, tools, vod_media):  # noqa: F811
    """paused·network는 재시작해도 부분 파일과 함께 남고 자동으로 다시 시도한다. 종료와 네트워크 실패가 겹쳐도 같다."""
    import asyncio
    import json
    from live_recorder.downloads.manager import OWNER, ReplayManager

    added = _ensure_video_kind()
    cmd, plan, calls = _make_script_worker(tmp_path, vod_media / "file.mp4")
    u_restart = "https://chzzk.naver.com/video/4001"
    u_overlap = "https://chzzk.naver.com/video/4002"
    state, root = tmp_path / "state", tmp_path / "rec" / "replay"

    async def phase1():
        plan.write_text(json.dumps({
            u_restart: {"action": "fail", "code": "network_down", "write_partial": 4096},
            u_overlap: {"action": "fail", "code": "network_down", "write_partial": 4096},
        }))
        m = ReplayManager(state, root, 0, worker_command=cmd, download_base=tmp_path / "rec",
                          ffprobe=tools[1], ffmpeg=tools[0], poll=0.02, monitor_interval=0.05,
                          network_backoff=(300.0,))
        await m.start()
        try:
            jr = _add_job(m, u_restart)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jr)["pause_reason"] != "network":
                    await asyncio.sleep(0.02)
            assert (m.work_root / jr / "video.mp4").exists()
        finally:
            await m.close()
        return jr

    async def phase2(jr):
        # 재시작하면 paused·network는 그대로 남고 자동으로 다시 시도한다
        plan.write_text(json.dumps({u_restart: {"action": "ok"}}))
        m = ReplayManager(state, root, 0, worker_command=cmd, download_base=tmp_path / "rec",
                          ffprobe=tools[1], ffmpeg=tools[0], poll=0.02, monitor_interval=0.05,
                          network_backoff=(300.0,))
        try:
            j = m.get_job(OWNER, jr)
            assert j["status"] == "paused" and j["pause_reason"] == "network"
            assert (m.work_root / jr / "video.mp4").exists() and jr in m.held
            await m.start()
            async with asyncio.timeout(10):
                while m.get_job(OWNER, jr)["status"] != "completed":
                    await asyncio.sleep(0.02)
            seen = [c for c in _read_calls(calls) if c["url"] == u_restart]
            assert seen[-1]["had_prior"] is True
        finally:
            await m.close()

    async def phase3_overlap():
        # 종료(stopping=True)와 수신 프로세스의 network_down이 겹쳐도 부분 파일을 지우지 않고 paused·network로 남긴다
        from live_recorder.downloads.errors import ReplayFailure

        m = ReplayManager(state, root, 0, worker_command=cmd, download_base=tmp_path / "rec",
                          ffprobe=tools[1], ffmpeg=tools[0], poll=0.02, monitor_interval=0.05,
                          network_backoff=(300.0,))
        jo = _add_job(m, u_overlap)
        real_op = m._operation

        closing = {}

        async def overlap_op(kind, owner, data, work):
            (work / "video.mp4").write_bytes(b"partial-bytes")
            closing["task"] = asyncio.create_task(m.close())
            await asyncio.sleep(0)
            assert m.stopping is True
            raise ReplayFailure("network_down")

        m._operation = overlap_op
        await m.start()
        async with asyncio.timeout(10):
            while "task" not in closing:
                await asyncio.sleep(0.02)
            await closing["task"]
        m._operation = real_op

        plan.write_text(json.dumps({u_overlap: {"action": "ok"}}))
        m2 = ReplayManager(state, root, 0, worker_command=cmd, download_base=tmp_path / "rec",
                           ffprobe=tools[1], ffmpeg=tools[0], poll=0.02, monitor_interval=0.05)
        try:
            j = m2.get_job(OWNER, jo)
            assert j["status"] == "paused" and j["pause_reason"] == "network"
            assert (m2.work_root / jo / "video.mp4").read_bytes() == b"partial-bytes"
            await m2.start()
            async with asyncio.timeout(10):
                while m2.get_job(OWNER, jo)["status"] != "completed":
                    await asyncio.sleep(0.02)
            seen = [c for c in _read_calls(calls) if c["url"] == u_overlap]
            assert seen[-1]["had_prior"] is True
        finally:
            await m2.close()

    try:
        jr = asyncio.run(phase1())
        asyncio.run(phase2(jr))
        asyncio.run(phase3_overlap())
    finally:
        _release_video_kind(added)


def test_manager_internal_timeout_fails_instead_of_network_pause(tmp_path, tools, vod_media):  # noqa: F811
    """관리자 내부의 TimeoutError(_validate_output의 ffprobe 제한 등)는 paused·network가 아니라 failed다."""
    import asyncio
    import json
    from live_recorder.downloads.manager import OWNER, ReplayManager

    added = _ensure_video_kind()
    cmd, plan, _ = _make_script_worker(tmp_path, vod_media / "file.mp4")
    u_val = "https://chzzk.naver.com/video/5001"
    u_op = "https://chzzk.naver.com/video/5002"
    plan.write_text(json.dumps({u_val: {"action": "ok"}, u_op: {"action": "ok"}}))

    async def run():
        m = ReplayManager(tmp_path / "state", tmp_path / "rec" / "replay", 0, worker_command=cmd,
                          download_base=tmp_path / "rec", ffprobe=tools[1], ffmpeg=tools[0],
                          poll=0.02, monitor_interval=0.05)

        async def slow_validate(*args, **kwargs):
            raise TimeoutError("ffprobe timed out")

        m._validate_output = slow_validate
        await m.start()
        try:
            j1 = _add_job(m, u_val)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, j1)["status"] not in ("failed", "paused"):
                    await asyncio.sleep(0.02)
            r1 = m.get_job(OWNER, j1)
            assert r1["status"] == "failed" and r1["error_code"] == "network_timeout", r1
            assert m._net_streak == 0 and m.gate()["open"] is True

            async def op_timeout(*args, **kwargs):
                raise TimeoutError("manager timeout")

            m._operation = op_timeout
            j2 = _add_job(m, u_op)
            async with asyncio.timeout(10):
                while m.get_job(OWNER, j2)["status"] not in ("failed", "paused"):
                    await asyncio.sleep(0.02)
            r2 = m.get_job(OWNER, j2)
            assert r2["status"] == "failed" and r2["error_code"] == "network_timeout", r2
            assert m._net_streak == 0 and m.gate()["open"] is True
        finally:
            await m.close()

    try:
        asyncio.run(run())
    finally:
        _release_video_kind(added)
