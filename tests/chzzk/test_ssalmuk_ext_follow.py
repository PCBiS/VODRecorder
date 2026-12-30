"""시청 확장: 팔로잉 씨앗(D3). 녹화기 로그인으로 1시간마다·로그인이 바뀔 때 받고 /watchq/followings.json에 쓴다."""

import json
import os

from ssalmuk_fixtures import Clock, WatchSite, fresh_watch_probe, rec_channel, rec_login, watch_site  # noqa: F401
from ssalmuk_worker import follow as F
from ssalmuk_worker import protocol as P

IDS = [f"{i:02x}" * 16 for i in range(1, 6)]


def body(ids=IDS[:3], names=("하나", "둘", "셋")):
    rows = [{"channelId": cid, "channel": {"channelName": n, "openLive": i == 0}} for i, (cid, n) in enumerate(zip(ids, names))]
    return {"code": 200, "content": {"totalCount": len(rows), "followingList": rows}}


def serve(server, doc, status=200, seen=None):
    def handle(path, headers):
        if path.split("?", 1)[0].endswith(F.PATH):
            if seen is not None:
                seen.append({"path": path, "cookie": headers.get("Cookie") or ""})
            return status, {"Content-Type": "application/json"}, [json.dumps(doc).encode()]
        return None

    server.extra_get = handle


def once(s):
    return s.client.portal.call(s.svc.follow_once)


def queue_followings(s):
    with open(s.q / P.FOLLOWINGS, "rb") as f:
        return P.check_followings(json.loads(f.read()))


def test_fetch_store_file_and_hourly(watch_site, server):
    seen = []
    serve(server, body(), seen=seen)
    with watch_site() as s:
        values = rec_login(s)
        rec_channel(s, IDS[1], "녹화 채널")
        s.live()
        assert once(s) == "ok"
        assert len(seen) == 1 and "size=505" in seen[0]["path"] and "sortType=FOLLOW" in seen[0]["path"]
        assert all(v in seen[0]["cookie"] for v in values.values())  # 녹화기와 같은 로그인
        doc = queue_followings(s)
        # 1순위(녹화 채널 IDS[1])는 2순위 씨앗에 넣지 않는다
        assert [x["id"] for x in doc["list"]] == [IDS[0], IDS[2]] and doc["list"][0]["open"] is True and doc["exclude"] == []
        c = s.client.get("/api/watch/config").json()
        assert c["follow"]["n"] == 2 and c["follow"]["in_group"] == 1 and c["follow"]["result"] == "ok"
        assert [x["id"] for x in c["follow"]["list"]] == [IDS[0], IDS[2]] and [x["collect"] for x in c["follow"]["list"]] == [True] * 2
        assert [(r["id"], r["following"]) for r in c["group"]] == [(IDS[1], True)]
        # 한 시간 안에는 다시 받지 않는다
        s.clock.advance(1800)
        assert once(s) is None and len(seen) == 1
        s.clock.advance(1801)
        assert once(s) == "ok" and len(seen) == 2
        # 뺀 채널은 followings.json의 exclude에 실린다(작업기 다리가 거른다)
        assert s.call("POST", "/api/watch/collect", json={"id": IDS[2], "collect": False}).status_code == 200
        assert queue_followings(s)["exclude"] == [IDS[2]]
        # 값은 데이터 폴더·로그 어디에도 없다(보관 파일에는 로그인 열쇠만)
        cache = (s.data_dir / "followings.json").read_text()
        assert all(v not in cache for v in values.values()) and all(v not in s.log_text() for v in values.values())
        assert os.stat(s.data_dir / "followings.json").st_mode & 0o077 == 0
        assert "팔로잉 3개를 받았다" in s.log_text()


def test_login_change_fetches_again(watch_site, server):
    seen = []
    serve(server, body(), seen=seen)
    with watch_site() as s:
        rec_login(s, "a")
        s.live()
        assert once(s) == "ok"
        assert once(s) is None
        new = rec_login(s, "b")
        s.step(sec=5.1)
        assert once(s) == "ok" and all(v in seen[-1]["cookie"] for v in new.values())


def test_no_login_no_fetch(watch_site, server):
    seen = []
    serve(server, body(), seen=seen)
    with watch_site() as s:
        s.live()
        assert once(s) is None and seen == []
        doc = queue_followings(s)
        assert doc["list"] is None  # 아직 받지 않았다(작업기 핵심은 Chrome 탭이 있을 때 스스로 받는다)


def test_failure_keeps_old_list_and_logs_code(watch_site, server):
    serve(server, body())
    with watch_site() as s:
        rec_login(s)
        s.live()
        assert once(s) == "ok"
        serve(server, {"code": 401, "message": "로그인 필요"}, status=401)
        s.clock.advance(3601)
        assert once(s) == "http_401"
        assert [x["id"] for x in queue_followings(s)["list"]] == IDS[:3]
        assert s.client.get("/api/watch/config").json()["follow"]["result"] == "http_401"
        assert "팔로잉을 받지 못했다(http_401)" in s.log_text()
        serve(server, {"code": 200, "content": {"followingList": "x"}})
        s.clock.advance(3601)
        assert once(s) == "unparsable"


def test_restart_keeps_the_hour(tmp_path, server, tools, fresh_watch_probe):
    seen = []
    serve(server, body(), seen=seen)
    clock = Clock()
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s:
        rec_login(s)
        s.live()
        assert once(s) == "ok"
    clock.advance(600)
    with WatchSite(tmp_path, server, tools, fresh_watch_probe, clock=clock) as s2:
        s2.live()
        assert once(s2) is None and len(seen) == 1
        assert [x["id"] for x in queue_followings(s2)["list"]] == IDS[:3]  # 보관한 목록으로 다시 쓴다


def test_uses_recorder_request_gate(watch_site):
    got = {}

    async def fake(cfg, values, gate):
        got["gate"] = gate
        return [{"id": IDS[0], "name": "x", "open": False}], "ok"

    with watch_site() as s:
        rec_login(s)
        s.live()
        s.svc.follow_fetch = fake
        assert once(s) == "ok"
        assert got["gate"] is not None and hasattr(got["gate"], "slot")


def test_file_rewritten_when_removed(watch_site, server):
    serve(server, body())
    with watch_site() as s:
        rec_login(s)
        s.live()
        once(s)
        (s.q / P.FOLLOWINGS).unlink()
        s.step(sec=10.1)
        assert [x["id"] for x in queue_followings(s)["list"]] == IDS[:3]


def test_parse_and_url():
    assert F.url("https://api.example.test/") == "https://api.example.test" + F.PATH + "?page=0&size=505&sortType=FOLLOW"
    assert F.parse(200, body()) == [{"id": IDS[0], "name": "하나", "open": True}, {"id": IDS[1], "name": "둘", "open": False},
                                    {"id": IDS[2], "name": "셋", "open": False}]
    bad_id = {"code": 200, "content": {"followingList": [{"channelId": "XYZ"}, {"channelId": IDS[0]}, {"channelId": IDS[0]}, 5]}}
    assert F.parse(200, bad_id) == [{"id": IDS[0], "name": "", "open": False}]
    live = {"code": 200, "content": {"followingList": [{"channelId": IDS[0], "liveInfo": {"liveTitle": "방송"}}]}}
    assert F.parse(200, live)[0]["open"] is True
    many = {"code": 200, "content": {"followingList": [{"channelId": f"{i:032x}"} for i in range(600)]}}
    assert len(F.parse(200, many)) == P.FOLLOW_LIST_MAX
    for st, doc in ((401, body()), (200, {"code": 401}), (200, []), (200, {"code": 200, "content": None})):
        assert F.parse(st, doc) is None


def test_group_channels_not_repeated_as_follows(watch_site, server):
    """1순위(수집 그룹)에 있는 채널은 2순위 팔로우(설정 목록·시청 탭·개수·followings.json)에 다시 나오지 않는다.
    자동 녹화가 꺼진 녹화 채널은 1순위 목록에만 보이고(팔로우 중 표시), 시청 후보는 2순위 씨앗으로 남는다."""
    serve(server, body(IDS[:4], ("하나", "둘", "셋", "넷")))
    with watch_site() as s:
        rec_login(s)
        s.live()
        assert once(s) == "ok"
        assert [x["id"] for x in queue_followings(s)["list"]] == IDS[:4]
        rec_channel(s, IDS[0], "녹화 하나")
        rec_channel(s, IDS[3], "꺼진 녹화", auto=False)
        s.step(sec=5.1)
        # 1순위가 바뀌면 followings.json을 곧바로 다시 쓴다
        assert [x["id"] for x in queue_followings(s)["list"]] == [IDS[1], IDS[2], IDS[3]]
        c = s.client.get("/api/watch/config").json()
        assert [x["id"] for x in c["follow"]["list"]] == [IDS[1], IDS[2]] and c["follow"]["n"] == 2 and c["follow"]["in_group"] == 2
        assert {r["id"]: r["following"] for r in c["group"]} == {IDS[0]: True, IDS[3]: True}
        assert s.client.get("/api/watch/state").json()["follow"]["n"] == 3  # 작업기에 넘긴 2순위 수
        # 시청 탭: 작업기가 옛 channels.json에 1순위 채널을 팔로우로도 적어 두었어도 다시 보이지 않는다
        s.w.channels(group=[{"id": IDS[0], "name": "녹화 하나", "live": True, "following": False}],
                     follows=[{"id": IDS[0], "name": "녹화 하나"}, {"id": IDS[1], "name": "둘"}])
        s.svc.channels_cache = None
        v = s.client.get("/api/watch/channels").json()
        assert [r["id"] for r in v["group"]] == [IDS[0]] and v["group"][0]["following"] is True
        assert [r["id"] for r in v["follows"]] == [IDS[1]]
