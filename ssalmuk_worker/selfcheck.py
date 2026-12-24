"""python -m ssalmuk_worker.selfcheck: 계정·네트워크 없이 샌드박스·권한·쓰기 경로·프록시 환경을 점검한다.

출력은 JSON 한 줄, 끝 코드는 통과 0, 실패 1. 이미지 ENTRYPOINT가 작업기 본체이므로 compose에서는
entrypoint: ["tini","--","python","-m","ssalmuk_worker.selfcheck"]로 통째로 바꿔 띄운다.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
import tempfile
from pathlib import Path

from chzzk_log_ssalmuk import browser, tab

from . import netenv
from .worker import prepare_runtime_dirs

CAP_SYS_CHROOT = 1 << 18
BLANK_TRIES = 5
BLANK_RETRY_TRIES = 10


def proc_status(pid: int | str) -> dict | None:
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except OSError:
        return None
    d = dict(line.split(":", 1) for line in lines if ":" in line)
    pick = {k: d.get(k, "").strip() for k in ("CapEff", "CapPrm", "CapBnd", "NoNewPrivs", "Seccomp", "Uid")}
    pick["Uid"] = pick["Uid"].split()[0] if pick["Uid"] else None
    return pick


def cmdline(pid: int | str) -> list[str]:
    try:
        return [a.decode(errors="replace") for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a][:16]
    except OSError:
        return []


def renderer_pid(browser_pid: int) -> int | None:
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            raw = (d / "cmdline").read_bytes()
            st = proc_status(d.name)
        except OSError:
            continue
        if st and b"--type=renderer" in raw.replace(b"\0", b" ").split():
            return int(d.name)
    return None


def try_write(path: Path) -> str:
    """점검 파일을 만들고 바로 지운다. ok 또는 errno 이름."""
    try:
        fd, name = tempfile.mkstemp(dir=path, prefix=".selfcheck-")
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
    try:
        os.close(fd)
        owner = os.stat(name).st_uid
    finally:
        os.unlink(name)
    return f"ok:{owner}"


def fs_usage(path: str) -> int | None:
    try:
        s = os.statvfs(path)
    except OSError:
        return None
    return (s.f_blocks - s.f_bfree) * s.f_frsize


def cgroup(name: str) -> int | None:
    try:
        return int(Path("/sys/fs/cgroup", name).read_text().strip())
    except (OSError, ValueError):
        return None


async def chrome_check(out: dict) -> None:
    version = browser.chrome_version()
    out["chrome"] = version
    work = Path(tempfile.mkdtemp(prefix="selfcheck-", dir="/tmp"))
    t = tab.Tab(work / "profile", work / "logs")
    try:
        await t.start(tab.launch_args(True, version), browser.child_env(), sandbox=True)
        pid = t.proc.pid
        state, tries, blank = {"active": None}, 0, False
        for i in range(BLANK_TRIES):
            tries = i + 1
            state = browser.sandbox_state(pid)
            if state.get("active") is not None:
                break
            await asyncio.sleep(1)
        if state.get("active") is None:
            blank = True
            await t.navigate("about:blank")
            for i in range(BLANK_RETRY_TRIES):
                tries += 1
                state = browser.sandbox_state(pid)
                if state.get("active") is not None:
                    break
                await asyncio.sleep(1)
        out["sandbox"] = {"active": state.get("active"), "detail": str(state.get("detail", ""))[:200],
                          "tries": tries, "blank_retry": blank}
        out["proc"]["chrome"] = proc_status(pid)
        rp = renderer_pid(pid)
        out["proc"]["renderer"] = proc_status(rp) if rp else None
        out["usage"] = {"tmp": fs_usage("/tmp"), "shm": fs_usage("/dev/shm"),
                        "memory_current": cgroup("memory.current"), "pids_current": cgroup("pids.current")}
    finally:
        await t.close()
    await asyncio.sleep(1)
    out["chrome_left"] = browser.chrome_running()


def judge(out: dict) -> list[str]:
    bad = []
    if (out.get("sandbox") or {}).get("active") is not True:
        bad.append("sandbox")
    for who in ("self", "chrome", "renderer"):
        st = out["proc"].get(who)
        if not st or st.get("CapEff") != "0000000000000000":
            bad.append(f"capeff:{who}")
    me = out["proc"].get("self") or {}
    try:
        # 0(cap_drop ALL + seccomp 프로필) 또는 SYS_CHROOT 하나(권한을 낱개로 빼는 Podman 배포)
        if int(me.get("CapBnd") or "x", 16) not in (0, CAP_SYS_CHROOT):
            bad.append("capbnd")
    except ValueError:
        bad.append("capbnd")
    if me.get("NoNewPrivs") != "1":
        bad.append("nnp")
    if me.get("Uid") not in ("1000", "10001"):
        bad.append("uid")
    if out["write"].get("root") != "EROFS":
        bad.append("root_writable")
    for k in ("home", "data", "watchq"):
        if not str(out["write"].get(k, "")).startswith("ok"):
            bad.append(f"write:{k}")
    if out.get("chrome_left") is not False:
        bad.append("chrome_left")
    if not out["netenv"]["ok"]:
        bad.append("netenv")
    return bad


def main() -> int:
    prepare_runtime_dirs()
    out: dict = {"check": "ssalmuk_selfcheck", "cmdline": cmdline("self"), "pid1": cmdline(1),
                 "proc": {"self": proc_status("self")}, "write": {}}
    ok, code = netenv.check()
    out["netenv"] = {"ok": ok, "code": code, "policy": netenv.policy_summary()}
    try:
        Path("/opt/ssalmuk/x").write_text("x")
        out["write"]["root"] = "writable"
        Path("/opt/ssalmuk/x").unlink()
    except OSError as e:
        out["write"]["root"] = errno.errorcode.get(e.errno, str(e.errno))
    out["write"]["home"] = try_write(Path("/tmp/home"))
    out["write"]["data"] = try_write(Path(os.environ.get("SSALMUK_DATA", "/data")))
    out["write"]["watchq"] = try_write(Path(os.environ.get("SSALMUK_QUEUE", "/watchq")))
    try:
        asyncio.run(chrome_check(out))
    except Exception as e:  # noqa: BLE001
        out["error"] = type(e).__name__
    bad = judge(out)
    out["pass"] = not bad
    out["fail"] = bad
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
