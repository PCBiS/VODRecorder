"""허브가 고른 값과 플랫폼이 적용한 값의 차이를 보이는 것: 목록의 `pending`·`running`, 상태 주소."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from live_recorder.core import link
from live_recorder.hub import statelink
from test_hub_web import site  # noqa: F401  (fixture)

BOOT = link.new_boot(time.time_ns())


def _row(client, platform="chzzk"):
    return next(r for r in client.get("/api/platforms").json()["platforms"] if r["id"] == platform)


def _one(client, platform="chzzk"):
    return client.get(f"/status/{platform}").json()


def _report(s, client, platform="chzzk", *, seq, applied=0, selected=False, **over):
    response = s.report(client, platform, generation=BOOT, seq=seq, applied_selection=applied, selected=selected, **over)
    assert response.status_code == 200, response.text


def test_rows_tell_whether_the_platform_has_applied_the_choice(site):  # noqa: F811
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        # 보고가 없으면 모른다
        assert _row(client)["open"] is False
        assert (_row(client)["pending"], _row(client)["running"]) == (None, None)
        assert _one(client) == {"platform": "chzzk", "state": "waiting", "selected": False, "pending": None}
        # 고른 적이 없으면(번호 0) 기다리는 것이 없다
        _report(s, client, seq=1)
        assert (_row(client)["pending"], _row(client)["running"]) == (False, False)
        # 허브가 정한 적이 없으면(번호 0) 플랫폼의 적용 번호가 달라도 대기가 아니다(저장 선택을 알리지 않아 잇지 않은 경우)
        _report(s, client, "cime", seq=1, applied=3)
        assert (_row(client, "cime")["chosen"], _row(client, "cime")["pending"]) == (False, False)
        assert _row(client)["open"] is False
        # 켰는데 아직 적용 전
        assert s.change(client, "POST", "/api/platforms/chzzk/enable").json()["platform"]["pending"] is True
        assert (_row(client)["pending"], _row(client)["running"]) == (True, False)
        assert _one(client)["pending"] is True
        # 적용했다
        assert _row(client)["open"] is True
        _report(s, client, seq=2, applied=1, selected=True)
        assert (_row(client)["pending"], _row(client)["running"]) == (False, True)
        assert _one(client) == {"platform": "chzzk", "state": "ok", "selected": True, "pending": False}
        # 껐는데 플랫폼은 계속 일한다
        s.change(client, "POST", "/api/platforms/chzzk/disable")
        _report(s, client, seq=3, applied=1, selected=True)
        row = _row(client)
        assert (row["selected"], row["pending"], row["running"]) == (False, True, True)
        assert _one(client)["pending"] is True
        # 보고가 끊기면 모른다(옛 보고를 지금 상태로 보이지 않는다)
        assert _row(client)["open"] is True
        s.mono += statelink.STALE_AFTER + 1
        row = _row(client)
        assert (row["state"], row["pending"], row["running"]) == ("lost", None, None)
        assert _one(client)["pending"] is None
        assert _row(client)["open"] is False


def test_hub_status_is_not_200_while_a_selected_platform_is_not_ok(site):  # noqa: F811
    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)

        def status():
            response = client.get("/status")
            body = response.json()
            assert set(body) == {"ok", "role", "platforms"} and body["role"] == "hub"
            assert body["ok"] is (response.status_code == 200)
            return response.status_code, body["platforms"]

        assert status() == (200, {"chzzk": "waiting", "cime": "waiting"})       # 고른 것이 없다
        _report(s, client, seq=1)
        s.store.choose("chzzk", True)
        assert status() == (200, {"chzzk": "ok", "cime": "waiting"})            # 고르지 않은 것은 죽어 있어도 된다
        _report(s, client, "cime", seq=1, opt_in=True)
        s.store.choose("cime", True, agree=True)
        assert status()[0] == 200
        _report(s, client, "cime", seq=2, opt_in=True, link_version=link.LINK_VERSION)
        s.mono += statelink.STALE_AFTER + 1
        _report(s, client, seq=2)
        assert status() == (503, {"chzzk": "ok", "cime": "lost"})
        s.change(client, "POST", "/api/platforms/cime/disable")
        assert status()[0] == 200


def test_hub_status_waiting_and_version_count_only_for_selected_platforms(site):  # noqa: F811
    from test_hub_statelink import make_report, signed

    s = site()
    with TestClient(s.app, follow_redirects=False) as client:
        s.store.choose("chzzk", False)
        other = link.LINK_VERSION + 1
        headers, wire = signed(s.peers["cime"], make_report("cime", generation=BOOT, link_version=other),
                               now=int(s.receiver.clock()), version=other)
        assert client.post(statelink.STATE_PATH, content=wire,
                           headers={**headers, "Content-Type": "application/json"}).status_code == 200
        assert client.get("/status").status_code == 200                          # 판이 달라도 고르지 않았다
        s.store.observe("cime", applied_number=1, applied_selected=True, opt_in=False)
        assert client.get("/status").status_code == 503                          # 고른 것이 판 불일치
        s.store.choose("cime", False)
        s.store.observe("chzzk", applied_number=0, applied_selected=False, opt_in=False)
        s.store.choose("chzzk", True)
        assert client.get("/status").status_code == 503                          # 고른 것이 아직 보고 없음
