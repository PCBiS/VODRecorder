"""녹화기 쪽 후처리 대기열. 인코딩은 작업기 컨테이너가 하고, 녹화기는 작업 폴더로 요청·제어만 한다.

녹화기가 하는 일: 설정, 작업 요청 쓰기, 취소·정지·다시 시작·일시정지·이어서 하기·다시 찾기 요청,
녹화 중 여부와 사용자 일시정지 알리기(busy.json, 순번이 심장박동),
작업기가 쓴 상태 읽기, 결과를 다시 보고(자기 ffprobe) 원본 옆으로 옮기기, 원본 지우기.
작업기가 쓴 파일은 믿지 않는다: 규약 모듈로 형·범위·토큰을 맞추고, 결과는 링크 수 1인 일반 파일만 받고, 덮어쓰지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any

from reencode_worker import caps as caps_mod
from reencode_worker import custom, media
from reencode_worker.protocol import (CONTAINERS, MARK, MODES, SOURCE_EXT, SPEEDS, STAGING_NAME, Heartbeat, ProtocolError, check_hello, check_state,
                                      ensure_dirs, key, read_json, regular_file, resolve_source, write_json)

QUEUE_ENV = "REENCODE_WORKER_QUEUE"
# while_recording: 녹화·마무리 중일 때 — pause(멈춤, 기본) · continue(계속, 작업기 CPU 가중치는 compose에서 낮게)
DEFAULT_CONFIG = {"enabled": False, "codec": "hevc", "method": "software", "device": None, "speed": "balanced", "quality": 26,
                  "rate": None, "bitrate": caps_mod.DEFAULT_BITRATE, "keep_original": True, "while_recording": "pause",
                  "custom_enabled": False, "custom_args": "", "container": "mp4", "name_template": "{name}" + MARK + "{codec}",
                  "min_saving": 20}
# min_saving: 결과가 원본보다 이만큼(%) 이상 작지 않으면 원본을 지우지 않고 로그에 경고한다(결과도 지우지 않는다). 0이면 보지 않는다
MIN_SAVING_MAX = 90
OLD_MODES = {"low": "continue", "ignore": "continue"}  # 옛 값(멈춤·계속 둘만 둔다)
DONE = ("done", "failed", "canceled")
ACTIVE = ("queued", "waiting", "running", "paused", "verifying")
PROBE_MAX = 40  # 한 번에 읽어 볼 영상 수(파일 탭이 나눠서 묻는다)
SPEEDS_KEEP = 30  # 걸리는 시간 어림에 쓰는 끝난 작업 수
# 끝난 작업을 목록에서 빼는 때(완료·취소는 30분 뒤 목록에서 빼고 로그로만 남긴다). 실패는 확인할 때까지 남긴다
KEEP_FINISHED = 30 * 60
PRUNE_STATES = ("done", "canceled")
HELLO_STALE = 15.0
MEDIA_EXT = (*SOURCE_EXT, ".mkv")  # 파일 탭에서 영상으로 보는 확장자. MKV는 결과 형식으로만 쓰고 원본으로는 받지 않는다
NAME_FIELDS = ("name", "codec")
NAME_MAX = 100
_NAME_BAD = re.compile(r"[/\\\x00-\x1f\x7f]")


def check_template(value) -> str:
    """원본을 그대로 둘 때 결과 이름 규칙. {name}=원본 이름(확장자 뺌), {codec}=코덱. 확장자는 파일 형식이 붙인다."""
    t = str(value or "").strip()
    if not t or len(t) > NAME_MAX:
        raise JobError(f"결과 이름 규칙은 1~{NAME_MAX}자로 적습니다")
    if _NAME_BAD.search(t):
        raise JobError("결과 이름 규칙에 / \\ 나 제어 문자는 쓸 수 없습니다")
    fields = re.findall(r"\{([^{}]*)\}", t)
    rest = re.sub(r"\{(name|codec)\}", "", t)
    if any(f not in NAME_FIELDS for f in fields) or "{" in rest or "}" in rest:
        raise JobError("결과 이름 규칙에는 {name}과 {codec}만 쓸 수 있습니다")
    if "name" not in fields:
        raise JobError("결과 이름 규칙에 {name}이 있어야 합니다(원본마다 다른 이름이 되게)")
    if not t.replace("{name}", "").strip():
        raise JobError("결과 이름 규칙이 원본 이름과 같습니다. {name} 앞뒤에 무언가를 붙이세요")
    if t.startswith("."):
        raise JobError("결과 이름이 .으로 시작하면 숨김 파일이 됩니다")
    if ".raw." in t.lower():
        raise JobError("결과 이름에 .raw.는 쓸 수 없습니다(녹화기가 마무리 전 파일로 봅니다)")
    return t


def result_name(template: str, stem: str, codec: str, container: str) -> str:
    return template.replace("{codec}", codec).replace("{name}", stem) + "." + container


class JobError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def queue_from_env(root: Path, require_mount: bool = True) -> tuple[Path | None, str]:
    """compose가 남긴 흔적으로 작업기 설정을 판단한다: 환경변수, 그 경로가 마운트이고 쓸 수 있음, staging 폴더."""
    value = os.environ.get(QUEUE_ENV)
    if not value:
        return None, f"환경변수 {QUEUE_ENV}가 없습니다"
    path = Path(value)
    if require_mount and not os.path.ismount(path):
        return None, f"{value}가 마운트가 아닙니다"
    if not os.access(path, os.W_OK):
        return None, f"{value}에 쓸 수 없습니다"
    if not (root / STAGING_NAME).is_dir():
        return None, f"녹화 폴더에 {STAGING_NAME} 폴더가 없습니다"
    try:
        ensure_dirs(path)
    except (OSError, ProtocolError) as e:  # ProtocolError(하위 폴더가 링크 등)에는 strerror가 없다
        return None, f"작업 폴더를 만들 수 없습니다: {getattr(e, 'strerror', None) or str(e)}"
    return path, ""


class Client:
    def __init__(self, cfg, data_dir: Path, log, queue: Path | None = None, problem: str = "", keep_finished: float = KEEP_FINISHED):
        self.cfg, self.log = cfg, log
        self.keep_finished = keep_finished
        self.root = Path(cfg.record_root)
        self.staging = self.root / STAGING_NAME
        self.ffprobe = cfg.ffprobe  # 녹화기 자기 ffprobe(작업기의 것을 쓰지 않는다)
        self.queue, self.problem = queue, problem
        self.state_path, self.config_path, self.caps_path = data_dir / "jobs.json", data_dir / "config.json", data_dir / "caps.json"
        self.speeds_path = data_dir / "speeds.json"  # 끝난 작업의 속도(목록에서 빠져도 걸리는 시간 어림에 쓴다)
        self.hold_path = data_dir / "hold.json"  # 사용자 일시정지(녹화기가 다시 떠도 유지한다)
        self.next_id_path = data_dir / "next_id.json"  # 목록에서 뺀 작업의 번호를 다시 쓰지 않게(jobs.json은 옛 판도 읽게 목록 그대로)
        self.config = dict(DEFAULT_CONFIG)
        try:
            saved = json.loads(self.config_path.read_text(encoding="utf-8"))
            self.config.update({k: v for k, v in saved.items() if k in DEFAULT_CONFIG})
        except (OSError, ValueError):
            pass
        if self.config.get("container") not in CONTAINERS:
            self.config["container"] = "mp4"
        try:
            self.config["name_template"] = check_template(self.config.get("name_template"))
        except JobError:
            self.config["name_template"] = DEFAULT_CONFIG["name_template"]
        self.config["while_recording"] = OLD_MODES.get(self.config.get("while_recording"), self.config.get("while_recording"))
        if self.config["while_recording"] not in MODES:
            self.config["while_recording"] = "pause"
        self.caps: dict | None = None  # 작업기가 마지막으로 보낸 능력 표(검사한 것)
        try:
            self.caps = json.loads(self.caps_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.jobs: list[dict[str, Any]] = []
        self._next_id = 1
        self.root_real = Path(os.path.realpath(self.root))
        try:
            saved_speeds = json.loads(self.speeds_path.read_text(encoding="utf-8"))
            self.speeds: list[dict] = [x for x in saved_speeds if isinstance(x, dict)][-SPEEDS_KEEP:] if isinstance(saved_speeds, list) else []
        except (OSError, ValueError):
            self.speeds = []
        self._probe_sem: asyncio.Semaphore | None = None
        try:
            self.user_paused = json.loads(self.hold_path.read_text(encoding="utf-8")).get("paused") is True
        except (OSError, ValueError, AttributeError):
            self.user_paused = False
        self._load()
        # 녹화 중 판단(다운로드의 녹화 중 멈춤과 같은 기준): 세션 단위 사건 + 저장소의 열린·마무리 전 세션
        self.recording: set[tuple] = set()
        self.finalizing: set = set()
        self.activity = None
        self.channel_dirs = None
        self._store_busy = {"recording": 0, "finalizing": 0}
        self._activity_error = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self.busy_seq = 0
        self.hello: dict | None = None
        self.hello_hb = Heartbeat()
        self._bad: set[str] = set()
        self._probe_cache: dict[tuple, dict] = {}
        self.stop_nonce: str | None = None
        self.rescan_nonce: str | None = None
        if self.queue is not None:
            try:
                data = read_json(self.queue / "control" / "stop.json")
                self.stop_nonce = data.get("nonce") if data else None
            except ProtocolError:
                self.stop_nonce = None

    # ---- 저장 ----
    def _load(self) -> None:
        try:
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for job in saved if isinstance(saved, list) else []:
            if not isinstance(job, dict) or not isinstance(job.get("id"), int):
                continue
            if not job.get("token") and job.get("state") not in DONE:
                job["state"], job["detail"] = "failed", "작업기 분리 전 방식의 작업이라 끝내지 못했습니다"
            self.jobs.append(job)
        self._next_id = max((j["id"] for j in self.jobs), default=0) + 1
        try:
            saved_next = json.loads(self.next_id_path.read_text(encoding="utf-8"))
            if isinstance(saved_next, int) and saved_next > self._next_id:
                self._next_id = saved_next
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs[-200:], ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)
        tmp = self.next_id_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._next_id), encoding="utf-8")
        os.replace(tmp, self.next_id_path)

    @staticmethod
    def summary(job: dict) -> str:
        """로그에 남길 작업 기록 한 줄(목록에서 빠진 뒤에는 이것만 남는다)."""
        def when(t):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if isinstance(t, (int, float)) else "-"
        checks = ((job.get("verify") or {}).get("checks") or {})
        verify = ",".join(f"{k}={'통과' if v is True else '실패' if v is False else '못함'}" for k, v in checks.items()) or "-"
        how = f"직접 인자({job.get('custom_args', '')})" if job.get("codec") == "custom" else \
            f"{job.get('codec')}/{job.get('method')} 속도 {job.get('speed')} 품질 {job.get('quality')} {job.get('rate') or ''}".rstrip()
        return (f"작업 {job.get('id')} [{job.get('state')}] {'자동' if job.get('auto') else '수동'} | {job.get('source')} → {job.get('output')} | "
                f"{how} 인코더 {job.get('encoder')} | 원본 {job.get('source_bytes')}B 결과 {job.get('output_bytes')}B | "
                f"인코딩 {job.get('encode_seconds')}초 | 검증 {verify} | 넣음 {when(job.get('created_at'))} 시작 {when(job.get('started_at'))} "
                f"끝 {when(job.get('ended_at'))} | {job.get('detail') or ''}")

    def _prune(self, now: float | None = None) -> int:
        """완료·취소된 지 keep_finished가 지난 작업을 목록에서 뺀다. 빼는 작업의 기록은 로그에 남긴다.
        _loop에서 _poll 다음에만 부른다(_poll은 목록을 도는 중에 기다린다)."""
        now = time.time() if now is None else now
        gone = [j for j in self.jobs if j["state"] in PRUNE_STATES
                and now - (j.get("ended_at") or j.get("created_at") or 0) >= self.keep_finished]
        if not gone:
            return 0
        for j in gone:
            self.log.info("후처리 작업 기록을 목록에서 뺐다(끝난 뒤 %d분 지남): %s", self.keep_finished // 60, self.summary(j))
        ids = {id(j) for j in gone}
        self.jobs = [j for j in self.jobs if id(j) not in ids]
        self._save()
        return len(gone)

    def remove(self, job_id: int | None = None, states: Any = DONE) -> int:
        """끝난 작업(완료·실패·취소)을 목록에서 직접 뺀다. 파일(결과·.failed·원본)은 건드리지 않는다. 기록은 로그에 남긴다.
        job_id가 없으면 states에 든 끝난 작업을 모두 뺀다. 이벤트 루프에서만 부른다(목록은 바꿔 끼워 _poll이 돌던 목록을 건드리지 않는다)."""
        if job_id is not None:
            job = next((j for j in self.jobs if j["id"] == job_id), None)
            if job is None:
                raise JobError("없는 작업입니다", 404)
            if job["state"] not in DONE:
                raise JobError("끝나지 않은 작업은 목록에서 뺄 수 없습니다. 먼저 취소하십시오", 409)
            gone = [job]
        else:
            want = {s for s in (states or ()) if s in DONE}
            gone = [j for j in self.jobs if j["state"] in want]
        for j in gone:
            self.log.info("후처리 작업 기록을 목록에서 뺐다(직접 뺌): %s", self.summary(j))
        if gone:
            ids = {id(j) for j in gone}
            self.jobs = [j for j in self.jobs if id(j) not in ids]
            self._save()
        return len(gone)

    def _once(self, what: str, msg: str, *args: Any) -> None:
        if what not in self._bad:
            self._bad.add(what)
            self.log.warning(msg, *args)

    # ---- 작업기 ----
    def worker_status(self) -> dict[str, Any]:
        if self.queue is None:
            return {"state": "unconfigured", "detail": self.problem, "stop": "none", "user_paused": False}
        h = self.hello
        if h is None:
            return {"state": "absent", "detail": "작업기 소식이 아직 없습니다", "stop": "requested" if self.stop_nonce else "none",
                    "user_paused": self.user_paused}
        age = self.hello_hb.age()
        stop = "none"
        if self.stop_nonce:
            stop = "stopped" if h["stop_ack"] == self.stop_nonce and h["stopped"] else "requested"
        elif h["stopped"]:
            stop = "resuming"
        return {"state": "stale" if age > HELLO_STALE else "ok", "age": round(age, 1) if age != float("inf") else None, "stop": stop,
                "paused": h["paused"], "pause_reason": h["pause_reason"], "running": h["running"], "custom_allowed": h["custom_allowed"],
                "cpu_weight": h["cpu_weight"], "discovering": h["discovering"], "started_at": h["started_at"],
                "rescan_pending": bool(self.rescan_nonce and h["rescan_ack"] != self.rescan_nonce), "user_paused": self.user_paused,
                "detail": "" if age <= HELLO_STALE else f"작업기가 {int(age)}초째 응답하지 않습니다"}

    def containers(self) -> list[str]:
        """작업기가 만들 수 있다고 알린 결과 형식. 소식이 없으면 MP4만(옛 작업기는 형식을 알리지 않는다)."""
        return self.hello["containers"] if self.hello is not None else ["mp4"]

    def custom_allowed(self) -> bool:
        """녹화기와 작업기 둘 다 허용해야 한다. 작업기 소식이 없으면 녹화기 쪽만 본다(실행 때 작업기가 다시 판정한다)."""
        if not custom.allowed(custom.ALLOW_ENV):
            return False
        return self.hello["custom_allowed"] if self.hello is not None else True

    def stop(self) -> dict:
        if self.queue is None:
            raise JobError("작업기 설정이 없습니다: " + self.problem)
        nonce = secrets.token_hex(16)
        try:
            write_json(self.queue / "control" / "stop.json", {"nonce": nonce, "at": time.time()})
        except ProtocolError:
            raise JobError("작업 폴더가 올바르지 않습니다", 409) from None
        self.stop_nonce = nonce
        self.log.info("후처리 작업기 정지를 요청했다")
        return self.worker_status()

    def resume(self) -> dict:
        if self.queue is None:
            raise JobError("작업기 설정이 없습니다: " + self.problem)
        (self.queue / "control" / "stop.json").unlink(missing_ok=True)
        self.stop_nonce = None
        self.log.info("후처리 작업기를 다시 시작했다")
        return self.worker_status()

    def pause(self) -> dict:
        """사용자 일시정지(작업기 전체): 돌던 작업의 FFmpeg를 멈추고(만들던 파일은 그대로) 새 작업도 시작하지 않는다.
        busy.json으로 알린다(busy=true·mode=pause도 함께 적어 user_hold를 모르는 옛 작업기도 멈춘다)."""
        if self.queue is None:
            raise JobError("작업기 설정이 없습니다: " + self.problem)
        self._set_hold(True)
        self.log.info("후처리를 일시정지했다")
        return self.worker_status()

    def unpause(self) -> dict:
        if self.queue is None:
            raise JobError("작업기 설정이 없습니다: " + self.problem)
        self._set_hold(False)
        self.log.info("후처리를 이어서 하게 했다")
        return self.worker_status()

    def _set_hold(self, on: bool) -> None:
        tmp = self.hold_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"paused": on, "at": time.time()}), encoding="utf-8")
        os.replace(tmp, self.hold_path)
        self.user_paused = on
        self._write_busy()  # 다음 1초 돌기를 기다리지 않고 바로 알린다

    async def capabilities(self, refresh: bool = False) -> dict:
        if refresh and self.queue is not None:
            self.rescan_nonce = secrets.token_hex(16)
            try:
                write_json(self.queue / "control" / "rescan.json", {"nonce": self.rescan_nonce})
            except (OSError, ProtocolError) as e:  # 다시 찾기 요청을 못 써도 지금 아는 능력 표는 돌려준다
                self._once("rescan", "rescan.json 쓰기 실패: %s", e)
        caps = self.caps or {"rows": [], "devices": [], "cpu_count": 0, "ffmpeg": "", "checked_at": None}
        # 속도를 쓰는 방식인지는 녹화기가 정한다(작업기가 보낸 값을 믿지 않고, 옛 작업기는 이 값을 보내지 않는다)
        rows = [{**r, "speed_ok": caps_mod.speed_supported(r["method"])} for r in caps["rows"]]
        return {**caps, "rows": rows, "worker": self.worker_status()}

    # ---- 설정 ----
    def _check(self, body: dict) -> dict:
        """코덱·방식·장치·속도·품질을 작업기가 보낸 능력 표로 검사한다."""
        codec, method = str(body.get("codec") or ""), str(body.get("method") or "")
        device = body.get("device") or None
        speed = str(body.get("speed") or "balanced")
        try:
            quality = int(body.get("quality"))
            bitrate = int(body.get("bitrate") or caps_mod.DEFAULT_BITRATE)
        except (TypeError, ValueError):
            raise JobError("품질이나 비트레이트 값이 숫자가 아닙니다") from None
        if not 10 <= quality <= 45 or speed not in SPEEDS or not 300 <= bitrate <= 100000:
            raise JobError("품질(10~45)·속도·비트레이트(300~100000) 값이 틀립니다")
        if self.caps is None:
            raise JobError("작업기가 인코더 목록을 아직 보내지 않아 검사할 수 없습니다")
        row = next((r for r in self.caps["rows"] if r["codec"] == codec and r["method"] == method and (r["device"] or None) == device), None)
        if row is None:
            raise JobError("없는 조합입니다")
        if row["state"] != "ok":
            raise JobError("작업기에서 쓸 수 없는 조합입니다: " + (row["detail"] or row["state"]))
        rate = str(body.get("rate") or row.get("default_rate") or caps_mod.default_rate(codec, method))
        found = next((r for r in row.get("rates", []) if r["rate"] == rate), None)
        if found is None or not found["ok"]:
            raise JobError(f"작업기에서 쓸 수 없는 품질 방식입니다: {rate}")
        return {"codec": codec, "method": method, "device": device, "speed": speed, "quality": quality, "rate": rate,
                "bitrate": bitrate, "row": row}

    async def set_config(self, body: dict) -> dict:
        clean = self._check(body)
        clean.pop("row")
        clean["enabled"] = bool(body.get("enabled"))
        clean["keep_original"] = bool(body.get("keep_original", True))
        container = str(body.get("container", self.config.get("container", "mp4")))
        if container not in CONTAINERS:
            raise JobError("결과 파일 형식이 틀립니다")
        if container != "mp4" and container not in self.containers():
            raise JobError(f"작업기가 {container.upper()} 파일을 만들 수 있다고 알리지 않았습니다(작업기 이미지를 새로 받아야 합니다)")
        clean["container"] = container
        try:
            min_saving = int(body.get("min_saving", self.config.get("min_saving", DEFAULT_CONFIG["min_saving"])))
        except (TypeError, ValueError):
            raise JobError("최소 절감률이 숫자가 아닙니다") from None
        if not 0 <= min_saving <= MIN_SAVING_MAX:
            raise JobError(f"최소 절감률은 0~{MIN_SAVING_MAX}%입니다")
        clean["min_saving"] = min_saving
        clean["name_template"] = check_template(body.get("name_template", self.config.get("name_template")))
        mode = OLD_MODES.get(str(body.get("while_recording")), str(body.get("while_recording", self.config["while_recording"])))
        if mode not in MODES:
            raise JobError("녹화 중 동작 값이 틀립니다")
        clean["while_recording"] = mode
        args = str(body.get("custom_args", self.config.get("custom_args", "")) or "").strip()
        want = bool(body.get("custom_enabled", False))
        if args:
            try:
                custom.parse(args)
            except custom.ArgsError as e:
                raise JobError(f"직접 적은 인자: {e}") from None
        if want and not custom.allowed(custom.ALLOW_ENV):
            raise JobError(f"직접 적은 인자를 켤 수 없습니다. {custom.DISABLED_TEXT}")
        if want and not args:
            raise JobError("직접 적은 인자를 켜려면 인자를 적어야 합니다")
        if args != self.config.get("custom_args") or want != self.config.get("custom_enabled"):
            self.log.info("후처리의 직접 적은 인자를 바꿨다: 켬=%s, 인자=%s", want, args)
        clean["custom_enabled"], clean["custom_args"] = want, args
        self.config = clean
        self._write_busy()  # 녹화 중 동작을 바로 작업기에 알린다
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.config_path)
        return clean

    # ---- 원본 ----
    def sources(self) -> list[dict]:
        out = []
        frag_roots: list[Path] = []
        if self.channel_dirs is not None:
            try:
                frag_roots = [Path(d) / "fragment" for d in self.channel_dirs()]
            except Exception:  # noqa: BLE001
                frag_roots = []
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root)
            if any(part.startswith(".") for part in rel.parts):  # staging 등 숨김 폴더
                continue
            # 합치기가 보관한 채널 폴더 아래 fragment/<묶음>/ 안 파일은 원본 목록에서 뺀다
            if len(rel.parts) >= 3 and rel.parts[-3] == "fragment":
                continue
            if frag_roots and any(path.is_relative_to(fr) for fr in frag_roots):
                continue
            name = path.name
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in SOURCE_EXT or ".raw." in name:
                continue
            st = path.stat()
            k = (str(path), st.st_mtime_ns, st.st_size)
            if k not in self._probe_cache:
                try:
                    self._probe_cache[k] = media.probe(self.ffprobe, path)
                except (OSError, ValueError):
                    self._probe_cache[k] = dict(media.EMPTY)
            out.append({"path": str(rel), "name": name, "bytes": st.st_size, "mtime": st.st_mtime, **self._probe_cache[k]})
        return out

    def lock_targets(self) -> list[Path]:
        """파일 관리자가 건드리지 못하게: staging 폴더와 그 안의 파일, 끝나지 않은 작업의 원본(그 위 폴더는 중심부가 함께 잠근다).
        내려받기는 잠금과 관계없이 된다. 파일 관리자 스레드에서 불리므로 목록은 한 번 떠서 본다."""
        out = [self.root / j["source"] for j in list(self.jobs) if j["state"] not in DONE and j.get("source")]
        try:
            return out + ([self.staging, *self.staging.iterdir()] if self.staging.is_dir() else [])
        except OSError:
            return out

    def _cached_probe(self, path: Path) -> tuple[tuple | None, dict | None]:
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            return None, None
        k = (str(path), st.st_mtime_ns, st.st_size)
        return k, self._probe_cache.get(k)

    def annotate(self, root_path: str, dir_rel: str, entries: list[dict]) -> dict[str, dict]:
        """파일 탭의 한 폴더 목록에 붙일 것(중심부 패치의 file_annotations). 가볍게: 영상 정보는 읽어 둔 것만 넣고
        아직 안 읽은 것은 화면이 /api/reencode/probe로 따로 묻는다. 후처리할 수 있는지는 작업을 넣을 때와 같은 규칙으로 본다."""
        try:
            base: Path | None = Path(os.path.realpath(os.path.join(root_path, dir_rel))).relative_to(self.root_real)
        except ValueError:
            base = None  # 녹화 폴더 밖(다른 허용 루트)
        jobs = list(self.jobs)
        active = {j["source"]: j for j in jobs if j["state"] not in DONE}
        latest: dict[str, dict] = {}
        for j in jobs:  # 목록은 오래된 것부터. 원본마다 마지막 작업만 본다
            if j.get("source"):
                latest[j["source"]] = j
        # 실패한 작업(직접 뺄 때까지 목록에 남는다). 같은 이름의 다른 파일에 붙지 않게 크기도 맞춰 본다
        failed = {k: j for k, j in latest.items() if j["state"] == "failed"}
        out: dict[str, dict] = {}
        for e in entries:
            if e.get("type") != "file":
                continue
            name = e["name"]
            ext = Path(name.lower()).suffix
            if ext not in MEDIA_EXT:
                continue  # 결과 파일을 이름으로 가려내지 않는다(결과 표시 없음)
            src = None if base is None else (base / name).as_posix()
            info: dict[str, Any] = {"kind": "video", "src": src}
            why = ""
            if src is None:
                why = "녹화 폴더 밖의 파일이라 후처리할 수 없습니다"
            elif ext not in SOURCE_EXT:
                why = "MKV 파일은 후처리 원본으로 받지 않습니다(결과 형식으로만 씁니다)"
            elif any(p.startswith(".") for p in Path(src).parts):
                why = "숨김 폴더 안의 파일입니다"
            elif ".raw." in name.lower():
                why = "마무리 전 파일입니다"
            elif e.get("symlink"):
                why = "심볼릭 링크는 후처리하지 않습니다"
            elif src in active:
                info["job"] = active[src]["id"]
                why = "후처리 중이거나 기다리는 파일입니다"
            elif e.get("locked"):
                why = "녹화·마무리 중인 파일입니다"
            info["ok"], info["why"] = not why, why
            fj = failed.get(src) if src else None
            if fj is not None and src not in active and fj.get("source_bytes") == e.get("size"):
                info["failed"] = fj["id"]
            if src is not None and not e.get("symlink"):
                _, video = self._cached_probe(self.root / src)
                info["video"] = video
            out[e["path"]] = info
        return out

    def _media_path(self, rel: Any) -> Path | None:
        """영상 읽기용 경로 검사: resolve_source와 같되 MKV도 받는다. 숨김·..·심볼릭 링크는 거부한다."""
        if not isinstance(rel, str) or not rel or len(rel) > 1024 or "\x00" in rel or "\\" in rel or rel.startswith("/"):
            return None
        parts = rel.split("/")
        if any(part in ("", ".", "..") or part.startswith(".") for part in parts) or not rel.lower().endswith(MEDIA_EXT):
            return None
        cur = self.root
        st = None
        for part in parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError:
                return None
            if stat.S_ISLNK(st.st_mode):
                return None
        return cur if st is not None and stat.S_ISREG(st.st_mode) else None

    async def probe(self, paths: Any) -> dict[str, dict | None]:
        """파일 탭이 묻는 영상 정보(녹화 폴더 기준 경로). 녹화기 자기 ffprobe로 읽고 기억해 둔다. 녹화 중·마무리 전 파일은 읽지 않는다."""
        if not isinstance(paths, list) or len(paths) > PROBE_MAX:
            raise JobError(f"경로 목록이 틀립니다(한 번에 {PROBE_MAX}개까지)")
        if self._probe_sem is None:
            self._probe_sem = asyncio.Semaphore(3)
        locked = {str(p) for p in self.lock_targets()}

        async def one(rel: Any) -> tuple[str, dict | None]:
            path = self._media_path(rel)
            if path is None or ".raw." in path.name.lower() or str(path) in locked:
                return str(rel), None
            k, cached = self._cached_probe(path)
            if k is None:
                return str(rel), None
            if cached is None:
                async with self._probe_sem:
                    try:
                        cached = await asyncio.to_thread(media.probe, self.ffprobe, path)
                    except (OSError, ValueError, Exception):  # noqa: BLE001 - 시간 초과 등. 화면에는 정보 없음으로 보인다
                        cached = dict(media.EMPTY)
                self._probe_cache[k] = cached
            return str(rel), cached

        return dict(await asyncio.gather(*(one(p) for p in paths)))

    # ---- 작업 ----
    async def create(self, body: dict, auto: bool = False) -> dict:
        if self.queue is None:
            raise JobError("작업기 설정이 없어 작업을 넣을 수 없습니다: " + self.problem)
        await self.refresh()  # 요청을 쓰기 전에 busy.json을 맞춰 둔다(작업기는 busy.json을 읽은 뒤 요청을 본다)
        try:
            src = resolve_source(self.root, str(body.get("path") or ""))
        except ProtocolError as e:
            raise JobError(str(e)) from None
        rel = str(src.relative_to(self.root))
        keep = bool(body.get("keep_original", self.config.get("keep_original", True)))
        info = await asyncio.to_thread(media.probe, self.ffprobe, src)
        if self.config.get("custom_enabled") if auto else bool(body.get("custom")):
            if not custom.allowed(custom.ALLOW_ENV):
                raise JobError(f"직접 적은 인자로 처리할 수 없습니다. {custom.DISABLED_TEXT}")
            if self.hello is not None and not self.hello["custom_allowed"]:
                raise JobError(f"작업기에서 직접 적은 인자를 허용하지 않았습니다(환경변수 {custom.WORKER_ALLOW_ENV}=1)")
            once_args = None if auto else body.get("custom_args")  # 이번만 직접 적은 인자(저장한 인자는 바꾸지 않는다)
            if once_args is not None and (not isinstance(once_args, str) or not once_args.strip() or len(once_args) > 4000):
                raise JobError("이번만 적은 인자가 비었거나 너무 깁니다(4000자까지)")
            line = once_args.strip() if once_args is not None else str(self.config.get("custom_args") or "")
            try:
                tokens = custom.parse(line)
            except custom.ArgsError as e:
                raise JobError(f"{'이번만 적은' if once_args is not None else '저장한'} 직접 인자가 틀립니다: {e}") from None
            if once_args is not None:
                self.log.info("후처리 작업을 이번만 적은 직접 인자로 넣었다: %s", line)
            extra = {"codec": "custom", "method": "custom", "device": None, "encoder": custom.video_encoder(tokens) or "?", "device_label": "",
                     "quality": None, "speed": "", "custom_args": line, "expected_codec": custom.expected_codec(tokens, info["codec"])}
            request = {"kind": "custom", "args": line}
        else:
            keys = ("codec", "method", "device", "speed", "quality", "rate", "bitrate")
            merged = {**self.config, **{k: v for k, v in body.items() if k in keys}}
            if self.caps is None and auto:
                # 작업기 소식이 없어도 자동 작업은 저장된(저장할 때 검사한) 설정으로 넣는다. 작업기가 실행 전에 다시 검사한다
                opts = {k: merged.get(k) for k in keys}
                opts["rate"] = opts["rate"] or caps_mod.default_rate(opts["codec"], opts["method"])
                row = {"encoder": "?", "device_label": ""}
            else:
                opts = self._check(merged)
                row = opts.pop("row")
            extra = {**{k: opts[k] for k in keys}, "encoder": row["encoder"], "device_label": row["device_label"], "expected_codec": opts["codec"]}
            request = {"kind": "gui", **{k: opts[k] for k in keys}}
        container = str((None if auto else body.get("container")) or self.config.get("container") or "mp4")
        if container not in CONTAINERS:
            raise JobError("결과 파일 형식이 틀립니다")
        if container != "mp4" and container not in self.containers():
            raise JobError(f"작업기가 {container.upper()} 파일을 만들 수 있다고 알리지 않았습니다")
        # 결과 이름: 원본을 그대로 두면 이름 규칙으로 옆에 만들고, 원본을 지우면 결과가 원본 이름(확장자는 형식)을 잇는다.
        # 지우는 경우에도 먼저 규칙 이름으로 옮기고(검사를 다 못 하면 원본과 함께 그 이름으로 남는다) 원본을 지운 뒤 원본 이름으로 바꾼다
        template = self.config.get("name_template") or DEFAULT_CONFIG["name_template"]
        side = src.with_name(result_name(template, src.stem, extra["codec"], container))
        if side.name == src.name:
            side = src.with_name(result_name(DEFAULT_CONFIG["name_template"], src.stem, extra["codec"], container))
        if len((side.name + ".failed").encode("utf-8")) > 255:
            raise JobError("결과 이름이 너무 깁니다(파일 이름은 255바이트까지)")
        final = src.with_name(src.stem + "." + container)
        busy = {j.get(f) for j in self.jobs if j["state"] not in DONE for f in ("output", "side_output", "final_output")}
        for target in (side,) if keep else (side, final):
            rel_t = str(target.relative_to(self.root))
            if target != src and (target.exists() or target.is_symlink() or rel_t in busy):
                raise JobError(f"같은 이름의 파일이 이미 있거나 다른 작업이 만들고 있습니다: {target.name}. "
                               "후처리 설정의 결과 이름 규칙·파일 형식을 바꾸거나 그 파일을 옮긴 뒤 다시 넣으세요")
        out_rel = str(side.relative_to(self.root))
        token = secrets.token_hex(16)
        job_id = self._next_id
        k = key(job_id, token)
        try:
            write_json(self.queue / "requests" / f"{k}.json", {"id": job_id, "token": token, "source": rel, **request,
                                                               "container": container, "created_at": time.time()})
        except ProtocolError:
            raise JobError("작업 폴더가 올바르지 않습니다", 409) from None
        self._next_id += 1
        job = {"id": job_id, "token": token, "key": k, "source": rel, "output": out_rel, "side_output": out_rel,
               "final_output": None if keep else str(final.relative_to(self.root)), "container": container, **extra, "auto": auto, "keep_original": keep,
               "min_saving": int(self.config.get("min_saving", DEFAULT_CONFIG["min_saving"])),
               "state": "queued", "detail": "작업기에 보냈습니다", "created_at": time.time(), "source_info": info, "source_bytes": src.stat().st_size,
               "progress": 0.0, "fps": None, "speed_x": None, "eta": None, "started_at": None, "ended_at": None, "output_bytes": None,
               "verify": None, "encode_seconds": None, "command": "", "while_recording": self.config["while_recording"]}
        self.jobs.append(job)
        self._save()
        return job

    def cancel(self, job_id: int) -> dict:
        job = next((j for j in self.jobs if j["id"] == job_id), None)
        if job is None:
            raise JobError("없는 작업입니다")
        if job["state"] in DONE or not job.get("token") or self.queue is None:
            raise JobError("끝났거나 취소할 수 없는 작업입니다")
        marker = self.queue / "cancel" / job["key"]
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        job["detail"] = "취소를 요청했습니다. 작업기가 확인하면 만들던 파일을 지웁니다"
        self._save()
        return job

    def finalized(self, path: str) -> None:
        """녹화 마무리가 끝났다(사건 스레드에서 불린다). 켜져 있으면 저장된 설정으로 작업을 넣는다."""
        if not self.config.get("enabled") or not path or self.loop is None:
            return
        try:
            rel = str(Path(path).resolve().relative_to(self.root.resolve()))
        except ValueError:
            return
        if Path(rel).suffix.lower() not in SOURCE_EXT:
            return

        async def add() -> None:
            try:
                await self.create({"path": rel}, auto=True)
            except JobError as e:
                self.log.warning("자동 후처리 작업을 넣지 못했다: %s", e)
            except Exception:  # noqa: BLE001 - 읽는 곳 없는 future에 묻히지 않게 남긴다
                self.log.exception("자동 후처리 작업을 넣다가 오류가 났다: %s", rel)

        asyncio.run_coroutine_threadsafe(add(), self.loop)

    # ---- 녹화와의 관계 ----
    def note_recording(self, key_: tuple, on: bool) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._note, self.recording, key_, on)

    def note_finalizing(self, session_id, on: bool) -> None:
        if self.loop is not None and session_id is not None:
            self.loop.call_soon_threadsafe(self._note, self.finalizing, session_id, on)

    def _note(self, target: set, item, on: bool) -> None:
        (target.add if on else target.discard)(item)
        self._write_busy()
        if self.activity is not None and self.loop is not None:
            self.loop.create_task(self.refresh())

    def busy(self) -> bool:
        recording = max(len(self.recording), self._store_busy["recording"])
        finalizing = self._store_busy["finalizing"] if self.activity else len(self.finalizing)
        return bool(recording or finalizing)

    async def refresh(self) -> None:
        if self.activity is None:
            return
        try:
            value = await asyncio.to_thread(self.activity)
            self._store_busy = {"recording": int(value.get("recording") or 0), "finalizing": int(value.get("finalizing") or 0)}
            self._activity_error = False
        except Exception as e:  # noqa: BLE001 - 저장소를 못 읽어도 사건으로는 판단한다
            if not self._activity_error:
                self.log.warning("녹화 상태를 저장소에서 읽지 못했다: %s", e)
            self._activity_error = True
            self._store_busy = {"recording": 0, "finalizing": len(self.finalizing)}
        # 새로 읽은 값을 곧바로 작업기에 알린다. 다음 1초 돌기를 기다리면 그 사이 넣은 요청을 작업기가 먼저 시작할 수 있다
        self._write_busy()

    def _write_busy(self) -> None:
        if self.queue is None:
            return
        self.busy_seq += 1
        try:
            hold = self.user_paused
            write_json(self.queue / "control" / "busy.json", {"busy": self.busy() or hold, "mode": "pause" if hold else self.config["while_recording"],
                                                              "user_hold": hold, "seq": self.busy_seq, "at": time.time()},
                       sync=False)  # 루프에서 1초마다 쓴다: fsync로 루프를 막지 않는다
        except (OSError, ProtocolError) as e:  # 하위 폴더가 링크여도 busy 루프는 이어 간다
            self._once("busy", "busy.json 쓰기 실패: %s", e)

    # ---- 일꾼 ----
    def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        if self.queue is not None:
            self._task = asyncio.create_task(self._loop())
        else:
            self.log.warning("후처리 작업기 설정이 없다: %s", self.problem)

    async def stop_loop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._save()

    async def _loop(self) -> None:
        while True:
            try:
                await self.refresh()
                if self.activity is None:
                    self._write_busy()
                self._read_hello()
                await self._poll()
                self._prune()
            except Exception:  # noqa: BLE001 - 한 번의 오류로 돌기를 멈추지 않는다
                self.log.exception("후처리 대기열 확인 오류")
            await asyncio.sleep(1.0)

    def _read_hello(self) -> None:
        try:
            data = read_json(self.queue / "worker" / "hello.json")
        except ProtocolError as e:
            self._once("hello", "작업기 hello 읽기 실패: %s", e)
            return
        if data is None:
            return
        h = check_hello(data)
        self.hello_hb.see(h["seq"])
        self.hello = h
        caps = h["caps"]
        if caps is not None and not h["discovering"] and (self.caps or {}).get("checked_at") != caps["checked_at"]:
            self.caps = caps
            tmp = self.caps_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(caps, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.caps_path)
        if self.rescan_nonce and h["rescan_ack"] == self.rescan_nonce:
            (self.queue / "control" / "rescan.json").unlink(missing_ok=True)

    async def _poll(self) -> None:
        changed = False
        for job in self.jobs:
            if job["state"] in DONE or not job.get("token"):
                continue
            try:
                data = read_json(self.queue / "state" / f"{job['key']}.json")
                if data is None:
                    continue
                st = check_state(data, job["id"], job["token"])
            except ProtocolError as e:
                self._once("state:" + job["key"], "작업기 상태 거부(%s): %s", job["key"][:12], e)
                continue
            if st["seq"] == job.get("seq"):
                continue
            changed = True
            job["seq"] = st["seq"]
            if job.get("started_at") is None and st["state"] in ("running", "verifying"):
                job["started_at"] = time.time()
            for f in ("detail", "progress", "fps", "speed_x", "eta", "command", "encode_seconds", "verify"):
                job[f] = st[f]
            if st["encoder"]:
                job["encoder"] = st["encoder"]
            if st["state"] in DONE:
                await asyncio.to_thread(self._finish, job, st)
            else:
                job["state"] = st["state"]
        if changed:
            self._save()

    def _finish(self, job: dict, st: dict) -> None:
        """작업기가 끝낸 작업: 결과를 다시 보고 옮긴다. 작업기가 적은 경로는 쓰지 않는다."""
        k = job["key"]
        out, src = self.root / (job.get("side_output") or job["output"]), self.root / job["source"]
        state, detail = st["state"], st["detail"]
        if state == "done":
            state, detail = self._take_result(job, st, self.staging / f"{k}.mp4", out, src)
        elif state == "failed":
            failed = self.staging / f"{k}.failed.mp4"
            if regular_file(failed) and self._move(failed, out.with_name(out.name + ".failed")):
                detail = (detail.rstrip(". ") + ". " if detail else "") + f"결과는 {out.name}.failed로 남겼습니다"
        for leftover in (self.staging / f"{k}.mp4", self.staging / f"{k}.failed.mp4"):
            if leftover.exists() or leftover.is_symlink():
                leftover.unlink(missing_ok=True)
        for p in (self.queue / "requests" / f"{k}.json", self.queue / "cancel" / k, self.queue / "state" / f"{k}.json"):
            p.unlink(missing_ok=True)
        job["state"], job["detail"], job["ended_at"] = state, detail[:400], time.time()
        self.log.info("후처리 작업이 끝났다: %s", self.summary(job))
        duration = (job.get("source_info") or {}).get("duration")
        if state == "done" and duration and job.get("encode_seconds"):
            self.speeds = (self.speeds + [{"codec": job.get("codec"), "method": job.get("method"), "encoder": job.get("encoder"),
                                           "x": round(duration / job["encode_seconds"], 4), "at": job["ended_at"]}])[-SPEEDS_KEEP:]
            try:
                tmp = self.speeds_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.speeds), encoding="utf-8")
                os.replace(tmp, self.speeds_path)
            except OSError:
                pass

    def _move(self, res: Path, dst: Path, seen: os.stat_result | None = None) -> bool:
        """덮어쓰지 않고 옮긴다(같은 파일시스템: link 뒤 unlink). 검사한 뒤 작업기가 바꿔치기했으면 되돌린다."""
        before = seen or regular_file(res)
        if before is None:
            return False
        try:
            os.link(res, dst, follow_symlinks=False)
        except FileExistsError:
            return False
        after = os.lstat(dst)
        if not stat.S_ISREG(after.st_mode) or after.st_nlink != 2 or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            os.unlink(dst)
            self.log.warning("작업기 결과가 검사 뒤에 바뀌어 옮기지 않았다: %s", res.name)
            return False
        os.unlink(res)
        return True

    def _short_saving(self, job: dict, out: Path) -> str:
        """결과가 기준(min_saving %)만큼 줄지 않았으면 경고 로그를 남기고 상태 글에 붙일 문장을 돌려준다. 충분하면 빈 글."""
        src_bytes, out_bytes = job.get("source_bytes") or 0, job.get("output_bytes") or 0
        want = int(job.get("min_saving", DEFAULT_CONFIG["min_saving"]) or 0)
        if not src_bytes or not out_bytes:
            return ""
        saving = round((1 - out_bytes / src_bytes) * 100, 1)
        job["saving_pct"] = saving
        if want <= 0 or saving >= want:
            return ""
        how = f"원본보다 {-saving:.1f}% 큽니다" if saving < 0 else f"{saving:.1f}%만 줄었습니다"
        self.log.warning("후처리 결과가 기준만큼 줄지 않았다(작업 %s, %s → %s, 원본 %dB 결과 %dB, 절감 %.1f%%, 기준 %d%%). 원본·결과 모두 그대로 둔다",
                         job.get("id"), job.get("source"), out.name, src_bytes, out_bytes, saving, want)
        return f". 결과가 {how}(기준 {want}%). 로그에 경고를 남겼습니다"

    def _take_result(self, job: dict, st: dict, res: Path, out: Path, src: Path) -> tuple[str, str]:
        seen = regular_file(res)
        if seen is None:
            return "failed", "작업기 결과가 없거나 일반 파일이 아닙니다(심볼릭 링크·하드 링크는 받지 않습니다)"
        mine = media.probe(self.ffprobe, res)  # 녹화기 자기 ffprobe로 다시 본다
        verify = st["verify"] or {"checks": {}, "ssim": [], "ssim_min": media.QUALITY_MIN_SSIM}
        checks = {c: verify["checks"].get(c) for c in ("codec", "duration", "decode_errors", "frames", "quality")}
        want = job.get("expected_codec")
        checks["codec"] = None if want is None else mine["codec"] == want
        checks["duration"] = media.duration_ok(mine["duration"], job["source_info"].get("duration"))
        verify = {**verify, "checks": checks, "duration": mine["duration"], "recorder_checked": ["codec", "duration"]}
        job["verify"] = verify
        if any(v is False for v in checks.values()):
            bad = ", ".join(c for c, v in checks.items() if v is False)
            self._move(res, out.with_name(out.name + ".failed"), seen)
            return "failed", f"검증 실패({bad}). 결과는 {out.name}.failed로 남겼습니다. 원본은 그대로입니다"
        if not self._move(res, out, seen):
            return "failed", f"결과를 옮기지 못했습니다(같은 이름의 파일이 있거나 결과가 바뀌었습니다: {out.name}). 원본은 그대로입니다"
        job["output_bytes"] = out.stat().st_size
        short = self._short_saving(job, out)
        unchecked = [c for c, v in checks.items() if v is None]
        if unchecked:
            return "done", f"검증 통과(하지 못한 검사: {', '.join(unchecked)}). 확인하지 못한 검사가 있어 원본은 그대로 두었습니다" + short
        if job.get("keep_original", True):
            return "done", "검증 통과. 원본은 그대로 두었습니다" + short
        if short:  # 원본을 지우는 설정이어도 기준만큼 줄지 않았으면 아무것도 지우지 않는다
            return "done", f"검증 통과. 원본을 지우지 않았습니다(결과는 {out.name})" + short
        if regular_file(out) is None:  # 옮긴 뒤 작업기가 결과에 링크를 더 걸었으면 원본을 지우지 않는다
            return "done", "검증 통과. 결과 파일의 링크 수가 1이 아니어서 원본은 그대로 두었습니다"
        st_src = regular_file(src)
        if st_src is None or not stat.S_ISREG(st_src.st_mode):
            return "done", "검증 통과. 원본이 일반 파일이 아니어서 지우지 않았습니다"
        src.unlink()
        final = self.root / job["final_output"] if job.get("final_output") else None
        if final is None or final == out:
            return "done", "검증 통과. 원본을 지웠습니다"
        if self._move(out, final):  # 덮어쓰지 않는다. 못 바꾸면 규칙 이름 그대로 둔다
            job["output"] = job["final_output"]
            return "done", f"검증 통과. 원본을 지우고 결과를 원본 이름({final.name})으로 바꿨습니다"
        return "done", f"검증 통과. 원본을 지웠지만 결과를 원본 이름({final.name})으로 바꾸지 못해 {out.name}으로 남겼습니다"
