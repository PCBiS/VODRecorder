"""가짜 결과로 형식 로그와 기존 판정을 확인한다."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from live_recorder.platforms.base import ApiError
from live_recorder.platforms.youtube import platform as yt


def outcome(kind="ok", info=None, message=""):
    return SimpleNamespace(kind=kind, info=info, message=message)


def live(vid="fake-video", formats=None):
    return {"is_live": True, "id": vid, "title": "비밀 제목", "timestamp": 1700000000, "formats": formats or []}


def fmt(url="https://example.invalid/secret", audio="none", protocol="m3u8_native", height=720):
    return {"protocol": protocol, "manifest_url": url, "height": height, "vcodec": "avc", "acodec": audio}


@pytest.fixture
def client(monkeypatch):
    backend = SimpleNamespace(select_source=lambda: None, version=lambda source: "2026.12.12")
    monkeypatch.setattr(yt, "backend", lambda: backend)
    return yt.YouTubeClient()


def check(client, value, channel="fake-channel"):
    client._extract = AsyncMock(return_value=value)
    result = asyncio.run(client.check_live(channel, None))
    assert result == yt.outcome_result(value, False)
    return result


def events(caplog):
    return [r for r in caplog.records if getattr(r, "event", "").startswith("youtube_")]


def test_streams_summary_and_privacy(client, caplog):
    caplog.set_level(logging.INFO, logger="live_recorder.youtube")
    first = outcome(info=live(formats=[fmt(), fmt("https://example.invalid/mux", "aac")]))
    check(client, first)
    check(client, first)
    check(client, outcome(info=live(formats=[fmt(height=1080)])))
    check(client, outcome(info=live("other-fake-video", [fmt()])))
    rows = events(caplog)
    assert [r.event for r in rows] == ["youtube_streams"] * 3
    assert rows[0].hls == "split+muxed" and rows[0].protocols == "m3u8_native 2" and rows[0].max_height == 720
    assert rows[0].getMessage() == "유튜브 방송 형식: HLS split+muxed, 최대 높이 720, 형식 m3u8_native 2"
    assert rows[0].ytdlp_version == "2026.12.12"
    assert "비밀 제목" not in str([r.__dict__ for r in rows])
    assert "https://" not in str([r.__dict__ for r in rows])
    summary = yt.format_summary(live(formats=[fmt(protocol="https://secret"), fmt(protocol="x" * 31)]))
    assert summary["protocols"] == "other 2"


def test_missing_recovery_offline_and_channels(client, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="live_recorder.youtube")
    clock = [0]
    monkeypatch.setattr(yt.time, "monotonic", lambda: clock[0])
    missing = outcome(info=live())
    check(client, missing)
    clock[0] = 3599
    check(client, missing)
    check(client, outcome("bot", message="비밀 오류 https://example.invalid"))
    clock[0] = 3600
    check(client, missing)
    check(client, outcome("error", message="No video formats found! https://example.invalid"))
    check(client, outcome("error", message="This video is DRM protected"), "second-channel")
    check(client, outcome(info=live(formats=[fmt()])))
    check(client, outcome("offline"))
    check(client, missing)
    rows = events(caplog)
    assert [r.event for r in rows] == ["youtube_hls_missing"] * 4 + ["youtube_hls_recovered", "youtube_streams", "youtube_hls_missing"]
    assert [(r.count, r.missing_seconds) for r in rows if r.event == "youtube_hls_missing"] == [(1, 0), (3, 3600), (4, 3600), (1, 0), (1, 0)]
    assert rows[4].count == 4 and rows[4].missing_seconds == 3600
    assert rows[2].reason == "no_formats" and rows[3].reason == "drm"
    assert "No video formats" not in str([r.__dict__ for r in rows])
    assert "https://" not in str([r.__dict__ for r in rows])


def test_summary_exception_does_not_change_result(client, monkeypatch):
    monkeypatch.setattr(yt, "format_summary", lambda info: 1 / 0)
    check(client, outcome(info=live(formats=[fmt()])))


def test_refresh_messages(monkeypatch):
    source = SimpleNamespace(from_token=lambda token: None)
    backend = SimpleNamespace(Source=source)
    monkeypatch.setattr(yt, "backend", lambda: backend)
    spec = {"channel_id": "fake-channel", "manifest_kind": "split"}
    for value, expected in [
        (outcome("error", message="No video formats found!"),
         "youtube: 유튜브가 이 방송의 HLS 재생 주소를 주지 않았습니다(받을 수 있는 형식이 없음)"),
        (outcome("error", message="This video is DRM protected"),
         "youtube: 유튜브가 이 방송의 HLS 재생 주소를 주지 않았습니다(DRM 보호)"),
        (outcome("bot"), "youtube: bot"),
        (outcome(info=live(formats=[fmt(audio="aac")])),
         "youtube: 같은 종류의 재생 주소가 없습니다 (받은 형식: m3u8_native 1, HLS muxed)")]:
        backend.extract = lambda *args, **kwargs: value
        with pytest.raises(ApiError) as exc:
            yt.PLATFORM.refresh_stream(None, spec, None)
        assert str(exc.value) == expected


def test_no_stream_messages_and_privacy():
    from live_recorder.platforms.base import Verdict

    no_hls = yt.outcome_result(outcome(info=live()), False)
    assert no_hls.verdict is Verdict.LIVE and no_hls.info is not None and no_hls.info.hls_url is None
    assert no_hls.info.no_stream == "유튜브가 이 방송의 HLS 재생 주소를 주지 않았습니다"
    assert no_hls.no_stream == ""

    with_hls = yt.outcome_result(outcome(info=live(formats=[fmt()])), False)
    assert with_hls.verdict is Verdict.LIVE and with_hls.info.no_stream == ""

    no_fmt = yt.outcome_result(outcome("error", message="No video formats found! https://example.invalid/secret"), False)
    want_fmt = "유튜브가 이 방송의 HLS 재생 주소를 주지 않았습니다(받을 수 있는 형식이 없음)"
    assert no_fmt.verdict is Verdict.UNKNOWN and no_fmt.no_stream == want_fmt
    assert no_fmt.detail == f"youtube: {want_fmt}"
    assert not no_fmt.throttled and no_fmt.credential_problem is None
    assert "No video formats" not in no_fmt.detail and "https://" not in no_fmt.detail

    drm = yt.outcome_result(outcome("error", message="This video is DRM protected https://example.invalid/secret"), False)
    want_drm = "유튜브가 이 방송의 HLS 재생 주소를 주지 않았습니다(DRM 보호)"
    assert drm.verdict is Verdict.UNKNOWN and drm.no_stream == want_drm
    assert drm.detail == f"youtube: {want_drm}"
    assert not drm.throttled and drm.credential_problem is None
    assert "DRM protected" not in drm.detail and "https://" not in drm.detail

    for kind in ("bot", "rate", "login", "timeout"):
        res = yt.outcome_result(outcome(kind, message="secret"), False)
        assert res.verdict is Verdict.UNKNOWN and res.no_stream == "", kind


def test_missing_restarts_after_offline_and_recovers_once(client, caplog):
    caplog.set_level(logging.INFO, logger="live_recorder.youtube")
    none, drm = outcome("error", message="No video formats found!"), outcome("error", message="This video is DRM protected")
    good = outcome(info=live(formats=[fmt()]))
    for value in (none, drm, outcome("offline"), drm, good, good, outcome("offline"), good):
        check(client, value)
    assert [(r.event, getattr(r, "reason", None), getattr(r, "count", None)) for r in events(caplog)] == [
        ("youtube_hls_missing", "no_formats", 1), ("youtube_hls_missing", "drm", 2),  # 까닭만 바뀌어도 남긴다
        ("youtube_hls_missing", "drm", 1),  # 방송 없음 뒤에는 처음부터 센다
        ("youtube_hls_recovered", None, 1), ("youtube_streams", None, None),  # 회복은 한 번
        ("youtube_streams", None, None)]
