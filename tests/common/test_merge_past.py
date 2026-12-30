"""지난 부분과 실시간 녹화 합치기: 번호 이음매와 같은 방송 합치기 보류."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import CHANNEL, Harness, fast_timings
from live_recorder.core import store as st
from live_recorder.recording import merge as merge_mod
from test_merge import _add_done_session, _probe_packet_rows

SEGMENTS = 30  # 2초 조각(GOP 하나, 60프레임)
SPLIT = 15  # 앞 15개가 지난 부분, 뒤 15개가 실시간 녹화
GOP = 60
T0 = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
SKEWS = (-5.0, -0.1, 0.0, 0.1, 5.0)


@dataclass(frozen=True)
class Halves:
    whole: Path
    front: Path
    back: Path
    front_seconds: float
    back_seconds: float


@pytest.fixture(scope="module")
def halves(tools, tmp_path_factory) -> Halves:
    """이어진 원본 60초를 조각 경계에서 둘로 나눠 따로 싼 것과, 통째로 싼 것."""
    ffmpeg, ffprobe = tools
    work = tmp_path_factory.mktemp("past_halves")
    raw = work / "raw.mp4"
    subprocess.run([
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=30:d={SEGMENTS * 2}",
        "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={SEGMENTS * 2}",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", str(raw),
    ], check=True)
    seg_dir = work / "segs"
    seg_dir.mkdir()
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-i", str(raw), "-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", str(seg_dir / "seg_%03d.ts"), str(seg_dir / "play.m3u8"),
    ], check=True)
    segs = sorted(seg_dir.glob("seg_*.ts"))
    assert len(segs) == SEGMENTS

    def remux(parts: list[Path], dst: Path) -> Path:
        lst = dst.with_suffix(".txt")
        lst.write_text("".join(f"file {p}\n" for p in parts), encoding="utf-8")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(dst)], check=True)
        return dst

    def seconds(path: Path) -> float:
        probe = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, path), path, {})
        return probe.audio_duration or probe.video_duration

    front, back = remux(segs[:SPLIT], work / "front.mp4"), remux(segs[SPLIT:], work / "back.mp4")
    return Halves(remux(segs, work / "whole.mp4"), front, back, seconds(front), seconds(back))


@pytest.fixture
def h(tmp_path, server, tools):
    harness = Harness(tmp_path / "h", server, tools, timings=fast_timings())
    harness.add_channel()
    (harness.root / "ch1").mkdir(parents=True, exist_ok=True)
    yield harness
    harness.store.close()


def _pair(h: Harness, halves: Halves, live_id: str, *, skew: float = 0.0, front_source: str = st.SOURCE_PAST,
          front_seq: tuple[int | None, int | None] = (0, SPLIT - 1), back_seq: tuple[int | None, int | None] = (SPLIT, SEGMENTS - 1),
          clean_exit: int = 1) -> tuple[int, int, Path, Path]:
    """뒤 절반을 실시간 녹화로, 앞 절반을 지난 부분으로 등록한다(실제처럼 실시간 녹화의 줄이 먼저 생긴다).
    skew는 앞 절반의 시각이 어긋난 초다. +면 뒤와 겹치고 -면 틈이 난다."""
    p_front = h.root / "ch1" / f"{live_id} 처음.mp4"
    p_back = h.root / "ch1" / f"{live_id} 실시간.mp4"
    shutil.copyfile(halves.front, p_front)
    shutil.copyfile(halves.back, p_back)
    seam = T0 + timedelta(seconds=halves.front_seconds)
    shift = timedelta(seconds=skew)
    back_sid = _add_done_session(h.store, CHANNEL, live_id, p_back, first_media=seam,
                                 last_media=seam + timedelta(seconds=halves.back_seconds), end_reason=st.END_BROADCAST)
    front_sid = _add_done_session(h.store, CHANNEL, live_id, p_front, first_media=T0 + shift, last_media=seam + shift,
                                  ended_at=seam + timedelta(hours=1), end_reason=st.END_BROADCAST, clean_exit=clean_exit)
    h.store.update_session(back_sid, source="live", first_seq=back_seq[0], last_seq=back_seq[1])
    h.store.update_session(front_sid, source=front_source, first_seq=front_seq[0], last_seq=front_seq[1])
    assert front_sid > back_sid
    return front_sid, back_sid, p_front, p_back


def _check(h: Harness, live_id: str, **kwargs) -> merge_mod.Eligibility:
    return merge_mod.check_group(h.store, h.cfg, h.cfg.ffprobe, h.disk_free, "chzzk", CHANNEL, live_id, **kwargs)


def _run_merges(h: Harness, merger: merge_mod.Merger, merge_ids: list[int]) -> None:
    async def run() -> None:
        merger.start()
        try:
            await h.until(lambda: all(h.store.get_merge(m)["status"] not in st.Store.MERGE_ACTIVE_STATUSES for m in merge_ids),
                          timeout=120, what="합치기 끝")
        finally:
            await merger.stop()

    asyncio.run(run())


def _payload(rows: list[tuple[int, int, str, str]]) -> list[tuple[int, str, str]]:
    return [(size, flags, dhash) for _, size, flags, dhash in rows]


# ---- 번호 이음매 ----
def test_past_joins_live_by_segment_number_whatever_the_clocks_say(h, tools, halves):
    """조각 번호가 이어지면 지난 부분의 시각이 5초까지 어긋나도 한 프레임도 자르지 않고, 결과가 모두 같다."""
    _, ffprobe = tools
    whole = _probe_packet_rows(ffprobe, halves.whole)
    back_first_gop = _payload(_probe_packet_rows(ffprobe, halves.back)[0][:GOP])
    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
    queued = {}
    for skew in SKEWS:
        live_id = f"seam{skew:+.1f}"
        front_sid, back_sid, p_front, p_back = _pair(h, halves, live_id, skew=skew)
        elig = _check(h, live_id)
        assert elig.eligible and elig.auto_eligible and (elig.gaps, elig.overlaps, elig.warning) == ([0.0], [0.0], ""), skew
        assert [s["id"] for s in elig.sessions] == [front_sid, back_sid]  # 지난 부분이 맨 앞이다(줄 번호가 아니라 미디어 시각 순)
        assert merge_mod.compute_fragments_trims(ffprobe, elig.fragments) == [merge_mod.FragmentTrim()] * 2
        queued[skew] = (merger.enqueue("chzzk", CHANNEL, live_id, auto=True), p_front, p_back)
    _run_merges(h, merger, [row["id"] for row, _, _ in queued.values()])

    results = []
    for skew, (row, p_front, p_back) in queued.items():
        done = h.store.get_merge(row["id"])
        verify = done["verify_result"]
        assert done["status"] == "done" and verify["passed"] is True, (skew, done["detail"])
        assert (verify["trimmed_video_packets"], verify["trimmed_audio_packets"]) == (0, 0)
        # 합본은 첫 조각인 지난 부분의 이름을 쓴다
        assert done["output_path"] == str(p_front) and not p_back.exists()
        assert (Path(done["fragment_dir"]) / p_back.name).is_file() and (Path(done["fragment_dir"]) / p_front.name).is_file()
        merged = _probe_packet_rows(ffprobe, p_front)
        assert len(merged[0]) == len(whole[0]) == SEGMENTS * GOP and len(merged[1]) == len(whole[1])
        assert _payload(merged[0]) == _payload(whole[0]) and _payload(merged[1]) == _payload(whole[1])
        seam = SPLIT * GOP
        assert _payload(merged[0][seam:seam + GOP]) == back_first_gop and "K" in merged[0][seam][2]  # 뒤 파일의 첫 GOP
        results.append(merged)
    assert all(r == results[0] for r in results[1:])  # 시각까지 같다


def test_the_same_files_without_a_past_session_keep_the_time_rules(h, tools, halves):
    """같은 자료·같은 번호라도 지난 부분이 아니면 지금처럼 시각으로 판정하고 겹친 만큼 자른다."""
    _, ffprobe = tools
    whole = _probe_packet_rows(ffprobe, halves.whole)
    trimmed_gops = {-0.1: 0, 0.0: 0, 0.1: 1, 5.0: 3}  # 겹침 - 0.05초 이상인 첫 키프레임까지 자른다
    for skew in SKEWS:
        live_id = f"live{skew:+.1f}"
        _pair(h, halves, live_id, skew=skew, front_source="live")
        elig = _check(h, live_id)
        if skew == -5.0:
            assert not elig.eligible and "빈틈 5.0초" in elig.reason
            assert _check(h, live_id, allow_gaps=True).warning == "빈틈 5.0초 포함"
            continue
        assert elig.eligible and elig.gaps == [pytest.approx(max(0.0, -skew), abs=0.002)]
        assert elig.overlaps == [pytest.approx(max(0.0, skew), abs=0.002)]
        trim = merge_mod.compute_fragments_trims(ffprobe, elig.fragments)[1]
        assert trim.trimmed_video_packets == trimmed_gops[skew] * GOP and (trim.inpoint_sec is not None) == (skew > 0)

    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
    row = merger.enqueue("chzzk", CHANNEL, "live+0.1")
    _run_merges(h, merger, [row["id"]])
    done = h.store.get_merge(row["id"])
    assert done["status"] == "done" and done["verify_result"]["trimmed_video_packets"] == GOP
    merged = _probe_packet_rows(ffprobe, Path(done["output_path"]))
    seam = SPLIT * GOP
    assert _payload(merged[0]) == _payload(whole[0][:seam] + whole[0][seam + GOP:])  # 뒤 파일의 첫 GOP가 빠진다


@pytest.mark.parametrize("case,kwargs", [
    ("번호가 하나 비었다", {"back_seq": (SPLIT + 1, SEGMENTS - 1)}),
    ("번호가 하나 겹친다", {"front_seq": (0, SPLIT)}),
    ("앞이 깨끗이 끝나지 않았다", {"clean_exit": 0}),
    ("앞의 마지막 번호가 없다", {"front_seq": (0, None)}),
    ("뒤의 첫 번호가 없다", {"back_seq": (None, SEGMENTS - 1)}),
])
def test_past_that_does_not_line_up_by_number_follows_the_time_rules(h, tools, halves, case, kwargs):
    _, ffprobe = tools
    _pair(h, halves, "overlap", skew=5.0, **kwargs)
    elig = _check(h, "overlap")
    assert elig.eligible and elig.overlaps == [pytest.approx(5.0, abs=0.05)], case
    trim = merge_mod.compute_fragments_trims(ffprobe, elig.fragments)[1]
    assert trim.inpoint_sec is not None and trim.trimmed_video_packets == 3 * GOP, case

    _pair(h, halves, "gap", skew=-5.0, **kwargs)
    elig = _check(h, "gap")
    assert not elig.eligible and "빈틈 5.0초" in elig.reason, case


def test_number_seam_still_needs_the_same_format(h, tools, halves, tmp_path):
    """번호가 이어져도 형식이 다르면 잇지 않는다."""
    ffmpeg, _ = tools
    front_sid, _, p_front, _ = _pair(h, halves, "format")
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=4", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=4",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-ar", "48000", "-ac", "2", str(p_front),
    ], check=True)
    h.store.update_session(front_sid, bytes=p_front.stat().st_size)
    elig = _check(h, "format")
    assert not elig.eligible and "해상도가 다릅니다" in elig.reason


# ---- 같은 방송 합치기 보류 ----
class _Notes:
    def __init__(self) -> None:
        self.kinds: list[str] = []

    def notify(self, settings, kind, *args) -> None:
        self.kinds.append(kind)


def _hold_job(h: Harness, live_id: str) -> int:
    job_id = h.store.create_past_job(
        platform="chzzk", channel_id=CHANNEL, live_id=live_id, folder=str(h.root / "ch1"),
        part_path=str(h.root / "ch1" / f"{live_id} 지난.part"), final_path=str(h.root / "ch1" / f"{live_id} 지난.mp4"),
        start_seq=0, stop_seq=SPLIT, stop_time=T0.isoformat(timespec="milliseconds"), segment_seconds=2.0,
    )
    assert job_id is not None
    return job_id


def _past_session_row(live_id: str, h: Harness) -> dict:
    return dict(first_seq=0, last_seq=SPLIT - 1, clean_exit=1, end_reason=st.END_BROADCAST, finalize_status="pending", bytes=0,
                started_at=(T0 + timedelta(minutes=30)).isoformat(timespec="milliseconds"),
                ended_at=(T0 + timedelta(minutes=50)).isoformat(timespec="milliseconds"),
                final_path=str(h.root / "ch1" / f"{live_id} 지난.mp4"))


def _auto_now() -> datetime:
    return T0 + timedelta(hours=2)  # 마지막 세션이 끝난 지 10분은 넘고 24시간은 안 됐다


@pytest.mark.parametrize("state", [*st.PAST_ACTIVE, "finalize_pending", "finalize_running"])
def test_a_broadcast_is_not_merged_while_its_past_part_is_unfinished(h, halves, monkeypatch, state):
    """일이 끝나지 않았거나 받은 것의 마무리가 끝나지 않았으면 그 방송은 자동으로도 수동으로도 합치지 않는다. 다른 방송은 그대로다."""
    h.store.set_settings({"merge_auto": True, "merge_pause_mode": "none"})
    held_ids = list(_pair(h, halves, "held", front_source="live")[:2])
    _pair(h, halves, "free", front_source="live")
    job_id = _hold_job(h, "held")
    past_sid = None
    if state in st.PAST_ACTIVE:
        h.store.update_past_job(job_id, status=state)
    else:
        past_sid = h.store.finish_past_job(job_id, "done", "past_done", session=_past_session_row("held", h))
        h.store.update_session(past_sid, finalize_status=state.removeprefix("finalize_"))
    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)

    for kwargs in ({}, {"session_ids": held_ids}, {"session_ids": held_ids, "allow_gaps": True}):
        elig = _check(h, "held", **kwargs)  # 화면의 확인 응답(/api/merges/check)이 이 결과를 그대로 낸다
        assert not elig.eligible and not elig.auto_eligible and elig.reason == merge_mod.PAST_HOLD_REASON
        with pytest.raises(merge_mod.MergeError) as err:
            merger.enqueue("chzzk", CHANNEL, "held", **kwargs)
        assert (err.value.message, err.value.status) == ("이 방송의 지난 부분을 받는 중이라 끝난 뒤에 합칠 수 있습니다", 409)
    assert _check(h, "free").eligible

    analyzed: list[str] = []
    analyze = merge_mod.analyze_group
    monkeypatch.setattr(merge_mod, "analyze_group", lambda *args, **kw: analyzed.append(args[5]) or analyze(*args, **kw))
    merger._maybe_auto_enqueue(now=_auto_now())
    merger._maybe_auto_enqueue(now=_auto_now())
    assert [(m["live_id"], m["auto"]) for m in h.store.list_merges()] == [("free", True)]
    assert "held" not in analyzed  # 미루는 동안에는 파일을 읽어 보지도 않는다
    monkeypatch.undo()

    # 풀리면 다음 자동 검사에서 다시 본다(거절로 기억하지 않는다)
    if past_sid is None:
        assert h.store.finish_past_job(job_id, "gave_up", "past_gone") is None
    else:
        h.store.update_session(past_sid, finalize_status="skipped")
    assert _check(h, "held", session_ids=held_ids).eligible
    merger._maybe_auto_enqueue(now=_auto_now())
    merges = {m["live_id"]: m for m in h.store.list_merges()}
    assert sorted(merges) == ["free", "held"] and merges["held"]["auto"] is True
    assert sorted(merges["held"]["session_ids"]) == sorted(held_ids)


def test_a_job_that_appears_during_the_check_is_retried_not_remembered(h, halves, monkeypatch):
    """검사하는 사이에 일이 생긴 자동 합치기는 거절로 기억하지 않고 다음에 다시 본다."""
    h.store.set_settings({"merge_auto": True})
    _pair(h, halves, "held", front_source="live")
    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
    calls: list[int] = []
    monkeypatch.setattr(h.store, "past_hold", lambda *args: calls.append(1) or len(calls) > 2)  # 대기열에 넣기 직전까지는 없었다
    merger._maybe_auto_enqueue(now=_auto_now())
    assert len(calls) == 3 and h.store.list_merges() == [] and merger._auto_rejected == set()
    calls.clear()
    monkeypatch.setattr(h.store, "past_hold", lambda *args: calls.append(1) or len(calls) > 1)
    with pytest.raises(merge_mod.MergeError) as err:
        merger.enqueue("chzzk", CHANNEL, "held")
    assert (err.value.message, err.value.status) == (merge_mod.PAST_HOLD_REASON, 409)
    monkeypatch.undo()
    merger._maybe_auto_enqueue(now=_auto_now())
    assert [m["live_id"] for m in h.store.list_merges()] == ["held"]


def test_a_queued_merge_waits_for_the_past_job_and_others_go_on(h, halves):
    """대기열에 든 뒤 일이 생기면 실패하지 않고 기다린다. 그동안 다른 방송은 합쳐진다."""
    h.store.set_settings({"merge_pause_mode": "none", "finalize_low_priority": False})
    _, _, held_front, held_back = _pair(h, halves, "held", front_source="live")
    _, _, free_front, free_back = _pair(h, halves, "free", front_source="live")
    notes = _Notes()
    merger = merge_mod.Merger(h.cfg, h.store, notes, disk_free=h.disk_free, poll_interval=0.05)
    held = merger.enqueue("chzzk", CHANNEL, "held")["id"]  # 대기열의 맨 앞
    free = merger.enqueue("chzzk", CHANNEL, "free")["id"]
    job_id = _hold_job(h, "held")

    # 실행 직전: 고른 뒤에 일이 생겨도 실패가 아니라 기다림이다
    asyncio.run(merger._run_one(h.store.get_merge(held)))
    row = h.store.get_merge(held)
    assert (row["status"], row["detail"], row["ended_at"]) == ("waiting", merge_mod.PAST_HOLD_WAIT, None)
    h.store.update_merge(held, status="queued", detail="")

    _run_merges(h, merger, [free])
    assert h.store.get_merge(free)["status"] == "done" and not free_back.exists()
    row = h.store.get_merge(held)
    assert (row["status"], row["detail"]) == ("waiting", "이 방송의 지난 부분을 받는 중이라 기다립니다")
    assert held_front.is_file() and held_back.is_file() and notes.kinds == ["merge_done"]
    assert any(str(held_back) == p for p in merger.locked_paths())  # 기다리는 동안에도 조각은 잠겨 있다

    h.store.finish_past_job(job_id, "stopped", "user_stop")
    _run_merges(h, merger, [held])
    assert h.store.get_merge(held)["status"] == "done" and not held_back.exists() and notes.kinds == ["merge_done"] * 2


def test_auto_delete_keeps_fragments_of_a_held_broadcast(h, halves):
    h.store.set_settings({"merge_fragment_auto_delete": True, "merge_fragment_delete_days": 30})
    now = datetime.now(timezone.utc)
    mids = {}
    for live_id in ("held", "free"):
        frag_dir = h.root / "ch1" / "fragment" / live_id
        frag_dir.mkdir(parents=True)
        shutil.copyfile(halves.back, frag_dir / "조각.mp4")
        out = h.root / "ch1" / f"{live_id} 합본.mp4"
        shutil.copyfile(halves.front, out)
        mids[live_id] = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id=live_id, session_ids=[1, 2], output_path=str(out),
            fragment_dir=str(frag_dir), status="done", verify_result={"passed": True},
            ended_at=(now - timedelta(days=31)).isoformat(timespec="milliseconds"),
        )
    job_id = _hold_job(h, "held")
    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
    assert merger.run_auto_delete_fragments(now=now) == 1
    assert (h.root / "ch1" / "fragment" / "held" / "조각.mp4").is_file() and not (h.root / "ch1" / "fragment" / "free").exists()
    assert h.store.get_merge(mids["held"])["fragments_deleted_at"] is None
    h.store.finish_past_job(job_id, "done", "past_done")
    assert merger.run_auto_delete_fragments(now=now) == 1 and not (h.root / "ch1" / "fragment" / "held").exists()


@pytest.mark.parametrize("agreed", [True, False, None])
def test_gap_consent_survives_waiting_and_restart(h, halves, agreed):
    """빈틈 포함 동의는 기다리는 동안에도, 서버가 다시 떠도 남는다. None은 열이 없던 때의 줄이다."""
    h.store.set_settings({"merge_pause_mode": "global", "finalize_low_priority": False})
    _pair(h, halves, "gap", front_source="live", skew=-5)
    other = h.store.create_session(platform="chzzk", channel_id=CHANNEL, live_id="other", source="live")
    merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
    mid = merger.enqueue("chzzk", CHANNEL, "gap", allow_gaps=True)["id"]
    if agreed is not True:
        h.store.update_merge(mid, allow_gaps=None if agreed is None else 0)
    if agreed is not None:
        assert merger._pick_next_ready() is None and h.store.get_merge(mid)["detail"] == "녹화·마무리 중이라 기다립니다"
        h.store.update_merge(mid, status="running")
        merger.recover()
    h.store.update_session(other, ended_at=st.now_iso(), end_reason=st.END_BROADCAST, finalize_status="skipped")
    _run_merges(h, merger, [mid])
    row = h.store.get_merge(mid)
    if agreed is False:  # 동의하지 않은 빈틈은 여전히 거절한다
        assert row["status"] == "failed" and "확인이 필요합니다" in row["detail"]
    else:
        assert (row["status"], row["detail"]) == ("done", "합치기 완료 (빈틈 5.0초 포함)")
