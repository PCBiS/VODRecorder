"""상시 시청 설정(/data/config.json). 관리 화면에서 고친다.

화면에서 읽고 쓰기 쉽게 JSON으로 둔다. 비밀값(쿠키, 알림 토큰)은 여기 두지 않는다.
채널은 우선순위 목록(`channels`)이다. `channel_id`는 목록의 첫 채널을 그대로 적어 둔다
(채널 하나만 읽던 옛 판으로 되돌려도 읽을 수 있게).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable

log = logging.getLogger("config")

CHANNEL_ID = re.compile(r"([0-9a-f]{32})")
HOURS = re.compile(r"^([01]\d|2[0-4]):([0-5]\d)-([01]\d|2[0-4]):([0-5]\d)$")
DAILY = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
MODES = ("headless", "xvfb")
QUALITIES = ("lowest", "144p-rewrite")  # 기본은 메뉴 최저. 144p는 시험용
PREEMPTS = ("after_claim", "immediate", "never")
# 고정 채널이 방송을 켰을 때: immediate(바로, 보이는 1시간 보상은 받고) | instant(보상도 누르지 않고 바로) | preempt(옮기기 설정을 따름)
PIN_SWITCHES = ("immediate", "instant", "preempt")
MAX_CHANNELS = 20
# 설정 파일을 읽고 고쳐 쓰는 일(웹 스레드의 설정 저장·멈춤, 시청 루프의 채널 이름 채우기)은 이 잠금 안에서만 한다.
# 잠금 없이 겹치면 한쪽 바뀜이 사라지거나, 같은 임시 파일에 두 쓰기가 섞여 깨진 JSON이 config.json이 됐다(재현함).
CFG_LOCK = threading.Lock()


class ConfigUnreadable(Exception):
    """config.json이 있는데 JSON 객체로 읽히지 않는다. 기본값으로 덮어쓰지 않으려고 쓰는 쪽에 알린다."""


class ConfigReadOnly(Exception):
    """설정 파일을 쓰지 않게 만든 시청기(config_writable=False)에 저장을 요청했다. 설정 파일은 바깥 프로그램이 쓴다."""


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    """같은 디렉터리의 고유 임시 파일에 쓰고 fsync한 뒤 바꿔 넣는다(정전·동시 쓰기에도 반쯤 쓴 파일이 남지 않게)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_channels(items) -> list[dict]:
    """[{id, name}] 또는 문자열 목록(주소·ID 뒤에 공백과 이름)을 받아 순서를 지키며 겹침을 뺀다."""
    out, seen = [], set()
    for it in items or []:
        if isinstance(it, str):
            m = CHANNEL_ID.search(it)
            name = it[m.end():].strip() if m else ""
        elif isinstance(it, dict):
            m = CHANNEL_ID.search(str(it.get("id") or ""))
            name = str(it.get("name") or "")
        else:
            continue
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        out.append({"id": m.group(1), "name": name[:80]})
        if len(out) >= MAX_CHANNELS:
            break
    return out


@dataclass
class Config:
    channels: list = field(default_factory=list)   # 수집 그룹(2순위, 위부터) [{id, name}]
    channel_id: str = ""           # channels[0].id(옛 설정 호환용, 직접 고치지 않는다)
    channel_name: str = ""
    include_followings: bool = False  # 3순위: 그 밖의 팔로우 채널을 수집 그룹 뒤에 붙인다
    preempt: str = "after_claim"   # 더 높은 순위 방송이 켜졌을 때: after_claim | immediate | never
    pin_switch: str = "immediate"  # 고정 채널이 켜졌을 때: immediate | instant | preempt(옛 설정은 immediate)
    active_hours: str = "00:00-24:00"  # 이 시간대에만 본다(자정을 넘는 범위 가능, 예 22:00-06:00)
    mode: str = "headless"
    quality: str = "lowest"
    volume: float = 0.05
    paused: bool = False           # 사용자가 멈춘 상태(재시작해도 유지)
    claim_others: bool = True      # 1시간 보상 외 대기 보상(팔로우 등)을 API로 받는다
    poll_sec: int = 30             # log-power 조회·재생 감시 간격(±5초 지터)
    idle_check_sec: int = 60       # 방송 상태 확인 간격
    notify_hourly: bool = False    # 1시간 보상을 받을 때마다 알림
    notify_hour_elsewhere: bool = False  # 1시간 보상이 다른 기기(세션) 쪽에 떠 있으면 보상마다 한 번 알림
    daily_summary: str = "00:05"   # 일일 요약 시각(한국 시각). 빈 값이면 보내지 않는다
    hold_hour_claim_min: int = 0   # 시험용: 1시간 보상이 보인 뒤 이만큼 기다렸다 누른다(0=바로, 최대 15)
    pin: str = ""                  # "지금 이 채널 보기"로 고정한 채널 ID(다시 띄워도 남는다. 화면의 고정 풀기로 지운다)

    @staticmethod
    def path(data_dir: Path) -> Path:
        return data_dir / "config.json"

    @classmethod
    def load(cls, data_dir: Path, strict: bool = False) -> "Config":
        """파일이 없으면 기본값(옛 환경 변수 CHZZK_CHANNEL). 파일이 있는데 읽지 못하거나(JSON 객체가 아님) 값의 형이
        틀려 검사(validate)를 통과하지 못하면 strict면 ConfigUnreadable, 아니면 기본값을 돌려준다.
        시청기는 strict로 읽어 마지막 정상값을 지키고, 쓰는 쪽은 update()가 strict로 읽는다."""
        try:
            raw = json.loads(cls.path(data_dir).read_text())
            if not isinstance(raw, dict):
                raise ValueError("JSON 객체가 아님")
        except FileNotFoundError:
            raw = {}
        except (ValueError, UnicodeDecodeError, OSError) as e:  # JSONDecodeError는 ValueError
            if strict:
                raise ConfigUnreadable(type(e).__name__) from None
            raw = {}
        if strict:
            return cls.from_dict(raw, env_default=True)
        try:
            return cls._from(raw)
        except (ValueError, TypeError, AttributeError):
            return cls._from({})

    @classmethod
    def from_dict(cls, d: dict, env_default: bool = False) -> "Config":
        """파일 없이 dict를 검사해 Config를 만든다. 파일을 엄격하게 읽을 때(load strict)와 같은 검사를 한다.
        dict가 아니거나 값의 형이 틀려 검사를 통과하지 못하면 ConfigUnreadable을 낸다.
        검사는 고쳐 맞추는 쪽이다: 모르는 키는 무시하고, 틀린 선택값은 기본값으로, 수치는 범위로 자른다.
        env_default: 빈 dict일 때 옛 환경 변수 CHZZK_CHANNEL을 첫 채널로 쓴다(파일 읽기만 켠다. 기본은 끔)."""
        if not isinstance(d, dict):
            raise ConfigUnreadable(f"{type(d).__name__}(JSON 객체가 아님)")
        try:
            return cls._from(d, env_default=env_default)
        except (ValueError, TypeError, AttributeError) as e:  # 예: "poll_sec": "x", "volume": null, "channels": 5
            raise ConfigUnreadable(f"{type(e).__name__}(값의 형이 틀림)") from None

    @classmethod
    def _from(cls, raw: dict, env_default: bool = True) -> "Config":
        cfg = cls()
        if not raw and env_default:
            raw = {"channel_id": os.environ.get("CHZZK_CHANNEL", "")}
        for f in fields(cls):
            if f.name in raw:
                setattr(cfg, f.name, raw[f.name])
        if not raw.get("channels") and raw.get("channel_id"):  # 채널 하나만 적던 옛 설정을 목록으로 옮긴다
            cfg.channels = [{"id": raw["channel_id"], "name": raw.get("channel_name", "")}]
        cfg.validate()
        return cfg

    def validate(self) -> None:
        self.channels = parse_channels(self.channels)
        self.channel_id = self.channels[0]["id"] if self.channels else ""
        self.channel_name = self.channels[0]["name"] if self.channels else ""
        if self.mode not in MODES:
            self.mode = "headless"
        if self.quality not in QUALITIES:
            self.quality = "lowest"
        if self.preempt not in PREEMPTS:
            self.preempt = "after_claim"
        if self.pin_switch not in PIN_SWITCHES:
            self.pin_switch = "immediate"
        if not HOURS.match(str(self.active_hours or "")):
            self.active_hours = "00:00-24:00"
        if self.daily_summary and not DAILY.match(str(self.daily_summary)):
            self.daily_summary = "00:05"
        self.volume = min(1.0, max(0.0, float(self.volume)))
        self.poll_sec = min(120, max(20, int(self.poll_sec)))
        self.idle_check_sec = min(600, max(30, int(self.idle_check_sec)))
        self.hold_hour_claim_min = min(15, max(0, int(self.hold_hour_claim_min or 0)))
        # 고정 채널은 32자리 16진수 ID만 남긴다. 형이나 꼴이 틀리면 고정이 없는 것으로 본다(설정 파일 전체를 버리지 않는다)
        self.pin = self.pin if isinstance(self.pin, str) and CHANNEL_ID.fullmatch(self.pin) else ""
        for b in ("paused", "claim_others", "include_followings", "notify_hourly", "notify_hour_elsewhere"):
            setattr(self, b, bool(getattr(self, b)))

    def name_of(self, cid: str) -> str:
        for c in self.channels:
            if c["id"] == cid:
                return c["name"]
        return ""

    def set_name(self, cid: str, name: str) -> bool:
        for c in self.channels:
            if c["id"] == cid and not c["name"] and name:
                c["name"] = name[:80]
                return True
        return False

    def save(self, data_dir: Path) -> None:
        """바로 쓰기. 읽고 고쳐 쓰는 일은 update()를 쓴다(잠금)."""
        self.validate()
        write_atomic(self.path(data_dir), json.dumps(asdict(self), ensure_ascii=False, indent=1))

    @classmethod
    def update(cls, data_dir: Path, fn: Callable[["Config"], object], fallback: "Config | None" = None) -> "Config":
        """잠금 안에서 읽기 → fn(cfg) → 저장. fn이 False를 돌려주면 저장하지 않는다(고칠 것이 없음).
        파일이 깨져 있으면 기본값으로 덮어쓰지 않는다: fallback(시청기가 한 번이라도 정상으로 읽은 마지막 값)이 있으면
        깨진 파일을 config.json.bad-<시각>으로 남겨 두고 그 값을 바탕으로 쓰고, 없으면 ConfigUnreadable을 낸다."""
        with CFG_LOCK:
            try:
                cfg = cls.load(data_dir, strict=True)
            except ConfigUnreadable:
                if fallback is None:
                    raise
                p = cls.path(data_dir)
                bad = p.with_name(f"{p.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
                try:
                    shutil.copy2(p, bad)
                except OSError:
                    pass
                log.error("설정 파일을 읽지 못해 깨진 파일을 남겨 두고 마지막 정상 설정으로 다시 씀",
                          extra={"event": "config_unreadable", "fields": {"backup": bad.name}})
                cfg = cls(**{f.name: getattr(fallback, f.name) for f in fields(cls)})
                cfg.channels = [dict(c) for c in fallback.channels]
            if fn(cfg) is False:
                return cfg
            cfg.save(data_dir)
            return cfg

    def public(self) -> dict:
        return asdict(self)
