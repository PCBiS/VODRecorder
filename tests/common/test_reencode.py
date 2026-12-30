"""후처리(재인코딩) 확장.

- compose에 작업기 설정(환경변수·작업 폴더·staging)이 없으면 확장 목록에 나오지 않고 켤 수 없다. 저장된 켜짐은 그대로 둔다
- 작업기 설정이 있으면 확장 목록에 나오고, 켜면 설정 API가 기본값(MP4, 이름 규칙)을 돌려준다
- 녹화기 쪽 대기열(작업기가 쓴 파일을 믿지 않는지)과 작업기 단독 시험은 x264·x265가 든 FFmpeg로 실제 인코딩을 한다.
  그런 FFmpeg가 없으면 건너뛴다(REENCODE_TEST_FFMPEG·REENCODE_TEST_FFPROBE로 지정한다. 작업기 이미지의 /opt/reencode/bin이 기본)
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import Harness
from live_recorder import web
from live_recorder.core import extensions, logs, secretstore
from live_recorder.ext.reencode import extension as reencode_ext
from reencode_worker.protocol import STAGING_NAME
from test_web import PASSWORD, USER

ROOT = Path(__file__).resolve().parents[2]
CHECKS = Path(__file__).resolve().parents[1] / "reencode_checks"


@pytest.fixture
def fresh_probe(monkeypatch):
    """확장은 프로세스에 하나라 작업기 설정 판단을 기억한다. 시험마다 새로 보게 한다."""
    monkeypatch.setattr(reencode_ext.EXTENSION, "_queue", None)
    monkeypatch.delenv("REENCODE_WORKER_QUEUE", raising=False)
    yield monkeypatch
    reencode_ext.EXTENSION._queue = None


class Site:
    def __init__(self, tmp_path, server, tools, enabled=(), staging=False):
        self.h = Harness(tmp_path, server, tools)
        if staging:
            (Path(self.h.cfg.record_root) / STAGING_NAME).mkdir(parents=True, exist_ok=True)
        if enabled:
            self.h.store.set_extra({extensions.ENABLED_KEY: list(enabled)})
        secretstore.create_account(self.h.cfg.account_path, USER, PASSWORD)
        logs.setup(self.h.cfg.log_dir, console=False)
        self.app = web.create_app(self.h.cfg, self.h.timings, disk_free=self.h.disk_free)
        self.client = TestClient(self.app, base_url="http://testserver", follow_redirects=False)
        self.csrf = ""

    def __enter__(self):
        self.client.__enter__()
        assert self.client.post("/api/login", json={"username": USER, "password": PASSWORD}).status_code == 200
        self.csrf = self.client.get("/api/session").json()["csrf"]
        return self

    def __exit__(self, *exc):
        self.client.__exit__(*exc)
        logs.setup(None, console=False)

    def call(self, method, path, **kwargs):
        return self.client.request(method, path, headers={"X-CSRF-Token": self.csrf}, **kwargs)


def test_registered_as_builtin():
    assert extensions.BUILTIN["reencode"] == "live_recorder.ext.reencode.extension"
    ext = extensions.find("reencode")
    assert ext is not None and ext.title == "후처리"


def test_hidden_and_refused_without_worker_settings(tmp_path, server, tools, fresh_probe):
    """환경변수가 없으면 확장 목록에 없고 켤 수 없다. 저장된 켜짐은 지워지지 않고 '다시 시작 필요'도 남기지 않는다."""
    with Site(tmp_path, server, tools, enabled=["reencode"]) as site:
        info = site.client.get("/api/extensions").json()
        assert "reencode" not in {x["name"] for x in info["extensions"]}
        assert info["restart_needed"] is False
        assert site.client.get("/api/reencode/config").status_code == 404  # 켜지지 않아 경로가 없다
        r = site.call("PUT", "/api/extensions", json={"enabled": ["reencode"]})
        assert r.status_code == 400 and "쓸 수 없는 확장" in r.json()["error"]
        assert site.call("PUT", "/api/extensions", json={"enabled": []}).status_code == 200
        assert "reencode" in extensions.enabled_names(site.h.store)  # 작업기 설정을 되살리면 다시 켜진다


def test_env_without_mount_is_not_enough(tmp_path, fresh_probe):
    """환경변수가 있어도 그 경로가 마운트가 아니면 쓸 수 없다(compose에 작업 폴더를 넣지 않은 경우)."""
    q = tmp_path / "queue"
    q.mkdir()
    fresh_probe.setenv("REENCODE_WORKER_QUEUE", str(q))
    (tmp_path / "rec" / STAGING_NAME).mkdir(parents=True)
    cfg = type("Cfg", (), {"record_root": str(tmp_path / "rec")})()
    assert reencode_ext.EXTENSION.available(cfg) is False
    assert "마운트가 아닙니다" in reencode_ext.EXTENSION._queue[1]


def test_listed_and_usable_with_worker_settings(tmp_path, server, tools, fresh_probe):
    """작업기 설정이 있으면 목록에 나오고, 켜면 설정 API가 기본값을 돌려준다. 결과 형식은 작업기가 알리기 전에는 MP4만이다."""
    q = tmp_path / "queue"
    q.mkdir()
    fresh_probe.setenv("REENCODE_WORKER_QUEUE", str(q))
    fresh_probe.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
    with Site(tmp_path, server, tools, enabled=["reencode"], staging=True) as site:
        info = site.client.get("/api/extensions").json()
        assert "reencode" in {x["name"] for x in info["extensions"]}
        cfg = site.client.get("/api/reencode/config").json()
        assert cfg["container"] == "mp4" and cfg["name_template"] == "{name}.re-{codec}" and cfg["containers"] == ["mp4"]
        r = site.call("PUT", "/api/reencode/config", json={**{k: v for k, v in cfg.items() if k not in ("custom_allowed", "containers")},
                                                          "container": "mkv"})
        assert r.status_code == 400  # 작업기가 MKV를 알리지 않았다
        for sub in ("requests", "state", "control", "worker", "cancel"):
            assert (q / sub).is_dir()
        # 일시정지·이어서 하기(작업기 전체). 작업 목록·작업기 상태에 보이고 busy.json으로 작업기에 알린다
        assert site.client.get("/api/reencode/jobs").json()["user_paused"] is False
        r = site.call("POST", "/api/reencode/pause")
        assert r.status_code == 200 and r.json()["user_paused"] is True
        assert site.client.get("/api/reencode/jobs").json()["user_paused"] is True
        assert site.client.get("/api/reencode/worker").json()["user_paused"] is True
        assert json.loads((q / "control" / "busy.json").read_text())["user_hold"] is True
        r = site.call("POST", "/api/reencode/unpause")
        assert r.status_code == 200 and r.json()["user_paused"] is False
        assert json.loads((q / "control" / "busy.json").read_text())["user_hold"] is False
        # 설정 > 정보: 작업기 연결 상태(아직 작업기가 없다)
        about = {x["name"]: x["rows"] for x in site.client.get("/api/about").json()["extensions"]}
        assert about["reencode"] == [{"label": "작업기", "value": "소식 없음"}]
        # 작업기가 능력 표를 보낸 뒤에도 그 안의 경로(ffmpeg 실행 파일)는 정보 탭에 나오지 않는다
        ext = next(x for x in site.app.state.extensions.active if x.name == "reencode")
        ext.manager.caps = {"ffmpeg": "/opt/reencode/bin/ffmpeg", "rows": [], "devices": [], "cpu_count": 4, "checked_at": 1.0}
        r = site.client.get("/api/about")
        assert {x["name"]: x["rows"] for x in r.json()["extensions"]}["reencode"] == [{"label": "작업기", "value": "소식 없음"}]
        assert "/opt/reencode" not in r.text


def _encoder_ffmpeg() -> tuple[str, str] | None:
    ff = os.environ.get("REENCODE_TEST_FFMPEG", "/opt/reencode/bin/ffmpeg")
    fp = os.environ.get("REENCODE_TEST_FFPROBE", "/opt/reencode/bin/ffprobe")
    if not (shutil.which(ff) and shutil.which(fp)):
        return None
    out = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return (ff, fp) if " libx264 " in out and " libx265 " in out else None


needs_encoders = pytest.mark.skipif(_encoder_ffmpeg() is None, reason="x264·x265가 든 FFmpeg가 없다(작업기 이미지에서 돈다)")


def _run_check(script: str, tmp_path: Path) -> None:
    ff, fp = _encoder_ffmpeg()
    env = {**os.environ, "REENCODE_TEST_FFMPEG": ff, "REENCODE_TEST_FFPROBE": fp,
           "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])}
    work = tmp_path / "work"
    work.mkdir()
    r = subprocess.run([sys.executable, str(CHECKS / script), str(work)], capture_output=True, text=True, env=env, timeout=900)
    failed = [line for line in r.stdout.splitlines() if line.startswith("실패 ")]
    assert r.returncode == 0 and not failed, (failed or r.stdout[-3000:]) + [r.stderr[-3000:]]


@needs_encoders
def test_recorder_side_queue_checks(tmp_path):
    """녹화기 쪽 대기열: 작업기 보고를 믿지 않음, 결과 이름·형식, 원본 지우기, 실패 표시."""
    _run_check("client_check.py", tmp_path)


@needs_encoders
def test_worker_checks(tmp_path):
    """작업기 단독: 요청 검사, 녹화 중 멈춤·이어 하기, 취소, MP4·MKV 결과, 결과 검사."""
    _run_check("worker_check.py", tmp_path)
