"""로그 설정(JSON 줄 파일 + 표준 출력). 표준 라이브러리만 쓴다(웹 의존성 없이 핵심을 쓰는 프로그램도 가져다 쓴다).

로그 파일 경로는 import 때 정하지 않고 setup_logging(log_file)의 인자로만 받는다.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 5
QUIET_LOGGERS = ("uvicorn.access", "asyncio")  # 로거 이름일 뿐이라 해당 패키지를 가져오지 않는다


class JsonFormatter(logging.Formatter):
    """한 줄에 JSON 객체 하나. 시각은 한국 시각, extra의 event·fields를 그대로 싣는다."""

    def format(self, r: logging.LogRecord) -> str:
        d = {"ts": datetime.fromtimestamp(r.created, KST).isoformat(timespec="seconds"),
             "level": r.levelname, "logger": r.name, "msg": r.getMessage()}
        if getattr(r, "event", None):
            d["event"] = r.event
        if getattr(r, "fields", None):
            d["fields"] = r.fields
        if r.exc_info:
            d["exc"] = self.formatException(r.exc_info)[-2000:]
        return json.dumps(d, ensure_ascii=False, default=str)


def setup_logging(log_file: Path, stdout: bool = True) -> None:
    """루트 로거의 처리기를 회전 파일(JSON 줄, 5 MiB×5)과 표준 출력(짧은 글)으로 갈아 끼운다."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    fh.setFormatter(JsonFormatter())
    handlers: list[logging.Handler] = [fh]
    if stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%H:%M:%S"))
        handlers.append(sh)
    root.handlers = handlers
    for noisy in QUIET_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)
