"""이 설치본에서 실제로 불러올 수 있는 플랫폼·확장 이름.

설치본을 조립할 때 플랫폼이나 확장 폴더를 뺄 수 있어, 들어 있는 목록 표(BUILTIN)만으로는 알 수 없다.
없는지 판정하는 것은 각 표의 주인(platforms.registry, core.extensions)이 한다. `register`로 더한 것은 넣지 않는다.
"""

from __future__ import annotations

from ..platforms import registry
from . import extensions as ext_registry


def platforms(requested: str | None = None) -> tuple[str, ...]:
    """설치된 플랫폼 이름(BUILTIN 순서)."""
    missing = registry.missing_names(requested)
    return tuple(name for name in registry.builtin_names(requested) if name not in missing)


def extensions() -> tuple[str, ...]:
    """설치된 확장 이름(BUILTIN 순서). 이 서버에서 쓸 수 있는지·켜져 있는지는 보지 않는다."""
    missing = ext_registry.missing_names()
    return tuple(name for name in ext_registry.builtin_modules() if name not in missing)
