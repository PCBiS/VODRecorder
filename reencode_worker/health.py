"""작업기 상태 검사(이미지 HEALTHCHECK). 자기 hello.json이 최근에 쓰였는지만 본다."""

import os
import sys
import time
from pathlib import Path

hello = Path(os.environ.get("REENCODE_WORKER_QUEUE", "/queue")) / "worker" / "hello.json"
try:
    age = time.time() - hello.stat().st_mtime
except OSError:
    sys.exit(1)
sys.exit(0 if age < 30 else 1)
