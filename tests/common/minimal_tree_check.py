"""플랫폼 폴더를 뺀 소스 사본 안에서 도는 확인. `tests/common/test_minimal_tree.py`가 다른 프로세스로 부른다.

    LR_MINIMAL_SEED  모든 플랫폼이 든 트리로 만든 자료 폴더(data, rec)
    LR_MINIMAL_GONE  뺀 플랫폼 이름(쉼표로 구분)

이름이 test_로 시작하지 않아 보통의 시험 수집에는 들어가지 않는다.
"""

import json
import os
import shutil
from pathlib import Path

import pytest

SEED = os.environ.get("LR_MINIMAL_SEED")
GONE = tuple(p for p in os.environ.get("LR_MINIMAL_GONE", "").split(",") if p)
pytestmark = pytest.mark.skipif(not SEED or not GONE, reason="tests/common/test_minimal_tree.py가 부를 때만 돈다")

ALL = ("chzzk", "youtube", "cime")
OWNED = {"youtube": ["youtube_video"], "cime": ["cime_media"]}  # 플랫폼에 딸린 확장
ENABLED = ["downloads", "replay", "clips", "youtube_video", "cime_media"]


def gone_extensions() -> list[str]:
    return [name for platform in GONE for name in OWNED[platform]]


def test_this_tree_really_lacks_the_platform_folders():
    import live_recorder

    package = Path(live_recorder.__file__).resolve().parent
    assert Path.cwd().resolve() in package.parents  # 지운 사본을 불러왔다(원래 트리가 아니다)
    for platform in GONE:
        assert not (package / "platforms" / platform).exists()
        with pytest.raises(ModuleNotFoundError):
            __import__(f"live_recorder.platforms.{platform}")


def test_installed_lists_leave_out_what_is_gone():
    from live_recorder.core import extensions, installed
    from live_recorder.platforms import registry

    assert installed.platforms() == tuple(p for p in ALL if p not in GONE)
    assert [p.id for p in registry.all_platforms()] == [p for p in ALL if p not in GONE]
    assert extensions.missing_names() == set(gone_extensions())
    assert set(installed.extensions()) == set(extensions.BUILTIN) - set(gone_extensions())
    assert [e.name for e in extensions.known() if e.name in gone_extensions()] == []


def test_server_starts_and_keeps_what_belongs_to_the_missing_platforms(tmp_path, server, tools):
    from live_recorder.core import extensions
    from test_web import Web

    shutil.copytree(SEED, tmp_path, dirs_exist_ok=True)
    with Web(tmp_path, server, tools) as w:
        w.login()
        # 채널: 빠진 플랫폼의 채널은 목록에 남고 꺼진 것으로 보인다. 감시 작업자는 만들지 않는다
        channels = {c["platform"]: c for c in w.client.get("/api/channels").json()["channels"]}
        assert set(channels) == set(ALL)
        for platform in ALL:
            row = channels[platform]
            if platform in GONE:
                assert row["platform_off"] is True and row["platform_note"] == "이 설치본에 없는 플랫폼입니다", row
                assert row["platform_name"] == platform
            else:
                assert row["platform_note"] != "이 설치본에 없는 플랫폼입니다", row
        engine = w.app.state.engine
        assert {pid for pid, _ in engine.workers} == set(ALL) - set(GONE)
        # 녹화 기록: 빠진 플랫폼의 기록도 그대로 보인다. 닫히지 않은 세션은 복구가 닫는다(서버가 죽지 않는다)
        sessions = w.client.get("/api/sessions", params={"limit": 50}).json()["sessions"]
        by_live = {s["live_id"]: s for s in sessions}
        for platform in GONE:
            assert by_live[f"{platform}-done"]["platform"] == platform, by_live
            assert by_live[f"{platform}-open"]["ended_at"], by_live[f"{platform}-open"]
        assert w.client.get("/api/sessions/missing").status_code == 200
        # 플랫폼 목록과 켜기: 빠진 플랫폼은 없는 플랫폼이다
        listed = [p["id"] for p in w.client.get("/api/platforms").json()["platforms"]]
        assert listed == [p for p in ALL if p not in GONE]
        for platform in GONE:
            assert w.call("POST", f"/api/platforms/{platform}/enable", json={"agree": True}).status_code == 404
        # 확장: 빠진 확장은 목록에 없고 켤 수 없다
        payload = w.client.get("/api/extensions").json()
        names = [e["name"] for e in payload["extensions"]]
        assert not set(names) & set(gone_extensions()) and {"downloads", "replay", "clips"} <= set(names)
        assert payload["restart_needed"] is False, payload  # 없는 확장 이름 때문에 안내가 뜨지 않는다
        for name in gone_extensions():
            assert w.call("PUT", "/api/extensions", json={"enabled": ["downloads", name]}).status_code == 400
        # 저장해도 빠진 확장의 켜짐은 지워지지 않는다(다른 조립으로 돌아가면 다시 켜진다)
        kept = [n for n in ENABLED if n not in gone_extensions()]
        assert w.call("PUT", "/api/extensions", json={"enabled": kept}).status_code == 200
        stored = extensions.enabled_names(w.h.store)
        assert set(stored) == set(ENABLED), stored
        # 켜 둔 플랫폼 기록도 그대로다
        assert set(w.h.store.enabled_platforms()) >= {"youtube", "cime"}
        assert w.client.get("/api/status").status_code in (200, 404)  # 화면이 부르는 경로가 서버 오류를 내지 않는다
        assert w.client.get("/").status_code in (200, 303)
    lines = [json.loads(x) for x in w.h.log_text().splitlines() if x.startswith("{")]
    missing = sorted(x["platform"] for x in lines if x.get("event") == "platform_missing")
    assert missing == sorted(GONE), missing  # 플랫폼마다 한 줄
    assert sorted(x["extension"] for x in lines if x.get("event") == "extension_missing") == sorted(gone_extensions())
    # 닫히지 않은 세션의 .part는 시험용 가짜 바이트라 마무리가 실패로 끝난다(빠진 플랫폼이어도 마무리까지 간다). 그 밖의 오류는 없다
    errors = [x for x in lines if x.get("level") == "ERROR" and x.get("logger") != "live_recorder.finalize"]
    assert not errors, errors[:3]
    assert sum(1 for x in lines if x.get("event") == "recover_session") == 2  # 자료에는 유튜브·씨미의 닫히지 않은 세션이 하나씩 있다
