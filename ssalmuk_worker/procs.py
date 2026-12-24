"""자식 프로세스: pulseaudio(늘)와 Xvfb(xvfb 모드일 때만). 죽으면 10초 간격으로 다시 띄운다.
명령줄은 시청 핵심이 기대하는 것과 같다. 종료할 때 SIGTERM, 5초 뒤 SIGKILL. 표준 라이브러리만 쓴다."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import time
from typing import Callable

log = logging.getLogger("ssalmuk_worker.procs")

PULSE = ["pulseaudio", "--daemonize=no", "--exit-idle-time=-1", "--disallow-exit=yes", "-n", "--log-target=stderr",
         "--log-level=warning", "--load=module-null-sink sink_name=null sink_properties=device.description=null",
         "--load=module-native-protocol-unix socket=/tmp/pulse/native auth-anonymous=1"]
XVFB = ["Xvfb", ":99", "-screen", "0", "1600x900x24", "-nolisten", "tcp"]
RESTART_SEC = 10
STOP_SEC = 5


class Procs:
    def __init__(self, xvfb: bool = False, env: dict | None = None, mono: Callable[[], float] = time.monotonic,
                 spawn: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        self.cmds = {"pulseaudio": PULSE} | ({"xvfb": XVFB} if xvfb else {})
        self.env = env
        self.mono = mono
        self.spawn = spawn
        self.procs: dict[str, subprocess.Popen | None] = {n: None for n in self.cmds}
        self.dead_at: dict[str, float] = {}

    def _start(self, name: str) -> None:
        try:
            self.procs[name] = self.spawn(self.cmds[name], stdin=subprocess.DEVNULL, env=self.env,
                                          start_new_session=True)
        except OSError as e:
            self.procs[name] = None
            self.dead_at[name] = self.mono()
            log.error(f"{name}을(를) 띄우지 못함: {type(e).__name__}", extra={"event": "proc_spawn_failed"})

    def start(self) -> None:
        for name in self.cmds:
            self._start(name)

    def check(self) -> list[str]:
        """죽은 것을 10초 뒤 다시 띄운다. 다시 띄운 이름을 돌려준다."""
        restarted = []
        now = self.mono()
        for name, p in self.procs.items():
            if p is not None and p.poll() is None:
                continue
            if p is not None:
                log.warning(f"{name} 끝남(code {p.returncode})", extra={"event": "proc_exit"})
                self.procs[name] = None
                self.dead_at[name] = now
            if now - self.dead_at.get(name, now - RESTART_SEC) >= RESTART_SEC:
                self._start(name)
                restarted.append(name)
        return restarted

    def stop(self) -> None:
        live = [p for p in self.procs.values() if p is not None and p.poll() is None]
        for p in live:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        t0 = self.mono()
        while any(p.poll() is None for p in live) and self.mono() - t0 < STOP_SEC:
            time.sleep(0.1)
        for p in live:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                p.wait(timeout=5)
