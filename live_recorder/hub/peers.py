"""허브가 아는 플랫폼 인스턴스: 주소와 플랫폼별 접점 비밀.

스택(또는 실행기)이 환경변수로 준다. 허브는 이 목록과 실제 응답으로 "설치됨"을 안다(설계 9.6).

- `LIVE_RECORDER_HUB_PLATFORMS`: `<플랫폼>=http://<주소>:<포트>` 또는 `<플랫폼>=unix:<절대 경로>`를 쉼표로 이은 꼴. 주소는 안쪽 망의 원점이다.
- `LIVE_RECORDER_LINK_SECRET_<플랫폼 대문자>` 또는 `LIVE_RECORDER_LINK_SECRET_FILE_<플랫폼 대문자>`: 그 플랫폼과만 나누는 비밀.

하나라도 틀리면 허브는 뜨지 않는다. 안내에는 값을 싣지 않고, 읽은 비밀은 실패해도 환경에서 지운다.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
from typing import MutableMapping
from urllib.parse import urlsplit

from ..core import link
from ..core.config import ConfigError, check_socket

log = logging.getLogger("live_recorder.hub.peers")
_warned_secret_platforms: set[str] = set()

ENV_PLATFORMS = "LIVE_RECORDER_HUB_PLATFORMS"
SECRET_PREFIX = "LIVE_RECORDER_LINK_SECRET_"
SECRET_FILE_PREFIX = "LIVE_RECORDER_LINK_SECRET_FILE_"
MAX_PLATFORMS = 16
MAX_SECRET_CHARS = 4096

_PLATFORM = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
_HOST = re.compile(r"[a-zA-Z0-9.:%_-]+\Z")


@dataclass(frozen=True)
class Peer:
    """플랫폼 인스턴스 하나. 비밀은 `link.Secret`이라 repr·로그에 드러나지 않는다."""

    platform: str
    scheme: str
    host: str
    port: int | None
    secret: link.Secret

    @property
    def origin(self) -> str:
        if self.scheme == "unix":
            return "http://localhost"
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}" + (f":{self.port}" if self.port else "")


def _fail(why: str) -> ConfigError:
    return ConfigError(
        f"허브의 플랫폼 설정이 잘못됐습니다: {why}. {ENV_PLATFORMS}에 `플랫폼=http://주소:포트`를 쉼표로 적고, "
        f"플랫폼마다 {SECRET_PREFIX}<플랫폼 대문자>(또는 {SECRET_FILE_PREFIX}<플랫폼 대문자> 가운데 하나만)를 주어야 합니다")


def _origin(url: str) -> tuple[str, str, int | None]:
    if url.startswith("unix:"):
        check_socket(url[5:])
        return "unix", url[5:], None
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or not _HOST.match(parts.hostname) or parts.path not in ("", "/") or "?" in url or "#" in url):
        raise ValueError
    if parts.port == 0:
        raise ValueError
    return parts.scheme, parts.hostname, parts.port


def read_peers(env: MutableMapping[str, str]) -> dict[str, Peer]:
    """환경변수에서 플랫폼 목록을 읽는다. 비밀 변수는 결과와 무관하게 env에서 지운다(자식 환경·진단에 남지 않게)."""
    secrets = {name: env.pop(name) for name in [n for n in env if n.startswith(SECRET_PREFIX)]}
    listed = env.get(ENV_PLATFORMS, "").strip()
    if not listed:
        raise _fail("플랫폼 목록이 비었습니다")
    peers: dict[str, Peer] = {}
    used: set[str] = set()
    seen: list[link.Secret] = []
    try:
        items = [item.strip() for item in listed.split(",") if item.strip()]
        if len(items) > MAX_PLATFORMS:
            raise ValueError
        for item in items:
            platform, sep, url = item.partition("=")
            platform = platform.strip()
            # 이름이 `file_`로 시작하면 비밀 변수 이름이 파일 변수와 겹친다
            if not sep or not _PLATFORM.match(platform) or platform.startswith("file_") or platform in peers:
                raise ValueError
            scheme, host, port = _origin(url.strip())
            value_name, file_name = SECRET_PREFIX + platform.upper(), SECRET_FILE_PREFIX + platform.upper()
            raw, filename = secrets.get(value_name, ""), secrets.get(file_name, "")
            used.update((value_name, file_name))
            if bool(raw.strip()) == bool(filename.strip()):
                raise ValueError  # 없거나 둘 다 줌
            if filename.strip():
                with Path(filename).open("rb") as file:
                    if os.fstat(file.fileno()).st_mode & 0o077 != 0 and platform not in _warned_secret_platforms:
                        _warned_secret_platforms.add(platform)
                        log.warning("연결 비밀 파일 권한이 넓습니다(0600 또는 0400 권장): %s", platform,
                                    extra={"event": "link_secret_file_mode", "platform": platform})
                    data = file.read(MAX_SECRET_CHARS + 1)
                raw = data.decode("utf-8")
            if len(raw) > MAX_SECRET_CHARS:
                raise ValueError
            secret = link.Secret.from_text(raw)
            # 플랫폼마다 다른 비밀이어야 한 플랫폼의 비밀이 새도 다른 플랫폼을 사칭하지 못한다
            if any(secret.same_as(other) for other in seen):
                raise ValueError
            seen.append(secret)
            peers[platform] = Peer(platform, scheme, host, port, secret)
    except (OSError, ValueError):
        raise _fail("목록이나 비밀을 읽을 수 없습니다") from None
    if not peers:
        raise _fail("플랫폼 목록이 비었습니다")
    if any(name not in used and value.strip() for name, value in secrets.items()):
        raise _fail("목록에 없는 플랫폼의 비밀이 있습니다")
    return peers
