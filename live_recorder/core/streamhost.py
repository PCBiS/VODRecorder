"""영상 주소 검사. 플랫폼이 재생 정보로 준 주소는 처음 보는 호스트여도 받는다.

CDN은 예고 없이 바뀐다. 호스트 목록으로 막으면 정상 방송을 녹화하지 못한다(예: 치지직의 `navercdn.com`).
여기서 보는 것은 셋뿐이다: https, 사용자 정보·제어문자 없음, 공인 주소(이름이 내부망을 가리켜도 받지 않는다).
쿠키나 로그인 값을 싣는 요청에는 쓰지 않는다. 그런 요청은 `platforms.base.host_allowed`의 정해진 호스트로만 보낸다.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from urllib.parse import urlsplit

_NAME = re.compile(r"(?=.{4,253}\Z)[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)+\Z")
CACHE_SECONDS = 300.0
RETRY_SECONDS = 30.0  # 확인한 이름의 재조회가 실패했을 때 다시 물을 때까지(조회가 시간 초과로 끝나면 요청마다 멈춘다)
_CACHE: dict[str, float] = {}  # 공인 주소로 확인한 이름 → 그 시각. 조각마다 다시 묻지 않는다
_LOCK = threading.Lock()


def host_of(url: object) -> str | None:
    """https 주소의 호스트 이름(소문자). 꼴이 맞지 않으면 None. DNS는 묻지 않는다."""
    if not isinstance(url, str) or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 - 범위를 벗어난 포트면 ValueError
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return None
    try:
        return host if _public(host) else None
    except ValueError:
        return host if _NAME.match(host) and not host.rsplit(".", 1)[-1].isdigit() else None


def image_ok(url: object) -> bool:
    """화면에 보일 썸네일 주소인가. 그림은 브라우저가 쿠키 없이 직접 열고 서버는 요청하지 않으므로 이름을 조회하지 않는다."""
    return host_of(url) is not None and len(url) <= 2048 and not any(c in url for c in "\"'<>")  # type: ignore[arg-type]


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def _lookup(host: str) -> str:
    now = time.monotonic()
    with _LOCK:
        at = _CACHE.get(host)
    if at is not None and now - at < CACHE_SECONDS:
        return "ok"
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        ok = bool(found) and all(_public(a) for a in found)
    except (OSError, UnicodeError, ValueError):
        # 이름을 못 찾았다. 이미 공인 주소로 확인한 이름이면 이름 서버가 잠깐 끊긴 것이므로 받던 것을 계속 받는다.
        # 처음 묻는 이름이면 기억하지 않으므로 다시 시도할 때 다시 묻는다
        if at is None:
            return "unresolved"
        with _LOCK:
            _CACHE[host] = time.monotonic() - CACHE_SECONDS + RETRY_SECONDS  # 조회에 걸린 시간은 빼고 잰다
        return "ok"
    with _LOCK:
        if ok:
            _CACHE[host] = now
        else:
            _CACHE.pop(host, None)
    return "ok" if ok else "refused"


def check(url: object) -> str:
    """`ok`(받는다) · `refused`(꼴이 틀렸거나 내부망) · `unresolved`(이름을 찾지 못함. 다시 해 볼 만하다)."""
    host = host_of(url)
    if host is None:
        return "refused"
    try:
        return "ok" if _public(host) else "refused"
    except ValueError:
        return _lookup(host)


def allowed(url: object) -> bool:
    """플랫폼이 준 영상 주소를 받아도 되는가. DNS를 물을 수 있으므로 이벤트 루프에서는 스레드로 부른다."""
    return check(url) == "ok"
