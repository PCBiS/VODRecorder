"""플랫폼 등록. 들어 있는 플랫폼은 늘 등록돼 있고 채널을 추가할 때 고른다.

녹화 중심부와 웹 서버는 여기서 플랫폼 객체를 얻는다. 시험은 `register`로 가짜 플랫폼을 더할 수 있다.
"""

from __future__ import annotations

import importlib
from types import ModuleType

from ..instance import scope
from .base import Platform

# 기본 플랫폼. 플랫폼을 적지 않은 옛 자료(플랫폼 열이 없던 저장소, 쿠키 파일, API 요청)는 이 플랫폼의 것이다
DEFAULT = "chzzk"
# 제품에 들어 있는 플랫폼 모듈. 처음 찾을 때 불러온다
BUILTIN = {"chzzk": "live_recorder.platforms.chzzk", "youtube": "live_recorder.platforms.youtube",
           "cime": "live_recorder.platforms.cime"}

# 플랫폼에 딸린 확장: 이름 → (켜는 순서, 모듈, 주인 플랫폼). 플랫폼 폴더 안에 있다. 순서 번호는 공용 확장(core.extensions.COMMON)과
# 한 줄로 세운 것이다. 플랫폼 폴더를 뺀 설치본에서도 이름은 여기 남아, 모듈만 없는 확장으로 다룬다
EXTENSIONS: dict[str, tuple[int, str, str]] = {
    "replay": (20, "live_recorder.platforms.chzzk.replay.extension", "chzzk"),
    "clips": (30, "live_recorder.platforms.chzzk.clips.extension", "chzzk"),
    "youtube_video": (40, "live_recorder.platforms.youtube.video.extension", "youtube"),
    "cime_media": (50, "live_recorder.platforms.cime.media.extension", "cime"),
    "chzzk_chat": (60, "live_recorder.platforms.chzzk.chat.extension", "chzzk"),
    "chzzk_log_ssalmuk": (80, "live_recorder.platforms.chzzk.watch.extension", "chzzk"),
}

_registered: dict[str, Platform] = {}
_missing: set[str] = set()  # 이 설치본에 모듈이 없는 BUILTIN 플랫폼 이름


def register(platform: Platform) -> None:
    _registered[platform.id] = platform


def unregister(platform_id: str) -> None:
    _registered.pop(platform_id, None)


def _import_builtin(platform_id: str) -> ModuleType | None:
    """BUILTIN 플랫폼의 모듈. 표에 없거나 이 설치본에 없으면 None이다."""
    module = BUILTIN.get(platform_id)
    if module is None or platform_id in _missing:
        return None
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as e:
        # 플랫폼 모듈이나 그 부모 꾸러미가 없을 때만 없는 플랫폼이다. 플랫폼 안의 import 실패는 그대로 낸다
        if not e.name or not (module == e.name or module.startswith(e.name + ".")):
            raise
        _missing.add(platform_id)
        return None


def builtin_names(requested: str | None = None) -> tuple[str, ...]:
    """범위와 선택적 설치 확인 대상에 해당하는 BUILTIN 이름."""
    own = scope.platform()
    return tuple(pid for pid in BUILTIN if (own is None or pid == own) and (not requested or pid == requested))


def known_names() -> tuple[str, ...]:
    """범위와 상관없이 등록된 플랫폼 이름(모듈을 불러오지 않는다)."""
    return tuple(dict.fromkeys((*BUILTIN, *_registered)))


def default_id() -> str:
    return scope.platform() or DEFAULT


def missing_names(requested: str | None = None) -> set[str]:
    """BUILTIN에는 있지만 이 설치본에 모듈이 없는 플랫폼 이름. `register`한 것과 상관없이 모듈만 본다."""
    candidates = builtin_names(requested)
    for platform_id in candidates:
        _import_builtin(platform_id)
    return _missing.intersection(candidates)


def _load_builtin(platform_id: str) -> Platform | None:
    loaded = _import_builtin(platform_id)
    if loaded is None:
        return None
    platform = loaded.PLATFORM
    _registered.setdefault(platform.id, platform)
    return _registered[platform.id]


def get(platform_id: str | None) -> Platform:
    """없는 플랫폼이면 KeyError."""
    pid = platform_id or default_id()
    own = scope.platform()
    if own and own != pid:
        raise KeyError(pid)
    platform = _registered.get(pid) or _load_builtin(pid)
    if platform is None:
        raise KeyError(pid)
    return platform


def find(platform_id: str | None) -> Platform | None:
    try:
        return get(platform_id)
    except KeyError:
        return None


def all_platforms() -> list[Platform]:
    """등록 순서. 기본 플랫폼이 맨 앞이다."""
    if own := scope.platform():
        platform = find(own)
        return [platform] if platform is not None else []
    for pid in BUILTIN:
        find(pid)
    # 들어 있는 플랫폼은 BUILTIN 순서(불러온 차례와 상관없이), 그 뒤에 시험 등이 등록한 것
    ordered = [_registered[pid] for pid in BUILTIN if pid in _registered]
    return ordered + [p for pid, p in _registered.items() if pid not in BUILTIN]


def module_name(platform: Platform) -> str:
    """수신기 프로세스가 불러올 모듈 이름. 그 모듈의 `PLATFORM`이 이 객체다."""
    return type(platform).__module__


def load_module_platform(module: str) -> Platform:
    """수신기 쪽: 작업에 적힌 모듈 이름으로 플랫폼을 불러온다."""
    return importlib.import_module(module).PLATFORM
