"""플랫폼 폴더를 실제로 뺀 트리에서 서버가 뜨고 남은 자료를 건드리지 않는다.

모든 플랫폼이 든 트리로 자료(세 플랫폼의 채널, 켠 확장, 켠 플랫폼)를 만든 뒤, 소스 사본에서 플랫폼 폴더를 지우고
그 사본으로 `tests/common/minimal_tree_check.py`를 다른 프로세스에서 돌린다. 치지직(기본 플랫폼)을 뺀 조립은 아직 다루지 않는다.
"""

import os
import shutil
import subprocess
import sys

import pytest

from conftest import ROOT, Harness

YOUTUBE_CHANNEL = "UCabcdefghijklmnopqrstuv"
CIME_CHANNEL = "1007346"
ENABLED = ["downloads", "replay", "clips", "youtube_video", "cime_media"]
COPIED = ("live_recorder", "tests", "reencode_worker", "chat_worker", "ssalmuk_worker")


@pytest.mark.parametrize("gone", [("youtube", "cime"), ("youtube",), ("cime",)], ids=",".join)
def test_tree_without_platform_folders_starts_and_keeps_data(tmp_path, server, tools, gone):
    seed = tmp_path / "seed"
    h = Harness(seed, server, tools)
    h.add_channel()
    h.store.add_channel(YOUTUBE_CHANNEL, "유튜브채널", "y", platform="youtube")
    h.store.add_channel(CIME_CHANNEL, "씨미채널", "c", platform="cime")
    h.store.set_platform_enabled("youtube", True)
    h.store.set_platform_enabled("cime", True)
    h.store.set_extra({"ext:enabled": ENABLED})
    # 빠질 플랫폼의 녹화 기록: 끝난 것 하나, 지난 실행이 닫지 못한 것 하나(받은 것이 있는 .part와 함께)
    for platform, cid, folder in (("youtube", YOUTUBE_CHANNEL, "y"), ("cime", CIME_CHANNEL, "c")):
        out = h.root / folder
        out.mkdir(parents=True, exist_ok=True)
        done = out / f"[2026-12-01 20h00m00s] {platform} 끝난 방송.mp4"
        done.write_bytes(b"x" * 2048)
        h.store.create_session(channel_id=cid, platform=platform, live_id=f"{platform}-done", title="끝난 방송",
                               started_at="2026-12-01T11:00:00+00:00", ended_at="2026-12-01T12:00:00+00:00",
                               end_reason="ended", bytes=2048, output_path=str(done), final_path=str(done),
                               finalize_status="done")
        part = out / f"[2026-12-02 20h00m00s] {platform} 닫히지 않은 방송.mp4.part"
        part.write_bytes(b"y" * 4096)
        h.store.create_session(channel_id=cid, platform=platform, live_id=f"{platform}-open", title="닫히지 않은 방송",
                               started_at="2026-12-02T11:00:00+00:00", part_path=str(part),
                               final_path=str(part)[:-len(".part")])
    h.store.close()

    tree = tmp_path / "tree"
    for name in COPIED:
        shutil.copytree(ROOT / name, tree / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy(ROOT / "pytest.ini", tree / "pytest.ini")
    for platform in gone:
        shutil.rmtree(tree / "live_recorder" / "platforms" / platform)

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("PYTEST_")}
    env.update(LR_MINIMAL_SEED=str(seed), LR_MINIMAL_GONE=",".join(gone))
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/common/minimal_tree_check.py"],
                         cwd=tree, env=env, capture_output=True, text=True, timeout=240)
    assert run.returncode == 0, run.stdout[-6000:] + run.stderr[-2000:]
    assert " passed" in run.stdout and "skipped" not in run.stdout, run.stdout[-2000:]


def test_wheel_built_without_platform_folders_installs_and_starts(tmp_path, tools):
    """플랫폼 폴더를 뺀 소스로 만든 휠을 가상환경에 풀어 명령·점검·서버 기동을 본다(의존 묶음은 이 환경의 것을 빌린다)."""
    import sysconfig
    import time
    import urllib.error
    import urllib.request
    import zipfile

    from test_install import _free_port

    gone = ("youtube", "cime")
    src = tmp_path / "src"
    for name in ("live_recorder", "reencode_worker", "chat_worker"):
        shutil.copytree(ROOT / name, src / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("pyproject.toml", "LICENSE", "THIRD_PARTY_NOTICES"):
        shutil.copy(ROOT / name, src / name)
    (src / "docs").mkdir()
    shutil.copy(ROOT / "docs" / "INSTALL.md", src / "docs" / "INSTALL.md")
    for platform in gone:
        shutil.rmtree(src / "live_recorder" / "platforms" / platform)
    dist = tmp_path / "dist"
    out = subprocess.run([sys.executable, "-c", "import sys, setuptools.build_meta as b; print(b.build_wheel(sys.argv[1]))",
                          str(dist)], cwd=src, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    wheel = dist / out.stdout.strip().splitlines()[-1]
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
    assert not [n for n in names if n.startswith(tuple(f"live_recorder/platforms/{p}/" for p in gone))]
    assert "live_recorder/platforms/chzzk/replay/extension.py" in names and "live_recorder/downloads/extension.py" in names

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    py = venv / "bin" / "python"
    purelib = subprocess.run([str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                             capture_output=True, text=True, check=True).stdout.strip()
    with zipfile.ZipFile(wheel) as z:
        z.extractall(purelib)
    with open(f"{purelib}/_deps.pth", "w", encoding="utf-8") as f:
        f.write(sysconfig.get_path("purelib") + "\n")  # 의존 묶음만 빌린다
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "PYTHON", "XDG_", "PYTEST_"))}
    env.update(HOME=str(home), LIVE_RECORDER_FFMPEG=tools[0], LIVE_RECORDER_FFPROBE=tools[1])

    def run(*args, **kwargs):
        return subprocess.run([str(py), *args], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120, **kwargs)

    listed = run("-c", "import live_recorder; from live_recorder.core import installed, extensions; "
                       "print(live_recorder.__file__); print(installed.platforms()); print(sorted(extensions.missing_names()))")
    assert listed.returncode == 0, listed.stderr
    where, platforms, missing = listed.stdout.strip().splitlines()
    assert where.startswith(str(venv)), where  # 작업 트리가 아니라 설치본을 부른다
    assert platforms == "('chzzk',)" and missing == "['cime_media', 'youtube_video']", listed.stdout
    env["LIVE_RECORDER_ROLE"] = "all"  # 아래에서 띄우는 서버와 같은 역할로 점검한다
    doctor = run("-m", "live_recorder", "doctor", "--port", str(_free_port()))
    assert doctor.returncode == 0 and "꼭 필요한 것이 모두 있습니다" in doctor.stdout, doctor.stdout + doctor.stderr

    for attempt in range(3):  # 고른 포트를 그사이 남이 가져갔으면 새 포트로 다시 띄운다
        port = _free_port()
        proc = subprocess.Popen([str(py), "-m", "live_recorder", "web", "--role", "all", "--quiet"], env=dict(env, LIVE_RECORDER_PORT=str(port)),
                                cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            status = None
            deadline = time.monotonic() + 60
            while proc.poll() is None and time.monotonic() < deadline and status is None:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=2) as r:
                        status = r.status
                except urllib.error.HTTPError as e:
                    status = e.code
                except OSError:
                    time.sleep(0.2)
            if status is not None:
                break
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
    assert status == 200, (status, proc.stderr.read()[-1500:] if proc.stderr else "")


def _copy_tree_without(tmp_path, gone):
    tree = tmp_path / ("tree_" + "_".join(gone))
    for name in COPIED:
        shutil.copytree(ROOT / name, tree / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy(ROOT / "pytest.ini", tree / "pytest.ini")
    for platform in gone:
        shutil.rmtree(tree / "live_recorder" / "platforms" / platform)
    return tree


def _run_role_check(tree, gone, role_platform=""):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("PYTEST_")}
    env.update(LR_MINIMAL_ROLE_GONE=",".join(gone), LR_MINIMAL_ROLE_PLATFORM=role_platform)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/common/minimal_tree_platform_check.py"],
        cwd=tree, env=env, capture_output=True, text=True, timeout=240,
    )
    assert run.returncode == 0, run.stdout[-6000:] + run.stderr[-2000:]
    assert " passed" in run.stdout, run.stdout[-2000:]


def test_tree_without_chzzk_runs_platform_role_and_refuses_all(tmp_path):
    """치지직 폴더를 뺀 사본에서 all은 거부하고 youtube·cime 플랫폼 역할은 치지직 없이 돈다."""
    tree = _copy_tree_without(tmp_path, ("chzzk",))
    _run_role_check(tree, ("chzzk",), "")
    _run_role_check(tree, ("chzzk",), "youtube")
    _run_role_check(tree, ("chzzk",), "cime")


def test_tree_with_only_chzzk_runs_platform_role(tmp_path):
    """치지직만 남긴 사본에서도 플랫폼 역할로 뜬다."""
    tree = _copy_tree_without(tmp_path, ("youtube", "cime"))
    _run_role_check(tree, ("youtube", "cime"), "chzzk")
