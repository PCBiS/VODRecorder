"""치지직 로그인 쿠키(NID_AUT, NID_SES) 읽기와 보관.

받는 꼴(파일 이름이 아니라 내용 구조로 가린다):
1. 이름·값 JSON 객체: {"NID_AUT": "...", "NID_SES": "...", ...}
2. 사이트별로 묶은 JSON 객체: {"chzzk": {"NID_AUT": "...", "NID_SES": "..."}, ...}
3. 브라우저 확장이 내보낸 JSON 배열: [{"domain": ".naver.com", "name": "NID_AUT", "value": "...", ...}, ...]
4. Netscape cookies.txt

값은 오류 문장·로그·응답에 넣지 않는다. 저장 파일은 0600이다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

NAMES = ("NID_AUT", "NID_SES")
# 쿠키 환경 변수 이름. 읽지 않는다. 시작할 때 os.environ에서 빼(scrub_env) 자식 프로세스에 넘기지 않는다(browser.child_env)
ENV_NAMES = NAMES
# 쿠키 환경 변수가 있을 때 남기는 경고. 프로세스가 시작 때 받은 환경에는 값이 남으므로 설정에서 빼라고 한다
ENV_WARNING = ("쿠키 환경 변수 NID_AUT·NID_SES는 읽지 않습니다. 프로세스 환경에 값이 남으니 compose·스택 Env에서 빼고, "
               "관리 화면 쿠키 탭에서 파일로 올리세요")
MAX_BYTES = 256 * 1024
_FORBIDDEN = re.compile(r"[\s;,\"\\]")


def _from_mapping(d: dict) -> dict[str, str] | None:
    if all(isinstance(d.get(n), str) and d.get(n).strip() for n in NAMES):
        return {n: d[n].strip() for n in NAMES}
    return None


def _domain_rank(domain: str) -> int:
    host = domain.lstrip(".").lower()
    if host == "naver.com":
        return 2
    if host.endswith(".naver.com"):
        return 1
    return 0


def _from_list(items: list) -> tuple[dict[str, str], float | None]:
    best: dict[str, tuple[int, str, float | None]] = {}
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("domain", "name", "value")):
            raise ValueError(f"JSON 쿠키 배열의 {n}번째 항목에 domain·name·value가 없습니다")
        if item["name"] not in NAMES:
            continue
        rank = _domain_rank(item["domain"])
        if rank == 0:
            continue
        exp = item.get("expirationDate", item.get("expires"))
        expires = float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0 else None
        if item.get("session") is True:
            expires = None
        cur = best.get(item["name"])
        if cur is None or rank > cur[0]:
            best[item["name"]] = (rank, item["value"], expires)
    return _finish(best)


def _from_netscape(text: str) -> tuple[dict[str, str], float | None]:
    best: dict[str, tuple[int, str, float | None]] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 7 or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", cols[4] or "0"):
            raise ValueError(f"Netscape 쿠키 파일의 {n}번째 줄 꼴이 맞지 않습니다")
        if cols[5] not in NAMES:
            continue
        rank = _domain_rank(cols[0])
        if rank == 0:
            continue
        exp = float(cols[4] or 0)
        cur = best.get(cols[5])
        if cur is None or rank > cur[0]:
            best[cols[5]] = (rank, cols[6], exp if exp > 0 else None)
    return _finish(best)


def _finish(best: dict[str, tuple[int, str, float | None]]) -> tuple[dict[str, str], float | None]:
    missing = [n for n in NAMES if n not in best or not best[n][1].strip()]
    if missing:
        raise ValueError(f"{'·'.join(missing)} 쿠키가 없습니다. 네이버에 로그인한 상태에서 내보낸 파일인지 확인하세요")
    now = time.time()
    exps = [best[n][2] for n in NAMES if best[n][2] is not None]
    if any(e <= now for e in exps):
        raise ValueError("쿠키가 이미 만료됐습니다")
    return {n: best[n][1].strip() for n in NAMES}, (min(exps) if exps else None)


def parse(text: str) -> tuple[dict[str, str], float | None, str]:
    """(값, 만료 epoch 또는 None, 알아본 꼴 이름)을 돌려준다. 못 읽으면 ValueError(내용은 넣지 않는다)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("파일 내용이 비었습니다")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("파일이 너무 큽니다(256KB 이하)")
    stripped = text.lstrip("﻿").strip()
    if stripped[:1] in "{[":
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            raise ValueError("JSON을 읽지 못했습니다") from None
        if isinstance(data, dict):
            values = _from_mapping(data)
            kind = "json-object"
            if values is None and isinstance(data.get("chzzk"), dict):
                values = _from_mapping(data["chzzk"])
                kind = "json-nested"
            if values is None:
                raise ValueError("NID_AUT·NID_SES 값을 찾지 못했습니다({\"NID_AUT\": …} 또는 {\"chzzk\": {\"NID_AUT\": …}} 꼴이 아닙니다)")
            _check(values)
            return values, None, kind
        if isinstance(data, list):
            values, expires = _from_list(data)
            _check(values)
            return values, expires, "json-array"
        raise ValueError("알아보지 못한 JSON 꼴입니다")
    if "\t" in stripped:
        values, expires = _from_netscape(stripped)
        _check(values)
        return values, expires, "netscape"
    raise ValueError("알아보지 못한 파일 꼴입니다")


def _check(values: dict[str, str]) -> None:
    for n in NAMES:
        if _FORBIDDEN.search(values[n]):
            raise ValueError(f"{n} 값에 쓸 수 없는 문자가 있습니다")


# ---- 보관 ----

def store_path(data_dir: Path) -> Path:
    return data_dir / "secrets" / "chzzk-cookies.json"


def save(data_dir: Path, values: dict[str, str], expires: float | None, kind: str) -> dict:
    path = store_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    meta = {"saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "expires": expires, "source": kind}
    body = json.dumps({**values, "_meta": meta})
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cookies-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(body)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return meta


def load(data_dir: Path) -> dict[str, str] | None:
    path = store_path(data_dir)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return _from_mapping(data)


def status(data_dir: Path) -> dict:
    """값 없이 상태만."""
    path = store_path(data_dir)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"present": False}
    except json.JSONDecodeError:
        return {"present": False, "error": "저장 파일을 읽지 못했습니다"}
    meta = data.get("_meta") or {}
    return {"present": _from_mapping(data) is not None, "names": [n for n in NAMES if data.get(n)], **meta}


def scrub_env() -> list[str]:
    """쿠키 환경 변수를 os.environ에서 뺀다. 있던 이름만 돌려준다(값은 쓰지 않는다).

    시작할 때 한 번 불러 Playwright 드라이버·PoC·Chrome 같은 자식 프로세스에 물려주지 않게 한다.
    값이 없어지지는 않는다. 이 프로세스가 시작 때 받은 환경(/proc/<pid>/environ), 부모 프로세스,
    컨테이너 설정(inspect)에는 그대로 남는다. 그래서 받지 않고 설정에서 빼라고 경고한다(ENV_WARNING).
    """
    found = [n for n in ENV_NAMES if os.environ.get(n)]
    for n in ENV_NAMES:
        os.environ.pop(n, None)
    return found
