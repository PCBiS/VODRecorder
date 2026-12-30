"""실행 진입점: `python -m live_recorder.splitmigrate {preview|convert|verify} ...`."""

from __future__ import annotations

import sys

from .convert import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
