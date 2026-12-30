"""실제 신호를 받는 작은 자식으로 순서, 그룹 종료와 파이프 상속을 본다."""

import os
from pathlib import Path
import signal
import socket


from live_recorder.core.locks import InstanceLock
from test_supervisor import gone, launch, pid, root, up, wait  # noqa: F401


CHILD = """
import os, signal, subprocess, sys, time
from pathlib import Path
from live_recorder import supervisor as s
root = Path(os.environ['LIVE_RECORDER_DATA_DIR'])
name = os.environ['NAME']
class Server:
    started = True
    should_exit = False

def note(event):
    with (root / "events").open("a") as out:
        print(name, event, os.getpid(), file=out, flush=True)

def stop(*_):
    note("term")
    if name != "stuck":
        Server.should_exit = True

signal.signal(signal.SIGTERM, stop)
s.watch_parent(Server)
# exec 뒤에도 의도적으로 나머지 기술자를 닫지 않는다.
if name == "stuck":
    code = ("import os, sys, time; from pathlib import Path; p = Path(sys.argv[1]); "
            "p.write_text(str(os.getpid())); p.rename(p.with_name('grandchild')); time.sleep(60)")
    subprocess.Popen([sys.executable, "-c", code, str(root / "starting")], close_fds=False)
if name == "broken":
    note("start")
    sys.exit(2)
note("start")
while not Server.should_exit:
    time.sleep(0.01)
time.sleep(0.15)
note("done")
"""


def fake(root, names):
    folder = root / "data"
    folder.mkdir()
    (folder / "events").touch()
    driver = f"""
import sys, os
from pathlib import Path
from live_recorder import supervisor as s
s.PLATFORM_GRACE = s.HUB_GRACE = 1
folder = Path(os.environ["LIVE_RECORDER_DATA_DIR"])
s._loop(folder, {{k: dict(os.environ, NAME=k) for k in {names!r}}}, [sys.executable, "-c", {CHILD!r}])
"""
    return launch(root, 0, driver=driver)


def events(root):
    return [tuple(line.split()) for line in (root / "data/events").read_text().splitlines()]


def test_shutdown_order_second_signal_and_force_kill_group(root):
    names = ("hub", "slow", "stuck")
    with fake(root, names) as parent:
        wait(lambda: len(events(root)) == len(names))
        pids = {name: int(n) for name, _, n in events(root)}
        wait(lambda: (root / "data/grandchild").exists())
        grandson = int((root / "data/grandchild").read_text())
        assert os.getpgid(grandson) == pids["stuck"]
        assert all(os.getsid(n) == n for n in pids.values())
        # 손자에는 자식의 읽는 끝도, 감독자의 쓰는 끝도 없다.
        def pipes(n):
            targets = (p.readlink() for p in Path(f"/proc/{n}/fd").iterdir() if int(p.name) > 2)
            return {target for target in targets if str(target).startswith("pipe:")}
        writers = pipes(parent.pid)
        assert len(writers) == 3
        assert not writers & pipes(grandson)
        assert all(len(pipes(n) & writers) == 1 for n in pids.values())
        parent.send_signal(signal.SIGINT)
        wait(lambda: any(e == "term" for _, e, _ in events(root)))
        parent.terminate()
        assert parent.wait(timeout=6) == 0
        wait(lambda: gone(grandson))
        assert all(gone(n) for n in pids.values())
        order = [(name, event) for name, event, _ in events(root)]
        assert order.index(("slow", "done")) < order.index(("hub", "term"))
        assert order.count(("stuck", "term")) == 1 and ("stuck", "done") not in order
        assert order[-1] == ("hub", "done")


def test_backoff_does_not_delay_stop_or_kill_siblings(root):
    with fake(root, ("hub", "slow", "broken")) as parent:
        wait(lambda: sum(name == "broken" for name, _, _ in events(root)) >= 3)
        parent.terminate()
        assert parent.wait(timeout=2) == 0
    for name in ("hub", "slow"):
        assert [event for who, event, _ in events(root) if who == name] == ["start", "term", "done"]


def test_new_supervisor_retries_locked_children_and_busy_hub_port(root):
    data = root / "data"
    folder = data / "chzzk"
    folder.mkdir(mode=0o700, parents=True)
    old = InstanceLock(folder / "instance.lock")
    hub = InstanceLock(data / "hub/instance.lock")
    old.acquire()
    hub.acquire()
    with socket.socket() as busy, socket.socket(socket.AF_UNIX) as stale:
        busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        number = busy.getsockname()[1]
        path = folder / "link.sock"
        stale.bind(str(path))
        stale.listen()
        inode = path.stat().st_ino
        with launch(root, number) as parent:
            try:
                wait(lambda: (data / "logs/chzzk/chzzk.log").exists() and (data / "logs/hub/hub.log").exists())
                assert parent.poll() is None and pid(root, "") == parent.pid
                assert path.stat().st_ino == inode and pid(root, "chzzk") == os.getpid()
                hub.release()
                busy.close()
                wait(lambda: up(number))
                assert path.stat().st_ino == inode
                old.release()
                wait(lambda: pid(root, "chzzk") != os.getpid() and path.is_socket() and path.stat().st_ino != inode)
            finally:
                old.release()
                hub.release()
