"""허브 로그 보기와 내려받기의 세션 권한·가리기를 확인한다."""

import json

import pytest

from live_recorder.core import secretstore
from live_recorder.web import auth
from test_hub_forward import Hub
from test_logview import rec, write

LOGS = "/api/logs"
EXPORT = "/api/logs/export"
PROXY = "proxy_value." * 3


@pytest.fixture
def log_hub(tmp_path, monkeypatch):
    monkeypatch.setenv(auth.PROXY_SECRET_ENV, PROXY)
    hub = Hub(tmp_path, {}).start()
    try:
        yield hub
    finally:
        hub.stop()


def test_hub_logs_session_only_and_shared_query(log_hub):
    hub = log_hub
    assert hub.get(LOGS, auth="none").status == 401
    hub.login()
    key, _ = hub.make_key("operate")
    assert hub.get(LOGS, auth=("key", key)).status == 403
    cfg = hub.cfg
    cfg.instance_log_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.instance_log_dir / cfg.log_filename
    write(path, [rec(0), rec(1, "WARNING", channel_id="test-channel"), rec(2, "ERROR", channel_id="test-channel")])
    write(cfg.log_dir / "other.log", [rec(3)])

    first = hub.get(LOGS + "?level=warning&channel=TEST-CHANNEL&q=%EC%A4%84&limit=1").json()
    assert set(first) == {"entries", "older", "newer", "stopped", "bad_lines", "files", "horizon_ts"}
    assert [row["msg"] for row in first["entries"]] == ["줄 2"]
    second = hub.get(LOGS + f"?level=WARNING&before={first['older']}").json()
    assert [row["msg"] for row in second["entries"]] == ["줄 1"]
    assert second["horizon_ts"] == rec(0)["ts"]
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(rec(4)) + "\n")
    new = hub.get(LOGS + f"?after={first['newer']}").json()
    assert [row["msg"] for row in new["entries"]] == ["줄 4"]
    assert "horizon_ts" not in new
    assert hub.get(LOGS + "?before=wrong").status == 400
    assert hub.get(LOGS + "?level=unknown").status == 400


def test_hub_view_only_cannot_read_logs(tmp_path):
    hub = Hub(tmp_path, {}, account=False).start()
    try:
        result = hub.get(LOGS, auth="none")
        assert result.status == 403 and result.json()["view_only"] is True
    finally:
        hub.stop()


def test_hub_read_masks_known_secrets_before_matching_search(log_hub):
    hub = log_hub
    hub.login()
    cfg = hub.cfg
    key, _ = hub.make_key("view")
    bot, chat, setup = "sample-bot", "-907", "sample-setup"
    secretstore.telegram_save(cfg.telegram_path, bot, chat)
    cfg.setup_code_path.write_text(setup)
    cfg.instance_log_dir.mkdir(parents=True, exist_ok=True)
    tokens = (hub.cookie, hub.csrf, bot, chat, setup, PROXY, key)
    write(cfg.instance_log_dir / cfg.log_filename,
          [rec(i, msg=f"시험값 {token}", count=int(chat)) for i, token in enumerate(tokens)])

    reply = hub.get(LOGS)
    assert reply.status == 200
    rows = reply.json()["entries"]
    assert len(rows) == len(tokens) and all(row["fields"]["count"] == "[가림]" for row in rows)
    assert all(token.encode() not in reply.body for token in tokens)
    assert hub.get(LOGS + "?q=sample-bot").json()["entries"] == []


def test_hub_bundle_session_and_csrf(log_hub, tmp_path):
    hub = log_hub
    hub.login()
    key, _ = hub.make_key("operate")
    assert export_logs(hub, auth=("key", key)).status == 403
    assert export_logs(hub, csrf=False).status == 403
    assert export_logs(hub, payload={"strict": "false"}).status == 422
    assert export_logs(hub, payload={"range": "all", "target": "/forged"}).status == 422
    assert export_logs(hub, payload={"range": "all"}).status == 200

    view = Hub(tmp_path / "view", {}, account=False).start()
    try:
        assert export_logs(view, auth="none").status == 403
    finally:
        view.stop()


def export_logs(hub, *, payload=None, auth="session", csrf=True, path=EXPORT, headers=()):
    return hub.request("POST", path, export_headers(hub, auth, headers), json.dumps(payload or {}).encode(),
                       auth=auth, csrf=csrf)


def export_headers(hub, auth="session", extra=()):
    headers = [("Content-Type", "application/json"), *extra]
    if auth != "session":
        headers.append(("Origin", hub.url))
    return headers
