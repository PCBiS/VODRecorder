"""작업기 실행: python -m reencode_worker. 설정은 환경변수로만 받는다(비밀값 없음)."""

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from .worker import Worker


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s reencode-worker %(message)s")
    log = logging.getLogger("reencode_worker")
    worker = Worker(
        queue=Path(os.environ.get("REENCODE_WORKER_QUEUE", "/queue")),
        root=Path(os.environ.get("REENCODE_WORKER_RECORDINGS", "/recordings")),
        ffmpeg=os.environ.get("REENCODE_WORKER_FFMPEG", "/opt/reencode/bin/ffmpeg"),
        ffprobe=os.environ.get("REENCODE_WORKER_FFPROBE", "/opt/reencode/bin/ffprobe"),
        log=log, mock=os.environ.get("REENCODE_WORKER_MOCK") == "1")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.close)
        await worker.run()

    asyncio.run(run())


if __name__ == "__main__":
    main()
