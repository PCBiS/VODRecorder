"""씨미 영상 주소 규칙 (test_stream_hosts.py에서 떼어 옮김)."""

import json

from live_recorder.downloads import media
from live_recorder.platforms.cime import page
from live_recorder.platforms.cime.media import common
from test_stream_hosts import NEW, dns  # noqa: F401


def test_cime_signed_cookie_never_leaves_cime(monkeypatch):
    s = common.SignedCookies("vod", "501", None, "https://ci.me/@a/vods/501", clock=lambda: 1.0)
    s.values, s.path, s.refresh_at = {n: "v" for n in common.SIGN_NAMES}, "/", 9.0
    common.setup()
    assert s.headers("https://cdn2.ci.me/vod/1.m4s")["Cookie"]
    assert s.headers(NEW + "/vod/1.m4s") == {} and media.host_ok(NEW + "/vod/1.m4s")
    assert s.headers("https://ci.me.evil.test/vod/1.m4s") == {}


def test_cime_live_is_not_confused_with_a_replay():
    """화면에는 같은 채널의 다시보기도 ACTIVE로 들어 있다. 순서와 상관없이 방송만 고른다."""
    ch = {"id": "7", "slug": "a", "name": "A"}
    replay = {"id": "1", "state": "ACTIVE", "duration": 5000, "playback": {"url": "replay", "duration": 5000}, "channel": ch}
    live = {"id": "2", "state": "ACTIVE", "openedAt": "2026-12-24T00:00:00Z", "playback": {"url": "live"}, "channel": ch}
    html = lambda *items: "<script>" + json.dumps({"x": items}) + "</script>"  # noqa: E731
    assert page.find_live(html(replay, live), "7")["playback"]["url"] == "live"
    assert page.find_live(html(live, replay), "7")["playback"]["url"] == "live"
    assert page.find_live(html(replay), "7") is None
    assert page.find_live(html(dict(live, duration=0)), "7")["playback"]["url"] == "live"  # 빈 길이는 방송으로 본다
