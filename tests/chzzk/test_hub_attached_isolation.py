"""허브에 물린 플랫폼의 허브 비밀 파일 미접근, 409 거부, 상태 답 기반 파일 관리자·격리."""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path

import pytest

from live_recorder import cli, diagnostics, logexport, notify
from live_recorder.core import link, roles, secretstore
from live_recorder.core.config import AppConfig
from live_recorder.instance import scope, state_link
from ssalmuk_fixtures import fresh_watch_probe  # noqa: F401
from test_chat_integration import chat_dirs  # noqa: F401
from test_hub_gate import EXTENSIONS, attached_env, make_rig  # noqa: F401


def _guard_hub_secrets(monkeypatch, hub_dir: Path) -> list[str]:
    """허브 비밀 폴더 아래 파일을 열거나 읽으려 하면 기록하고 막는다."""
    hits: list[str] = []
    hub_str = str(hub_dir)
    real_open = builtins.open
    real_os_open = os.open
    real_read_json = secretstore.read_json

    def check(path) -> None:
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
        if text and (text == hub_str or text.startswith(hub_str + os.sep)):
            hits.append(text)
            raise AssertionError(f"허브 비밀 경로에 접근했습니다: {text}")

    def wrapped_open(file, *args, **kwargs):
        check(file)
        return real_open(file, *args, **kwargs)

    def wrapped_os_open(path, *args, **kwargs):
        check(path)
        return real_os_open(path, *args, **kwargs)

    def wrapped_read_json(path):
        check(path)
        return real_read_json(path)

    monkeypatch.setattr(builtins, "open", wrapped_open)
    monkeypatch.setattr(os, "open", wrapped_os_open)
    monkeypatch.setattr(secretstore, "read_json", wrapped_read_json)
    return hits


def test_attached_platform_never_opens_hub_secrets_anywhere(tmp_path, monkeypatch):
    data = tmp_path / "data"
    rec = tmp_path / "rec"
    rec.mkdir()
    hub_secrets = data / "hub" / "secrets"
    hub_secrets.mkdir(parents=True)
    secretstore.telegram_save(hub_secrets / "telegram.json", "123456:SECRET-SENTINEL", "-10012345")
    secretstore.create_account(hub_secrets / "account.json", "admin", "correct horse battery staple")

    monkeypatch.setenv(roles.ENV_ROLE, roles.PLATFORM)
    monkeypatch.setenv(roles.ENV_PLATFORM, "chzzk")
    monkeypatch.setenv(roles.ENV_HUB_URL, "http://127.0.0.1:9")
    monkeypatch.setenv(roles.ENV_LINK_SECRET, "s" * 40)
    monkeypatch.setattr(scope, "_scope", None)
    scope.initialize("chzzk", attached=True)
    try:
        cfg = AppConfig(data_dir=data, record_root=rec, platform="chzzk", hub=False, attached=True)
        cfg.instance_dir.mkdir(parents=True, exist_ok=True)
        cfg.instance_log_dir.mkdir(parents=True, exist_ok=True)
        from live_recorder.core import store as st

        store = st.Store(cfg.db_path, cfg.record_root)
        store.close()

        hits = _guard_hub_secrets(monkeypatch, data / "hub")

        # 알림기
        n = notify.Notifier(cfg)
        assert n.configured() == {"bot_token": False, "chat_id": False}
        assert n._target()[0] is None

        # 진단
        pack = diagnostics.build(cfg, "other")
        assert pack

        # 로그 내보내기
        store = st.Store(cfg.db_path, cfg.record_root)
        try:
            _, raw, _ = logexport.build(cfg, store)
            assert raw
        finally:
            store.close()

        # 명령줄(settings show, settings set 허브 키 거부, account 거부, diagnostics)
        base = ["--data-dir", str(data), "--record-root", str(rec)]
        assert cli.main([*base, "settings", "show"]) == 0
        assert cli.main([*base, "settings", "set", "notify_enabled=true"]) == 1
        assert cli.main([*base, "account", "status"]) == 1
        assert cli.main([*base, "diagnostics"]) == 0
        assert hits == []
    finally:
        scope._scope = None


@pytest.mark.parametrize("key, value", [
    ("notify_enabled", True),
    ("notify_dedupe_seconds", 60),
    ("notify_record_start", False),
    ("fm_enabled", True),
    ("fm_readonly", True),
    ("fm_trash", True),
    ("fm_show_hidden", True),
    ("fm_zip_max_gib", 50),
    ("dotdir_quarantine_enabled", True),
])
def test_attached_patch_refuses_all_hub_setting_groups(tmp_path, server, tools, attached_env, chat_dirs,
                                                       fresh_watch_probe, monkeypatch, key, value):  # noqa: F811
    for rig in make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, EXTENSIONS):
        resp = rig.send("PATCH", "/api/settings",
                        body=json.dumps({"display_date_format": "YYYY.MM.DD", key: value}).encode(),
                        extra={"Content-Type": "application/json"})
        assert resp.status_code == 409, (key, resp.status_code, resp.text)
        assert resp.json()["code"] == "hub_setting" and "허브에서" in resp.json()["error"]
        # 시험 전송도 허브에서 하도록 409 거부
        test_resp = rig.send("POST", "/api/notify/test")
        assert test_resp.status_code == 409


def test_attached_fm_and_quarantine_use_conservative_defaults_until_state_reply(
    tmp_path, server, tools, attached_env, chat_dirs, fresh_watch_probe, monkeypatch,  # noqa: F811
):
    def prepare(h):
        # 로컬 DB에 파일 관리자·격리가 켜져 있어도 물린 플랫폼은 상태 답 전까지 보수적으로 끈다
        h.store.set_settings({"fm_enabled": True, "dotdir_quarantine_enabled": True})

    for rig in make_rig(tmp_path, server, tools, attached_env, fresh_watch_probe, monkeypatch, EXTENSIONS,
                        prepare=prepare):
        # 상태 답을 받기 전: 파일 관리자 꺼짐(403), 격리 안 함(False)
        assert rig.send("GET", "/api/files/roots").status_code == 403
        assert rig.app.state.engine.store.get_settings().dotdir_quarantine_enabled is False

        # 허브 상태 답이 도착하면 그 값을 쓴다
        sc = rig.app.state.state_client
        assert sc is not None
        sc.status = state_link.HubStatus(
            features=("state",), others_recording="no", held_paths=None, disk_ok=True, disk_free_bytes=None,
            notify_enabled=True, dotdir_quarantine_enabled=True,
            fm_enabled=True, fm_roots=(), fm_readonly=True, fm_show_hidden=True, fm_trash=True, fm_zip_max_gib=33,
        )
        for hook in sc.status_hooks:
            hook(sc.status)

        roots = rig.send("GET", "/api/files/roots")
        assert roots.status_code == 200, roots.text
        data = roots.json()
        assert data["readonly"] is True and data["delete_mode"] == "trash" and data["show_hidden"] is True
        eff = rig.app.state.engine.store.get_settings()
        assert eff.fm_zip_max_gib == 33 and eff.dotdir_quarantine_enabled is True
