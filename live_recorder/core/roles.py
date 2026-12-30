"""프로세스의 역할.

- `all`: 지금과 같은 한 프로세스(허브와 모든 플랫폼의 일을 함께 한다). 밝힐 때만 쓴다.
- `hub`: 허브. 웹 입구·로그인·텔레그램·파일 관리자 화면·디스크 판단·후처리 대기열.
- `platform`: 플랫폼 인스턴스 하나. 그 플랫폼의 감시·녹화·다운로드와 확장.

여기서는 인자와 환경변수를 읽어 역할을 정하고 검사하기만 한다. 자료 폴더를 열기 전에 불린다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from . import assembly
from .config import ConfigError

ALL = "all"
HUB = "hub"
PLATFORM = "platform"
ROLES = (ALL, HUB, PLATFORM)
SUPERVISOR = "supervisor"  # 직접 지정할 수 없는 web 기본 실행

ENV_ROLE = "LIVE_RECORDER_ROLE"
ENV_PLATFORM = "LIVE_RECORDER_PLATFORM"
# 플랫폼 역할을 허브에 무는 값. 값을 읽고 검사하는 것은 접점 클라이언트(instance.state_link)다
ENV_HUB_URL = "LIVE_RECORDER_HUB_URL"
ENV_LINK_SECRET = "LIVE_RECORDER_LINK_SECRET"
ENV_LINK_SECRET_FILE = "LIVE_RECORDER_LINK_SECRET_FILE"


@dataclass(frozen=True)
class Role:
    kind: str
    platform: str = ""  # platform 역할일 때만 채운다

    @property
    def single_process(self) -> bool:
        return self.kind == ALL

    def label(self) -> str:
        return f"{self.kind}:{self.platform}" if self.platform else self.kind


def specified(role: str | None, env: Mapping[str, str]) -> str:
    """빈 문자열은 역할을 밝히지 않았다는 뜻이다."""
    return (role if role is not None else env.get(ENV_ROLE, "")).strip()


def default_server() -> Role:
    names = assembly.platforms()
    if names == ():
        return Role(HUB)
    if names and len(names) == 1:
        return Role(PLATFORM, names[0])
    return Role(SUPERVISOR)


def server(role: str | None, platform: str | None, env: Mapping[str, str],
           known_platforms: Callable[[str], Iterable[str]]) -> Role:
    if specified(role, env):
        return resolve(role, platform, env, known_platforms)
    default = default_server()
    name = (platform if platform is not None else env.get(ENV_PLATFORM, "")).strip()
    if name and name != default.platform:
        raise ConfigError("기본 역할에는 다른 플랫폼을 줄 수 없습니다")
    if default.kind == PLATFORM:
        return resolve(PLATFORM, default.platform, env, known_platforms)
    return default


def resolve(role: str | None, platform: str | None, env: Mapping[str, str],
            known_platforms: Iterable[str] | Callable[[str], Iterable[str]]) -> Role:
    """인자(없으면 환경변수)로 역할을 정한다. 인자가 환경변수보다 앞선다. 맞지 않으면 ConfigError다.

    known_platforms는 목록이거나 목록을 돌려주는 함수다. 함수면 검사할 플랫폼 이름을 넘긴다
    (역할도 플랫폼도 주지 않은 실행에서는 플랫폼 모듈을 미리 불러오지 않는다)."""
    kind = specified(role, env) or ALL
    name = (platform if platform is not None else env.get(ENV_PLATFORM, "")).strip()
    if kind not in ROLES:
        raise ConfigError(f"모르는 역할입니다: {kind} (쓸 수 있는 값: {', '.join(ROLES)})")
    if kind == PLATFORM:
        known = sorted(known_platforms(name) if callable(known_platforms) else known_platforms)
        if not name:
            raise ConfigError(f"platform 역할에는 플랫폼을 주어야 합니다(--platform 또는 {ENV_PLATFORM}). 들어 있는 플랫폼: {', '.join(known)}")
        if name not in known:
            available = f" (들어 있는 플랫폼: {', '.join(known)})" if known else ""
            raise ConfigError(f"들어 있지 않은 플랫폼입니다: {name}{available}")
        return Role(PLATFORM, name)
    if name:
        raise ConfigError(f"{kind} 역할에는 플랫폼을 줄 수 없습니다(플랫폼은 platform 역할에만 줍니다)")
    return Role(kind)


def hub_attached(role: Role, env: Mapping[str, str]) -> bool:
    """플랫폼 역할에 허브 주소나 접점 비밀을 하나라도 주었으면 "허브에 물린 플랫폼"이다.

    값이 다 있는지·맞는지는 여기서 보지 않는다. 물린 플랫폼인데 값이 모자라면 접점 클라이언트가 기동을 거부한다
    (혼자 뜨는 방식으로 조용히 풀리지 않게). 빈 값은 주지 않은 것으로 본다.
    """
    return role.kind == PLATFORM and any(env.get(name, "").strip()
                                         for name in (ENV_HUB_URL, ENV_LINK_SECRET, ENV_LINK_SECRET_FILE))
