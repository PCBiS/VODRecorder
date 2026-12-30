"""시청 확장: 쓸 수 있는 서버 판단과 판 표기."""

import os
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

from live_recorder import __version__
from live_recorder.core import extensions
from live_recorder.platforms.chzzk.watch import extension as watch_ext
from ssalmuk_fixtures import NAME, WatchSite, fresh_watch_probe, make_queue, watch_site  # noqa: F401
from test_install import installed, run_env  # noqa: F401
from test_web import PASSWORD, USER

ROOT = Path(__file__).resolve().parents[2]
CFG = type("Cfg", (), {})()


def test_versions_agree():
    import chat_worker
    import ssalmuk_worker

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert __version__ == ssalmuk_worker.__version__ == chat_worker.__version__ == project == "0.5.0"


def test_registered_builtin_and_module_import_is_safe():
    assert extensions.BUILTIN[NAME] == "live_recorder.platforms.chzzk.watch.extension"
    ext = extensions.find(NAME)
    assert ext is watch_ext.EXTENSION and ext.title == "시청"
    # 모듈 머리에서 규약 모듈을 부르지 않는다
    src = (ROOT / "live_recorder" / "platforms" / "chzzk" / "watch" / "extension.py").read_text(encoding="utf-8")
    head = [line for line in src.splitlines() if line.startswith(("import ", "from "))]
    assert not any("ssalmuk_worker" in line for line in head)


def test_known_and_logmask_import_without_protocol_module():
    code = textwrap.dedent("""
        import sys
        sys.modules["ssalmuk_worker"] = None
        sys.modules["ssalmuk_worker.protocol"] = None
        from live_recorder.core import extensions
        from live_recorder import logmask
        names = [e.name for e in extensions.known()]
        assert "chzzk_log_ssalmuk" in names, names
        from live_recorder.platforms.chzzk.watch import extension as x
        import os
        os.environ["SSALMUK_WORKER_QUEUE"] = "/tmp"
        os.environ["SSALMUK_WORKER_TEST_NOMOUNT"] = "1"
        assert x.EXTENSION.available(None) is False
        assert x.EXTENSION._queue[1] == "규약 모듈이 없습니다"
        print("ok")
    """)
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


@pytest.mark.parametrize("case", ["no_env", "not_mount", "link", "owner", "not_writable", "no_module"])
def test_not_available(case, tmp_path, fresh_watch_probe, monkeypatch):
    q = make_queue(tmp_path)
    if case != "no_env":
        monkeypatch.setenv("SSALMUK_WORKER_QUEUE", str(q))
    if case not in ("not_mount", "no_env"):
        monkeypatch.setenv("SSALMUK_WORKER_TEST_NOMOUNT", "1")
    if case == "link":
        link = tmp_path / "link"
        link.symlink_to(q)
        monkeypatch.setenv("SSALMUK_WORKER_QUEUE", str(link))
    if case == "owner":
        monkeypatch.setattr(os, "getuid", lambda: os.stat(q).st_uid + 12345)
    if case == "not_writable":
        real = os.access
        monkeypatch.setattr(os, "access", lambda p, mode, **k: False if mode == os.W_OK else real(p, mode, **k))
    if case == "no_module":
        monkeypatch.setitem(sys.modules, "ssalmuk_worker", None)
        monkeypatch.setitem(sys.modules, "ssalmuk_worker.protocol", None)
    assert watch_ext.EXTENSION.available(CFG) is False
    reason = watch_ext.EXTENSION._queue[1]
    want = {"no_env": "환경변수", "not_mount": "마운트가 아닙니다", "link": "안전하게 열 수 없습니다",
            "owner": "안전하게 열 수 없습니다", "not_writable": "쓸 수 없습니다", "no_module": "규약 모듈이 없습니다"}[case]
    assert want in reason


def test_probe_once_per_process(tmp_path, fresh_watch_probe):
    q = make_queue(tmp_path)
    fresh_watch_probe.setenv("SSALMUK_WORKER_QUEUE", str(q))
    fresh_watch_probe.setenv("SSALMUK_WORKER_TEST_NOMOUNT", "1")
    assert watch_ext.EXTENSION.available(CFG) is True
    fresh_watch_probe.delenv("SSALMUK_WORKER_QUEUE")
    assert watch_ext.EXTENSION.available(CFG) is True  # 기억한 답


def test_hidden_and_refused_when_not_available(tmp_path, server, tools, fresh_watch_probe):
    site = WatchSite(tmp_path, server, tools, fresh_watch_probe, worker=False,
                     prepare=lambda s: fresh_watch_probe.delenv("SSALMUK_WORKER_QUEUE"))
    with site as s:
        info = s.client.get("/api/extensions").json()
        assert NAME not in {x["name"] for x in info["extensions"]}
        assert s.client.get("/api/watch/state").status_code == 404
        r = s.call("PUT", "/api/extensions", json={"enabled": [NAME]})
        assert r.status_code == 400
    assert not (s.data_dir).exists()


def test_listed_when_available(watch_site):
    with watch_site() as s:
        info = s.client.get("/api/extensions").json()
        assert NAME in {x["name"] for x in info["extensions"]}


def test_wheel_install_has_no_watch_extension(installed, tools, tmp_path):  # noqa: F811
    """휠 설치본에는 규약 모듈이 없다. 확장은 목록에 나오지 않고 서버는 뜬다."""
    env = run_env(installed, tools, SSALMUK_WORKER_QUEUE=str(tmp_path), SSALMUK_WORKER_TEST_NOMOUNT="1")
    code = textwrap.dedent(f"""
        import sys, json
        from pathlib import Path
        from live_recorder.core import extensions
        from live_recorder.core.config import AppConfig
        base = Path(sys.argv[1])
        cfg = AppConfig(data_dir=base / "data", record_root=base / "rec")
        names = [e.name for e in extensions.known()]
        assert "{NAME}" in names
        assert "{NAME}" not in [e.name for e in extensions.usable(cfg)]
        ext = extensions.find("{NAME}")
        assert ext._queue[1] == "규약 모듈이 없습니다", ext._queue
        try:
            import ssalmuk_worker
            raise SystemExit("ssalmuk_worker가 보인다")
        except ImportError:
            pass
        from fastapi.testclient import TestClient
        from live_recorder import web
        from live_recorder.core import secretstore, store as st
        (base / "rec").mkdir(parents=True, exist_ok=True)
        (base / "data").mkdir(parents=True, exist_ok=True)
        s = st.Store(cfg.db_path, cfg.record_root, cfg.telegram_path)
        s.set_extra({{extensions.ENABLED_KEY: ["{NAME}"]}})
        secretstore.create_account(cfg.account_path, "{USER}", "{PASSWORD}")
        from live_recorder.recording.engine import Timings
        app = web.create_app(cfg, Timings())
        with TestClient(app, base_url="http://testserver") as c:
            assert c.post("/api/login", json={{"username": "{USER}", "password": "{PASSWORD}"}}).status_code == 200
            info = c.get("/api/extensions").json()
            assert "{NAME}" not in [x["name"] for x in info["extensions"]]
            assert c.get("/api/watch/state").status_code == 404
        print("ok")
    """)
    r = subprocess.run([str(installed["py"]), "-c", code, str(tmp_path / "srv")], capture_output=True, text=True, env=env,
                       cwd=installed["base"], timeout=120)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stdout + r.stderr
