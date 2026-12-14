"""후처리 작업기 상태 글자(reencode.js의 reWorkerText). node로 그 함수만 떼어 돌린다.

작업기가 처음 뜰 때 첫 시험 인코딩이 끝나기 전에는 녹화기에 인코더 목록이 없어 작업을 넣을 수 없다.
그동안 "쉬는 중"으로 보이면 사람이(그리고 화면 시험이) 작업을 넣었다가 거절당한다.
"""

import json
import subprocess
from pathlib import Path

from live_recorder.ext import reencode

JS = Path(reencode.__file__).parent / "static" / "reencode.js"

SCRIPT = r"""
const src = require("fs").readFileSync(process.argv[1], "utf8");
const table = src.match(/^const RE_WORKER = .*$/m)[0];
const start = src.indexOf("function reWorkerText(");
let depth = 0, end = start;
for (let i = src.indexOf("{", start); i < src.length; i++) {
  if (src[i] === "{") depth++;
  else if (src[i] === "}" && --depth === 0) { end = i + 1; break; }
}
const reWorkerText = new Function(table + "\n" + src.slice(start, end) + "\nreturn reWorkerText;")();
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(reWorkerText)));
"""


def texts(states):
    import shutil
    import pytest
    if not shutil.which("node"):
        pytest.skip("node가 없다")
    run = subprocess.run(["node", "-e", SCRIPT, str(JS), json.dumps(states)], capture_output=True, text=True, check=True)
    return json.loads(run.stdout)


def test_idle_only_after_encoder_test():
    base = {"state": "ok", "stop": "none", "paused": False, "running": None, "cpu_weight": 21}
    discovering, idle, running = texts([{**base, "discovering": True}, {**base, "discovering": False},
                                        {**base, "discovering": False, "running": "1-" + "a" * 32}])
    assert "인코더 시험 중" in discovering and "쉬는 중" not in discovering
    assert "쉬는 중" in idle and "인코더 시험 중" not in idle
    assert "처리 중" in running
    # 정지·멈춤이 시험 인코딩보다 앞선다
    stopped, paused = texts([{**base, "discovering": True, "stop": "stopped"},
                             {**base, "discovering": True, "paused": True, "pause_reason": "녹화 중"}])
    assert "정지됨" in stopped and "인코더 시험 중" not in stopped
    assert "멈춤: 녹화 중" in paused
    # 사용자 일시정지는 작업기가 적은 멈춤 까닭(옛 작업기는 "녹화 중")보다 먼저다
    held, = texts([{**base, "running": "1-" + "a" * 32, "paused": True, "pause_reason": "녹화·마무리 중이라 멈춰 두었습니다", "user_paused": True}])
    assert "일시정지됨" in held and "녹화" not in held
