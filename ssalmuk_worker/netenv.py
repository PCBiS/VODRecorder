"""프록시 환경 점검(fail-closed). 작업기 망은 바깥 경로가 없고 같은 스택의 거름 프록시로만 나간다.

- HTTPS_PROXY와 https_proxy가 있고 같으며 http://<호스트>:<포트> 꼴이다(경로·자격 없음).
- HTTP_PROXY·http_proxy·ALL_PROXY·all_proxy는 없거나 비었다. urllib는 no_proxy가 없으면 루프백(CDP 주소
  http://127.0.0.1:<포트>)도 프록시로 보내므로 http 프록시를 두면 Chrome 연결이 끊긴다.
- NO_PROXY·no_proxy는 없거나 비었다.
- Chrome 관리 정책 파일의 ProxySettings가 fixed_servers이고 ProxyServer의 호스트·포트가 HTTPS_PROXY와 같다.
거부 사유는 코드(proxy_env:<항목>)만 낸다. 프록시 값은 로그에 남기지 않는다. 표준 라이브러리만 쓴다.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Mapping

POLICY_PATH = Path("/etc/opt/chrome/policies/managed/ssalmuk.json")
POLICY_MAX = 64 * 1024
_PROXY = re.compile(r"http://([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?):([0-9]{1,5})/?\Z")
_SERVER = re.compile(r"(?:http://)?([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?):([0-9]{1,5})\Z")
FORBIDDEN_SET = ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
NO_PROXY = ("NO_PROXY", "no_proxy")


def _hostport(m: re.Match | None) -> tuple[str, int] | None:
    if not m:
        return None
    port = int(m.group(2))
    return (m.group(1).lower(), port) if 0 < port < 65536 else None


def read_policy(path: Path = POLICY_PATH) -> dict | None:
    """정책 파일(일반 파일, 링크 아님, 64 KiB 이하의 JSON 객체). 아니면 None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > POLICY_MAX:
            return None
        raw = os.read(fd, POLICY_MAX + 1)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def check(environ: Mapping[str, str] | None = None, policy_path: Path = POLICY_PATH) -> tuple[bool, str]:
    """(통과, 코드). 통과면 코드는 ok."""
    env = os.environ if environ is None else environ
    up, low = env.get("HTTPS_PROXY", ""), env.get("https_proxy", "")
    if not up or not low:
        return False, "proxy_env:https_missing"
    if up != low:
        return False, "proxy_env:https_mismatch"
    want = _hostport(_PROXY.fullmatch(up))
    if want is None:
        return False, "proxy_env:https_form"
    for name in FORBIDDEN_SET:
        if env.get(name, ""):
            return False, f"proxy_env:{name.lower()}_set"
    for name in NO_PROXY:
        if env.get(name, ""):
            return False, "proxy_env:no_proxy_set"
    pol = read_policy(policy_path)
    if pol is None:
        return False, "proxy_env:policy_missing"
    ps = pol.get("ProxySettings")
    if not isinstance(ps, dict) or ps.get("ProxyMode") != "fixed_servers":
        return False, "proxy_env:policy_mode"
    server = ps.get("ProxyServer")
    got = _hostport(_SERVER.fullmatch(server)) if isinstance(server, str) else None
    if got != want:
        return False, "proxy_env:policy_server"
    return True, "ok"


def policy_summary(policy_path: Path = POLICY_PATH) -> dict:
    """selfcheck용: 값·주소 없이 항목 수만."""
    pol = read_policy(policy_path) or {}
    ps = pol.get("ProxySettings") if isinstance(pol.get("ProxySettings"), dict) else {}
    bl = pol.get("URLBlocklist") if isinstance(pol.get("URLBlocklist"), list) else []
    return {"present": bool(pol), "proxy_mode": ps.get("ProxyMode") if isinstance(ps.get("ProxyMode"), str) else None,
            "blocklist": len(bl), "quic_allowed": pol.get("QuicAllowed")}
