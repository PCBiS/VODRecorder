"""녹화기와 잇기. 서비스가 부르는 작은 함수들이다.

- 로그인: 녹화기 치지직 자격이 정본이다. 열쇠는 자격 파일의 stat(ino·mtime·크기)에서 만든다(값에서 만들지 않는다).
  원문은 cookie_text()가 만들어 서비스가 cookie.inbox로 한 번 쓰고 버린다.
- 1순위: 치지직이고 자동 녹화가 켜진 녹화 채널을 녹화기 순서대로, exclude_ids를 빼고 규약 상한까지.
- 팔로잉 씨앗: 녹화기 요청 창구(EXTRA 줄)를 타고 녹화기 로그인으로 한 쪽을 받는다.
- 채널별 마지막 화면: <데이터>/shots/<채널 ID>.png, 2 MiB 이하 PNG.
치지직 주소·쿠키 이름·응답 필드는 이 파일에 쓰지 않는다(플랫폼 모듈과 작업기 규약 모듈이 안다).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from ssalmuk_worker import protocol as P

PLATFORM = "chzzk"
PNG_HEAD = b"\x89PNG\r\n\x1a\n"
GATE_EXTRA = 2  # core.gate.EXTRA: 감시 확인 뒤에 선다


# ---- 로그인 ----
def login_state(cfg: Any) -> tuple[str | None, float | None]:
    """(열쇠, 저장 시각 epoch). 자격 파일이 없거나 필요한 값이 하나라도 비면 (None, None)."""
    from live_recorder.platforms import credentials as CR

    path = CR.path(cfg, PLATFORM)
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None, None
    if not stat.S_ISREG(st.st_mode):
        return None, None
    try:
        values = CR.load(cfg, PLATFORM)
        ok = all(values.get(n) for n in CR.names(PLATFORM))
    except Exception:  # noqa: BLE001 - 읽지 못하면 없는 것으로 본다(예외 문구에 값이 들 수 있어 묶지 않는다)
        ok = False
    values = None
    if not ok:
        return None, None
    return f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}", st.st_mtime


def cookie_values(cfg: Any) -> dict[str, str]:
    from live_recorder.platforms import credentials as CR

    return CR.load(cfg, PLATFORM)


def cookie_text(cfg: Any) -> str:
    """cookie.inbox에 넣을 원문({이름: 값} JSON). 부른 쪽이 쓰고 곧바로 버린다."""
    return json.dumps(cookie_values(cfg), ensure_ascii=False, separators=(",", ":"))


# ---- 1순위 ----
def group(channels: list[Any], exclude: set[str]) -> tuple[list[dict], list[dict], int]:
    """녹화 채널 → (규약 channels, 화면 줄, 후보가 되는 채널 수). 녹화기 목록 순서를 따른다."""
    used: list[dict] = []
    rows: list[dict] = []
    eligible = 0
    for c in channels:
        pid = getattr(c, "platform", None) or PLATFORM
        cid = getattr(c, "channel_id", "")
        if pid != PLATFORM or not isinstance(cid, str) or not P.HEX32.fullmatch(cid):
            continue
        name = P.text((getattr(c, "name", "") or "").strip(), 80)
        auto = bool(getattr(c, "auto_record", False))
        collect = cid not in exclude
        rank = None
        if auto and collect:
            eligible += 1
            if len(used) < P.MAX_CHANNELS:
                used.append({"id": cid, "name": name})
                rank = len(used)
        rows.append({"id": cid, "name": name, "auto_record": auto, "collect": collect, "rank": rank,
                     "over": auto and collect and rank is None})
    return used, rows, eligible


# ---- 팔로잉 씨앗 ----
async def fetch_followings(cfg: Any, values: dict[str, str], gate: Any = None) -> tuple[list[dict] | None, str]:
    """녹화기 로그인으로 팔로잉 한 쪽을 받는다. (목록 또는 None, 결과 코드). 코드에는 값·본문을 넣지 않는다."""
    import httpx

    from live_recorder.core import httpread
    from live_recorder.platforms import registry
    from live_recorder.platforms.base import host_allowed
    from ssalmuk_worker import follow

    platform = registry.get(PLATFORM)
    url = follow.url(platform.api_base(cfg))
    if not host_allowed(url, platform.allowed_hosts(cfg), bool(getattr(cfg, "allow_http", False))):
        return None, "host"
    headers = platform.request_headers("api", values)
    slot = gate.slot(GATE_EXTRA) if gate is not None else contextlib.nullcontext()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=10.0), follow_redirects=False) as client:
            async with slot as ticket:
                body = await httpread.aget(client, url, follow.RESPONSE_MAX, headers=headers)
                if ticket is not None and body.status_code == 429:
                    ticket.blocked()
    except httpx.HTTPError as e:
        return None, f"network:{type(e).__name__}"[:40]
    except Exception as e:  # noqa: BLE001 - 너무 큰 응답 등(문구는 버린다)
        return None, f"error:{type(e).__name__}"[:40]
    finally:
        headers = None
    try:
        payload = json.loads(body.content)
    except (ValueError, RecursionError):
        return None, f"http_{body.status_code}" if body.status_code != 200 else "unparsable"
    lst = follow.parse(body.status_code, payload)
    if lst is None:
        return None, f"http_{body.status_code}" if body.status_code != 200 else "unparsable"
    return lst, "ok"


class FollowCache:
    """받은 팔로잉(데이터 폴더 followings.json, 0600): {"at", "at_epoch", "key", "list"}. key는 로그인 열쇠(값 아님)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict | None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            clean = P.check_followings({"version": P.VERSION, "at": d.get("at"), "list": d.get("list"), "exclude": []})
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            return None
        if clean["list"] is None:
            return None
        return {"at": clean["at"], "at_epoch": P.num(d.get("at_epoch"), 0, 10**11), "key": P.text(d.get("key"), 80) or None,
                "list": clean["list"]}

    def save(self, doc: dict) -> None:
        write_private(self.path, json.dumps(doc, ensure_ascii=False).encode("utf-8"))


def write_private(path: Path, body: bytes) -> None:
    """0600 임시 파일에 다 쓰고 fsync한 뒤 rename."""
    path = Path(path)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ---- 채널별 마지막 화면 ----
class Shots:
    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)

    def _ensure(self) -> None:
        self.folder.mkdir(mode=0o700, exist_ok=True)

    def path(self, cid: str) -> Path | None:
        return self.folder / f"{cid}.png" if isinstance(cid, str) and P.HEX32.fullmatch(cid) else None

    def save(self, cid: str, body: bytes) -> bool:
        p = self.path(cid)
        if p is None or not body or len(body) > P.SHOT_MAX or not body.startswith(PNG_HEAD):
            return False
        self._ensure()
        write_private(p, body)
        return True

    def read(self, cid: str) -> tuple[bytes, float] | None:
        """(바이트, mtime). 없거나 링크·크기 초과·PNG 아님이면 None."""
        p = self.path(cid)
        if p is None:
            return None
        try:
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            body = P.read_fd(fd, P.SHOT_MAX, st=st)
        except (OSError, P.ProtocolError):
            return None
        finally:
            os.close(fd)
        return (body, st.st_mtime) if body.startswith(PNG_HEAD) else None

    def mtime(self, cid: str) -> float | None:
        p = self.path(cid)
        try:
            st = os.stat(p, follow_symlinks=False) if p is not None else None
        except OSError:
            return None
        return st.st_mtime if st is not None and stat.S_ISREG(st.st_mode) else None

    def prune(self, keep: set[str]) -> int:
        """1순위·팔로잉에서 빠진 채널의 그림을 지운다."""
        n = 0
        try:
            names = os.listdir(self.folder)
        except OSError:
            return 0
        for name in names:
            cid = name[:-4] if name.endswith(".png") else None
            if cid is None or not P.HEX32.fullmatch(cid) or cid in keep:
                continue
            with contextlib.suppress(OSError):
                os.unlink(self.folder / name)
                n += 1
        return n
