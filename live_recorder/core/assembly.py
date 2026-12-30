"""이미지를 조립할 때 적은 설치 목록.

이미지는 조립할 때 고른 플랫폼을 `live_recorder/assembly.json`에 적는다. 소스나 휠로 설치한 곳에는 이 파일이 없다.
파일을 읽기만 하고 플랫폼 코드는 불러오지 않으므로 허브와 헬스체크도 쓸 수 있다.
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import ConfigError

FILE = Path(__file__).resolve().parent.parent / "assembly.json"


def platforms(path: Path | None = None) -> tuple[str, ...] | None:
    """이미지에 넣은 플랫폼(허브만 넣었으면 빈 튜플). 이미지가 아니면 None이다. 읽을 수 없는 파일은 거부한다."""
    try:
        text = (path or FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ConfigError("이미지의 설치 목록을 읽을 수 없습니다") from e
    try:
        names = json.loads(text)["platforms"]
    except (ValueError, KeyError, TypeError) as e:
        raise ConfigError("이미지의 설치 목록이 올바르지 않습니다") from e
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names):
        raise ConfigError("이미지의 설치 목록이 올바르지 않습니다")
    return tuple(names)
