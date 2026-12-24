"""python -m ssalmuk_worker.health: /watchq/status.json이 60초 안에 바뀌었고 자기가 쓴 일반 파일이면 0, 아니면 1."""

from __future__ import annotations

import os
import stat
import sys
import time

from . import protocol as P

MAX_AGE = 60


def check(queue: str, now: float | None = None) -> bool:
    try:
        root = P.open_root(queue)
    except P.ProtocolError:
        return False
    try:
        st = P.lstat(root, P.STATUS)
    finally:
        os.close(root)
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
        return False
    return (time.time() if now is None else now) - st.st_mtime <= MAX_AGE


def main() -> int:
    return 0 if check(os.environ.get("SSALMUK_QUEUE", "/watchq")) else 1


if __name__ == "__main__":
    sys.exit(main())
