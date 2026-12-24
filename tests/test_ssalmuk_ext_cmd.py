"""시청 확장: 명령과 화면 보기."""

import os

import pytest

from ssalmuk_fake_worker import PNG
from ssalmuk_fixtures import fresh_watch_probe, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P


def cmd_files(s):
    return sorted(p.name for p in (s.q / P.CMD).iterdir())


def test_send_reads_result_and_removes_done(watch_site):
    with watch_site() as s:
        s.live()
        r = s.call("POST", "/api/watch/cmd", json={"name": "reload"})
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        doc = s.w.cmds()[0]
        assert doc == {"version": P.VERSION, "id": cid, "name": "reload", "args": {}, "at": int(s.clock())}
        assert s.state()["commands"]["pending"][0]["name"] == "reload"
        s.w.done(cid, msg="끝")
        s.beat()
        st = s.state()["commands"]
        assert st["pending"] == [] and st["recent"][0]["code"] == "done" and st["recent"][0]["code_text"] == "끝났습니다"
        assert s.w.lane(P.CMD_DONE) == []


def test_done_with_other_id_is_rejected(watch_site):
    with watch_site() as s:
        s.live()
        cid = s.call("POST", "/api/watch/cmd", json={"name": "shot"}).json()["id"]
        other = "f" * 32
        s.w.write_raw(P.CMD_DONE, f"{cid}.json", (
            '{"version": 2, "id": "%s", "ok": true, "code": "done", "msg": ""}' % other).encode())
        s.beat()
        assert s.state()["commands"]["pending"][0]["id"] == cid
        assert s.w.lane(P.CMD_DONE) == [] and s.svc.dropped["bad"] == 1


@pytest.mark.parametrize("body", [{"name": "skip"}, {"name": "ad_skip"}, {"name": "vnc"}, {"name": "cookie_clear"},
                                  {"name": "reload", "kind": "pause"}, {"name": "test", "kind": "nope"}, {}, {"name": 1}])
def test_unknown_names_400_and_no_file(watch_site, body):
    with watch_site() as s:
        s.live()
        assert s.call("POST", "/api/watch/cmd", json=body).status_code == 400
        assert cmd_files(s) == []


def test_test_command_only_on_dev_worker(watch_site):
    with watch_site(dev=False) as s:
        s.live()
        r = s.call("POST", "/api/watch/cmd", json={"name": "test", "kind": "pause"})
        assert r.status_code == 400 and cmd_files(s) == []


def test_test_command_on_dev_worker(watch_site):
    with watch_site(dev=True) as s:
        s.live()
        r = s.call("POST", "/api/watch/cmd", json={"name": "test", "kind": "pause"})
        assert r.status_code == 200
        assert s.w.cmds()[0]["args"] == {"kind": "pause"}


def test_not_ok_409_and_16_pending_429(watch_site):
    with watch_site() as s:
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 409
        s.live()
        for _ in range(16):
            assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 200
        assert s.call("POST", "/api/watch/cmd", json={"name": "reload"}).status_code == 429
        assert len(cmd_files(s)) == 16


def test_no_answer_after_720s_then_late_result(watch_site):
    with watch_site() as s:
        s.live()
        cid = s.call("POST", "/api/watch/cmd", json={"name": "restart"}).json()["id"]
        for _ in range(8):
            s.clock.advance(91)
            s.beat()
        st = s.state()["commands"]
        assert st["pending"] == [] and st["recent"][0]["code"] == "no_answer"
        assert "응답이 없습니다" in st["recent"][0]["code_text"]
        assert cmd_files(s) == [f"{cid}.json"]  # 자기 파일은 손대지 않는다
        s.w.done(cid, ok=False, code="expired")
        s.beat()
        st = s.state()["commands"]
        assert st["recent"][0]["code"] == "expired" and len(st["recent"]) == 1
        assert s.w.lane(P.CMD_DONE) == []


def test_view_not_sent_while_previous_pending(watch_site):
    with watch_site() as s:
        s.live()
        assert s.call("POST", "/api/watch/cmd", json={"name": "view"}).json()["id"]
        r = s.call("POST", "/api/watch/cmd", json={"name": "view"})
        assert r.status_code == 200 and r.json() == {"id": None, "skipped": "pending"}
        assert len(cmd_files(s)) == 1


def test_shot(watch_site):
    with watch_site() as s:
        s.live()
        assert s.client.get("/api/watch/shot").status_code == 404
        s.w.shot()
        r = s.client.get("/api/watch/shot")
        assert r.status_code == 200 and r.content == PNG
        assert r.headers["content-type"] == "image/png" and r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        s.w.shot(b"GIF89a" + b"0" * 20)
        assert s.client.get("/api/watch/shot").status_code == 404
        s.w.shot(PNG + b"0" * (2 * P.SHOT_MAX))
        assert s.client.get("/api/watch/shot").status_code == 404
        (s.q / P.SHOT).unlink()
        os.mkfifo(s.q / P.SHOT)
        assert s.client.get("/api/watch/shot").status_code == 404
        (s.q / P.SHOT).unlink()
        outside = s.tmp_path / "x.png"
        outside.write_bytes(PNG)
        (s.q / P.SHOT).symlink_to(outside)
        assert s.client.get("/api/watch/shot").status_code == 404
