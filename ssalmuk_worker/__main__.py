"""python -m ssalmuk_worker: 시청 작업기 진입점.

끝 코드: 0 정상, 2 설정 오류(샌드박스 끔, 프록시 환경 어긋남, 계정 다름, 큐 폴더 안전하지 않음), 3 잠금 실패, 1 그 밖.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Mapping

from . import netenv

log = logging.getLogger("ssalmuk_worker")

_SANDBOX_OFF = ("0", "false", "no", "off")


def preflight(environ: Mapping[str, str], policy_path: Path = netenv.POLICY_PATH) -> tuple[int, str]:
    """기동 전 점검. (끝 코드, 사유 코드). 통과면 (0, ok). 값은 사유에 넣지 않는다."""
    if environ.get("CHROME_SANDBOX", "1").strip().lower() in _SANDBOX_OFF:
        return 2, "sandbox_off"
    if environ.get("SSALMUK_ACCOUNT", "main") != "main":
        return 2, "account"
    ok, code = netenv.check(environ, policy_path)
    if not ok:
        return 2, code
    return 0, "ok"


def settings(environ: Mapping[str, str]) -> dict:
    dev = environ.get("SSALMUK_DEV", "0") == "1"
    mode = environ.get("SSALMUK_MODE", "headless") if dev else "headless"
    return {"queue": Path(environ.get("SSALMUK_QUEUE", "/watchq")), "data": Path(environ.get("SSALMUK_DATA", "/data")),
            "dev": dev, "mode": mode if mode in ("headless", "xvfb") else "headless",
            "core_sha256": environ.get("SSALMUK_CORE_SHA256") or None}


def main(argv: list[str] | None = None, environ: Mapping[str, str] | None = None,
         policy_path: Path = netenv.POLICY_PATH) -> int:
    env = os.environ if environ is None else environ
    argv = sys.argv[1:] if argv is None else argv
    code, why = preflight(env, policy_path)
    if code:
        print(f"ssalmuk_worker: 기동 거부 {why}", file=sys.stderr)
        return code
    from chzzk_log_ssalmuk import cookies, logsetup

    from . import worker as W
    from .procs import Procs

    cfg = settings(env)
    W.set_sandbox_hint()
    W.scrub_channel_env()
    found = cookies.scrub_env()
    W.prepare_runtime_dirs()
    os.umask(0o077)
    (cfg["data"] / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    logsetup.setup_logging(cfg["data"] / "logs" / "worker.log")
    if argv:
        log.warning("작업기는 명령줄 인자를 보지 않음(다른 모듈은 entrypoint를 통째로 바꿔 띄운다)",
                    extra={"event": "argv_ignored"})
    if found:
        log.warning(cookies.ENV_WARNING, extra={"event": "cookie_env"})
    worker = W.Worker(cfg["queue"], cfg["data"], dev=cfg["dev"], mode=cfg["mode"], core_sha256=cfg["core_sha256"],
                      procs=Procs(xvfb=cfg["mode"] == "xvfb"))

    async def run() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.close)
        return await worker.run()

    try:
        return asyncio.run(run())
    except W.WorkerExit as e:
        log.error(f"기동 거부: {e.reason}", extra={"event": "worker_exit"})
        return e.code
    except Exception:
        log.exception("작업기 오류", extra={"event": "worker_crash"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
