"""두 플랫폼 이상이 함께 나오는 통합 시험(test_cime, test_cime_list, test_youtube에서 떼어 옮김)."""

import asyncio
import os
from pathlib import Path

import pytest

import fake_ytdlp
from conftest import CHANNEL
from live_recorder.platforms.cime import platform as cm
from replay_fake import FakeVod, build_media
from test_cime import CID, cime, harness  # noqa: F401
from test_cime_list import NAME, SLUG, site
from test_youtube import YT_CH, yt_harness, ytb  # noqa: F401

TESTS = str(Path(__file__).resolve().parents[1])


# ---- 세 플랫폼 채널을 함께 감시 ----
def test_three_platforms_together(tmp_path, server, tools, cime, split_media, monkeypatch):
    from live_recorder.platforms.youtube import platform as yt

    monkeypatch.setenv("PYTHONPATH", TESTS + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
    monkeypatch.setenv(yt.BACKEND_ENV, "fake_ytdlp")
    monkeypatch.setenv("FAKE_YTDLP_BASE", server.base)
    fake_ytdlp.serve(server)
    yt_ch = "UCabcdefghijklmnopqrstuv"
    h = harness(tmp_path, server, tools)
    h.store.set_platform_enabled("youtube", True)
    h.store.set_settings({"rewind_seconds": 0})
    bs = [server.go_live(CID, live_id="5005", initial=20, rate=10, total=390),
          server.go_live(yt_ch, live_id="9301", initial=20, rate=10, total=390),
          server.go_live(CHANNEL, live_id="1001", initial=20, rate=10, total=390)]

    async def scenario():
        async with h:
            await h.engine.add_channel(channel_id=CID, name="씨미", output_dir="c", platform="cime")
            await h.engine.add_channel(channel_id=yt_ch, name="유튜브", output_dir="y", platform="youtube")
            await h.engine.add_channel(channel_id=CHANNEL, name="치지직", output_dir="z")
            await h.until(lambda: len({s["platform"] for s in h.sessions() if s.get("first_media_time")}) == 3, timeout=30,
                          what="세 플랫폼 녹화")
            await asyncio.sleep(0.5)
            for b in bs:
                b.end()
            return await h.until(lambda: h.finalized(3), timeout=60, what="마무리")

    done = asyncio.run(scenario())
    assert {s["platform"] for s in done} == {"cime", "youtube", "chzzk"} and all(s["finalize_status"] == "done" for s in done)


def test_chzzk_and_cime_channels_mix_and_platform_off(tmp_path, server, tools, monkeypatch, vod_media_for_mix):
    """replay와 cime_media를 함께 켜면 한 화면에 섞인다. 씨미를 끄면 씨미 공급자가 빠진다. 녹화 채널은 스스로 들어온다."""
    FakeVod(server, vod_media_for_mix)
    w = site(tmp_path, server, tools, ["downloads", "replay", "cime_media"], monkeypatch)
    w.h.add_channel()  # 치지직 녹화 채널
    w.h.store.add_channel(CID, NAME, "c1", platform="cime")  # 씨미 녹화 채널
    cm.Handles(w.h.cfg.data_dir).set(CID, SLUG)
    with w:
        w.login()
        info = w.client.get("/api/replay/channels").json()
        assert [p["platform"] for p in info["providers"]] == ["chzzk", "cime"]
        assert {(c["platform"], c["channel_id"], c["recording"]) for c in info["channels"]} == {("chzzk", CHANNEL, True), ("cime", CID, True)}
        assert next(p for p in info["providers"] if p["platform"] == "chzzk")["video_types"] is True
        # 치지직 채널의 기본 경로(플랫폼 질의 없음)는 예전과 같다
        assert w.client.get(f"/api/replay/channels/{CHANNEL}/months").status_code == 200
        assert w.client.get(f"/api/replay/channels/{CID}/months").status_code == 404  # 씨미 채널은 platform=cime으로
        w.h.store.set_platform_enabled("cime", False)
        info = w.client.get("/api/replay/channels").json()
        assert [p["platform"] for p in info["providers"]] == ["chzzk"] and {c["platform"] for c in info["channels"]} == {"chzzk"}
        assert w.client.get(f"/api/replay/channels/{CID}/months?platform=cime").status_code == 404


@pytest.fixture(scope="module")
def vod_media_for_mix(tools, tmp_path_factory):
    out = tmp_path_factory.mktemp("mix_media")
    build_media(tools[0], out)
    return out


def test_replay_only_has_no_cime_provider_and_page_fragment_once(tmp_path, server, tools, monkeypatch):
    from webui_files import index_html

    w = site(tmp_path, server, tools, ["downloads", "replay"], monkeypatch)
    with w:
        w.login()
        assert [p["platform"] for p in w.client.get("/api/replay/channels").json()["providers"]] == ["chzzk"]
        r = w.call("POST", "/api/replay/channels", json={"channel_id": f"@{SLUG}", "platform": "cime"})
        assert r.status_code == 404
    both = index_html(["downloads", "replay", "cime_media"])
    assert both.count('id="replay-list-pane"') == 1  # 두 공급자가 같은 조각을 밝혀도 한 번만
    assert 'id="replay-list-pane"' in index_html(["downloads", "cime_media"])
    assert 'id="replay-list-pane"' not in index_html(["downloads", "clips"])


def test_youtube_and_chzzk_together(tmp_path, server, tools, ytb):
    """치지직과 유튜브 채널을 함께 감시하고 녹화한다. 치지직 요청은 그대로다."""
    h = yt_harness(tmp_path, server, tools)
    h.store.set_settings({"rewind_seconds": 0})
    by = server.go_live(YT_CH, live_id="9004", title="유튜브 함께", initial=20, rate=10, total=110)
    bc = server.go_live(CHANNEL, live_id="1001", title="치지직 함께", initial=20, rate=10, total=110)

    async def scenario():
        async with h:
            await h.engine.add_channel(channel_id=YT_CH, name="유튜브", output_dir="y", platform="youtube")
            await h.engine.add_channel(channel_id=CHANNEL, name="치지직", output_dir="c")
            await h.until(lambda: len([s for s in h.sessions() if s.get("first_media_time")]) >= 2, what="둘 다 녹화")
            await asyncio.sleep(0.5)
            by.end()
            bc.end()
            return await h.until(lambda: h.finalized(2), timeout=60, what="둘 다 마무리")

    done = {s["platform"]: s for s in asyncio.run(scenario())}
    assert set(done) == {"youtube", "chzzk"} and all(s["finalize_status"] == "done" for s in done.values()), h.brief()
    assert any(r["path"].startswith("/api/") and "live-detail" in r["path"] for r in server.requests)  # 치지직 API

