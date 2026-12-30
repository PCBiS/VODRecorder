"""유튜브 영상 주소 규칙 (test_stream_hosts.py에서 떼어 옮김)."""

from live_recorder.downloads import media
from live_recorder.platforms.youtube.video import handler as yt
from test_stream_hosts import NEW, dns  # noqa: F401


def test_youtube_formats_from_a_new_host_without_auth_headers():
    yt.setup({"User-Agent": "u", "Cookie": "c", "Authorization": "x"})
    assert media.media_headers() == {"User-Agent": "u"}
    f = [{"protocol": "https", "url": h + "/v", "vcodec": "avc1", "acodec": "none", "height": 720}
         for h in (NEW, "https://inside.brand-new-cdn.test")]
    assert [x["url"] for x in yt._file_formats({"formats": f})[0]] == [NEW + "/v"]
