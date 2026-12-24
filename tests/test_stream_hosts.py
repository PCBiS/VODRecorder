"""영상 주소 규칙. 플랫폼이 준 새 CDN은 받고, 내부망 주소와 쿠키가 실린 요청은 막는다."""

import json
import socket

import httpx
import pytest

from live_recorder import logmask
from live_recorder.core import streamhost
from live_recorder.ext.cime_media import common
from live_recorder.ext.clips import clips
from live_recorder.ext.downloads import hls_transport, media
from live_recorder.ext.downloads.errors import ReplayFailure
from live_recorder.ext.replay import channel_list, chzzk_video
from live_recorder.ext.youtube_video import handler as yt
from live_recorder.platforms.base import host_allowed, stream_allowed
from live_recorder.platforms.cime import page
from live_recorder.recording import receiver

NEW = "https://edge-7.brand-new-cdn.test"
DNS = {"edge-7.brand-new-cdn.test": "93.184.216.34", "other.brand-new-cdn.test": "93.184.216.35",
       "inside.brand-new-cdn.test": "192.168.0.10", "meta.brand-new-cdn.test": "169.254.169.254",
       "six.brand-new-cdn.test": "fd00::1"}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    asked = []

    def lookup(host, port, *args, **kwargs):
        asked.append(host)
        if host not in DNS:
            raise socket.gaierror(-2, "unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (DNS[host], port))]

    monkeypatch.setattr(streamhost.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(streamhost, "_CACHE", {})
    monkeypatch.setattr(media, "NEW_HOSTS", [])
    old = media.ALLOWED_HOSTS, media.MEDIA_HEADERS
    yield asked
    media.configure(*old)


def test_new_public_cdn_is_accepted_and_asked_once(dns):
    for n in range(3):
        assert streamhost.allowed(f"{NEW}/a/{n}.m4s?x=1")
    assert dns == ["edge-7.brand-new-cdn.test"]
    assert streamhost.allowed("https://93.184.216.34/a.m3u8")
    assert not host_allowed(NEW + "/a", ("pstatic.net",)) and stream_allowed(NEW + "/a", ("pstatic.net",))


@pytest.mark.parametrize("url", [
    "https://inside.brand-new-cdn.test/a", "https://meta.brand-new-cdn.test/a", "https://six.brand-new-cdn.test/a",
    "https://unknown.brand-new-cdn.test/a", "https://192.168.0.10/a", "https://127.0.0.1/a", "https://[::1]/a",
    "https://[::ffff:10.0.0.1]/a", "https://169.254.169.254/a", "https://2130706433/a", "https://0x7f.1/a", "https://localhost/a",
    "http://edge-7.brand-new-cdn.test/a", "https://u:p@edge-7.brand-new-cdn.test/a", "https://edge-7.brand-new-cdn.test/a b",
    "https://edge-7.brand-new-cdn.test\\@evil.example/a", "https://edge-7.brand-new-cdn.test:99999/a", "file:///etc/passwd", "", None])
def test_private_or_malformed_addresses_are_refused(url):
    assert not streamhost.allowed(url)


def test_name_that_starts_pointing_inside_is_refused_after_the_cache(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(streamhost.time, "monotonic", lambda: clock[0])
    assert streamhost.allowed(NEW + "/a")
    monkeypatch.setitem(DNS, "edge-7.brand-new-cdn.test", "192.168.0.9")
    clock[0] += streamhost.CACHE_SECONDS + 1
    assert not streamhost.allowed(NEW + "/a")


def test_a_short_dns_outage_does_not_stop_a_host_already_seen(monkeypatch, dns):
    clock = [1000.0]
    monkeypatch.setattr(streamhost.time, "monotonic", lambda: clock[0])
    assert streamhost.allowed(NEW + "/a")
    monkeypatch.delitem(DNS, "edge-7.brand-new-cdn.test")
    clock[0] += streamhost.CACHE_SECONDS + 1
    asked = len(dns)
    assert all(streamhost.allowed(NEW + "/a") for _ in range(5)) and len(dns) == asked + 1  # 요청마다 묻지 않는다
    clock[0] += streamhost.RETRY_SECONDS + 1
    assert streamhost.allowed(NEW + "/a") and len(dns) == asked + 2
    monkeypatch.setitem(DNS, "edge-7.brand-new-cdn.test", "192.168.0.9")  # 조회가 돌아왔는데 내부망이면 막는다
    clock[0] += streamhost.RETRY_SECONDS + 1
    assert not streamhost.allowed(NEW + "/a")
    assert streamhost.check("https://never-seen.brand-new-cdn.test/a") == "unresolved"
    with pytest.raises(ReplayFailure, match="network_timeout"):  # 거부가 아니라 다시 해 볼 실패
        media.check_url("https://never-seen.brand-new-cdn.test/a")
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        media.check_url("https://inside.brand-new-cdn.test/a")


def _receiver(tmp_path, respond, **job):
    r = receiver.Receiver(dict(dict(output=str(tmp_path / "part"), master_url=NEW + "/live/master.m3u8",
                                    allowed_hosts=["pstatic.net"], stream_timeout=0.2, refresh_delay=0.01, segment_attempts=2), **job))
    r.client.close()
    r.client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True, event_hooks={"request": [r._check_host]})
    logs = []
    r.log = logs.append
    return r, logs


def test_live_recording_from_a_host_we_have_never_seen(tmp_path):
    def respond(request):
        assert request.headers.get("cookie") in (None, "edge=1")  # CDN이 스스로 준 것뿐
        path = request.url.path
        if path.endswith("master.m3u8"):
            return httpx.Response(200, headers={"Set-Cookie": "edge=1; Domain=brand-new-cdn.test; Path=/"}, text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=256x144\nhttps://other.brand-new-cdn.test/v/list.m3u8\n")
        if path.endswith("list.m3u8"):
            return httpx.Response(200, text="#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:1,\na.m4s\n#EXTINF:1,\nb.m4s\n#EXT-X-ENDLIST\n")
        return httpx.Response(200, content=path.rsplit("/", 1)[-1].encode() + b";")

    r, logs = _receiver(tmp_path, respond)
    assert r.run() == 0
    assert (tmp_path / "part").read_bytes() == b"init.mp4;a.m4s;b.m4s;"
    seen = [m for m in logs if "처음 보는 호스트" in m]
    assert len(seen) == 2 and "edge-7.brand-new-cdn.test" in seen[0] and "other.brand-new-cdn.test" in seen[1]


def test_one_hour_window_of_one_second_segments_is_read(tmp_path):
    """유튜브 초저지연 방송: 1초 조각 3,600개, 주소 하나가 1.4KB라 재생목록이 5MB다. 상한에 걸리면 녹화가 끊긴다."""
    lines = "".join(f"#EXTINF:1.0,\n/s/{n}/{'p' * 1380}.ts\n" for n in range(3600))

    def respond(request):
        if request.url.path.endswith(".m3u8"):
            return httpx.Response(200, text="#EXTM3U\n#EXT-X-TARGETDURATION:1\n" + lines + "#EXT-X-ENDLIST\n")
        return httpx.Response(200, content=b"x")

    r, _ = _receiver(tmp_path, respond)
    assert r.run() == 0 and r.video.segments >= 3 and r.gaps == 0


def test_receiver_never_sends_a_cookie_to_a_new_host(tmp_path):
    sent = []

    def respond(request):
        sent.append((request.url.host, request.headers.get("cookie")))
        given = {"Set-Cookie": "edge=1; Path=/"} if "pstatic" not in request.url.host else {"Set-Cookie": "site=1; Path=/"}
        return httpx.Response(200, text="ok", headers=given)

    r, _ = _receiver(tmp_path, respond)
    assert r.client.get("https://api.pstatic.net/x", headers={"Cookie": "a=b"}).status_code == 200
    assert r.client.get(NEW + "/x", headers={"Cookie": "a=b"}).status_code == 200
    assert r.client.get(NEW + "/y").status_code == 200  # CDN이 준 쿠키가 저장돼도 녹화가 끊기지 않는다
    assert sent == [("api.pstatic.net", "a=b"), ("edge-7.brand-new-cdn.test", None), ("edge-7.brand-new-cdn.test", "edge=1")]


def test_receiver_refuses_a_redirect_into_the_private_network(tmp_path):
    r, _ = _receiver(tmp_path, lambda request: httpx.Response(302, headers={"Location": "https://inside.brand-new-cdn.test/a"}))
    with pytest.raises(httpx.RequestError):
        r.client.get(NEW + "/x")


def _rewind_client(host):
    def respond(request):
        if request.url.path.startswith("/service/v2/videos/"):
            return httpx.Response(200, json={"code": 200, "content": {
                "videoTitle": "t", "duration": 10, "channel": {"channelName": "c"},
                "liveRewindPlaybackJson": json.dumps({"media": [{"mediaId": "HLS", "path": host + "/r/master.m3u8?hdnts=x"}]})}})
        return httpx.Response(200, text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=9,RESOLUTION=1920x1080\n1080p/list.m3u8\n")
    return httpx.Client(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("host, new", [("https://ex-nlive-slitvod-streaming.navercdn.com", []), (NEW, ["edge-7.brand-new-cdn.test"])])
def test_quick_replay_from_new_hosts(host, new):
    """방송 직후의 빠른 다시보기는 navercdn.com에서도 온다. 받을 수 있어야 한다."""
    chzzk_video.setup()
    video = chzzk_video.analyze_video("1", {"NID_AUT": "a"}, client=_rewind_client(host))
    assert [v.url for v in video.variants] == [host + "/r/1080p/list.m3u8"] and media.NEW_HOSTS == new


def test_thumbnail_from_a_new_host_is_shown_without_a_lookup(dns):
    chzzk_video.setup()
    video = chzzk_video.analyze_video("1", None, client=_rewind_client("https://a.pstatic.net"))
    video.thumbnail = NEW + "/t.jpg"  # 그림은 브라우저가 연다. 서버는 이름을 묻지 않고 영상 호스트로 적지도 않는다
    assert video.public()["thumbnail"] == video.thumbnail and media.NEW_HOSTS == [] and dns == []
    for bad in ("http://a.pstatic.net/t.jpg", "https://192.168.0.5/t.jpg", "https://a.test/t.jpg'x", None):
        video.thumbnail = bad
        assert video.public()["thumbnail"] is None


def test_replay_list_keeps_thumbnails_of_any_cdn():
    """빠른 다시보기의 썸네일은 akamaized.net에서 온다. 목록이 pstatic.net만 받아 그림이 비어 있었다."""
    for host in ("https://livecloud-thumb.akamaized.net", "https://nng-phinf.pstatic.net", NEW):
        row = {"videoNo": 1, "videoTitle": "t", "thumbnailImageUrl": host + "/a.jpg"}
        assert channel_list.summary(row)["thumbnail"] == host + "/a.jpg"
        assert channel_list.summary(dict(row, adult=True))["thumbnail"] is None
        assert chzzk_video.thumbnail_ok(host + "/a.jpg")


def test_quick_replay_inside_the_private_network_is_refused():
    chzzk_video.setup()
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        chzzk_video.analyze_video("1", None, client=_rewind_client("https://inside.brand-new-cdn.test"))


def test_download_request_with_cookie_stays_on_known_hosts():
    media.configure(("pstatic.net",), {})
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="ok")))
    assert media.http_get(client, NEW + "/a", {}, 100)[0] == 200
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        media.http_get(client, NEW + "/a", {"cookie": "a=b"}, 100)


def test_signature_is_inherited_on_the_same_origin_only():
    media.configure(("pstatic.net",), {})
    parent = NEW + "/v/list.m3u8?_lsu_sa_=SECRET"
    assert media.is_signed_naver_hls(parent)
    body = b"#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nhttps://other.brand-new-cdn.test/b.ts\n#EXT-X-ENDLIST\n"
    out = hls_transport.rewrite_media_playlist(body, parent, True, media.check_url).decode()
    assert NEW + "/v/a.ts?_lsu_sa_=SECRET\n" in out and "https://other.brand-new-cdn.test/b.ts\n" in out
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        hls_transport.rewrite_media_playlist(body.replace(b"other.", b"inside."), parent, True, media.check_url)


def test_clip_file_from_a_new_host():
    assert clips.validate_media_url(NEW + "/c/a.mp4?t=1") == NEW + "/c/a.mp4?t=1"
    with pytest.raises(clips.ClipUnavailableError):
        clips.validate_media_url("https://inside.brand-new-cdn.test/a.mp4")


def test_youtube_formats_from_a_new_host_without_auth_headers():
    yt.setup({"User-Agent": "u", "Cookie": "c", "Authorization": "x"})
    assert media.media_headers() == {"User-Agent": "u"}
    f = [{"protocol": "https", "url": h + "/v", "vcodec": "avc1", "acodec": "none", "height": 720}
         for h in (NEW, "https://inside.brand-new-cdn.test")]
    assert [x["url"] for x in yt._file_formats({"formats": f})[0]] == [NEW + "/v"]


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


def test_signed_path_on_a_new_host_is_masked():
    line = f"GET {NEW}/api/manifest/expire/1798000000/ei/AbCd/ip/1.2.3.4/sig/SECRETSIG/file/seg.ts"
    out = logmask.Masker(False).text(line)
    assert "SECRETSIG" not in out and "AbCd" not in out and "edge-7.brand-new-cdn.test" in out
