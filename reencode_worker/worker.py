"""후처리 작업기. 녹화기와는 작업 폴더로만 주고받는다. 비밀값·네트워크·Podman 소켓 없이 돈다.

- 한 번에 한 작업. 요청 번호 순서이되 정지로 중단돼 다시 넣은 작업이 먼저다.
- 녹화 중·사용자 일시정지: 녹화기가 쓰는 busy.json을 읽어 스스로 하위 프로세스에 SIGSTOP·SIGCONT를 보낸다.
  사용자 일시정지(user_hold)는 돌던 작업을 멈추고 새 작업도 시작하지 않는다. 만들던 파일은 그대로 두고 이어서 한다.
  busy.json의 순번이 STALE초 넘게 바뀌지 않으면(녹화기 소식 없음) 일시정지한다. 이것은 일시정지일 뿐 파일을 지우지 않는다.
- 정지: stop.json(새 요청 번호)이 있으면 돌던 작업을 끝내고 만들던 파일을 지운 뒤 대기열에 처음부터 다시로 돌려 놓는다.
  stop.json이 없어질 때까지 새 작업을 시작하지 않는다. 확인한 요청 번호를 hello에 적는다.
- 쓸 수 있는 곳은 staging(녹화 폴더 안 숨김 폴더)과 작업 폴더뿐이다. 원본·완성본을 지우거나 옮기는 것은 녹화기 몫이다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from . import caps as caps_mod
from . import custom, media
from .protocol import (CONTAINERS, STAGING_NAME, TERMINAL, Heartbeat, ProtocolError, check_busy, check_nonce, check_request, ensure_dirs,
                       parse_key, read_json, regular_file, resolve_source, write_json)

PUBLIC = ("id", "token", "state", "detail", "progress", "fps", "speed_x", "eta", "command", "encoder", "encode_seconds", "verify",
          "source_info", "requeued", "seq")


class Worker:
    TICK = 1.0
    HELLO_EVERY = 2.0
    STALE = 30.0  # 녹화기 소식(busy.json 순번)이 이만큼 없으면 일시정지
    KILL_WAIT = 10.0

    def __init__(self, queue: Path, root: Path, ffmpeg: str, ffprobe: str, log: logging.Logger, mock: bool = False,
                 stale: float | None = None, tick: float | None = None):
        self.q, self.root = Path(queue), Path(root)
        self.staging = self.root / STAGING_NAME
        self.ffmpeg, self.ffprobe, self.log, self.mock = ffmpeg, ffprobe, log, mock
        self.STALE = stale if stale is not None else self.STALE
        self.TICK = tick if tick is not None else self.TICK
        self.procs: list[asyncio.subprocess.Process] = []
        self.job: dict[str, Any] | None = None
        self.job_task: asyncio.Task | None = None
        self.paused, self.pause_reason = False, ""
        self._resume_state = "running"
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self.busy = Heartbeat()
        self.busy_state = {"busy": False, "mode": "pause", "user_hold": False}
        self.stop_nonce: str | None = None  # 지금 stop.json의 요청 번호
        self.stop_ack: str | None = None  # 확인한(적용을 마친) 요청 번호
        self.rescan_ack: str | None = None
        self.caps: dict | None = None
        self.discovering = False
        self.hello_seq = 0
        self.closing = False
        self.started_at = time.time()
        self._bad: set[str] = set()
        self._last_write = 0.0
        self._stop_broken = False

    # ---- 바깥 ----
    def close(self) -> None:
        """SIGTERM. 돌던 작업은 만들던 파일을 지우고 다음에 처음부터 다시 하도록 돌려 놓는다."""
        self.closing = True

    async def run(self) -> None:
        try:
            ensure_dirs(self.q)
        except ProtocolError as e:
            raise SystemExit(str(e)) from None
        if not self.staging.is_dir():
            raise SystemExit(f"staging 폴더가 없습니다: {self.staging} (compose에서 원본 위에 읽기·쓰기로 붙여야 합니다)")
        self._recover()
        hello = asyncio.create_task(self._hello_loop())
        try:
            await self._discover()
            while not self.closing:
                await self._tick()
                await asyncio.sleep(self.TICK)
            if self.job_task and not self.job_task.done():
                self.job["abort"] = "close"
                await self._kill()
                await asyncio.gather(self.job_task, return_exceptions=True)
        finally:
            hello.cancel()
            await asyncio.gather(hello, return_exceptions=True)
            self._write_hello()
        self.log.info("작업기를 마쳤다")

    # ---- 작업 폴더 ----
    def _state_path(self, k: str) -> Path:
        return self.q / "state" / f"{k}.json"

    def _read_own_state(self, k: str) -> dict | None:
        try:
            return read_json(self._state_path(k))
        except ProtocolError:
            return None

    def _write_state(self, job: dict[str, Any], force: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_write < 1.0:
            return
        self._last_write = now
        job["seq"] = job.get("seq", 0) + 1
        try:
            write_json(self._state_path(job["key"]), {k: job.get(k) for k in PUBLIC})
        except (OSError, ProtocolError) as e:
            self.log.error("상태 파일을 쓰지 못했다: %s", e)

    def _terminal(self, k: str, state: str, detail: str, **extra: Any) -> None:
        job_id, token = parse_key(k)
        self._write_state({"key": k, "id": job_id, "token": token, "state": state, "detail": detail, "progress": 0.0, **extra})

    def _once(self, what: str, msg: str, *args: Any) -> None:
        if what not in self._bad:
            self._bad.add(what)
            self.log.warning(msg, *args)

    def _recover(self) -> None:
        """뜰 때: staging의 미완성 파일은 이어 할 수 없으므로 지우고, 돌던 작업은 처음부터 다시로 돌려 놓는다."""
        for part in self.staging.glob("*.part"):
            if regular_file(part) or part.is_symlink():
                part.unlink(missing_ok=True)
                self.log.info("미완성 파일을 지웠다: %s", part.name)
        for path in (self.q / "state").glob("*.json"):
            k = path.name[:-5]
            st = self._read_own_state(k) if parse_key(k) else None
            if st and st.get("state") in ("running", "paused", "verifying"):
                job_id, token = parse_key(k)
                self._write_state({"key": k, "id": job_id, "token": token, "state": "queued", "requeued": True, "progress": 0.0,
                                   "detail": "작업기가 다시 떠서 만들던 파일을 지웠습니다. 처음부터 다시 합니다", "seq": st.get("seq", 0)})
        try:
            self.stop_nonce = check_nonce(read_json(self.q / "control" / "stop.json") or {})
        except ProtocolError:
            self.stop_nonce = None
        if self.stop_nonce:  # 정지 요청이 남아 있으면 정지 상태로 뜬다
            self.stop_ack = self.stop_nonce
            self.log.info("정지 요청이 남아 있어 정지 상태로 떴다")

    def _write_hello(self) -> None:
        self.hello_seq += 1
        try:
            weight = int(Path("/sys/fs/cgroup/cpu.weight").read_text().strip())
        except (OSError, ValueError):
            weight = None
        try:
            write_json(self.q / "worker" / "hello.json", {
                "seq": self.hello_seq, "at": time.time(), "started_at": self.started_at, "caps": self.caps, "discovering": self.discovering,
                "custom_allowed": custom.allowed(custom.WORKER_ALLOW_ENV), "containers": list(CONTAINERS), "stopped": bool(self.stop_ack) and self.stop_ack == self.stop_nonce,
                "stop_ack": self.stop_ack, "rescan_ack": self.rescan_ack, "running": self.job["key"] if self.job else None,
                "paused": self.paused, "pause_reason": self.pause_reason, "cpu_weight": weight})
        except (OSError, ProtocolError) as e:
            self._once("hello", "hello를 쓰지 못했다: %s", e)

    async def _hello_loop(self) -> None:
        while True:
            self._write_hello()
            await asyncio.sleep(self.HELLO_EVERY)

    async def _discover(self) -> None:
        self.discovering = True
        try:
            caps = await asyncio.to_thread(caps_mod.discover, self.ffmpeg, self.mock)
            caps["checked_at"] = time.time()
            self.caps = caps
            self.log.info("인코더·장치를 찾았다: 쓸 수 있는 조합 %d개", sum(1 for r in caps["rows"] if r["state"] == "ok"))
        finally:
            self.discovering = False

    # ---- 제어 읽기 ----
    def _read_controls(self) -> str | None:
        try:
            busy = read_json(self.q / "control" / "busy.json")
            if busy is not None:
                b = check_busy(busy)
                self.busy.see(b["seq"])
                self.busy_state = b
        except ProtocolError as e:
            self._once("busy", "busy.json을 읽지 못했다: %s", e)
        try:
            data = read_json(self.q / "control" / "stop.json")
            self.stop_nonce = check_nonce(data) if data is not None else None
        except ProtocolError as e:
            # 깨진 정지 요청은 새 작업을 시작하지 않는 데만 쓴다. 돌던 작업을 끝내거나 파일을 지우는 것은 올바른 새 요청 번호일 때뿐이다
            self._once("stop", "stop.json을 읽지 못했다(새 작업을 시작하지 않는다): %s", e)
            self._stop_broken = True
        else:
            self._stop_broken = False
        try:
            data = read_json(self.q / "control" / "rescan.json")
            return check_nonce(data) if data is not None else None
        except ProtocolError:
            return None

    def _hold_reason(self) -> str:
        if self.busy.age() > self.STALE:
            return "녹화기 소식이 없어 멈춰 두었습니다(녹화를 방해하지 않으려고)"
        if self.busy_state.get("user_hold"):
            return "일시정지해 두었습니다. 이어서 하기를 누르면 멈춘 곳부터 합니다"
        if self.busy_state["busy"] and self.busy_state["mode"] == "pause":
            return "녹화·마무리 중이라 멈춰 두었습니다"
        return ""

    # ---- 한 번 돌기 ----
    async def _tick(self) -> None:
        rescan = self._read_controls()
        reason = self._hold_reason()
        if self.job_task is not None and not self.job_task.done():
            job = self.job
            if job and not job.get("abort"):
                if self.stop_nonce and self.stop_nonce != self.stop_ack:
                    job["abort"] = "stop"
                    await self._kill()
                elif (self.q / "cancel" / job["key"]).exists():
                    job["abort"] = "cancel"
                    await self._kill()
                else:
                    self._apply_hold(reason)
            return
        if self.job_task is not None:
            exc = self.job_task.exception() if not self.job_task.cancelled() else None
            if exc:
                self.log.error("작업 처리 중 오류: %r", exc)
            self.job_task, self.job = None, None
        # 정지: 돌던 작업을 정리한 뒤에 확인을 적는다. 요청이 없어지면 다시 시작이다
        if self.stop_nonce:
            if self.stop_ack != self.stop_nonce:
                self.stop_ack = self.stop_nonce
                self.log.info("정지 요청을 확인했다")
        elif self.stop_ack:
            self.stop_ack = None
            self.log.info("다시 시작했다")
        if rescan and rescan != self.rescan_ack and not self.discovering:
            await self._discover()
            self.rescan_ack = rescan
        nxt = self._scan()
        if nxt and not self.stop_nonce and not self._stop_broken and not reason and self.caps is not None:
            self.paused, self.pause_reason = False, ""
            self.job_task = asyncio.create_task(self._run(nxt))
        else:
            self.pause_reason = ("정지 중입니다" if self.stop_nonce or self._stop_broken else reason) if nxt else ""

    def _scan(self) -> str | None:
        """대기 중인 요청 가운데 다음 것. 새 요청에는 대기 상태를 쓰고, 시작 전에 취소된 것은 끝낸다."""
        best: tuple | None = None
        for path in sorted((self.q / "requests").glob("*.json")):
            k = path.name[:-5]
            parsed = parse_key(k)
            if parsed is None:
                self._once("name:" + path.name[:80], "이름이 틀린 요청 파일을 건너뛴다: %r", path.name[:80])
                continue
            st = self._read_own_state(k)
            if st and st.get("state") in TERMINAL:
                continue
            if (self.q / "cancel" / k).exists():
                self._terminal(k, "canceled", "시작 전에 취소했습니다", seq=(st or {}).get("seq", 0))
                continue
            if st is None:
                try:
                    check_request(read_json(path) or {}, k)
                except ProtocolError as e:
                    self._terminal(k, "failed", f"요청이 틀려 처리하지 않았습니다: {e}")
                    continue
                self._terminal(k, "queued", "작업기 대기열에 있습니다")
                st = {"requeued": False}
            rank = (0 if st.get("requeued") else 1, parsed[0], k)
            if best is None or rank < best:
                best = rank
        return best[2] if best else None

    # ---- 신호 ----
    def _signal(self, *sigs: int) -> None:
        for proc in list(self.procs):
            if proc.returncode is None:
                for sig in sigs:
                    try:
                        proc.send_signal(sig)
                    except ProcessLookupError:
                        break

    def _apply_hold(self, reason: str) -> None:
        job = self.job
        if job is None:
            return
        if reason and not self.paused:
            self._signal(signal.SIGSTOP)
            self.paused, self.pause_reason, self._paused_at = True, reason, time.monotonic()
            self._resume_state = job["state"] if job["state"] in ("running", "verifying") else "running"
            job["state"], job["detail"] = "paused", reason
            self._write_state(job)
        elif not reason and self.paused:
            self._signal(signal.SIGCONT)
            self._paused_total += time.monotonic() - (self._paused_at or time.monotonic())
            self.paused, self.pause_reason, self._paused_at = False, "", None
            job["state"], job["detail"] = self._resume_state, ""
            self._write_state(job)
        elif reason and self.paused and reason != self.pause_reason:
            self.pause_reason = job["detail"] = reason
            self._write_state(job)

    async def _kill(self) -> None:
        """멈춰 있던 프로세스도 끝낸다(SIGCONT 뒤 SIGTERM, 안 끝나면 SIGKILL)."""
        procs = [p for p in self.procs if p.returncode is None]
        self._signal(signal.SIGCONT, signal.SIGTERM)
        await asyncio.gather(*(media.wait_or_kill(p, self.KILL_WAIT) for p in procs), return_exceptions=True)
        if self.paused:
            self.paused, self.pause_reason = False, ""

    async def _exec(self, cmd: list[str]) -> tuple[int, str, str]:
        """검사용 하위 프로세스. 등록해 두어 일시정지·정지 신호가 닿게 한다."""
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.procs.append(proc)
        if self.paused:
            proc.send_signal(signal.SIGSTOP)
        try:
            out, err = await proc.communicate()
        finally:
            self.procs.remove(proc)
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    # ---- 작업 하나 ----
    def _shown(self, cmd: list[str]) -> str:
        return custom.join(cmd).replace(str(self.staging), "<작업 폴더>").replace(str(self.root), "<녹화 폴더>")

    async def _run(self, k: str) -> None:
        job_id, token = parse_key(k)
        old = self._read_own_state(k) or {}
        job: dict[str, Any] = {"key": k, "id": job_id, "token": token, "state": "running", "detail": "", "progress": 0.0, "fps": None,
                               "speed_x": None, "eta": None, "command": "", "encoder": None, "encode_seconds": None, "verify": None,
                               "source_info": None, "requeued": False, "seq": old.get("seq", 0)}
        self.job = job
        self._paused_total, self._paused_at, self.paused = 0.0, None, False
        tmp = self.staging / f"{k}.mp4.part"
        try:
            await self._encode(job, tmp)
        except ValueError as e:  # ProtocolError·ArgsError·caps의 틀린 조합: 요청이나 조건이 틀렸다
            tmp.unlink(missing_ok=True)
            job.update(state="failed", detail=f"처리하지 않았습니다: {e}"[:400])
        except Exception as e:  # noqa: BLE001 - 작업 하나의 오류로 작업기가 죽지 않게
            tmp.unlink(missing_ok=True)
            self.log.exception("작업 오류 %s", k)
            job.update(state="failed", detail=f"{type(e).__name__}: {e}"[:400])
        abort = job.pop("abort", None)
        if abort:
            for leftover in (tmp, self.staging / f"{k}.mp4", self.staging / f"{k}.failed.mp4"):
                if leftover.exists() or leftover.is_symlink():
                    leftover.unlink(missing_ok=True)
            if abort == "cancel":
                job.update(state="canceled", detail="취소했습니다. 만들던 파일은 지웠습니다")
            elif abort == "stop":
                job.update(state="queued", requeued=True, progress=0.0, eta=None,
                           detail="정지로 중단했습니다. 만들던 파일은 지웠고, 다시 시작하면 처음부터 합니다")
            else:
                job.update(state="queued", requeued=True, progress=0.0, eta=None,
                           detail="작업기가 꺼져 중단했습니다. 만들던 파일은 지웠고, 다시 뜨면 처음부터 합니다")
        self.paused, self.pause_reason = False, ""
        self._write_state(job)
        self.log.info("작업 %s: %s %s", k, job["state"], job["detail"][:200])

    async def _encode(self, job: dict[str, Any], tmp: Path) -> None:
        k = job["key"]
        req = check_request(read_json(self.q / "requests" / f"{k}.json") or {}, k)
        src = resolve_source(self.root, req["source"])
        info = await media.aprobe(self._exec, self.ffprobe, src)
        job["source_info"] = info
        head = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats"]
        fmt = CONTAINERS[req["container"]]
        # 결과 파일 형식. MP4만 hvc1 꼬리표·faststart를 붙인다(MKV에는 쓰지 않는 옵션). staging 이름은 형식과 관계없이 <키>.mp4다
        tail = ["-tag:v", "hvc1", "-movflags", "+faststart", "-f", "mp4"] if fmt == "mp4" else ["-f", fmt]
        repack, pack = False, None
        if req["kind"] == "custom":
            if not custom.allowed(custom.WORKER_ALLOW_ENV):
                raise ProtocolError(f"작업기에서 직접 적은 인자를 허용하지 않았습니다(환경변수 {custom.WORKER_ALLOW_ENV}=1)")
            tokens = custom.parse(req["args"])  # 녹화기의 검사와 별개로 실행 직전에 다시 검사한다(최종 판정)
            job["encoder"] = custom.video_encoder(tokens) or "?"
            want_codec = custom.expected_codec(tokens, info["codec"])
            cmd = [*head, "-n", "-progress", "pipe:1", *custom.build(tokens, src, tmp, fmt)]
        else:
            row = next((r for r in (self.caps or {}).get("rows", []) if r["codec"] == req["codec"] and r["method"] == req["method"]
                        and (r["device"] or None) == req["device"]), None)
            if row is None or row["state"] != "ok":
                raise ProtocolError("이 작업기에서 쓸 수 없는 코덱·방식·장치입니다")
            rate = next((x for x in row.get("rates", []) if x["rate"] == req["rate"]), None)
            if rate is None or not rate["ok"]:
                raise ProtocolError("이 작업기에서 쓸 수 없는 품질 방식입니다")
            pre, post = caps_mod.encode_args(req["codec"], req["method"], req["device"], req["quality"], req["speed"], req["rate"], req["bitrate"])
            job["encoder"] = row["encoder"]
            want_codec = req["codec"]
            encode = [*head, "-progress", "pipe:1", *pre, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", *post, "-c:a", "copy"]
            repack = caps_mod.needs_repack(req["codec"], req["method"])
            cmd = encode
        tmp.unlink(missing_ok=True)
        total = info.get("duration") or 0.0
        t0 = time.monotonic()
        if req["kind"] == "custom":
            job["command"] = self._shown(cmd)
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            self.procs[:] = [proc]
        elif repack:
            # 인코더 → (MPEG-TS, 파이프) → 두 번째 FFmpeg가 재인코딩 없이 hvc1 MP4로 담는다. 까닭은 caps.needs_repack
            rfd, wfd = os.pipe()
            cmd = [*encode, "-f", "mpegts", f"pipe:{wfd}"]
            cmd2 = [*head, "-i", "pipe:0", "-map", "0", "-c", "copy", *tail, str(tmp)]
            job["command"] = self._shown(cmd).replace(f"pipe:{wfd}", "-") + " | " + self._shown(cmd2)
            try:
                proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, pass_fds=(wfd,))
                self.procs[:] = [proc]
                pack = await asyncio.create_subprocess_exec(*cmd2, stdin=rfd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                self.procs.append(pack)
            finally:
                os.close(rfd)
                os.close(wfd)
        else:
            cmd = [*encode, *(["-movflags", "+faststart", "-f", "mp4"] if fmt == "mp4" else ["-f", fmt]), str(tmp)]
            job["command"] = self._shown(cmd)
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            self.procs[:] = [proc]
        self._write_state(job)
        self._apply_hold(self._hold_reason())  # 시작하자마자 녹화가 시작됐을 수 있다
        assert proc.stdout and proc.stderr
        err_task = asyncio.create_task(proc.stderr.read())
        err2_task = asyncio.create_task(pack.stderr.read()) if pack else None
        async for raw in proc.stdout:
            key_, _, value = raw.decode("utf-8", "replace").strip().partition("=")
            if key_ == "out_time_us" and value.isdigit() and total:
                done = int(value) / 1e6
                job["progress"] = round(min(1.0, done / total), 4)
                active = time.monotonic() - t0 - self._paused_total
                if done > 0 and active > 1:
                    job["speed_x"] = round(done / active, 2)
                    job["eta"] = round((total - done) / (done / active))
                self._write_state(job, force=False)
            elif key_ == "fps":
                try:
                    job["fps"] = float(value)
                except ValueError:
                    pass
        rc = await proc.wait()
        err = (await err_task).decode("utf-8", "replace").strip()
        if pack:
            rc2 = await pack.wait()
            err2 = (await err2_task).decode("utf-8", "replace").strip()
            if rc == 0 and rc2 != 0:
                rc, err = rc2, "다시 담기 실패: " + (err2.splitlines()[-1] if err2 else "")
        self.procs[:] = []
        if self._paused_at is not None:
            self._paused_total += time.monotonic() - self._paused_at
            self._paused_at = None
        job["encode_seconds"] = round(time.monotonic() - t0 - self._paused_total, 1)
        if job.get("abort"):
            return
        if rc != 0:
            tmp.unlink(missing_ok=True)
            job.update(state="failed", detail=f"인코딩 실패 rc={rc}: {err.splitlines()[-1] if err else ''}"[:400])
            return
        job.update(state="paused" if self.paused else "verifying", detail=self.pause_reason if self.paused else "결과를 끝까지 풀어 확인합니다",
                   progress=1.0, eta=0)
        self._resume_state = "verifying"
        self._write_state(job)
        result = await media.aprobe(self._exec, self.ffprobe, tmp)
        if job.get("abort"):
            return
        frames, errors = await media.decode_all(self._exec, self.ffprobe, tmp)
        if job.get("abort"):
            return
        ssim = await media.compare_quality(self._exec, self.ffmpeg, src, tmp, total)
        if job.get("abort"):
            return
        checks = {
            "codec": None if want_codec is None else result["codec"] == want_codec,  # None: 기대할 코덱을 몰라 보지 못함
            "duration": media.duration_ok(result["duration"], total),
            "decode_errors": errors == 0,
            "frames": media.frames_ok(frames, info.get("frames")),
            "quality": media.quality_ok(ssim),
        }
        job["verify"] = {"checks": checks, "frames": frames, "source_frames": info.get("frames"), "duration": result["duration"],
                         "source_duration": total, "decode_error_lines": errors, "ssim": ssim, "ssim_min": media.QUALITY_MIN_SSIM}
        if any(v is False for v in checks.values()):
            bad = ", ".join(k_ for k_, v in checks.items() if v is False)
            os.replace(tmp, self.staging / f"{k}.failed.mp4")
            job.update(state="failed", detail=f"검증 실패({bad}). 원본은 그대로입니다")
            return
        os.replace(tmp, self.staging / f"{k}.mp4")
        unchecked = [k_ for k_, v in checks.items() if v is None]
        job.update(state="done", detail="검증 통과" + (f"(하지 못한 검사: {', '.join(unchecked)})" if unchecked else ""))

