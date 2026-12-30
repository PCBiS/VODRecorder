"""플랫폼 폴더를 뺀 소스 사본에서 플랫폼 역할 기동과 all 거부를 확인한다.

`tests/common/test_minimal_tree.py`가 다른 프로세스로 부른다.

    LR_MINIMAL_ROLE_GONE      뺀 플랫폼 이름(쉼표로 구분)
    LR_MINIMAL_ROLE_PLATFORM  platform 역할로 띄울 플랫폼 이름(비우면 all 거부만 확인)

이름이 test_로 시작하지 않아 보통의 시험 수집에는 들어가지 않는다.
"""

from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import pytest

GONE = tuple(p for p in os.environ.get("LR_MINIMAL_ROLE_GONE", "").split(",") if p)
ROLE_PLATFORM = os.environ.get("LR_MINIMAL_ROLE_PLATFORM", "").strip()
pytestmark = pytest.mark.skipif(not GONE, reason="tests/common/test_minimal_tree.py가 부를 때만 돈다")

CHANNELS = {
    "chzzk": "a" * 32,
    "youtube": "UCabcdefghijklmnopqrstuv",
    "cime": "1007346",
}


def test_tree_lacks_requested_platform_folders():
    import live_recorder

    package = Path(live_recorder.__file__).resolve().parent
    assert Path.cwd().resolve() in package.parents
    for platform in GONE:
        assert not (package / "platforms" / platform).exists()
        with pytest.raises(ModuleNotFoundError):
            __import__(f"live_recorder.platforms.{platform}")


@pytest.mark.skipif(bool(ROLE_PLATFORM) or "chzzk" not in GONE, reason="all 거부는 chzzk 없는 트리에서만 확인한다")
@pytest.mark.parametrize("cmd", ["serve", "web"])
def test_all_role_refuses_to_start_without_default_platform(tmp_path, capsys, monkeypatch, cmd):
    from live_recorder import cli
    from live_recorder.core import roles

    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    data, rec, logs = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    rc = cli.main(["--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs), cmd, "--role", "all"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "거부:" in err
    assert "기본 플랫폼이 없어 한 프로세스로 뜰 수 없습니다" in err
    assert "--role platform --platform" in err
    assert not data.exists() and not rec.exists() and not logs.exists()


@pytest.mark.skipif(not ROLE_PLATFORM, reason="platform 역할 기동 대상이 지정되지 않았다")
def test_platform_role_starts_without_missing_platforms(tmp_path, monkeypatch):
    import uvicorn
    from fastapi.testclient import TestClient

    from live_recorder import cli
    from live_recorder.core import roles
    from live_recorder.instance import scope
    from live_recorder.platforms import registry

    pid = ROLE_PLATFORM
    data, rec, logs = tmp_path / "data", tmp_path / "rec", tmp_path / "logs"
    password = secrets.token_urlsafe(24)
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_USER", "admin")
    monkeypatch.setenv("LIVE_RECORDER_ADMIN_PASSWORD", password)

    def run(server):
        app = server.config.app
        assert scope.platform() == pid
        with TestClient(app) as client:
            assert client.get("/status").status_code == 200
            assert client.get("/status").json() == {"status": "ok", "channels": []}
            assert client.post("/api/login", json={"username": "admin", "password": password}).status_code == 200
            client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf"]
            info = client.get("/api/platforms").json()
            assert info["default"] == pid
            assert [p["id"] for p in info["platforms"]] == [pid]

            platform = registry.get(None)
            cid = CHANNELS[pid]
            body = {"channel_id": "@testchannel" if pid == "cime" else cid, "name": "local", "auto_record": False}
            if platform.opt_in:
                if pid == "youtube":
                    from live_recorder.platforms.youtube import vendor

                    monkeypatch.setattr(vendor, "self_check", lambda *a, **k: (True, ""))
                if pid == "cime":
                    from live_recorder.platforms.cime.platform import CimeClient

                    async def lookup(self, value, credentials):
                        assert value == "@testchannel"
                        return cid, "local"

                    monkeypatch.setattr(CimeClient, "lookup_channel", lookup)
                assert client.post(f"/api/platforms/{pid}/enable", json={"agree": True}).status_code == 200

            added = client.post("/api/channels", json=body)
            assert added.status_code == 201, added.text
            assert added.json() == {"platform": pid, "channel_id": cid}
            listed = client.get("/api/channels").json()["channels"]
            assert [(c["platform"], c["channel_id"]) for c in listed] == [(pid, cid)]

            for gone in GONE:
                bad = [name for name in sys.modules if name == f"live_recorder.platforms.{gone}"
                       or name.startswith(f"live_recorder.platforms.{gone}.")]
                assert not bad, (gone, bad)
            # 기동 뒤 기록에도 빠진 플랫폼 이름이 나오지 않는다
            log_file = logs / pid / f"{pid}.log"
            assert log_file.exists(), log_file
            text = log_file.read_text(encoding="utf-8")
            for gone in GONE:
                assert gone not in text, (gone, text[-2000:])
        for gone in GONE:
            bad = [name for name in sys.modules if name == f"live_recorder.platforms.{gone}"
                   or name.startswith(f"live_recorder.platforms.{gone}.")]
            assert not bad, (gone, bad)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    rc = cli.main(["--data-dir", str(data), "--record-root", str(rec), "--log-dir", str(logs),
                   "web", "--quiet", "--role", "platform", "--platform", pid])
    assert rc == 0
    log_file = logs / pid / f"{pid}.log"
    assert log_file.exists(), log_file
    text = log_file.read_text(encoding="utf-8")
    for gone in GONE:
        assert gone not in text, (gone, text[-2000:])
