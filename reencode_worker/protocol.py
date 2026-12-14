"""녹화기와 작업기가 주고받는 작업 폴더 규약. 표준 라이브러리만 쓴다. 양쪽이 같은 모듈을 쓴다.

/queue/
  requests/<키>.json   녹화기가 쓴다: 작업 요청
  cancel/<키>          녹화기가 쓴다: 작업 하나 취소
  control/busy.json    녹화기가 쓴다: 녹화·마무리 중인지, 녹화 중 동작, 사용자 일시정지(user_hold), 순번(심장박동).
                       사용자 일시정지 중이면 busy=true·mode=pause도 함께 적는다(user_hold를 모르는 옛 작업기도 멈추게)
  control/stop.json    녹화기가 쓴다: 사용자가 누른 정지. 다시 시작하면 지운다
  control/rescan.json  녹화기가 쓴다: 장치 다시 찾기
  state/<키>.json      작업기가 쓴다: 진행률·결과·검사
  worker/hello.json    작업기가 쓴다: 판, 찾은 인코더·장치, 정지 상태, 순번(심장박동)

키는 `<작업 번호>-<무작위 토큰 32자>`다. 녹화기는 자기가 발급한 토큰과 맞는 상태만 받는다
(저장해 둔 작업 목록이 초기화돼도 옛 결과가 새 작업에 붙지 않게).

양쪽 모두 상대가 쓴 파일을 믿지 않는다: 일반 파일인지(심볼릭 링크 거부), 링크 수, 크기, 판, 필드의 형과 범위를 본다.
하위 폴더(requests·control 등)가 심볼릭 링크이면 읽지도 쓰지도 않는다(작업 폴더 밖에 파일을 만들지 않게).
심장박동은 벽시계가 아니라 순번으로 본다. 읽는 쪽이 자기 단조 시계로 "순번이 마지막으로 바뀐 때"를 잰다(시계 차이에 흔들리지 않게).
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path, PurePosixPath
from typing import Any

VERSION = 1
MAX_BYTES = 512 * 1024  # 상태·요청 파일 한도. 능력 표가 든 hello가 가장 크다(수십 KB)
DIRS = ("requests", "cancel", "state", "control", "worker")
STAGING_NAME = ".reencode-staging"  # 녹화 폴더 안의 숨김 폴더. 작업기는 여기만 쓸 수 있다
SOURCE_EXT = (".mp4", ".ts")  # 후처리 원본으로 받는 확장자
MARK = ".re-"  # 결과 이름 규칙의 기본값: <원본 줄기>.re-<코덱>.<형식>. 이름으로 결과를 가려내지 않는다
CONTAINERS = {"mp4": "mp4", "mkv": "matroska"}  # 결과 파일 형식 → FFmpeg 출력 형식
STATES = ("queued", "running", "paused", "verifying", "done", "failed", "canceled")
TERMINAL = ("done", "failed", "canceled")
MODES = ("pause", "continue")  # 녹화·마무리 중일 때: 멈춤(기본) · 계속
CHECKS = ("codec", "duration", "decode_errors", "frames", "quality")
SPEEDS = ("fast", "balanced", "quality")
_KEY = re.compile(r"([1-9][0-9]{0,8})-([0-9a-f]{32})\Z")
TOKEN = re.compile(r"[0-9a-f]{32}\Z")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ProtocolError(ValueError):
    pass


# ---- 키 ----
def key(job_id: int, token: str) -> str:
    value = f"{int(job_id)}-{token}"
    if not _KEY.fullmatch(value):
        raise ProtocolError("작업 키가 틀립니다")
    return value


def parse_key(name: str) -> tuple[int, str] | None:
    m = _KEY.fullmatch(name)
    return (int(m.group(1)), m.group(2)) if m else None


# ---- 파일 ----
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)


def _open_subdir(root: int, name: str) -> int:
    """작업 폴더 안의 하위 폴더를 링크를 따라가지 않고 연다. 링크·폴더 아님은 ProtocolError, 없으면 FileNotFoundError."""
    try:
        fd = os.open(name, _DIR_FLAGS | os.O_NOFOLLOW, dir_fd=root)
    except FileNotFoundError:
        raise
    except OSError:  # 링크(ELOOP)·폴더 아님(ENOTDIR) 등
        raise ProtocolError(f"작업 폴더가 올바르지 않습니다: {name}") from None
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ProtocolError(f"작업 폴더가 올바르지 않습니다: {name}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def ensure_dirs(queue: Path) -> None:
    """작업 폴더와 하위 폴더를 만든다. 하위 폴더가 링크이거나 폴더가 아니면 ProtocolError(디스크 오류 등은 OSError)."""
    Path(queue).mkdir(parents=True, exist_ok=True, mode=0o700)
    root = os.open(queue, _DIR_FLAGS)
    try:
        for d in DIRS:
            try:
                os.mkdir(d, 0o700, dir_fd=root)
            except FileExistsError:
                pass
            os.close(_open_subdir(root, d))
    finally:
        os.close(root)


def _open_parent(path: Path) -> int | None:
    """path가 든 하위 폴더(DIRS 가운데 하나)를 폴더 fd로 연다. 작업 폴더나 하위 폴더가 없으면 None."""
    path = Path(path)
    sub = path.parent.name
    if sub not in DIRS or not path.name or path.name in (".", ".."):
        raise ProtocolError("작업 폴더 밖의 경로입니다")
    try:
        root = os.open(path.parent.parent, _DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ProtocolError(f"열 수 없는 파일입니다: {e.strerror}") from None
    try:
        return _open_subdir(root, sub)
    except FileNotFoundError:
        return None
    finally:
        os.close(root)


def write_json(path: Path, data: dict[str, Any], *, sync: bool = True) -> None:
    """임시 이름으로 다 쓰고 fsync한 뒤 rename한다(반쯤 쓴 파일을 읽지 않게). 하위 폴더 링크는 ProtocolError.
    임시 이름은 무작위이고 O_EXCL로 만든다(미리 둔 링크·파일을 열지 않는다). 본문 바이트는 판 1 그대로다.
    sync=False면 fsync를 건너뛴다(rename은 그대로라 반쯤 쓴 파일은 보이지 않는다). 이벤트 루프에서 자주 쓰고
    잃어도 다음 주기에 다시 쓰는 파일(busy.json)용이다. 디스크가 바쁠 때 루프가 fsync를 기다리지 않게 한다."""
    path = Path(path)
    body = json.dumps({"version": VERSION, **data}, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_BYTES:
        raise ProtocolError("파일이 너무 큽니다")
    dfd = _open_parent(path)
    if dfd is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path.parent))
    try:
        tmp = f".{path.name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600,
                     dir_fd=dfd)
        try:
            try:
                view = memoryview(body)
                while view:
                    view = view[os.write(fd, view):]
                if sync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)


def read_json(path: Path) -> dict[str, Any] | None:
    """상대가 쓴 JSON. 없으면 None. 일반 파일이 아니거나, 링크 수가 1이 아니거나, 크거나, 판이 다르면 ProtocolError.
    파일·하위 폴더 없음 말고는 OSError를 내지 않는다."""
    dfd = _open_parent(Path(path))
    if dfd is None:
        return None
    try:
        try:
            fd = os.open(Path(path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as e:  # 심볼릭 링크(ELOOP) 등
            raise ProtocolError(f"열 수 없는 파일입니다: {e.strerror}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ProtocolError("일반 파일이 아닙니다")
            if st.st_nlink != 1:
                raise ProtocolError("링크 수가 1이 아닌 파일입니다")
            if st.st_size > MAX_BYTES:
                raise ProtocolError("파일이 너무 큽니다")
            chunks, size = [], 0
            while size <= MAX_BYTES:
                chunk = os.read(fd, MAX_BYTES + 1 - size)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            if size > MAX_BYTES:
                raise ProtocolError("파일이 너무 큽니다")
            raw = b"".join(chunks)
        except OSError as e:
            raise ProtocolError(f"열 수 없는 파일입니다: {e.strerror}") from None
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        raise ProtocolError("JSON이 아닙니다") from None
    if not isinstance(data, dict):
        raise ProtocolError("JSON 객체가 아닙니다")
    if data.get("version") != VERSION:
        raise ProtocolError(f"판이 다릅니다({str(data.get('version'))[:10]}, 이 쪽은 {VERSION})")
    return data


def regular_file(path: Path) -> os.stat_result | None:
    """심볼릭 링크가 아니고 링크 수가 1인 일반 파일이면 stat, 아니면 None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None


# ---- 값 ----
def text(value: Any, limit: int = 400) -> str:
    """화면·로그에 낼 문자열. 제어 문자를 빼고 자른다(화면은 textContent로만 넣는다)."""
    return _CTRL.sub("", str(value if value is not None else ""))[:limit]


def num(value: Any, lo: float, hi: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if lo <= v <= hi else None


def integer(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if lo <= value <= hi else None


def safe_rel(rel: Any) -> str:
    """녹화 폴더 기준 상대 경로. 절대 경로·`..`·숨김 폴더(staging 포함)·다른 확장자를 거부한다."""
    if not isinstance(rel, str) or not rel or len(rel) > 1024 or "\x00" in rel or "\\" in rel:
        raise ProtocolError("원본 경로가 틀립니다")
    p = PurePosixPath(rel)
    if p.is_absolute() or any(part in ("", ".", "..") or part.startswith(".") for part in rel.split("/")):
        raise ProtocolError("원본 경로가 틀립니다")
    if p.suffix.lower() not in SOURCE_EXT:
        raise ProtocolError("처리할 수 없는 원본입니다")
    return str(p)


def resolve_source(root: Path, rel: Any) -> Path:
    """상대 경로를 녹화 폴더 안의 일반 파일로 푼다. 경로의 어느 마디도 심볼릭 링크면 거부한다."""
    clean = safe_rel(rel)
    cur = root
    for part in clean.split("/"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            raise ProtocolError("원본이 없습니다") from None
        if stat.S_ISLNK(st.st_mode):
            raise ProtocolError("원본 경로에 심볼릭 링크가 있습니다")
    if not stat.S_ISREG(st.st_mode):
        raise ProtocolError("원본이 일반 파일이 아닙니다")
    return cur


# ---- 요청(작업기가 검사) ----
def check_request(data: dict[str, Any], name_key: str) -> dict[str, Any]:
    """요청의 형과 범위. 능력 표(장치·방식 통과 여부)와 직접 인자는 작업기가 따로 본다."""
    job_id, token = data.get("id"), data.get("token")
    if integer(job_id, 1, 999_999_999) is None or not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ProtocolError("작업 번호나 토큰이 틀립니다")
    if key(job_id, token) != name_key:
        raise ProtocolError("파일 이름과 요청의 키가 다릅니다")
    container = data.get("container", "mp4")  # 형식이 없는 옛 요청은 MP4
    if container not in CONTAINERS:
        raise ProtocolError("결과 파일 형식이 틀립니다")
    out = {"id": job_id, "token": token, "source": safe_rel(data.get("source")), "kind": data.get("kind"), "container": container}
    if out["kind"] == "custom":
        args = data.get("args")
        if not isinstance(args, str) or not args.strip() or len(args) > 4000:
            raise ProtocolError("직접 적은 인자가 틀립니다")
        out["args"] = args
        return out
    if out["kind"] != "gui":
        raise ProtocolError("작업 종류가 틀립니다")
    for k in ("codec", "method", "speed", "rate"):
        if not isinstance(data.get(k), str) or len(data[k]) > 20:
            raise ProtocolError(f"{k} 값이 틀립니다")
        out[k] = data[k]
    device = data.get("device")
    if device is not None and (not isinstance(device, str) or len(device) > 64):
        raise ProtocolError("장치 값이 틀립니다")
    out["device"] = device
    out["quality"] = integer(data.get("quality"), 10, 45)
    out["bitrate"] = integer(data.get("bitrate"), 300, 100000)
    if out["quality"] is None or out["bitrate"] is None or out["speed"] not in SPEEDS:
        raise ProtocolError("품질·비트레이트·속도 값이 틀립니다")
    return out


# ---- 상태(녹화기가 검사) ----
def _source_info(v: Any) -> dict[str, Any]:
    v = v if isinstance(v, dict) else {}
    return {"codec": text(v.get("codec"), 16), "width": integer(v.get("width"), 1, 20000), "height": integer(v.get("height"), 1, 20000),
            "fps": num(v.get("fps"), 0, 1000) or 0.0, "frames": integer(v.get("frames"), 0, 10**9), "duration": num(v.get("duration"), 0, 10**7)}


def _verify(v: Any) -> dict[str, Any] | None:
    if not isinstance(v, dict) or not isinstance(v.get("checks"), dict):
        return None
    checks = {}
    for k in CHECKS:
        c = v["checks"].get(k)
        checks[k] = c if isinstance(c, bool) else None
    ssim = v.get("ssim") if isinstance(v.get("ssim"), list) else []
    return {"checks": checks, "frames": integer(v.get("frames"), 0, 10**9) or 0, "source_frames": integer(v.get("source_frames"), 0, 10**9),
            "duration": num(v.get("duration"), 0, 10**7), "source_duration": num(v.get("source_duration"), 0, 10**7),
            "decode_error_lines": integer(v.get("decode_error_lines"), 0, 10**9) or 0,
            "ssim": [num(x, 0, 1) for x in ssim[:5]], "ssim_min": num(v.get("ssim_min"), 0, 1) or 0.5}


def check_state(data: dict[str, Any], job_id: int, token: str) -> dict[str, Any]:
    """작업기가 쓴 상태를 녹화기 화면·처리에 쓸 깨끗한 값으로 바꾼다. 토큰이 다르면 ProtocolError."""
    if data.get("id") != job_id or data.get("token") != token:
        raise ProtocolError("상태 파일의 작업 키가 요청과 다릅니다")
    state = data.get("state")
    if state not in STATES:
        raise ProtocolError("상태 값이 틀립니다")
    return {"state": state, "detail": text(data.get("detail")), "progress": num(data.get("progress"), 0, 1) or 0.0,
            "fps": num(data.get("fps"), 0, 10000), "speed_x": num(data.get("speed_x"), 0, 10000), "eta": num(data.get("eta"), 0, 10**7),
            "command": text(data.get("command"), 4000), "encoder": text(data.get("encoder"), 64) or None,
            "encode_seconds": num(data.get("encode_seconds"), 0, 10**7), "verify": _verify(data.get("verify")),
            "worker_source_info": _source_info(data.get("source_info")), "requeued": data.get("requeued") is True,
            "seq": integer(data.get("seq"), 0, 10**12) or 0}


def check_hello(data: dict[str, Any]) -> dict[str, Any]:
    """작업기의 hello. 능력 표는 화면에 쓰는 필드만 골라 형을 맞춘다."""
    caps = data.get("caps") if isinstance(data.get("caps"), dict) else None
    clean_caps = None
    if caps is not None:
        rows = []
        for r in (caps.get("rows") if isinstance(caps.get("rows"), list) else [])[:300]:
            if not isinstance(r, dict):
                continue
            rates = []
            for x in (r.get("rates") if isinstance(r.get("rates"), list) else [])[:8]:
                if isinstance(x, dict):
                    rates.append({"rate": text(x.get("rate"), 8), "label": text(x.get("label"), 60), "ok": x.get("ok") is True,
                                  "detail": text(x.get("detail"), 300)})
            rows.append({"codec": text(r.get("codec"), 8), "codec_label": text(r.get("codec_label"), 20), "method": text(r.get("method"), 12),
                         "method_label": text(r.get("method_label"), 40), "encoder": text(r.get("encoder"), 40),
                         "device": text(r.get("device"), 64) or None, "device_label": text(r.get("device_label"), 100),
                         "state": r.get("state") if r.get("state") in ("ok", "failed", "missing", "mock") else "failed",
                         "detail": text(r.get("detail"), 300), "default_rate": text(r.get("default_rate"), 8), "rates": rates})
        devices = [{"id": text(d.get("id"), 64), "label": text(d.get("label"), 100)}
                   for d in (caps.get("devices") if isinstance(caps.get("devices"), list) else [])[:32] if isinstance(d, dict)]
        clean_caps = {"rows": rows, "devices": devices, "cpu_count": integer(caps.get("cpu_count"), 1, 4096) or 0,
                      "ffmpeg": text(caps.get("ffmpeg"), 200), "checked_at": num(caps.get("checked_at"), 0, 10**11)}
    stop_ack, rescan_ack = data.get("stop_ack"), data.get("rescan_ack")
    running = data.get("running")
    containers = data.get("containers") if isinstance(data.get("containers"), list) else ["mp4"]  # 형식을 알리지 않는 옛 작업기는 MP4만
    return {"seq": integer(data.get("seq"), 0, 10**12) or 0, "caps": clean_caps, "custom_allowed": data.get("custom_allowed") is True,
            "containers": [c for c in CONTAINERS if c in containers] or ["mp4"],
            "stopped": data.get("stopped") is True, "stop_ack": stop_ack if isinstance(stop_ack, str) and TOKEN.fullmatch(stop_ack) else None,
            "rescan_ack": rescan_ack if isinstance(rescan_ack, str) and TOKEN.fullmatch(rescan_ack) else None,
            "running": running if isinstance(running, str) and parse_key(running) else None, "paused": data.get("paused") is True,
            "pause_reason": text(data.get("pause_reason"), 200), "cpu_weight": integer(data.get("cpu_weight"), 1, 10000),
            "discovering": data.get("discovering") is True, "started_at": num(data.get("started_at"), 0, 10**11)}


def check_busy(data: dict[str, Any]) -> dict[str, Any]:
    return {"busy": data.get("busy") is True, "mode": data.get("mode") if data.get("mode") in MODES else "pause",
            "user_hold": data.get("user_hold") is True, "seq": integer(data.get("seq"), 0, 10**12) or 0}


def check_nonce(data: dict[str, Any]) -> str:
    nonce = data.get("nonce")
    if not isinstance(nonce, str) or not TOKEN.fullmatch(nonce):
        raise ProtocolError("요청 번호가 틀립니다")
    return nonce


class Heartbeat:
    """상대의 순번이 마지막으로 바뀐 때를 자기 단조 시계로 잰다."""

    def __init__(self) -> None:
        self.seq: int | None = None
        self.changed = time.monotonic()

    def see(self, seq: int) -> None:
        if seq != self.seq:
            self.seq, self.changed = seq, time.monotonic()

    def age(self) -> float:
        return time.monotonic() - self.changed if self.seq is not None else float("inf")
