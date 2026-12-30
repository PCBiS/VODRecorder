"""후처리 결과 검사와 한 프로세스에서의 파일 처리."""

from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING

from reencode_worker import media
from reencode_worker.protocol import STAGING_NAME, regular_file

if TYPE_CHECKING:
    from .client import Client


class LocalPlacement:
    def __init__(self, client: Client):
        self.client = client
        self.root, self.staging = client.root, client.staging
        self.log, self.ffprobe = client.log, client.ffprobe

    async def source(self, src: Path) -> dict:
        return {}

    async def submit(self, job: dict) -> None:
        self.client._submit(job)

    def pending(self, job: dict) -> bool:
        return False

    def tick(self) -> None:
        pass

    async def drain(self) -> None:
        pass

    async def finish(self, job: dict, st: dict) -> None:
        try:
            state, detail = await asyncio.to_thread(self._finish, job, st)
        except OSError as e:
            state = "failed"
            detail = f"결과를 옮기다가 오류가 났습니다({e.strerror or type(e).__name__}). " + self._left(job)
            job["state"], job["detail"], job["ended_at"] = state, detail, time.time()
            self.log.exception("후처리 결과를 옮기다가 오류가 났다: %s", self.client.summary(job))
            return
        await asyncio.to_thread(self.client._complete, job, state, detail)

    def _left(self, job: dict) -> str:
        """오류 뒤에 원본과 결과가 지금 어디 있는지 적은 글."""
        out = job.get("side_output") or job["output"]
        source = "원본은 그대로 있고" if os.path.lexists(self.root / job["source"]) else "원본은 이미 지웠고"
        if os.path.lexists(self.root / out):
            return f"{source}, 결과는 {Path(out).name}입니다"
        return f"{source}, 결과는 {STAGING_NAME}/{job['key']}.mp4에 남아 있을 수 있습니다"

    def _finish(self, job: dict, st: dict) -> tuple[str, str]:
        """작업기가 끝낸 작업: 결과를 다시 보고 옮긴다. 작업기가 적은 경로는 쓰지 않는다."""
        k = job["key"]
        out, src = self.root / (job.get("side_output") or job["output"]), self.root / job["source"]
        state, detail = st["state"], st["detail"]
        if state == "done":
            state, detail = self._take_result(job, st, self.staging / f"{k}.mp4", out, src)
        elif state == "failed":
            failed = self.staging / f"{k}.failed.mp4"
            if regular_file(failed) and self._move(failed, out.with_name(out.name + ".failed")):
                detail = (detail.rstrip(". ") + ". " if detail else "") + f"결과는 {out.name}.failed로 남겼습니다"
        return state, detail

    def verify(self, job: dict, st: dict, res: Path) -> dict:
        mine = media.probe(self.ffprobe, res)  # 녹화기 자기 ffprobe로 다시 본다
        verify = st["verify"] or {"checks": {}, "ssim": [], "ssim_min": media.QUALITY_MIN_SSIM}
        checks = {c: verify["checks"].get(c) for c in ("codec", "duration", "decode_errors", "frames", "quality")}
        want = job.get("expected_codec")
        checks["codec"] = None if want is None else mine["codec"] == want
        checks["duration"] = media.duration_ok(mine["duration"], job["source_info"].get("duration"))
        verify = {**verify, "checks": checks, "duration": mine["duration"], "recorder_checked": ["codec", "duration"]}
        job["verify"] = verify
        return checks

    def _move(self, res: Path, dst: Path, seen: os.stat_result | None = None) -> bool:
        """덮어쓰지 않고 옮긴다(같은 파일시스템: link 뒤 unlink). 검사한 뒤 작업기가 바꿔치기했으면 되돌린다."""
        before = seen or regular_file(res)
        if before is None:
            return False
        try:
            os.link(res, dst, follow_symlinks=False)
        except FileExistsError:
            return False
        after = os.lstat(dst)
        if not stat.S_ISREG(after.st_mode) or after.st_nlink != 2 or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            os.unlink(dst)
            self.log.warning("작업기 결과가 검사 뒤에 바뀌어 옮기지 않았다: %s", res.name)
            return False
        os.unlink(res)
        return True

    def _short_saving(self, job: dict, out: Path) -> str:
        """결과가 기준(min_saving %)만큼 줄지 않았으면 경고 로그를 남기고 상태 글에 붙일 문장을 돌려준다. 충분하면 빈 글."""
        src_bytes, out_bytes = job.get("source_bytes") or 0, job.get("output_bytes") or 0
        from .client import DEFAULT_CONFIG
        want = int(job.get("min_saving", DEFAULT_CONFIG["min_saving"]) or 0)
        if not src_bytes or not out_bytes:
            return ""
        saving = round((1 - out_bytes / src_bytes) * 100, 1)
        job["saving_pct"] = saving
        if want <= 0 or saving >= want:
            return ""
        how = f"원본보다 {-saving:.1f}% 큽니다" if saving < 0 else f"{saving:.1f}%만 줄었습니다"
        self.log.warning("후처리 결과가 기준만큼 줄지 않았다(작업 %s, %s → %s, 원본 %dB 결과 %dB, 절감 %.1f%%, 기준 %d%%). 원본·결과 모두 그대로 둔다",
                         job.get("id"), job.get("source"), out.name, src_bytes, out_bytes, saving, want)
        return f". 결과가 {how}(기준 {want}%). 로그에 경고를 남겼습니다"

    def _take_result(self, job: dict, st: dict, res: Path, out: Path, src: Path) -> tuple[str, str]:
        seen = regular_file(res)
        if seen is None:
            return "failed", "작업기 결과가 없거나 일반 파일이 아닙니다(심볼릭 링크·하드 링크는 받지 않습니다)"
        checks = self.verify(job, st, res)
        if any(v is False for v in checks.values()):
            bad = ", ".join(c for c, v in checks.items() if v is False)
            self._move(res, out.with_name(out.name + ".failed"), seen)
            return "failed", f"검증 실패({bad}). 결과는 {out.name}.failed로 남겼습니다. 원본은 그대로입니다"
        if not self._move(res, out, seen):
            return "failed", f"결과를 옮기지 못했습니다(같은 이름의 파일이 있거나 결과가 바뀌었습니다: {out.name}). 원본은 그대로입니다"
        job["output_bytes"] = out.stat().st_size
        short = self._short_saving(job, out)
        unchecked = [c for c, v in checks.items() if v is None]
        if unchecked:
            return "done", f"검증 통과(하지 못한 검사: {', '.join(unchecked)}). 확인하지 못한 검사가 있어 원본은 그대로 두었습니다" + short
        if job.get("keep_original", True):
            return "done", "검증 통과. 원본은 그대로 두었습니다" + short
        if short:  # 원본을 지우는 설정이어도 기준만큼 줄지 않았으면 아무것도 지우지 않는다
            return "done", f"검증 통과. 원본을 지우지 않았습니다(결과는 {out.name})" + short
        if regular_file(out) is None:  # 옮긴 뒤 작업기가 결과에 링크를 더 걸었으면 원본을 지우지 않는다
            return "done", "검증 통과. 결과 파일의 링크 수가 1이 아니어서 원본은 그대로 두었습니다"
        st_src = regular_file(src)
        if st_src is None or not stat.S_ISREG(st_src.st_mode):
            return "done", "검증 통과. 원본이 일반 파일이 아니어서 지우지 않았습니다"
        src.unlink()
        final = self.root / job["final_output"] if job.get("final_output") else None
        if final is None or final == out:
            return "done", "검증 통과. 원본을 지웠습니다"
        if self._move(out, final):  # 덮어쓰지 않는다. 못 바꾸면 규칙 이름 그대로 둔다
            job["output"] = job["final_output"]
            return "done", f"검증 통과. 원본을 지우고 결과를 원본 이름({final.name})으로 바꿨습니다"
        return "done", f"검증 통과. 원본을 지웠지만 결과를 원본 이름({final.name})으로 바꾸지 못해 {out.name}으로 남겼습니다"
