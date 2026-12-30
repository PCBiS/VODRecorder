"""웹 서버. 뼈대는 `app.py`(앱 만들기·접근 관문·화면 문서·공통 오류 형식)·`auth.py`(인증)·`access.py`(접근 규칙),
기능별 경로는 `routes/`의 묶음이다. 아래는 이 패키지가 밖에 내놓는 이름이다.

이름은 처음 쓸 때 불러온다: 허브는 엔진을 모르는 모듈(`auth`·`authstate`·`access`·`keyauth`·`shell`)만 가져다 쓰므로,
패키지를 불러오는 것만으로 `app`(녹화 엔진)이 따라오면 안 된다.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .access import ACCESS_RULES, LOGIN, PUBLIC, VIEW, access_level
    from .app import create_app, run
    from .auth import SESSION_COOKIE, VIEW_ONLY_GUIDE
    from .shell import UI_DIR, UIStaticFiles, content_security_policy

_HOME = {"ACCESS_RULES": "access", "LOGIN": "access", "PUBLIC": "access", "VIEW": "access", "access_level": "access",
         "create_app": "app", "run": "app", "SESSION_COOKIE": "auth", "VIEW_ONLY_GUIDE": "auth",
         "UI_DIR": "shell", "UIStaticFiles": "shell", "content_security_policy": "shell"}

__all__ = ["ACCESS_RULES", "LOGIN", "PUBLIC", "SESSION_COOKIE", "UIStaticFiles", "UI_DIR", "VIEW", "VIEW_ONLY_GUIDE",
           "access_level", "content_security_policy", "create_app", "run"]


def __getattr__(name: str) -> Any:
    home = _HOME.get(name)
    if home is None:
        try:
            return import_module(f"{__name__}.{name}")       # 하위 모듈(`web.app` 등)
        except ModuleNotFoundError as e:
            if e.name != f"{__name__}.{name}":
                raise
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(f"{__name__}.{home}"), name)
    globals()[name] = value
    return value
