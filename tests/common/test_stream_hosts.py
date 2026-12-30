"""영상 주소 규칙. 플랫폼이 준 새 CDN은 받고, 내부망 주소와 쿠키가 실린 요청은 막는다."""

import socket

import httpx
import pytest

from live_recorder import logmask
from live_recorder.core import streamhost
from live_recorder.downloads import media
from live_recorder.downloads.errors import ReplayFailure
from live_recorder.platforms.base import host_allowed, stream_allowed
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


def test_download_request_with_cookie_stays_on_known_hosts():
    media.configure(("pstatic.net",), {})
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="ok")))
    assert media.http_get(client, NEW + "/a", {}, 100)[0] == 200
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        media.http_get(client, NEW + "/a", {"cookie": "a=b"}, 100)


def test_signed_path_on_a_new_host_is_masked():
    line = f"GET {NEW}/api/manifest/expire/1798000000/ei/AbCd/ip/1.2.3.4/sig/SECRETSIG/file/seg.ts"
    out = logmask.Masker(False).text(line)
    assert "SECRETSIG" not in out and "AbCd" not in out and "edge-7.brand-new-cdn.test" in out
