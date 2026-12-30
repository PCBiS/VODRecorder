"""도커 없는 설치.

설치본 시험: 작업 트리에서 휠을 만들고(setuptools, 네트워크 없이) 새 가상환경에 풀어 설치한 뒤 하위 프로세스로 본다.
가상환경은 `--without-pip`로 만들고, 의존 묶음만 이 시험을 돌리는 환경의 site-packages를 .pth로 빌려 쓴다
(네트워크에서 받지 않으려는 것. 이 프로그램 자체는 반드시 설치본에서 불러오는지 확인한다).
"""

import configparser
import errno
import io
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path

import httpx
import pytest

from live_recorder import PROGRAM_NAME, __version__, doctor, entry, supervisor
from live_recorder.core import locations
from live_recorder.core.config import AppConfig

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "live_recorder"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_taken(port: int) -> bool:
    """빈 포트를 고른 뒤 프로세스가 bind하기 전에 다른 쪽(병렬 시험의 다른 작업자·나가는 연결)이 가져갔는지."""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError as e:
            return e.errno == errno.EADDRINUSE
        return False


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    base = tmp_path_factory.mktemp("install")
    src = base / "src"
    shutil.copytree(PKG, src / "live_recorder", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # 후처리 확장이 쓰는 작업 폴더 규약·검사 모듈도 설치 꾸러미에 들어간다
    shutil.copytree(ROOT / "reencode_worker", src / "reencode_worker", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy(ROOT / "pyproject.toml", src / "pyproject.toml")
    shutil.copy(ROOT / "LICENSE", src / "LICENSE")
    shutil.copy(ROOT / "THIRD_PARTY_NOTICES", src / "THIRD_PARTY_NOTICES")
    shutil.copytree(ROOT / "chat_worker", src / "chat_worker", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (src / "docs").mkdir()
    shutil.copy(ROOT / "docs" / "INSTALL.md", src / "docs" / "INSTALL.md")
    dist = base / "dist"
    out = subprocess.run([sys.executable, "-c", "import sys, setuptools.build_meta as b; print(b.build_wheel(sys.argv[1]))",
                          str(dist)], cwd=src, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    wheel = dist / out.stdout.strip().splitlines()[-1]
    venv = base / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    py = venv / "bin" / "python"
    purelib = Path(subprocess.run([str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                  capture_output=True, text=True, check=True).stdout.strip())
    with zipfile.ZipFile(wheel) as z:
        z.extractall(purelib)
        entry_points = z.read(next(n for n in z.namelist() if n.endswith("entry_points.txt"))).decode()
    (purelib / "_deps.pth").write_text(sysconfig.get_path("purelib") + "\n")  # 의존 묶음만 빌린다
    cp = configparser.ConfigParser()
    cp.read_string(entry_points)
    target = cp["console_scripts"]["vod-recorder"]
    module, func = target.split(":")
    script = venv / "bin" / "vod-recorder"
    script.write_text(f"#!{py}\nimport sys\nfrom {module} import {func}\nsys.exit({func}())\n")
    script.chmod(0o755)
    # deno는 그 가상환경의 실행 파일 폴더에서 찾는다(설치하면 같은 자리에 깔린다)
    deno = Path(sysconfig.get_path("scripts")) / "deno"
    if deno.exists():
        (venv / "bin" / "deno").symlink_to(deno)
    home = base / "home"
    home.mkdir()
    return {"venv": venv, "wheel": wheel, "script": script, "py": py, "home": home, "base": base}


def run_env(installed, tools, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LIVE_RECORDER_", "PYTHON", "XDG_"))}
    env.update(HOME=str(installed["home"]), LIVE_RECORDER_FFMPEG=tools[0], LIVE_RECORDER_FFPROBE=tools[1])
    env.update(extra)
    return env


# ---- 휠 내용과 설치본 ----
def test_wheel_holds_every_non_python_file(installed):
    with zipfile.ZipFile(installed["wheel"]) as z:
        names = set(z.namelist())
        meta = z.read(next(n for n in names if n.endswith("METADATA"))).decode()
    want = {str(p.relative_to(ROOT)) for p in PKG.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"}
    assert want - names == set()
    assert "chat_worker/protocol.py" in names and "chat_worker/migrate.py" in names
    assert any(n.endswith(".dist-info/licenses/THIRD_PARTY_NOTICES") for n in names)
    assert "Name: vod-recorder" in meta and f"Version: {__version__}" in meta and "Requires-Python: >=3.13" in meta
    # 라이선스: 메타데이터의 표현과 LICENSE 전문(dist-info/licenses/)
    assert "License-Expression: Unlicense" in meta and "License-File: LICENSE" in meta
    with zipfile.ZipFile(installed["wheel"]) as z:
        found = [n for n in z.namelist() if n.endswith(".dist-info/licenses/LICENSE")]
        assert found and z.read(found[0]) == (ROOT / "LICENSE").read_bytes()


def test_installed_command_version_and_doctor(installed, tools):
    env = run_env(installed, tools)
    r = subprocess.run([str(installed["script"]), "--version"], capture_output=True, text=True, env=env,
                       cwd=installed["base"], timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == f"{PROGRAM_NAME} {__version__}", r.stderr
    where = subprocess.run([str(installed["py"]), "-c", "import live_recorder; print(live_recorder.__file__)"],
                           capture_output=True, text=True, env=env, cwd=installed["base"]).stdout
    assert where.startswith(str(installed["venv"])), where  # 작업 트리가 아니라 설치본을 부른다
    r = subprocess.run([str(installed["script"]), "doctor", "--port", str(_free_port())], capture_output=True, text=True,
                       env=env, cwd=installed["base"], timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[정상] ffmpeg 구성요소" in r.stdout and "꼭 필요한 것이 모두 있습니다" in r.stdout
    assert str(installed["home"] / ".local" / "share" / "vod-recorder") in r.stdout  # 리눅스 관례 위치
    # python -m live_recorder 도 같은 일을 한다
    r2 = subprocess.run([str(installed["py"]), "-m", "live_recorder", "--version"], capture_output=True, text=True, env=env,
                        cwd=installed["base"], timeout=60)
    assert r2.returncode == 0 and r2.stdout.strip() == f"{PROGRAM_NAME} {__version__}"


def test_installed_server_starts_and_serves_the_screen(installed, tools):
    # 설치본은 따로 뜬 프로세스라 잡은 소켓을 넘길 수 없다. 고른 포트를 그사이 남이 가져가 bind에 실패했으면
    # (그 포트가 지금 쓰이고 있으면) 새 포트로 다시 띄운다. 그 밖의 이유로 끝났으면 그대로 실패다
    for attempt in range(3):
        port = _free_port()
        env = run_env(installed, tools, LIVE_RECORDER_PORT=str(port))
        proc = subprocess.Popen([str(installed["script"]), "web", "--role", "all", "--quiet"], env=env, cwd=installed["base"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        served = False
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                if httpx.get(base + "/status", timeout=2).status_code == 200:
                    served = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        if proc.poll() is None or attempt == 2 or not _port_taken(port):
            break
    try:
        assert proc.poll() is None, proc.stderr.read().decode()[-2000:]
        assert served, "서버가 뜨지 않았다"
        assert httpx.get(base + "/setup", timeout=5).status_code == 200  # 계정이 없으면 첫 설정 화면
        for asset in ("/static/app.js", "/static/style.css", "/static/views/settings.js"):
            assert httpx.get(base + asset, timeout=5).status_code == 200, asset
        assert "VOD Recorder" in httpx.get(base + "/setup", timeout=5).text
        data = installed["home"] / ".local" / "share" / "vod-recorder"
        assert (data / "recorder.sqlite3").exists() and (installed["home"] / ".local" / "state" / "vod-recorder" / "logs").is_dir()
        assert (installed["home"] / "Videos" / "vod-recorder").is_dir()
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        err = proc.stderr.read().decode()
    assert "첫 설정 코드" in err  # 첫 설정 코드는 표준 오류(저널·서비스 로그)에 찍힌다


def test_installed_launcher_runs_hub_and_platforms(installed, tools, tmp_path):
    """역할을 밝히지 않은 web은 실행기다. 관례 위치로 띄워 허브와 세 플랫폼이 붙고, 명령줄이 통하고, 종료 신호에 모두 끝난다."""
    platforms = ("chzzk", "youtube", "cime")
    log = tmp_path / "server.log"
    with tempfile.TemporaryDirectory(prefix="a b") as folder:  # 소켓 경로가 103바이트 안이 되는 짧은 HOME. 공백 든 경로도 함께 본다
        home = Path(folder)
        data = home / ".local" / "share" / "vod-recorder"
        for attempt in range(3):
            port = _free_port()
            env = run_env(installed, tools, HOME=folder, LIVE_RECORDER_PORT=str(port))

            def cli(*args, expect=0, **kwargs):
                r = subprocess.run([str(installed["script"]), *args], capture_output=True, text=True, env=env,
                                   cwd=installed["base"], timeout=120, **kwargs)
                assert r.returncode == expect, f"{args}: {r.stdout}{r.stderr}"
                return r.stdout + r.stderr

            assert "[정상] 설치된 플랫폼: chzzk, youtube, cime" in cli("doctor")
            assert attempt or not list(home.iterdir())  # 점검은 아무것도 만들지 않는다
            with log.open("w") as out:
                proc = subprocess.Popen([str(installed["script"]), "web", "--quiet"], env=env, cwd=installed["base"],
                                        stdout=out, stderr=out, start_new_session=True)
            base = f"http://127.0.0.1:{port}"

            def connected():
                try:
                    return httpx.get(base + "/status", timeout=2).json()["platforms"] == dict.fromkeys(platforms, "ok")
                except (httpx.HTTPError, KeyError, ValueError):
                    return False

            def wait(check):
                deadline = time.monotonic() + 90
                while proc.poll() is None and time.monotonic() < deadline:
                    if check():
                        return True
                    time.sleep(0.3)
                return False

            served = wait(connected)
            if proc.poll() is None or attempt == 2 or not _port_taken(port):
                break
        pids = {}
        try:
            assert served, log.read_text()[-3000:]

            def pid(name):
                return int((data / name / "instance.lock").read_text() or 0)

            pids = {name: pid(name) for name in ("hub", *platforms)}
            assert "실행 중인 서버가 쓰고 있습니다" in cli("doctor")
            assert "첫 설정 코드: " in cli("account", "setup-code")
            password = "correct horse battery staple"
            cli("account", "create", "admin", input=password + "\n")
            assert "관리자 계정: admin" in cli("account", "status")
            with httpx.Client(base_url=base, headers={"Origin": base}, timeout=10) as client:
                assert client.post("/api/login", json={"username": "admin", "password": password}).status_code == 200
                rows = client.get("/api/platforms").json()["platforms"]
                csrf = {"X-CSRF-Token": client.get("/api/session").json()["csrf"]}
                key = client.post("/api/keys", json={"name": "install", "scope": "archive"}, headers=csrf).json()["value"]
                # 아카이브 후보 조회는 허브가 플랫폼 소켓으로 직접 묻는다
                asked = client.get("/api/archive/candidates", headers={"Authorization": f"Bearer {key}"}).json()
            assert {(r["id"], r["state"], r["selected"]) for r in rows} == {(n, "ok", False) for n in platforms}
            assert asked["errors"] == {} and asked["platforms"] == dict.fromkeys(platforms, "no") and not asked["items"], asked
            assert not list((home / "Videos").rglob("*/chzzk"))  # 아직 녹화한 적이 없어 폴더가 없다
            assert "--hub나 --platform <이름>" in cli("settings", "show", expect=1)
            cli("settings", "show", "--hub")
            assert "서버: 실행 중" in cli("status", "--platform", "chzzk")
            cli("channel", "list", "--platform", "chzzk")
            cli("sessions", "--platform", "chzzk")
            assert "진단팩: " in cli("diagnostics", "--hub")
            cli("restart", "--platform", "chzzk")
            assert wait(lambda: pid("chzzk") not in (0, pids["chzzk"]) and connected()), log.read_text()[-3000:]
            pids["chzzk (다시 시작)"] = pid("chzzk")
            cli("restart", "--platform", "chzzk", "--force")
            assert wait(lambda: pid("chzzk") not in (0, pids["chzzk (다시 시작)"]) and connected()), log.read_text()[-3000:]
            pids["chzzk (강제)"] = pid("chzzk")
            proc.send_signal(signal.SIGTERM)  # 서비스의 ExecStop처럼 주 프로세스에만 보낸다
            assert proc.wait(timeout=100) == 0, log.read_text()[-3000:]
            for name, number in pids.items():
                with pytest.raises(ProcessLookupError):
                    os.kill(number, 0)
                    pytest.fail(f"{name} 프로세스가 남았다")
        finally:
            for number in (proc.pid, *pids.values()):
                try:
                    os.killpg(number, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait()
    assert "첫 설정 코드" in log.read_text()


def test_installed_server_refuses_without_ffmpeg(installed, tools, tmp_path):
    env = run_env(installed, tools, LIVE_RECORDER_FFMPEG=str(tmp_path / "no-ffmpeg"))
    r = subprocess.run([str(installed["script"]), "--data-dir", str(tmp_path / "d"), "--record-root", str(tmp_path / "r"),
                        "web", "--role", "all", "--port", str(_free_port())], capture_output=True, text=True, env=env,
                       cwd=installed["base"], timeout=60)
    assert r.returncode == 2 and "기동 실패" in r.stderr and "ffmpeg: 찾지 못했습니다" in r.stderr and "고치" not in r.stdout
    assert "brew install ffmpeg" in r.stderr or "apt install ffmpeg" in r.stderr


# ---- 기본 위치 ----
def test_default_locations_per_system(tmp_path):
    home = tmp_path / "h"
    lin = locations.defaults("linux", {}, home)
    assert (lin.data, lin.logs, lin.recordings) == (home / ".local/share/vod-recorder", home / ".local/state/vod-recorder/logs",
                                                    home / "Videos/vod-recorder")
    xdg = locations.defaults("linux", {"XDG_DATA_HOME": "/x/data", "XDG_STATE_HOME": "/x/state"}, home)
    assert (xdg.data, xdg.logs) == (Path("/x/data/vod-recorder"), Path("/x/state/vod-recorder/logs"))
    assert locations.defaults("linux", {"XDG_DATA_HOME": "relative"}, home).data == home / ".local/share/vod-recorder"
    mac = locations.defaults("darwin", {}, home)
    assert (mac.data, mac.logs, mac.recordings) == (home / "Library/Application Support/VOD Recorder",
                                                    home / "Library/Logs/VOD Recorder", home / "Movies/VOD Recorder")
    assert locations.system_name("win32") == "windows" and locations.system_name("linux") == "linux"


def test_command_line_and_environment_win_over_defaults(tmp_path, monkeypatch):
    for k in ("LIVE_RECORDER_DATA_DIR", "LIVE_RECORDER_RECORD_ROOT", "LIVE_RECORDER_LOG_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    cfg = AppConfig.from_env()
    if locations.system_name() == "linux":
        assert cfg.data_dir == tmp_path / ".local/share/vod-recorder" and cfg.log_dir == tmp_path / ".local/state/vod-recorder/logs"
    monkeypatch.setenv("LIVE_RECORDER_DATA_DIR", str(tmp_path / "env-data"))
    cfg = AppConfig.from_env()
    assert cfg.data_dir == tmp_path / "env-data" and cfg.log_dir == tmp_path / "env-data" / "logs"  # 예전과 같은 뜻
    cfg = AppConfig.from_env(str(tmp_path / "cli-data"), str(tmp_path / "cli-rec"), str(tmp_path / "cli-logs"))
    assert (cfg.data_dir, cfg.record_root, cfg.log_dir) == (tmp_path / "cli-data", tmp_path / "cli-rec", tmp_path / "cli-logs")


def _dockerfile_env() -> dict[str, str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    block = re.search(r"^ENV (.+?)(?=^\S)", text, re.S | re.M).group(1)
    return dict(re.findall(r"(LIVE_RECORDER_\w+)=(\S+)", block))


def test_container_paths_stay_the_same():
    """컨테이너 이미지: Dockerfile이 지금 경로를 환경변수로 준다."""
    env = _dockerfile_env()
    assert env["LIVE_RECORDER_DATA_DIR"] == "/data" and env["LIVE_RECORDER_RECORD_ROOT"] == "/recordings"
    assert env["LIVE_RECORDER_LOG_DIR"] == "/logs"


def test_doctor_explains_missing_tools(tmp_path):
    checks = doctor.check_ffmpeg(str(tmp_path / "none"), "ffprobe-not-here-xyz")
    assert [c.ok for c in checks] == [False, False]
    assert all("고치는 방법" in c.line() for c in checks)
    cfg = AppConfig(data_dir=tmp_path / "d", record_root=tmp_path / "r", ffmpeg=str(tmp_path / "none"), ffprobe="ffprobe-not-here-xyz")
    problems = doctor.startup_problems(cfg)
    assert len(problems) == 2 and all(p.endswith(("니다.", "십시오.")) for p in problems)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        cfg2 = AppConfig(data_dir=locked / "d", record_root=tmp_path / "r", ffmpeg=sys.executable, ffprobe=sys.executable)
        if os.geteuid() != 0:
            assert any("자료 폴더" in p and "쓸 수 없습니다" in p for p in doctor.startup_problems(cfg2))
    finally:
        locked.chmod(0o700)


def test_windows_is_refused_with_wsl_notice(capsys):
    assert entry.main(["--version"], platform="win32") == entry.WINDOWS_EXIT
    err = capsys.readouterr().err
    assert "윈도우는 지원하지 않습니다" in err and "WSL" in err
    # 입구 모듈은 유닉스 전용 모듈을 불러오기 전에 끝낸다
    src = (PKG / "entry.py").read_text(encoding="utf-8")
    assert src.index("system_name(platform)") < src.index("from .cli import")


def test_youtube_tools_missing_do_not_block_startup(monkeypatch):
    import sysconfig as sc

    real = sc.get_path
    monkeypatch.setattr(sc, "get_path", lambda name, *a, **k: "/nonexistent" if name == "scripts" else real(name, *a, **k))
    checks = doctor.check_platform_tools()
    assert any(c.name == "deno(유튜브용)" for c in checks)
    assert any(not c.ok and not c.required for c in checks)  # 선택 항목이라 서버 시작을 막지 않는다


# ---- pyproject와 requirements의 일치 ----
def _req_lines(name: str) -> list[str]:
    return [r for line in (ROOT / name).read_text(encoding="utf-8").splitlines() if (r := line.split("#")[0].strip())]


def _parse_lock(name: str) -> tuple[str, dict[str, tuple[str, list[str]]]]:
    text = (ROOT / name).read_text(encoding="utf-8")
    entries = re.findall(r"^([A-Za-z0-9_.-]+)==(\S+) \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", text, re.M)
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("#", "--hash="))]
    assert len(lines) == len(entries) > 0, name  # 판과 해시가 없는 줄은 없다
    assert ";" not in text, name  # 운영체제·판 조건이 붙은 줄이 없다(모든 아키텍처에 같은 묶음)
    pins = {}
    for pkg, version, raw_hashes in entries:
        hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", raw_hashes)
        pins[pkg.lower().replace("_", "-")] = (version, hashes)
    return text, pins


def test_pyproject_pins_match_requirements():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    reqs = _req_lines("requirements.txt")
    yt_reqs = _req_lines("requirements-youtube.txt")
    assert sorted(project["dependencies"]) == sorted(reqs)
    assert sorted(project["optional-dependencies"]["youtube"]) == sorted(yt_reqs)
    assert all("==" in d for d in project["dependencies"] + project["optional-dependencies"]["youtube"])
    assert project["name"] == "vod-recorder" and project["version"] == __version__
    assert project["scripts"]["vod-recorder"] == "live_recorder.entry:main"
    assert project["requires-python"] == ">=%d.%d" % doctor.MIN_PYTHON
    dev = _req_lines("requirements-dev.txt")
    assert "-r requirements.txt" in dev and "-r requirements-youtube.txt" in dev


def test_lock_matches_requirements_and_has_hashes():
    """잠금 파일 둘(requirements.lock, requirements-youtube.lock): 각 최상위 판을 같은 판으로 담고, 모든 묶음에 해시가 있다.
    Dockerfile은 기본 잠금을 해시 검증(--require-hashes)과 --no-deps로 깔고 pip check로 빠진 의존을 본다."""
    core_text, core_pins = _parse_lock("requirements.lock")
    yt_text, yt_pins = _parse_lock("requirements-youtube.lock")
    top = dict(re.findall(r"^([a-z0-9-]+)==(\S+)$", (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.M))
    yt_top = dict(re.findall(r"^([a-z0-9-]+)==(\S+)$", (ROOT / "requirements-youtube.txt").read_text(encoding="utf-8"), re.M))
    assert top and all(core_pins.get(name, (None,))[0] == version for name, version in top.items())
    assert yt_top and all(yt_pins.get(name, (None,))[0] == version for name, version in yt_top.items())
    assert not (set(yt_top) & set(core_pins))  # 유튜브 3개는 코어 잠금에 남지 않는다
    assert not (set(core_pins) & set(yt_pins))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes -r /tmp/requirements.lock" in dockerfile and "--no-deps" in dockerfile
    assert "pip check" in dockerfile
    for arg in re.findall(r"^ARG (?:YTDLP|YTDLP_EJS|DENO)_SHA256\w*=([0-9a-f]{64})$", dockerfile, re.M):
        assert arg in yt_text and arg not in core_text  # Dockerfile에 적은 유튜브 도구 해시가 유튜브 잠금 파일에만 있다


def test_youtube_hashes_belong_to_their_package_and_build_script_checks_the_same_version():
    """Dockerfile의 유튜브 도구 해시는 다른 묶음이 아니라 그 묶음의 잠금 줄에 있고, 빌드 스크립트의 자체 점검도 같은 판을 본다.
    판끼리의 비교는 위 시험과 tests/youtube/test_youtube_enable.py가 한다."""
    _, pins = _parse_lock("requirements-youtube.lock")
    dockerfile = _dockerfile()
    for package, args in {"yt-dlp": ("YTDLP_SHA256",), "yt-dlp-ejs": ("YTDLP_EJS_SHA256",),
                          "deno": ("DENO_SHA256_X86_64", "DENO_SHA256_AARCH64")}.items():
        for arg in args:
            (value,) = re.findall(rf"^ARG {arg}=([0-9a-f]{{64}})$", dockerfile, re.M)
            assert value in pins[package][1], arg
    script = ROOT / "scripts" / "build-images.sh"
    if script.is_file():  # 내보낸 트리에는 이 스크립트가 없다
        checked = re.findall(r"--self-check - (\S+) --deno", script.read_text(encoding="utf-8"))
        assert checked == [pins["yt-dlp"][0]]


# ---- 운영체제에 기대는 곳 ----
def test_os_dependent_calls_have_a_macos_path():
    from live_recorder import files, lowprio
    from live_recorder.core import procutil

    assert "renameatx_np" in (PKG / "files.py").read_text(encoding="utf-8") and files.RENAME_EXCL_DARWIN == 4
    if not sys.platform.startswith("linux"):
        with pytest.raises(OSError):
            lowprio.set_io_idle()
    src = (PKG / "lowprio.py").read_text(encoding="utf-8")
    assert 'sys.platform.startswith("linux")' in src  # macOS에서는 같은 번호의 다른 시스템 호출을 부르지 않는다
    assert procutil.die_with_parent.__doc__ and "watch" in (PKG / "core" / "procutil.py").read_text(encoding="utf-8")
    for path in ((PKG / "recording" / "receiver.py"), (PKG / "downloads" / "worker.py")):
        assert "die_with_parent" in path.read_text(encoding="utf-8")


def test_parent_watch_ends_orphans(tmp_path):
    """macOS 대용: 부모가 죽으면 부모 번호가 바뀌고 자식은 SIGTERM으로 끝난다."""
    code = ("import sys, time; sys.path.insert(0, %r)\n"
            "from live_recorder.core import procutil\n"
            "import threading, os\n"
            "parent = os.getppid()\n"
            "threading.Thread(target=procutil._watch, args=(parent, 0.2), daemon=True).start()\n"
            "print('ready', flush=True); time.sleep(30)\n") % str(ROOT)
    wrapper = ("import subprocess, sys, time\n"
               "p = subprocess.Popen([sys.executable, '-c', %r], stdout=subprocess.PIPE)\n"
               "print(p.pid, flush=True); p.stdout.readline(); sys.exit(0)\n") % code
    out = subprocess.run([sys.executable, "-c", wrapper], capture_output=True, text=True, timeout=30)
    child = int(out.stdout.split()[0])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.2)
    os.kill(child, signal.SIGKILL)
    raise AssertionError("고아가 된 자식이 끝나지 않았다")


# ---- 예시와 문서 ----
def test_service_examples_and_install_doc():
    unit = (ROOT / "packaging" / "systemd" / "vod-recorder.service").read_text(encoding="utf-8")
    for option in ("NoNewPrivileges=true", "ProtectSystem=strict", "PrivateTmp=true", "ReadWritePaths="):
        assert option in unit
    plist = next((ROOT / "packaging" / "launchd").glob("*.plist")).read_text(encoding="utf-8")
    assert "<key>ProgramArguments</key>" in plist and "vod-recorder" in plist
    # 멈출 때: 주 프로세스에만 TERM을 보내고 기다린다. 바깥 유예는 실행기가 자식에게 주는 시간의 합보다 길다
    (stop,) = re.findall(r"^ExecStop=(.+)$", unit, re.M)
    assert 'kill -TERM "$$MAINPID"' in stop and 'kill -0 "$$MAINPID"' in stop and 'test -z "$$MAINPID" ||' in stop
    assert "KillMode" not in unit
    (grace,) = re.findall(r"^TimeoutStopSec=(\d+)$", unit, re.M)
    for outer in (int(grace), plistlib.loads(plist.encode())["ExitTimeOut"]):
        assert outer == 120 > supervisor.PLATFORM_GRACE + supervisor.HUB_GRACE
    doc = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    for word in ("pipx install", "ffmpeg", "vod-recorder doctor", "systemctl --user", "launchctl", "linux/arm64",
                 "WSL", "첫 설정 코드", "journalctl", "pipx upgrade", "pipx uninstall", "3.13"):
        assert word in doc, word
    assert not re.search(r"\b(?:PKG|API|SEC|REC|VOD|MOD|CM|YT|RL|ADM|UI)-\d+|\bb\d{1,2}\b", doc)
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "DENO_SHA256_X86_64" in docker and "DENO_SHA256_AARCH64" in docker and "--platform" not in docker.split("FROM", 1)[1].split("\n")[0]


# ---- 라이선스 고지와 이미지 라벨 ----
def _dockerfile() -> str:
    return (ROOT / "Dockerfile").read_text(encoding="utf-8")


def _final_stage(text: str) -> str:
    return text[text.rindex("\nFROM "):]


def test_image_carries_license_texts_and_labels():
    text = _dockerfile()
    final = _final_stage(text)
    assert re.search(r"^COPY --from=ffmpeg /src/COPYING\.LGPLv2\.1 /src/LICENSE\.md /usr/share/licenses/ffmpeg/$", final, re.M)
    assert re.search(r"^COPY LICENSE docs/THIRD-PARTY\.md /usr/share/licenses/vodrecorder/$", final, re.M)
    assert "chmod -R a=rX /usr/share/licenses/ffmpeg /usr/share/licenses/vodrecorder" in final  # 읽기 전용, 누구나 읽음
    # FFmpeg 단계는 받은 소스를 /src에 푼다(두 파일이 거기 있다)
    ffmpeg_stage = text[text.index("AS ffmpeg"):text.index("AS deps")]
    assert "WORKDIR /src" in ffmpeg_stage and "tar xJf ffmpeg.tar.xz --strip-components=1" in ffmpeg_stage
    # OCI 라벨: 라이선스는 고정, 저장소 주소는 빌드 인자(없으면 빈 라벨)
    assert 'ARG SOURCE_URL=""' in final
    assert 'org.opencontainers.image.licenses="Unlicense AND LGPL-2.1-or-later"' in final
    assert 'org.opencontainers.image.source="${SOURCE_URL}"' in final and 'org.opencontainers.image.url="${SOURCE_URL}"' in final
    assert 'org.opencontainers.image.documentation="${SOURCE_URL:+${SOURCE_URL}/blob/main/docs/THIRD-PARTY.md}"' in final
    assert 'org.opencontainers.image.title="VOD Recorder"' in final and "org.opencontainers.image.description=" in final
    # FFmpeg는 LGPL로만 빌드한다
    for flag in ("--enable-gpl", "--enable-version3", "--enable-nonfree"):
        assert flag not in text, flag


def test_dockerignore_lets_only_the_license_files_through():
    import fnmatch

    rules = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]

    def ignored(path: str) -> bool:
        result = False
        for rule in rules:
            neg = rule.startswith("!")
            pat = rule[1:] if neg else rule
            parts = path.split("/")
            hit = fnmatch.fnmatch(path, pat) or any(fnmatch.fnmatch("/".join(parts[:i]), pat) for i in range(1, len(parts)))
            if hit:
                result = not neg
        return result

    assert not ignored("LICENSE") and not ignored("docs/THIRD-PARTY.md")
    for other in ("docs/INSTALL.md", "docs/API.md", "docs/LOG-EXPORT.md", "README.md", "tests/conftest.py"):
        assert ignored(other), other
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith("This is free and unencumbered software released into the public domain.")


def test_third_party_notice_matches_the_dockerfile():
    text = _dockerfile()
    notice = (ROOT / "docs" / "THIRD-PARTY.md").read_text(encoding="utf-8")
    version = re.search(r"^ARG FFMPEG_VERSION=(\S+)$", text, re.M).group(1)
    sha = re.search(r"^ARG FFMPEG_SHA256=([0-9a-f]{64})$", text, re.M).group(1)
    configure = re.search(r"^RUN \./configure (.*?)\n \&\& make", text, re.S | re.M)  # 이어지는 줄 모두
    flags = [f for f in configure.group(1).replace("\\\n", " ").split() if f.startswith("--") and not f.startswith("--prefix")]
    assert re.search(r"^\| 판 \| " + re.escape(version) + r" \|$", notice, re.M)
    assert f"ffmpeg-{version}.tar.xz" in notice
    assert re.search(r"^\| 소스 SHA-256 \| `" + sha + r"` \|$", notice, re.M)
    listed = re.search(r"^\| 빌드 옵션 \| (.+) \|$", notice, re.M).group(1)
    assert re.findall(r"`([^`]+)`", listed)[0].split() == flags
    assert "python:3.15.3-slim-trixie" in notice and "python:3.15.3-slim-trixie" in text
    for path in ("/usr/share/licenses/ffmpeg/", "/usr/share/licenses/vodrecorder/", "COPYING.LGPLv2.1", "LICENSE.md"):
        assert path in notice


def test_every_image_uses_the_same_python_base():
    """다섯 Dockerfile은 태그와 인덱스 다이제스트가 같은 바탕 이미지를 쓴다."""
    images = {}
    for path in ROOT.glob("Dockerfile*"):
        text = path.read_text(encoding="utf-8")
        (images[path.name],) = re.findall(r"^ARG PYTHON_IMAGE=(\S+)$", text, re.M)
        assert set(re.findall(r"^FROM (\S+)", text, re.M)) == {"${PYTHON_IMAGE}"}, path.name
    assert set(images) == {"Dockerfile", "Dockerfile.chat", "Dockerfile.worker", "Dockerfile.ssalmuk", "Dockerfile.ssalmuk-proxy"}
    assert len(set(images.values())) == 1, images
    assert re.fullmatch(r"python:\d+\.\d+\.\d+-slim-trixie@sha256:[0-9a-f]{64}", images["Dockerfile"])


def test_installed_postproc_assets(installed, tools):
    code = """
from live_recorder.postproc import ASSET_DIR

assert (ASSET_DIR / "static" / "reencode.js").is_file()
assert (ASSET_DIR / "static" / "reencode.css").is_file()
for fragment in ("tab.html", "panel.html", "files-top.html"):
    assert (ASSET_DIR / "ui" / fragment).is_file()
"""
    subprocess.run([str(installed["py"]), "-c", code], cwd=installed["base"],
                   env=run_env(installed, tools), check=True, timeout=60)
