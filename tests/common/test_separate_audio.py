"""영상·음성을 따로 두는 HLS. 가짜 서버로만 시험한다."""

import asyncio
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import duration, fast_timings, Harness, id3_timestamp, probe
from live_recorder.core.naming import audio_part
from live_recorder.recording import aac, receiver
from live_recorder.recording.finalize import Finalizer, raw_audio_of

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="hi",NAME="en",DEFAULT=NO,URI="a/hi-en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="hi",NAME="ko",DEFAULT=YES,URI="a/hi-ko.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="lo",NAME="x",URI="a/lo.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="mux",NAME="m",DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=256x144,AUDIO="lo"
v/144.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="hi"
v/1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,AUDIO="mux"
v/360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=700000,RESOLUTION=640x360
v/360b.m3u8
"""


def test_parse_audio_groups_and_choose():
    base = "https://cdn.example/m/master.m3u8?sig=1"
    variants = receiver.parse_master(MASTER, base)
    groups = receiver.parse_audio_groups(MASTER, base)
    by_height = {v.height: v for v in variants if v.audio}
    assert by_height[1080].audio == "hi" and by_height[144].audio == "lo"
    # DEFAULT=YES, 없으면 첫 항목
    assert receiver.choose_audio(groups, "hi") == "https://cdn.example/m/a/hi-ko.m3u8"
    assert receiver.choose_audio(groups, "lo") == "https://cdn.example/m/a/lo.m3u8"
    # URI가 없는 묶음과 AUDIO가 없는 variant는 음성이 영상에 섞여 있다
    assert receiver.choose_audio(groups, "mux") is None
    assert receiver.choose_audio(groups, None) is None
    v = receiver.choose_variant(variants, 1080)
    assert v.height == 1080 and receiver.choose_audio(groups, v.audio).endswith("hi-ko.m3u8")


def _segs(first: int, n: int, t0: datetime | None) -> list:
    return [receiver.Segment(first + i, f"s{first + i}", 5.0, t0 + timedelta(seconds=5 * i) if t0 else None, None)
            for i in range(n)]


def test_head_margin_index():
    t0 = datetime(2026, 11, 13, 3, 0, tzinfo=timezone.utc)
    assert receiver.head_margin_index(_segs(100, 10, t0), 10.0) == 2  # 5초 조각 2개를 건너뛴다
    assert receiver.head_margin_index(_segs(100, 10, t0), 0.0) == 0
    assert receiver.head_margin_index(_segs(100, 2, t0), 10.0) == 1  # 목록이 짧으면 마지막 조각
    assert receiver.head_margin_index([], 10.0) == 0


def test_align_index():
    t0 = datetime(2026, 11, 13, 3, 0, tzinfo=timezone.utc)
    audio = _segs(100, 10, t0)
    # 영상 시작 시각을 덮는 조각
    assert receiver.align_index(audio, seq=None, pdt=t0 + timedelta(seconds=12)) == 2
    assert receiver.align_index(audio, seq=None, pdt=t0 + timedelta(seconds=15)) == 3
    assert receiver.align_index(audio, seq=None, pdt=t0 - timedelta(seconds=30)) == 0
    assert receiver.align_index(audio, seq=None, pdt=t0 + timedelta(seconds=60)) == 10  # 음성이 아직 거기까지 없다
    # 시각이 없으면 같은 번호
    plain = _segs(100, 10, None)
    assert receiver.align_index(plain, seq=104, pdt=t0) == 4
    assert receiver.align_index(plain, seq=120, pdt=None) == 10
    assert receiver.align_index(plain, seq=None, pdt=None) is None
    assert receiver.align_index([], seq=1, pdt=t0) is None


def test_audio_part_name():
    assert audio_part(Path("/r/a b.mp4.part")) == Path("/r/a b.mp4.audio.part")


def _split_harness(tmp_path, server, tools, split_media, **timings):
    server.split = split_media
    h = Harness(tmp_path, server, tools, timings=fast_timings(**timings))
    h.add_channel(quality="1080p")
    h.store.set_settings({"rewind_seconds": 0})
    return h


def test_split_record_and_merge(tmp_path, server, tools, split_media):
    """한 수신 프로세스가 두 재생목록을 따로 받고, 마무리가 다시 인코딩 없이 합친다."""
    h = _split_harness(tmp_path, server, tools, split_media)
    b = server.go_live(title="따로 음성", total=110, initial=20, rate=10.0)

    async def scenario():
        async with h:
            rec = await h.until(h.recording, what="녹화 시작")
            part = Path(rec["part_path"])
            await h.until(lambda: audio_part(part).exists() and audio_part(part).stat().st_size > 0, what="음성 원본")
            await asyncio.sleep(1.5)
            b.end()
            return (await h.until(lambda: h.finalized(1), timeout=60, what="마무리"))[0]

    s = asyncio.run(scenario())
    assert s["finalize_status"] == "done", h.brief()
    assert "음성 합침" in s["finalize_detail"] and "경고" not in s["finalize_detail"], s["finalize_detail"]
    out = Path(s["output_path"])
    info = probe(tools, out)
    kinds = [x["codec_type"] for x in info["streams"]]
    assert kinds.count("video") == 1 and kinds.count("audio") == 1, kinds
    codecs = {x["codec_type"]: x["codec_name"] for x in info["streams"]}
    assert codecs == {"video": "h264", "audio": "aac"}  # 다시 인코딩하지 않았다
    assert abs(duration(tools, out) - s["media_seconds"]) <= 2.0
    left = sorted(p.name for p in out.parent.iterdir())
    assert left == [out.name], left  # 영상·음성 원본 모두 지웠다(기본 설정: 원본 삭제)
    # 따로 받는 마스터에서 기본 음성만 받았다(DEFAULT=YES)
    assert server.count("/hls/") and not any("/alow/" in p for p, _ in server.calls)
    assert any("/aud/a" in p for p, _ in server.calls)


def test_split_audio_stall_ends_session(tmp_path, server, tools, split_media):
    """음성만 멈춰도 녹화 전체가 멈춘 것으로 본다."""
    h = _split_harness(tmp_path, server, tools, split_media, stream_timeout=2.0)
    server.go_live(title="음성 멈춤", total=110, initial=20, rate=10.0)

    async def scenario():
        async with h:
            rec = await h.until(h.recording, what="녹화 시작")
            part = Path(rec["part_path"])
            await h.until(lambda: audio_part(part).exists() and audio_part(part).stat().st_size > 0, what="음성 원본")
            server.audio_frozen = 30
            return await h.until(lambda: next((x for x in h.sessions() if x["ended_at"]), None), timeout=30,
                                 what="녹화 끝")

    s = asyncio.run(scenario())
    assert "stream_timeout" in (s["end_detail"] or ""), s


def _segment_calls(server, prefix: str) -> list[int]:
    """받은 조각 요청의 순서(server.calls 안의 위치)와 조각 번호."""
    out = []
    for i, (path, _) in enumerate(server.calls):
        name = path.rsplit("/", 1)[-1]
        if name.startswith(prefix) and name[1:6].isdigit():
            out.append((i, int(name[1:6])))
    return out


def test_split_backlog_interleaves_tracks(tmp_path, server, tools, split_media):
    """밀린 구간(되감기)을 따라잡는 동안 영상과 음성을 번갈아 받는다.
    한쪽이 밀린 조각을 모두 받을 때까지 다른 쪽이 기다리면, 그 사이에 멈추었을 때 음성이 비거나 크게 모자란다."""
    h = _split_harness(tmp_path, server, tools, split_media)
    h.store.set_settings({"rewind_seconds": 100})
    b = server.go_live(title="밀린 구간", total=115, initial=100, rate=1.0)
    slice_segs = int(receiver.CATCHUP_SLICE)  # 가짜 조각은 1초

    async def scenario():
        async with h:
            await h.until(h.recording, what="녹화 시작")
            await h.until(lambda: any(n >= 99 for _, n in _segment_calls(server, "a")), timeout=30, what="음성 따라잡기")
            b.end()
            return (await h.until(lambda: h.finalized(1), timeout=60, what="마무리"))[0]

    s = asyncio.run(scenario())
    video, audio = _segment_calls(server, "v"), _segment_calls(server, "a")
    assert video and audio
    # 음성이 시작 조각을 정한 뒤에 영상 조각을 받기 시작한다
    first_audio_list = next(i for i, (p, _) in enumerate(server.calls) if "/aud/" in p and p.endswith("media.m3u8"))
    assert first_audio_list < video[0][0], (first_audio_list, video[0][0])
    assert video[0][1] == audio[0][1]  # 같은 조각에서 시작했다
    first_audio = audio[0][0]
    last_backlog_video = max(i for i, n in video if n < 100)
    assert first_audio < last_backlog_video, (first_audio, last_backlog_video)  # 영상이 밀린 구간을 다 받기 전에 음성도 받았다
    # 영상이 먼저 받는 양은 한 번에 받는 상한을 넘지 않는다
    assert sum(1 for i, _ in video if i < first_audio) <= slice_segs + 1
    assert s["finalize_status"] == "done", h.brief()
    assert "음성 합침" in s["finalize_detail"] and "경고" not in s["finalize_detail"], s["finalize_detail"]
    out = Path(s["output_path"])
    assert abs(duration(tools, out) - s["media_seconds"]) <= 2.0


def test_split_video_start_follows_audio_when_audio_list_is_shorter(tmp_path, server, tools, split_media):
    """영상 시작 조각이 음성 재생목록에 없으면(되감기가 목록 맨 앞에서 시작해 음성 쪽에서는 이미 빠진 경우)
    영상 시작을 음성 첫 조각으로 옮긴다. 합칠 때 두 파일을 각자 0초부터로 맞추므로 시작이 다르면 그만큼 어긋난다."""
    h = _split_harness(tmp_path, server, tools, split_media)
    h.store.set_settings({"rewind_seconds": 3600})  # 목록 맨 앞까지 닿는다. 영상은 맨 앞에서 10초(가짜 조각 10개) 안쪽에서 시작한다
    server.audio_head_trim = 13
    b = server.go_live(title="음성 목록이 짧다", total=70, initial=60, rate=1.0)

    async def scenario():
        async with h:
            await h.until(h.recording, what="녹화 시작")
            await h.until(lambda: any(n >= 59 for _, n in _segment_calls(server, "a")), timeout=30, what="음성 따라잡기")
            b.end()
            return (await h.until(lambda: h.finalized(1), timeout=60, what="마무리"))[0]

    s = asyncio.run(scenario())
    video, audio = _segment_calls(server, "v"), _segment_calls(server, "a")
    assert video[0][1] == audio[0][1] == 13, (video[:2], audio[:2])
    assert s["finalize_status"] == "done" and "경고" not in s["finalize_detail"], s["finalize_detail"]
    assert "영상 시작을 3.0초 늦춥니다" in h.log_text()  # 가짜 조각은 1초


def test_split_start_survives_sliding_window(tmp_path, server, tools, split_media):
    """되감기가 재생목록 맨 앞까지 닿고 목록이 밀려 나가는 중이어도 두 트랙이 같은 조각에서 빠짐 없이 시작한다.
    영상은 음성이 기준을 정하고 첫 묶음을 받은 뒤 목록을 다시 읽으므로, 맨 앞 조각에서 시작하면 그 사이 목록에서 빠질 수 있다."""
    h = _split_harness(tmp_path, server, tools, split_media)
    h.store.set_settings({"rewind_seconds": 3600})
    server.tm_window = 40
    server.split_delay = 0.02  # 음성 첫 묶음(30조각)을 받는 0.6초 동안 목록이 3조각 밀린다
    b = server.go_live(title="밀려 나가는 목록", total=110, initial=40, rate=5.0)

    async def scenario():
        async with h:
            await h.until(h.recording, what="녹화 시작")
            await h.until(lambda: any(n >= 109 for _, n in _segment_calls(server, "a")), timeout=40, what="끝까지")
            b.end()
            return (await h.until(lambda: h.finalized(1), timeout=60, what="마무리"))[0]

    s = asyncio.run(scenario())
    video, audio = _segment_calls(server, "v"), _segment_calls(server, "a")
    assert video[0][1] == audio[0][1], (video[:2], audio[:2])
    assert "빠졌습니다" not in h.log_text() and "늦춥니다" not in h.log_text()
    assert {n for _, n in video} == {n for _, n in audio} == set(range(video[0][1], 110))
    assert s["finalize_status"] == "done" and "경고" not in s["finalize_detail"], s["finalize_detail"]


def test_split_endlist_during_catchup_gets_every_backlog_segment(tmp_path, server, tools, split_media):
    """밀린 구간을 잘라 받는 도중에 방송이 끝나(ENDLIST) 도 남은 조각을 두 트랙 모두 끝까지 받는다."""
    h = _split_harness(tmp_path, server, tools, split_media)
    h.store.set_settings({"rewind_seconds": 100})
    server.split_delay = 0.02
    b = server.go_live(title="따라잡다 끝남", total=100, initial=100, rate=1.0)

    async def scenario():
        async with h:
            await h.until(lambda: _segment_calls(server, "v"), what="영상 조각")
            b.end()
            return (await h.until(lambda: h.finalized(1), timeout=60, what="마무리"))[0]

    s = asyncio.run(scenario())
    video = {n for _, n in _segment_calls(server, "v")}
    audio = {n for _, n in _segment_calls(server, "a")}
    first = min(video)
    assert video == audio == set(range(first, 100)), (sorted(set(range(first, 100)) - video), sorted(set(range(first, 100)) - audio))
    assert s["finalize_status"] == "done" and "경고" not in s["finalize_detail"], s["finalize_detail"]


def test_empty_audio_original_warns_and_is_removed(tmp_path, server, tools, split_media):
    """음성을 따로 받기로 했지만 한 조각도 받지 못했으면 영상만 마무리하고 기록에 경고를 남긴 뒤 빈 음성 원본을 지운다."""
    h = Harness(tmp_path, server, tools)
    h.add_channel()
    folder = h.root / "ch1"
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / "음성 없음.mp4"
    part = Path(str(final) + ".part")
    part.write_bytes(b"".join((split_media / f"v{i:05d}.ts").read_bytes() for i in range(5)))
    audio_part(part).write_bytes(b"")
    sid = h.store.create_session(channel_id="0123456789abcdef0123456789abcdef", live_id="1", title="음성 없음",
                                 source="live", part_path=str(part), final_path=str(final))
    h.store.update_session(sid, ended_at="2026-11-13T00:00:00+00:00", finalize_status="pending")

    async def scenario():
        async with h:
            await h.until(lambda: h.finalized(1), what="마무리")

    asyncio.run(scenario())
    s = h.store.get_session(sid)
    assert s["finalize_status"] == "done", s
    assert "음성을 받지 못해 영상만 남겼습니다" in s["finalize_detail"] and "음성 합침" not in s["finalize_detail"], s
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["음성 없음.mp4"], names  # 빈 음성 원본도 지웠다


def _ff(tools, *args):
    subprocess.run([tools[0], "-nostdin", "-hide_banner", "-loglevel", "error", *args], check=True)


class _Settings:
    remux_enabled = False  # 꺼 두어도 음성을 붙이려면 합친다
    delete_original = False
    finalize_low_priority = False


def test_finalize_merge_length_warning_and_retry(tmp_path, tools, split_media):
    """길이 차이가 2초를 넘으면 기록에 경고. 실패하면 두 원본을 함께 남기고 다시 마무리가 함께 찾는다."""
    from live_recorder.core.config import AppConfig

    folder = tmp_path / "rec"
    folder.mkdir()
    final = folder / "방송.mp4"
    part = Path(str(final) + ".part")
    with open(part, "wb") as f:
        for i in range(10):
            f.write((split_media / f"v{i:05d}.ts").read_bytes())
    audio = audio_part(part)
    with open(audio, "wb") as f:
        for i in range(5):
            f.write((split_media / f"a{i:05d}.aac").read_bytes())
    cfg = AppConfig(data_dir=tmp_path / "d", record_root=folder, ffmpeg=tools[0], ffprobe=tools[1])
    fz = Finalizer(cfg, store=None)
    status, detail, out = asyncio.run(fz.finalize_file(part, final, _Settings(), audio=audio))
    assert status == "done", detail
    assert "음성 합침" in detail and "경고" in detail and "길이가 다릅니다" in detail, detail
    kept = sorted(p.name for p in folder.iterdir())
    assert kept == ["방송.mp4", "방송.raw.audio.aac", "방송.raw.ts"], kept
    assert raw_audio_of(folder / "방송.raw.ts") == folder / "방송.raw.audio.aac"

    # 변환 실패: 망가진 음성 원본이면 둘 다 그대로 남는다
    final2 = folder / "둘째.mp4"
    part2 = Path(str(final2) + ".part")
    part2.write_bytes((split_media / "v00000.ts").read_bytes())
    audio2 = audio_part(part2)
    audio2.write_bytes(b"\x00" * 4096)
    status, detail, out = asyncio.run(fz.finalize_file(part2, final2, _Settings(), audio=audio2))
    assert status == "failed" and "둘째.raw.ts" in detail and "둘째.raw.audio" in detail, detail
    assert not part2.exists() and not audio2.exists()


def test_finalize_merge_audio_longer_than_video(tmp_path, tools, split_media):
    """따라잡는 도중 멈추면 음성이 영상보다 길 수 있다. 결과의 영상 길이로 재어 실패로 보지 않고 길이 차 경고만 남긴다."""
    from live_recorder.core.config import AppConfig
    folder = tmp_path / "rec"
    folder.mkdir()
    final = folder / "음성이 길다.mp4"
    part = Path(str(final) + ".part")
    part.write_bytes(b"".join((split_media / f"v{i:05d}.ts").read_bytes() for i in range(5)))
    audio = audio_part(part)
    audio.write_bytes(b"".join((split_media / f"a{i:05d}.aac").read_bytes() for i in range(10)))
    cfg = AppConfig(data_dir=tmp_path / "d", record_root=folder, ffmpeg=tools[0], ffprobe=tools[1])
    status, detail, out = asyncio.run(Finalizer(cfg, store=None).finalize_file(part, final, _Settings(), audio=audio))
    assert status == "done", detail
    assert "음성 합침" in detail and "길이가 다릅니다" in detail, detail


def test_merge_failure_keeps_both_and_notifies(tmp_path, server, tools, split_media):
    """합치기에 실패하면 두 원본을 지우지 않고 남기고 마무리 실패로 알린다."""
    h = Harness(tmp_path, server, tools)
    h.enable_telegram(notify_finalize_failed=True)
    h.add_channel()
    folder = h.root / "ch1"
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / "합치기 실패.mp4"
    part = Path(str(final) + ".part")
    part.write_bytes(b"".join((split_media / f"v{i:05d}.ts").read_bytes() for i in range(5)))
    audio_part(part).write_bytes(b"\x00" * 8192)  # 음성 원본이 깨졌다
    sid = h.store.create_session(channel_id="0123456789abcdef0123456789abcdef", live_id="1", title="합치기 실패",
                                 source="live", part_path=str(part), final_path=str(final))
    h.store.update_session(sid, ended_at="2026-11-13T00:00:00+00:00", finalize_status="pending")

    async def scenario():
        async with h:
            await h.until(lambda: h.finalized(1), what="마무리")
            await h.until(lambda: server.tg_messages, what="알림")

    asyncio.run(scenario())
    s = h.store.get_session(sid)
    assert s["finalize_status"] == "failed" and "원본 보존" in s["finalize_detail"], s
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["합치기 실패.raw.audio.ts", "합치기 실패.raw.ts"], names
    assert any("마무리 실패" in m["text"] for m in server.tg_messages)


# ---- 빠진 소리 채우기 ----
def _receive(folder, split_media, order) -> tuple[Path, Path]:
    """order의 (종류, 번호)를 수신기가 받은 순서로 쓴다."""
    video, audio = folder / "방송.mp4.part", audio_part(folder / "방송.mp4.part")
    r = receiver.Receiver({"output": str(video), "audio_output": str(audio), "master_url": "http://127.0.0.1/m"})
    r.emit = lambda *a, **k: None
    r.audio = receiver.Track("audio", str(audio))
    with open(video, "wb", buffering=0) as v, open(audio, "wb", buffering=0) as a:
        r.video.file, r.audio.file = v, a
        for kind, n in order:
            name = f"v{n:05d}.ts" if kind == "v" else f"a{n:05d}.aac"
            r._store_segment(r.video if kind == "v" else r.audio, receiver.Segment(n, "", 1.0, None, None),
                             (split_media / name).read_bytes())
    r.client.close()
    return video, audio


class _Remux(_Settings):
    remux_enabled = True


def _finish(tools, folder, video, audio, expected):
    from live_recorder.core.config import AppConfig
    cfg = AppConfig(data_dir=folder / "d", record_root=folder, ffmpeg=tools[0], ffprobe=tools[1])
    return asyncio.run(Finalizer(cfg, store=None).finalize_file(video, folder / "방송.mp4", _Remux(), expected=expected, audio=audio))


def _silences(tools, path) -> list[tuple[float, float]]:
    err = subprocess.run([tools[0], "-hide_banner", "-i", str(path), "-map", "0:a", "-af", "silencedetect=n=-50dB:d=0.3", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stderr
    words = err.replace("\n", " ").split()
    return [(float(words[i + 1]), float(words[words.index("silence_end:", i) + 1])) for i, w in enumerate(words) if w == "silence_start:"]


@pytest.mark.parametrize("lost_v,lost_a", [
    ((), ()), (range(5, 8), range(5, 8)), ((), range(5, 8)), (range(5, 8), ()), (range(5, 21), range(5, 21)), (range(5, 21), ())])
def test_lost_segments_keep_sync(tmp_path, tools, split_media, caplog, lost_v, lost_a):
    caplog.set_level("INFO")
    order = [(k, n) for n in range(30) for k, lost in (("v", lost_v), ("a", lost_a)) if n not in lost]
    video, audio = _receive(tmp_path, split_media, order)
    if not lost_a:
        assert audio.read_bytes() == b"".join((split_media / f"a{n:05d}.aac").read_bytes() for n in range(30))
    status, detail, out = _finish(tools, tmp_path, video, audio, 30.0)
    assert status == "done" and "경고" not in detail, detail
    # 1%보다 짧은 구멍은 길이 검증이 잡지 못하므로 첫 변환부터 빈자리를 남겨야 한다
    assert not any(getattr(x, "event", "") == "remux_retry" for x in caplog.records)
    info = {s["codec_type"]: float(s["duration"]) for s in probe(tools, out)["streams"]}
    assert abs(info["video"] - 30) < 0.3 and abs(info["audio"] - 30) < 0.3, info
    quiet = _silences(tools, out)
    if lost_a:
        assert len(quiet) == 1 and abs(quiet[0][0] - lost_a[0]) < 0.1 and abs(quiet[0][1] - lost_a[-1] - 1) < 0.1, quiet
    else:
        assert not quiet


def test_lost_first_segment_keeps_sync(tmp_path, tools, split_media):
    """한쪽의 첫 조각을 잃어도, 음성을 먼저 받아도 두 파일은 영상이 시작한 시각에서 함께 시작한다."""
    late = tmp_path / "late"
    late.mkdir()
    video, audio = _receive(late, split_media, [("a", n) for n in range(2, 10)] + [("v", n) for n in range(10)])
    _, _, out = _finish(tools, late, video, audio, 10.0)
    (begin, end), = _silences(tools, out)
    assert begin < 0.1 and abs(end - 2) < 0.1

    early = tmp_path / "early"
    early.mkdir()
    video, audio = _receive(early, split_media, [("a", n) for n in range(10)] + [("v", n) for n in range(2, 10)])
    kept = b"".join((split_media / f"a{n:05d}.aac").read_bytes() for n in range(2, 10))
    assert audio.read_bytes()[-len(kept) + 2000:] == kept[2000:] and abs(len(audio.read_bytes()) - len(kept)) < 2000
    status, detail, _ = _finish(tools, early, video, audio, 8.0)
    assert status == "done" and "경고" not in detail, detail


def test_hole_without_separate_audio_is_finalized(tmp_path, tools, split_media):
    """10초 넘게 빠진 MPEG-TS는 ffmpeg가 당겨 붙인다. 빈자리를 남겨 다시 만들면 길이가 맞는다."""
    video = tmp_path / "방송.mp4.part"
    video.write_bytes(b"".join((split_media / f"v{n:05d}.ts").read_bytes() for n in range(30) if n not in range(5, 21)))
    status, detail, out = _finish(tools, tmp_path, video, None, 30.0)
    assert status == "done", detail
    assert abs(duration(tools, out) - 30) < 0.5


def test_clock_change_with_separate_audio_is_finalized(tmp_path, tools, split_media):
    """빈자리를 남기는 변환도 시각이 뒤로 돌아간 자리는 빈자리로 보지 않고 이어 붙인다."""
    joined, later = tmp_path / "joined.ts", tmp_path / "later.ts"
    joined.write_bytes(b"".join((split_media / f"v{n:05d}.ts").read_bytes() for n in range(5)))
    _ff(tools, "-i", str(joined), "-c", "copy", "-output_ts_offset", "1000", "-f", "mpegts", str(later))
    video, audio = _receive(tmp_path, split_media, [(k, n) for n in range(5, 15) for k in "va"])
    video.write_bytes(later.read_bytes() + video.read_bytes())
    audio.write_bytes(b"".join((split_media / f"a{n:05d}.aac").read_bytes() for n in range(15)))
    status, detail, out = _finish(tools, tmp_path, video, audio, 15.0)
    assert status == "done" and abs(duration(tools, out) - 15) < 0.5, detail


def test_audio_timeline_edges(split_media):
    seg = lambda n: (split_media / f"a{n:05d}.aac").read_bytes()
    at = lambda n, pts: id3_timestamp(round(pts * 90000) % 2 ** 33) + seg(n)[len(id3_timestamp(0)):]
    wrap = 2 ** 33 / 90000
    t = aac.Timeline()
    t.end = wrap - 1
    assert t.fit(at(0, wrap - 1)) == (at(0, wrap - 1), 0.0)
    data, fixed = t.fit(at(1, 2))  # 한 바퀴 도는 자리에서 2초가 빠졌다
    assert abs(fixed - 2) < 0.05 and data.endswith(at(1, 2))
    assert t.fit(at(2, 3))[1] == 0
    assert t.fit(at(3, 50000)) == (at(3, 50000), 0.0)  # 시계가 바뀌면 채우지 않고 거기서 다시 잰다
    assert t.fit(at(4, 51))[1] == 0 and t.fit(at(5, 52))[1] == 0
    assert abs(t.fit(at(6, 52.5))[1] + 0.5) < 0.05  # 겹친 앞부분
    for other in (b"", b"ID3", b"\x00\x00\x00\x18ftyp", seg(0)[:-3], b"ID3".ljust(300, b".")):
        assert aac.Timeline().fit(other) == (other, 0.0)


@pytest.mark.parametrize("layout", ["mono", "stereo", "3.0", "4.0", "5.0", "5.1"])
def test_silence_decodes(tmp_path, tools, layout):
    raw = subprocess.run([tools[0], "-v", "error", "-f", "lavfi", "-i", f"anoisesrc=r=44100:d=1,aformat=channel_layouts={layout}",
                          "-c:a", "aac", "-f", "adts", "-"], capture_output=True, check=True).stdout
    t = aac.Timeline()
    t.fit(id3_timestamp(0) + raw)
    data, fixed = t.fit(id3_timestamp(3 * 90000) + raw)
    assert abs(fixed - 2) < 0.05
    r = subprocess.run([tools[0], "-v", "error", "-f", "aac", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-"], input=data, capture_output=True)
    assert r.returncode == 0 and not r.stderr, r.stderr
    assert not any(r.stdout[8192:2 * 44100 * 2 - 16384]) and any(r.stdout[2 * 44100 * 2 + 8192:])


# ---- 멈출 때 영상과 소리의 끝 맞추기 ----
def _stop_after_video(tmp_path, server, split_media, monkeypatch, on_stop=lambda r: None, **live):
    """영상 조각을 여럿 받고 소리를 받기 전에 종료 신호가 온 상황."""
    server.split = split_media
    b = server.go_live(initial=20, rate=0.001, **live)
    r = receiver.Receiver({"output": str(tmp_path / "part"), "master_url": server._playback(b, "live")["media"][0]["path"],
                           "allowed_hosts": ["127.0.0.1"], "allow_http": True, "reload_interval": 0.05})
    events = []
    r.emit = lambda event, **data: events.append((event, data))
    store, read = r._store_segment, r._playlist

    def spy_read(track):
        if track.kind == "video" and r.video.last_seq == 19 and r.audio.last_seq == 19:
            b.initial = 24  # 둘 다 따라잡은 뒤, 영상 목록을 읽기 직전에 새 조각 넷이 나온다
        return read(track)

    def spy_store(track, seg, data):
        store(track, seg, data)
        if track.kind == "video" and seg.seq == 23:
            assert r.audio.last_seq == 19  # 영상만 앞섰다
            on_stop(r)
            r.on_signal()

    monkeypatch.setattr(r, "_playlist", spy_read)
    monkeypatch.setattr(r, "_store_segment", spy_store)
    started = time.monotonic()
    code = r.run()
    assert code == 0 and events[-1][0] == "exit" and events[-1][1]["reason"] == "signal", events[-1]
    return r, time.monotonic() - started


def test_stop_between_tracks_keeps_audio_even(tmp_path, server, split_media, monkeypatch):
    r, _ = _stop_after_video(tmp_path, server, split_media, monkeypatch)
    assert r.video.last_seq == 23 and r.audio.last_seq == 23, (r.video.last_seq, r.audio.last_seq)
    assert r.audio.last_end == r.video.last_end
    first = r.audio.written_first
    assert audio_part(tmp_path / "part").read_bytes() == b"".join(
        (split_media / f"a{n:05d}.aac").read_bytes() for n in range(first, 24))


def test_stop_without_more_audio_ends_in_time(tmp_path, server, split_media, monkeypatch):
    """마저 받을 음성이 나오지 않아도 정한 시간 안에 정상으로 끝난다."""
    monkeypatch.setattr(receiver, "DRAIN_SECONDS", 0.6)
    r, took = _stop_after_video(tmp_path, server, split_media, monkeypatch,
                                on_stop=lambda r: setattr(server, "audio_frozen", 21))
    assert r.video.last_seq == 23 and r.audio.last_seq == 20
    assert took < 5


def test_second_signal_stops_drain(tmp_path, server, split_media, monkeypatch):
    monkeypatch.setattr(receiver, "DRAIN_SECONDS", 30.0)

    def freeze(r):
        server.audio_frozen = 20
        threading.Timer(0.5, lambda: r.on_signal()).start()

    r, took = _stop_after_video(tmp_path, server, split_media, monkeypatch, on_stop=freeze)
    assert r.audio.last_seq == 19 and took < 10
