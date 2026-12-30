"""다시보기 재생목록 상한."""

from __future__ import annotations

import pytest

from live_recorder.downloads import hls_transport, media
from live_recorder.downloads.errors import ReplayFailure
from live_recorder.platforms.chzzk.replay import chzzk_video
from live_recorder.platforms.cime.media import common as cime_common, vod as cime_vod


def test_hls_transport_manifest_limits():
    assert hls_transport.MAX_MANIFEST_BYTES == 32 * 1024 * 1024
    assert hls_transport.MAX_REWRITTEN_BYTES == 128 * 1024 * 1024


def test_resolve_media_playlist_uses_manifest_limit(monkeypatch):
    seen_limits = []

    def fake_get(client, url, headers, limit):
        seen_limits.append(limit)
        return 200, b"#EXTM3U\n#EXTINF:6,\nseg.ts\n#EXT-X-ENDLIST\n"

    monkeypatch.setattr(media, "_get", fake_get)
    monkeypatch.setattr(media, "_check_url", lambda url: url)
    monkeypatch.setattr(hls_transport, "MAX_MANIFEST_BYTES", 123456)
    media.resolve_media_playlist("https://example.invalid/master.m3u8", 1080, False)
    assert seen_limits == [123456]

    # 상한이 작으면 ReplayFailure('invalid_media')를 그대로 올린다
    def fake_too_large(client, url, headers, limit):
        raise ReplayFailure("invalid_media")

    monkeypatch.setattr(media, "_get", fake_too_large)
    with pytest.raises(ReplayFailure, match="invalid_media"):
        media.resolve_media_playlist("https://example.invalid/master.m3u8", 1080, False)


def test_chzzk_fast_replay_playlist_uses_manifest_limit(monkeypatch):
    seen_limits = []
    meta = {
        "code": 200,
        "content": {
            "videoId": "",
            "videoTitle": "빠른 다시보기",
            "channel": {"channelName": "채널"},
            "liveRewindPlaybackJson": '{"media":[{"mediaId":"HLS","path":"https://example.invalid/fast.m3u8"}]}',
        }
    }

    def fake_http_get(client, url, headers, limit):
        seen_limits.append((url, limit))
        if url.endswith("/fast.m3u8"):
            return 200, b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n720.m3u8\n"
        return 200, __import__("json").dumps(meta).encode("utf-8")

    monkeypatch.setattr(chzzk_video.media, "http_get", fake_http_get)
    monkeypatch.setattr(chzzk_video.media, "check_url", lambda url: url)
    monkeypatch.setattr(chzzk_video.media, "_host_ok", lambda url: True)
    monkeypatch.setattr(hls_transport, "MAX_MANIFEST_BYTES", 654321)
    chzzk_video.analyze("https://chzzk.naver.com/video/12345", None)
    assert seen_limits[0][1] == media.MAX_JSON
    assert seen_limits[1] == ("https://example.invalid/fast.m3u8", 654321)


def test_cime_vod_playlist_uses_manifest_limit(monkeypatch):
    seen_limits = []

    class FakeAuth:
        def __init__(self, *args, **kwargs):
            pass

        def renew(self):
            pass

        def headers(self, url):
            return {}

    def fake_http_get(client, url, headers, limit):
        seen_limits.append((url, limit))
        return 200, b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n720.m3u8\n"

    monkeypatch.setattr(cime_common, "get_info", lambda *a, **kw: {"title": "t", "channel": {"name": "c"}, "duration": 1000})
    monkeypatch.setattr(cime_common, "check_playable", lambda *a, **kw: "https://example.invalid/cime.m3u8")
    monkeypatch.setattr(cime_common, "SignedCookies", FakeAuth)
    monkeypatch.setattr(cime_vod.media, "http_get", fake_http_get)
    monkeypatch.setattr(cime_vod.media, "check_url", lambda url: url)
    monkeypatch.setattr(cime_vod.media, "_host_ok", lambda url: True)
    monkeypatch.setattr(hls_transport, "MAX_MANIFEST_BYTES", 789012)
    cime_vod.analyze("https://ci.me/@tester/vods/123", None)
    assert seen_limits == [("https://example.invalid/cime.m3u8", 789012)]
