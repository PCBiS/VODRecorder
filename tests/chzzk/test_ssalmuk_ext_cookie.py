"""시청 확장: 녹화기 치지직 로그인을 작업기로 넘기기(D4: cookie.inbox 규약 그대로).

원문은 녹화기 자격 파일과 cookie.inbox(작업기가 곧 지운다) 말고는 어디에도 남지 않는다. 수동 쿠키 넣기 API는 없다.
"""

import io
import json
import os
import zipfile

import pytest

from ssalmuk_fixtures import (Clock, WatchSite, fresh_watch_probe, rec_login, rec_logout,  # noqa: F401
                              watch_site)
from ssalmuk_worker import protocol as P

from live_recorder.platforms.chzzk.watch import service as SV


def all_bytes(folder):
    out = b""
    for root, _, names in os.walk(folder):
        for n in names:
            p = os.path.join(root, n)
            if os.path.isfile(p) and not os.path.islink(p):
                with open(p, "rb") as f:
                    out += f.read()
    return out


def bundle(s) -> bytes:
    r = s.call("POST", "/api/logs/export", json={"range": "1"})
    assert r.status_code == 200, r.text
    out = b""
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for n in z.namelist():
            out += z.read(n)
    return out


def inbox(s):
    p = s.q / P.COOKIE_INBOX
    return json.loads(p.read_bytes()) if p.exists() else None


def taken(s, result="ok"):
    """작업기가 받고 결과를 싣는다. 결과는 받힌 것을 본 뒤에 새로 쓴 status에서만 받는다."""
    doc = s.w.take_cookie(result)
    s.beat()
    s.beat()
    return doc


def test_recorder_login_goes_to_worker_and_never_leaks(watch_site):
    with watch_site() as s:
        values = rec_login(s)
        s.live()
        doc = inbox(s)
        assert doc is not None and doc["version"] == P.VERSION
        assert json.loads(doc["text"]) == values  # {이름: 값}. 작업기 핵심이 받는 꼴
        taken(s)
        st = s.state()
        assert st["login"]["present"] is True and st["login"]["sent"] is True and st["login"]["worker_present"] is True
        assert st["login"]["saved_at"] and "로그인 사용 중" in st["login"]["text"]
        assert st["cookie"]["inbox"]["result"] == "ok"
        responses = [json.dumps(st, ensure_ascii=False)]
        for path in ("/api/watch/config", "/api/watch/channels", "/api/watch/events", "/api/watch/daily",
                     "/api/watch/balances", "/api/channels"):
            responses.append(s.client.get(path).text)
        responses.append(json.dumps(s.ext.diagnostics(None), ensure_ascii=False))
        s.svc.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for v in values.values():
            assert all(v not in t for t in responses)
            assert v.encode() not in all_bytes(s.data_dir)
            assert v.encode() not in all_bytes(s.h.cfg.log_dir)
            assert v.encode() not in bundle(s)
            assert v not in s.log_text()
            assert v.encode() not in all_bytes(s.q)  # 받힌 뒤에는 큐에도 없다


def test_same_key_is_not_sent_again_even_after_restart(tmp_path, server, tools, fresh_watch_probe):
    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        rec_login(s)
        s.live()
        taken(s)
        s.w.status_over["cookie"] = {"present": True, "names": ["A", "B"]}
        for _ in range(4):
            s.beat(sec=5.1)
        assert inbox(s) is None
        boot = s.w.boot
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        s2.w.boot = boot
        s2.w.status_over["cookie"] = {"present": True, "names": ["A", "B"]}
        s2.live()
        for _ in range(3):
            s2.beat(sec=5.1)
        assert inbox(s2) is None  # meta의 열쇠가 같다


def test_login_change_and_worker_reboot_send_again(watch_site):
    with watch_site() as s:
        rec_login(s, "a")
        s.live()
        taken(s)
        s.w.status_over["cookie"] = {"present": True, "names": ["A", "B"]}
        s.beat(sec=5.1)
        assert inbox(s) is None
        new = rec_login(s, "b")  # 쿠키 탭에서 바꿨다
        s.beat(sec=5.1)
        doc = inbox(s)
        assert doc is not None and json.loads(doc["text"]) == new
        taken(s)
        s.w.status_over["cookie"] = {"present": True, "names": ["A", "B"]}
        s.beat(sec=5.1)
        assert inbox(s) is None
        # 작업기가 새로 떠서 쿠키를 잃었다(boot가 다르고 present가 거짓)
        s.w.boot = "e" * 16
        s.w.status_over["cookie"] = {"present": False, "names": []}
        s.w.hello()
        s.beat(sec=5.1)
        s.beat(sec=5.1)
        doc = inbox(s)
        assert doc is not None and json.loads(doc["text"]) == new


def test_no_login_pauses_queue_and_clears_worker_cookie_once(watch_site):
    with watch_site() as s:
        s.w.status_over["cookie"] = {"present": True, "names": ["A", "B"]}
        s.live()
        s.beat(sec=5.1)
        assert inbox(s) is None
        assert s.w.config()["paused"] is True  # 큐에는 멈춤
        c = s.client.get("/api/watch/config").json()
        assert c["queue"]["paused"] is False  # 사용자 값은 그대로
        st = s.state()
        assert st["login"]["present"] is False and st["login"]["text"] == SV.NO_LOGIN_TEXT
        names = [d["name"] for d in s.w.cmds()]
        assert names == ["cookie_clear"]
        for _ in range(3):
            s.beat(sec=5.1)
        assert [d["name"] for d in s.w.cmds()] == ["cookie_clear"]  # 같은 boot에는 한 번
        # 로그인이 생기면 멈춤을 풀고 넘긴다
        rec_login(s)
        s.beat(sec=5.1)
        s.beat()
        assert inbox(s) is not None and s.w.config()["paused"] is False


def test_logout_withdraws_pending_inbox(watch_site):
    with watch_site() as s:
        rec_login(s)
        s.live()
        assert inbox(s) is not None
        rec_logout(s)
        s.beat(sec=5.1)
        assert inbox(s) is None and s.w.config()["paused"] is True
        assert "넘기던 쿠키를 거뒀다" in s.log_text()


def test_not_taken_after_10_minutes_waits_for_new_worker(watch_site):
    with watch_site() as s:
        rec_login(s)
        s.live()
        assert inbox(s) is not None
        for _ in range(7):
            s.clock.advance(90)
            s.beat()
        st = s.state()["cookie"]["inbox"]
        assert st["result"] == "not_taken" and st["result_text"] == "작업기가 받지 않았습니다"
        for _ in range(3):
            s.beat(sec=5.1)
        assert inbox(s) is None  # 같은 작업기에는 다시 넘기지 않는다(10분마다 되풀이하지 않게)
        s.w.boot = "f" * 16  # 작업기가 새로 떴다
        s.w.hello()
        s.beat(sec=5.1)
        s.beat(sec=5.1)
        assert inbox(s) is not None



@pytest.mark.parametrize("next_event", ["login", "boot", "late_result"])
def test_cookie_result_timeout_releases_wait(watch_site, next_event):
    with watch_site() as s:
        rec_login(s)
        s.live()
        assert (s.q / P.COOKIE_INBOX).exists()
        (s.q / P.COOKIE_INBOX).unlink()
        s.beat()
        for _ in range(7):
            s.beat(sec=10)
        status = s.state()["cookie"]["inbox"]
        assert status["pending"] is False
        assert status["result_text"] == "작업기가 결과를 알리지 않았습니다"
        s.beat(sec=5.1)
        assert not (s.q / P.COOKIE_INBOX).exists()

        if next_event == "login":
            rec_login(s, "changed")
        elif next_event == "boot":
            s.w.boot = "f" * 16
            s.w.hello()
        else:
            s.w.status_over["cookie"] = {"present": True, "inbox": {"at": s.w.iso(), "result": "ok"}}
        s.beat(sec=5.1)
        if next_event == "late_result":
            status = s.state()["cookie"]["inbox"]
            assert status["result"] == "ok" and status["result_text"] != "작업기가 결과를 알리지 않았습니다"
            assert not (s.q / P.COOKIE_INBOX).exists()
        else:
            assert (s.q / P.COOKIE_INBOX).exists()


def test_cookie_clear_is_sent_again_after_a_new_login(watch_site):
    with watch_site() as s:
        s.w.status_over["cookie"] = {"present": True}
        s.live()
        first, = s.w.cmds()
        assert first["name"] == "cookie_clear"
        (s.q / P.CMD / f'{first["id"]}.json').unlink()
        s.w.done(first["id"], name="cookie_clear")
        s.w.status_over["cookie"] = {"present": False}
        s.beat()

        rec_login(s)
        s.beat(sec=5.1)
        assert (s.q / P.COOKIE_INBOX).exists()
        taken(s)
        rec_logout(s)
        s.beat(sec=5.1)
        second, = s.w.cmds()
        assert second["name"] == "cookie_clear" and second["id"] != first["id"]


@pytest.mark.parametrize("worker_result", ["busy", "timeout", "error", None])
def test_cookie_clear_retries_after_unsuccessful_command(watch_site, worker_result):
    with watch_site() as s:
        s.w.status_over["cookie"] = {"present": True}
        s.live()
        first, = s.w.cmds()
        assert first["name"] == "cookie_clear"
        (s.q / P.CMD / f'{first["id"]}.json').unlink()
        if worker_result is None:
            for _ in range(24):
                s.beat(sec=30)
        else:
            s.w.done(first["id"], ok=False, code=worker_result, name="cookie_clear")
        s.beat(sec=1)
        assert not s.w.cmds()
        for _ in range(4):
            s.beat(sec=10)
        second, = s.w.cmds()
        assert second["name"] == "cookie_clear" and second["id"] != first["id"]
        (s.q / P.CMD / f'{second["id"]}.json').unlink()
        s.w.done(second["id"], name="cookie_clear")
        for _ in range(4):
            s.beat(sec=10)
        assert not s.w.cmds()


def test_worker_result_text_is_shown(watch_site):
    with watch_site() as s:
        rec_login(s)
        s.live()
        taken(s, "missing_names")
        st = s.state()
        assert st["cookie"]["inbox"]["result"] == "missing_names" and "이름이 없습니다" in st["cookie"]["inbox"]["result_text"]
        assert st["login"]["result"] == "missing_names"


def test_no_manual_cookie_routes(watch_site):
    with watch_site() as s:
        s.live()
        for path in ("/api/watch/cookie", "/api/watch/cookie/clear"):
            assert s.call("POST", path, json={"text": "a=b"}).status_code in (404, 405)
        assert not hasattr(s.svc, "put_cookie")


def test_startup_cleanup_and_watch_base_from_meta(tmp_path, server, tools, fresh_watch_probe):
    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        rec_login(s)
        s.live()
        written = s.svc.cookie_written_at
        assert written is not None
    os.utime(tmp_path / "watchq" / P.COOKIE_INBOX, (1, 1))  # mtime은 아주 옛날: 기준은 meta 값이어야 한다
    (tmp_path / "watchq" / f".{P.COOKIE_INBOX}.{'a' * 16}.tmp").write_text("x")
    (tmp_path / "watchq" / P.CMD / f".{'b' * 32}.json.{'c' * 16}.tmp").write_text("x")
    clock.advance(120)
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        names = os.listdir(s2.q)
        assert P.COOKIE_INBOX in names and not any(n.endswith(".tmp") for n in names)
        assert not any(n.endswith(".tmp") for n in os.listdir(s2.q / P.CMD))
        assert s2.svc.cookie_written_at == written and s2.state()["cookie"]["inbox"]["pending"] is True
        for _ in range(6):
            s2.clock.advance(90)
            s2.step()
        assert s2.state()["cookie"]["inbox"]["result"] == "not_taken"
