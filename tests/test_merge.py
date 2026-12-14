"""나뉜 녹화 합치기 단위 시험."""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import signal
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import CHANNEL, Harness, fast_timings
from live_recorder import notify, web
from live_recorder.core import extensions, secretstore
from live_recorder.core import store as st
from live_recorder.ext.reencode.client import Client as ReencodeClient
from live_recorder.recording import merge as merge_mod
from test_api_keys import issue, kcall
from test_web import PASSWORD, USER, Web


def _make_clip(
    ffmpeg: str,
    dst: Path,
    *,
    duration: float = 2.0,
    width: int = 160,
    height: int = 90,
    fps: int = 30,
    sample_rate: int = 44100,
    video_offset: float = 0.0,
) -> Path:
    """ffmpeg lavfi로 합성 H.264+AAC MP4를 만든다. video_offset으로 영상 시작 지연을 준다."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate={fps}:duration={duration}",
    ]
    if video_offset > 0:
        cmd += ["-itsoffset", str(video_offset)]
    cmd += [
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-movflags", "+faststart", "-f", "mp4", str(dst),
    ]
    subprocess.run(cmd, check=True)
    return dst


def _add_done_session(
    store: st.Store,
    channel_id: str,
    live_id: str,
    file_path: Path,
    *,
    first_media: datetime,
    last_media: datetime,
    ended_at: datetime | None = None,
    finalize_status: str = "done",
    end_reason: str = st.END_SHUTDOWN,
    end_detail: str = "서버 종료",
    title: str = "합치기 시험 방송",
    platform: str = "chzzk",
    note: str | None = None,
    clean_exit: int = 1,
) -> int:
    end_dt = ended_at if ended_at is not None else last_media
    fields: dict = {
        "platform": platform,
        "channel_id": channel_id,
        "live_id": live_id,
        "title": title,
        "source": "timemachine",
        "started_at": first_media.isoformat(timespec="milliseconds"),
        "ended_at": end_dt.isoformat(timespec="milliseconds") if finalize_status != "open" else None,
        "end_reason": end_reason if finalize_status != "open" else None,
        "end_detail": end_detail if finalize_status != "open" else None,
        "exit_code": 0 if finalize_status != "open" else None,
        "final_path": str(file_path),
        "output_path": str(file_path) if finalize_status == "done" else None,
        "bytes": file_path.stat().st_size if file_path.exists() else 0,
        "media_seconds": (last_media - first_media).total_seconds(),
        "first_media_time": first_media.isoformat(timespec="milliseconds"),
        "last_media_time": last_media.isoformat(timespec="milliseconds"),
        "clean_exit": clean_exit if finalize_status != "open" else 0,
        "finalize_status": None if finalize_status == "open" else finalize_status,
        "note": note,
    }
    return store.create_session(**fields)


# ---- 1. 조건 판정, duration 줄, 이스케이프, 한글 이름 ----
def test_eligibility_and_concat_list_with_korean_and_quotes(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "한글'채널"
        h.store.add_channel(CHANNEL, "한글채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "첫 번째 '조각' 한글.mp4", duration=2.0, video_offset=0.18)
        f2 = _make_clip(tools[0], ch_dir / "두 번째 '조각' 한글.mp4", duration=2.0, video_offset=0.18)

        _add_done_session(h.store, CHANNEL, "live1", f1, first_media=t0, last_media=t0 + timedelta(seconds=2))
        _add_done_session(h.store, CHANNEL, "live1", f2, first_media=t0 + timedelta(seconds=2), last_media=t0 + timedelta(seconds=4))

        elig = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "live1")
        assert elig.eligible and elig.auto_eligible and elig.warning == ""
        lst = merge_mod.build_concat_list(elig.fragments)
        lines = lst.strip().splitlines()
        assert len(lines) == 3
        assert "\\''" in lines[0] and "한글" in lines[0]
        assert lines[1].startswith("duration ")
        assert "\\''" in lines[2]

        # duration 줄이 있을 때와 없을 때 비교: video_offset=0.18이 있어도 duration 줄을 넣으면 길이가 정확히 맞는다
        out_with_dur = ch_dir / "merged_ok.mp4"
        subprocess.run(
            [tools[0], "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "concat", "-safe", "0", "-i", str(_write_text(ch_dir / "ok.txt", lst)),
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
             "-movflags", "+faststart", "-f", "mp4", str(out_with_dur)],
            check=True,
        )
        vr = merge_mod.verify_merged_file(tools[1], out_with_dur, elig.fragments)
        assert vr["passed"] is True, vr

        # duration 줄을 뺀 목록은 영상 시작 지연(0.18초) 때문에 1프레임 오차를 넘어 길이 검증에 걸린다
        no_dur_list = "\n".join(line for line in lines if not line.startswith("duration ")) + "\n"
        out_no_dur = ch_dir / "merged_gap.mp4"
        subprocess.run(
            [tools[0], "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "concat", "-safe", "0", "-i", str(_write_text(ch_dir / "nodur.txt", no_dur_list)),
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
             "-movflags", "+faststart", "-f", "mp4", str(out_no_dur)],
            check=True,
        )
        vr_bad = merge_mod.verify_merged_file(tools[1], out_no_dur, elig.fragments)
        assert vr_bad["passed"] is False and "길이 불일치" in vr_bad["reason"]
    finally:
        h.store.close()


def _write_text(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_eligibility_rejects_bad_cases_and_allows_manual_gap(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "채널1", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        a = _make_clip(tools[0], ch_dir / "a.mp4", duration=1.5)
        b = _make_clip(tools[0], ch_dir / "b.mp4", duration=1.5)
        c_diff = _make_clip(tools[0], ch_dir / "c_diff.mp4", duration=1.5, width=320, height=180)

        # 조각 1개
        _add_done_session(h.store, CHANNEL, "one", a, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        e1 = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "one")
        assert not e1.eligible and "2개 미만" in e1.reason

        # 빈틈 5초: 빈틈 허용(allow_gaps=True) 없이는 구간이 나뉘어 거부, allow_gaps=True면 수동 허용+경고
        _add_done_session(h.store, CHANNEL, "gap5", a, first_media=t0, last_media=t0 + timedelta(seconds=2))
        _add_done_session(h.store, CHANNEL, "gap5", b, first_media=t0 + timedelta(seconds=7), last_media=t0 + timedelta(seconds=9))
        e_auto = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "gap5", auto=True)
        e_nogap = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "gap5", auto=False)
        e_man = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "gap5", allow_gaps=True, auto=False)
        assert not e_auto.eligible and "빈틈" in e_auto.reason
        assert not e_nogap.eligible and len(e_nogap.runs) == 2 and e_nogap.runs[0]["break_after"]["bridgeable"] is True
        assert e_man.eligible and not e_man.auto_eligible and "빈틈 5.0초" in e_man.warning

        # 겹침 2초: 같은 구간으로 합칠 수 있고(inpoint), 10초 이하는 자동도 허용
        _add_done_session(h.store, CHANNEL, "ovl", a, first_media=t0, last_media=t0 + timedelta(seconds=5))
        _add_done_session(h.store, CHANNEL, "ovl", b, first_media=t0 + timedelta(seconds=3), last_media=t0 + timedelta(seconds=8))
        e_ovl = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "ovl")
        assert e_ovl.eligible and e_ovl.auto_eligible

        # 겹침 12초: 10초 초과 겹침은 자동 거부, 수동 허용
        _add_done_session(h.store, CHANNEL, "ovl12", a, first_media=t0, last_media=t0 + timedelta(seconds=15))
        _add_done_session(h.store, CHANNEL, "ovl12", b, first_media=t0 + timedelta(seconds=3), last_media=t0 + timedelta(seconds=20))
        e_ovl12_auto = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "ovl12", auto=True)
        e_ovl12_man = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "ovl12", auto=False)
        assert not e_ovl12_auto.eligible and "10초" in e_ovl12_auto.reason
        assert e_ovl12_man.eligible and not e_ovl12_man.auto_eligible

        # 다음 조각이 앞 조각 안에 완전히 들어 있음: 끊는 곳
        _add_done_session(h.store, CHANNEL, "contained", a, first_media=t0, last_media=t0 + timedelta(seconds=10))
        _add_done_session(h.store, CHANNEL, "contained", b, first_media=t0 + timedelta(seconds=2), last_media=t0 + timedelta(seconds=8))
        e_cnt = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "contained")
        assert not e_cnt.eligible and "완전히 들어" in e_cnt.reason

        # 형식 다름(해상도)
        _add_done_session(h.store, CHANNEL, "fmt", a, first_media=t0, last_media=t0 + timedelta(seconds=2))
        _add_done_session(h.store, CHANNEL, "fmt", c_diff, first_media=t0 + timedelta(seconds=2), last_media=t0 + timedelta(seconds=4))
        e_fmt = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "fmt")
        assert not e_fmt.eligible and "해상도" in e_fmt.reason

        # 코덱 전환(codec_changed)
        _add_done_session(h.store, CHANNEL, "cc", a, first_media=t0, last_media=t0 + timedelta(seconds=2),
                          end_reason=st.END_BROADCAST, end_detail="codec_changed")
        _add_done_session(h.store, CHANNEL, "cc", b, first_media=t0 + timedelta(seconds=2), last_media=t0 + timedelta(seconds=4))
        e_cc = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "cc")
        assert not e_cc.eligible and "코덱 전환" in e_cc.reason

        # 미완료 세션
        _add_done_session(h.store, CHANNEL, "pend", a, first_media=t0, last_media=t0 + timedelta(seconds=2))
        _add_done_session(h.store, CHANNEL, "pend", b, first_media=t0 + timedelta(seconds=2), last_media=t0 + timedelta(seconds=4),
                          finalize_status="pending")
        e_pend = merge_mod.check_group(h.store, h.cfg, tools[1], h.disk_free, "chzzk", CHANNEL, "pend")
        assert not e_pend.eligible and "마무리" in e_pend.reason
    finally:
        h.store.close()


# ---- 2. 전체 합치기 실행, 잠금 목록, 세션 행 불변, 알림, finalize_ended 미발생 ----
def test_merge_execution_locks_sessions_preserved_and_notifications(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    ch_dir = h.root / "chzzk" / "ch1"
    h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
    h.enable_telegram("123456:TEST-TOKEN-merge", rewind_seconds=0)
    t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    f1 = _make_clip(tools[0], ch_dir / "part1.mp4", duration=1.5)
    f2 = _make_clip(tools[0], ch_dir / "part2.mp4", duration=1.5)
    f1_size, f2_size = f1.stat().st_size, f2.stat().st_size
    s1 = _add_done_session(h.store, CHANNEL, "live_exec", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
    s2 = _add_done_session(h.store, CHANNEL, "live_exec", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

    seen_events: list[str] = []

    async def scenario():
        async with h:
            h.engine.events.subscribe("finalize_ended", lambda ev: seen_events.append(ev.name), owner="test")
            row = await asyncio.to_thread(h.engine.merger.enqueue, "chzzk", CHANNEL, "live_exec")
            mid = row["id"]
            locked = set(h.engine.locked_paths())
            tmp_mp4, tmp_txt = merge_mod.merge_temp_paths(f1)
            frag_dir = merge_mod.fragment_bundle_dir(f1)
            assert {str(f1), str(f2), str(tmp_mp4), str(tmp_txt), str(frag_dir)} <= locked

            await h.until(lambda: (h.engine.store.get_merge(mid) or {}).get("status") == "done", timeout=20, what="합치기 완료")
            m = h.engine.store.get_merge(mid)
            assert m["verify_result"]["passed"] is True
            assert f1.exists() and f1.stat().st_size > 0  # 첫 조각 이름으로 합본이 들어갔다
            assert not f2.exists()
            assert (frag_dir / "part1.mp4").stat().st_size == f1_size
            assert (frag_dir / "part2.mp4").stat().st_size == f2_size
            assert not tmp_mp4.exists() and not tmp_txt.exists()
            # 세션 행의 final_path·output_path는 고치지 않는다
            assert h.engine.store.get_session(s1)["output_path"] == str(f1)
            assert h.engine.store.get_session(s2)["output_path"] == str(f2)
            await h.until(lambda: any("합치기 완료" in tg["text"] for tg in server.tg_messages), timeout=10, what="완료 알림")

    asyncio.run(scenario())
    assert seen_events == []  # 합본은 finalize_ended 사건을 내지 않는다


# ---- 3. 실패 시 되돌리기(ffmpeg 실패, 검증 실패, 이동/이름 바꾸기 실패, 이름 충돌) ----
def test_failure_and_rollback_scenarios(tmp_path, server, tools, monkeypatch):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "p1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "p2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "fail_ff", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        _add_done_session(h.store, CHANNEL, "fail_ff", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        # 3a. ffmpeg 실패
        bad_cfg = type(h.cfg)(**{**h.cfg.__dict__, "ffmpeg": "/nonexistent-ffmpeg"})
        m1 = merge_mod.Merger(bad_cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
        row1 = m1.enqueue("chzzk", CHANNEL, "fail_ff")
        asyncio.run(m1._run_one(row1))
        got1 = h.store.get_merge(row1["id"])
        assert got1["status"] == "failed" and f1.exists() and f2.exists()

        # 3b. 검증 실패 (nb_frames/길이 검사 실패 강제)
        m2 = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
        monkeypatch.setattr(merge_mod, "verify_merged_file", lambda *a, **kw: {"passed": False, "reason": "nb_frames 불일치"})
        row2 = m2.enqueue("chzzk", CHANNEL, "fail_ff")
        asyncio.run(m2._run_one(row2))
        got2 = h.store.get_merge(row2["id"])
        assert got2["status"] == "failed" and "nb_frames" in got2["detail"]
        tmp_mp4, tmp_txt = merge_mod.merge_temp_paths(f1)
        assert not tmp_mp4.exists() and not tmp_txt.exists() and f1.exists() and f2.exists()
        monkeypatch.undo()

        # 3c. 최종 이름 바꾸기 단계 실패 -> fragment에서 원래 자리로 되돌리기(rolled_back)
        orig_link = merge_mod._link_exclusive

        def fail_on_final_rename(src: Path, dst: Path):
            if src == tmp_mp4 and dst == f1:
                raise OSError(13, "simulated rename failure")
            orig_link(src, dst)

        monkeypatch.setattr(merge_mod, "_link_exclusive", fail_on_final_rename)
        m3 = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
        row3 = m3.enqueue("chzzk", CHANNEL, "fail_ff")
        asyncio.run(m3._run_one(row3))
        got3 = h.store.get_merge(row3["id"])
        assert got3["status"] == "rolled_back"
        assert f1.exists() and f2.exists() and not tmp_mp4.exists()
        monkeypatch.undo()

        # 3d. 되돌리기 중 이름 충돌 -> 덮어쓰지 않고 failed
        frag_dir = ch_dir / "fragment" / "p1"
        frag_dir.mkdir(parents=True, exist_ok=True)
        moved_f2 = frag_dir / "p2.mp4"
        os.link(f2, moved_f2)
        f2.unlink()
        f2.write_bytes(b"different-file-conflict")
        moved_map = [{"session_id": 1, "src": str(f2), "dst": str(moved_f2), "size": moved_f2.stat().st_size, "moved": True}]
        ok, err = merge_mod.rollback_fragments(moved_map, frag_dir)
        assert not ok and "다른 파일" in err
        assert f2.read_bytes() == b"different-file-conflict" and moved_f2.exists()
    finally:
        h.store.close()


# ---- 4. 재시작 뒤 복구 (각 단계에서 멈춘 경우) ----
def test_startup_recovery_before_and_after_rename(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "r1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "r2.mp4", duration=1.5)
        s1 = _add_done_session(h.store, CHANNEL, "rec1", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s2 = _add_done_session(h.store, CHANNEL, "rec1", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
        # 4a. moving 단계(최종 이름 바꾸기 전)에서 멈춤 -> 임시 파일 삭제 + 옮긴 조각 복구 + 다시 큐(queued)
        frag_dir = merge_mod.fragment_bundle_dir(f1)
        frag_dir.mkdir(parents=True, exist_ok=True)
        dst1 = frag_dir / f1.name
        s1_size = f1.stat().st_size
        os.link(f1, dst1)
        f1.unlink()
        tmp_mp4, tmp_txt = merge_mod.merge_temp_paths(f1)
        tmp_mp4.write_bytes(b"partial")
        tmp_txt.write_text("file 'x'", encoding="utf-8")
        mid = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="rec1", session_ids=[s1, s2],
            output_path=str(f1), fragment_dir=str(frag_dir), status="moving",
            moved_map=[
                {"session_id": s1, "src": str(f1), "dst": str(dst1), "size": s1_size, "moved": True},
                {"session_id": s2, "src": str(f2), "dst": str(frag_dir / f2.name), "size": f2.stat().st_size, "moved": False},
            ],
            output_renamed=0,
        )
        merger.recover()
        got = h.store.get_merge(mid)
        assert got["status"] == "queued"
        assert f1.exists() and f1.stat().st_size == s1_size and not dst1.exists()
        assert not tmp_mp4.exists() and not tmp_txt.exists()

        # 4b. 최종 이름 바꾸기 뒤에 멈춤 -> done으로 복구
        frag_dir.mkdir(parents=True, exist_ok=True)
        dst2 = frag_dir / f2.name
        h.store.update_merge(
            mid,
            status="moving",
            output_renamed=1,
            verify_result={"passed": True, "duration": 3.0},
            moved_map=[
                {"session_id": s1, "src": str(f1), "dst": str(dst1), "size": s1_size, "moved": True},
                {"session_id": s2, "src": str(f2), "dst": str(dst2), "size": f2.stat().st_size, "moved": True},
            ],
        )
        os.link(f1, dst1)
        os.link(f2, dst2)
        f2.unlink()
        # f1 자리에는 합본이 있다고 가정 (이미 f1 경로에 파일 있음)
        merger.recover()
        got2 = h.store.get_merge(mid)
        assert got2["status"] == "done" and got2["media_seconds"] == 3.0

        # 4c. 5단계 link 후 unlink 전에 멈춤(tmp와 out이 같은 inode, output_renamed=0) -> tmp 정리 후 done 복구
        f3 = _make_clip(tools[0], ch_dir / "r3.mp4", duration=1.5)
        f4 = _make_clip(tools[0], ch_dir / "r4.mp4", duration=1.5)
        s3 = _add_done_session(h.store, CHANNEL, "rec5", f3, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s4 = _add_done_session(h.store, CHANNEL, "rec5", f4, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))
        frag5 = merge_mod.fragment_bundle_dir(f3)
        frag5.mkdir(parents=True, exist_ok=True)
        d3, d4 = frag5 / f3.name, frag5 / f4.name
        s3_size, s4_size = f3.stat().st_size, f4.stat().st_size
        os.link(f3, d3)
        f3.unlink()
        os.link(f4, d4)
        f4.unlink()
        tmp5, list5 = merge_mod.merge_temp_paths(f3)
        _make_clip(tools[0], tmp5, duration=3.0)
        os.link(tmp5, f3)  # link는 됐으나 unlink 전 크래시
        list5.write_text("file 'x'", encoding="utf-8")
        mid5 = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="rec5", session_ids=[s3, s4],
            output_path=str(f3), fragment_dir=str(frag5), status="moving",
            verify_result={"passed": True, "duration": 3.0},
            moved_map=[
                {"session_id": s3, "src": str(f3), "dst": str(d3), "size": s3_size, "moved": True},
                {"session_id": s4, "src": str(f4), "dst": str(d4), "size": s4_size, "moved": True},
            ],
            output_renamed=0,
        )
        merger.recover()
        got5 = h.store.get_merge(mid5)
        assert got5["status"] == "done" and got5["output_renamed"] is True
        assert f3.exists() and not tmp5.exists() and not list5.exists() and d3.exists() and d4.exists()

        # 4d. 4단계 조각 이동 중 link 후 unlink 전에 멈춤 -> 중복 dst 정리 및 앞선 조각 복원 뒤 queued
        f5 = _make_clip(tools[0], ch_dir / "r5.mp4", duration=1.5)
        f6 = _make_clip(tools[0], ch_dir / "r6.mp4", duration=1.5)
        s5 = _add_done_session(h.store, CHANNEL, "rec4", f5, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s6 = _add_done_session(h.store, CHANNEL, "rec4", f6, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))
        frag4 = merge_mod.fragment_bundle_dir(f5)
        frag4.mkdir(parents=True, exist_ok=True)
        d5, d6 = frag4 / f5.name, frag4 / f6.name
        s5_size, s6_size = f5.stat().st_size, f6.stat().st_size
        os.link(f5, d5)
        f5.unlink()
        os.link(f6, d6)  # f6는 link만 되고 unlink 전 크래시 (f6와 d6 같은 inode)
        tmp4, _ = merge_mod.merge_temp_paths(f5)
        tmp4.write_bytes(b"merged-tmp")
        mid4 = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="rec4", session_ids=[s5, s6],
            output_path=str(f5), fragment_dir=str(frag4), status="moving",
            verify_result={"passed": True, "duration": 3.0},
            moved_map=[
                {"session_id": s5, "src": str(f5), "dst": str(d5), "size": s5_size, "moved": True},
                {"session_id": s6, "src": str(f6), "dst": str(d6), "size": s6_size, "moved": False},
            ],
            output_renamed=0,
        )
        merger.recover()
        got4 = h.store.get_merge(mid4)
        assert got4["status"] == "queued"
        assert f5.exists() and f5.stat().st_size == s5_size and not d5.exists()
        assert f6.exists() and f6.stat().st_size == s6_size and not d6.exists()
        assert not tmp4.exists()
    finally:
        h.store.close()


# ---- 5. 일시정지·재개 (SIGSTOP / SIGCONT), 시간 한도에서 멈춘 시간 제외 ----
def test_pause_and_resume_with_sigstop_sigcont(tmp_path, server, tools, monkeypatch):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "s1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "s2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "pause_live", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        _add_done_session(h.store, CHANNEL, "pause_live", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        # 실행 중 녹화 세션이 열리면 SIGSTOP, 닫히면 SIGCONT를 보내는지 확인
        sigs: list[int] = []
        orig_killpg = os.killpg

        def spy_killpg(pgid: int, sig: int) -> None:
            sigs.append(sig)
            orig_killpg(pgid, sig)

        monkeypatch.setattr(os, "killpg", spy_killpg)

        script = tmp_path / "slow_ffmpeg.py"
        script.write_text(
            "import sys, time\n"
            "out = sys.argv[-1]\n"
            "print('out_time_us=1000000', flush=True)\n"
            "time.sleep(0.8)\n"
            "open(out, 'wb').write(b'ok')\n",
            encoding="utf-8",
        )
        cfg = type(h.cfg)(**{**h.cfg.__dict__, "ffmpeg": "python3"})
        # lowprio 대신 python3 직접 스크립트를 실행하도록 finalize_low_priority 끄고 cmd 앞 인자 맞춤
        h.store.set_settings({"finalize_low_priority": False})

        merger = merge_mod.Merger(cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
        mid = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="pause_live", session_ids=[1, 2],
            output_path=str(f1), fragment_dir=str(merge_mod.fragment_bundle_dir(f1)), status="running",
        )
        out_dummy = tmp_path / "dummy.mp4"

        async def scenario():
            task = asyncio.create_task(
                merger._run_ffmpeg_with_hold(mid, ["python3", str(script), str(out_dummy)], 3.0, timeout_limit=0.95, base_detail="")
            )
            await asyncio.sleep(0.12)
            # 녹화 세션 시작 -> SIGSTOP
            rec_sid = h.store.create_session(channel_id=CHANNEL, live_id="other_live", started_at=st.now_iso())
            await asyncio.sleep(0.45)  # 멈춰 있는 동안은 timeout_limit(0.95s)에서 빠진다
            assert (h.store.get_merge(mid) or {}).get("status") == "paused"
            # 녹화 종료 -> SIGCONT
            h.store.update_session(rec_sid, ended_at=st.now_iso(), finalize_status="done")
            rc, err = await task
            assert rc == 0, err
            assert out_dummy.exists()

        asyncio.run(scenario())
        assert signal.SIGSTOP in sigs and signal.SIGCONT in sigs
    finally:
        h.store.close()


# ---- 6. 후처리 확장 연계: lock_targets 대기 & sources() fragment 제외 ----
def test_reencode_lock_waits_and_sources_skips_fragment(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "v1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "v2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "reenc_live", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        _add_done_session(h.store, CHANNEL, "reenc_live", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        # 후처리 클라이언트가 f1을 잠금 대상으로 내놓으면 합치기는 waiting 상태로 기다린다
        locked_targets = [f1]
        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, ext_lock_targets=lambda: list(locked_targets))
        row = merger.enqueue("chzzk", CHANNEL, "reenc_live")
        assert merger._pick_next_ready() is None
        got = h.store.get_merge(row["id"])
        assert got["status"] == "waiting" and "후처리" in got["detail"]

        # 잠금이 풀리면 실행 후보로 나온다
        locked_targets.clear()
        assert merger._pick_next_ready()["id"] == row["id"]

        # fragment/ 아래로 옮긴 뒤 ReencodeClient.sources()가 fragment/ 파일을 빼는지 확인
        frag_dir = ch_dir / "fragment" / "v1"
        frag_dir.mkdir(parents=True, exist_ok=True)
        frag_copy = _make_clip(tools[0], frag_dir / "v2.mp4", duration=1.0)
        assert frag_copy.exists()
        rc_dir = h.cfg.data_dir / "ext" / "reencode"
        rc_dir.mkdir(parents=True, exist_ok=True)
        (ch_dir.parent.parent / ".reencode-staging").mkdir(parents=True, exist_ok=True)
        client = ReencodeClient(h.cfg, rc_dir, merge_mod.log)
        client.channel_dirs = lambda: [ch_dir]
        srcs = {s["path"] for s in client.sources()}
        assert "chzzk/ch1/v1.mp4" in srcs
        assert not any("fragment" in p for p in srcs)
    finally:
        h.store.close()


# ---- 7. 자동 합치기, 조각 자동 삭제 일수, 디스크 부족 알림 ----
def test_auto_merge_auto_delete_and_disk_low_message(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        now = datetime.now(timezone.utc)
        old_end = now - timedelta(minutes=20)
        f1 = _make_clip(tools[0], ch_dir / "a1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "a2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "auto_live", f1, first_media=old_end - timedelta(seconds=3),
                          last_media=old_end - timedelta(seconds=1.5), ended_at=old_end - timedelta(seconds=1.5))
        _add_done_session(h.store, CHANNEL, "auto_live", f2, first_media=old_end - timedelta(seconds=1.5),
                          last_media=old_end, ended_at=old_end)

        # 기본값은 꺼짐 -> 자동 큐잉 안 됨
        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, settle_seconds=600.0)
        merger._maybe_auto_enqueue()
        assert h.store.list_merges() == []

        # 켜면 10분 지난 묶음만 큐잉됨
        h.store.set_settings({"merge_auto": True, "merge_fragment_auto_delete": True, "merge_fragment_delete_days": 30})
        merger._maybe_auto_enqueue()
        merges = h.store.list_merges()
        assert len(merges) == 1 and merges[0]["auto"] is True

        # 자동 삭제: 29일 된 것은 유지, 31일 된 것은 삭제
        frag_dir = ch_dir / "fragment" / "bundle30"
        frag_dir.mkdir(parents=True, exist_ok=True)
        _make_clip(tools[0], frag_dir / "frag.mp4", duration=1.0)
        out_ok = _make_clip(tools[0], ch_dir / "bundle30.mp4", duration=1.0)
        mid = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="del_live", session_ids=[1, 2],
            output_path=str(out_ok), fragment_dir=str(frag_dir), status="done",
            verify_result=json.dumps({"passed": True}),
            ended_at=(now - timedelta(days=29)).isoformat(timespec="milliseconds"),
        )
        assert merger.reclaimable_bytes() > 0
        assert merger.run_auto_delete_fragments(now=now) == 0
        assert frag_dir.exists()
        # 0일은 무제한 보관: 아무리 오래돼도 지우지 않는다
        h.store.set_settings({"merge_fragment_delete_days": 0})
        assert merger.run_auto_delete_fragments(now=now + timedelta(days=4000)) == 0
        assert frag_dir.exists()
        h.store.set_settings({"merge_fragment_delete_days": 30})
        assert merger.run_auto_delete_fragments(now=now + timedelta(days=2)) == 1
        assert not frag_dir.exists()
        assert h.store.get_merge(mid)["fragments_deleted_at"] is not None
    finally:
        h.store.close()


def test_auto_merge_skips_old_groups_caches_rejections_and_throttles(tmp_path, server, tools, monkeypatch):
    h = Harness(tmp_path, server, tools)
    try:
        ch_dir = h.root / "chzzk" / "ch1"
        h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        h.store.set_settings({"merge_auto": True})
        now = datetime.now(timezone.utc)

        # 24시간 지난 오래된 묶음은 자동 합치기 대상에서 제외된다
        old_end = now - timedelta(hours=25)
        o1 = _make_clip(tools[0], ch_dir / "old1.mp4", duration=1.5)
        o2 = _make_clip(tools[0], ch_dir / "old2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "old_25h", o1, first_media=old_end - timedelta(seconds=3),
                          last_media=old_end - timedelta(seconds=1.5), ended_at=old_end - timedelta(seconds=1.5))
        _add_done_session(h.store, CHANNEL, "old_25h", o2, first_media=old_end - timedelta(seconds=1.5),
                          last_media=old_end, ended_at=old_end)

        # 최근 24시간 안이지만 빈틈 5초로 자동 거절되는 묶음
        recent_end = now - timedelta(minutes=20)
        g1 = _make_clip(tools[0], ch_dir / "gap1.mp4", duration=1.5)
        g2 = _make_clip(tools[0], ch_dir / "gap2.mp4", duration=1.5)
        _add_done_session(h.store, CHANNEL, "gap_recent", g1, first_media=recent_end - timedelta(seconds=8),
                          last_media=recent_end - timedelta(seconds=6.5), ended_at=recent_end - timedelta(seconds=6.5))
        _add_done_session(h.store, CHANNEL, "gap_recent", g2, first_media=recent_end - timedelta(seconds=1.5),
                          last_media=recent_end, ended_at=recent_end)

        probe_calls: list[str] = []
        orig_probe = merge_mod.run_ffprobe_sync

        def spy_probe(ffprobe: str, path: Path, timeout: float = merge_mod.PROBE_TIMEOUT):
            probe_calls.append(path.name)
            return orig_probe(ffprobe, path, timeout=timeout)

        monkeypatch.setattr(merge_mod, "run_ffprobe_sync", spy_probe)
        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, settle_seconds=600.0, auto_check_interval=60.0)

        # 1차 검사: 오래된 묶음은 아예 probe도 안 하고, gap_recent만 한 번 probe 뒤 거부 캐시에 들어간다
        merger._maybe_auto_merge()
        assert h.store.list_merges() == []
        assert probe_calls == ["gap1.mp4", "gap2.mp4"]

        # 60초 주기 안에서는 _maybe_auto_merge() 자체가 검사를 건너뛴다
        merger._maybe_auto_merge()
        assert probe_calls == ["gap1.mp4", "gap2.mp4"]

        # 직접 _maybe_auto_enqueue()를 다시 불러도 거부 캐시 덕분에 다시 probe하지 않는다
        merger._maybe_auto_enqueue(now=now)
        assert probe_calls == ["gap1.mp4", "gap2.mp4"]
    finally:
        h.store.close()


def test_disk_low_notification_includes_reclaimable_gb(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools, timings=fast_timings(), disk_free=lambda p: 10 * 1024**2)
    h.add_channel()
    h.enable_telegram("123456:TEST-TOKEN-disk", rewind_seconds=0)
    ch_dir = h.root / "ch1"
    frag_dir = ch_dir / "fragment" / "old_bundle"
    frag_dir.mkdir(parents=True, exist_ok=True)
    _make_clip(tools[0], frag_dir / "frag.mp4", duration=1.0)
    h.store.set_settings({"min_free_bytes": 100 * 1024**2})
    h.store.create_merge(
        platform="chzzk", channel_id=CHANNEL, live_id="old_live", session_ids=[1, 2],
        output_path=str(ch_dir / "old_bundle.mp4"), fragment_dir=str(frag_dir), status="done",
        verify_result=json.dumps({"passed": True}), ended_at=st.now_iso(),
    )
    server.go_live(title="디스크 부족 방송")

    async def scenario():
        async with h:
            await h.until(lambda: any("정리할 수 있는 조각" in tg["text"] for tg in server.tg_messages), timeout=15, what="디스크 부족 조각 안내")

    asyncio.run(scenario())


# ---- 8. 삭제 경로 검사 (.., 심볼릭 링크, fragment 밖) ----
def test_delete_fragment_bundle_security_checks(tmp_path):
    ch_dir = tmp_path / "chzzk" / "ch1"
    frag_root = ch_dir / "fragment"
    bundle = frag_root / "good_bundle"
    bundle.mkdir(parents=True)
    (bundle / "part.mp4").write_bytes(b"1234")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep")

    # '..' 거부
    with pytest.raises(merge_mod.MergeError):
        merge_mod.delete_fragment_bundle(ch_dir, "../outside")
    # fragment 밖 거부
    with pytest.raises(merge_mod.MergeError):
        merge_mod.delete_fragment_bundle(ch_dir, ch_dir / "part.mp4")
    with pytest.raises(merge_mod.MergeError):
        merge_mod.delete_fragment_bundle(ch_dir, outside)
    # 심볼릭 링크 묶음 거부
    sym_bundle = frag_root / "sym_bundle"
    sym_bundle.symlink_to(outside)
    with pytest.raises(merge_mod.MergeError):
        merge_mod.delete_fragment_bundle(ch_dir, "fragment/sym_bundle")
    assert (outside / "keep.txt").exists()

    # 정상 묶음 삭제
    freed = merge_mod.delete_fragment_bundle(ch_dir, "fragment/good_bundle")
    assert freed == 4 and not bundle.exists()

    # fragment 폴더 자체가 심볼릭 링크면 거부
    frag_sym_ch = tmp_path / "chzzk" / "ch_sym"
    frag_sym_ch.mkdir(parents=True)
    (frag_sym_ch / "fragment").symlink_to(outside)
    with pytest.raises(merge_mod.MergeError):
        merge_mod.delete_fragment_bundle(frag_sym_ch, "fragment/any")
    assert (outside / "keep.txt").exists()


# ---- 9. API 범위 검사(view/operate) & 보기 전용 응답에 경로 없음 ----
def test_api_permissions_and_view_only_has_no_paths(tmp_path, server, tools):
    with Web(tmp_path, server, tools) as w:
        w.login()
        w.bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        ch_dir = w.h.root / "chzzk" / "SECRET_CH_PATH"
        w.h.store.add_channel(CHANNEL, "시험채널", str(ch_dir))
        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        f1 = _make_clip(tools[0], ch_dir / "m1.mp4", duration=1.5)
        f2 = _make_clip(tools[0], ch_dir / "m2.mp4", duration=1.5)
        s1 = _add_done_session(w.h.store, CHANNEL, "api_live", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s2 = _add_done_session(w.h.store, CHANNEL, "api_live", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        view_key = issue(w, "view", name="v")["value"]
        op_key = issue(w, "operate", name="o")["value"]

        # view 키: 읽기·확인 가능, 합치기·조각 삭제는 403
        assert kcall(w, view_key, "GET", "/api/merges").status_code == 200
        assert kcall(w, view_key, "GET", "/api/merges/fragments").status_code == 200
        chk = kcall(w, view_key, "POST", "/api/merges/check", json={"channel_id": CHANNEL, "live_id": "api_live"})
        assert chk.status_code == 200 and chk.json()["eligible"] is True
        r_deny = kcall(w, view_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "api_live"})
        assert r_deny.status_code == 403
        r_del_deny = kcall(w, view_key, "POST", "/api/merges/fragments/delete", json={"all": True})
        assert r_del_deny.status_code == 403

        # operate 키: 합치기 실행 후 조각 삭제 가능
        r_ok = kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "api_live"})
        assert r_ok.status_code == 201
        mid = r_ok.json()["merge"]["id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st_row = kcall(w, view_key, "GET", f"/api/merges/{mid}").json()["merge"]
            if st_row["status"] == "done":
                break
            time.sleep(0.1)
        assert st_row["status"] == "done"

        frags = kcall(w, view_key, "GET", "/api/merges/fragments").json()["bundles"]
        assert len(frags) == 1 and frags[0]["id"] == mid
        assert str(w.h.root) not in json.dumps(frags, ensure_ascii=False)

        # 보기 전용 응답(/api/view/sessions)에 경로나 내부 ID가 없는지 확인
        secretstore.remove(w.h.cfg.account_path)
        w.app.state.sessions.drop_all()
        bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        vs = bare.get("/api/view/sessions")
        assert vs.status_code == 200
        data = vs.json()
        assert len(data["merges"]) == 1
        m_view = data["merges"][0]
        assert m_view["status"] == "done" and m_view["file"] == "m1.mp4"
        assert m_view["session_ids"] == [s1, s2]
        blob = vs.text
        for forbidden in (str(w.h.root), "SECRET_CH_PATH", CHANNEL, "api_live", "fragment"):
            assert forbidden not in blob, forbidden

        # 계정 복구 후 operate 키로 조각 삭제
        secretstore.create_account(w.h.cfg.account_path, USER, PASSWORD)
        r_del = kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"ids": [mid]})
        assert r_del.status_code == 200 and r_del.json()["deleted"] == 1


# ---- 10. 조각 정리 범위(merged / all) & 불투명 키 & 잠금 보호 ----
def test_fragment_delete_scopes_and_keys(tmp_path, server, tools):
    with Web(tmp_path, server, tools) as w:
        w.login()
        w.bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        ch_dir = w.h.root / "chzzk" / "scope_ch"
        w.h.store.add_channel(CHANNEL, "정리시험채널", str(ch_dir))
        view_key = issue(w, "view", name="v2")["value"]
        op_key = issue(w, "operate", name="o2")["value"]

        # 1) 정상 완료 + 검증 통과 + 합본 존재 (merged 범위 대상)
        f_ok_dir = ch_dir / "fragment" / "ok_bundle"
        f_ok_dir.mkdir(parents=True, exist_ok=True)
        (f_ok_dir / "p1.mp4").write_bytes(b"aaaa")
        out_ok = ch_dir / "ok_bundle.mp4"
        out_ok.write_bytes(b"merged_ok")
        m_ok = w.h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="live_ok", session_ids=[1, 2],
            output_path=str(out_ok), fragment_dir=str(f_ok_dir), status="done",
            verify_result=json.dumps({"passed": True}), ended_at=st.now_iso(),
        )

        # 2) 잠긴 정상 묶음 (all=True에서도 건너뛰어야 함)
        f_lock_dir = ch_dir / "fragment" / "locked_bundle"
        f_lock_dir.mkdir(parents=True, exist_ok=True)
        locked_file = f_lock_dir / "p1.mp4"
        locked_file.write_bytes(b"locked_data")
        out_lock = ch_dir / "locked_bundle.mp4"
        out_lock.write_bytes(b"merged_lock")
        m_lock = w.h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="live_lock", session_ids=[3, 4],
            output_path=str(out_lock), fragment_dir=str(f_lock_dir), status="done",
            verify_result=json.dumps({"passed": True}), ended_at=st.now_iso(),
        )

        # 3) 기록은 있지만 검증 미통과(merged 제외, all 포함)
        f_unver_dir = ch_dir / "fragment" / "unverified_bundle"
        f_unver_dir.mkdir(parents=True, exist_ok=True)
        (f_unver_dir / "p1.mp4").write_bytes(b"unver")
        m_unver = w.h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="live_unver", session_ids=[5, 6],
            output_path=str(ch_dir / "unverified_bundle.mp4"), fragment_dir=str(f_unver_dir),
            status="done", verify_result=json.dumps({"passed": False}), ended_at=st.now_iso(),
        )

        # 4) 기록 없는 조각 폴더 (all 범위에서만 표시·삭제)
        f_orphan = ch_dir / "fragment" / "orphan_bundle"
        f_orphan.mkdir(parents=True, exist_ok=True)
        (f_orphan / "p1.mp4").write_bytes(b"orphan123")
        f_orphan_keep = ch_dir / "fragment" / "orphan_keep"
        f_orphan_keep.mkdir(parents=True, exist_ok=True)
        (f_orphan_keep / "p1.mp4").write_bytes(b"keep456")

        # 5) fragment 안의 심볼릭 링크 폴더 (삭제 거부 대상)
        outside = tmp_path / "outside_target"
        outside.mkdir()
        (outside / "safe.txt").write_bytes(b"stay")
        (ch_dir / "fragment" / "sym_bundle").symlink_to(outside)

        locked_targets = {str(locked_file)}
        w.app.state.engine.ext_lock_targets = lambda: list(locked_targets)

        # merged 목록: ok_bundle, locked_bundle만 표시 (recorded=True)
        r_merged = kcall(w, view_key, "GET", "/api/merges/fragments")
        assert r_merged.status_code == 200
        merged_bundles = r_merged.json()["bundles"]
        assert {b["bundle"] for b in merged_bundles} == {"ok_bundle", "locked_bundle"}
        assert all(b["recorded"] is True for b in merged_bundles)

        # all 목록: unverified_bundle + orphan 묶음들까지 표시
        r_all = kcall(w, view_key, "GET", "/api/merges/fragments?scope=all")
        assert r_all.status_code == 200
        all_bundles = {b["bundle"]: b for b in r_all.json()["bundles"]}
        assert {"ok_bundle", "locked_bundle", "unverified_bundle", "orphan_bundle", "orphan_keep"} <= set(all_bundles)
        assert all_bundles["unverified_bundle"]["recorded"] is True
        assert all_bundles["orphan_bundle"]["recorded"] is False
        assert all_bundles["orphan_bundle"]["key"].startswith("u1:")
        assert str(w.h.root) not in r_all.text

        orphan_key = all_bundles["orphan_bundle"]["key"]

        # view 키는 merged/all 모두 거부
        assert kcall(w, view_key, "POST", "/api/merges/fragments/delete", json={"scope": "merged", "ids": [m_ok]}).status_code == 403
        assert kcall(w, view_key, "POST", "/api/merges/fragments/delete", json={"scope": "all", "keys": [orphan_key]}).status_code == 403

        # 옛 paths 필드는 거부 (422)
        assert kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"paths": [str(f_orphan)]}).status_code == 422

        # merged 범위에서 기록 없는 키나 미검증 ID는 거부 (API 키 관문은 400을 422로 정규화)
        assert kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "merged", "keys": [orphan_key]}).status_code == 422
        assert kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "merged", "ids": [m_unver]}).status_code == 422

        # 위험한 키 문자열(.., 절대 경로, /, 심볼릭 링크) 거부
        for bad_key in ("u1:../outside", "u1:/tmp/x", "/abs/path", "u1:a/b", "u1:.hidden", "u1:sym_bundle", "badkey"):
            resp = kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "all", "keys": [bad_key]})
            assert resp.status_code in (400, 403, 404, 422), (bad_key, resp.status_code)
        assert (outside / "safe.txt").exists()

        # merged 전체 삭제: ok_bundle만 지우고 locked_bundle, unverified_bundle, orphan*는 남김
        r_del_m = kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "merged", "all": True})
        assert r_del_m.status_code == 200 and r_del_m.json()["deleted"] == 1
        assert not f_ok_dir.exists()
        assert f_lock_dir.exists() and f_unver_dir.exists() and f_orphan.exists()

        # all 선택 삭제: 기록 없는 orphan_bundle 삭제
        r_del_key = kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "all", "keys": [orphan_key]})
        assert r_del_key.status_code == 200 and r_del_key.json()["deleted"] == 1
        assert not f_orphan.exists()

        # all 선택 삭제 시 잠긴 묶음은 거부(423)
        assert kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "all", "ids": [m_lock]}).status_code == 423

        # all 전체 삭제: 남은 unverified_bundle과 orphan_keep 지우고 잠긴 locked_bundle은 건너뜀
        r_del_all = kcall(w, op_key, "POST", "/api/merges/fragments/delete", json={"scope": "all", "all": True})
        assert r_del_all.status_code == 200 and r_del_all.json()["deleted"] == 2
        assert not f_unver_dir.exists() and not f_orphan_keep.exists()
        assert f_lock_dir.exists()


# ---- 11. 구간 단위 판정(빈 세션 무시·끊김·빈틈 허용·세션 단위 중복) ----
def test_run_segmentation_and_per_session_merges(tmp_path, server, tools):
    with Web(tmp_path, server, tools) as w:
        w.login()
        w.bare = TestClient(w.app, base_url="http://testserver", follow_redirects=False)
        ch_dir = w.h.root / "chzzk" / "runs_ch"
        w.h.store.add_channel(CHANNEL, "구간시험채널", str(ch_dir))
        view_key = issue(w, "view", name="v_run")["value"]
        op_key = issue(w, "operate", name="o_run")["value"]
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)

        c1 = _make_clip(tools[0], ch_dir / "c1.mp4", duration=1.5)
        c3 = _make_clip(tools[0], ch_dir / "c3.mp4", duration=1.5)
        c4 = _make_clip(tools[0], ch_dir / "c4.mp4", duration=1.5)
        c5 = _make_clip(tools[0], ch_dir / "c5.mp4", duration=1.5)
        c6 = _make_clip(tools[0], ch_dir / "c6.mp4", duration=1.5)
        c7 = _make_clip(tools[0], ch_dir / "c7.mp4", duration=1.5)

        # 구간1: s1 + 빈 세션(bytes=0) s2_empty + s3 (0초 간격)
        s1 = _add_done_session(h_store := w.h.store, CHANNEL, "multi_live", c1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s2_empty = h_store.create_session(
            platform="chzzk", channel_id=CHANNEL, live_id="multi_live", title="빈세션",
            source="timemachine", started_at=(t0 + timedelta(seconds=1.5)).isoformat(),
            ended_at=(t0 + timedelta(seconds=1.6)).isoformat(), end_reason=st.END_SHUTDOWN,
            bytes=0, finalize_status="skipped", clean_exit=1,
        )
        s3 = _add_done_session(h_store, CHANNEL, "multi_live", c3, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3.0))

        # 15초 빈틈 뒤 구간2: s4 + s5 (allow_gaps=True로 구간1+2 잇기 가능)
        s4 = _add_done_session(h_store, CHANNEL, "multi_live", c4, first_media=t0 + timedelta(seconds=18.0), last_media=t0 + timedelta(seconds=19.5))
        s5 = _add_done_session(h_store, CHANNEL, "multi_live", c5, first_media=t0 + timedelta(seconds=19.5), last_media=t0 + timedelta(seconds=21.0),
                               end_reason=st.END_BROADCAST, end_detail="codec_changed")

        # 코덱 전환(끊는 곳) 뒤 구간3: s6 + s7
        s6 = _add_done_session(h_store, CHANNEL, "multi_live", c6, first_media=t0 + timedelta(seconds=21.0), last_media=t0 + timedelta(seconds=22.5))
        s7 = _add_done_session(h_store, CHANNEL, "multi_live", c7, first_media=t0 + timedelta(seconds=22.5), last_media=t0 + timedelta(seconds=24.0))

        chk = kcall(w, view_key, "POST", "/api/merges/check", json={"channel_id": CHANNEL, "live_id": "multi_live"})
        assert chk.status_code == 200
        cdata = chk.json()
        assert cdata["ignored_session_ids"] == [s2_empty]
        assert len(cdata["runs"]) == 3
        r1, r2, r3 = cdata["runs"]
        assert r1["session_ids"] == [s1, s3] and r1["break_after"]["bridgeable"] is True
        assert r2["session_ids"] == [s4, s5] and r2["break_after"]["bridgeable"] is False and "코덱 전환" in r2["break_after"]["reason"]
        assert r3["session_ids"] == [s6, s7] and r3["break_after"] is None

        # 빈틈(구간1+2)은 allow_gaps 없이 거부, allow_gaps=True는 허용, 코덱 전환 넘기는 것은 allow_gaps=True도 거부
        assert kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "multi_live", "session_ids": [s1, s3, s4, s5]}).status_code == 422
        assert kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "multi_live", "session_ids": [s4, s5, s6, s7], "allow_gaps": True}).status_code == 422

        # 구간1 합치기 실행 완료 후에도 같은 방송의 구간2 합치기·빈틈 잇기가 각각 가능해야 함
        resp1 = kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "multi_live", "session_ids": [s1, s3]})
        assert resp1.status_code == 201
        m1_id = resp1.json()["merge"]["id"]
        w.wait(lambda: h_store.get_merge(m1_id)["status"] == "done", what="구간1 완료")

        # 이미 합친 구간1 재요청은 409 거부
        assert kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "multi_live", "session_ids": [s1, s3]}).status_code == 409

        # 구간3 합치기 실행 완료
        resp3 = kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "multi_live", "session_ids": [s6, s7]})
        assert resp3.status_code == 201
        m3_id = resp3.json()["merge"]["id"]
        w.wait(lambda: h_store.get_merge(m3_id)["status"] == "done", what="구간3 완료")

        # /api/sessions에 같은 방송의 두 merge가 모두 내려온다
        sess_resp = kcall(w, view_key, "GET", "/api/sessions")
        assert sess_resp.status_code == 200
        mids_in_resp = {m["id"] for m in sess_resp.json()["merges"]}
        assert {m1_id, m3_id} <= mids_in_resp

        # 구간1+2 빈틈 잇기 거부(이미 s1,s3 완료), 아직 안 합친 별도 방송으로 allow_gaps=True 동작 확인
        g1 = _make_clip(tools[0], ch_dir / "gap_join1.mp4", duration=1.5)
        g2 = _make_clip(tools[0], ch_dir / "gap_join2.mp4", duration=1.5)
        gj1 = _add_done_session(h_store, CHANNEL, "gap_live", g1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        gj2 = _add_done_session(h_store, CHANNEL, "gap_live", g2, first_media=t0 + timedelta(seconds=16.5), last_media=t0 + timedelta(seconds=18.0))
        rgj = kcall(w, op_key, "POST", "/api/merges", json={"channel_id": CHANNEL, "live_id": "gap_live", "session_ids": [gj1, gj2], "allow_gaps": True})
        assert rgj.status_code == 201
        w.wait(lambda: h_store.get_merge(rgj.json()["merge"]["id"])["status"] == "done", what="빈틈 포함 합치기 완료")


# ---- 12. 구간별 자동 합치기 & 겹침 10초 상한 ----
def test_auto_merge_per_run_and_overlap_limit(tmp_path, server, tools):
    h = Harness(tmp_path, server, tools, timings=fast_timings())
    try:
        h.add_channel()
        h.store.set_settings({"merge_auto": True})
        ch_dir = h.root / "ch1"
        ch_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        t_base = now - timedelta(minutes=30)

        a1 = _make_clip(tools[0], ch_dir / "ov_ok_1.mp4", duration=6.0)
        a2 = _make_clip(tools[0], ch_dir / "ov_ok_2.mp4", duration=6.0)
        b1 = _make_clip(tools[0], ch_dir / "ov_big_1.mp4", duration=14.0)
        b2 = _make_clip(tools[0], ch_dir / "ov_big_2.mp4", duration=14.0)

        # 구간1: 4초 겹침 (<= 10초 -> 자동 허용)
        s_ok1 = _add_done_session(h.store, CHANNEL, "ov_mix", a1, first_media=t_base, last_media=t_base + timedelta(seconds=6), ended_at=t_base + timedelta(seconds=6))
        s_ok2 = _add_done_session(h.store, CHANNEL, "ov_mix", a2, first_media=t_base + timedelta(seconds=2), last_media=t_base + timedelta(seconds=8),
                                  ended_at=t_base + timedelta(seconds=8), end_reason=st.END_BROADCAST, end_detail="codec_changed")
        # 코덱 전환 뒤 구간2: 12초 겹침 (> 10초 -> 수동만)
        _add_done_session(h.store, CHANNEL, "ov_mix", b1, first_media=t_base + timedelta(seconds=10), last_media=t_base + timedelta(seconds=24), ended_at=t_base + timedelta(seconds=24))
        _add_done_session(h.store, CHANNEL, "ov_mix", b2, first_media=t_base + timedelta(seconds=12), last_media=t_base + timedelta(seconds=26), ended_at=t_base + timedelta(seconds=26))

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, settle_seconds=600.0)
        merger._maybe_auto_enqueue(now=now)
        merges = h.store.list_merges()
        assert len(merges) == 1
        assert merges[0]["session_ids"] == [s_ok1, s_ok2]
        assert merges[0]["auto"] is True
    finally:
        h.store.close()


def _probe_packet_rows(ffprobe: str, path: Path) -> dict[int, list[tuple[int, int, str, str]]]:
    cmd = [
        ffprobe, "-v", "error", "-show_data_hash", "sha256",
        "-show_entries", "packet=stream_index,pts,size,flags,data_hash",
        "-of", "csv=p=0", str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    by_stream: dict[int, list[tuple[int, int, str, str]]] = {}
    for line in out.splitlines():
        cols = line.strip().split(",")
        if len(cols) < 5:
            continue
        idx = int(cols[0])
        pts = int(cols[1]) if cols[1] != "N/A" else 0
        size = int(cols[2])
        flags = cols[3]
        dhash = cols[4]
        by_stream.setdefault(idx, []).append((pts, size, flags, dhash))
    return by_stream


# ---- 13. 겹침 inpoint 자르기 & 패킷 대조 시험 (k=1, k=10 of 30) ----
@pytest.mark.parametrize("overlap_chunks,split_at", [(1, 15), (10, 20)])
def test_overlap_trim_packet_comparison_k1_and_k10(tmp_path, server, tools, overlap_chunks, split_at):
    ffmpeg, ffprobe = tools
    work = tmp_path / f"work_k{overlap_chunks}"
    work.mkdir(parents=True, exist_ok=True)
    raw = work / "orig_raw.mp4"
    # H.264 2초 GOP(60프레임, B-frame 시작 지연 포함) + AAC 48kHz 연속 원본 60초(30조각)
    subprocess.run([
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=60",
        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=60",
        "-c:v", "libx264", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(raw),
    ], check=True)

    seg_dir = work / "segs"
    seg_dir.mkdir()
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-i", str(raw),
        "-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", str(seg_dir / "seg_%03d.ts"),
        str(seg_dir / "play.m3u8"),
    ], check=True)
    segs = sorted(seg_dir.glob("seg_*.ts"))
    assert len(segs) == 30

    def remux_segs(seg_paths: list[Path], dst: Path) -> None:
        lst = dst.with_suffix(".segs.txt")
        lst.write_text("\n".join(f"file {p}" for p in seg_paths) + "\n", encoding="utf-8")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(dst)], check=True)
        lst.unlink(missing_ok=True)

    orig_full = work / "orig_full.mp4"
    remux_segs(segs, orig_full)

    # 각 2초 조각 실제 길이 합으로 PDT 계산
    h = Harness(tmp_path / f"h_{overlap_chunks}", server, tools, timings=fast_timings())
    try:
        h.add_channel()
        ch_dir = h.root / "ch1"
        ch_dir.mkdir(parents=True, exist_ok=True)
        p1 = ch_dir / "front.mp4"
        p2 = ch_dir / "back.mp4"
        remux_segs(segs[:split_at], p1)
        remux_segs(segs[split_at - overlap_chunks:], p2)

        ov_only = work / "overlap_only.mp4"
        remux_segs(segs[split_at - overlap_chunks:split_at], ov_only)
        p1_probe = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, p1), p1, {})
        p2_probe = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, p2), p2, {})
        ov_dur = float((merge_mod.run_ffprobe_sync(ffprobe, ov_only).get("format") or {}).get("duration") or 0.0)
        assert ov_dur > 0

        t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        p1_dur = p1_probe.audio_duration or p1_probe.video_duration
        p2_dur = p2_probe.audio_duration or p2_probe.video_duration
        t_p1_end = t0 + timedelta(seconds=p1_dur)
        t_p2_start = t_p1_end - timedelta(seconds=ov_dur)
        t_p2_end = t_p2_start + timedelta(seconds=p2_dur)

        live_id = f"pkt_k{overlap_chunks}"
        _add_done_session(h.store, CHANNEL, live_id, p1, first_media=t0, last_media=t_p1_end)
        _add_done_session(h.store, CHANNEL, live_id, p2, first_media=t_p2_start, last_media=t_p2_end)

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
        row = merger.enqueue("chzzk", CHANNEL, live_id)

        async def run_all():
            merger.start()
            try:
                await h.until(lambda: h.store.get_merge(row["id"])["status"] == "done", timeout=60, what="겹침 합치기 완료")
            finally:
                await merger.stop()

        asyncio.run(run_all())
        done_row = h.store.get_merge(row["id"])
        assert done_row["verify_result"]["passed"] is True

        # 원본 전체(orig_full) vs 합친 결과(p1) 패킷 대조
        pk_orig = _probe_packet_rows(ffprobe, orig_full)
        pk_merged = _probe_packet_rows(ffprobe, p1)

        # 영상 패킷: 빠짐 0, 더해짐 0, 해시·크기·플래그 100% 일치
        assert len(pk_merged[0]) == len(pk_orig[0])
        v_payload_diffs = [
            i for i, (a, b) in enumerate(zip(pk_orig[0], pk_merged[0]))
            if (a[1], a[2], a[3]) != (b[1], b[2], b[3])
        ]
        assert v_payload_diffs == [], f"k={overlap_chunks} video hash/size/flags mismatch at {v_payload_diffs[:5]}"
        # 각 구간 내 상대 PTS 간격 확인 (90kHz 6자리 소수 반올림 오차 <= 2틱 이내)
        join_v = split_at * 60
        max_rel_diff_1 = max(
            abs((pk_orig[0][i][0] - pk_orig[0][0][0]) - (pk_merged[0][i][0] - pk_merged[0][0][0]))
            for i in range(join_v)
        )
        max_rel_diff_2 = max(
            abs((pk_orig[0][i][0] - pk_orig[0][join_v][0]) - (pk_merged[0][i][0] - pk_merged[0][join_v][0]))
            for i in range(join_v, len(pk_orig[0]))
        )
        assert max_rel_diff_1 == 0 and max_rel_diff_2 <= 2

        # 음성 패킷: 키프레임 경계 정렬로 인한 0~2패킷 차이 확인 (검증기는 실제 잘린 패킷 수 기준 통과)
        a_delta = len(pk_merged[1]) - len(pk_orig[1])
        assert 0 <= abs(a_delta) <= 2, f"k={overlap_chunks} audio count delta={a_delta}"
        # 앞쪽 음성 패킷과 뒤쪽 음성 패킷 해시 일치 여부 확인
        orig_a_hashes = [x[3] for x in pk_orig[1]]
        merged_a_hashes = [x[3] for x in pk_merged[1]]
        prefix_a = next((i for i, (ha, hb) in enumerate(zip(orig_a_hashes, merged_a_hashes)) if ha != hb), min(len(orig_a_hashes), len(merged_a_hashes)))
        suffix_orig = orig_a_hashes[prefix_a + max(0, -a_delta):]
        suffix_merged = merged_a_hashes[prefix_a + max(0, a_delta):]
        assert suffix_orig == suffix_merged
        vr = done_row["verify_result"]
        print(
            f"[PKT k={overlap_chunks}] orig=({len(pk_orig[0])}v,{len(pk_orig[1])}a) "
            f"merged=({len(pk_merged[0])}v,{len(pk_merged[1])}a) "
            f"trimmed=({vr.get('trimmed_video_packets')}v,{vr.get('trimmed_audio_packets')}a) "
            f"v_diff={len(v_payload_diffs)} v_rel_ticks=({max_rel_diff_1},{max_rel_diff_2}) a_delta={a_delta}"
        )
    finally:
        h.store.close()


# ---- 14. 3조각(A, B, C) 겹침 패킷 대조 시험 (A-B & B-C 겹침 / A-B 겹침 & B-C 0초) ----
@pytest.mark.parametrize(
    "mode,a_end,b_start,b_end,c_start",
    [
        ("both_overlap", 12, 9, 22, 19),
        ("mid_only_zero_gap", 12, 9, 22, 22),
    ],
)
def test_three_fragment_overlap_packet_comparison(tmp_path, server, tools, mode, a_end, b_start, b_end, c_start):
    ffmpeg, ffprobe = tools
    work = tmp_path / f"work_{mode}"
    work.mkdir(parents=True, exist_ok=True)
    raw = work / "orig_raw.mp4"
    subprocess.run([
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=60",
        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=60",
        "-c:v", "libx264", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(raw),
    ], check=True)

    seg_dir = work / "segs"
    seg_dir.mkdir()
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-i", str(raw),
        "-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", str(seg_dir / "seg_%03d.ts"),
        str(seg_dir / "play.m3u8"),
    ], check=True)
    segs = sorted(seg_dir.glob("seg_*.ts"))
    assert len(segs) == 30

    def remux_segs(seg_paths: list[Path], dst: Path) -> None:
        lst = dst.with_suffix(".segs.txt")
        lst.write_text("\n".join(f"file {p}" for p in seg_paths) + "\n", encoding="utf-8")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(dst)], check=True)
        lst.unlink(missing_ok=True)

    orig_full = work / "orig_full.mp4"
    remux_segs(segs, orig_full)

    h = Harness(tmp_path / f"h_{mode}", server, tools, timings=fast_timings())
    try:
        h.add_channel()
        ch_dir = h.root / "ch1"
        ch_dir.mkdir(parents=True, exist_ok=True)
        p_a = ch_dir / "part_a.mp4"
        p_b = ch_dir / "part_b.mp4"
        p_c = ch_dir / "part_c.mp4"
        remux_segs(segs[:a_end], p_a)
        remux_segs(segs[b_start:b_end], p_b)
        remux_segs(segs[c_start:], p_c)

        def _dur(p: Path) -> float:
            pr = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, p), p, {})
            return pr.audio_duration or pr.video_duration

        ov_ab_file = work / "ov_ab.mp4"
        remux_segs(segs[b_start:a_end], ov_ab_file)
        ov_ab = float((merge_mod.run_ffprobe_sync(ffprobe, ov_ab_file).get("format") or {}).get("duration") or 0.0)
        assert ov_ab > 0

        ov_bc = 0.0
        if c_start < b_end:
            ov_bc_file = work / "ov_bc.mp4"
            remux_segs(segs[c_start:b_end], ov_bc_file)
            ov_bc = float((merge_mod.run_ffprobe_sync(ffprobe, ov_bc_file).get("format") or {}).get("duration") or 0.0)
            assert ov_bc > 0

        t0 = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone.utc)
        ta_end = t0 + timedelta(seconds=_dur(p_a))
        tb_start = ta_end - timedelta(seconds=ov_ab)
        tb_end = tb_start + timedelta(seconds=_dur(p_b))
        tc_start = tb_end - timedelta(seconds=ov_bc)
        tc_end = tc_start + timedelta(seconds=_dur(p_c))

        live_id = f"three_{mode}"
        _add_done_session(h.store, CHANNEL, live_id, p_a, first_media=t0, last_media=ta_end)
        _add_done_session(h.store, CHANNEL, live_id, p_b, first_media=tb_start, last_media=tb_end)
        _add_done_session(h.store, CHANNEL, live_id, p_c, first_media=tc_start, last_media=tc_end)

        # build_concat_list에서 가운데 조각 B의 trimmed_duration 차감 분기가 실제로 타는지 확인
        elig = merge_mod.check_group(h.store, h.cfg, ffprobe, h.disk_free, "chzzk", CHANNEL, live_id)
        assert elig.eligible and len(elig.fragments) == 3
        trims = merge_mod.compute_fragments_trims(ffprobe, elig.fragments)
        assert trims[1].trimmed_duration > 0
        if mode == "both_overlap":
            assert trims[2].trimmed_duration > 0
        else:
            assert trims[2].inpoint_sec is None and trims[2].trimmed_duration == 0.0
        concat_lines = merge_mod.build_concat_list(elig.fragments, trims=trims).splitlines()
        b_dur_line = next(ln for i, ln in enumerate(concat_lines) if ln.startswith("duration ") and i > 2)
        b_base_dur = elig.fragments[1].audio_duration or elig.fragments[1].video_duration
        assert abs(float(b_dur_line.split()[1]) - (b_base_dur - trims[1].trimmed_duration)) < 1e-4

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
        row = merger.enqueue("chzzk", CHANNEL, live_id)

        async def run_all():
            merger.start()
            try:
                await h.until(lambda: h.store.get_merge(row["id"])["status"] == "done", timeout=60, what="3조각 합치기 완료")
            finally:
                await merger.stop()

        asyncio.run(run_all())
        done_row = h.store.get_merge(row["id"])
        assert done_row["verify_result"]["passed"] is True

        pk_orig = _probe_packet_rows(ffprobe, orig_full)
        pk_merged = _probe_packet_rows(ffprobe, p_a)

        # 영상 패킷: 1800/1800 해시·크기·플래그 완전 일치 (빠짐 0, 더해짐 0)
        assert len(pk_merged[0]) == len(pk_orig[0])
        v_payload_diffs = [
            i for i, (a, b) in enumerate(zip(pk_orig[0], pk_merged[0]))
            if (a[1], a[2], a[3]) != (b[1], b[2], b[3])
        ]
        assert v_payload_diffs == [], f"{mode} video hash/size/flags mismatch at {v_payload_diffs[:5]}"

        # 3개 구간별 상대 PTS 간격 확인
        s1_end = a_end * 60
        s2_end = b_end * 60
        r1 = max(abs((pk_orig[0][i][0] - pk_orig[0][0][0]) - (pk_merged[0][i][0] - pk_merged[0][0][0])) for i in range(0, s1_end))
        r2 = max(abs((pk_orig[0][i][0] - pk_orig[0][s1_end][0]) - (pk_merged[0][i][0] - pk_merged[0][s1_end][0])) for i in range(s1_end, s2_end))
        r3 = max(abs((pk_orig[0][i][0] - pk_orig[0][s2_end][0]) - (pk_merged[0][i][0] - pk_merged[0][s2_end][0])) for i in range(s2_end, len(pk_orig[0])))
        assert r1 == 0 and r2 <= 2 and r3 <= 2

        # 음성 패킷 및 중복 AAC 패킷 출력 PTS 관찰
        orig_ah = [x[3] for x in pk_orig[1]]
        merged_ah = [x[3] for x in pk_merged[1]]
        sm = difflib.SequenceMatcher(None, orig_ah, merged_ah, autojunk=False)
        dup_details: list[str] = []
        for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
            if tag == "insert":
                for jj in range(j1, j2):
                    cur_p = pk_merged[1][jj]
                    prv_p = pk_merged[1][jj - 1] if jj > 0 else None
                    same_hash = prv_p is not None and cur_p[3] == prv_p[3]
                    pts_diff = (cur_p[0] - prv_p[0]) if prv_p is not None else None
                    dup_details.append(f"idx={jj}:prev_pts={prv_p[0] if prv_p else None}->dup_pts={cur_p[0]}(diff={pts_diff},same_hash={same_hash})")
        a_delta = len(pk_merged[1]) - len(pk_orig[1])
        vr = done_row["verify_result"]
        print(
            f"[PKT3 {mode}] orig=({len(pk_orig[0])}v,{len(pk_orig[1])}a) "
            f"merged=({len(pk_merged[0])}v,{len(pk_merged[1])}a) "
            f"trimmed=({vr.get('trimmed_video_packets')}v,{vr.get('trimmed_audio_packets')}a) "
            f"v_diff={len(v_payload_diffs)} v_rel_ticks=({r1},{r2},{r3}) a_delta={a_delta} dups={dup_details}"
        )
    finally:
        h.store.close()


# ---- 15. r2 결함 1: clean_exit=0 복구 세션의 실제 파일 길이 기반 겹침 판정 및 inpoint ----
def test_unclean_exit_session_uses_probed_duration_for_overlap(tmp_path, server, tools):
    ffmpeg, ffprobe = tools
    work = tmp_path / "unclean_ov"
    work.mkdir(parents=True, exist_ok=True)
    raw = work / "orig.mp4"
    # 1초 GOP(30프레임) 12초 원본 → 1초 단위 HLS 분할
    subprocess.run([
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(raw),
    ], check=True)
    seg_dir = work / "segs"
    seg_dir.mkdir()
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-i", str(raw),
        "-c", "copy", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
        "-hls_segment_filename", str(seg_dir / "seg_%03d.ts"),
        str(seg_dir / "play.m3u8"),
    ], check=True)
    segs = sorted(seg_dir.glob("seg_*.ts"))
    assert len(segs) >= 10

    def remux(seg_paths: list[Path], dst: Path) -> None:
        lst = dst.with_suffix(".segs.txt")
        lst.write_text("\n".join(f"file {p}" for p in seg_paths) + "\n", encoding="utf-8")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(dst)], check=True)
        lst.unlink(missing_ok=True)

    h = Harness(tmp_path / "h_unclean", server, tools, timings=fast_timings())
    try:
        h.add_channel()
        ch_dir = h.root / "ch1"
        ch_dir.mkdir(parents=True, exist_ok=True)
        p1_unclean = ch_dir / "p1_unclean.mp4"
        p2_unclean = ch_dir / "p2_unclean.mp4"
        p1_clean = ch_dir / "p1_clean.mp4"
        p2_clean = ch_dir / "p2_clean.mp4"
        # p1은 0~8초(8초), p2는 5~12초(7초) — DB last_media_time은 3초 묵은 t0+5s로 기록
        remux(segs[:8], p1_unclean)
        remux(segs[5:], p2_unclean)
        remux(segs[:8], p1_clean)
        remux(segs[5:], p2_clean)

        p1_probe = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, p1_unclean), p1_unclean, {})
        p2_probe = merge_mod.parse_fragment_probe(merge_mod.run_ffprobe_sync(ffprobe, p2_unclean), p2_unclean, {})
        p1_actual_dur = p1_probe.video_duration
        p2_actual_dur = p2_probe.video_duration
        assert p1_actual_dur >= 7.8

        t0 = datetime(2026, 12, 13, 1, 0, 0, tzinfo=timezone.utc)
        stale_last = t0 + timedelta(seconds=p1_actual_dur - 3.0)
        p2_end = stale_last + timedelta(seconds=p2_actual_dur)

        # 1) clean_exit=1이면 DB 값만 보므로 0초 이음매(ok)이고 inpoint 없음
        _add_done_session(h.store, CHANNEL, "clean_live", p1_clean, first_media=t0, last_media=stale_last, clean_exit=1)
        _add_done_session(h.store, CHANNEL, "clean_live", p2_clean, first_media=stale_last, last_media=p2_end, clean_exit=1)
        elig_clean = merge_mod.check_group(h.store, h.cfg, ffprobe, h.disk_free, "chzzk", CHANNEL, "clean_live")
        assert elig_clean.eligible and elig_clean.runs[0]["seams"][0]["kind"] == "ok"
        assert elig_clean.runs[0]["seams"][0]["overlap_seconds"] == 0.0
        trims_clean = merge_mod.compute_fragments_trims(ffprobe, elig_clean.fragments)
        assert trims_clean[1].inpoint_sec is None

        # 2) clean_exit=0이면 영상 길이로 보정되어 ~3초 겹침 판정 + inpoint 자르기 + 합본 실행 검증 통과
        # (음성 길이가 영상 길이보다 길게 흔들려도 영상 길이만 반영하는지도 함께 확인)
        _add_done_session(h.store, CHANNEL, "unclean_live", p1_unclean, first_media=t0, last_media=stale_last, clean_exit=0)
        _add_done_session(h.store, CHANNEL, "unclean_live", p2_unclean, first_media=stale_last, last_media=p2_end, clean_exit=1)
        p1_probe_longer_audio = merge_mod.FragmentProbe(
            **{**p1_probe.__dict__, "audio_duration": p1_probe.video_duration + 5.0,
               "session": h.store.sessions_of_live(CHANNEL, "unclean_live", "chzzk")[0]}
        )
        assert merge_mod._effective_end_time(p1_probe_longer_audio) == t0 + timedelta(seconds=p1_probe.video_duration)
        elig_unclean = merge_mod.check_group(h.store, h.cfg, ffprobe, h.disk_free, "chzzk", CHANNEL, "unclean_live")
        assert elig_unclean.eligible
        seam = elig_unclean.runs[0]["seams"][0]
        assert seam["kind"] == "overlap"
        assert 2.8 <= seam["overlap_seconds"] <= 3.2

        trims_unclean = merge_mod.compute_fragments_trims(ffprobe, elig_unclean.fragments)
        assert trims_unclean[1].inpoint_sec is not None
        assert trims_unclean[1].trimmed_video_packets > 0

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free)
        row = merger.enqueue("chzzk", CHANNEL, "unclean_live")

        async def run_all():
            merger.start()
            try:
                await h.until(lambda: h.store.get_merge(row["id"])["status"] == "done", timeout=60, what="복구 세션 겹침 합치기 완료")
            finally:
                await merger.stop()

        asyncio.run(run_all())
        done_row = h.store.get_merge(row["id"])
        vr = done_row["verify_result"]
        assert vr["passed"] is True
        assert vr["trimmed_video_packets"] >= 60
        assert vr["duration"] < p1_actual_dur + p2_actual_dur - 2.0
    finally:
        h.store.close()


# ---- 16. r2 결함 2: ffprobe format.start_time 조회 및 0이 아닌 시작 시각 반영 ----
def test_ffprobe_reads_nonzero_format_start_time(tmp_path, tools):
    ffmpeg, ffprobe = tools
    clip = tmp_path / "offset_start.mp4"
    # -itsoffset 3.5로 두 스트림의 시작 PTS를 3.5초로 밀어 format.start_time > 0을 만든다
    subprocess.run([
        ffmpeg, "-y", "-v", "error",
        "-itsoffset", "3.5", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=30:duration=4",
        "-itsoffset", "3.5", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        "-copyts", "-avoid_negative_ts", "disabled", "-f", "mp4", str(clip),
    ], check=True)

    raw_probe = merge_mod.run_ffprobe_sync(ffprobe, clip)
    assert "start_time" in (raw_probe.get("format") or {})
    parsed = merge_mod.parse_fragment_probe(raw_probe, clip, {})
    assert parsed.format_start_time > 3.0

    # format_start_time이 반영되어 1.5초 겹침일 때 (pts - file_start) >= 1.45 기준으로 키프레임을 찾는다
    t0 = datetime(2026, 12, 13, 2, 0, 0, tzinfo=timezone.utc)
    prev = merge_mod.FragmentProbe(**{**parsed.__dict__, "session": {
        "first_media_time": t0.isoformat(), "last_media_time": (t0 + timedelta(seconds=4.0)).isoformat(), "clean_exit": 1,
    }})
    curr = merge_mod.FragmentProbe(**{**parsed.__dict__, "session": {
        "first_media_time": (t0 + timedelta(seconds=2.5)).isoformat(), "last_media_time": (t0 + timedelta(seconds=6.5)).isoformat(), "clean_exit": 1,
    }})
    trim = merge_mod.compute_overlap_trim(ffprobe, prev, curr)
    assert trim.inpoint_sec is not None
    # file_start(~3.5s) + ~2.0s(1.45s 이상 첫 키프레임) 부근이어야 하고, start_time 미반영(file_start=0) 때처럼 0초대 키프레임으로 떨어지지 않는다
    assert trim.inpoint_sec - parsed.format_start_time >= 1.4
    assert 1.4 <= trim.trimmed_duration <= 2.5


# ---- 17. r2 새 기능: 녹화 중 합치기 정지 범위 설정 (merge_pause_mode: global|channel|none) ----
@pytest.mark.parametrize(
    "mode,rec_who,expect_wait",
    [
        ("global", "same", True),
        ("global", "other", True),
        ("global", "none", False),
        ("channel", "same", True),
        ("channel", "other", False),
        ("channel", "none", False),
        ("none", "same", False),
        ("none", "other", False),
        ("none", "none", False),
    ],
)
def test_merge_pause_mode_matrix_wait_and_hold(tmp_path, server, tools, monkeypatch, mode, rec_who, expect_wait):
    h = Harness(tmp_path, server, tools)
    try:
        other_uid = "b" * 32
        ch_dir = h.root / "chzzk" / "ch1"
        other_dir = h.root / "chzzk" / "ch2"
        h.store.add_channel(CHANNEL, "채널1", str(ch_dir))
        h.store.add_channel(other_uid, "채널2", str(other_dir))
        h.store.set_settings({"merge_pause_mode": mode, "finalize_low_priority": False})

        t0 = datetime(2026, 12, 13, 3, 0, 0, tzinfo=timezone.utc)
        f1 = ch_dir / "m1.mp4"
        f2 = ch_dir / "m2.mp4"
        f1.parent.mkdir(parents=True, exist_ok=True)
        f1.write_bytes(b"a")
        f2.write_bytes(b"b")
        s1 = _add_done_session(h.store, CHANNEL, "mode_live", f1, first_media=t0, last_media=t0 + timedelta(seconds=1.5))
        s2 = _add_done_session(h.store, CHANNEL, "mode_live", f2, first_media=t0 + timedelta(seconds=1.5), last_media=t0 + timedelta(seconds=3))

        mid = h.store.create_merge(
            platform="chzzk", channel_id=CHANNEL, live_id="mode_live", session_ids=[s1, s2],
            output_path=str(f1), fragment_dir=str(merge_mod.fragment_bundle_dir(f1)), status="queued",
        )
        if rec_who == "same":
            h.store.create_session(channel_id=CHANNEL, live_id="rec_now", started_at=st.now_iso())
        elif rec_who == "other":
            h.store.create_session(channel_id=other_uid, live_id="rec_now", started_at=st.now_iso())

        merger = merge_mod.Merger(h.cfg, h.store, disk_free=h.disk_free, poll_interval=0.05)
        nxt = merger._pick_next_ready()
        if expect_wait:
            assert nxt is None
            assert (h.store.get_merge(mid) or {}).get("status") == "waiting"
        else:
            assert nxt is not None and nxt["id"] == mid

        # 실행 중(_run_ffmpeg_with_hold)에서도 동일하게 동작하는지 검증
        sigs: list[int] = []
        orig_killpg = os.killpg

        def spy_killpg(pgid: int, sig: int) -> None:
            sigs.append(sig)
            orig_killpg(pgid, sig)

        monkeypatch.setattr(os, "killpg", spy_killpg)
        script = tmp_path / "quick_ffmpeg.py"
        script.write_text(
            "import sys, time\n"
            "time.sleep(0.25)\n"
            "open(sys.argv[-1], 'wb').write(b'ok')\n",
            encoding="utf-8",
        )
        out_dummy = tmp_path / "dummy.mp4"
        row = h.store.get_merge(mid)
        assert row is not None

        async def scenario():
            task = asyncio.create_task(
                merger._run_ffmpeg_with_hold(mid, ["python3", str(script), str(out_dummy)], 2.0, timeout_limit=3.0, base_detail="", row=row)
            )
            await asyncio.sleep(0.12)
            cur_status = (h.store.get_merge(mid) or {}).get("status")
            if expect_wait:
                assert cur_status == "paused"
                # 녹화 종료 대신 설정을 none으로 바꿔도 재개되어야 한다
                h.store.set_settings({"merge_pause_mode": "none"})
            else:
                assert cur_status != "paused"
            rc, err = await task
            assert rc == 0, err

        asyncio.run(scenario())
        if expect_wait:
            assert signal.SIGSTOP in sigs and signal.SIGCONT in sigs
        else:
            assert signal.SIGSTOP not in sigs
    finally:
        h.store.close()


def test_merge_pause_mode_runtime_change_and_settings_api(tmp_path, server, tools):
    from live_recorder.core.config import ConfigError, Settings

    assert Settings().merge_pause_mode == "global"
    for valid in ("global", "channel", "none"):
        assert Settings.validate("merge_pause_mode", valid) == valid
    with pytest.raises(ConfigError):
        Settings.validate("merge_pause_mode", "invalid")

    with Web(tmp_path, server, tools) as w:
        w.login()
        r = w.client.get("/api/settings")
        assert r.status_code == 200 and r.json()["settings"]["merge_pause_mode"] == "global"
        r = w.call("PATCH", "/api/settings", json={"merge_pause_mode": "channel"})
        assert r.status_code == 200 and r.json()["settings"]["merge_pause_mode"] == "channel"
        r = w.call("PATCH", "/api/settings", json={"merge_pause_mode": "none"})
        assert r.status_code == 200 and r.json()["settings"]["merge_pause_mode"] == "none"
        r = w.call("PATCH", "/api/settings", json={"merge_pause_mode": "bad"})
        assert r.status_code == 400




