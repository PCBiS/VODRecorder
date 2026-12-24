"""Chrome 실행과 공통 도구(PoC와 상시 시청이 함께 쓴다)."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

from . import chzzk, cookies

UA_TEMPLATE = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/{major}.0.0.0 Safari/537.36")
# Playwright 기본 인자 중 음소거·자동화 표시는 뺀다(소리 나는 일반 Chrome)
IGNORE_DEFAULT_ARGS = ["--mute-audio", "--enable-automation", "--headless"]
_VERSION = re.compile(r"\d+\.\d+\.\d+\.\d+")
# 프로필의 쿠키 저장소. Chrome 158은 Default/Cookies(+journal)에 쓴다(확인함). Network/는 다른 판 대비.
# 쿠키를 지울 때는 이것만이 아니라 프로필 폴더를 통째로 지운다(clear_profile)
COOKIE_STORES = ("Default/Cookies", "Default/Cookies-journal", "Default/Network/Cookies", "Default/Network/Cookies-journal")

# ---- Chrome 샌드박스 ----
SANDBOX_HINT = ("Chrome 샌드박스를 켤 수 없습니다. 컨테이너 설정을 확인하세요: seccomp/chrome.json 프로필을 주었거나, "
                "(compose·Portainer가 podman 6.1 소켓에 붙는 경우) seccomp는 지정하지 않고 cap_drop에서 SYS_CHROOT 하나만 "
                "남겼는지, user가 1000이고 no-new-privileges가 있는지(seccomp/README.md). 위험을 알고 끄려면 CHROME_SANDBOX=0")
# 샌드박스를 만들지 못하고 끝날 때 Chrome stderr에 남는 줄(podman 기본 seccomp, Docker 기본 seccomp, user namespace 막힘).
# podman 기본 seccomp에서는 zygote가 끝나는 때에 따라 앞 두 줄 중 하나가 나온다(Chrome 158, 반씩 섞여 나옴 확인)
SANDBOX_FAIL = re.compile(r"zygote process exited prematurely|failed to receive hello message from zygote"
                          r"|no usable sandbox|failed to move to new namespace", re.I)
_SANDBOX_OFF = ("0", "false", "no", "off")


class SandboxError(RuntimeError):
    """샌드박스를 켜고 띄운 Chrome이 샌드박스를 만들지 못하고 끝났다."""

    def __init__(self, msg: str = SANDBOX_HINT) -> None:
        super().__init__(msg)


class SandboxInactive(SandboxError):
    """샌드박스를 켜고 띄웠는데 renderer가 샌드박스 밖에 있다. 그 Chrome으로 바깥 페이지를 열지 않는다."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"Chrome 샌드박스가 걸리지 않아 시청을 멈췄습니다({detail}). " + SANDBOX_HINT)


class SandboxUnknown(SandboxError):
    """샌드박스를 켜고 띄웠는데 여러 번 봐도 걸렸는지 판정하지 못했다(renderer를 못 찾음, /proc을 못 읽음).
    걸렸다고 확인하지 못한 Chrome으로는 계속 보지 않는다."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"Chrome 샌드박스가 걸렸는지 확인하지 못해 시청을 멈췄습니다({detail}). "
                         "잠시 뒤 다시 시도합니다. 계속되면 컨테이너 설정(/proc 접근, 실행 사용자)을 확인하세요")


def browser_pid(profile: Path, proc: Path = Path("/proc")) -> int | None:
    """이 프로필로 띄운 Chrome 본 프로세스(--type= 없음)의 pid. Playwright가 띄운 Chrome(PoC)의 샌드박스 확인용."""
    needles = {f"--user-data-dir={p}".encode() for p in (profile, os.path.abspath(profile))}
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            args = (d / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(a in needles for a in args) and not any(a.startswith(b"--type=") for a in args):
            return int(d.name)
    return None


def sandbox_requested() -> bool:
    """환경 변수 CHROME_SANDBOX(기본 1). 0·false·no·off만 끈다. 모르는 값은 켠다."""
    return os.environ.get("CHROME_SANDBOX", "1").strip().lower() not in _SANDBOX_OFF


def sandbox_failed(stderr_log: Path) -> bool:
    """Chrome stderr 기록 끝부분에 샌드박스를 만들지 못한 줄이 있는가. 원문은 돌려주지 않는다."""
    try:
        with open(stderr_log, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            text = f.read().decode(errors="replace")
    except OSError:
        return False
    return bool(SANDBOX_FAIL.search(text))


def _proc_status(d: Path) -> dict[str, str] | None:
    try:
        return {k: v.strip() for k, _, v in (line.partition(":") for line in (d / "status").read_text().splitlines())}
    except OSError:
        return None


def _proc_ns(d: Path) -> tuple[str, str] | None:
    try:
        return os.readlink(d / "ns" / "user"), os.readlink(d / "ns" / "pid")
    except OSError:
        return None


def sandbox_state(browser_pid: int, proc: Path = Path("/proc")) -> dict:
    """Chrome 네임스페이스 샌드박스(1층)가 걸렸는지 renderer로 본다.

    browser의 자손(PPid 사슬) 중 --type=renderer인 프로세스가 모두 browser와 다른 user·pid 네임스페이스에
    있으면 True, 하나라도 같으면 False, renderer가 없거나 읽지 못하면 None. ns 링크를 못 읽으면 NSpid 깊이로
    본다. 자식 프로세스는 cmdline을 공백으로 이은 한 덩어리로 다시 쓰므로 NUL과 공백으로 모두 나눈다.
    """
    parents: dict[int, int] = {}
    renderers = []
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        st = _proc_status(d)
        try:
            parents[int(d.name)] = int(st["PPid"]) if st else 0
            raw = (d / "cmdline").read_bytes()
        except (OSError, KeyError, ValueError):
            continue
        if b"--type=renderer" in raw.replace(b"\0", b" ").split():
            renderers.append(int(d.name))

    def descends(pid: int) -> bool:
        for _ in range(16):
            pid = parents.get(pid, 0)
            if pid == browser_pid:
                return True
            if pid <= 0:
                return False
        return False

    b = proc / str(browser_pid)
    b_st, b_ns = _proc_status(b), _proc_ns(b)
    if b_st is None:
        return {"active": None, "renderers": 0, "detail": "browser 프로세스를 읽지 못함"}
    mine = [r for r in renderers if descends(r)]
    if not mine:
        return {"active": None, "renderers": 0, "detail": "renderer를 찾지 못함"}
    isolated = []
    for r in mine:
        d = proc / str(r)
        r_ns = _proc_ns(d)
        if b_ns and r_ns:
            isolated.append(r_ns[0] != b_ns[0] and r_ns[1] != b_ns[1])
            continue
        r_st = _proc_status(d)
        b_depth = len(b_st.get("NSpid", "").split())
        r_depth = len((r_st or {}).get("NSpid", "").split())
        if b_depth and r_depth:  # 사라졌거나 못 읽은 renderer는 건너뛴다
            isolated.append(r_depth > b_depth)
    n = len(isolated)
    if not n:
        return {"active": None, "renderers": 0, "detail": "renderer 네임스페이스를 읽지 못함"}
    if all(isolated):
        return {"active": True, "renderers": n, "detail": f"renderer {n}개가 browser와 다른 user·pid 네임스페이스에 있음"}
    return {"active": False, "renderers": n,
            "detail": f"renderer {n}개 중 {n - sum(isolated)}개가 browser와 같은 네임스페이스에 있음"}


def child_env(display: bool = False) -> dict[str, str]:
    """앱이 띄우는 Chrome·도구에 넘길 환경. 쿠키 환경 변수(cookies.ENV_NAMES)는 넘기지 않는다."""
    env = {k: v for k, v in os.environ.items() if k not in cookies.ENV_NAMES}
    if display:
        env.setdefault("DISPLAY", ":99")
    return env


def version_number(text: str | None) -> str | None:
    """'Chrome/158.0.8127.107'·'Google Chrome 158.0.8127.107' 같은 글에서 판 번호만."""
    m = _VERSION.search(text or "")
    return m.group(0) if m else None


def launch_args(headless: bool, ua_override: bool, version: str | None, no_sandbox: bool) -> list[str]:
    args = [
        "--autoplay-policy=no-user-gesture-required",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1600,900",
        "--lang=ko-KR",
    ]
    if headless:
        args.append("--headless=new")
        if ua_override and version:
            args.append("--user-agent=" + UA_TEMPLATE.format(major=version.split(".")[0]))
    if no_sandbox:
        args.append("--no-sandbox")
    return args


def chrome_version() -> str | None:
    exe = shutil.which("google-chrome") or "/opt/google/chrome/chrome"
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20, env=child_env()).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return version_number(out)


def pulse_sink_inputs() -> dict:
    try:
        p = subprocess.run(["pactl", "list", "sink-inputs"], capture_output=True, text=True, timeout=10,
                           env=child_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": type(e).__name__}
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or "").strip()[:200]}
    blocks = [b for b in p.stdout.split("Sink Input #") if b.strip()]
    apps = []
    for b in blocks:
        m = re.search(r'application\.name = "([^"]*)"', b)
        corked = re.search(r"Corked: (\w+)", b)
        mute = re.search(r"Mute: (\w+)", b)
        apps.append({"app": m.group(1) if m else None, "corked": corked.group(1) if corked else None,
                     "mute": mute.group(1) if mute else None})
    return {"ok": True, "count": len(blocks), "inputs": apps}


def chrome_running() -> bool:
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                if (p / "comm").read_text().strip() in ("chrome", "google-chrome"):
                    return True
            except OSError:
                pass
    return False


def clear_stale_locks(profile: Path) -> list[str]:
    """컨테이너가 재시작되면 옛 호스트명의 Singleton* 잠금이 남아 Chrome이 뜨지 않는다.
    이 컨테이너에 Chrome이 없을 때만 지운다."""
    names = ["SingletonLock", "SingletonCookie", "SingletonSocket"]
    if chrome_running():
        return []
    removed = []
    for n in names:
        f = profile / n
        if f.is_symlink() or f.exists():
            f.unlink()
            removed.append(n)
    return removed


def profile_in_use(profile: Path, proc: Path = Path("/proc")) -> bool:
    """이 프로필로 띄운 Chrome 프로세스(자식 포함)가 남았는가. 자식(렌더러·네트워크 서비스 등)은 cmdline을
    공백으로 이어 다시 쓰므로 인자 단위가 아니라 글자로 찾고, 뒤 경계를 본다(profile과 profile-poc를 가린다)."""
    needles = {f"--user-data-dir={p}".encode() for p in (profile, os.path.abspath(profile))}
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            raw = (p / "cmdline").read_bytes()
        except OSError:
            continue
        for needle in needles:
            i = raw.find(needle)
            while i >= 0:
                if raw[i + len(needle):i + len(needle) + 1] in (b"", b"\0", b" "):
                    return True
                i = raw.find(needle, i + 1)
    return False


def clear_profile(profile: Path, proc: Path = Path("/proc")) -> list[str] | None:
    """Chrome 프로필 폴더를 통째로 지운다(로그아웃 주소는 부르지 않는다). 쿠키 저장소뿐 아니라 Local Storage·
    IndexedDB·Cache·History·Service Worker 같은 로그인 흔적도 함께 없앤다. 다음에 Chrome을 띄우면 새로 만든다.
    이 프로필을 쓰는 Chrome이 있으면 건드리지 않고 None. 지운 맨 위 항목 이름 목록을 돌려준다(없었으면 빈 목록)."""
    if profile_in_use(profile, proc):
        return None
    if profile.is_symlink():
        profile.unlink()
        return [profile.name]
    if not profile.is_dir():
        return []
    removed = sorted(p.name for p in profile.iterdir())
    shutil.rmtree(profile)
    return removed


def kill_profile_browser(profile: Path, proc: Path = Path("/proc")) -> int | None:
    """이 프로필로 띄운 Chrome 본 프로세스를 끈다(자식은 따라 끝난다). 끈 pid나 None."""
    pid = browser_pid(profile, proc)
    if pid is None:
        return None
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return None
    return pid


async def pin_master(ctx, stats: dict, height: int, how: str) -> None:
    """144p 시험: master playlist를 고쳐 height 변형만 받게 한다. stats에 횟수를 센다."""

    async def handle(route):
        try:
            resp = await route.fetch()
            body = await resp.text()
            new, kept = chzzk.filter_master(body, height, how)
            if kept is None:
                await route.fulfill(response=resp)
                return
            stats["rewrites"] += 1
            stats["kept"] = kept
            # 본문을 바꿨으니 길이·압축 헤더는 빼고 보낸다.
            headers = {k: v for k, v in resp.headers.items()
                       if k.lower() not in ("content-length", "content-encoding", "transfer-encoding")}
            await route.fulfill(status=resp.status, headers=headers, body=new)
        except Exception as e:
            stats["errors"] += 1
            stats["last_error"] = type(e).__name__
            try:
                await route.continue_()
            except Exception:
                pass

    await ctx.route(chzzk.MASTER_PLAYLIST, handle)


class MediaMeter:
    """영상 조각 응답의 content-length와 트랙(…/360p/…) 경로를 센다."""

    def __init__(self):
        self.bytes = 0
        self.unknown = 0
        self.renditions: dict[str, int] = {}

    def on_response(self, resp) -> None:
        try:
            url = resp.url
            if not chzzk.MEDIA_SEGMENT.search(url):
                return
            m = chzzk.RENDITION.search(url)
            key = m.group(1) if m else "?"
            self.renditions[key] = self.renditions.get(key, 0) + 1
            n = resp.headers.get("content-length")
            if n and n.isdigit():
                self.bytes += int(n)
            else:
                self.unknown += 1
        except Exception:
            pass

    def take(self) -> dict:
        out = {"kb": round(self.bytes / 1024), "no_len": self.unknown, "tracks": self.renditions}
        self.bytes, self.unknown, self.renditions = 0, 0, {}
        return out
