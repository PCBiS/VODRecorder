"""플랫폼 요청과 다운로드의 격리 회귀 시험."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from live_recorder.downloads import hls_transport, manager, media, resume, segments
from live_recorder.downloads.errors import ReplayFailure
from live_recorder.platforms.chzzk import api
from live_recorder.platforms.chzzk.chat import control
from live_recorder.platforms.chzzk.replay import catalog
from live_recorder.platforms.chzzk.watch import recorder
from live_recorder.platforms.cime import platform as cime
from live_recorder.platforms.cime.media import channel_list


def test_worker_pythonpath_starts_above_package(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/example")
    first, existing = manager._child_env()["PYTHONPATH"].split(os.pathsep, 1)
    assert os.path.isfile(os.path.join(first, "live_recorder", "downloads", "worker.py"))
    assert existing == "/example"


def test_manifest_checks_origin_before_fetch(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(hls_transport, "_fetch_manifest", lambda *args: calls.append(args))
    downloader = segments.SegmentDownloader("https://media.example:8443/list.m3u8", tmp_path,
                                             "ffmpeg", None, False, "test", {},
                                             check_url=lambda url: url)
    with pytest.raises(ReplayFailure, match="protocol_denied"):
        downloader.run("unused")
    assert calls == []


def test_manifest_ignores_proxy_environment(monkeypatch):
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"#EXTM3U"))) as client:
        def stream(*args, **kwargs):
            assert kwargs.get("trust_env") is False
            return client.stream(*args, headers=kwargs["headers"])

        monkeypatch.setattr(hls_transport.httpx, "stream", stream)
        assert hls_transport._fetch_manifest("https://media.example/list.m3u8", {}) == b"#EXTM3U"


def test_chzzk_live_429_is_throttled_without_retry(monkeypatch):
    async def main():
        client = api.ChzzkClient("https://api.example", ("api.example",), retry=api.RetryPolicy(first_delay=0))
        calls = []

        async def get(*args, **kwargs):
            calls.append(None)
            return httpx.Response(429, json={})

        monkeypatch.setattr(api.httpread, "aget", get)
        async with client._client:
            result = await client.live_detail("a" * 32)
            assert result.throttled
            assert calls == [None]
            assert (await client.get_json(client.api_base))[0] == 429
            assert len(calls) == 4

    asyncio.run(main())


@pytest.mark.parametrize(("failure", "code", "requests"), [
    (503, "engine_operation_failed", 2), (429, "rate_limited", 1), (401, "http_401", 1),
    (403, "http_403", 1), (410, "http_410", 1), (httpx.ReadTimeout, "network_timeout", 2),
])
@pytest.mark.parametrize("mode", ["range", "hls"])
def test_failed_resume_verification_keeps_partial_data(tmp_path, monkeypatch, mode, failure, code, requests):
    monkeypatch.setattr(media.time, "sleep", lambda delay: None)
    url = "https://media.example/part"
    calls = []

    def reply(request):
        calls.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure("offline test")

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        if mode == "range":
            monkeypatch.setattr(media, "ALLOWED_HOSTS", ("media.example",))
            part = tmp_path / "part"
            part.write_bytes(b"abc")
            resume.save(tmp_path, {"kind": "range", "variant": "test", "size": 3, "done": [[0, 3]]})
            downloader = media.RangeDownloader(url, str(part), 1, attempts=2, variant_id="test")
            downloader.total = 3

            def verify():
                return downloader._resume(client, True, {})
        else:
            downloader = segments.SegmentDownloader(url, tmp_path, "ffmpeg", None, False, "test", {}, attempts=2)
            playlist = segments.Playlist(f"#EXTM3U\n#EXTINF:1,\n{url}.ts\n#EXT-X-ENDLIST\n".encode())
            downloader.seg_dir.mkdir()
            part = downloader.seg_dir / "000000-3.ts"
            part.write_bytes(b"abc")
            resume.save(tmp_path, {"kind": "hls", "variant": "test", "section": None,
                                   "playlist": playlist.fingerprint, "count": 1})

            def verify():
                return downloader._prepare(client, playlist)

        record = (tmp_path / resume.STATE).read_bytes()
        with pytest.raises(ReplayFailure) as exc:
            verify()
        assert exc.value.code == code
        assert part.read_bytes() == b"abc"
        assert (tmp_path / resume.STATE).read_bytes() == record
        assert len(calls) == requests


@pytest.mark.parametrize("status", [503, 403, 401])
def test_first_check_non_network_failure_keeps_partial_data(tmp_path, monkeypatch, status):
    """부분 파일이 있을 때 첫 확인(_probe·재생목록 받기)이 5xx·인증 오류로 실패하면 ResumeVerificationFailure로 부분 파일을 남긴다."""
    from live_recorder.downloads.errors import ResumeVerificationFailure

    url = "https://media.example/video"
    monkeypatch.setattr(media, "ALLOWED_HOSTS", ("media.example",))
    monkeypatch.setattr(media, "_client", lambda *args: httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status))))
    # 1) RangeDownloader._probe
    rdir = tmp_path / "range"
    rdir.mkdir()
    part = rdir / "video.mp4"
    part.write_bytes(b"abc")
    resume.save(rdir, {"kind": "range", "variant": "v1", "size": 3, "done": [[0, 3]]})
    with pytest.raises(ResumeVerificationFailure):
        media.RangeDownloader(url, str(part), 1, attempts=1, variant_id="v1").run()
    assert part.read_bytes() == b"abc" and (rdir / resume.STATE).exists()

    # 2) SegmentDownloader manifest fetch
    hdir = tmp_path / "hls"
    (hdir / "seg").mkdir(parents=True)
    seg = hdir / "seg" / "000000-3.ts"
    seg.write_bytes(b"xyz")
    resume.save(hdir, {"kind": "hls", "variant": "v1", "section": None, "playlist": "fp", "count": 1})

    def fail_manifest(*args, **kwargs):
        req = httpx.Request("GET", url + ".m3u8")
        raise httpx.HTTPStatusError("err", request=req, response=httpx.Response(status, request=req))

    monkeypatch.setattr(hls_transport, "_fetch_manifest", fail_manifest)
    with pytest.raises(ResumeVerificationFailure):
        segments.SegmentDownloader(url + ".m3u8", hdir, "ffmpeg", None, False, "v1", {},
                                   check_url=lambda u: u).run(str(hdir / "video.mp4"))
    assert seg.read_bytes() == b"xyz" and (hdir / resume.STATE).exists()

    # 3) media.download -> resolve_media_playlist
    video = media.Video(url, "video", "1", "t", "c", None, 10.0, None, False, "hls",
                        [media.Variant("v1", 720, 1280, 30.0, 1000, "hls", url + "/master.m3u8", signed=False)])
    with pytest.raises(ResumeVerificationFailure):
        media.download(video, "v1", None, str(hdir / "video.mp4"), "ffmpeg", 1)
    assert seg.read_bytes() == b"xyz" and (hdir / resume.STATE).exists()


def test_cime_handles_validate_and_keep_corrupt_file(tmp_path):
    handles = cime.Handles(tmp_path)
    handles.set("1", "@first")
    handles.set("2", "bad/path")
    handles.set("3", "trailing\n")
    assert handles.read() == {"1": "first"}
    broken = b'{"1":"first","4":"second"'
    handles.path.write_bytes(broken)
    handles.set("2", "second")
    assert handles.path.read_bytes() == broken


def test_cime_handles_parallel_instances_preserve_entries(tmp_path):
    def write(n):
        cime.Handles(tmp_path).set(str(n), f"handle-{n}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(80)))
    assert cime.Handles(tmp_path).read() == {str(n): f"handle-{n}" for n in range(80)}


def test_cime_refresh_normalizes_handle(monkeypatch):
    seen = []
    url = "https://media.example/list.m3u8"

    def get(client, request_url, *args, **kwargs):
        seen.append(request_url)
        return httpx.Response(200, text="fixture")

    monkeypatch.setattr(cime.httpread, "get", get)
    monkeypatch.setattr(cime.page, "find_live", lambda *args: {"state": "ACTIVE", "playback": {"url": url}})
    with httpx.Client() as client:
        assert cime.PLATFORM.refresh_stream(client, {"handle": "@valid"}, None) == url
    assert seen == [cime.base() + cime.PAGE_PATH.format("valid")]


class Gate:
    def __init__(self):
        self.blocks = 0

    def slot(self, rank):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def blocked(self):
        self.blocks += 1


@pytest.mark.parametrize("status", [401, 403, 429])
def test_following_rate_limit_is_distinct_from_invalid_credentials(tmp_path, monkeypatch, status):
    async def main():
        gate = Gate()
        cfg = SimpleNamespace(allow_http=False)
        ctx = SimpleNamespace(cfg=cfg, request_gate=lambda _pid: gate, data_dir=tmp_path)
        cookie_file = tmp_path / "credential"
        cookie_file.touch()
        clock = [10_000]
        calls = []
        monkeypatch.setenv("CHAT_WORKER_QUEUE", str(tmp_path))
        monkeypatch.setattr(control.credentials, "path", lambda *args: cookie_file)
        values = dict.fromkeys(control.credentials.names("chzzk"), "fixture")
        monkeypatch.setattr(control.credentials, "load", lambda *args: values)
        monkeypatch.setattr(control.time, "time", lambda: clock[0])
        ctl = control.Control(ctx)
        monkeypatch.setattr(ctl, "refresh", lambda: None)

        async def get(*args, **kwargs):
            calls.append(None)
            return httpx.Response(status, json={})

        monkeypatch.setattr(control.httpread, "aget", get)
        await ctl.sync()
        await asyncio.gather(ctl.follow_task, return_exceptions=True)
        await ctl.sync()
        assert ctl.next_follow == clock[0] + (300 if status == 429 else 3600)
        assert gate.blocks == (1 if status == 429 else 0)
        clock[0] += 1
        await ctl.sync()
        assert ctl.follow_task is None
        replacement = tmp_path / "replacement"
        replacement.touch()
        replacement.replace(cookie_file)
        await ctl.sync()
        await asyncio.gather(ctl.follow_task, return_exceptions=True)
        assert len(calls) == 2
        before = gate.blocks
        assert await recorder.fetch_followings(cfg, values, gate) == (None, f"http_{status}")
        assert gate.blocks == before + (1 if status == 429 else 0)

    asyncio.run(main())


@pytest.mark.parametrize("source", ["chzzk", "cime", "chzzk-catalog", "cime-catalog"])
def test_long_lived_platform_client_uses_only_explicit_cookie(tmp_path, monkeypatch, source):
    async def main():
        sent = []
        values = {"NID_AUT": "test-a", "NID_SES": "test-b", cime.COOKIE_NAME: "test-c"}
        original = httpx.AsyncClient

        def reply(request):
            sent.append("cookie" in request.headers)
            return httpx.Response(200, json={}, headers={"Set-Cookie": "response=sample; Path=/"})

        def make_client(**kwargs):
            return original(**kwargs, transport=httpx.MockTransport(reply))

        monkeypatch.setattr(httpx, "AsyncClient", make_client)
        cfg = SimpleNamespace(data_dir=tmp_path, allow_http=False)
        if source == "chzzk":
            client = api.ChzzkClient("https://api.example", ("api.example",))
            try:
                await client._get_json(client.api_base, values)
                await client.get_json(client.api_base)
            finally:
                await client.aclose()
        elif source == "cime":
            client = cime.CimeClient(cfg)
            try:
                await client.read_page("valid", values)
                await client.check_live("1", None)
            finally:
                await client.aclose()
        elif source == "chzzk-catalog":
            read, _, close = catalog.http_fetcher("https://api.example", ("api.example",), False, cfg)
            monkeypatch.setattr(catalog.credentials, "load", lambda *args: values)
            try:
                await read("a" * 32, 0)
                values.clear()
                await read("a" * 32, 1)
            finally:
                await close()
        else:
            from live_recorder.platforms import credentials
            client = channel_list.CimeLists(cfg)
            client.handles.set("1", "valid")
            monkeypatch.setattr(credentials, "load", lambda *args: values)
            try:
                await client.fetch("1", None)
                values.clear()
                await client.fetch("1", None)
            finally:
                await client.aclose()
        assert sent == [True, False]

    asyncio.run(main())


def test_resume_verification_failure_survives_manager_restart(tmp_path, monkeypatch):
    import sys

    async def main():
        worker = """
import json
import sys
from pathlib import Path

json.load(sys.stdin)
work = Path(sys.argv[-1])
assert (work / "video.mp4").read_bytes() == b"partial"
print(json.dumps({"event": "error", "code": "http_410", "keep_partial": True}))
sys.exit(1)
"""
        state, target = tmp_path / "state", tmp_path / "downloads"
        kind = SimpleNamespace(kind="video", handler="fixture", platform="chzzk", context=None,
                               message=lambda code, text: text)
        monkeypatch.setattr(manager.api, "find_kind", lambda name: kind)
        monkeypatch.setattr(manager.api, "kinds", lambda: [kind])
        dl = manager.ReplayManager(state, target, min_free_bytes=0, worker_command=[sys.executable, "-c", worker])
        try:
            data = dl._new_job({"url": "https://chzzk.naver.com/video/1", "kind": "video"})
            data.update(status="paused", stage="paused", pause_reason="queue")
            dl._save("job", manager.OWNER, data)
            work = dl.work_root / data["id"]
            work.mkdir()
            part = work / "video.mp4"
            part.write_bytes(b"partial")
            loop = asyncio.create_task(dl._loop("job"))
            dl.tasks.append(loop)
            async with asyncio.timeout(8):
                while (saved := dl.get_job(manager.OWNER, data["id"]))["status"] != "failed":
                    await asyncio.sleep(.01)
            assert saved["error_code"] == "http_410"
            assert part.read_bytes() == b"partial"
        finally:
            await dl.close()
        dl = manager.ReplayManager(state, target, min_free_bytes=0, worker_command=[sys.executable, "-c", worker])
        try:
            assert part.read_bytes() == b"partial"
            assert work in dl.active_paths()
            dl.remove(manager.OWNER, data["id"])
            assert not work.exists()
            assert work not in dl.active_paths()
        finally:
            await dl.close()

    asyncio.run(main())


@pytest.mark.parametrize("role", ["recorder", "hub"])
def test_long_lived_notifier_clients_ignore_response_cookies(monkeypatch, role):
    from live_recorder import notify
    from live_recorder.hub import notify as hub_notify

    async def main():
        sent = []
        original = httpx.AsyncClient

        def reply(request):
            sent.append("cookie" in request.headers)
            return httpx.Response(200, headers={"Set-Cookie": "response=sample; Path=/"})

        def make_client(**kwargs):
            return original(**kwargs, transport=httpx.MockTransport(reply))

        monkeypatch.setattr(httpx, "AsyncClient", make_client)
        if role == "hub":
            monkeypatch.setattr(hub_notify.HubNotifier, "_register", lambda self: None)
            notifier = hub_notify.HubNotifier(SimpleNamespace(), None, None)
        else:
            notifier = notify.Notifier(SimpleNamespace())
        notifier.start()
        try:
            if role == "recorder":
                await notifier._poll()
            for client in (notifier._client, notifier._poll_client):
                await client.get("https://notify.example")
                await client.get("https://notify.example")
            assert sent == [False, False, False, False]
        finally:
            await notifier.stop()

    asyncio.run(main())


@pytest.mark.parametrize("expired", [403, 410])
def test_split_download_reanalyzes_when_saved_range_cannot_be_verified(tmp_path, monkeypatch, expired):
    from pathlib import Path

    audio = media.Variant("audio", None, None, None, 0, "file", "https://media.example/audio", size=3)
    old = media.Variant("video", 720, None, None, 0, "file", "https://media.example/old", audio=audio, size=3)
    new = media.Variant("video", 720, None, None, 0, "file", "https://media.example/new", audio=audio, size=3)
    before = SimpleNamespace(expires_at=None, max_connections=1, max_request=None)
    after = SimpleNamespace(variants=[new], expires_at=None, max_connections=1, max_request=None)
    media_dir = tmp_path / "video"
    media_dir.mkdir()
    (media_dir / "part").write_bytes(b"ab\x00")
    resume.save(media_dir, {"kind": "range", "variant": "video", "size": 3, "done": [[0, 2]]})
    seen, events = [], []

    def reply(request):
        location = request.url.path
        start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        seen.append((location, start, end))
        if location == "/old" and end > 0:
            return httpx.Response(expired)
        source = b"abc" if location != "/audio" else b"xyz"
        return httpx.Response(206, content=source[start:end + 1], headers={"Content-Range": f"bytes {start}-{end}/3"})

    def merge(ffmpeg, video_path, audio_path, output):
        Path(output).write_bytes(Path(video_path).read_bytes() + Path(audio_path).read_bytes())

    monkeypatch.setattr(media, "ALLOWED_HOSTS", ("media.example",))
    monkeypatch.setattr(media, "PREALLOCATE", False)
    monkeypatch.setattr(media, "_client", lambda *args: httpx.Client(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(media, "merge_av", merge)
    out = tmp_path / "out.mp4"
    media.download_split(before, old, str(out), "unused", 1, reanalyze=lambda: after,
                         on_event=lambda name, **values: events.append((name, values)))
    assert out.read_bytes() == b"abcxyz"
    assert [request for request in seen if request[0] != "/audio"] == [
        ("/old", 0, 0), ("/old", 0, 1), ("/new", 0, 0), ("/new", 0, 1), ("/new", 2, 2)]
    assert ("refresh", {"reason": f"http_{expired}", "count": 1}) in events
