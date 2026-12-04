"""영상 조사·검사. 작업기는 비동기판(멈춤·정지가 하위 프로세스에 닿게), 녹화기는 동기 probe만 쓴다."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable

# 화질 비교: 원본과 결과에서 같은 구간을 뽑아 SSIM을 잰다. 깨진 결과를 가려내려는 것이지 화질을 평가하려는 것이 아니다.
# 실측: 정상 결과는 가장 낮은 품질 설정에서도 0.70 이상, 헤더가 어긋나 깨진 결과는 0.17 이하였다.
QUALITY_MIN_SSIM = 0.5
QUALITY_POINTS = (0.1, 0.5, 0.9)
QUALITY_SPAN = 2.0

PROBE_ENTRIES = "stream=codec_name,width,height,r_frame_rate,nb_frames:format=duration"
EMPTY = {"codec": "", "width": None, "height": None, "fps": 0.0, "frames": None, "duration": None}


def probe_cmd(ffprobe: str, path: Path | str) -> list[str]:
    return [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", PROBE_ENTRIES, "-of", "json", str(path)]


def parse_probe(stdout: str) -> dict[str, Any]:
    try:
        data = json.loads(stdout or "{}")
    except ValueError:
        return dict(EMPTY)
    s = (data.get("streams") or [{}])[0]
    num, _, den = str(s.get("r_frame_rate") or "0/1").partition("/")
    try:
        fps = round(float(num) / float(den or 1), 2)
    except (ValueError, ZeroDivisionError):
        fps = 0.0

    def number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    frames = number(s.get("nb_frames"))
    return {"codec": s.get("codec_name") or "", "width": s.get("width"), "height": s.get("height"), "fps": fps,
            "frames": int(frames) if frames else None, "duration": number((data.get("format") or {}).get("duration"))}


def probe(ffprobe: str, path: Path) -> dict[str, Any]:
    """동기판(녹화기). 원본 목록과 결과 다시 보기에 쓴다."""
    r = subprocess.run(probe_cmd(ffprobe, path), capture_output=True, text=True, timeout=120)
    return parse_probe(r.stdout)


# 작업기: 하위 프로세스를 돌리는 함수(작업기가 등록해 두고 멈춤·정지 신호를 보낸다)
Exec = Callable[[list[str]], Awaitable[tuple[int, str, str]]]


async def aprobe(run: Exec, ffprobe: str, path: Path) -> dict[str, Any]:
    _, out, _ = await run(probe_cmd(ffprobe, path))
    return parse_probe(out)


async def decode_all(run: Exec, ffprobe: str, path: Path) -> tuple[int, int]:
    """끝까지 풀어 본다. (풀린 프레임 수, 오류 줄 수)."""
    _, out, err = await run([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames",
                             "-of", "csv=p=0", str(path)])
    first = next((x.split(",")[0] for x in out.splitlines() if x.strip()), "0")
    try:
        frames = int(first)
    except ValueError:
        frames = 0
    return frames, len([x for x in err.splitlines() if x.strip()])


async def compare_quality(run: Exec, ffmpeg: str, src: Path, out: Path, duration: float) -> list[float | None]:
    """구간마다 SSIM(0~1). 재지 못한 구간은 None."""
    values: list[float | None] = []
    span = min(QUALITY_SPAN, duration) if duration else QUALITY_SPAN
    for frac in QUALITY_POINTS:
        at = max(0.0, (duration or 0.0) * frac - span / 2)
        _, _, err = await run([ffmpeg, "-nostdin", "-hide_banner", "-ss", f"{at:.3f}", "-t", f"{span:.3f}", "-i", str(out),
                               "-ss", f"{at:.3f}", "-t", f"{span:.3f}", "-i", str(src),
                               "-lavfi", "[0:v:0]setpts=PTS-STARTPTS[a];[1:v:0]setpts=PTS-STARTPTS[b];[a][b]ssim", "-an", "-f", "null", "-"])
        found = re.findall(r"SSIM .*All:([0-9.]+)", err)
        values.append(round(float(found[-1]), 4) if found else None)
    return values


def duration_ok(got: float | None, want: float | None) -> bool:
    return bool(got and want and abs(got - want) <= max(2.0, want * 0.01))


def frames_ok(got: int, want: int | None) -> bool:
    return want is None or abs(got - want) <= max(2, int(want * 0.001))


def quality_ok(ssim: list[float | None]) -> bool:
    # 오류 없이 풀리지만 화면이 다른 손상을 잡는다. 재지 못한 구간이 있어도 통과시키지 않는다
    return bool(ssim) and all(v is not None and v >= QUALITY_MIN_SSIM for v in ssim)


async def wait_or_kill(proc: asyncio.subprocess.Process, timeout: float) -> None:
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
