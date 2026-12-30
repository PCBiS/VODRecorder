"""허브의 후처리 대기열. 코드는 역할 없는 실행의 후처리 확장과 한 벌(`live_recorder.postproc`)이다.

다른 것은 셋이다. 녹화 중인지는 플랫폼들의 상태 보고로 알고, 자료는 `<자료>/hub/ext/reencode`에 두며,
플랫폼의 원본은 그 주인에게 예약한 뒤에만 작업기에 보낸다.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess

from ..core.config import AppConfig
from ..postproc.client import QUEUE_ENV, Client, queue_from_env
from ..postproc.owned import HubPlacement
from .filedesk import FileDesk
from .statelink import StateReceiver

NAME = "reencode"  # 확장 이름이자 자료 폴더 이름. 이전 도구가 이 자리로 옮긴다
PROBE_TIMEOUT = 20.0

log = logging.getLogger("live_recorder.hub.postproc")


def probe_problem(ffprobe: str) -> str:
    """결과를 다시 보는 데 쓰는 ffprobe를 실행해 본다. 쓸 수 있으면 빈 글이다."""
    try:
        done = subprocess.run([ffprobe, "-version"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=PROBE_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return "허브에서 ffprobe를 실행할 수 없습니다"
    return "" if done.returncode == 0 else "허브의 ffprobe가 오류로 끝났습니다"


def build(cfg: AppConfig, receiver: StateReceiver) -> Client | None:
    """작업기 설정(환경변수)이 없으면 None이다. 설정은 있는데 쓸 수 없으면 까닭을 가진 대기열을 돌려주고 허브는 그대로 뜬다."""
    if not os.environ.get(QUEUE_ENV):
        return None
    queue, problem = queue_from_env(Path(cfg.record_root), require_mount=os.environ.get("REENCODE_WORKER_TEST_NOMOUNT") != "1")
    if queue is not None:
        problem = probe_problem(cfg.ffprobe)
    if problem:
        queue = None
    data_dir = cfg.hub_extensions_dir / NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    client = Client(cfg, data_dir, log, queue, problem)
    client.activity = receiver.activity
    client.unknown = sorted(receiver.peers)  # 첫 보고를 읽기 전에는 모른다
    client.placement = HubPlacement(client, FileDesk(cfg, receiver.store, receiver))
    return client
