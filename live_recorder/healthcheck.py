"""컨테이너 헬스체크. 역할에 맞는 주소가 200이면 0으로 끝난다. 이미지의 HEALTHCHECK가 부른다.

- 한 프로세스 실행과 허브에 물리지 않은 플랫폼: `GET /status`
- 허브와 실행기: `GET /status/hub`
- 허브에 물린 플랫폼: `GET /internal/health`(허브의 서명 없이 받는 유일한 주소)
"""

import contextlib
import http.client
import os
import socket
import sys
from typing import Mapping

from .core import roles
from .core.config import check_socket


def target(env: Mapping[str, str]) -> str:
    kind = roles.specified(None, env) or roles.default_server().kind
    if kind in (roles.HUB, roles.SUPERVISOR):
        return "/status/hub"
    return "/internal/health" if roles.hub_attached(roles.Role(kind), env) else "/status"


def main() -> int:
    try:
        path = target(os.environ)
        host = os.environ.get("LIVE_RECORDER_HOST", "127.0.0.1")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        port = int(os.environ.get("LIVE_RECORDER_PORT", "8080"))
        with contextlib.closing(http.client.HTTPConnection(host, port, timeout=5)) as conn:
            if path == "/internal/health" and (uds := os.environ.get("LIVE_RECORDER_LINK_SOCKET")):
                check_socket(uds)
                conn.sock = socket.socket(socket.AF_UNIX)
                conn.sock.settimeout(5)
                conn.sock.connect(uds)
            conn.request("GET", path)
            with conn.getresponse() as resp:
                return 0 if resp.status == 200 else 1
    except (OSError, ValueError, http.client.HTTPException):
        return 1


if __name__ == "__main__":
    sys.exit(main())
