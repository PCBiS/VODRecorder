"""P3-1 묶음 3: 허브에 물린 플랫폼이 꺼 두는 것.

허브 몫 기능이 허브로 옮겨 가기 전까지, 여러 프로세스가 겹치면 안 되는 것만 물린 플랫폼에서 끈다:
허브 몫 확장(쓸 수 없는 확장으로 숨긴다), 알림 단추(받기와 붙이기), 알림 비밀 저장. 알림 보내기는 그대로다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ssalmuk_fixtures import fresh_watch_probe  # noqa: F401
from test_chat_integration import chat_dirs  # noqa: F401
from test_hub_gate import EXTENSIONS, attached_env, make_rig  # noqa: F401
from live_recorder.core import extensions
from live_recorder.postproc.client import QUEUE_ENV
from live_recorder.web.routes import settings as settings_routes
from reencode_worker.protocol import STAGING_NAME

HUB_OWNED = "reencode"
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def rig(tmp_path, server, tools, attached_env, chat_dirs, fresh_watch_probe, monkeypatch):  # noqa: F811
    """허브 몫 확장을 켜 둔 자료로, 그 확장이 뜰 조건(작업 폴더·staging)을 다 갖춘 채 물린 플랫폼을 띄운다."""
    queue = tmp_path / "후처리 대기열"
    queue.mkdir()
    monkeypatch.setenv(QUEUE_ENV, str(queue))
    monkeypatch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
    monkeypatch.setattr(extensions.find(HUB_OWNED), "_queue", None)   # 프로세스에 한 번만 보는 값이라 시험마다 다시 보게 한다

    def prepare(h):
        (h.cfg.record_root / STAGING_NAME).mkdir(parents=True, exist_ok=True)

    yield from make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, EXTENSIONS,
                        hidden=(HUB_OWNED,), prepare=prepare)


def stored(rig):
    return rig.app.state.engine.store.get_extra(extensions.ENABLED_KEY, [])


# ---- 허브 몫 확장 ----

def test_hub_owned_extensions_are_exactly_the_ones_declared():
    assert extensions.HUB_EXTENSIONS == {HUB_OWNED}


def test_hub_owned_extension_is_hidden_and_its_stored_switch_survives(rig):
    cfg = rig.harness.cfg
    ext = extensions.find(HUB_OWNED)
    # 조건은 다 갖췄다: 물리지 않은 실행이면 쓸 수 있는 확장이다(숨긴 까닭이 물림 하나뿐임을 고정한다)
    assert extensions.is_available(ext, SimpleNamespace(record_root=cfg.record_root, attached=False))
    assert not extensions.is_available(ext, cfg)
    assert HUB_OWNED not in {e.name for e in extensions.usable(cfg)}
    for other in extensions.usable(cfg):                              # 다른 확장은 숨기지 않는다
        assert other.name not in extensions.HUB_EXTENSIONS
    assert {e.name for e in extensions.usable(cfg)} >= set(EXTENSIONS)

    shown = rig.send("GET", "/api/extensions").json()
    assert HUB_OWNED not in {e["name"] for e in shown["extensions"]}
    assert shown["restart_needed"] is False                           # 숨긴 확장 때문에 "다시 시작 필요"가 서지 않는다
    assert HUB_OWNED not in json.dumps(shown["ui"])
    assert rig.send("GET", "/api/reencode/jobs").status_code == 404   # 경로도 달리지 않는다
    assert HUB_OWNED in stored(rig)

    # 화면이 목록을 다시 저장해도(숨긴 확장은 목록에 없다) 저장해 둔 켜짐은 남는다
    kept = [name for name in EXTENSIONS if name != "clips"]
    response = rig.send("PUT", "/api/extensions", body=json.dumps({"enabled": kept}).encode(), extra=JSON)
    assert response.status_code == 200, response.text
    assert set(stored(rig)) == {*kept, HUB_OWNED}
    # 숨긴 확장을 여기서 켤 수는 없다
    response = rig.send("PUT", "/api/extensions", body=json.dumps({"enabled": [*kept, HUB_OWNED]}).encode(), extra=JSON)
    assert response.status_code == 400 and "쓸 수 없는 확장" in response.text
    assert set(stored(rig)) == {*kept, HUB_OWNED}


# ---- 알림 단추 ----

def test_extensions_register_buttons_via_hub_without_local_polling(rig):
    notifier = rig.app.state.engine.notifier
    assert notifier.buttons_off is False
    host = rig.app.state.extensions
    ctx = host.ctx(host.active[0])
    assert ctx.buttons(lambda value: "ok") is True                    # 허브가 단추를 받으므로 등록이 열린다
    assert host.active[0].name in notifier.button_owners()
    assert notifier._poll_task is None                                # 플랫폼은 getUpdates를 돌지 않는다
    assert ctx.buttons(None) is True                                  # 그만두기는 늘 된다
    assert host.active[0].name not in notifier.button_owners()


# ---- 알림 비밀 저장 ----

def test_notify_secret_is_read_only_here(rig):
    body = json.dumps({"bot_token": "123456:TEST-TOKEN-sentinel", "chat_id": "-1009999"}).encode()
    response = rig.send("PUT", "/api/notify/secret", body=body, extra=JSON)
    assert response.status_code == 409 and response.json()["detail"] == settings_routes.NOTIFY_SECRET_HUB_ONLY
    assert "허브" in settings_routes.NOTIFY_SECRET_HUB_ONLY
    assert "telegram" in rig.send("GET", "/api/settings").json()      # 설정됐는지 보기는 그대로다
