"""후처리(재인코딩) 확장. 인코딩은 작업기 컨테이너가 하고, 녹화기는 작업 폴더로 요청·제어만 한다."""

from __future__ import annotations

import os
from pathlib import Path

from live_recorder.core.extensions import Extension
from live_recorder.postproc import ASSET_DIR, routes
from live_recorder.postproc.client import Client, queue_from_env
from reencode_worker.protocol import STAGING_NAME

STATIC = ASSET_DIR / "static"

# 설정 > 정보에 보이는 작업기 상태
WORKER_STATE_TEXT = {"ok": "연결됨", "stale": "소식이 끊김", "absent": "소식 없음", "unconfigured": "설정 없음"}


class Reencode(Extension):
    name = "reencode"
    title = "후처리"
    description = "녹화가 마무리된 뒤 다른 코덱으로 다시 인코딩합니다.\n작업은 파일 탭(오른쪽 클릭 메뉴), 설정은 설정 > 후처리에 있습니다.\n작업기 컨테이너가 있어야 나옵니다."
    version = "1.0"
    dot_dirs = (STAGING_NAME,)
    access_rules = routes.ACCESS_RULES
    # 설정의 하위 탭 "후처리"(녹화 탭 바로 옆 자리)와 파일 탭 위쪽의 작업 요약(files-top 자리)
    ui_dir = ASSET_DIR / "ui"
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
        return routes.build(lambda: self.manager)


EXTENSION = Reencode()
