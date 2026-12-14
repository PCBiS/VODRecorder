"""후처리(재인코딩) 확장. 인코딩은 작업기 컨테이너가 하고, 녹화기는 작업 폴더로 요청·제어만 한다."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException

from live_recorder.core.extensions import LOGIN, AccessRule, Extension
from reencode_worker import caps as caps_mod
from reencode_worker import custom
from reencode_worker.protocol import STAGING_NAME

from .client import Client, JobError, queue_from_env

WORKER_FFMPEG = "/opt/reencode/bin/ffmpeg"  # 명령 미리 보기에 쓰는 작업기 안의 경로

STATIC = Path(__file__).resolve().parent / "static"

# 설정 > 정보에 보이는 작업기 상태
WORKER_STATE_TEXT = {"ok": "연결됨", "stale": "소식이 끊김", "absent": "소식 없음", "unconfigured": "설정 없음"}

class Reencode(Extension):
    name = "reencode"
    title = "후처리"
    description = "녹화가 마무리된 뒤 다른 코덱으로 다시 인코딩합니다.\n작업은 파일 탭(오른쪽 클릭 메뉴), 설정은 설정 > 후처리에 있습니다.\n작업기 컨테이너가 있어야 나옵니다."
    version = "1.0"
    dot_dirs = (STAGING_NAME,)
    access_rules = (
        AccessRule("GET", "/api/reencode/caps", LOGIN), AccessRule("GET", "/api/reencode/sources", LOGIN),
        AccessRule("GET", "/api/reencode/jobs", LOGIN), AccessRule("POST", "/api/reencode/jobs", LOGIN),
        AccessRule("POST", "/api/reencode/jobs/{job_id}/cancel", LOGIN),
        AccessRule("GET", "/api/reencode/config", LOGIN), AccessRule("PUT", "/api/reencode/config", LOGIN),
        AccessRule("GET", "/api/reencode/custom/template", LOGIN), AccessRule("POST", "/api/reencode/custom/check", LOGIN),
        AccessRule("GET", "/api/reencode/worker", LOGIN), AccessRule("POST", "/api/reencode/worker/stop", LOGIN),
        AccessRule("POST", "/api/reencode/worker/resume", LOGIN),
        AccessRule("POST", "/api/reencode/pause", LOGIN), AccessRule("POST", "/api/reencode/unpause", LOGIN),
        AccessRule("POST", "/api/reencode/jobs/{job_id}/remove", LOGIN), AccessRule("POST", "/api/reencode/jobs/remove-finished", LOGIN),
        AccessRule("POST", "/api/reencode/probe", LOGIN),
    )
    # 설정의 하위 탭 "후처리"(녹화 탭 바로 옆 자리)와 파일 탭 위쪽의 작업 요약(files-top 자리)
    ui_dir = Path(__file__).resolve().parent / "ui"
    html = {"settings-tabs": "tab.html", "settings-panels": "panel.html", "files-top": "files-top.html"}
    scripts = ("reencode.js",)
    styles = ("reencode.css",)
    static_dir = STATIC

    def __init__(self):
        self.manager: Client | None = None
        self._queue: tuple[Path | None, str] | None = None

    def _queue_probe(self, cfg) -> tuple[Path | None, str]:
        # 프로세스에 한 번만 본다(마운트·환경변수는 컨테이너가 도는 동안 바뀌지 않는다). 확장 목록과 켜기가 같은 답을 보게 한다
        if self._queue is None:
            self._queue = queue_from_env(Path(cfg.record_root), require_mount=os.environ.get("REENCODE_WORKER_TEST_NOMOUNT") != "1")
        return self._queue

    def available(self, cfg) -> bool:
        """compose에 작업기 설정(환경변수·작업 폴더 마운트·staging)이 없으면 확장 목록·설정 탭에 나오지 않는다.
        작업기 컨테이너가 꺼졌거나 할 일이 없을 때는 숨기지 않는다. 그것은 녹화기 쪽 설정만 본다."""
        return self._queue_probe(cfg)[0] is not None

    def open_storage(self, ctx):
        queue, problem = self._queue_probe(ctx.cfg)
        self.manager = Client(ctx.cfg, ctx.data_dir, ctx.log, queue, problem)
        store = ctx.store
        if store is not None:
            # 다운로드 확장의 녹화 중 판단(Activity.read)과 같은 저장소 조회. 읽기만 한다
            self.manager.activity = lambda: {"recording": len(store.open_sessions()), "finalizing": len(store.unfinalized_sessions())}
            self.manager.channel_dirs = lambda: [Path(ch.output_dir) for ch in store.list_channels()]

    def listeners(self, ctx):
        def started(event):
            self.manager.note_recording((event.platform, event.channel_id, event.values.get("session_id")), True)

        def ended(event):
            self.manager.note_recording((event.platform, event.channel_id, event.values.get("session_id")), False)

        def finalize_started(event):
            self.manager.note_finalizing(event.values.get("session_id"), True)

        def finalized(event):
            # 먼저 이 세션을 마무리 중에서 빼야 자기가 만든 작업이 자기 마무리 때문에 기다리지 않는다(같은 순서로 루프에 들어간다)
            self.manager.note_finalizing(event.values.get("session_id"), False)
            if event.values.get("status") == "done":
                self.manager.finalized(str(event.values.get("path") or ""))

        return {"record_started": started, "record_ended": ended, "finalize_started": finalize_started, "finalize_ended": finalized}

    async def start(self, ctx):
        self.manager.start()

    async def stop(self, ctx):
        await self.manager.stop_loop()

    def lock_targets(self, ctx):  # 파일 관리자가 작업기의 작업 폴더와 처리 중인 원본을 건드리지 않게
        return self.manager.lock_targets()

    def file_annotations(self, ctx, root_path, dir_rel, entries):  # 파일 탭 목록에 붙일 것
        return self.manager.annotate(root_path, dir_rel, entries)

    def about(self, ctx):  # 설정 > 정보: 작업기 연결 상태
        # 작업기 FFmpeg 판은 작업기가 알리지 않는다(능력 표의 ffmpeg는 실행 파일 경로라 정보 탭에 내지 않는다)
        state = self.manager.worker_status().get("state")
        return [("작업기", WORKER_STATE_TEXT.get(state, str(state)))]

    def routes(self, ctx):
        r = APIRouter()

        @r.get("/api/reencode/caps")
        async def caps(refresh: bool = False):
            return await self.manager.capabilities(refresh)

        @r.get("/api/reencode/sources")
        async def sources():
            await self.manager.refresh()  # 화면의 "녹화 중" 표시도 저장소를 다시 읽고 정한다
            return {"sources": await asyncio.to_thread(self.manager.sources), "recording": self.manager.busy()}

        @r.get("/api/reencode/jobs")
        async def jobs():
            await self.manager.refresh()
            return {"jobs": list(reversed(self.manager.jobs[-50:])), "recording": self.manager.busy(),
                    "while_recording": self.manager.config.get("while_recording", "pause"), "worker": self.manager.worker_status(),
                    "caps_checked_at": (self.manager.caps or {}).get("checked_at"), "keep_finished_minutes": self.manager.keep_finished // 60,
                    "speeds": self.manager.speeds, "user_paused": self.manager.user_paused}

        @r.post("/api/reencode/jobs/{job_id}/remove")
        async def remove(job_id: int):
            try:
                return {"removed": self.manager.remove(job_id)}
            except JobError as e:
                raise HTTPException(e.status, str(e)) from None

        @r.post("/api/reencode/jobs/remove-finished")
        async def remove_finished(body: dict):
            states = body.get("states")
            if not isinstance(states, list) or not states or any(x not in ("done", "failed", "canceled") for x in states):
                raise HTTPException(400, "뺄 상태(done·failed·canceled)를 고르십시오")
            return {"removed": self.manager.remove(None, states)}

        @r.post("/api/reencode/probe")
        async def probe(body: dict):
            try:
                return {"videos": await self.manager.probe(body.get("paths"))}
            except JobError as e:
                raise HTTPException(400, str(e)) from None

        @r.get("/api/reencode/worker")
        async def worker():
            queued = sum(1 for j in self.manager.jobs if j["state"] in ("queued", "running", "paused", "verifying"))
            running = next((j for j in self.manager.jobs if j.get("key") and j["key"] == (self.manager.hello or {}).get("running")), None)
            return {**self.manager.worker_status(), "waiting": queued - (1 if running else 0),
                    "current": None if running is None else {"id": running["id"], "source": running["source"], "output": running["output"],
                                                             "progress": running["progress"], "state": running["state"],
                                                             "codec": running.get("codec"), "encoder": running.get("encoder"),
                                                             "eta": running.get("eta")}}

        @r.post("/api/reencode/worker/stop")
        async def worker_stop():
            try:
                return self.manager.stop()
            except JobError as e:
                raise HTTPException(409, str(e)) from None

        @r.post("/api/reencode/worker/resume")
        async def worker_resume():
            try:
                return self.manager.resume()
            except JobError as e:
                raise HTTPException(409, str(e)) from None

        # 일시정지·이어서 하기(작업기 전체). 정지(worker/stop)와 달리 만들던 파일을 지우지 않고 멈춘 곳부터 잇는다
        @r.post("/api/reencode/pause")
        async def pause():
            try:
                return self.manager.pause()
            except JobError as e:
                raise HTTPException(409, str(e)) from None

        @r.post("/api/reencode/unpause")
        async def unpause():
            try:
                return self.manager.unpause()
            except JobError as e:
                raise HTTPException(409, str(e)) from None

        @r.post("/api/reencode/jobs", status_code=201)
        async def create(body: dict):
            try:
                return await self.manager.create(body)
            except JobError as e:
                raise HTTPException(400, str(e)) from None

        @r.post("/api/reencode/jobs/{job_id}/cancel")
        async def cancel(job_id: int):
            try:
                return self.manager.cancel(job_id)
            except JobError as e:
                raise HTTPException(404, str(e)) from None

        @r.get("/api/reencode/config")
        async def config_get():
            return {**self.manager.config, "custom_allowed": self.manager.custom_allowed(), "containers": self.manager.containers()}

        @r.put("/api/reencode/config")
        async def config_put(body: dict):
            try:
                return {**await self.manager.set_config(body), "custom_allowed": self.manager.custom_allowed(), "containers": self.manager.containers()}
            except JobError as e:
                raise HTTPException(400, str(e)) from None

        # 직접 적은 인자(고급). 둘 다 검사만 하고 실행하지 않는다
        @r.get("/api/reencode/custom/template")
        async def custom_template(codec: str, method: str, speed: str = "balanced", quality: int = 26, device: str = "",
                                  rate: str = "", bitrate: int = caps_mod.DEFAULT_BITRATE):
            """화면의 선택지로 조립한 명령을 한 줄로 돌려준다(직접 적기의 출발점)."""
            dev = device or None
            if (codec, method) not in caps_mod.ENCODERS or speed not in ("fast", "balanced", "quality") or not 10 <= quality <= 45:
                raise HTTPException(400, "코덱·방식·속도·품질 값이 틀립니다")
            if (rate and rate not in caps_mod.rate_modes(codec, method)) or not 300 <= bitrate <= 100000:
                raise HTTPException(400, "품질 방식이나 비트레이트 값이 틀립니다")
            if dev is not None and not (custom.DEVICE(dev) or (method == "nvenc" and custom.GPU(dev))):
                raise HTTPException(400, "장치 값이 틀립니다")
            return {"args": custom.template(codec, method, dev, quality, speed, rate or None, bitrate)}

        @r.post("/api/reencode/custom/check")
        async def custom_check(body: dict):
            """문법 검사. 통과하면 실제로 실행할 명령을 예시 경로로 보여 준다."""
            try:
                tokens = custom.parse(body.get("args"))
            except custom.ArgsError as e:
                return {"ok": False, "error": str(e)}
            cmd = [WORKER_FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-n", "-progress", "pipe:1",
                   *custom.build(tokens, "<녹화 폴더>/<원본>.mp4", "<작업 폴더>/<작업 번호>.mp4.part")]
            return {"ok": True, "command": custom.join(cmd), "encoder": custom.video_encoder(tokens),
                    "expected_codec": custom.expected_codec(tokens, None), "allowed": self.manager.custom_allowed()}

        return r


EXTENSION = Reencode()
