"""다운로드 관리자 작업기 줄 상한과 분석 화질 정리."""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

from live_recorder.downloads import manager as mgr


def test_worker_result_line_over_64kib(tmp_path):
    """영상 50개에 긴 제목과 화질 여러 개가 들어 64 KiB를 넘는 result 한 줄을 끝까지 읽는다."""
    items = [
        {
            "url": f"https://chzzk.naver.com/video/{i}",
            "title": ("긴 제목 " * 40) + str(i),
            "channel": "시험채널",
            "duration_seconds": 3600,
            "mode": "dash",
            "qualities": [
                {"id": f"q{j}", "label": f"화질설명-{j}-" + ("가" * 20), "height": 1080 - j * 100}
                for j in range(10)
            ],
            "supports": {"section": True},
        }
        for i in range(50)
    ]
    payload = json.dumps({"event": "result", "data": {"items": items}}, ensure_ascii=False)
    assert len(payload.encode("utf-8")) > 65536

    data_file = tmp_path / "line.json"
    data_file.write_text(payload + "\n", encoding="utf-8")
    worker_script = (
        "import sys; sys.stdin.read(); "
        f"sys.stdout.write(open({str(data_file)!r}, encoding='utf-8').read()); sys.stdout.flush()"
    )
    work = tmp_path / "work"
    work.mkdir()
    m = mgr.ReplayManager(
        tmp_path / "state",
        tmp_path / "downloads",
        worker_command=[sys.executable, "-c", worker_script],
    )
    try:
        data = {"id": "a" * 32, "status": "running", "_url": items[0]["url"]}
        m._active_kind_of = lambda url: SimpleNamespace(platform="chzzk", handler="unused", context=None)
        m._save("analysis", mgr.OWNER, data)
        result = asyncio.run(m._operation("analysis", mgr.OWNER, data, work))
    finally:
        asyncio.run(m.close())
    assert len(result["items"]) == 50
    assert result["items"][49]["title"] == items[49]["title"]
    assert len(result["items"][0]["qualities"]) == 10


def test_analysis_bad_quality_fails_only_that_item():
    """화질 하나가 틀린 항목은 그 영상만 오류로 내고 나머지 영상과 기존 오류는 유지한다."""
    secret_bad_id = "bad id/secret!@#"
    good = {
        "url": "https://example.invalid/good",
        "title": "정상 영상",
        "qualities": [{"id": "1080p", "label": "1080p", "height": 1080}],
    }
    bad_id = {
        "url": "https://example.invalid/bad-id",
        "title": "화질ID오류",
        "qualities": [{"id": "720p", "label": "720p", "height": 720}, {"id": secret_bad_id, "label": "이상", "height": 360}],
    }
    not_list = {
        "url": "https://example.invalid/not-list",
        "title": "목록아님",
        "qualities": "1080p",
    }
    too_many = {
        "url": "https://example.invalid/too-many",
        "title": "201개",
        "qualities": [{"id": f"q{i}", "label": f"{i}", "height": 720} for i in range(201)],
    }
    not_dict = {
        "url": "https://example.invalid/not-dict",
        "title": "딕셔너리아님",
        "qualities": ["1080p"],
    }
    existing_err = {
        "url": "https://example.invalid/existing-err",
        "title": "기존오류",
        "error_code": "login_required",
        "qualities": [{"id": secret_bad_id, "label": "이상", "height": 360}],
    }

    safe = mgr.ReplayManager._analysis_items({"items": [good, bad_id, not_list, too_many, not_dict, existing_err]})
    assert len(safe) == 6

    assert safe[0]["error"] is None and safe[0]["error_code"] is None
    assert safe[0]["qualities"] == [{"id": "1080p", "label": "1080p", "height": 1080}]

    for idx in (1, 2, 3, 4):
        assert safe[idx]["qualities"] == []
        assert safe[idx]["error"]
        assert safe[idx]["error_code"] in mgr.ERROR_MESSAGES
        assert secret_bad_id not in json.dumps(safe[idx], ensure_ascii=False)

    assert safe[5]["qualities"] == []
    assert safe[5]["error_code"] == "login_required"
    assert "로그인" in safe[5]["error"]
    assert secret_bad_id not in json.dumps(safe[5], ensure_ascii=False)
