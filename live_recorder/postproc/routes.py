"""후처리의 주소들. 대기열(`client.Client`)을 내주는 함수를 받아 만든다."""

from __future__ import annotations

import asyncio
from typing import Callable

from fastapi import APIRouter, HTTPException

from reencode_worker import caps as caps_mod
from reencode_worker import custom

from ..core.extensions import LOGIN, AccessRule
from .client import Client, JobError

WORKER_FFMPEG = "/opt/reencode/bin/ffmpeg"  # 명령 미리 보기에 쓰는 작업기 안의 경로

ACCESS_RULES = (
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


def build(manager: Callable[[], Client]) -> APIRouter:
    r = APIRouter()

    @r.get("/api/reencode/caps")
    async def caps(refresh: bool = False):
        return await manager().capabilities(refresh)

    @r.get("/api/reencode/sources")
    async def sources():
        await manager().refresh()  # 화면의 "녹화 중" 표시도 저장소를 다시 읽고 정한다
        return {"sources": await asyncio.to_thread(manager().sources), "recording": manager().busy(), "unknown": manager().unknown}

    @r.get("/api/reencode/jobs")
    async def jobs():
        await manager().refresh()
        return {"jobs": list(reversed(manager().jobs[-50:])), "recording": manager().busy(), "unknown": manager().unknown,
                "while_recording": manager().config.get("while_recording", "pause"), "worker": manager().worker_status(),
                "caps_checked_at": (manager().caps or {}).get("checked_at"), "keep_finished_minutes": manager().keep_finished // 60,
                "speeds": manager().speeds, "user_paused": manager().user_paused}

    @r.post("/api/reencode/jobs/{job_id}/remove")
    async def remove(job_id: int):
        try:
            return {"removed": manager().remove(job_id)}
        except JobError as e:
            raise HTTPException(e.status, str(e)) from None

    @r.post("/api/reencode/jobs/remove-finished")
    async def remove_finished(body: dict):
        states = body.get("states")
        if not isinstance(states, list) or not states or any(x not in ("done", "failed", "canceled") for x in states):
            raise HTTPException(400, "뺄 상태(done·failed·canceled)를 고르십시오")
        return {"removed": manager().remove(None, states)}

    @r.post("/api/reencode/probe")
    async def probe(body: dict):
        try:
            return {"videos": await manager().probe(body.get("paths"))}
        except JobError as e:
            raise HTTPException(400, str(e)) from None

    @r.get("/api/reencode/worker")
    async def worker():
        queued = sum(1 for j in manager().jobs if j["state"] in ("queued", "running", "paused", "verifying"))
        running = next((j for j in manager().jobs if j.get("key") and j["key"] == (manager().hello or {}).get("running")), None)
        return {**manager().worker_status(), "waiting": queued - (1 if running else 0),
                "current": None if running is None else {"id": running["id"], "source": running["source"], "output": running["output"],
                                                         "progress": running["progress"], "state": running["state"],
                                                         "codec": running.get("codec"), "encoder": running.get("encoder"),
                                                         "eta": running.get("eta")}}

    @r.post("/api/reencode/worker/stop")
    async def worker_stop():
        try:
            return manager().stop()
        except JobError as e:
            raise HTTPException(409, str(e)) from None

    @r.post("/api/reencode/worker/resume")
    async def worker_resume():
        try:
            return manager().resume()
        except JobError as e:
            raise HTTPException(409, str(e)) from None

    # 일시정지·이어서 하기(작업기 전체). 정지(worker/stop)와 달리 만들던 파일을 지우지 않고 멈춘 곳부터 잇는다
    @r.post("/api/reencode/pause")
    async def pause():
        try:
            return manager().pause()
        except JobError as e:
            raise HTTPException(409, str(e)) from None

    @r.post("/api/reencode/unpause")
    async def unpause():
        try:
            return manager().unpause()
        except JobError as e:
            raise HTTPException(409, str(e)) from None

    @r.post("/api/reencode/jobs", status_code=201)
    async def create(body: dict):
        try:
            return await manager().create(body)
        except JobError as e:
            raise HTTPException(e.status, str(e)) from None

    @r.post("/api/reencode/jobs/{job_id}/cancel")
    async def cancel(job_id: int):
        try:
            return manager().cancel(job_id)
        except JobError as e:
            raise HTTPException(404, str(e)) from None

    @r.get("/api/reencode/config")
    async def config_get():
        return {**manager().config, "custom_allowed": manager().custom_allowed(), "containers": manager().containers()}

    @r.put("/api/reencode/config")
    async def config_put(body: dict):
        try:
            return {**await manager().set_config(body), "custom_allowed": manager().custom_allowed(), "containers": manager().containers()}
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
                "expected_codec": custom.expected_codec(tokens, None), "allowed": manager().custom_allowed()}

    return r
