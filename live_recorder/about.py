"""설정 > 정보: 이 서버를 돌리는 주요 요소의 판. 비밀값·경로·주소는 넣지 않는다.

FFmpeg·외부 도구는 실행해서 판을 읽으므로 스레드에서 부른다. 플랫폼 모듈의 외부 도구는 돌고 있는 동안 갱신될 수 있어
결과를 기억하지 않고 부를 때마다 다시 읽는다.
"""
from __future__ import annotations

import importlib.metadata as metadata
import platform
import re
import sqlite3
import ssl
import subprocess
import sys
from typing import Any

from . import PROGRAM_NAME, __version__

# 웹 서버를 이루는 Python 묶음(requirements.txt의 직접 의존성과 그 바탕)
PACKAGES = ("fastapi", "starlette", "uvicorn", "pydantic", "httpx")


def _tool_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=15).stdout
        return out.splitlines()[0][:120] if out else "알 수 없음"
    except (OSError, subprocess.TimeoutExpired):
        return "없음"


def _version_word(line: str) -> str:
    """'ffmpeg version 9.0.3 Copyright …' → '9.0.3'. 모양이 다르면 그 줄을 그대로 둔다."""
    m = re.search(r"\bversion\s+(\S+)", line)
    return m.group(1) if m else line


def _package(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "없음"


def _row(label: str, value: Any) -> dict[str, str]:
    return {"label": label, "value": str(value)[:200]}


def _tool(label: str, exe: str) -> dict[str, str]:
    return _row(label, _version_word(_tool_version(exe)))


def _groups(tools: list[dict[str, Any]]) -> dict[str, Any]:
    return {"groups": [
        {"title": "프로그램", "rows": [_row(PROGRAM_NAME, __version__)]},
        {"title": "실행 환경", "rows": [
            _row("Python", sys.version.split()[0]),
            _row("OpenSSL", ssl.OPENSSL_VERSION.removeprefix("OpenSSL ")),
            _row("SQLite", sqlite3.sqlite_version),
            _row("운영체제", platform.platform(terse=True)),
        ]},
        *tools,
        {"title": "웹 서버 묶음", "rows": [_row(name, _package(name)) for name in PACKAGES]},
    ]}


def collect(cfg, enabled_platforms: list[str], disabled_platforms: list[str] = ()) -> dict[str, Any]:
    """{groups: [{title, rows: [{label, value}]}]}. 확장 줄은 부르는 쪽(ExtensionHost.about)이 붙인다."""
    from .diagnostics import _platform_tools   # 녹화 자료를 읽는 쪽이다. 허브는 부르지 않는다

    groups = [{"title": "영상 도구", "rows": [_tool("FFmpeg", cfg.ffmpeg), _tool("FFprobe", cfg.ffprobe)]}]
    tools = _platform_tools(enabled_platforms, disabled_platforms)  # 켜진 플랫폼 모듈이 밝힌 외부 도구의 "판 (출처)"
    if tools:
        groups.append({"title": "플랫폼 외부 도구", "rows": [_row(k, v) for k, v in tools.items()]})
    return _groups(groups)


def collect_hub(cfg, *, postproc: bool) -> dict[str, Any]:
    """허브의 정보. 허브가 쓰는 영상 도구는 후처리 결과를 다시 보는 FFprobe뿐이다."""
    return _groups([{"title": "영상 도구", "rows": [_tool("FFprobe", cfg.ffprobe)]}] if postproc else [])
