"""서명 전송의 규칙. 공용 수신부는 규칙을 모르고, 분석 모듈이 media.configure로 넘긴다."""

import re
from pathlib import Path

import pytest

from live_recorder.platforms.chzzk.clips import chzzk_clip
from live_recorder.downloads import hls_transport, media
from live_recorder.downloads.errors import ReplayFailure
from live_recorder.platforms.chzzk.replay import chzzk_video

SIGNED = "https://vod.pstatic.net/root/list.m3u8?_lsu_sa_=SIG&policy=A"
PLAYLIST = b"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n"
RULES = ("SIGNED_QUERY", "UNCHECKED_HOSTS", "LABEL_NAMESPACE")
MPD = b"""<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:nvod="urn:naver:vod:2020"><Period>
<AdaptationSet mimeType="video/mp2t"><Representation id="q1" bandwidth="1000" nvod:m3u="https://vod.pstatic.net/a.m3u8?_lsu_sa_=SIG">
<nvod:Label kind="resolution">720</nvod:Label><nvod:Label kind="fps">60</nvod:Label><Label kind="resolution">1</Label>
</Representation></AdaptationSet></Period></MPD>"""


@pytest.fixture(autouse=True)
def no_rules(monkeypatch):
    """다른 시험이 남긴 규칙을 비우고 시작하고, 끝나면 앞의 상태로 되돌린다."""
    for name in ("ALLOWED_HOSTS", "MEDIA_HEADERS", "NEW_HOSTS"):
        monkeypatch.setattr(media, name, getattr(media, name))
    for name in (*RULES, "ALLOW_LOCAL_HTTP"):
        monkeypatch.setattr(hls_transport, name, getattr(hls_transport, name))
    hls_transport.ALLOW_LOCAL_HTTP = False
    media.configure((), {})


def refused(call, *args, **kwargs):
    with pytest.raises(ReplayFailure) as e:
        call(*args, **kwargs)
    assert e.value.code == "protocol_denied"


def run_hls(url, inherit_query):
    return hls_transport.run_signed_hls(url, "unused.mp4", None, "ffmpeg", {}, None, lambda p: None, lambda: None,
                                        inherit_query=inherit_query)


def assert_nothing_is_accepted():
    assert not hls_transport.is_signed_hls(SIGNED) and not media.is_signed_hls(SIGNED)
    for url in (SIGNED, "https://pstatic.net/a.m3u8", "https://vod.pstatic.net/a.m3u8", "https://other.example/a.m3u8"):
        refused(hls_transport._default_origin, url)
        for inherit in (True, False):
            refused(hls_transport.rewrite_media_playlist, PLAYLIST, url, inherit)
            refused(run_hls, url, inherit)


def test_without_rules_every_unchecked_call_is_refused():
    assert_nothing_is_accepted()


def test_without_rules_a_checked_playlist_does_not_inherit_the_query():
    refused(hls_transport.rewrite_media_playlist, PLAYLIST, SIGNED, True, lambda u: u)
    out = hls_transport.rewrite_media_playlist(PLAYLIST, SIGNED, False, lambda u: u)
    assert b"https://vod.pstatic.net/root/a.ts\n" in out


@pytest.mark.parametrize("module", [chzzk_video, chzzk_clip])
def test_chzzk_rules_accept_what_they_did_before(module):
    module.setup()
    assert hls_transport.is_signed_hls(SIGNED) and media.is_signed_hls(SIGNED)
    assert hls_transport.is_signed_hls("https://new-cdn.example/a.M3U8?x=1&_lsu_sa_=S")  # 호스트로 가리지 않는다
    for url in ("https://vod.pstatic.net/a.m3u8", "https://vod.pstatic.net/a.mp4?_lsu_sa_=S", "http://vod.pstatic.net/a.m3u8?_lsu_sa_=S",
                "https://vod.pstatic.net/a.m3u8?x_lsu_sa_=S", None):
        assert not hls_transport.is_signed_hls(url)
    for host in ("pstatic.net", "vod.pstatic.net", "a.b.PSTATIC.net"):
        assert hls_transport._default_origin(f"https://{host}/a.m3u8") == (host.lower(), 443)
    for host in ("evilpstatic.net", "pstatic.net.evil.example", "naver.com", "127.0.0.1"):
        refused(hls_transport._default_origin, f"https://{host}/a.m3u8")
    assert b"https://vod.pstatic.net/root/a.ts?_lsu_sa_=SIG&policy=A\n" in hls_transport.rewrite_media_playlist(PLAYLIST, SIGNED)
    refused(hls_transport.rewrite_media_playlist, PLAYLIST.replace(b"a.ts", b"https://other.example/a.ts"), SIGNED)


def test_labels_are_read_only_from_the_given_namespace():
    chzzk_video.setup()
    (v,) = media.parse_mpd(MPD, "https://apis.naver.com/x")
    assert (v.height, v.fps, v.kind, v.signed) == (720, 60.0, "hls", True)
    media.configure(chzzk_video.ALLOWED_HOSTS, {})
    (v,) = media.parse_mpd(MPD, "https://apis.naver.com/x")
    assert (v.height, v.fps, v.kind, v.signed) == (None, None, "hls", False)


def test_configure_replaces_every_rule():
    chzzk_video.setup()
    media.configure((), {}, signed_query=("sig",), unchecked_hosts=("cdn.example",), label_namespace="urn:other")
    assert not hls_transport.is_signed_hls(SIGNED)
    refused(hls_transport._default_origin, SIGNED)
    assert hls_transport.is_signed_hls("https://cdn.example/a.m3u8?sig=1")
    assert hls_transport._default_origin("https://a.cdn.example/a") == ("a.cdn.example", 443)
    assert hls_transport.LABEL_NAMESPACE == "urn:other"
    chzzk_video.setup()
    media.configure(("pstatic.net",), {})  # 규칙을 주지 않으면 빈 값이다
    assert [getattr(hls_transport, name) for name in RULES] == [(), (), ""]
    assert_nothing_is_accepted()


def test_local_http_is_only_for_tests():
    refused(hls_transport._default_origin, "http://127.0.0.1:8000/a.m3u8")
    hls_transport.ALLOW_LOCAL_HTTP = True
    assert hls_transport._default_origin("http://127.0.0.1:8000/a.m3u8") == ("127.0.0.1", 8000)  # 규칙이 없어도 전과 같다


def test_replay_and_clip_share_the_same_rules():
    for name in RULES:
        assert getattr(chzzk_video, name) == getattr(chzzk_clip, name) and getattr(chzzk_video, name)


def test_shared_downloader_does_not_name_the_platform_cdn():
    files = sorted(Path(media.__file__).parent.rglob("*.py"))
    assert any(p.name == "hls_transport.py" for p in files)
    bad = [f"{p.name}:{n}" for p in files for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if re.search(r"pstatic|_lsu_sa_|urn:naver|naver", line, re.IGNORECASE)]
    assert bad == []
