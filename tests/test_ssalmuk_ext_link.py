"""시청 확장: 작업기 상태 판정."""

import json

from ssalmuk_fixtures import fresh_watch_probe, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P


def files(q):
    return {p.name for p in q.iterdir()}


def test_absent_then_starting_then_ok(watch_site):
    with watch_site(telegram=False) as s:
        assert s.svc.state == "absent"
        st = s.state()
        assert st["link"]["state"] == "absent" and "작업기 소식이 없습니다" in st["link"]["text"]
        assert (s.q / P.CONFIG).exists() and (s.q / P.BUSY).exists()  # absent여도 config·busy는 쓴다
        s.w.hello()
        s.step(sec=5.1)
        assert s.svc.state == "starting", s.svc.code
        s.w.status()
        s.step(sec=2.1)
        assert s.svc.state == "starting" and s.state()["link"]["text"] == "작업기 소식을 확인하는 중입니다"
        s.w.status()
        s.step(sec=2.1)
        assert s.svc.state == "ok"
        assert s.state()["link"]["text"] == "동작 중"


def test_cmd_and_cookie_refused_until_ok(watch_site):
    with watch_site() as s:
        s.w.hello()
        s.w.status()
        s.step(sec=5.1)
        assert s.svc.state == "starting", s.svc.code
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 409
        assert not list((s.q / P.CMD).iterdir()) and not (s.q / P.COOKIE_INBOX).exists()


def test_dead_worker_files_stay_starting_then_stale(watch_site):
    """죽은 작업기의 hello·status가 남은 채 녹화기가 뜨면 seq가 바뀔 때까지 ok가 아니고 30초 뒤 stale이다."""
    def prepare(s):
        s.w.hello()
        s.w.status()

    with watch_site(prepare=prepare) as s:
        s.step(sec=2.1)
        assert s.svc.state == "starting", s.svc.code
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 409
        for _ in range(15):
            s.step(sec=2.1)
        assert s.svc.state == "stale"
        assert "응답하지 않습니다" in s.state()["link"]["text"]


def test_mismatch_writes_nothing(watch_site):
    def prepare(s):
        P.write_bytes(s.w.root, P.HELLO, json.dumps({"version": 99, "boot": s.w.boot}).encode(), P.HELLO_MAX)

    with watch_site(prepare=prepare) as s:
        assert s.svc.state == "mismatch"
        assert files(s.q) & {P.CONFIG, P.BUSY, P.COOKIE_INBOX} == set()
        assert s.call("POST", "/api/watch/rest", json={"hours": 1}).status_code == 409
        r = s.call("PUT", "/api/watch/config", json={"queue": {"paused": True}})
        assert r.status_code == 200  # 저장만 한다
        s.step(n=3, sec=5.1)
        assert files(s.q) & {P.CONFIG, P.BUSY} == set()
        assert not list((s.q / P.CMD).iterdir())
        assert "규약 판이 맞지 않습니다" in s.state()["link"]["text"]


def test_bad_files_and_boot_mismatch(watch_site):
    with watch_site() as s:
        P.write_bytes(s.w.root, P.HELLO, b"{not json", P.HELLO_MAX)
        s.step(sec=5.1)
        assert s.svc.state == "bad" and s.svc.code == "unparsable"
        assert "올바르지 않습니다(unparsable)" in s.state()["link"]["text"]
        s.w.hello()
        s.w.status(boot="0" * 16)
        s.step(sec=5.1)
        assert s.svc.state == "starting", s.svc.code
        for _ in range(8):
            s.w.status(boot="0" * 16)
            s.step(sec=5.1)
        assert s.svc.state == "bad" and s.svc.code == "boot_mismatch"
        busy_before = s.w.busy()["seq"]
        s.step(sec=5.1)
        assert s.w.busy()["seq"] > busy_before  # bad여도 busy는 쓴다


def test_no_root_and_back(watch_site):
    with watch_site() as s:
        s.live()
        moved = s.q.with_name("moved")
        s.q.rename(moved)
        s.step(sec=2.1)
        assert s.svc.state == "no_root"
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 503
        assert s.call("POST", "/api/watch/rest", json={"hours": 1}).status_code == 409
        moved.rename(s.q)
        s.step(sec=2.1)
        assert s.svc.state != "no_root"


def test_stale_notice_once_and_back(watch_site, server):
    with watch_site(telegram=True) as s:
        s.live()
        for _ in range(200):  # 400초 넘게 심장박동 없음
            s.step(sec=2.1)
        assert s.svc.state == "stale"
        counts = s.svc.alerts.public()
        assert counts.get("worker_stale", {}).get("queued") == 1
        s.beat()
        s.beat()
        assert s.svc.state == "ok"
        assert s.svc.alerts.public().get("worker_back", {}).get("queued") == 1
        s.beat()
        assert s.svc.alerts.public()["worker_back"]["queued"] == 1


def test_stale_notice_waits_300_seconds(watch_site):
    """worker_stale: stale이 된 뒤 300초가 지나야 한 번 알린다(바로 알리지 않는다)."""
    with watch_site(telegram=True) as s:
        s.live()
        while s.svc.state != "stale":
            s.step(sec=1.0)
        began = s.clock.mono()
        while s.clock.mono() - began < 290:
            s.step(sec=5.0)
        assert s.svc.state == "stale"
        assert s.svc.alerts.public().get("worker_stale", {}).get("queued", 0) == 0
        while s.clock.mono() - began <= 305:
            s.step(sec=5.0)
        assert s.svc.alerts.public().get("worker_stale", {}).get("queued") == 1


def test_worker_version_warning(watch_site):
    with watch_site() as s:
        s.w.worker = "0.0.1"
        s.live()
        st = s.state()
        assert "작업기 판(0.0.1)" in st["link"]["worker_version_warning"]
        assert any("작업기 판(0.0.1)" in a for a in st["alerts"])


def test_version_error_files_block_only_that_lane(watch_site):
    """판 오류 사건 파일은 지우지 않고 그 갈래만 막는다. link는 ok 그대로이고 busy·config는 이어 쓴다."""
    with watch_site() as s:
        s.live()
        bad = s.w.line("watch", ch="a" * 32, amount=1, v=P.VERSION + 1)
        name = s.w.events([bad])
        s.beat()
        assert name in s.w.lane(P.EVENTS)
        assert s.svc.state == "ok" and "events" in s.svc.blocked
        assert any("기록 판이 맞지 않아" in a for a in s.state()["alerts"])
        before = s.w.busy()["seq"]
        s.step(n=2, sec=5.1)
        s.w.status()
        assert s.w.busy()["seq"] > before
        # 파일이 사라지면 풀린다
        (s.q / P.EVENTS / name).unlink()
        s.beat()
        assert "events" not in s.svc.blocked
        # 다시 판 오류면 다시 막고, hello가 바뀌면 풀고 다시 읽는다
        name = s.w.events([s.w.line("watch", ch="a" * 32, amount=1, v=P.VERSION + 1)])
        s.beat()
        assert "events" in s.svc.blocked
        s.w.hello(worker="9.9.9")
        s.step(sec=5.1)
        s.beat()
        assert name in s.w.lane(P.EVENTS)  # 다시 읽었지만 판 오류라 그대로
        assert "events" in s.svc.blocked
