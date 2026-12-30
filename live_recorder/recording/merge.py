"""나뉜 녹화 합치기.

같은 방송(platform, channel_id, live_id)에서 이어받아 나뉜 MP4 조각을
ffmpeg concat demuxer(-c copy)로 하나로 합친다.
- 마지막 조각을 제외한 각 파일 뒤에 `duration <음성 스트림 길이>`를 적어 이음매 틈을 없앤다.
- 녹화·마무리가 시작되면 ffmpeg 프로세스를 SIGSTOP으로 멈추고, 끝나면 SIGCONT로 이어간다.
- 조각 파일은 지우지 않고 `<채널 폴더>/fragment/<첫 조각 이름>/`으로 옮긴다.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from .. import lowprio
from ..core import childenv, naming
from ..core import store as st
from ..core.config import AppConfig, Settings
from ..core.pathguard import Busy, Locked, Reservation, guard
from ..instance import scope
from . import finalize as fin

log = logging.getLogger("live_recorder.merge")


def _merge_path_problem(record_root: Path, row: dict[str, Any], channel_dir: str | Path | None = None) -> str | None:
    """플랫폼 역할에서 합치기 행의 경로가 상한 밖이면 문제 문장을 돌려준다."""
    if scope.platform() is None:
        return None
    paths: list[Any] = [row.get("output_path"), row.get("fragment_dir"), channel_dir]
    for item in (row.get("moved_map") or ()):
        if isinstance(item, dict):
            paths.extend((item.get("src"), item.get("dst")))
    for raw in paths:
        if raw and (problem := st.output_dir_problem(record_root, str(raw))) is not None:
            return problem
    return None

MERGE_TEMP_SUFFIX = ".merging.mp4"
MERGE_LIST_SUFFIX = ".merging.txt"
FRAGMENT_DIR_NAME = "fragment"
AUTO_GAP_MAX_SECONDS = 2.0
AUTO_OVERLAP_MAX_SECONDS = 10.0  # 겹침이 10초 이하일 때만 자동 합치기 대상
INPOINT_MARGIN_SECONDS = 0.05  # 겹침 - 0.05초 이상인 첫 영상 키프레임 PTS
INPOINT_READ_PADDING_SECONDS = 10.0  # 키프레임 탐색 시 앞부분 (겹침 + 10초)만 읽는다
AUTO_SETTLE_SECONDS = 600.0  # 마지막 세션 끝 이후 10분 동안 같은 방송이 다시 시작되지 않을 때 자동 합치기
AUTO_LOOKBACK_SECONDS = 24 * 3600.0  # 자동 합치기는 최근 24시간 안에 끝난 묶음만 본다
AUTO_CHECK_INTERVAL = 60.0  # 자동 합치기 검사 주기(초)
POLL_INTERVAL = 2.0
PROBE_TIMEOUT = 120.0
AUTO_DELETE_CHECK_INTERVAL = 300.0
# 지난 부분을 받는 중이거나 받은 것의 마무리가 끝나지 않은 방송은 합치지 않는다(자동·수동, merge_pause_mode와 무관)
PAST_HOLD_REASON = "이 방송의 지난 부분을 받는 중이라 끝난 뒤에 합칠 수 있습니다"
PAST_HOLD_WAIT = "이 방송의 지난 부분을 받는 중이라 기다립니다"


class MergeError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
        self.message = message


class _PathConflict(MergeError):
    """다음 자동 검사에서 다시 확인할 일시적인 충돌."""


@dataclass(frozen=True)
class FragmentProbe:
    path: Path
    session: dict[str, Any]
    video_codec: str
    profile: str
    width: int
    height: int
    fps_str: str
    fps_float: float
    video_time_base: str
    has_audio: bool
    audio_codec: str
    sample_rate: int
    channels: int
    video_duration_str: str
    video_duration: float
    audio_duration_str: str
    audio_duration: float
    video_frames: int | None
    audio_frames: int | None
    size: int
    format_start_time: float = 0.0
    avg_fps_float: float = 0.0


@dataclass(frozen=True)
class FragmentTrim:
    inpoint_sec: float | None = None
    overlap_sec: float = 0.0
    trimmed_video_packets: int = 0
    trimmed_audio_packets: int = 0
    trimmed_duration: float = 0.0


@dataclass(frozen=True)
class SeamInfo:
    kind: str  # "ok" | "overlap" | "gap"
    gap_seconds: float
    overlap_seconds: float


@dataclass(frozen=True)
class BreakInfo:
    kind: str  # "gap" | "hard"
    reason: str
    gap_seconds: float = 0.0
    bridgeable: bool = False


@dataclass
class RunSegment:
    index: int
    fragments: list[FragmentProbe]
    sessions: list[dict[str, Any]]
    seams: list[SeamInfo]
    total_bytes: int
    output_path: Path | None
    fragment_dir: Path | None
    enough_space: bool
    free_bytes: int
    required_bytes: int
    max_gap_seconds: float = 0.0
    max_overlap_seconds: float = 0.0
    auto_eligible: bool = False
    auto_reason: str = ""
    break_after: BreakInfo | None = None

    @property
    def session_ids(self) -> list[int]:
        return [int(s["id"]) for s in self.sessions]

    @property
    def mergeable(self) -> bool:
        return len(self.fragments) >= 2


@dataclass(frozen=True)
class ExcludedSession:
    session_id: int
    file: str | None
    kind: str  # "merged" | "broken"
    reason: str
    merge_id: int | None = None
    merge_status: str | None = None


@dataclass
class GroupAnalysis:
    runs: list[RunSegment]
    excluded: list[ExcludedSession]
    ignored_session_ids: list[int]
    breaks_between_runs: list[BreakInfo]
    sequence_tokens: list[Any]
    usable_sessions: list[dict[str, Any]]
    usable_fragments: list[FragmentProbe]
    usable_seams: list[SeamInfo | BreakInfo]
    free_bytes: int = 0
    min_free_bytes: int = 0

    def to_payload(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in self.runs:
            out.append({
                "index": r.index,
                "session_ids": r.session_ids,
                "files": [f.path.name for f in r.fragments],
                "seams": [
                    {
                        "kind": sm.kind,
                        "gap_seconds": round(sm.gap_seconds, 3),
                        "overlap_seconds": round(sm.overlap_seconds, 3),
                    }
                    for sm in r.seams
                ],
                "max_gap_seconds": round(r.max_gap_seconds, 3),
                "max_overlap_seconds": round(r.max_overlap_seconds, 3),
                "mergeable": r.mergeable,
                "auto_eligible": r.auto_eligible,
                "auto_reason": r.auto_reason,
                "total_bytes": r.total_bytes,
                "output_file": r.output_path.name if (r.output_path and r.mergeable) else None,
                "enough_space": r.enough_space,
                "break_after": (
                    {
                        "kind": r.break_after.kind,
                        "gap_seconds": round(r.break_after.gap_seconds, 3),
                        "bridgeable": r.break_after.bridgeable,
                        "reason": r.break_after.reason,
                    }
                    if r.break_after is not None
                    else None
                ),
            })
        return out


@dataclass
class Eligibility:
    eligible: bool
    auto_eligible: bool
    reason: str = ""
    warning: str = ""
    gaps: list[float] = None  # type: ignore[assignment]
    overlaps: list[float] = None  # type: ignore[assignment]
    fragments: list[FragmentProbe] = None  # type: ignore[assignment]
    sessions: list[dict[str, Any]] = None  # type: ignore[assignment]
    output_path: Path | None = None
    fragment_dir: Path | None = None
    total_bytes: int = 0
    free_bytes: int = 0
    required_bytes: int = 0
    enough_space: bool = False
    runs: list[dict[str, Any]] = None  # type: ignore[assignment]
    excluded: list[dict[str, Any]] = None  # type: ignore[assignment]
    ignored_session_ids: list[int] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.gaps is None:
            self.gaps = []
        if self.overlaps is None:
            self.overlaps = []
        if self.fragments is None:
            self.fragments = []
        if self.sessions is None:
            self.sessions = []
        if self.runs is None:
            self.runs = []
        if self.excluded is None:
            self.excluded = []
        if self.ignored_session_ids is None:
            self.ignored_session_ids = []


def merge_temp_paths(output_path: Path) -> tuple[Path, Path]:
    """숨김 임시 MP4와 concat 목록 파일 경로(.이름.merging.mp4, .이름.merging.txt)."""
    safe_stem = naming._truncate_bytes(output_path.stem, 220) or "merge"
    return (
        output_path.with_name(f".{safe_stem}{MERGE_TEMP_SUFFIX}"),
        output_path.with_name(f".{safe_stem}{MERGE_LIST_SUFFIX}"),
    )


def fragment_bundle_dir(output_path: Path) -> Path:
    """`<채널 폴더>/fragment/<첫 조각 이름에서 확장자 뺀 것>/`."""
    safe_stem = naming._truncate_bytes(output_path.stem, 240) or "bundle"
    return output_path.parent / FRAGMENT_DIR_NAME / safe_stem


def escape_concat_path(path: Path | str) -> str:
    """ffmpeg concat 목록 규칙에 맞게 작은따옴표를 이스케이프한다(`'` -> `'\\''`)."""
    text = str(path)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise MergeError("파일 경로에 사용할 수 없는 문자가 있습니다")
    return text.replace("'", "'\\''")


def build_concat_list(
    fragments: list[FragmentProbe],
    trims: list[FragmentTrim] | None = None,
) -> str:
    """마지막을 뺀 각 파일 뒤에 `duration` 줄을 넣고, 겹침이 있는 다음 파일에는 `inpoint <T>`를 붙인다."""
    lines: list[str] = []
    for idx, frag in enumerate(fragments):
        lines.append(f"file '{escape_concat_path(frag.path)}'")
        trim = trims[idx] if (trims is not None and idx < len(trims)) else None
        if idx > 0 and trim is not None and trim.inpoint_sec is not None:
            lines.append(f"inpoint {trim.inpoint_sec:.6f}")
        if idx < len(fragments) - 1:
            dur_str = frag.audio_duration_str or frag.video_duration_str
            base_dur = frag.audio_duration or frag.video_duration
            if not dur_str or base_dur <= 0:
                raise MergeError(f"조각의 스트림 길이를 읽을 수 없습니다: {frag.path.name}")
            # 앞 조각 자체에 inpoint가 걸려 잘렸다면 출력 길이 기여분만큼 duration에서 뺀다
            if idx > 0 and trim is not None and trim.trimmed_duration > 0:
                adj = max(0.001, base_dur - trim.trimmed_duration)
                dur_str = f"{adj:.6f}"
            lines.append(f"duration {dur_str}")
    return "\n".join(lines) + "\n"


def _parse_fps(raw: Any) -> tuple[str, float]:
    text = str(raw or "").strip()
    if not text or text == "0/0":
        return "", 0.0
    try:
        frac = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return text, 0.0
    if frac <= 0:
        return "", 0.0
    return f"{frac.numerator}/{frac.denominator}", float(frac)


def _parse_int(raw: Any) -> int | None:
    if raw is None or raw == "" or raw == "N/A":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _parse_float(raw: Any) -> tuple[str, float]:
    if raw is None or raw == "" or raw == "N/A":
        return "", 0.0
    text = str(raw).strip()
    try:
        val = float(text)
    except ValueError:
        return "", 0.0
    if val <= 0:
        return "", 0.0
    return text, val


def run_ffprobe_sync(ffprobe: str, path: Path, timeout: float = PROBE_TIMEOUT) -> dict[str, Any]:
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_entries",
        "stream=index,codec_type,codec_name,profile,width,height,r_frame_rate,avg_frame_rate,time_base,sample_rate,channels,duration,nb_frames",
        "-show_entries", "format=duration,format_name,start_time",
        "-i", str(path),
    ]
    proc = subprocess.run(
        cmd,
        env=childenv.child_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise MergeError(f"ffprobe 실행에 실패했습니다: {(proc.stderr or '').strip()[-200:]}")
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError as e:
        raise MergeError("ffprobe 출력이 올바른 JSON이 아닙니다") from e


def parse_fragment_probe(data: dict[str, Any], path: Path, session: dict[str, Any]) -> FragmentProbe:
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise MergeError(f"영상 스트림을 찾을 수 없습니다: {path.name}")
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fps_str, fps_float = _parse_fps(v.get("r_frame_rate"))
    _, avg_fps_float = _parse_fps(v.get("avg_frame_rate"))
    if not fps_str:
        fps_str, fps_float = _parse_fps(v.get("avg_frame_rate"))
    if avg_fps_float <= 0:
        avg_fps_float = fps_float
    fmt = data.get("format") or {}
    fmt_dur_str, fmt_dur = _parse_float(fmt.get("duration"))
    try:
        fmt_start = float(fmt.get("start_time")) if fmt.get("start_time") not in (None, "", "N/A") else 0.0
    except (TypeError, ValueError):
        fmt_start = 0.0
    v_dur_str, v_dur = _parse_float(v.get("duration"))
    if not v_dur_str:
        v_dur_str, v_dur = fmt_dur_str, fmt_dur
    a_dur_str, a_dur = _parse_float(a.get("duration")) if a is not None else ("", 0.0)
    if a is not None and not a_dur_str:
        a_dur_str, a_dur = fmt_dur_str, fmt_dur
    try:
        size = path.stat().st_size
    except OSError:
        size = int(session.get("bytes") or 0)
    return FragmentProbe(
        path=path,
        session=session,
        video_codec=str(v.get("codec_name") or ""),
        profile=str(v.get("profile") or ""),
        width=int(v.get("width") or 0),
        height=int(v.get("height") or 0),
        fps_str=fps_str,
        fps_float=fps_float,
        video_time_base=str(v.get("time_base") or ""),
        has_audio=a is not None,
        audio_codec=str(a.get("codec_name") or "") if a is not None else "",
        sample_rate=int(a.get("sample_rate") or 0) if a is not None else 0,
        channels=int(a.get("channels") or 0) if a is not None else 0,
        video_duration_str=v_dur_str,
        video_duration=v_dur,
        audio_duration_str=a_dur_str,
        audio_duration=a_dur,
        video_frames=_parse_int(v.get("nb_frames")),
        audio_frames=_parse_int(a.get("nb_frames")) if a is not None else None,
        size=size,
        format_start_time=fmt_start,
        avg_fps_float=avg_fps_float,
    )


def _probe_front_packets(
    ffprobe: str,
    path: Path,
    read_intervals: str,
    timeout: float = PROBE_TIMEOUT,
) -> list[tuple[str, float, str]]:
    cmd = [
        ffprobe, "-v", "error",
        "-read_intervals", read_intervals,
        "-show_entries", "packet=codec_type,pts_time,flags",
        "-of", "csv=p=0",
        str(path),
    ]
    proc = subprocess.run(
        cmd,
        env=childenv.child_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise MergeError(f"ffprobe 패킷 조회에 실패했습니다: {(proc.stderr or '').strip()[-200:]}")
    out: list[tuple[str, float, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        ctype = parts[0].strip()
        try:
            pts = float(parts[1].strip())
        except ValueError:
            continue
        flags = parts[2].strip() if len(parts) >= 3 else ""
        out.append((ctype, pts, flags))
    return out


def compute_overlap_trim(
    ffprobe: str,
    prev_frag: FragmentProbe,
    curr_frag: FragmentProbe,
    timeout: float = PROBE_TIMEOUT,
) -> FragmentTrim:
    """앞/다음 조각 PDT가 겹칠 때 다음 조각 inpoint T와 잘라 낸 패킷 수를 계산한다."""
    if _seq_joined(prev_frag.session, curr_frag.session):
        return FragmentTrim()
    t_prev_end = _effective_end_time(prev_frag)
    t_curr_start = _parse_iso(curr_frag.session.get("first_media_time"))
    if t_prev_end is None or t_curr_start is None:
        return FragmentTrim()
    overlap = (t_prev_end - t_curr_start).total_seconds()
    if overlap <= 0.0:
        return FragmentTrim()

    front_pkts = _probe_front_packets(
        ffprobe, curr_frag.path, f"%+{overlap + INPOINT_READ_PADDING_SECONDS:.3f}", timeout=timeout,
    )
    file_start = curr_frag.format_start_time
    target_rel = max(0.0, overlap - INPOINT_MARGIN_SECONDS)

    inpoint_pts: float | None = None
    for ctype, pts, flags in front_pkts:
        if ctype == "video" and "K" in flags and (pts - file_start) >= target_rel:
            inpoint_pts = pts
            break

    if inpoint_pts is None:
        raise MergeError(f"겹침 구간({overlap:.2f}초)에서 영상 키프레임을 찾지 못했습니다: {curr_frag.path.name}")

    kept_pkts = _probe_front_packets(
        ffprobe, curr_frag.path, f"{inpoint_pts:.6f}%+1.0", timeout=timeout,
    )
    first_v = next((pts for c, pts, _ in kept_pkts if c == "video"), inpoint_pts)
    first_a = next((pts for c, pts, _ in kept_pkts if c == "audio"), None) if curr_frag.has_audio else None

    trim_v = sum(1 for c, pts, _ in front_pkts if c == "video" and pts < first_v - 1e-6)
    trim_a = (
        sum(1 for c, pts, _ in front_pkts if c == "audio" and pts < first_a - 1e-6)
        if first_a is not None
        else 0
    )
    trim_dur = max(0.0, inpoint_pts - file_start)
    return FragmentTrim(
        inpoint_sec=inpoint_pts,
        overlap_sec=overlap,
        trimmed_video_packets=trim_v,
        trimmed_audio_packets=trim_a,
        trimmed_duration=trim_dur,
    )


def compute_fragments_trims(
    ffprobe: str,
    fragments: list[FragmentProbe],
    timeout: float = PROBE_TIMEOUT,
) -> list[FragmentTrim]:
    trims = [FragmentTrim()]
    for prev_frag, curr_frag in zip(fragments, fragments[1:]):
        trims.append(compute_overlap_trim(ffprobe, prev_frag, curr_frag, timeout=timeout))
    return trims


def format_mismatch_reason(fragments: list[FragmentProbe]) -> str | None:
    """모든 조각의 코덱·profile·해상도·fps·time_base·음성 코덱·rate·채널이 같은지 확인한다."""
    ref = fragments[0]
    for frag in fragments[1:]:
        if frag.video_codec != ref.video_codec:
            return f"조각의 영상 코덱이 다릅니다({ref.video_codec} / {frag.video_codec})"
        if frag.profile != ref.profile:
            return f"조각의 영상 프로파일이 다릅니다({ref.profile} / {frag.profile})"
        if (frag.width, frag.height) != (ref.width, ref.height):
            return f"조각의 해상도가 다릅니다({ref.width}x{ref.height} / {frag.width}x{frag.height})"
        if frag.fps_str != ref.fps_str:
            avg_ok = (
                frag.avg_fps_float > 0
                and ref.avg_fps_float > 0
                and abs(frag.avg_fps_float - ref.avg_fps_float) / max(frag.avg_fps_float, ref.avg_fps_float) <= 0.02
            )
            if not avg_ok:
                return f"조각의 프레임률이 다릅니다({ref.fps_str} / {frag.fps_str})"
        if frag.video_time_base != ref.video_time_base:
            return f"조각의 time_base가 다릅니다({ref.video_time_base} / {frag.video_time_base})"
        if frag.has_audio != ref.has_audio:
            return "조각의 음성 스트림 유무가 다릅니다"
        if ref.has_audio:
            if frag.audio_codec != ref.audio_codec:
                return f"조각의 음성 코덱이 다릅니다({ref.audio_codec} / {frag.audio_codec})"
            if frag.sample_rate != ref.sample_rate:
                return f"조각의 음성 샘플레이트가 다릅니다({ref.sample_rate} / {frag.sample_rate})"
            if frag.channels != ref.channels:
                return f"조각의 음성 채널 수가 다릅니다({ref.channels} / {frag.channels})"
    return None


def _is_codec_changed_before(session: dict[str, Any]) -> bool:
    if session.get("reason") == "codec_changed":
        return True
    note = session.get("note") or ""
    return "앞 파일에서 이어짐" in note and "영상 코덱이 바뀌었습니다" in note


def _is_codec_changed_after(session: dict[str, Any]) -> bool:
    if session.get("end_reason") == "codec_changed" or session.get("end_detail") == "codec_changed":
        return True
    note = session.get("note") or ""
    return "영상 코덱이 바뀌었습니다" in note and "앞 파일에서 이어짐" not in note


def _is_codec_changed(session: dict[str, Any]) -> bool:
    return _is_codec_changed_before(session) or _is_codec_changed_after(session)


def _session_order_key(session: dict[str, Any]) -> tuple[float, int]:
    t_str = session.get("first_media_time") or session.get("started_at") or ""
    try:
        ts = datetime.fromisoformat(t_str).timestamp()
    except ValueError:
        ts = 0.0
    return (ts, int(session["id"]))


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _effective_end_time(frag: FragmentProbe) -> datetime | None:
    """앞 조각의 실제 끝 시각. 비정상 종료(clean_exit=0) 세션은 영상 길이를 반영한다."""
    t_db_last = _parse_iso(frag.session.get("last_media_time"))
    if int(frag.session.get("clean_exit") or 0):
        return t_db_last
    t_first = _parse_iso(frag.session.get("first_media_time"))
    if t_first is not None and frag.video_duration > 0:
        t_probed = t_first + timedelta(seconds=frag.video_duration)
        if t_db_last is None or t_probed > t_db_last:
            return t_probed
    return t_db_last


def _seq_joined(prev: dict[str, Any], curr: dict[str, Any]) -> bool:
    """조각 번호로 이어진 자리: 한쪽이 지난 부분이고, 앞이 깨끗이 끝났고, 앞의 마지막 번호 바로 다음이 뒤의 첫 번호다.
    지난 부분의 시각은 근사값이라(구간의 첫 조각이 짧을 수 있다) 이 자리는 시각을 보지 않고 틈·겹침 0으로 잇는다."""
    last, first = prev.get("last_seq"), curr.get("first_seq")
    return (st.SOURCE_PAST in (prev.get("source"), curr.get("source")) and last is not None and first is not None
            and bool(prev.get("clean_exit")) and int(last) + 1 == int(first))


def _session_file(session: dict[str, Any]) -> Path | None:
    raw = session.get("output_path") or session.get("final_path")
    return Path(raw) if raw else None


def _is_empty_closed_session(session: dict[str, Any], path: Path | None) -> bool:
    """bytes 0 또는 finalize_status=skipped 또는 파일 없음인 종료 세션을 판별한다."""
    if not session.get("ended_at"):
        return False
    if session.get("finalize_status") in ("pending", "running", "failed"):
        return False
    if int(session.get("bytes") or 0) == 0 or session.get("finalize_status") == "skipped":
        return True
    if path is None or not path.exists():
        return True
    try:
        if not path.is_symlink() and path.is_file() and path.stat().st_size == 0:
            return True
    except OSError:
        return True
    return False


def _seam_break_between(prev: FragmentProbe, curr: FragmentProbe) -> tuple[SeamInfo | None, BreakInfo | None]:
    if _is_codec_changed_after(prev.session) or _is_codec_changed_before(curr.session):
        return None, BreakInfo(kind="hard", reason="코덱 전환으로 나뉜 구간입니다")
    mismatch = format_mismatch_reason([prev, curr])
    if mismatch:
        return None, BreakInfo(kind="hard", reason=mismatch)
    if not (prev.audio_duration_str or prev.video_duration_str):
        return None, BreakInfo(kind="hard", reason=f"조각 길이를 읽을 수 없습니다: {prev.path.name}")
    if _seq_joined(prev.session, curr.session):
        return SeamInfo(kind="ok", gap_seconds=0.0, overlap_seconds=0.0), None

    t_prev_end = _effective_end_time(prev)
    t_curr_start = _parse_iso(curr.session.get("first_media_time"))
    if t_prev_end is None or t_curr_start is None:
        return None, BreakInfo(kind="hard", reason="이음매 시각 정보가 없습니다")

    t_curr_end = _effective_end_time(curr)
    if t_curr_end is not None and t_curr_end <= t_prev_end:
        return None, BreakInfo(kind="hard", reason="다음 조각이 앞 조각 안에 완전히 들어 있습니다")

    gap = (t_curr_start - t_prev_end).total_seconds()
    if gap > AUTO_GAP_MAX_SECONDS:
        return None, BreakInfo(
            kind="gap",
            reason=f"빈틈 {gap:.1f}초로 구간이 나뉘었습니다",
            gap_seconds=gap,
            bridgeable=True,
        )
    if gap < 0:
        return SeamInfo(kind="overlap", gap_seconds=0.0, overlap_seconds=-gap), None
    return SeamInfo(kind="ok", gap_seconds=gap, overlap_seconds=0.0), None


def _build_run_segment(
    index: int,
    fragments: list[FragmentProbe],
    seams: list[SeamInfo],
    free_bytes: int,
    min_free_bytes: int,
    break_after: BreakInfo | None = None,
) -> RunSegment:
    output_path = fragments[0].path
    frag_dir = fragment_bundle_dir(output_path)
    total_bytes = sum(f.size for f in fragments)
    required_bytes = total_bytes + min_free_bytes
    enough_space = free_bytes >= required_bytes
    max_gap = max((s.gap_seconds for s in seams), default=0.0)
    max_ov = max((s.overlap_seconds for s in seams), default=0.0)

    auto_ok = len(fragments) >= 2
    auto_reason = ""
    if len(fragments) < 2:
        auto_reason = "합칠 조각이 2개 미만입니다"
    elif any(s.gap_seconds > AUTO_GAP_MAX_SECONDS for s in seams):
        auto_ok = False
        auto_reason = "이음매 빈틈이 2초를 넘어 자동으로 합치지 않습니다"
    elif any(s.overlap_seconds > AUTO_OVERLAP_MAX_SECONDS for s in seams):
        auto_ok = False
        auto_reason = f"겹침이 {int(AUTO_OVERLAP_MAX_SECONDS)}초를 넘어 수동으로만 합칠 수 있습니다"

    return RunSegment(
        index=index,
        fragments=fragments,
        sessions=[f.session for f in fragments],
        seams=seams,
        total_bytes=total_bytes,
        output_path=output_path,
        fragment_dir=frag_dir,
        enough_space=enough_space,
        free_bytes=free_bytes,
        required_bytes=required_bytes,
        max_gap_seconds=max_gap,
        max_overlap_seconds=max_ov,
        auto_eligible=auto_ok,
        auto_reason=auto_reason,
        break_after=break_after,
    )


def analyze_group(
    store: st.Store,
    ffprobe: str,
    disk_free: Callable[[Path], int] | None,
    platform: str,
    channel_id: str,
    live_id: str,
    *,
    ignore_merge_id: int | None = None,
) -> GroupAnalysis:
    """방송 묶음의 세션을 정렬해 이어진 구간(run)과 끊긴 이유를 계산한다."""
    if disk_free is None:
        disk_free = lambda p: shutil.disk_usage(p).free  # noqa: E731
    all_sessions = sorted(store.sessions_of_live(channel_id, live_id, platform), key=_session_order_key)
    settings = store.get_settings()

    merged_session_map: dict[int, dict[str, Any]] = {}
    for m in store.merges_for_live(platform, channel_id, live_id):
        if ignore_merge_id is not None and int(m["id"]) == int(ignore_merge_id):
            continue
        if m["status"] == "done" or m["status"] in st.Store.MERGE_ACTIVE_STATUSES:
            for sid in m.get("session_ids") or []:
                merged_session_map.setdefault(int(sid), m)

    ignored_ids: list[int] = []
    excluded: list[ExcludedSession] = []
    sequence_tokens: list[tuple[str, Any]] = []
    probe_paths: list[Path] = []

    for s in all_sessions:
        sid = int(s["id"])
        p = _session_file(s)
        fname = p.name if p else None
        if not s.get("ended_at"):
            ex = ExcludedSession(sid, fname, "broken", "녹화가 끝나지 않은 조각이 있습니다")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        fstat = s.get("finalize_status")
        if fstat in ("pending", "running"):
            ex = ExcludedSession(sid, fname, "broken", "마무리가 끝나지 않은 조각이 있습니다")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        if fstat == "failed":
            ex = ExcludedSession(sid, fname, "broken", "마무리에 실패한 조각이 있습니다")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        if _is_empty_closed_session(s, p):
            ignored_ids.append(sid)
            continue
        assert p is not None
        if p.is_symlink() or not p.is_file():
            ex = ExcludedSession(sid, fname, "broken", "조각 파일 형식이 올바르지 않습니다")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        if p.suffix.lower() != ".mp4":
            ex = ExcludedSession(sid, fname, "broken", "MP4 파일만 합칠 수 있습니다")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        if sid in merged_session_map:
            mrow = merged_session_map[sid]
            ex = ExcludedSession(
                sid, fname, "merged", "이미 합치기에 포함된 세션입니다",
                merge_id=int(mrow["id"]), merge_status=str(mrow["status"]),
            )
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        try:
            data = run_ffprobe_sync(ffprobe, p)
            probe = parse_fragment_probe(data, p, s)
        except (MergeError, subprocess.TimeoutExpired, OSError) as e:
            ex = ExcludedSession(sid, fname, "broken", f"파일 정보를 읽지 못했습니다: {e}")
            excluded.append(ex)
            sequence_tokens.append(("broken", ex))
            continue
        probe_paths.append(p)
        sequence_tokens.append(("usable", probe))

    free_bytes = 0
    if probe_paths:
        try:
            free_bytes = int(disk_free(probe_paths[0].parent))
        except OSError:
            free_bytes = 0

    runs: list[RunSegment] = []
    breaks_between_runs: list[BreakInfo] = []
    usable_sessions: list[dict[str, Any]] = []
    usable_fragments: list[FragmentProbe] = []
    usable_seams: list[SeamInfo | BreakInfo] = []

    cur_frags: list[FragmentProbe] = []
    cur_seams: list[SeamInfo] = []
    pending_hard_reason: str | None = None

    def flush_run(brk: BreakInfo | None) -> None:
        nonlocal cur_frags, cur_seams
        if not cur_frags:
            return
        run_obj = _build_run_segment(
            len(runs) + 1, cur_frags, cur_seams, free_bytes, settings.min_free_bytes, break_after=brk,
        )
        runs.append(run_obj)
        cur_frags = []
        cur_seams = []

    for kind, item in sequence_tokens:
        if kind == "broken":
            assert isinstance(item, ExcludedSession)
            brk = BreakInfo(kind="hard", reason=item.reason)
            if cur_frags:
                flush_run(brk)
                breaks_between_runs.append(brk)
                usable_seams.append(brk)
            else:
                pending_hard_reason = item.reason
            continue

        frag: FragmentProbe = item
        if not cur_frags:
            # 직전에 깨진 세션이 있었고 앞서 구간이 있었다면 usable_seams에 이미 hard break가 들어가 있다
            _ = pending_hard_reason
            pending_hard_reason = None
            cur_frags = [frag]
            cur_seams = []
            usable_sessions.append(frag.session)
            usable_fragments.append(frag)
            continue

        prev = cur_frags[-1]
        seam_ok, brk = _seam_break_between(prev, frag)
        if brk is not None:
            flush_run(brk)
            breaks_between_runs.append(brk)
            usable_seams.append(brk)
            cur_frags = [frag]
            cur_seams = []
        else:
            assert seam_ok is not None
            # 같은 구간 첫 조각과도 형식 일관성 보장
            run_mismatch = format_mismatch_reason([cur_frags[0], frag])
            if run_mismatch:
                hbrk = BreakInfo(kind="hard", reason=run_mismatch)
                flush_run(hbrk)
                breaks_between_runs.append(hbrk)
                usable_seams.append(hbrk)
                cur_frags = [frag]
                cur_seams = []
            else:
                cur_frags.append(frag)
                cur_seams.append(seam_ok)
                usable_seams.append(seam_ok)

        usable_sessions.append(frag.session)
        usable_fragments.append(frag)

    flush_run(None)

    return GroupAnalysis(
        runs=runs,
        excluded=excluded,
        ignored_session_ids=ignored_ids,
        breaks_between_runs=breaks_between_runs,
        sequence_tokens=sequence_tokens,
        usable_sessions=usable_sessions,
        usable_fragments=usable_fragments,
        usable_seams=usable_seams,
        free_bytes=free_bytes,
        min_free_bytes=settings.min_free_bytes,
    )


def _analysis_dicts(analysis: GroupAnalysis) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    ex_dicts = [
        {
            "session_id": e.session_id,
            "file": e.file,
            "kind": e.kind,
            "reason": e.reason,
            "merge_id": e.merge_id,
            "merge_status": e.merge_status,
        }
        for e in analysis.excluded
    ]
    return analysis.to_payload(), ex_dicts, list(analysis.ignored_session_ids)


def check_group(
    store: st.Store,
    cfg: AppConfig,
    ffprobe: str,
    disk_free: Callable[[Path], int] | None,
    platform: str,
    channel_id: str,
    live_id: str,
    *,
    session_ids: list[int] | None = None,
    allow_gaps: bool = False,
    auto: bool = False,
    ignore_merge_id: int | None = None,
) -> Eligibility:
    """구간 단위 합치기 가능 조건을 검사한다."""
    if not live_id:
        return Eligibility(False, False, "방송 ID(live_id)가 없는 녹화는 합칠 수 없습니다")

    analysis = analyze_group(
        store, ffprobe, disk_free, platform, channel_id, live_id,
        ignore_merge_id=ignore_merge_id,
    )
    runs_payload, excluded_payload, ignored_ids = _analysis_dicts(analysis)

    def _fail(reason: str, *, sessions: list[dict[str, Any]] | None = None, fragments: list[FragmentProbe] | None = None) -> Eligibility:
        return Eligibility(
            eligible=False,
            auto_eligible=False,
            reason=reason,
            sessions=sessions or [],
            fragments=fragments or [],
            free_bytes=analysis.free_bytes,
            runs=runs_payload,
            excluded=excluded_payload,
            ignored_session_ids=ignored_ids,
        )

    def _succeed(
        fragments: list[FragmentProbe],
        seams: list[SeamInfo | BreakInfo],
        has_gap: bool,
    ) -> Eligibility:
        gaps = [s.gap_seconds for s in seams]
        overlaps = [s.overlap_seconds for s in seams if isinstance(s, SeamInfo)]
        auto_ok = (not has_gap) and all(ov <= AUTO_OVERLAP_MAX_SECONDS for ov in overlaps)
        if auto and not auto_ok:
            if has_gap:
                return _fail("이음매 빈틈이 2초를 넘어 자동으로 합치지 않습니다", sessions=[f.session for f in fragments], fragments=fragments)
            return _fail(
                f"겹침이 {int(AUTO_OVERLAP_MAX_SECONDS)}초를 넘어 수동으로만 합칠 수 있습니다",
                sessions=[f.session for f in fragments], fragments=fragments,
            )
        warning = ""
        if has_gap:
            big_gap = max(s.gap_seconds for s in seams if isinstance(s, BreakInfo) and s.kind == "gap")
            warning = f"빈틈 {big_gap:.1f}초 포함"
        elif any(ov > AUTO_OVERLAP_MAX_SECONDS for ov in overlaps):
            big_ov = max(overlaps)
            warning = f"겹침 {big_ov:.1f}초 자르기 포함"
        output_path = fragments[0].path
        frag_dir = fragment_bundle_dir(output_path)
        total_bytes = sum(f.size for f in fragments)
        req_bytes = total_bytes + analysis.min_free_bytes
        enough = analysis.free_bytes >= req_bytes
        return Eligibility(
            eligible=True,
            auto_eligible=auto_ok,
            reason="",
            warning=warning,
            gaps=gaps,
            overlaps=overlaps,
            fragments=fragments,
            sessions=[f.session for f in fragments],
            output_path=output_path,
            fragment_dir=frag_dir,
            total_bytes=total_bytes,
            free_bytes=analysis.free_bytes,
            required_bytes=req_bytes,
            enough_space=enough,
            runs=runs_payload,
            excluded=excluded_payload,
            ignored_session_ids=ignored_ids,
        )

    if store.past_hold(platform, channel_id, live_id):
        return _fail(PAST_HOLD_REASON)

    # 1) 특정 session_ids가 주어진 경우: 단일 구간 또는 빈틈으로만 나뉜 인접 구간 합치기 검증
    if session_ids is not None:
        all_sessions = store.sessions_of_live(channel_id, live_id, platform)
        all_id_set = {int(s["id"]) for s in all_sessions}
        req_unique = list(dict.fromkeys(int(x) for x in session_ids))
        if not req_unique or any(sid not in all_id_set for sid in req_unique):
            return _fail("요청한 세션 가운데 없는 항목이 있습니다")

        ignored_set = set(ignored_ids)
        if any(sid in ignored_set for sid in req_unique):
            return _fail("빈 세션은 합칠 수 없습니다")

        ex_by_id = {e.session_id: e for e in analysis.excluded}
        for sid in req_unique:
            if sid in ex_by_id:
                return _fail(ex_by_id[sid].reason)

        usable_pos = {int(s["id"]): idx for idx, s in enumerate(analysis.usable_sessions)}
        if len(req_unique) < 2:
            return _fail("합칠 조각이 2개 미만입니다", sessions=[analysis.usable_sessions[usable_pos[req_unique[0]]]])

        positions = sorted(usable_pos[sid] for sid in req_unique)
        lo, hi = positions[0], positions[-1]
        if (hi - lo + 1) != len(positions):
            return _fail("가운데 조각을 건너뛰고 합칠 수 없습니다")

        picked_frags = analysis.usable_fragments[lo:hi + 1]
        span_seams = analysis.usable_seams[lo:hi]

        has_gap = False
        for sm in span_seams:
            if isinstance(sm, BreakInfo):
                if sm.kind == "hard":
                    return _fail(sm.reason, sessions=[f.session for f in picked_frags], fragments=picked_frags)
                has_gap = True

        if has_gap and not allow_gaps:
            big_gap = max(s.gap_seconds for s in span_seams if isinstance(s, BreakInfo) and s.kind == "gap")
            return _fail(
                f"빈틈 {big_gap:.1f}초가 있어 '빈틈 포함해 잇기' 확인이 필요합니다",
                sessions=[f.session for f in picked_frags], fragments=picked_frags,
            )

        mismatch = format_mismatch_reason(picked_frags)
        if mismatch:
            return _fail(mismatch, sessions=[f.session for f in picked_frags], fragments=picked_frags)

        return _succeed(picked_frags, span_seams, has_gap)

    # 2) session_ids 미지정: 구간 전체 검사 (단일/첫 합치기 가능 구간 요약 + 전체 runs 반환)
    if allow_gaps and len(analysis.runs) >= 2:
        if all(b.kind == "gap" for b in analysis.breaks_between_runs):
            all_frags = analysis.usable_fragments
            if len(all_frags) >= 2 and format_mismatch_reason(all_frags) is None:
                return _succeed(all_frags, analysis.usable_seams, True)

    candidates = [r for r in analysis.runs if r.mergeable and (not auto or r.auto_eligible)]
    if candidates:
        chosen = candidates[0]
        return _succeed(chosen.fragments, chosen.seams, False)

    # 합칠 구간이 없을 때 가장 구체적인 사유 반환
    if auto:
        for r in analysis.runs:
            if r.mergeable and r.auto_reason:
                return _fail(r.auto_reason, sessions=r.sessions, fragments=r.fragments)
    for b in analysis.breaks_between_runs:
        return _fail(b.reason)
    if analysis.excluded:
        return _fail(analysis.excluded[0].reason)
    return _fail("합칠 조각이 2개 미만입니다", sessions=analysis.usable_sessions, fragments=analysis.usable_fragments)


def verify_merged_file(
    ffprobe: str,
    merged_path: Path,
    fragments: list[FragmentProbe],
    trims: list[FragmentTrim] | None = None,
) -> dict[str, Any]:
    """결과의 영상·음성 nb_frames가 조각 합(잘라 낸 패킷 제외)과 같고 길이가 1프레임 이내인지 검사한다."""
    data = run_ffprobe_sync(ffprobe, merged_path)
    out = parse_fragment_probe(data, merged_path, {})
    ref = fragments[0]
    trim_v = sum(t.trimmed_video_packets for t in trims) if trims else 0
    trim_a = sum(t.trimmed_audio_packets for t in trims) if trims else 0
    trim_dur = sum(t.trimmed_duration for t in trims) if trims else 0.0

    expected_v_frames: int | None = None
    if all(f.video_frames is not None for f in fragments):
        expected_v_frames = sum(f.video_frames for f in fragments if f.video_frames is not None) - trim_v
    v_frames_ok = (
        expected_v_frames is not None
        and out.video_frames is not None
        and out.video_frames == expected_v_frames
    )

    expected_a_frames: int | None = None
    a_frames_ok = True
    if ref.has_audio:
        if not out.has_audio:
            a_frames_ok = False
        elif all(f.audio_frames is not None for f in fragments):
            expected_a_frames = sum(f.audio_frames for f in fragments if f.audio_frames is not None) - trim_a
            a_frames_ok = out.audio_frames is not None and out.audio_frames == expected_a_frames
        else:
            a_frames_ok = False

    if ref.has_audio:
        expected_dur = sum(f.audio_duration or f.video_duration for f in fragments) - trim_dur
        actual_dur = out.audio_duration or out.video_duration
    else:
        expected_dur = sum(f.video_duration for f in fragments) - trim_dur
        actual_dur = out.video_duration

    v_frame_sec = (1.0 / ref.fps_float) if ref.fps_float > 0 else 0.05
    a_frame_sec = (1024.0 / ref.sample_rate) if (ref.has_audio and ref.sample_rate > 0) else 0.0
    tolerance = max(v_frame_sec, a_frame_sec) + 0.002
    duration_ok = expected_dur > 0 and actual_dur > 0 and abs(actual_dur - expected_dur) <= tolerance

    passed = bool(v_frames_ok and a_frames_ok and duration_ok)
    reasons: list[str] = []
    if not v_frames_ok:
        reasons.append(f"영상 프레임 수 불일치(기대 {expected_v_frames}, 결과 {out.video_frames})")
    if not a_frames_ok:
        reasons.append(f"음성 프레임 수 불일치(기대 {expected_a_frames}, 결과 {out.audio_frames})")
    if not duration_ok:
        reasons.append(f"길이 불일치(기대 {expected_dur:.3f}초, 결과 {actual_dur:.3f}초, 허용 {tolerance:.3f}초)")

    return {
        "passed": passed,
        "reason": "; ".join(reasons),
        "video_frames": out.video_frames,
        "expected_video_frames": expected_v_frames,
        "audio_frames": out.audio_frames,
        "expected_audio_frames": expected_a_frames,
        "trimmed_video_packets": trim_v,
        "trimmed_audio_packets": trim_a,
        "duration": actual_dur,
        "expected_duration": expected_dur,
        "tolerance": tolerance,
    }


def _link_exclusive(src: Path, dst: Path) -> None:
    """dst가 이미 있으면 덮어쓰지 않고 실패한다."""
    os.link(src, dst)
    os.unlink(src)


def _same_file(a: Path, b: Path) -> bool:
    """두 경로가 심볼릭 링크가 아닌 같은 파일(dev, ino)인지 본다."""
    try:
        sa = os.lstat(a)
        sb = os.lstat(b)
    except OSError:
        return False
    return (
        not stat.S_ISLNK(sa.st_mode)
        and not stat.S_ISLNK(sb.st_mode)
        and (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
    )


def rollback_fragments(moved_map: list[dict[str, Any]], fragment_dir: Path | None = None) -> tuple[bool, str]:
    """이미 옮긴 조각을 원래 자리로 되돌린다. 같은 크기로 이미 있거나 이름이 겹치면 덮어쓰지 않고 failed."""
    with guard.reserve() as reservation:
        paths = [Path(item[key]) for item in moved_map for key in ("src", "dst")]
        if fragment_dir is not None:
            paths.append(fragment_dir)
        if paths:
            reservation.hold(*paths)
        return _rollback(moved_map, fragment_dir)


def _rollback(moved_map: list[dict[str, Any]], fragment_dir: Path | None) -> tuple[bool, str]:
    for item in moved_map:
        src = Path(item["src"])
        dst = Path(item["dst"])
        expected_size = int(item.get("size") or 0)
        src_exists = src.exists() or src.is_symlink()
        dst_exists = dst.exists() or dst.is_symlink()

        if src_exists and not dst_exists:
            if src.is_symlink() or not src.is_file():
                return False, f"원래 자리의 파일 형식이 올바르지 않습니다: {src.name}"
            if expected_size > 0 and src.stat().st_size != expected_size:
                return False, f"원래 자리의 파일 크기가 다릅니다: {src.name}"
            item["moved"] = False
            continue

        if dst_exists and not src_exists:
            if dst.is_symlink() or not dst.is_file():
                return False, f"옮겨진 조각 파일 형식이 올바르지 않습니다: {dst.name}"
            try:
                _link_exclusive(dst, src)
            except OSError as e:
                return False, f"조각을 원래 자리로 되돌리지 못했습니다({src.name}): {e.strerror or type(e).__name__}"
            item["moved"] = False
            continue

        if dst_exists and src_exists:
            try:
                s_st = os.lstat(src)
                d_st = os.lstat(dst)
            except OSError as e:
                return False, f"파일 상태를 확인할 수 없습니다({src.name}): {e.strerror or type(e).__name__}"
            if not stat.S_ISLNK(s_st.st_mode) and not stat.S_ISLNK(d_st.st_mode) and (s_st.st_dev, s_st.st_ino) == (d_st.st_dev, d_st.st_ino):
                dst.unlink()
                item["moved"] = False
                continue
            return False, f"원래 자리에 이미 다른 파일이 있어 덮어쓰지 않았습니다: {src.name}"

        # 둘 다 없으면 복구 불가
        return False, f"조각 파일을 찾을 수 없습니다: {src.name}"

    if fragment_dir is not None:
        try:
            if fragment_dir.is_dir() and not fragment_dir.is_symlink():
                fragment_dir.rmdir()
        except OSError:
            pass
    return True, ""


def _open_dir_nofollow(name: str, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(name, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(name, flags)


def delete_fragment_bundle(
    channel_dir: Path,
    target: str | Path,
    *,
    locked_paths: Callable[[], list[str]] | None = None,
) -> int:
    """`<채널 폴더>/fragment/<묶음>` 폴더만 심볼릭 링크를 따라가지 않고 안전하게 삭제한다.
    돌려주는 값: 지운 바이트 합계."""
    if not target:
        raise MergeError("삭제할 조각 폴더 경로가 비어 있습니다", 400)
    raw_str = str(target)
    if "\x00" in raw_str or "\\" in raw_str:
        raise MergeError("경로에 사용할 수 없는 문자가 있습니다", 400)

    # 절대 경로나 fragment/<묶음> 또는 <묶음> 이름 모두 허용하되, 반드시 channel_dir/fragment/<단일 묶음 폴더>여야 한다
    chan_real = Path(os.path.realpath(channel_dir))
    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        raise MergeError("경로에 '..'을 쓸 수 없습니다", 400)

    if raw_path.is_absolute():
        # channel_dir/fragment/<bundle> 형태인지 검사 (심볼릭 링크 풀기 전 문자열 기준 + 실제 위치 기준 모두 확인)
        try:
            rel_parts = raw_path.relative_to(channel_dir).parts
        except ValueError:
            try:
                rel_parts = raw_path.relative_to(chan_real).parts
            except ValueError:
                raise MergeError("fragment 폴더 밖의 경로는 삭제할 수 없습니다", 403) from None
        if len(rel_parts) != 2 or rel_parts[0] != FRAGMENT_DIR_NAME:
            raise MergeError("fragment 하위 묶음 폴더만 삭제할 수 있습니다", 403)
        bundle_name = rel_parts[1]
    else:
        parts = [p for p in raw_str.split("/") if p not in ("", ".")]
        if len(parts) == 2 and parts[0] == FRAGMENT_DIR_NAME:
            bundle_name = parts[1]
        elif len(parts) == 1:
            bundle_name = parts[0]
        else:
            raise MergeError("fragment 하위 묶음 폴더만 삭제할 수 있습니다", 403)

    if not bundle_name or bundle_name in (".", "..") or bundle_name.startswith("."):
        raise MergeError("잘못된 조각 폴더 이름입니다", 400)

    bundle = channel_dir / FRAGMENT_DIR_NAME / bundle_name
    locked_ids: set[tuple[int, int]] = set()

    def claim(busy: Busy) -> tuple[Path]:
        if locked_paths is not None:
            try:
                locked_ids.update(Locked(locked_paths()).ids)
            except Exception:
                raise MergeError("잠금 목록을 확인할 수 없어 삭제할 수 없습니다", 423) from None
        if busy(bundle):
            raise MergeError("진행 중인 작업이 있어 삭제할 수 없습니다", 423)
        return (bundle,)

    with guard.reserve() as reservation:
        reservation.choose(claim, active=False)
        return _delete_bundle(channel_dir, bundle_name, locked_ids)


def _delete_bundle(channel_dir: Path, bundle_name: str, locked_ids: set[tuple[int, int]]) -> int:
    # 심볼릭 링크를 따라가지 않고 channel_dir -> fragment -> bundle 순서로 연다
    try:
        chan_fd = _open_dir_nofollow(str(channel_dir))
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise MergeError("채널 폴더 경로가 올바르지 않습니다(심볼릭 링크)", 409) from None
        raise MergeError("채널 폴더가 없습니다", 404) from None

    frag_fd: int | None = None
    try:
        try:
            frag_fd = _open_dir_nofollow(FRAGMENT_DIR_NAME, chan_fd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise MergeError("fragment 폴더가 심볼릭 링크입니다", 409) from None
            raise MergeError("fragment 폴더가 없습니다", 404) from None

        try:
            st_bundle = os.stat(bundle_name, dir_fd=frag_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise MergeError("조각 폴더가 없습니다", 404) from None

        if stat.S_ISLNK(st_bundle.st_mode):
            raise MergeError("심볼릭 링크는 삭제할 수 없습니다", 403)
        if not stat.S_ISDIR(st_bundle.st_mode):
            raise MergeError("fragment 하위 폴더만 삭제할 수 있습니다", 403)

        # 잠금 검사
        if (st_bundle.st_dev, st_bundle.st_ino) in locked_ids:
            raise MergeError("진행 중인 작업이 있어 삭제할 수 없습니다", 423)

        # 크기 계산 및 잠긴 내부 파일 검사 (심볼릭 링크는 크기 합산만 건너뛰고 따라가지 않는다)
        bundle_fd = _open_dir_nofollow(bundle_name, frag_fd)
        total_size = 0
        try:
            with os.scandir(bundle_fd) as it:
                for entry in it:
                    est = entry.stat(follow_symlinks=False)
                    if (est.st_dev, est.st_ino) in locked_ids:
                        raise MergeError("잠긴 파일이 있어 삭제할 수 없습니다", 423)
                    if stat.S_ISREG(est.st_mode):
                        total_size += est.st_size
        finally:
            os.close(bundle_fd)

        shutil.rmtree(bundle_name, dir_fd=frag_fd)
        return total_size
    finally:
        if frag_fd is not None:
            os.close(frag_fd)
        os.close(chan_fd)


def _dir_size_and_count(bundle_dir: Path) -> tuple[int, int]:
    """심볼릭 링크를 따라가지 않고 폴더 내 일반 파일 크기 합과 개수를 구한다."""
    if bundle_dir.is_symlink() or not bundle_dir.is_dir():
        return 0, 0
    total = 0
    count = 0
    try:
        with os.scandir(bundle_dir) as it:
            for entry in it:
                try:
                    st_res = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st_res.st_mode):
                    total += st_res.st_size
                    count += 1
    except OSError:
        return 0, 0
    return total, count


class Merger:
    """나뉜 녹화 합치기 대기열과 실행기."""

    def __init__(
        self,
        cfg: AppConfig,
        store: st.Store,
        notifier: Any = None,
        *,
        disk_free: Callable[[Path], int] | None = None,
        locked_paths: Callable[[], list[str]] | None = None,
        ext_lock_targets: Callable[[], list[Path]] | None = None,
        poll_interval: float = POLL_INTERVAL,
        settle_seconds: float = AUTO_SETTLE_SECONDS,
        auto_lookback_seconds: float = AUTO_LOOKBACK_SECONDS,
        auto_check_interval: float = AUTO_CHECK_INTERVAL,
        remux_timeout: float = fin.REMUX_TIMEOUT,
        others_recording: Callable[[], bool] | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.others_recording = others_recording or (lambda: False)
        self.disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
        self._locked_paths = locked_paths or (lambda: [])
        self.ext_lock_targets = ext_lock_targets or (lambda: [])
        self.poll_interval = poll_interval
        self.settle_seconds = settle_seconds
        self.auto_lookback_seconds = auto_lookback_seconds
        self.auto_check_interval = auto_check_interval
        self.remux_timeout = remux_timeout

        self.closing = False
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._last_auto_check = -1e9
        self._last_auto_delete_check = 0.0
        self._auto_rejected: set[tuple[tuple[str, str, str], int, int]] = set()
        self._oob_logged: set[int] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self.closing = False
            self._task = asyncio.create_task(self._loop(), name="live-recorder-merge")

    async def stop(self) -> None:
        self.closing = True
        self._wake.set()
        self._kill_proc()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    def _kill_proc(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        for sig in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.send_signal(sig)
                except ProcessLookupError:
                    break

    def _all_locked_paths(self) -> list[str]:
        return list(self._locked_paths()) + [str(p) for p in self.ext_lock_targets()]

    def locked_paths(self) -> list[str]:
        """진행 중인 합치기의 조각들, 임시 mp4, 목록 파일, 최종 이름, fragment/<묶음>/ 폴더."""
        out: list[str] = []
        for row in self.store.active_merges():
            out_path = Path(row["output_path"])
            tmp_path, list_path = merge_temp_paths(out_path)
            frag_dir = Path(row["fragment_dir"])
            out.extend([str(out_path), str(tmp_path), str(list_path), str(frag_dir)])
            for sid in row.get("session_ids") or []:
                s = self.store.get_session(int(sid))
                if s:
                    p = _session_file(s)
                    if p:
                        out.append(str(p))
            for item in row.get("moved_map") or []:
                if item.get("src"):
                    out.append(str(item["src"]))
                if item.get("dst"):
                    out.append(str(item["dst"]))
            if not guard.checking and frag_dir.is_dir() and not frag_dir.is_symlink():
                try:
                    for entry in frag_dir.iterdir():
                        out.append(str(entry))
                except OSError:
                    pass
        return out

    def recover(self) -> None:
        """기동 시 끝나지 않은 merges 행을 복구한다."""
        for row in self.store.active_merges():
            mid = int(row["id"])
            out_path = Path(row["output_path"])
            if (problem := _merge_path_problem(self.cfg.record_root, row)) is not None:
                self._oob_logged.add(mid)
                log.warning("합본 경로가 허용 범위 밖이라 복구에서 건너뛴다 merge=%s (%s)", mid, problem,
                            extra={"event": "output_dir_outside", "merge_id": mid, "platform": row["platform"]})
                continue
            tmp_path, list_path = merge_temp_paths(out_path)
            frag_dir = Path(row["fragment_dir"])
            moved_map = row.get("moved_map") or []
            verify_res = row.get("verify_result")

            # 5단계 link 후 unlink 전에 멈춘 경우: tmp와 out이 같은 inode로 남는다
            if tmp_path.exists() and out_path.exists() and _same_file(tmp_path, out_path):
                tmp_path.unlink(missing_ok=True)

            # 최종 이름 바꾸기 뒤에 멈췄는지 판단
            all_moved = bool(moved_map) and all(Path(m["dst"]).exists() for m in moved_map)
            after_rename = bool(row.get("output_renamed")) or (
                not tmp_path.exists() and out_path.exists() and all_moved and isinstance(verify_res, dict)
            )
            if after_rename:
                list_path.unlink(missing_ok=True)
                if isinstance(verify_res, dict) and verify_res.get("passed") and out_path.is_file():
                    self.store.update_merge(
                        mid,
                        status="done",
                        output_renamed=1,
                        bytes=out_path.stat().st_size,
                        media_seconds=verify_res.get("duration"),
                        progress=1.0,
                        ended_at=row.get("ended_at") or st.now_iso(),
                        detail=row.get("detail") or "합치기 완료",
                    )
                    log.info("합치기 최종 이름 변경 후 중단된 작업을 완료 처리했다 merge=%s", mid,
                             extra={"event": "merge_recovered_done", "merge_id": mid})
                else:
                    self.store.update_merge(
                        mid,
                        status="failed",
                        ended_at=st.now_iso(),
                        detail="재시작 복구 중 검증 결과를 확인할 수 없습니다",
                    )
                continue

            # 최종 이름 바꾸기 전에 멈춤: 임시 파일 삭제 + 옮긴 조각 되돌리기 + 다시 큐에 넣기
            tmp_path.unlink(missing_ok=True)
            list_path.unlink(missing_ok=True)
            if moved_map:
                ok, reason = rollback_fragments(moved_map, frag_dir)
                if not ok:
                    self.store.update_merge(
                        mid,
                        status="failed",
                        moved_map=moved_map,
                        ended_at=st.now_iso(),
                        detail=f"재시작 복구 실패: {reason}",
                    )
                    log.error("합치기 재시작 복구 실패 merge=%s: %s", mid, reason,
                              extra={"event": "merge_recover_failed", "merge_id": mid})
                    continue

            self.store.update_merge(
                mid,
                status="queued",
                moved_map=None,
                verify_result=None,
                output_renamed=0,
                progress=0.0,
                detail="서버 재시작 후 대기열에 다시 넣었습니다",
            )
            log.info("합치기 작업을 재시작 후 다시 대기열에 넣었다 merge=%s", mid,
                     extra={"event": "merge_requeued", "merge_id": mid})

    def _recording_busy_reason(self, row: dict[str, Any] | None = None) -> str:
        """저장소 기준 녹화·마무리 진행 여부(merge_pause_mode: global|channel|none)."""
        settings = self.store.get_settings()
        mode = getattr(settings, "merge_pause_mode", "global")
        if mode == "none":
            return ""
        open_sess = self.store.open_sessions()
        unfin_sess = self.store.unfinalized_sessions()
        if mode == "channel":
            if row is None:
                return ""
            platform = row.get("platform")
            channel_id = row.get("channel_id")
            for s in open_sess + unfin_sess:
                if s.get("platform") == platform and s.get("channel_id") == channel_id:
                    return "같은 채널 녹화·마무리 중이라 일시정지"
            return ""
        if open_sess or unfin_sess:
            return "녹화 중이라 일시정지"
        if self.others_recording():
            return "다른 플랫폼이 녹화 중이라 일시정지"
        return ""

    def _reencode_locked_fragments(self, session_ids: list[int]) -> bool:
        """조각 중 하나라도 끝나지 않은 후처리 작업의 원본인지 확인한다."""
        targets = self.ext_lock_targets()
        if not targets:
            return False
        target_reals: set[str] = set()
        target_ids: set[tuple[int, int]] = set()
        for t in targets:
            p = Path(t)
            target_reals.add(os.path.realpath(p))
            try:
                st_res = os.lstat(p)
                target_ids.add((st_res.st_dev, st_res.st_ino))
            except OSError:
                pass
        for sid in session_ids:
            s = self.store.get_session(int(sid))
            if not s:
                continue
            p = _session_file(s)
            if p is None:
                continue
            if os.path.realpath(p) in target_reals:
                return True
            try:
                st_res = os.lstat(p)
                if (st_res.st_dev, st_res.st_ino) in target_ids:
                    return True
            except OSError:
                pass
        return False

    def enqueue(
        self,
        platform: str,
        channel_id: str,
        live_id: str,
        *,
        session_ids: list[int] | None = None,
        allow_gaps: bool = False,
        auto: bool = False,
    ) -> dict[str, Any]:
        """조건 검사 후 합치기 대기열에 추가한다."""
        if self.store.past_hold(platform, channel_id, live_id):
            raise _PathConflict(PAST_HOLD_REASON, 409)
        if scope.platform() is not None:
            ch = self.store.get_channel(channel_id, platform)
            if ch is not None and (problem := st.output_dir_problem(self.cfg.record_root, ch.output_dir)) is not None:
                raise MergeError(problem, 400)
            for s in self.store.sessions_of_live(channel_id, live_id, platform):
                if session_ids is not None and int(s["id"]) not in {int(x) for x in session_ids}:
                    continue
                if (problem := fin.session_output_problem(self.cfg.record_root, s)) is not None:
                    raise MergeError(problem, 400)
        existing = self.store.merges_for_live(platform, channel_id, live_id)
        if session_ids is not None:
            req_set = {int(x) for x in session_ids}
            for m in existing:
                m_set = {int(x) for x in (m.get("session_ids") or [])}
                if m_set & req_set:
                    if m["status"] in st.Store.MERGE_ACTIVE_STATUSES:
                        raise MergeError("이미 합치기 작업이 진행 중인 세션이 있습니다", 409)
                    if m["status"] == "done":
                        raise MergeError("이미 합치기를 마친 세션이 포함되어 있습니다", 409)

        def inputs(busy: Busy) -> list[Path]:
            rows = self.store.sessions_of_live(channel_id, live_id, platform)
            paths = [p for s in rows if (session_ids is None or int(s["id"]) in req_set)
                     and (p := _session_file(s)) is not None]
            # 검사에 오래 걸리는 도구를 부르기 전에 기존 조각부터 잡는다.
            if any(busy(p) for p in paths):
                raise _PathConflict("이미 합치기 작업이 진행 중인 세션이 있습니다", 409)
            return paths

        with guard.reserve() as reservation:
            reservation.choose(inputs, active=False)
            elig = check_group(
                self.store, self.cfg, self.cfg.ffprobe, self.disk_free,
                platform, channel_id, live_id, session_ids=session_ids, allow_gaps=allow_gaps, auto=auto,
            )
            if elig.reason == PAST_HOLD_REASON:  # 검사하는 사이에 지난 부분 받기가 시작됐다
                raise _PathConflict(PAST_HOLD_REASON, 409)
            if not elig.eligible:
                status = 409 if "이미 합치기" in elig.reason else 400
                raise MergeError(elig.reason, status)
            assert elig.output_path is not None and elig.fragment_dir is not None

            sids = [int(s["id"]) for s in elig.sessions]
            sid_set = set(sids)
            for m in existing:
                m_set = {int(x) for x in (m.get("session_ids") or [])}
                if m_set & sid_set:
                    if m["status"] in st.Store.MERGE_ACTIVE_STATUSES:
                        raise MergeError("이미 합치기 작업이 진행 중인 세션이 있습니다", 409)
                    if m["status"] == "done":
                        raise MergeError("이미 합치기를 마친 세션이 포함되어 있습니다", 409)


            def outputs(busy: Busy) -> tuple[Path, ...]:
                assert elig.output_path and elig.fragment_dir
                for frag in elig.fragments:
                    if not frag.path.is_file() or frag.path.stat().st_size != frag.size:
                        raise _PathConflict("조각 파일이 바뀌었습니다", 409)
                folder = fin.free_name(elig.fragment_dir, busy)
                return folder, elig.output_path, *merge_temp_paths(elig.output_path), *(f.path for f in elig.fragments)

            frag_dir = reservation.choose(outputs)
            mid = self.store.create_merge(
                platform=platform,
                channel_id=channel_id,
                live_id=live_id,
                session_ids=sids,
                output_path=str(elig.output_path),
                fragment_dir=str(frag_dir),
                status="queued",
                detail=elig.warning,
                auto=1 if auto else 0,
                allow_gaps=int(allow_gaps),
                source_bytes=elig.total_bytes,
                progress=0.0,
            )
        self.wake()
        row = self.store.get_merge(mid)
        assert row is not None
        return row

    async def _loop(self) -> None:
        while not self.closing:
            try:
                await asyncio.to_thread(self._maybe_auto_merge)
                await asyncio.to_thread(self._maybe_auto_delete_fragments)
                nxt = await asyncio.to_thread(self._pick_next_ready)
                if nxt is not None:
                    await self._run_one(nxt)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("합치기 작업 루프 오류", extra={"event": "merge_loop_error"})

            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass

    def _pick_next_ready(self) -> dict[str, Any] | None:
        active = self.store.active_merges()
        if not active:
            return None
        row = None
        for cand in active:
            mid = int(cand["id"])
            if (problem := _merge_path_problem(self.cfg.record_root, cand)) is not None:
                if mid not in self._oob_logged:
                    self._oob_logged.add(mid)
                    log.warning("합본 경로가 허용 범위 밖이라 실행에서 건너뛴다 merge=%s (%s)", mid, problem,
                                extra={"event": "output_dir_outside", "merge_id": mid, "platform": cand["platform"]})
                continue
            if self.store.past_hold(cand["platform"], cand["channel_id"], cand["live_id"]):
                # 이 방송만 미룬다. 다른 방송의 합치기는 이어서 고른다
                if cand["status"] != "waiting" or cand.get("detail") != PAST_HOLD_WAIT:
                    self.store.update_merge(mid, status="waiting", detail=PAST_HOLD_WAIT)
                continue
            row = cand
            break
        if row is None:
            return None
        mid = int(row["id"])
        busy_reason = self._recording_busy_reason(row)
        if busy_reason:
            wait_msg = (
                "같은 채널 녹화·마무리 중이라 기다립니다"
                if "같은 채널" in busy_reason
                else "녹화·마무리 중이라 기다립니다"
            )
            if row["status"] != "waiting" or row.get("detail") != wait_msg:
                self.store.update_merge(mid, status="waiting", detail=wait_msg)
            return None
        if self._reencode_locked_fragments(row["session_ids"]):
            if row["status"] != "waiting" or row.get("detail") != "후처리 작업 중이라 기다립니다":
                self.store.update_merge(mid, status="waiting", detail="후처리 작업 중이라 기다립니다")
            return None
        return row

    def _maybe_auto_merge(self) -> None:
        settings = self.store.get_settings()
        if not settings.merge_auto:
            return
        now_mono = time.monotonic()
        if now_mono - self._last_auto_check < self.auto_check_interval:
            return
        self._last_auto_check = now_mono
        self._maybe_auto_enqueue(settings)

    def _maybe_auto_enqueue(self, settings: Settings | None = None, *, now: datetime | None = None) -> None:
        if settings is None:
            settings = self.store.get_settings()
        if not settings.merge_auto:
            return
        now_dt = now or datetime.now(timezone.utc)
        since_iso = (now_dt - timedelta(seconds=self.auto_lookback_seconds + 3600.0)).isoformat(timespec="milliseconds")
        for platform, channel_id, live_id in self.store.list_all_ended_live_groups(since_iso=since_iso):
            if scope.platform() is not None:
                ch = self.store.get_channel(channel_id, platform)
                if ch is not None and st.output_dir_problem(self.cfg.record_root, ch.output_dir) is not None:
                    continue
            if self.store.past_hold(platform, channel_id, live_id):
                continue  # 거절로 기억하지 않고 다음 검사에서 다시 본다
            existing = self.store.merges_for_live(platform, channel_id, live_id)
            attempted_sids = {int(sid) for m in existing for sid in (m.get("session_ids") or [])}

            sessions = self.store.sessions_of_live(channel_id, live_id, platform)
            if not sessions:
                continue
            # 열린/마무리 중인 세션이 하나라도 있으면 아직 녹화가 진행 중이거나 정리 중이므로 기다린다
            if any(not s.get("ended_at") or s.get("finalize_status") in ("pending", "running") for s in sessions):
                continue

            non_empty_ended = [
                s for s in sessions
                if not _is_empty_closed_session(s, _session_file(s))
            ]
            if len(non_empty_ended) < 2:
                continue
            end_times = [_parse_iso(s.get("ended_at")) for s in non_empty_ended]
            if any(t is None for t in end_times):
                continue
            last_end = max(t for t in end_times if t is not None)
            age = (now_dt - last_end).total_seconds()
            if age < self.settle_seconds or age > self.auto_lookback_seconds:
                continue

            cache_key = ((platform, channel_id, live_id), len(sessions), max(int(s["id"]) for s in sessions))
            if cache_key in self._auto_rejected:
                continue
            # 같은 채널에 같은 live_id로 새 녹화가 대기/진행 중이면 건너뛴다
            state = self.store.get_state(channel_id, platform)
            if state.get("live_id") == live_id and state.get("state") in (st.RECORDING, st.FINALIZING):
                continue

            analysis = analyze_group(self.store, self.cfg.ffprobe, self.disk_free, platform, channel_id, live_id)
            queued_any = False
            retry = False
            for run in analysis.runs:
                if not run.mergeable or not run.auto_eligible:
                    continue
                if set(run.session_ids) & attempted_sids:
                    continue
                try:
                    self.enqueue(platform, channel_id, live_id, session_ids=run.session_ids, auto=True)
                    queued_any = True
                    log.info("자동 합치기를 대기열에 넣었다: %s %s (%s)", channel_id, live_id, run.session_ids,
                             extra={"event": "merge_auto_enqueued", "channel_id": channel_id, "platform": platform})
                except _PathConflict:
                    retry = True
                except MergeError:
                    pass
            if not queued_any and not retry:
                if len(self._auto_rejected) > 5000:
                    self._auto_rejected.clear()
                self._auto_rejected.add(cache_key)

    def _maybe_auto_delete_fragments(self) -> None:
        now_mono = time.monotonic()
        if now_mono - self._last_auto_delete_check < min(AUTO_DELETE_CHECK_INTERVAL, max(1.0, self.poll_interval * 10)):
            return
        self._last_auto_delete_check = now_mono
        settings = self.store.get_settings()
        if not settings.merge_fragment_auto_delete:
            return
        self.run_auto_delete_fragments(settings)

    def run_auto_delete_fragments(self, settings: Settings | None = None, *, now: datetime | None = None) -> int:
        """보관 기간이 지난 조각 폴더를 자동으로 삭제한다."""
        if settings is None:
            settings = self.store.get_settings()
        if not settings.merge_fragment_auto_delete or settings.merge_fragment_delete_days <= 0:
            return 0  # 0일은 무제한 보관
        now_dt = now or datetime.now(timezone.utc)
        cutoff_sec = settings.merge_fragment_delete_days * 86400
        deleted = 0
        for row in self.store.fragment_merges():
            ended = _parse_iso(row.get("ended_at"))
            if ended is None or (now_dt - ended).total_seconds() < cutoff_sec:
                continue
            if self.store.past_hold(row["platform"], row["channel_id"], row["live_id"]):
                continue
            out_path = Path(row["output_path"])
            ch = self.store.get_channel(row["channel_id"], row["platform"])
            if _merge_path_problem(self.cfg.record_root, row, ch.output_dir if ch else None) is not None:
                continue
            verify_res = row.get("verify_result") or {}
            if not out_path.is_file() or not verify_res.get("passed"):
                continue
            channel_dir = Path(ch.output_dir) if ch else out_path.parent
            frag_dir = Path(row["fragment_dir"])
            if not frag_dir.exists() and not frag_dir.is_symlink():
                self.store.update_merge(row["id"], fragments_deleted_at=st.now_iso())
                continue
            try:
                delete_fragment_bundle(channel_dir, frag_dir, locked_paths=self._all_locked_paths)
            except MergeError as e:
                log.warning("조각 자동 삭제 건너뜀 merge=%s: %s", row["id"], e.message,
                            extra={"event": "merge_auto_delete_skipped", "merge_id": row["id"]})
                continue
            self.store.update_merge(row["id"], fragments_deleted_at=st.now_iso())
            deleted += 1
            log.info("조각 폴더를 자동 삭제했다 merge=%s", row["id"],
                     extra={"event": "merge_auto_deleted", "merge_id": row["id"]})
        return deleted

    def _notify(self, kind: str, channel_id: str, platform: str, reason: str, output_name: str) -> None:
        if self.notifier is None:
            return
        try:
            settings = self.store.get_settings()
            ch = self.store.get_channel(channel_id, platform)
            self.notifier.notify(settings, kind, channel_id, ch.name if ch else channel_id, reason, output_name)
        except Exception:  # noqa: BLE001
            pass

    async def _run_one(self, row: dict[str, Any]) -> None:
        async with guard.reserve() as reservation:
            await self._execute(row, reservation)

    async def _execute(self, row: dict[str, Any], reservation: Reservation) -> None:
        mid = int(row["id"])
        platform = row["platform"]
        channel_id = row["channel_id"]
        live_id = row["live_id"]
        # 동의는 따로 저장한다. detail은 기다리는 동안 대기 문구로 덮인다. 열이 없던 때의 줄만 글로 본다
        agreed = row.get("allow_gaps")
        allow_gaps = bool(agreed) if agreed is not None else "빈틈" in str(row.get("detail") or "")

        elig = await asyncio.to_thread(
            check_group,
            self.store, self.cfg, self.cfg.ffprobe, self.disk_free,
            platform, channel_id, live_id, session_ids=row["session_ids"], allow_gaps=allow_gaps, auto=False,
            ignore_merge_id=mid,
        )
        if elig.reason == PAST_HOLD_REASON:  # 대기열에 든 뒤 지난 부분 받기가 시작됐다. 실패가 아니라 다시 기다린다
            await asyncio.to_thread(self.store.update_merge, mid, status="waiting", detail=PAST_HOLD_WAIT)
            return
        warning_note = elig.warning or ""
        if not elig.eligible:
            await asyncio.to_thread(
                self.store.update_merge, mid, status="failed", detail=elig.reason, ended_at=st.now_iso(),
            )
            self._notify("merge_failed", channel_id, platform, elig.reason, Path(row["output_path"]).name)
            return

        assert elig.output_path is not None
        out_path = elig.output_path

        def outputs(busy: Busy) -> tuple[Path, ...]:
            others = {Path(r["fragment_dir"]) for r in self.store.active_merges() if r["id"] != mid}
            folder = fin.free_name(Path(row["fragment_dir"]), lambda p: p in others or busy(p))
            return (folder, out_path, *merge_temp_paths(out_path), *(f.path for f in elig.fragments),
                    *(folder / f.path.name for f in elig.fragments))

        frag_dir = await asyncio.to_thread(reservation.choose, outputs, active=False)
        if str(frag_dir) != row["fragment_dir"] or str(out_path) != row["output_path"]:
            await asyncio.to_thread(self.store.update_merge, mid, fragment_dir=str(frag_dir), output_path=str(out_path))

        # 1. 여유 공간 확인
        if not elig.enough_space:
            msg = (f"여유 공간이 부족합니다(필요 {elig.required_bytes // 1024**2} MiB, "
                   f"여유 {elig.free_bytes // 1024**2} MiB)")
            await asyncio.to_thread(
                self.store.update_merge, mid, status="failed", detail=msg, ended_at=st.now_iso(),
            )
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        # 2. 숨김 임시 파일·concat 목록 준비 및 ffmpeg 실행 (겹침 inpoint 포함)
        tmp_path, list_path = merge_temp_paths(out_path)
        await asyncio.to_thread(tmp_path.unlink, True)
        await asyncio.to_thread(list_path.unlink, True)
        try:
            trims = await asyncio.to_thread(compute_fragments_trims, self.cfg.ffprobe, elig.fragments)
            list_text = build_concat_list(elig.fragments, trims=trims)
            await asyncio.to_thread(list_path.write_text, list_text, "utf-8")
        except (MergeError, subprocess.TimeoutExpired, OSError) as e:
            msg = f"목록 파일을 만들지 못했습니다: {e}"
            await asyncio.to_thread(list_path.unlink, True)
            await asyncio.to_thread(self.store.update_merge, mid, status="failed", detail=msg, ended_at=st.now_iso())
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        await asyncio.to_thread(
            self.store.update_merge,
            mid,
            status="running",
            started_at=row.get("started_at") or st.now_iso(),
            source_bytes=elig.total_bytes,
            progress=0.0,
            detail=warning_note,
        )

        settings = await asyncio.to_thread(self.store.get_settings)
        cmd = [
            self.cfg.ffmpeg,
            "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-n",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", "-f", "mp4",
            str(tmp_path),
        ]
        if settings.finalize_low_priority:
            cmd = lowprio.wrap(cmd)

        total_dur = sum(
            max(0.0, (f.audio_duration or f.video_duration) - t.trimmed_duration)
            for f, t in zip(elig.fragments, trims)
        )
        timeout_limit = max(self.remux_timeout, fin.scaled_timeout(elig.total_bytes, 3600.0, fin.REMUX_PER_GIB))
        rc, err = await self._run_ffmpeg_with_hold(mid, cmd, total_dur, timeout_limit, warning_note, row=row)

        if self.closing:
            await asyncio.to_thread(tmp_path.unlink, True)
            await asyncio.to_thread(list_path.unlink, True)
            return

        if rc != 0 or not tmp_path.exists():
            await asyncio.to_thread(tmp_path.unlink, True)
            await asyncio.to_thread(list_path.unlink, True)
            msg = f"ffmpeg 합치기 실패 rc={rc}: {err.strip()[-200:]}" if err.strip() else f"ffmpeg 합치기 실패 rc={rc}"
            await asyncio.to_thread(self.store.update_merge, mid, status="failed", detail=msg, ended_at=st.now_iso())
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        # 3. 검증
        await asyncio.to_thread(self.store.update_merge, mid, status="verifying", progress=0.99, detail="합본 검증 중")
        try:
            verify_res = await asyncio.to_thread(verify_merged_file, self.cfg.ffprobe, tmp_path, elig.fragments, trims=trims)
        except (MergeError, subprocess.TimeoutExpired, OSError) as e:
            verify_res = {"passed": False, "reason": str(e)}

        await asyncio.to_thread(self.store.update_merge, mid, verify_result=verify_res)
        if not verify_res.get("passed"):
            await asyncio.to_thread(tmp_path.unlink, True)
            await asyncio.to_thread(list_path.unlink, True)
            msg = f"합본 검증 실패: {verify_res.get('reason') or '알 수 없는 오류'}"
            await asyncio.to_thread(self.store.update_merge, mid, status="failed", detail=msg, ended_at=st.now_iso())
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        # 4. 조각을 fragment/<묶음>/으로 이동
        moved_map = [
            {
                "session_id": int(frag.session["id"]),
                "src": str(frag.path),
                "dst": str(frag_dir / frag.path.name),
                "size": frag.size,
                "moved": False,
            }
            for frag in elig.fragments
        ]
        await asyncio.to_thread(
            self.store.update_merge, mid, status="moving", moved_map=moved_map, detail="조각 파일을 옮기는 중",
        )
        try:
            await asyncio.to_thread(frag_dir.mkdir, parents=True, exist_ok=True)
            for item in moved_map:
                await asyncio.to_thread(_link_exclusive, Path(item["src"]), Path(item["dst"]))
                item["moved"] = True
                await asyncio.to_thread(self.store.update_merge, mid, moved_map=moved_map)
        except OSError as e:
            ok_rb, rb_err = await asyncio.to_thread(rollback_fragments, moved_map, frag_dir)
            await asyncio.to_thread(tmp_path.unlink, True)
            await asyncio.to_thread(list_path.unlink, True)
            if ok_rb:
                msg = f"조각을 옮기지 못해 원래 자리로 되돌렸습니다: {e.strerror or type(e).__name__}"
                await asyncio.to_thread(
                    self.store.update_merge, mid, status="rolled_back", moved_map=moved_map, detail=msg, ended_at=st.now_iso(),
                )
            else:
                msg = f"조각을 옮기지 못했고 되돌리기도 실패했습니다: {rb_err}"
                await asyncio.to_thread(
                    self.store.update_merge, mid, status="failed", moved_map=moved_map, detail=msg, ended_at=st.now_iso(),
                )
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        # 5. 임시 파일을 첫 조각의 원래 이름으로 바꾸기
        try:
            await asyncio.to_thread(_link_exclusive, tmp_path, out_path)
        except OSError as e:
            ok_rb, rb_err = await asyncio.to_thread(rollback_fragments, moved_map, frag_dir)
            await asyncio.to_thread(tmp_path.unlink, True)
            await asyncio.to_thread(list_path.unlink, True)
            if ok_rb:
                msg = f"최종 파일 이름을 바꾸지 못해 되돌렸습니다: {e.strerror or type(e).__name__}"
                await asyncio.to_thread(
                    self.store.update_merge, mid, status="rolled_back", moved_map=moved_map, detail=msg, ended_at=st.now_iso(),
                )
            else:
                msg = f"최종 파일 이름을 바꾸지 못했고 되돌리기도 실패했습니다: {rb_err}"
                await asyncio.to_thread(
                    self.store.update_merge, mid, status="failed", moved_map=moved_map, detail=msg, ended_at=st.now_iso(),
                )
            self._notify("merge_failed", channel_id, platform, msg, out_path.name)
            return

        # 완료 (finalize_ended 사건을 내지 않는다)
        await asyncio.to_thread(list_path.unlink, True)
        final_bytes = out_path.stat().st_size
        done_detail = f"합치기 완료 ({warning_note})" if warning_note else "합치기 완료"
        await asyncio.to_thread(
            self.store.update_merge,
            mid,
            output_renamed=1,
            status="done",
            bytes=final_bytes,
            media_seconds=verify_res.get("duration"),
            progress=1.0,
            ended_at=st.now_iso(),
            detail=done_detail,
        )
        log.info("나뉜 녹화 합치기 완료 merge=%s %s (%d bytes)", mid, out_path.name, final_bytes,
                 extra={"event": "merge_done", "merge_id": mid, "channel_id": channel_id, "platform": platform})
        self._notify("merge_done", channel_id, platform, done_detail, out_path.name)

    async def _run_ffmpeg_with_hold(
        self,
        merge_id: int,
        cmd: list[str],
        total_dur: float,
        timeout_limit: float,
        base_detail: str,
        row: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        """ffmpeg를 실행하며 녹화·마무리 중이면 SIGSTOP으로 일시정지하고, 멈춘 시간은 시간 한도에서 뺀다."""
        merge_row = row if row is not None else await asyncio.to_thread(self.store.get_merge, merge_id)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=childenv.child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._proc = proc
        paused = False
        active_elapsed = 0.0
        last_tick = time.monotonic()
        last_progress_save = 0.0
        progress = 0.0
        stderr_chunks: list[bytes] = []

        async def read_stderr() -> None:
            assert proc.stderr
            while True:
                chunk = await proc.stderr.read(65536)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        async def read_stdout() -> None:
            nonlocal progress, last_progress_save
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                k, _, v = line.partition("=")
                if k == "out_time_us" and v.isdigit() and total_dur > 0:
                    done = int(v) / 1e6
                    progress = round(min(0.99, max(0.0, done / total_dur)), 4)
                    now = time.monotonic()
                    if now - last_progress_save >= 1.0:
                        last_progress_save = now
                        await asyncio.to_thread(self.store.update_merge, merge_id, progress=progress)

        err_task = asyncio.create_task(read_stderr())
        out_task = asyncio.create_task(read_stdout())
        wait_task = asyncio.create_task(proc.wait())

        try:
            while not wait_task.done():
                now = time.monotonic()
                dt = max(0.0, now - last_tick)
                last_tick = now
                if not paused:
                    active_elapsed += dt

                if active_elapsed >= timeout_limit:
                    self._kill_proc()
                    await asyncio.gather(wait_task, err_task, out_task, return_exceptions=True)
                    return -1, "시간 초과"

                hold = await asyncio.to_thread(self._recording_busy_reason, merge_row)
                if hold and not paused:
                    for sig in (signal.SIGSTOP,):
                        try:
                            os.killpg(proc.pid, sig)
                        except (ProcessLookupError, PermissionError):
                            try:
                                proc.send_signal(sig)
                            except ProcessLookupError:
                                pass
                    paused = True
                    await asyncio.to_thread(
                        self.store.update_merge, merge_id, status="paused", detail=hold, progress=progress,
                    )
                elif not hold and paused:
                    try:
                        os.killpg(proc.pid, signal.SIGCONT)
                    except (ProcessLookupError, PermissionError):
                        try:
                            proc.send_signal(signal.SIGCONT)
                        except ProcessLookupError:
                            pass
                    paused = False
                    await asyncio.to_thread(
                        self.store.update_merge, merge_id, status="running", detail=base_detail, progress=progress,
                    )

                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), timeout=self.poll_interval)
                except asyncio.TimeoutError:
                    pass

            await asyncio.gather(err_task, out_task, return_exceptions=True)
            err_text = b"".join(stderr_chunks).decode("utf-8", "replace")
            filtered_err = []
            for line in err_text.splitlines(keepends=True):
                if line.startswith(lowprio.WARNING_PREFIX):
                    log.warning("합치기 우선순위를 낮추지 못했다: %s",
                                line[len(lowprio.WARNING_PREFIX):].strip()[:200], extra={"event": "lowprio_failed"})
                else:
                    filtered_err.append(line)
            return proc.returncode if proc.returncode is not None else -1, "".join(filtered_err)
        except asyncio.CancelledError:
            self._kill_proc()
            await asyncio.gather(wait_task, err_task, out_task, return_exceptions=True)
            raise
        finally:
            self._proc = None

    def _recorded_bundle_eligible(self, row: dict[str, Any]) -> bool:
        """'합친 기록이 있는 조각만'(merged) 범위 자격: status=done, 검증 통과, 합본 파일 존재."""
        if row.get("status") != "done" or row.get("fragments_deleted_at"):
            return False
        verify_res = row.get("verify_result") or {}
        if not verify_res.get("passed"):
            return False
        return Path(row["output_path"]).is_file()

    def _channel_dirs_indexed(self) -> list[tuple[int, Any, Path]]:
        out = []
        own = scope.platform()
        for idx, ch in enumerate(self.store.list_channels(), 1):
            if own and st.output_dir_problem(self.cfg.record_root, ch.output_dir) is not None:
                continue
            out.append((idx, ch, Path(ch.output_dir)))
        return out

    def list_fragment_bundles(self, scope: str = "merged") -> list[dict[str, Any]]:
        """정리할 수 있는 조각 묶음 목록. scope='merged'|'all'."""
        if scope not in ("merged", "all"):
            raise MergeError("정리 범위는 merged 또는 all이어야 합니다", 400)
        try:
            from .. import files

            locked_ids = files.identity_set(self._all_locked_paths())
        except Exception:  # noqa: BLE001
            locked_ids = set()

        def is_locked_dir(path: Path) -> bool:
            try:
                st_res = os.lstat(path)
                if (st_res.st_dev, st_res.st_ino) in locked_ids:
                    return True
                if stat.S_ISDIR(st_res.st_mode) and locked_ids:
                    with os.scandir(path) as it:
                        for entry in it:
                            try:
                                est = entry.stat(follow_symlinks=False)
                                if (est.st_dev, est.st_ino) in locked_ids:
                                    return True
                            except OSError:
                                pass
                return False
            except OSError:
                return False

        out: list[dict[str, Any]] = []
        seen_real: set[str] = set()
        for row in self.store.fragment_merges():
            frag_dir = Path(row["fragment_dir"])
            if not frag_dir.exists() and not frag_dir.is_symlink():
                continue
            try:
                seen_real.add(os.path.realpath(frag_dir))
            except OSError:
                pass
            eligible_merged = self._recorded_bundle_eligible(row)
            if scope == "merged" and not eligible_merged:
                continue
            size, count = _dir_size_and_count(frag_dir)
            ch = self.store.get_channel(row["channel_id"], row["platform"])
            first_sess = self.store.get_session(int(row["session_ids"][0])) if row.get("session_ids") else None
            out_path = Path(row["output_path"])
            verify_res = row.get("verify_result") or {}
            out.append({
                "id": row["id"],
                "key": f"m{row['id']}",
                "recorded": True,
                "platform": row["platform"],
                "channel_id": row["channel_id"],
                "channel_name": ch.name if ch else row["channel_id"],
                "live_id": row["live_id"],
                "title": (first_sess or {}).get("title") or "",
                "bundle": frag_dir.name,
                "fragment_count": count or len(row.get("session_ids") or []),
                "bytes": size,
                "merged_at": row.get("ended_at") or row.get("created_at"),
                "output_file": out_path.name,
                "output_exists": out_path.is_file(),
                "verified": bool(verify_res.get("passed")),
                "locked": is_locked_dir(frag_dir),
            })

        if scope == "all":
            for idx, ch, ch_dir in self._channel_dirs_indexed():
                frag_root = ch_dir / FRAGMENT_DIR_NAME
                if frag_root.is_symlink() or not frag_root.is_dir():
                    continue
                try:
                    entries = sorted(os.scandir(frag_root), key=lambda e: e.name)
                except OSError:
                    continue
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(est.st_mode) or not stat.S_ISDIR(est.st_mode):
                        continue
                    b_path = frag_root / entry.name
                    if os.path.realpath(b_path) in seen_real:
                        continue
                    seen_real.add(os.path.realpath(b_path))
                    size, count = _dir_size_and_count(b_path)
                    out.append({
                        "id": None,
                        "key": f"u{idx}:{entry.name}",
                        "recorded": False,
                        "platform": ch.platform,
                        "channel_id": ch.channel_id,
                        "channel_name": ch.name,
                        "live_id": "",
                        "title": "",
                        "bundle": entry.name,
                        "fragment_count": count,
                        "bytes": size,
                        "merged_at": None,
                        "output_file": None,
                        "output_exists": False,
                        "verified": False,
                        "locked": is_locked_dir(b_path),
                    })
        return out

    def reclaimable_bytes(self) -> int:
        """디스크 부족 알림에 붙일 정리 가능한 조각 총 크기(바이트)."""
        total = 0
        for row in self.store.fragment_merges():
            size, _ = _dir_size_and_count(Path(row["fragment_dir"]))
            total += size
        return total

    def _resolve_unrecorded_key(self, key: str) -> tuple[Path, str]:
        """목록 API가 내준 불투명 키(u<채널순번>:<묶음>)를 검증해 (채널 폴더, 묶음 이름)을 돌려준다."""
        if not isinstance(key, str) or not key or "\x00" in key or "\\" in key or "/" in key or ".." in key:
            raise MergeError("올바르지 않은 조각 묶음 키입니다", 400)
        if not key.startswith("u") or ":" not in key:
            raise MergeError("올바르지 않은 조각 묶음 키입니다", 400)
        head, bundle = key.split(":", 1)
        if not head[1:].isdigit():
            raise MergeError("올바르지 않은 조각 묶음 키입니다", 400)
        if not bundle or bundle in (".", "..") or bundle.startswith("."):
            raise MergeError("올바르지 않은 조각 묶음 키입니다", 400)
        want_idx = int(head[1:])
        for idx, _ch, ch_dir in self._channel_dirs_indexed():
            if idx == want_idx:
                return ch_dir, bundle
        raise MergeError("없는 조각 묶음입니다", 404)

    def delete_fragments(
        self,
        *,
        scope: str = "merged",
        ids: list[int] | None = None,
        keys: list[str] | None = None,
        delete_all: bool = False,
    ) -> tuple[int, int]:
        """선택하거나 전체 조각 묶음을 삭제한다. (삭제한 묶음 수, 비운 바이트)."""
        if scope not in ("merged", "all"):
            raise MergeError("정리 범위는 merged 또는 all이어야 합니다", 400)
        if keys and scope != "all":
            raise MergeError("합친 기록이 없는 조각은 'fragment 폴더 전부' 범위에서만 삭제할 수 있습니다", 400)

        deleted = 0
        freed = 0
        if delete_all:
            bundles = self.list_fragment_bundles(scope=scope)
            ids = []
            for b in bundles:
                if b["recorded"] and not b["locked"]:
                    row = self.store.get_merge(int(b["id"]))
                    ch = self.store.get_channel(row["channel_id"], row["platform"]) if row else None
                    if row is not None and _merge_path_problem(self.cfg.record_root, row, ch.output_dir if ch else None) is not None:
                        continue
                    ids.append(int(b["id"]))
            keys = [str(b["key"]) for b in bundles if not b["recorded"] and not b["locked"]] if scope == "all" else None

        if ids is not None:
            for mid in ids:
                row = self.store.get_merge(int(mid))
                if row is None or row.get("status") != "done":
                    raise MergeError("없는 조각 묶음입니다", 404)
                ch = self.store.get_channel(row["channel_id"], row["platform"])
                if (problem := _merge_path_problem(self.cfg.record_root, row, ch.output_dir if ch else None)) is not None:
                    raise MergeError(problem, 400)
                if row.get("fragments_deleted_at"):
                    continue
                if scope == "merged" and not self._recorded_bundle_eligible(row):
                    raise MergeError("검증된 합본 파일이 있는 합치기 기록만 삭제할 수 있습니다", 400)
                out_path = Path(row["output_path"])
                channel_dir = Path(ch.output_dir) if ch else out_path.parent
                frag_dir = Path(row["fragment_dir"])
                freed += delete_fragment_bundle(channel_dir, frag_dir, locked_paths=self._all_locked_paths)
                self.store.update_merge(int(mid), fragments_deleted_at=st.now_iso())
                deleted += 1

        if keys is not None and scope == "all":
            for key in keys:
                ch_dir, bundle = self._resolve_unrecorded_key(key)
                freed += delete_fragment_bundle(ch_dir, bundle, locked_paths=self._all_locked_paths)
                deleted += 1
        return deleted, freed
