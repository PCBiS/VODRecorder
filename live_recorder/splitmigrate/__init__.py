"""운영 자료 이전 도구 (DESIGN-modular 9.9·9.16).

- `owners`: 다운로드 DB 줄마다 주인 플랫폼 판정
- `settings`: 녹화 DB 설정 키의 소속 표
- `preview`: 원본을 건드리지 않고 결과만 보고하는 미리 보기
- `convert`: 옛 자료 폴더 사본을 플랫폼별 새 자료 폴더로 변환
- `verify`: 원본 사본과 변환 결과를 읽기 전용으로 대조
"""

from __future__ import annotations

from .convert import EXIT_FAIL, convert_data_dir, verify_data_dir
from .owners import DEFAULT_PLATFORM, KNOWN_PLATFORMS, classify_downloads_db
from .preview import EXIT_OK, EXIT_STOP, preview_all, preview_downloads, preview_recorder
from .settings import classify_setting

__all__ = [
    "DEFAULT_PLATFORM",
    "EXIT_FAIL",
    "EXIT_OK",
    "EXIT_STOP",
    "KNOWN_PLATFORMS",
    "classify_downloads_db",
    "classify_setting",
    "convert_data_dir",
    "preview_all",
    "preview_downloads",
    "preview_recorder",
    "verify_data_dir",
]
