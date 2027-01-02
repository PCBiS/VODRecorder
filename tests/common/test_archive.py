"""허브의 아카이브 전용 접근 키와 원본 관리."""

import json
import os
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from live_recorder.core import apikeys, link, secretstore
from live_recorder.core.pathguard import guard
from test_hub_files import Owner
from live_recorder.hub import filedesk, webapp
from live_recorder.hub.app import HubApp
from live_recorder.web import keyauth
from test_hub_web import issue, site

ARCHIVE = {("GET", "/api/archive/candidates"), ("GET", "/api/archive/recording"), ("POST", "/api/archive/delete"), ("POST", "/api/archive/notify")}


def auth(value):
    return {"Authorization": f"Bearer {value}"}


def test_archive_routes_only(site):
    s = site()
    s.ctx.postproc = Mock(stop_loop=AsyncMock(), lock_targets=lambda: [])
    s.ctx.desk = filedesk.build(s.ctx)
    app = webapp.create_app(s.ctx)
    with TestClient(HubApp(s.receiver, app), follow_redirects=False) as c:
        s.login(c)
        assert "archive" in c.get("/api/keys").json()["scopes"]
        value, row = issue(s, c, "archive")
        assert s.change(c, "POST", "/api/keys", json=dict(name="a", scope="archive", chat_read=True)).status_code == 400
        assert s.change(c, "PUT", "/api/keys/" + row["id"], json={"chat_read": True}).status_code == 400
        routes = set(keyauth.flat_routes(app))
        for prefix in ("/api/files/", "/api/reencode/", "/api/keys", "/api/settings"):
            assert any(path.startswith(prefix) for _, path in routes)
        routes.update(("GET", path) for path in ("/p/chzzk/api/channels", "/p/chzzk", "/static/hub.js", "/status/hub"))
        for method, shape in sorted(routes - ARCHIVE):
            path = re.sub(r"\{[^}]+\}", "item", shape)
            assert c.request(method, path, headers=auth(value)).status_code == 403, path
        assert not s.seen
        for headers in ({}, auth(issue(s, c)[0]), auth(issue(s, c, "operate")[0])):
            for method, path in ARCHIVE:
                assert s.change(c, method, path, headers=headers).status_code == 403


def test_invalid_scope(site):
    s = site()
    with TestClient(s.app) as c:
        s.login(c)
        value, _ = issue(s, c)
        path = s.cfg.api_keys_path
        for bad in ("admin", ["archive", "view"], None):
            data = secretstore.read_json(path)
            data["keys"][0]["scope"] = bad
            secretstore.write_json(path, data)
            assert c.get("/api/keys").status_code == 200
            assert c.get("/p/chzzk/api/channels", headers=auth(value)).status_code == 401
        assert not s.seen


def test_no_archive_outside_hub(tmp_path):
    store = apikeys.KeyStore(tmp_path / "keys")
    with pytest.raises(apikeys.ApiKeyError):
        store.create("a", "archive", "none")


def test_extras_declaration_and_legacy(site):
    s = site()
    with TestClient(s.app) as c:
        s.login(c)
        body = dict(name="x", scope="view", chat_read=True)
        assert s.change(c, "POST", "/api/keys", json=body).status_code == 400
        assert s.report(c, "chzzk", key_extras=["chat_read", "notes"]).status_code == 200
        s.store.choose("chzzk", True)
        value, row = issue(s, c, "view", True)
        assert row["chat_read"] and row["extras"] == ["chat_read"]
        path = s.cfg.api_keys_path
        data = secretstore.read_json(path)
        item = data["keys"][0]
        assert "chat_read" not in item and item.pop("extras") == ["chat_read"]
        item["chat_read"] = True
        secretstore.write_json(path, data)
        assert c.get("/api/keys").json()["keys"][0]["chat_read"]
        assert c.get("/p/chzzk/", headers=auth(value)).json()["identity"]["key_extras"] == ["chat_read"]
        update = "/api/keys/" + row["id"]
        for extra in ("unknown", "chat_read", "notes"):
            bad = dict(name="a", scope="archive", extras=[extra])
            assert s.change(c, "POST", "/api/keys", json=bad).status_code == 400
        assert s.change(c, "PUT", update, json={"extras": ["unknown"]}).status_code == 400
        assert s.change(c, "PUT", update, json={"extras": ["notes", "chat_read"]}).status_code == 200
        assert s.change(c, "PUT", update, json={"chat_read": False}).status_code == 200
        assert c.get("/p/chzzk/", headers=auth(value)).json()["identity"]["key_extras"] == ["notes"]
        assert secretstore.read_json(path)["keys"][0]["extras"] == ["notes"]
        assert "chat_read" not in secretstore.read_json(path)["keys"][0]


def old(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"movie")
    os.utime(path, (1, 1))
    return path


@pytest.fixture
def archive(site, tmp_path):
    s = site()
    root = s.cfg.record_root
    local = root / "old"
    local.mkdir(parents=True)
    s.store.set_settings({"fm_roots": [str(local)], "fm_trash": False})
    owner = Owner(tmp_path, root, "chzzk")
    locks = []
    s.ctx.desk = filedesk.FileDesk(s.cfg, s.store, s.receiver, locks=locks.copy, pause=lambda _: None)
    app = HubApp(s.receiver, webapp.create_app(s.ctx))
    queries = []

    def send(platform, path, data):
        if platform != owner.name:
            raise link.LinkError("stale")
        if path == link.FILE_PATH:
            return owner.send(link.FILE_CHANGE.read(data))
        from live_recorder.instance.archive import page

        assert path == link.ARCHIVE_PATH
        queries.append(link.ARCHIVE_QUERY.read(data))
        return page(owner.service, dict(data, limit=1), {}, False)

    s.receiver.send = send
    try:
        with TestClient(app) as c:
            s.login(c)
            headers = auth(issue(s, c, "archive")[0])
            yield SimpleNamespace(s=s, c=c, headers=headers, local=local, owner=owner, folder=owner.folder / "가",
                                  locks=locks, queries=queries)
    finally:
        owner.service.close()
        owner.journal.close()


def listing(a):
    response = a.c.get("/api/archive/candidates", headers=a.headers)
    assert response.status_code == 200
    return response.json()


def test_pages_and_locks(archive):
    a = archive
    first = old(a.folder / "[2001-02-03 14h] x.MP4")
    second = old(a.folder / "[020304_012345] b.ts")
    third = old(a.local / "다운로드.mp4")
    for name in (".work/a.mp4", ".a.ts", "a.mkv", "x.part", "x.part.mp4", "a.RAW.ts", "b.remux.mp4", "a\nb.ts"):
        old(a.folder / name)
    (a.folder / "recent.mp4").touch()
    (a.folder / "link.ts").symlink_to(second)
    (a.folder / "outside").symlink_to(a.local)
    os.mkfifo(a.folder / "pipe.ts")
    a.locks.append(third)
    with guard.reserve() as hold:
        hold.hold(second)
        result = listing(a)
    assert result["platforms"] == {"chzzk": "no", "cime": "unknown"}
    assert result["recording"] == "unknown" and result["errors"] == {"cime": "stale"}
    assert len(a.queries) == 2 and a.queries[1]["cursor"]
    rows = result["items"]
    assert len(rows) == len({x["id"] for x in rows}) == 3
    y, x, z = rows
    assert x["path"] == "chzzk/가/" + first.name and x["date"] == "2001-02-03"
    assert x["stamp"] == dict(dev=first.stat().st_dev, ino=first.stat().st_ino, size=5, mtime_ns=1000000000)
    assert y["date"] == "2002-03-04" and y["locked"] and not x["locked"]
    assert z["platform"] == "hub" and z["channel"] == "unknown" and z["locked"]
    assert z["path"] == str(third)


def test_listing_errors(archive, monkeypatch):
    a = archive
    old(a.folder / "a.ts")
    old(a.local / "b.ts")
    with monkeypatch.context() as patch:
        patch.setattr(a.owner.service.fm, "_walk", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            a.s.receiver.send("chzzk", link.ARCHIVE_PATH, {"limit": 1})
    monkeypatch.setattr(a.s.ctx.desk.local, "_walk", Mock(side_effect=PermissionError))
    response = a.c.get("/api/archive/candidates", headers=a.headers)
    assert response.status_code == 200
    body = response.json()
    assert body["errors"].get("hub") == "folder"
    assert str(a.local) not in json.dumps(body["errors"])
    assert not [x for x in body["items"] if x["platform"] == "hub"]


def test_hub_folder_partial_failure_and_delete(archive, tmp_path):
    """추가 폴더 둘 가운데 하나가 사라지거나 링크로 바뀌어도 정상 폴더의 후보와 삭제는 동작한다."""
    a = archive
    second = a.s.cfg.record_root / "old2"
    second.mkdir(parents=True)
    a.s.store.set_settings({"fm_roots": [str(a.local), str(second)], "fm_trash": False})
    good = old(a.local / "keep.mp4")
    other = old(second / "other.mp4")
    rows = listing(a)["items"]
    assert sorted(x["path"] for x in rows) == sorted([str(good), str(other)])
    other_id = next(x["id"] for x in rows if x["path"] == str(other))
    good_id = next(x["id"] for x in rows if x["path"] == str(good))

    # 1) 폴더 하나를 옮겨 없애면 정상 폴더만 나오고 errors["hub"] == "folder"
    moved = tmp_path / "moved_old2"
    second.rename(moved)
    body = listing(a)
    assert body["errors"].get("hub") == "folder"
    assert str(second) not in json.dumps(body["errors"])
    assert [x["path"] for x in body["items"]] == [str(good)]
    assert delete(a, other_id).json()["results"][0]["reason"] == "not_owner"
    assert (moved / "other.mp4").exists()

    # 2) 없어진 폴더 자리를 링크로 바꿔도 따라가지 않고 정상 폴더는 삭제된다
    second.symlink_to(moved)
    body = listing(a)
    assert body["errors"].get("hub") == "folder"
    assert str(second) not in json.dumps(body["errors"])
    assert [x["path"] for x in body["items"]] == [str(good)]
    assert delete(a, good_id).json()["results"][0]["ok"]
    assert not good.exists()
    assert (moved / "other.mp4").exists()


def test_undecodable_names_do_not_hide_the_rest(archive):
    """UTF-8이 아닌 이름은 접점과 허브 DB에 실을 수 없다. 그 항목만 빼고 나머지 후보는 그대로 나온다."""
    a = archive
    for folder in (a.folder, a.local):
        old(folder / "good.ts")
        old(folder / os.fsdecode(b"bad-\xff.ts"))
        old(folder / os.fsdecode(b"dir-\xff") / "in.ts")
    result = listing(a)
    assert "chzzk" not in result["errors"]
    assert [x["path"] for x in result["items"]] == ["chzzk/가/good.ts", str(a.local / "good.ts")]


def test_changing_pages_and_activity(archive):
    a = archive
    first = old(a.folder / "a.ts")
    old(a.folder / "b.ts")
    send = a.s.receiver.send

    def change(platform, path, data):
        result = send(platform, path, data)
        if not data.get("cursor"):
            first.unlink()
            old(a.folder / "0.ts")
        return dict(result, recording="yes")

    a.s.receiver.send = change
    result = listing(a)
    assert result["recording"] == "yes"
    assert [x["path"] for x in result["items"]] == ["chzzk/가/a.ts", "chzzk/가/b.ts"]

    def fail(platform, path, data):
        if data.get("cursor"):
            raise link.LinkError("transport")
        return send(platform, path, data)

    a.s.receiver.send = fail
    result = listing(a)
    assert result["items"] == [] and result["errors"]["chzzk"] == "transport"


def test_record_metadata(archive, tmp_path):
    from conftest import CHANNEL
    from live_recorder.core import store

    a = archive
    db = store.Store(tmp_path / "metadata.sqlite3", a.s.cfg.record_root)
    try:
        db.add_channel(CHANNEL, "시험", output_dir="chzzk/가")
        path = old(a.folder / "a.ts")
        db.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=store.now_iso(),
                          finalize_status="done", output_path=str(path))
        assert db.archive_records("chzzk")[path] == ("recording", "시험")
    finally:
        db.close()


def delete(a, *ids):
    return a.c.post("/api/archive/delete", headers=a.headers, json={"ids": list(ids)})


def test_delete_retry_and_audit(archive, caplog):
    a = archive
    one = old(a.folder / "private.ts")
    two = old(a.local / "other.mp4")
    rows = listing(a)["items"]
    ids = [row["id"] for row in rows]
    a.owner.lose = 1
    with caplog.at_level("INFO"):
        results = delete(a, *ids, ids[0]).json()["results"]
        assert results[0] == results[2] and all(x["ok"] and x["mode"] == "permanent" for x in results)
        assert delete(a, *ids).json()["results"] == results[:2]
    assert not one.exists() and not two.exists()
    assert len(a.owner.bodies) == 2 and a.owner.bodies[0] == a.owner.bodies[1]
    body = a.owner.bodies[0]
    assert body["actor"] == "archive" and body["expected"] == rows[0]["stamp"] and body["request_id"] == ids[0]
    lines = [r for r in caplog.records if getattr(r, "event", "") == "archive_deleted"]
    assert [r.platform for r in lines] == ["chzzk", "hub"]
    for line, ident in zip(lines, ids):
        assert ident in line.message and "시험 archive" in line.message
        assert "private" not in line.message and "other.mp4" not in line.message


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("change", ["replace", "changed", "link", "parent", "locked", "was_locked"])
def test_no_delete(archive, local, change):
    a = archive
    path = old((a.local if local else a.folder) / "sub" / "v.mp4")
    if change == "was_locked":
        a.locks.append(path)
    row, = listing(a)["items"]
    a.locks.clear()
    if change == "replace":
        old(path.with_suffix(".new")).replace(path)
    elif change == "changed":
        path.write_bytes(b"updated")
    elif change == "link":
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
    elif change == "parent":
        path.parent.rename(path.parent.with_name("other"))
        path.parent.symlink_to(path.parent.with_name("other"))
    elif change == "locked":
        (a.locks if local else a.owner.active).append(path)
    result, = delete(a, row["id"]).json()["results"]
    assert not result["ok"] and result["reason"] and path.exists()
    if "locked" in change:
        assert result["reason"] == "in_use"
    if change in ("changed", "replace"):
        assert result["reason"] == "changed"
    assert delete(a, row["id"]).json()["results"] == [result]


def test_trash_and_settings(archive):
    a = archive
    src = old(a.folder / "v.mp4")
    local = old(a.local / "w.ts")
    a.s.store.set_settings({"fm_trash": True})
    x, y = listing(a)["items"]
    first, second = delete(a, x["id"], y["id"]).json()["results"]
    assert first["ok"] and first["mode"] == "permanent" and not src.exists()
    assert second["ok"] and second["mode"] == "permanent" and not local.exists()
    assert not (a.owner.folder / ".trash").exists() and not (a.local / ".trash").exists()
    assert (a.owner.folder / ".recorder-trash-pending").is_dir() and not list((a.owner.folder / ".recorder-trash-pending").iterdir())
    assert (a.local / ".recorder-trash-pending").is_dir() and not list((a.local / ".recorder-trash-pending").iterdir())
    a.owner.settings.fm_trash = True
    src2 = old(a.folder / "v2.mp4")
    local2 = old(a.local / "w2.ts")
    x2, y2 = listing(a)["items"]
    done1, done2 = delete(a, x2["id"], y2["id"]).json()["results"]
    assert done1["ok"] and done1["mode"] == "permanent" and not src2.exists()
    assert done2["ok"] and done2["mode"] == "permanent" and not local2.exists()
    assert not (a.owner.folder / ".trash").exists() and not (a.local / ".trash").exists()


def test_delete_input_expiry_and_limit(archive, monkeypatch):
    from live_recorder.hub import archive as api

    a = archive
    src = old(a.folder / "a.mp4")
    second = old(a.local / "b.mp4")
    x, y = listing(a)["items"]
    for bad in ({"path": str(src)}, {"ids": [x["id"]], "path": str(src)}, {"ids": [str(src)]}, {"ids": []}):
        assert a.c.post("/api/archive/delete", headers=a.headers, json=bad).status_code == 422
    assert delete(a, "missing").json()["results"][0]["reason"] == "unknown"
    monkeypatch.setattr(api, "HOURLY", 1)
    response = delete(a, x["id"], y["id"])
    assert response.status_code == 429 and response.headers["retry-after"]
    assert src.exists() and second.exists()
    a.owner.refuse.append(link.LinkError("stale", unsent=True))
    assert delete(a, x["id"]).json()["results"][0]["reason"] == "stale"
    assert delete(a, y["id"]).status_code == 429
    assert src.exists() and second.exists()
    monkeypatch.setattr(api, "now", lambda: y["expires_at"])
    assert delete(a, y["id"]).json()["results"][0]["reason"] == "expired"
    assert second.exists()


def test_delete_after_restart(archive):
    from live_recorder.hub.store import HubStore

    a = archive
    path = old(a.local / "b.mp4")
    row, = listing(a)["items"]
    with_store = HubStore(a.s.cfg.hub_db_path)
    try:
        a.s.ctx.desk.store = with_store
        answer = delete(a, row["id"]).json()["results"]
        assert answer[0]["ok"] and not path.exists()
        a.s.ctx.desk.store = a.s.store
        old(path)
        assert delete(a, row["id"]).json()["results"] == answer and path.exists()
    finally:
        with_store.close()


def test_page_outside_the_owner_or_going_back_is_refused(archive):
    """플랫폼의 답이 남의 폴더를 가리키거나 앞으로 되돌아가면 그 플랫폼의 목록을 통째로 버린다."""
    a = archive
    old(a.folder / "a.ts")
    old(a.folder / "b.ts")
    send = a.s.receiver.send
    for bad in ("cime/가/x.ts", "chzzk/가/0.ts"):
        def twist(platform, path, data):
            result = send(platform, path, data)
            if data.get("cursor"):
                result["items"][0]["path"] = bad
                result["cursor"] = None
            return result

        a.s.receiver.send = twist
        result = listing(a)
        assert result["items"] == [] and result["errors"]["chzzk"] == "path", bad


def test_last_report_of_activity_counts(archive):
    a = archive
    assert listing(a)["platforms"]["chzzk"] == "no"
    assert a.s.report(a.c, "chzzk", activity_count=1).status_code == 200
    assert listing(a)["platforms"]["chzzk"] == "yes"


def test_locked_at_the_hub_after_listing_is_not_sent(archive):
    a = archive
    path = old(a.folder / "a.ts")
    row, = listing(a)["items"]
    a.locks.append(path)
    assert delete(a, row["id"]).json()["results"][0]["reason"] == "in_use"
    assert path.exists() and not a.owner.bodies


def test_uncertain_answers_are_not_reported_as_not_done(archive):
    """한 번이라도 보낸 뒤에는 응답 없음을 "안 함"으로 적지 않는다. 남의 답과 "실행 중"은 결과가 아니다."""
    a = archive
    for name in ("a.ts", "b.ts", "c.ts"):
        old(a.folder / name)
    x, y, z = listing(a)["items"]
    a.owner.refuse += [link.LinkError("transport"), link.LinkError("stale", unsent=True), link.LinkError("transport", unsent=True)]
    assert delete(a, x["id"]).json()["results"][0]["reason"] == "unknown"
    send = a.s.receiver.send

    def other(platform, path, data):
        return dict(send(platform, path, data), request_id="other")

    a.s.receiver.send = other
    assert delete(a, y["id"]).json()["results"][0]["reason"] == "unknown"
    seen = []

    def busy(platform, path, data):
        seen.append(data)
        if len(seen) == 1:
            return link.FILE_CHANGE_RESULT.build(request_id=data["request_id"], ok=False, reason="busy")
        return send(platform, path, data)

    a.s.receiver.send = busy
    assert delete(a, z["id"]).json()["results"][0]["ok"] and seen[0] == seen[1]


@pytest.mark.parametrize("case", ["first", "resumed", "lost", "version", "http"])
def test_archive_unsent_only_before_first_attempt(archive, case):
    a = archive
    path = old(a.folder / "a.ts")
    ident = listing(a)["items"][0]["id"]
    if case == "resumed":
        a.s.store.prepare_archive([ident], time.time(), 1000)
    errors = {"lost": "transport", "version": "link_version", "http": "http_reply"}
    if case in errors:
        a.owner.refuse.append(link.LinkError(errors[case]))
    a.owner.refuse.append(link.LinkError("transport", unsent=True))
    result = delete(a, ident).json()["results"][0]
    if case == "first":
        assert result["reason"] == "unsent" and not result["ok"] and path.exists()
        assert len(a.owner.bodies) == 1
        assert delete(a, ident).json()["results"][0] == result
        assert delete(a, listing(a)["items"][0]["id"]).json()["results"][0]["ok"]
    else:
        assert result["ok"] and not path.exists()
        assert len(a.owner.bodies) == (2 if case == "resumed" else 3)
        assert all(body == a.owner.bodies[0] for body in a.owner.bodies)


def test_interrupted_delete_keeps_its_first_request(archive, monkeypatch):
    """결과를 적기 전에 멈췄으면 플랫폼에는 처음 방식 그대로 다시 묻고, 허브 폴더의 새 파일은 건드리지 않는다."""
    a = archive
    old(a.folder / "a.ts")
    local = old(a.local / "b.ts")
    x, y = listing(a)["items"]

    class Crash(Exception):
        pass

    def crash(*_):
        raise Crash

    for row in (x, y):
        with monkeypatch.context() as patch:
            patch.setattr(a.s.store, "finish_archive", crash)
            with pytest.raises(Crash):
                delete(a, row["id"])
    assert not local.exists()
    # 같은 식별값의 파일이 그 자리에 다시 있어도(복원) 결과를 모르는 요청으로는 지우지 않는다
    st = old(local).stat()
    with a.s.store._tx():
        item = json.loads(a.s.store._db.execute("SELECT item FROM archive_candidates WHERE id=?", (y["id"],)).fetchone()[0])
        item["stamp"] = dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
        a.s.store._db.execute("UPDATE archive_candidates SET item=? WHERE id=?", (json.dumps(item), y["id"]))
    a.s.store.set_settings({"fm_trash": True})
    a.owner.settings.fm_trash = True
    first, second = delete(a, x["id"], y["id"]).json()["results"]
    assert first["ok"] and first["mode"] == "permanent" and a.owner.bodies[0] == a.owner.bodies[1]
    assert not (a.owner.folder / ".trash").exists()
    assert second["reason"] == "unknown" and local.exists()


def test_unfinished_legacy_trash_attempt_never_becomes_permanent(archive):
    """이전 판에서 trash로 적힌 채 끝나지 않은 번호는 재요청해도 영구 삭제로 바뀌지 않는다."""
    from live_recorder.hub import archive as api

    a = archive
    p_trash = old(a.folder / "a_trash.ts")
    p_refuse = old(a.folder / "b_refuse.ts")
    p_done = old(a.folder / "c_done.ts")
    h_item = old(a.local / "d_hub.ts")
    rows = {row["path"]: row for row in listing(a)["items"]}
    r_trash = rows["chzzk/가/a_trash.ts"]
    r_refuse = rows["chzzk/가/b_refuse.ts"]
    r_done = rows["chzzk/가/c_done.ts"]
    r_hub = rows[str(h_item)]

    # 플랫폼에는 이미 trash로 끝난 뒤 허브가 결과를 못 적은 경우를 만든다
    a.owner.settings.fm_trash = True
    done_reply = a.owner.send(link.FILE_CHANGE.build(
        actor="archive", op="delete", request_id=r_done["id"], path=r_done["path"],
        expected=r_done["stamp"], delete_mode="trash"))
    assert done_reply["ok"] and not p_done.exists() and (a.owner.folder / ".trash" / "c_done.ts").exists()
    a.owner.bodies.clear()

    # 이전 판이 archive_attempts.mode='trash'만 적고 결과 없이 끝난 상태를 심는다
    now_ts = time.time()
    with a.s.store._tx():
        a.s.store._db.executemany(
            "INSERT INTO archive_attempts(id, started, mode) VALUES(?,?,?)",
            [(r["id"], now_ts, "trash") for r in (r_trash, r_refuse, r_done, r_hub)],
        )

    # 1) 허브 폴더: 끊긴 작업은 unknown, 원본 유지(휴지통 설정이 켜져 있어도 trash 직접 실행은 거부)
    a.s.store.set_settings({"fm_trash": True})
    res_hub, = delete(a, r_hub["id"]).json()["results"]
    assert not res_hub["ok"] and res_hub["mode"] == "trash" and res_hub["reason"] == "unknown"
    assert h_item.exists() and not (a.local / ".trash").exists()
    assert api.local_delete(a.s.ctx.desk, r_hub, "trash") == "refused" and h_item.exists()

    # 2) 플랫폼(fm_trash=True, 미실행): trash 그대로 보내 휴지통으로 옮긴다(영구 삭제 아님)
    res_trash, = delete(a, r_trash["id"]).json()["results"]
    assert res_trash["ok"] and res_trash["mode"] == "trash"
    assert not p_trash.exists() and (a.owner.folder / ".trash" / "a_trash.ts").exists()
    assert a.owner.bodies[-1]["delete_mode"] == "trash"

    # 3) 플랫폼(fm_trash=False, 미실행): trash 그대로 보내 거부, 원본 유지
    a.owner.settings.fm_trash = False
    res_refuse, = delete(a, r_refuse["id"]).json()["results"]
    assert not res_refuse["ok"] and res_refuse["mode"] == "trash" and res_refuse["reason"] == "refused"
    assert p_refuse.exists() and a.owner.bodies[-1]["delete_mode"] == "trash"

    # 4) 플랫폼(fm_trash=False, 이미 trash로 완료됨): 같은 본문 재조회로 충돌 없이 기존 성공을 돌려준다
    res_done, = delete(a, r_done["id"]).json()["results"]
    assert res_done["ok"] and res_done["mode"] == "trash"
    assert (a.owner.folder / ".trash" / "c_done.ts").exists()
    assert a.owner.bodies[-1]["delete_mode"] == "trash"


def test_trash_toggle_while_deleting_still_deletes_permanently(archive, monkeypatch):
    a = archive
    local = old(a.local / "b.ts")
    row, = listing(a)["items"]
    prepare = a.s.store.prepare_archive

    def change(*args):
        jobs = prepare(*args)
        a.s.store.set_settings({"fm_trash": True})
        return jobs

    monkeypatch.setattr(a.s.store, "prepare_archive", change)
    result, = delete(a, row["id"]).json()["results"]
    assert result["ok"] and result["mode"] == "permanent" and not local.exists()
    assert not (a.local / ".trash").exists()


def test_new_listing_keeps_the_earlier_numbers(archive):
    a = archive
    path = old(a.local / "b.ts")
    row, = listing(a)["items"]
    listing(a)
    assert delete(a, row["id"]).json()["results"][0]["ok"] and not path.exists()


def test_archive_key_has_a_rate_limit(archive):
    a = archive
    codes = [a.c.get("/api/archive/candidates", headers=a.headers).status_code for _ in range(400)]
    assert codes[0] == 200 and 429 in codes


def test_extras_need_a_platform_that_is_answering(site):
    s = site()
    with TestClient(s.app) as c:
        s.login(c)
        assert s.report(c, "chzzk", key_extras=["chat_read"]).status_code == 200
        assert c.get("/api/keys").json()["extras"] == ["chat_read"]
        later = s.receiver.monotonic() + 3600
        s.receiver.monotonic = lambda: later
        assert c.get("/api/keys").json()["extras"] == []


def test_archive_key_with_extras_in_the_file_is_refused(archive):
    a = archive
    path = a.s.cfg.api_keys_path
    data = secretstore.read_json(path)
    data["keys"][0]["extras"] = ["chat_read"]
    secretstore.write_json(path, data)
    assert a.c.get("/api/archive/candidates", headers=a.headers).status_code == 401


def test_unfinished_session_is_reported_as_recording(archive):
    from live_recorder.instance import archive as platform

    a = archive
    handlers, work = {}, []
    a.owner.service.store = Mock(archive_records=lambda _: {}, list_channels=list, open_sessions=list, unfinalized_sessions=lambda: work)
    client = Mock(extensions=None)
    client.web_endpoint.return_value.register = handlers.__setitem__
    platform.attach(client, a.owner.service)
    ask = handlers[link.ARCHIVE_QUERY.name]
    assert ask("chzzk", {"limit": 5})["recording"] == "no"
    work.append(1)
    assert ask("chzzk", {"limit": 5})["recording"] == "yes"


def test_platform_without_a_folder_is_empty(archive):
    """플랫폼 폴더가 아직 없으면 빈 목록이고, 녹화 뿌리가 없으면 오류다."""
    from live_recorder.instance import archive as platform

    service = archive.owner.service
    handlers, work = {}, []
    service.store = Mock(archive_records=lambda _: {}, list_channels=list, open_sessions=lambda: work, unfinalized_sessions=list)
    client = Mock(extensions=None)
    client.web_endpoint.return_value.register = handlers.__setitem__
    platform.attach(client, service)
    ask = lambda: handlers[link.ARCHIVE_QUERY.name]("chzzk", {"limit": 5})
    folder, root = service.root / "chzzk", service.root
    folder.rename(root / "옮김")
    assert link.ARCHIVE_PAGE.read(ask()) == {"items": [], "recording": "no"}
    work.append(1)
    assert ask()["recording"] == "yes"
    root.rename(root.with_name("사라짐"))
    try:
        with pytest.raises((OSError, ValueError)):
            ask()
    finally:
        root.with_name("사라짐").rename(root)


def test_folder_is_the_channel_directory(archive, tmp_path):
    """옮길 곳을 정할 수 있는 파일에만 채널 저장 폴더를 싣는다."""
    from conftest import CHANNEL
    from live_recorder.core import store
    from live_recorder.instance import archive as platform

    a = archive
    base = a.folder.parent
    db = store.Store(tmp_path / "folders.sqlite3", a.s.cfg.record_root)
    try:
        db.add_channel(CHANNEL, "시험", output_dir="chzzk/가")
        db.add_channel("b" * 32, "깊은 폴더", output_dir="chzzk/나/다")
        a.owner.service.store = db
        moved = old(base / "옛 이름" / "recorded.ts")   # 채널 저장 폴더를 바꾸기 전의 녹화
        deep = old(base / "나" / "다" / "deep.ts")
        for name, path in ((CHANNEL, moved), ("b" * 32, deep)):
            db.create_session(channel_id=name, title="시험", live_id="l", ended_at=store.now_iso(),
                              finalize_status="done", output_path=str(path))
        old(a.folder / "converted.mp4")                  # 기록이 없는 파일
        got = {n: old(base / "받은 파일" / f"{n}.mp4") for n in ("known", "other", "none")}
        old(base / "받은 파일" / "manual.mp4")
        old(base / "loose.ts")
        ext = Mock(archive_downloads=lambda _: {got["known"]: (CHANNEL, "시험"), got["other"]: ("c" * 32, "시험"),
                                                got["none"]: ("", "unknown")})
        handlers = {}
        client = Mock(extensions=Mock(active=[ext]))
        client.web_endpoint.return_value.register = handlers.__setitem__
        platform.attach(client, a.owner.service)
        page = link.ARCHIVE_PAGE.read(handlers[link.ARCHIVE_QUERY.name]("chzzk", {"limit": 50}))
        assert {row["path"]: row["folder"] for row in page["items"]} == {
            "chzzk/가/converted.mp4": "chzzk/가", "chzzk/옛 이름/recorded.ts": "chzzk/옛 이름",
            "chzzk/받은 파일/known.mp4": "chzzk/가", "chzzk/받은 파일/other.mp4": "", "chzzk/받은 파일/none.mp4": "",
            "chzzk/받은 파일/manual.mp4": "", "chzzk/나/다/deep.ts": "", "chzzk/loose.ts": ""}
    finally:
        a.owner.service.store = None
        db.close()


def test_hub_files_have_no_folder(archive):
    old(archive.local / "a.ts")
    assert [row["folder"] for row in listing(archive)["items"]] == [""]


def test_recording_state_asks_no_platform(archive):
    """가진 보고만으로 답하고, 응답이 없는 플랫폼은 모름이다."""
    a = archive
    ask = lambda: a.c.get("/api/archive/recording", headers=a.headers).json()   # noqa: E731
    assert ask() == {"recording": "no", "platforms": {"chzzk": "no", "cime": "no"}}   # 켠 적도 보고한 적도 없다
    assert a.s.report(a.c, "chzzk", activity_count=1).status_code == 200
    assert ask() == {"recording": "yes", "platforms": {"chzzk": "yes", "cime": "no"}}
    assert a.s.report(a.c, "chzzk", seq=2, activity_count=1, unfinished=1).status_code == 200
    assert ask()["recording"] == "yes"
    assert a.s.report(a.c, "cime").status_code == 200                  # 수를 알리지 않은 보고
    assert a.s.report(a.c, "chzzk", seq=3, activity_count=0).status_code == 200
    assert ask() == {"recording": "unknown", "platforms": {"chzzk": "no", "cime": "unknown"}}
    assert a.queries == []


def test_history_distinguishes_archive(archive, tmp_path):
    from conftest import CHANNEL
    from live_recorder.core import store

    a = archive
    db = store.Store(tmp_path / "history.sqlite3", a.s.cfg.record_root)
    try:
        db.add_channel(CHANNEL, "시험", output_dir="chzzk/가")
        a.owner.service.bind(db)
        path = old(a.folder / "video.ts")
        merged = old(a.folder / "merged.ts")
        sid = db.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=store.now_iso(),
                                finalize_status="done", output_path=str(path))
        mid = db.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="l", session_ids=[],
                              output_path=str(merged), fragment_dir="parts", status="done")
        rows = listing(a)["items"]
        assert all(x["ok"] for x in delete(a, *(r["id"] for r in rows)).json()["results"])
        from live_recorder.recording.maintenance import MaintenanceRunner

        MaintenanceRunner(a.s.cfg, db).check_missing_records()
        for row in (db.get_session(sid), db.get_merge(mid)):
            assert row["archived_at"] and not row["file_missing_at"] and not row["deleted_in_app_at"]
        assert db.missing_records() == {"sessions": 0, "merges": 0, "total": 0}
        assert db.archive_records("chzzk") == {}   # 이미 옮긴 기록의 이름을 새로 생긴 파일에 붙이지 않는다
        old(merged)
        MaintenanceRunner(a.s.cfg, db).check_missing_records()
        assert not db.get_merge(mid)["archived_at"] and db.get_session(sid)["archived_at"]
        old(path)
        db.handle_file_change("delete", str(path))
        assert db.get_session(sid)["deleted_in_app_at"] and not db.get_session(sid)["archived_at"]
    finally:
        db.close()


def test_notify_queue_and_limits(site, monkeypatch):
    from live_recorder.core import telegram

    s = site()
    monkeypatch.setattr(s.ctx.notifier, "start", lambda: None)
    ready = False
    monkeypatch.setattr(telegram, "is_configured", lambda _: ready)
    with TestClient(s.app) as c:
        s.login(c)
        headers = auth(issue(s, c, "archive")[0])

        def notify(text, **extra):
            reply = c.post("/api/archive/notify", json=dict(text=text, **extra), headers=headers)
            assert "bot_token" not in reply.text and "chat_id" not in reply.text
            return reply

        for invalid in ("", "  ", "가" * 2001, 1):
            assert notify(invalid).status_code == 422
        assert notify("글", title="제목").status_code == 422
        assert notify("글").json() == {"queued": False, "reason": "disabled"}
        s.store.set_settings({"notify_enabled": True})
        assert notify("글").json() == {"queued": False, "reason": "missing_secret"}
        ready = True
        for _ in range(5):
            assert notify("보관 완료").json() == {"queued": True, "reason": "queued"}
        other = auth(issue(s, c, "archive")[0])
        headers = other
        limited = notify("하나 더")
        assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
        row, _ = s.store.next_due_notice(time.time())
        assert row.text == "보관 완료" and row.markup is None
        assert 0 < row.expires_at - time.time() <= telegram.NORMAL_TTL   # 늦은 알림은 보내지 않는다


def test_download_metadata(tmp_path):
    from live_recorder.downloads import extension, store

    cfg = SimpleNamespace(instance_dir=tmp_path, platform="chzzk")
    folder, name, lock = store.location(cfg)
    ctx = SimpleNamespace(cfg=cfg, settings=dict, core_settings=lambda: SimpleNamespace(finalize_low_priority=False),
                          service=SimpleNamespace(root_for=lambda settings: tmp_path / "files"))
    db = store.Store(folder, db_name=name, lock_name=lock)
    try:
        with db.db:
            db.db.executemany("INSERT INTO downloads(video,quality,title,filename,completed_at) VALUES(?,?,?,?,?)",
                              [("one", "q", "x", "1.ts", "a"), ("two", "q", "y", "2.ts", "b")])
            db.db.execute("INSERT INTO catalog_videos(channel,video,title,video_type,adult) VALUES('chan','one','x','v',0)")
            db.db.execute("INSERT INTO replay_channels(channel,name,added_at) VALUES('chan','채널','a')")
        assert extension.EXTENSION.archive_downloads(ctx) == {
            tmp_path / "files" / "1.ts": ("chan", "채널"), tmp_path / "files" / "2.ts": ("", "unknown")}
    finally:
        db.close()


def test_archive_env_options_and_warnings(archive, monkeypatch, caplog):
    """시간당 삭제 한도·후보 TTL·허용 CIDR 선택 옵션과 처음 보는 주소·미확정 삭제 경고를 확인한다."""
    from live_recorder.hub import archive as api

    a = archive
    f1 = old(a.folder / "one.ts")
    f2 = old(a.local / "two.mp4")

    # 1) LIVE_RECORDER_ARCHIVE_CANDIDATE_TTL
    clock = [1000.0]
    monkeypatch.setattr(api, "now", lambda: clock[0])
    monkeypatch.setenv("LIVE_RECORDER_ARCHIVE_CANDIDATE_TTL", "60")
    rows = listing(a)["items"]
    assert len(rows) == 2
    assert all(row["expires_at"] == 1060.0 for row in rows)
    x, y = rows

    # 2) LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT
    monkeypatch.setenv("LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT", "1")
    r_lim = delete(a, x["id"], y["id"])
    assert r_lim.status_code == 429 and r_lim.headers["retry-after"] == "3600"
    assert f1.exists() and f2.exists()

    # 첫 삭제는 허용되고, ttl이 짧아도 archive_attempts는 최소 하루 보관되어 시간당 한도를 유지한다
    assert delete(a, x["id"]).json()["results"][0]["ok"]
    clock[0] = 1060.0
    assert delete(a, y["id"]).json()["results"][0]["reason"] == "expired"
    # 후보 TTL이 지난 뒤에는 새 목록을 받아도 이전 시도가 지워지지 않는다
    clock[0] = 1200.0
    rows2 = listing(a)["items"]
    assert len(rows2) == 1
    assert delete(a, rows2[0]["id"]).status_code == 429

    # 잘못된 정수는 기본값(HOURLY)으로 되돌리고 경고한다
    monkeypatch.setenv("LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT", "not-an-int")
    assert delete(a, rows2[0]["id"]).json()["results"][0]["ok"]

    # 3) LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS 및 archive_client_seen(1회)
    monkeypatch.setenv("LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS", "10.1.0.0/16, 2001:db8::/32")
    c_ok = TestClient(a.c.app, client=("10.1.2.3", 50000))
    c_mapped = TestClient(a.c.app, client=("::ffff:10.1.2.3", 50000))
    c_ok2 = TestClient(a.c.app, client=("10.1.2.4", 50000))
    c_bad = TestClient(a.c.app, client=("192.0.2.5", 50000))
    caplog.clear()
    with caplog.at_level("INFO"):
        assert c_ok.get("/api/archive/recording", headers=a.headers).status_code == 200
        assert c_ok.get("/api/archive/recording", headers=a.headers).status_code == 200
        assert c_mapped.get("/api/archive/recording", headers=a.headers).status_code == 200
        assert c_ok2.get("/api/archive/recording", headers=a.headers).status_code == 200
        for method, path, kwargs in (
            ("GET", "/api/archive/recording", {}),
            ("GET", "/api/archive/candidates", {}),
            ("POST", "/api/archive/delete", {"json": {"ids": ["missing"]}}),
            ("POST", "/api/archive/notify", {"json": {"text": "x"}}),
        ):
            assert c_bad.request(method, path, headers=a.headers, **kwargs).status_code == 403
    seen_records = [r for r in caplog.records if getattr(r, "event", "") == "archive_client_seen"]
    assert [r.client for r in seen_records] == ["10.1.2.3", "::ffff:10.1.2.3", "10.1.2.4"]

    # 잘못된 CIDR만 있으면 fail-closed로 403
    monkeypatch.setenv("LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS", "bad-cidr")
    assert c_ok.get("/api/archive/recording", headers=a.headers).status_code == 403

    # 4) archive_delete_unknown 경고 로그(없는 후보 ID 및 전송 결과 미확정)
    monkeypatch.delenv("LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS", raising=False)
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert delete(a, "missing").json()["results"][0]["reason"] == "unknown"
        f3 = old(a.folder / "three.ts")
        row3, = listing(a)["items"]
        a.owner.refuse += [link.LinkError("transport"), link.LinkError("transport", unsent=True), link.LinkError("transport", unsent=True)]
        assert delete(a, row3["id"]).json()["results"][0]["reason"] == "unknown"
    unk_records = [r for r in caplog.records if getattr(r, "event", "") == "archive_delete_unknown"]
    assert len(unk_records) == 2
    assert f3.name not in " ".join(r.message for r in unk_records)
