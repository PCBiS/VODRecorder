"""치지직 영상 주소 규칙 (test_stream_hosts.py에서 떼어 옮김)."""

import json

import httpx
import pytest

from live_recorder.downloads import hls_transport, media
from live_recorder.downloads.errors import ReplayFailure
from live_recorder.platforms.chzzk.clips import clips
from live_recorder.platforms.chzzk.replay import channel_list, chzzk_video
from test_stream_hosts import NEW, dns  # noqa: F401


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


def test_signature_is_inherited_on_the_same_origin_only():
    media.configure(("pstatic.net",), {}, signed_query=chzzk_video.SIGNED_QUERY)
    parent = NEW + "/v/list.m3u8?_lsu_sa_=SECRET"
    assert media.is_signed_hls(parent)
    body = b"#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nhttps://other.brand-new-cdn.test/b.ts\n#EXT-X-ENDLIST\n"
    out = hls_transport.rewrite_media_playlist(body, parent, True, media.check_url).decode()
    assert NEW + "/v/a.ts?_lsu_sa_=SECRET\n" in out and "https://other.brand-new-cdn.test/b.ts\n" in out
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        hls_transport.rewrite_media_playlist(body.replace(b"other.", b"inside."), parent, True, media.check_url)


def test_clip_file_from_a_new_host():
    assert clips.validate_media_url(NEW + "/c/a.mp4?t=1") == NEW + "/c/a.mp4?t=1"
    with pytest.raises(clips.ClipUnavailableError):
        clips.validate_media_url("https://inside.brand-new-cdn.test/a.mp4")
