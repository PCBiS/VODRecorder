"""파일 변경 접점을 물린 web의 관문으로 받는다. 재기동은 앱을 다시 만들어 본다."""

import contextlib
import json
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from live_recorder import files, web
from live_recorder.core import link
from live_recorder.core import store as st
from live_recorder.core.pathguard import guard
from live_recorder.instance import file_change, state_link
from live_recorder.instance.link_journal import LinkJournal
from test_state_link import setup_link  # noqa: F401

CHANNEL = "1007346"


def stamp(path):
    s = path.lstat()
    return dict(dev=s.st_dev, ino=s.st_ino, size=s.st_size, mtime_ns=s.st_mtime_ns)


@pytest.fixture
def site(harness, setup_link, monkeypatch):  # noqa: F811
    hub, raw = setup_link()
    own = harness.cfg.record_root / hub.platform
    own.mkdir(exist_ok=True)
    hub.reply.update(fm_enabled=True, fm_trash=False)  # 파일 관리자 설정은 허브의 답을 따른다

    @contextlib.contextmanager
    def running(offered=True):
        monkeypatch.setenv(state_link.SECRET_ENV, raw)  # 기동할 때마다 환경에서 꺼내 지운다
        seen = len(hub.reports)
        api = web.create_app(harness.cfg)
        with TestClient(api) as app:
            for _ in range(250):
                if len(hub.reports) > seen and api.state.state_client.status is not None:
                    break
                time.sleep(0.02)
            assert ("file_change" in hub.reports[-1]["features"]) == offered

            def send(op, path, *, number=None, status=200, **fields):
                payload = link.FILE_CHANGE.build(request_id=number or uuid.uuid4().hex, op=op, path=path, **fields)
                body = json.dumps(payload).encode()
                ts, envelope = int(time.time()), uuid.uuid4().hex
                signature = link.sign(hub.secret, direction=link.HUB_TO_PLATFORM, platform=hub.platform, method="POST",
                                      path=link.FILE_PATH, ts=ts, request_id=envelope, body=body)
                response = app.post(link.FILE_PATH, content=body, headers={
                    link.HEADER_TIME: str(ts), link.HEADER_REQUEST: envelope, link.HEADER_VERSION: "1",
                    link.HEADER_PLATFORM: hub.platform, link.HEADER_SIGNATURE: signature,
                    "Content-Type": "application/json"})
                assert response.status_code == status
                return link.FILE_CHANGE_RESULT.read(response.json()) if status == 200 else None

            yield send, api

    return own, running


def record(store, path):
    if not store.get_channel(CHANNEL):
        store.add_channel(CHANNEL, "시험", platform="cime", auto_record=False)
    return store.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=st.now_iso(),
                                finalize_status="done", output_path=str(path), final_path=str(path))


def test_restart_keeps_reservation_and_records_once(harness, site):
    own, running = site
    src, old = own / "a", own / "old.mp4"
    src.write_bytes(b"source")
    old.write_bytes(b"old")
    reserve = dict(actor="reencode", dest="cime/b", reservation_id="one", expected=stamp(src))
    with running() as (send, api):
        store = api.state.engine.store
        first = record(store, old)
        assert send("reserve", "cime/a", number="reserve", **reserve)["ok"]
        deleted = send("delete", "cime/old.mp4", number="delete", actor="user", delete_mode="permanent")
        assert deleted["ok"] and not old.exists() and store.get_session(first)["deleted_in_app_at"]
        assert send("delete", "cime/old.mp4", number="delete", actor="user", delete_mode="permanent") == deleted
        assert send("delete", "cime/a", number="delete", actor="user", delete_mode="permanent")["reason"] == "conflict"
        assert send("delete", "other/a", actor="user", delete_mode="permanent")["reason"] == "not_owner"
        assert send("delete", "cime/a", actor="user", delete_mode="permanent")["reason"] == "in_use"
    assert not guard.paths() and src.exists()
    # 같은 경로를 쓴 새 기록이 생겼다. 하루 안에 끝난 지우기를 다시 반영해도 새 기록은 앱에서 지운 것이 되지 않는다.
    second = record(harness.store, old)
    with running() as (send, api):
        store = api.state.engine.store
        assert {src, own / "b", own / file_change.INBOX} <= set(guard.paths())
        assert store.get_session(first)["deleted_in_app_at"]
        assert store.get_session(second)["deleted_in_app_at"] is None
        assert send("delete", "cime/a", actor="user", delete_mode="permanent")["reason"] == "in_use"
        assert send("reserve", "cime/a", **{**reserve, "reservation_id": "two"})["reason"] == "in_use"
        assert send("release", "cime/a", actor="reencode", reservation_id="one", expected=stamp(src))["ok"]
        assert src not in guard.paths()
        assert send("delete", "cime/a", actor="user", delete_mode="permanent")["ok"] and not src.exists()


def test_restart_finishes_interrupted_replace(harness, site):
    own, running = site
    src, dst = own / "a", own / "b"
    src.write_bytes(b"source")
    with running() as (send, api):
        session = record(api.state.engine.store, src)
        assert send("reserve", "cime/a", actor="reencode", dest="cime/b", reservation_id="one", expected=stamp(src))["ok"]
        result = own / file_change.INBOX / "result"
        result.write_bytes(b"result")
    fields = dict(actor="reencode", dest="cime/b", inbox="cime/.reencode-inbox/result", reservation_id="one",
                  expected=stamp(src), result_expected=stamp(result))
    body = link.FILE_CHANGE.build(request_id="replace", op="replace", path="cime/a", **fields)
    # 새 이름을 놓은 직후에 멈춘 이전 세대의 줄
    with LinkJournal(harness.cfg.instance_dir, link.new_boot(time.time_ns())) as journal:
        job = journal.begin("file_change", "replace", body, {"body": body}).job
        journal.advance(job, "ready", dict(body=body, source=stamp(src), result=stamp(result)))
    os.rename(result, dst)
    with running() as (send, api):
        row = api.state.engine.store.get_session(session)
        assert row["output_path"] == row["final_path"] == str(dst) and row["deleted_in_app_at"] is None
        assert not src.exists() and dst.read_bytes() == b"result" and src not in guard.paths()
        assert send("replace", "cime/a", number="replace", **fields) == dict(request_id="replace", ok=True, reason="",
                                                                               dest="cime/b")


def test_restart_judges_folder_delete_before_purging(harness, site, monkeypatch):
    import threading

    own, running = site
    judged, order = threading.Event(), []
    restore, recover, cleanup = (file_change.FileChanges.restore, file_change.FileChanges.recover,
                                 files.FileManager.cleanup_pending)

    def slow_restore(self, directory):
        time.sleep(0.3)  # 먼저 뜬 정리 스레드가 있다면 이 사이에 돈다
        restore(self, directory)

    def judge(self, job):
        try:
            return recover(self, job)
        finally:
            judged.set()

    def purge(self, stop=None):
        order.append(judged.is_set())
        cleanup(self, stop)

    monkeypatch.setattr(file_change.FileChanges, "restore", slow_restore)
    monkeypatch.setattr(file_change.FileChanges, "recover", judge)
    monkeypatch.setattr(files.FileManager, "cleanup_pending", purge)
    folder = own / "folder"
    folder.mkdir()
    video = folder / "video.mp4"
    video.write_bytes(b"video")
    session = record(harness.store, video)
    body = link.FILE_CHANGE.build(request_id="delete", op="delete", path="cime/folder", actor="user",
                                  delete_mode="permanent")
    name = "1" * 39
    with LinkJournal(harness.cfg.instance_dir, link.new_boot(time.time_ns())) as journal:
        job = journal.begin("file_change", "delete", body, {"body": body}).job
        journal.advance(job, "ready", dict(body=body, source=stamp(folder),
                                           moved=f"cime/{files.PENDING_DIR}/{name}"))
    pending = own / files.PENDING_DIR
    pending.mkdir(mode=0o700)
    os.rename(folder, pending / name)
    with running() as (send, api):
        assert send("delete", "cime/folder", number="delete", actor="user", delete_mode="permanent")["ok"]
        assert api.state.engine.store.get_session(session)["deleted_in_app_at"]
        for _ in range(250):
            if not list(pending.iterdir()):
                break
            time.sleep(0.02)
        assert not list(pending.iterdir())
    assert order == [True]


def test_unattached_run_is_unchanged(harness):
    """역할 없는 실행에는 입구도 인수 폴더도 없다."""
    api = web.create_app(harness.cfg)
    with TestClient(api) as app:
        assert app.post(link.FILE_PATH, content=b"{}", headers={"Content-Type": "application/json"}).status_code \
            == app.post("/internal/link/none", content=b"{}", headers={"Content-Type": "application/json"}).status_code != 200
        assert file_change.INBOX not in api.state.engine.ext_dot_dirs()
        assert not guard.paths()
    assert not list(harness.cfg.record_root.rglob(file_change.INBOX))
    assert not (harness.cfg.instance_dir / "link.sqlite3").exists()


def test_unreadable_finished_rows_close_the_entrance(harness, site, caplog):
    """끝난 줄을 읽지 못하면 예약을 되살릴 수 없다. 기록을 못 쓰는 때와 같이 입구를 닫는다."""
    own, running = site
    (own / "a").touch()
    with LinkJournal(harness.cfg.instance_dir, link.new_boot(time.time_ns())) as journal:
        job = journal.begin("file_change", "old", {"request_id": "old"}, {}).job
        journal.complete(job, dict(request_id="old", ok=True, reason=""))
    with running(offered=False) as (send, api):
        assert send("delete", "cime/a", actor="user", delete_mode="permanent", status=501) is None
        assert (own / "a").exists()
    assert [r.reason for r in caplog.records if getattr(r, "event", "") == "link_journal_unavailable"] == ["KeyError"]


def test_archive_record_survives_restart(site):
    own, running = site
    path = own / "source.mp4"
    path.write_bytes(b"first")
    fields = dict(actor="archive", delete_mode="permanent", expected=stamp(path), number="archive")
    with running() as (send, api):
        db = api.state.engine.store
        first = record(db, path)
        result = send("delete", "cime/source.mp4", **fields)
        assert result["ok"] and not path.exists()
        assert db.get_session(first)["archived_at"] and not db.get_session(first)["deleted_in_app_at"]
    path.write_bytes(b"second")
    with running() as (send, api):
        db = api.state.engine.store
        second = record(db, path)
        assert send("delete", "cime/source.mp4", **fields) == result
        assert path.read_bytes() == b"second" and not db.get_session(second)["archived_at"]
