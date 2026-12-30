"""명령줄에서 서버를 띄우기 전에 정하는 프로세스의 플랫폼 범위."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Scope:
    platform: str | None
    hub: bool = False        # 허브 역할
    attached: bool = False   # 허브에 물린 플랫폼 역할


_scope: Scope | None = None


class PlatformMismatch(ValueError):
    """이 프로세스에 다른 플랫폼을 지정한 요청."""


def initialize(platform_id: str | None, *, hub: bool = False, attached: bool = False) -> None:
    """범위를 한 번 확정한다. 같은 값으로 다시 확인할 수 있다."""
    global _scope
    if hub and platform_id or attached and not platform_id:
        raise RuntimeError("허브 역할에는 플랫폼이 없고, 허브에 물리는 것은 플랫폼 역할뿐입니다")
    chosen = Scope(platform_id, hub, attached)
    if _scope is None:
        _scope = chosen
    elif _scope != chosen:
        raise RuntimeError("프로세스의 플랫폼 범위는 바꿀 수 없습니다")


def platform() -> str | None:
    return _scope.platform if _scope is not None else None


def is_hub() -> bool:
    return _scope.hub if _scope is not None else False


def attached() -> bool:
    return _scope.attached if _scope is not None else False


def select(requested: str | None, fallback: str) -> str:
    """요청에서 플랫폼을 생략하면 자기 플랫폼이나 기존 기본값을 쓴다."""
    own = platform()
    if own and requested and requested != own:
        raise PlatformMismatch(f"이 프로세스는 {own} 플랫폼만 처리합니다")
    return requested or own or fallback


def legacy_platform(row: Mapping[str, Any], default: str, *, empty_is_default: bool = True) -> str | None:
    """플랫폼 칸이 없거나 빈 옛 자료의 플랫폼을 해석한다.

    역할 없는 실행(all)은 기존 규칙을 그대로 쓰고, 플랫폼 역할에서는 자기 플랫폼이
    기본 플랫폼(치지직)일 때만 옛 규칙대로 기본 플랫폼으로 읽는다.
    다른 플랫폼 역할에서는 None(자기 것이 아님)으로 돌려준다.
    """
    own = platform()
    if own is None:
        raw = (row.get("platform") or default) if empty_is_default else row.get("platform", default)
        return raw if isinstance(raw, str) or raw is None else str(raw)
    pid = row.get("platform")
    if isinstance(pid, str) and pid:
        return pid
    return default if own == default else None
