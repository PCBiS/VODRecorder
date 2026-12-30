"""설치된 플랫폼과 허브를 독립된 세션으로 실행한다."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import errno
import logging
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from .core import childenv, installed, link, roles
from .core.config import AppConfig, ConfigError, check_socket
from .core.locks import InstanceLock
from .platforms import registry

log = logging.getLogger(__name__)
PLATFORM_GRACE, HUB_GRACE = 75, 15
PREFIX = "LIVE_RECORDER_"
PIPE = PREFIX + "PARENT_FD"
SHARED = "FFMPEG FFPROBE MAX_CONNECTIONS ALLOW_HTTP".split()
HUB = "ADMIN_USER ADMIN_PASSWORD ALLOWED_WEB_HOSTS API_KEYS PROXY_SECRET SETUP_CODE TRUSTED_PROXIES TELEGRAM_API_BASE NOTIFY_LABEL".split()
PLATFORM = "RECEIVER_CMD API_BASE ALLOWED_HOSTS USER_STATUS_URL LINK_INTERVAL YTDLP_BACKEND YTDLP_REPLACE".split()


def check_legacy(root: Path) -> None:
    from .splitmigrate import convert

    marks = [*convert._source_db_paths(root), root / "secrets", root / "ext",
             *(root / name for name, *_ in convert.PLATFORM_DATA_PATHS)]
    if any(os.path.lexists(p) for p in marks):
        # 한 프로세스는 기본 플랫폼이 있어야 뜬다. 허브만 든 이미지에서는 권하지 않는다
        one = (f" 한 프로세스로 계속 쓰려면 {roles.ENV_ROLE}={roles.ALL}을 주십시오"
               if registry.DEFAULT in installed.platforms() else "")
        raise ConfigError("옛 한 프로세스 자료가 있습니다. 사본을 python -m live_recorder.splitmigrate convert "
                          "--source <사본> --out <새 폴더>로 옮긴 뒤 새 폴더에서 실행하십시오"
                          "(docs/INSTALL.md의 \"0.4.1에서 올리기\")." + one)


def _private(folder: Path) -> None:
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ConfigError("플랫폼과 비밀 폴더는 실행 사용자 소유이고 권한이 0700이어야 합니다")


def _secret(folder: Path) -> link.Secret:
    _private(folder)
    _private(folder / "secrets")
    path = folder / "secrets/link-secret"
    if not os.path.lexists(path):
        with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
            tmp.write(secrets.token_urlsafe(32).encode("ascii"))
            tmp.flush()
            os.fsync(tmp.fileno())
            with contextlib.suppress(FileExistsError):
                os.link(tmp.name, path)
    if path.is_file() and not path.is_symlink():
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 4096):
                with contextlib.suppress(ValueError):
                    return link.Secret.from_text(file.read(4097).decode())
    raise ConfigError("접점 비밀 파일의 형식·소유자·권한(0600)·길이를 확인하십시오")


def _environment(cfg: AppConfig, names: tuple[str, ...], host: str, port: int) -> dict[str, dict[str, str]]:
    common = {k: v for k, v in os.environ.items()
              if k in childenv.PASS_NAMES or (k.startswith(tuple(childenv.PASS_PREFIXES)) and not k.startswith(PREFIX))}
    common.update(LIVE_RECORDER_DATA_DIR=str(cfg.data_dir), LIVE_RECORDER_RECORD_ROOT=str(cfg.record_root),
                  LIVE_RECORDER_LOG_DIR=str(cfg.log_dir))
    platforms = PLATFORM + [p.upper() + suffix for p in names for suffix in ("", "_BASE")]
    known = set(SHARED + HUB + platforms + "HOST PORT DATA_DIR RECORD_ROOT LOG_DIR ROLE PLATFORM".split())
    for key in os.environ:
        if key.startswith(PREFIX) and key[len(PREFIX):] not in known:
            raise ConfigError(f"실행기가 전달할 수 없는 환경변수입니다: {key}")

    def select(keys, *extra):
        return {k: os.environ[k] for k in [*(PREFIX + n for n in SHARED + keys), *extra] if k in os.environ}

    hub = dict(common, **select(HUB, "REENCODE_WORKER_QUEUE", "REENCODE_WORKER_TEST_NOMOUNT", "REENCODE_ALLOW_CUSTOM"),
               LIVE_RECORDER_ROLE=roles.HUB, LIVE_RECORDER_HOST=host, LIVE_RECORDER_PORT=str(port))
    hub["LIVE_RECORDER_HUB_PLATFORMS"] = ",".join(f"{p}=unix:{cfg.data_dir / p / 'link.sock'}" for p in names)
    address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    url = f"http://[{address}]:{port}" if ":" in address else f"http://{address}:{port}"
    result = {"hub": hub}
    for name in names:
        folder = cfg.data_dir / name
        path = str(folder / "secrets/link-secret")
        hub[roles.ENV_LINK_SECRET_FILE + "_" + name.upper()] = path
        result[name] = dict(common, **select(platforms, "CHAT_WORKER_QUEUE", "CHAT_DATA", "CHAT_DEV_CHANNEL",
                                             "CHAT_DEV_NAME", "SSALMUK_WORKER_QUEUE", "SSALMUK_WORKER_TEST_NOMOUNT"),
                            LIVE_RECORDER_ROLE=roles.PLATFORM, LIVE_RECORDER_PLATFORM=name, LIVE_RECORDER_HUB_URL=url,
                            LIVE_RECORDER_LINK_SECRET_FILE=path, LIVE_RECORDER_LINK_SOCKET=str(folder / "link.sock"))
    return result


def watch_parent(server: Any) -> None:
    """부모만 쓰는 끝을 쥔다. 기동 도중이면 lifespan 정리가 가능한 때까지 기다린다."""
    value = os.environ.pop(PIPE, None)
    if value is None:
        return
    fd = int(value)
    os.set_inheritable(fd, False)

    def watch():
        with os.fdopen(fd, "rb") as pipe:
            pipe.read(1)
        while not server.started:
            time.sleep(0.05)
        server.should_exit = True  # uvicorn이 SIGTERM을 받았을 때와 같은 정리 경로

    threading.Thread(target=watch, daemon=True).start()


def _idle(folder: Path) -> bool:
    try:
        uri = (folder / "recorder.sqlite3").as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            return db.execute("SELECT 1 FROM sessions WHERE ended_at IS NULL UNION ALL "
                              "SELECT 1 FROM channel_state WHERE state='recording' LIMIT 1").fetchone() is None
    except sqlite3.Error:
        return False


def restart(cfg: AppConfig, args) -> int:
    name = roles.resolve(roles.PLATFORM, args.platform, {}, installed.platforms).platform
    folder = cfg.data_dir / name
    lock = folder / "instance.lock"
    outer = cfg.data_dir / "instance.lock"
    if not InstanceLock.held(outer) or not InstanceLock.held(lock) or outer.read_bytes() == lock.read_bytes():
        raise ConfigError("실행기와 해당 플랫폼이 실행 중인지 확인하십시오")
    try:
        pid = int(lock.read_text())
    except ValueError:
        raise ConfigError("플랫폼의 실행 번호를 읽을 수 없습니다") from None
    if not args.force and not _idle(folder):
        raise ConfigError("녹화 중이거나 상태를 알 수 없습니다. 강제로 다시 시작하려면 --force를 주십시오")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        try:
            tmp.write(f"{pid} {int(args.force)}".encode())
            tmp.flush()
            os.replace(tmp.name, folder / "restart.request")
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    print("다시 시작을 요청했습니다")
    return 0


@dataclass
class Child:
    name: str
    env: dict[str, str] = field(repr=False)
    process: subprocess.Popen | None = None
    writer: int = -1
    started: float = 0
    due: float = 0
    delay: int = 0
    restarting: bool = False

    def failed(self, now: float) -> None:
        if now - self.started > 60:
            self.delay = 0
        delay = min(60, self.delay * 2 or 1)
        if not self.delay or (self.delay < 60 and delay == 60):
            log.error("%s 실행이 끝났습니다. %d초 뒤 다시 시작합니다", self.name, delay)
        self.delay, self.due = delay, now + delay

    def poll(self) -> bool:
        if self.process is None:
            return False
        if self.process.poll() is None:
            return True
        os.close(self.writer)
        self.process = None
        return False

    def tick(self, root: Path, command: list[str], now: float) -> None:
        if self.process is not None:
            if self.poll():
                if self.restarting:
                    if now >= self.due:
                        self.kill()
                elif self.name != "hub":
                    self.request(root / self.name, now)
                return
            if not self.restarting:
                self.failed(now)
                return
            self.restarting, self.delay, self.due = False, 0, 0
        if now >= self.due:
            self.started = now
            try:
                reader, self.writer = os.pipe()
                try:
                    self.process = subprocess.Popen(command, env={**self.env, PIPE: str(reader)},
                                                    start_new_session=True, pass_fds=(reader,))
                finally:
                    os.close(reader)
                    if self.process is None:
                        os.close(self.writer)
            except OSError:
                self.failed(now)

    def request(self, folder: Path, now: float) -> None:
        path = folder / "restart.request"
        assert self.process
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return
            with path.open("rb") as source:
                request = source.read(64)
            path.unlink()
        except OSError:
            return
        pid = self.process.pid
        if request == f"{pid} 1".encode() or (request == f"{pid} 0".encode() and _idle(folder)):
            self.restarting, self.due = True, now + PLATFORM_GRACE
            self.process.terminate()
        else:
            log.warning("%s 다시 시작을 거부했습니다. 대상이나 녹화 상태가 바뀌었습니다", self.name)

    def kill(self) -> None:
        if self.process:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)


def _stop(children: list[Child], grace: float) -> None:
    deadline = time.monotonic() + grace
    for child in children:
        if child.process and not child.restarting:
            child.process.terminate()
    while any(child.poll() for child in children) and time.monotonic() < deadline:
        time.sleep(0.05)
    for child in children:
        if child.poll():
            child.kill()
            child.process.wait()
            child.poll()


def _loop(root: Path, environments: dict[str, dict[str, str]], command: list[str]) -> None:
    hub, *platforms = [Child(name, env) for name, env in environments.items()]
    stopping = False

    def shutdown(*_):
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        while not stopping:
            for child in [hub, *platforms]:
                if not stopping:
                    child.tick(root, command, time.monotonic())
            until = time.monotonic() + 1
            while not stopping and time.monotonic() < until:
                time.sleep(0.05)
    finally:
        _stop(platforms, PLATFORM_GRACE)
        _stop([hub], HUB_GRACE)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run(cfg: AppConfig, host: str, port: int, quiet: bool) -> None:
    root = cfg.data_dir
    check_legacy(root)
    names = installed.platforms()
    if not names:
        raise ConfigError("설치된 플랫폼이 없습니다")
    for name in names:
        check_socket(str(root / name / "link.sock"), directory=False)
    if not 0 <= port <= 65535 or not host:
        raise ConfigError("허브 주소와 포트를 확인하십시오")
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
            port = probe.getsockname()[1]
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE or not port or not InstanceLock.held(root / "hub/instance.lock"):
                raise ConfigError("허브 주소와 포트를 쓸 수 없습니다") from None
    environments = _environment(cfg, names, host, port)
    lock = InstanceLock(root / "instance.lock")
    lock.acquire()
    try:
        check_legacy(root)
        seen: list[link.Secret] = []
        for name in names:
            secret = _secret(root / name)
            if any(secret.same_as(other) for other in seen):
                raise ConfigError("플랫폼마다 다른 접점 비밀을 써야 합니다")
            seen.append(secret)
        command = [sys.executable, "-m", "live_recorder", "web"] + (["--quiet"] if quiet else [])
        _loop(root, environments, command)
    finally:
        lock.release()
