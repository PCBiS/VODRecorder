"""시청 화면 스크립트를 node 가짜 DOM으로 띄운다. node가 없으면 건너뛴다(다른 node 시험과 같은 가드)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "live_recorder" / "platforms" / "chzzk" / "watch" / "static" / "watch.js"
HARNESS = Path(__file__).resolve().parent / "ssalmuk_watch_boot.js"


def test_view_command_cadence_and_text_only():
    if not shutil.which("node"):
        pytest.skip("node가 없다")
    out = subprocess.run(["node", str(HARNESS), str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    assert "error" not in r, r.get("error")
    assert r["afterEnter"] == 1  # 탭에 들어올 때 한 번
    assert r["after30"] == 1  # 60초 안에는 다시 보내지 않는다
    assert r["after61"] == 2  # 60초마다 한 번
    assert r["whilePending"] == 2  # 앞선 view를 기다리는 중이면 보내지 않는다
    assert r["htmlWrites"] == []
    assert r["stateText"] == "<b>동작 중</b>"  # 서버 글은 글자 그대로 들어간다
    assert r["alertTexts"] == ["<img src=x onerror=alert(1)>"]
