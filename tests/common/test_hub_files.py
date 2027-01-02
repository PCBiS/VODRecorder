"""허브의 파일 관리자. 플랫폼 쪽은 실제 실행 코드(`FileChanges`)를 이어 붙인다."""

from __future__ import annotations

import io
import os
import socket
import time
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from live_recorder import files
from live_recorder.core import link, link_http
from live_recorder.core.config import AppConfig, ConfigError
from live_recorder.core.pathguard import guard
from live_recorder.hub import filedesk, statelink, webapp
from live_recorder.hub.app import HubApp
from live_recorder.hub.store import HubStore
from live_recorder.instance.file_change import INBOX, FileChanges
from live_recorder.instance.link_journal import LinkJournal
from test_hub_web import SITE, Site, issue, peer

OURS = ("chzzk", "cime")
OLD = "옛 다운로드"             # 설정에서 더한 허브 폴더(녹화 루트 아래, 플랫폼 폴더 밖)
UNATTACHED = "youtube"          # 이름은 알지만 이 허브에 물려 있지 않은 플랫폼


class Owner:
    """플랫폼 하나. 허브가 보낸 본문을 실제 실행 코드로 처리한다."""

    def __init__(self, base, record, name):
        self.name, self.folder = name, record / name
        (self.folder / "가").mkdir(parents=True)
        self.active, self.changes, self.bodies = [], [], []
        self.settings = SimpleNamespace(fm_enabled=True, fm_readonly=False, fm_trash=False)
        fm = files.FileManager(base / f"data-{name}", lambda: [(str(self.folder), name, "platform")], self.active.copy,
                               on_change=lambda *args: self.changes.append(args))
        self.journal = LinkJournal(base / f"data-{name}", link.new_boot(time.time_ns()))
        self.journal.__enter__()
        self.service = FileChanges(name, record, fm, lambda: self.settings)
        self.lose = 0           # 이만큼은 실행하고 답을 잃는다
        self.refuse = []        # 보내기 전후의 접점 오류

    def send(self, body):
        self.bodies.append(body)
        if self.refuse:
            raise self.refuse.pop(0)
        answer = link.FILE_CHANGE_RESULT.build(**self.service.handle(self.journal, body))
        if self.lose:
            self.lose -= 1
            raise link.LinkError("transport")
        return answer


@pytest.fixture
def rig(tmp_path):
    record = tmp_path / "rec"
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=record, platform=None, hub=True, attached=False)
    cfg.hub_db_path.parent.mkdir(parents=True)
    (record / OLD).mkdir(parents=True)
    (record / UNATTACHED).mkdir()
    owners = {name: Owner(tmp_path, record, name) for name in OURS}
    store = HubStore(cfg.hub_db_path)
    store.set_settings({"fm_roots": [str(record / OLD)]})
    receiver = statelink.StateReceiver({name: peer(name) for name in OURS}, store, record_root=record)
    receiver.send = lambda platform, path, body: owners[platform].send(link.FILE_CHANGE.read(body)) if path == link.FILE_PATH else None
    locks, clock = [], [0.0]
    desk = filedesk.FileDesk(cfg, store, receiver, locks=locks.copy, monotonic=lambda: clock[0],
                             pause=lambda s: clock.__setitem__(0, clock[0] + s))

    def report(platform, **values):
        generation = link.new_boot(time.time_ns())
        body = dict(roots=[], busy_paths=[], **{"link_version": 1}) | values
        receiver._snapshots[platform] = statelink.Snapshot(generation, 1, receiver.monotonic(), True, ("state",), body)

    r = SimpleNamespace(record=record, cfg=cfg, owners=owners, store=store, receiver=receiver, desk=desk, locks=locks, report=report)
    r.key = lambda path: next(x.key for x in desk.reader.roots() if x.path == str(path))
    yield r
    for owner in owners.values():
        owner.service.close()
        owner.journal.close()
    store.close()
    assert not guard.paths()


def refused(status, call, *args):
    with pytest.raises(files.FileError) as e:
        call(*args)
    assert e.value.status == status, e.value.message
    return e.value.message


# ---- 폴더 ----

def test_roots_are_the_platform_folders_reported_folders_inside_them_and_hub_folders(rig, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (rig.record / "cime" / "나").mkdir()
    (rig.record / "chzzk" / "밖으로").symlink_to(outside)
    rig.store.set_settings({"fm_roots": [str(rig.record / OLD), str(outside)]})
    rig.report("chzzk", roots=[str(rig.record / "chzzk" / "가"), str(rig.record / "chzzk"), str(rig.record / "cime" / "나"),
                               str(outside), str(rig.record), "/", "가", str(rig.record / "chzzk" / ".." / "cime"),
                               str(rig.record / "chzzk" / "밖으로")])
    shown = [(r.path.removeprefix(str(tmp_path) + "/"), r.label, r.source) for r in rig.desk.reader.roots()]
    assert shown == [("rec/chzzk", "플랫폼: chzzk", "platform"), ("rec/chzzk/가", "chzzk: 가", "channel"),
                     ("rec/cime", "플랫폼: cime", "platform"), (f"rec/{OLD}", str(rig.record / OLD), "setting"),
                     ("elsewhere", str(outside), "setting")]


@pytest.mark.parametrize("make", [
    lambda rec: rec,                                             # 플랫폼 폴더를 품은 폴더
    lambda rec: rec.parent,
    lambda rec: rec / "chzzk",
    lambda rec: rec / "chzzk" / "가",
    lambda rec: rec / UNATTACHED,                                # 물려 있지 않아도 그 플랫폼의 것이다
    lambda rec: (rec.parent / "link").symlink_to(rec / "cime") or rec.parent / "link",
])
def test_a_configured_folder_that_overlaps_a_platform_is_not_a_hub_folder(rig, make):
    path = make(rig.record)
    rig.store.set_settings({"fm_roots": [str(path), str(rig.record / OLD)]})
    assert rig.desk.overlaps_platform(str(path))
    assert [r.path for r in rig.desk.local.roots()] == [str(rig.record / OLD)]


def test_a_folder_that_would_hold_a_platform_folder_is_refused_before_that_folder_exists(rig):
    (rig.record / UNATTACHED).rmdir()
    for name in OURS:
        (rig.record / name / "가").rmdir()
        (rig.record / name).rmdir()
    assert rig.desk.overlaps_platform(str(rig.record)) and rig.desk.overlaps_platform(str(rig.record.parent))
    assert not rig.desk.overlaps_platform(str(rig.record / OLD))


def test_the_same_folder_under_another_name_is_recognised_by_identity(rig, tmp_path, monkeypatch):
    other = tmp_path / "bind"
    other.mkdir()
    assert not rig.desk.overlaps_platform(str(other))
    real_stat, twin = os.stat, rig.record / "chzzk"
    monkeypatch.setattr(files.os, "lstat", lambda p, *a, **k: real_stat(twin) if str(p) == str(other) else real_stat(p, follow_symlinks=False))
    assert rig.desk.overlaps_platform(str(other))


def test_a_platform_folder_that_is_a_link_is_not_shown(rig, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (rig.record / "cime" / "가").rmdir()
    (rig.record / "cime").rmdir()
    (rig.record / "cime").symlink_to(target)
    assert "cime" not in {r.label.split()[-1] for r in rig.desk.reader.roots()}


def test_reported_locks_stay_inside_the_reporting_platform(rig):
    own = rig.record / "chzzk"
    other = rig.record / "cime"
    shared = rig.record / OLD
    own_file = own / "가" / "active.mp4"
    other_file = other / "가" / "active.mp4"
    hub_lock = shared / "hub-job.mp4"
    (own / "밖으로").symlink_to(other)
    rig.locks.append(hub_lock)
    rig.report("chzzk", busy_paths=[str(p) for p in (
        own_file, other_file, shared / "done.mp4", own / ".." / "cime" / "foreign.mp4",
        own / "밖으로" / "foreign.mp4", own / "잘못된\x00경로",
    )])
    rig.report("cime", busy_paths=[str(other_file)])
    assert rig.desk.locked() == [str(hub_lock), str(own_file), str(other_file)]


# ---- 플랫폼의 파일 ----

def test_every_change_in_a_platform_folder_is_done_by_that_platform(rig):
    desk, own = rig.desk, rig.owners["chzzk"]
    key = rig.key(own.folder)
    (own.folder / "가" / "a.mp4").write_bytes(b"1")
    desk.mkdir(key, "가", "새 폴더")
    assert desk.rename(key, "가/a.mp4", "b.mp4") == "가/b.mp4"
    assert desk.move(key, ["가/b.mp4"], key, "가/새 폴더") == 1
    assert (own.folder / "가" / "새 폴더" / "b.mp4").read_bytes() == b"1"
    assert desk.move(key, ["가/새 폴더/b.mp4"], key, "") == 1
    assert desk.delete(key, ["b.mp4", "가"], "permanent", False) == 2
    assert [(b["op"], b["path"], b.get("dest")) for b in own.bodies] == [
        ("mkdir", "chzzk/가/새 폴더", None), ("rename", "chzzk/가/a.mp4", "chzzk/가/b.mp4"),
        ("move", "chzzk/가/b.mp4", "chzzk/가/새 폴더/b.mp4"), ("move", "chzzk/가/새 폴더/b.mp4", "chzzk/b.mp4"),
        ("delete", "chzzk/b.mp4", None), ("delete", "chzzk/가", None)]
    assert {b["actor"] for b in own.bodies} == {"user"} and len({b["request_id"] for b in own.bodies}) == 6
    assert [c[0] for c in own.changes] == ["rename", "move", "move", "delete", "delete"]     # 기록 반영도 주인이 한다
    assert not rig.owners["cime"].bodies and not (own.folder / "가").exists()


def test_a_channel_root_reports_paths_relative_to_itself(rig):
    own = rig.owners["chzzk"]
    rig.report("chzzk", roots=[str(own.folder / "가")])
    (own.folder / "가" / "a.mp4").touch()
    key = rig.key(own.folder / "가")
    assert rig.desk.rename(key, "a.mp4", "b.mp4") == "b.mp4" and own.bodies[-1]["path"] == "chzzk/가/a.mp4"
    for call, args in ((rig.desk.rename, ("", "x")), (rig.desk.move, ([""], key, "")), (rig.desk.delete, ([""], "permanent", False))):
        assert "허용 루트 자체" in refused(400, call, key, *args)
    assert len(own.bodies) == 1


def test_links_are_resolved_once_by_the_hub_and_the_real_owner_is_asked(rig):
    a, b = rig.owners["chzzk"], rig.owners["cime"]
    (b.folder / "가" / "a.mp4").touch()
    (a.folder / "저쪽").symlink_to(b.folder / "가")
    rig.desk.delete(rig.key(a.folder), ["저쪽/a.mp4"], "permanent", False)
    assert not a.bodies and b.bodies[0]["path"] == "cime/가/a.mp4" and not (b.folder / "가" / "a.mp4").exists()


def test_an_unattached_platform_is_never_changed(rig):
    (rig.record / UNATTACHED / "a.mp4").touch()
    own = rig.owners["chzzk"]
    (own.folder / "저쪽").symlink_to(rig.record / UNATTACHED)
    assert refused(403, rig.desk.delete, rig.key(own.folder), ["저쪽/a.mp4"], "permanent", False) == "허용 루트 밖입니다"
    # 다른 허용 루트를 거쳐 닿더라도 주인 판정에서 막힌다
    rig.desk.reader._roots_source = lambda: [(str(rig.record), "뿌리", "setting")]
    key = rig.key(rig.record)
    assert refused(403, rig.desk.delete, key, [f"{UNATTACHED}/a.mp4"], "permanent", False) == filedesk.NOT_ATTACHED
    assert refused(403, rig.desk.mkdir, key, UNATTACHED, "x") == filedesk.NOT_ATTACHED
    assert (rig.record / UNATTACHED / "a.mp4").exists()


def test_files_do_not_cross_owners(rig):
    a, b = rig.owners["chzzk"], rig.owners["cime"]
    old = rig.record / OLD
    (a.folder / "a.mp4").touch()
    (old / "o.mp4").touch()
    for source, name, target in ((a.folder, "a.mp4", b.folder), (a.folder, "a.mp4", old), (old, "o.mp4", a.folder)):
        assert refused(400, rig.desk.move, rig.key(source), [name], rig.key(target), "") == filedesk.OTHER_OWNER
    assert (a.folder / "a.mp4").exists() and (old / "o.mp4").exists() and not a.bodies and not b.bodies


@pytest.mark.parametrize("setup, status", [
    (lambda own: own.active.append(own.folder / "a.mp4"), 423),
    (lambda own: (own.folder / "b.mp4").touch(), 409),
    (lambda own: setattr(own.settings, "fm_readonly", True), 400),
    (lambda own: (own.folder / "a.mp4").unlink(), 404),
])
def test_the_owners_refusal_is_shown_and_nothing_changes(rig, setup, status):
    own = rig.owners["chzzk"]
    (own.folder / "a.mp4").write_bytes(b"1")
    setup(own)
    before = sorted(p.name for p in own.folder.iterdir())
    refused(status, rig.desk.rename, rig.key(own.folder), "a.mp4", "b.mp4")
    assert sorted(p.name for p in own.folder.iterdir()) == before and len(own.bodies) == 1


def test_every_reason_of_the_link_has_a_message():
    choices = next(f for f in link.FILE_CHANGE_RESULT.fields if f.name == "reason").choices
    assert set(choices) - {"", "busy", "conflict", "error"} == set(filedesk.REASONS)


# ---- 답을 잃었을 때 ----

def test_a_lost_answer_is_asked_again_with_the_same_number_and_runs_once(rig):
    own = rig.owners["chzzk"]
    (own.folder / "a.mp4").touch()
    own.lose = 2
    assert rig.desk.rename(rig.key(own.folder), "a.mp4", "b.mp4") == "b.mp4"
    assert len(own.bodies) == 3 and own.bodies[0] == own.bodies[1] == own.bodies[2] and len(own.changes) == 1


def test_an_answer_that_never_comes_is_reported_as_unknown_not_as_a_failure(rig):
    own = rig.owners["chzzk"]
    (own.folder / "a.mp4").touch()
    own.lose = 10 ** 6
    assert refused(504, rig.desk.rename, rig.key(own.folder), "a.mp4", "b.mp4") == filedesk.NO_RESULT
    assert len({b["request_id"] for b in own.bodies}) == 1 and len(own.changes) == 1


def test_refused_connection_does_not_spend_the_answer_deadline(rig):
    own = rig.owners["chzzk"]
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        client = link_http.LinkClient(own.name, peer(own.name).secret, "http", *server.getsockname(), link.HUB_TO_PLATFORM)
        rig.receiver.send = lambda owner, path, body: client.send(path, body)
        assert refused(503, rig.desk.mkdir, rig.key(own.folder), "", "x") == filedesk.NOT_ANSWERING
        assert rig.desk.monotonic() == 0


def test_a_platform_that_goes_away_after_the_request_is_unknown_and_before_it_is_not_answering(rig):
    own = rig.owners["chzzk"]
    key = rig.key(own.folder)
    for reason in ("transport", "not_reported", "stale", "unsupported", "link_version"):
        own.refuse = [link.LinkError(reason, unsent=True)]
        assert refused(503, rig.desk.mkdir, key, "", "x") == filedesk.NOT_ANSWERING
        assert rig.desk.monotonic() == 0


@pytest.mark.parametrize("reason", ["transport", "link_version", "http_reply"])
def test_lost_reply_then_refusal_waits_until_deadline(rig, reason):
    own = rig.owners["chzzk"]
    own.refuse = [link.LinkError(reason)] + [link.LinkError("stale", unsent=True) for _ in range(50)]
    assert refused(504, rig.desk.mkdir, rig.key(own.folder), "", "x") == filedesk.NO_RESULT
    assert rig.desk.monotonic() == filedesk.ANSWER_WAIT
    assert all(body == own.bodies[0] for body in own.bodies)


def test_busy_is_waited_for(rig, monkeypatch):
    own = rig.owners["chzzk"]
    (own.folder / "a.mp4").touch()
    real, answers = own.service.handle, ["busy", "busy"]

    def handle(journal, body):
        if answers:
            return {"request_id": body["request_id"], "ok": False, "reason": answers.pop()}
        return real(journal, body)

    monkeypatch.setattr(own.service, "handle", handle)
    assert rig.desk.delete(rig.key(own.folder), ["a.mp4"], "permanent", False) == 1
    assert len(own.bodies) == 3 and not (own.folder / "a.mp4").exists()


def test_an_answer_with_another_number_is_not_taken(rig, monkeypatch):
    own = rig.owners["chzzk"]
    monkeypatch.setattr(own.service, "handle", lambda _journal, _body: {"request_id": "other", "ok": True, "reason": ""})
    assert refused(504, rig.desk.mkdir, rig.key(own.folder), "", "x") == filedesk.NO_RESULT


def test_a_failure_in_the_middle_says_how_many_were_done(rig):
    own = rig.owners["chzzk"]
    for name in ("a", "b", "c"):
        (own.folder / name).touch()
    own.active.append(own.folder / "c")
    assert "앞의 2개는 지웠습니다" in refused(423, rig.desk.delete, rig.key(own.folder), ["a", "b", "c"], "permanent", False)
    assert (own.folder / "c").exists() and not (own.folder / "b").exists()


def test_the_delete_mode_is_checked_by_the_hub_and_again_by_the_owner(rig):
    own = rig.owners["chzzk"]
    (own.folder / "a.mp4").touch()
    key = rig.key(own.folder)
    refused(409, rig.desk.delete, key, ["a.mp4"], "trash", False)
    assert not own.bodies
    refused(400, rig.desk.delete, key, ["a.mp4"], "trash", True)      # 플랫폼은 아직 완전 삭제로 안다
    own.settings.fm_trash = True
    assert rig.desk.delete(key, ["a.mp4"], "trash", True) == 1
    assert (own.folder / files.TRASH_DIR / "a.mp4").exists()


def test_names_the_link_cannot_carry_are_refused_before_sending(rig):
    own = rig.owners["chzzk"]
    refused(400, rig.desk.mkdir, rig.key(own.folder), "", "\udcff")
    refused(400, rig.desk.mkdir, rig.key(own.folder), "", ".숨김")
    assert not own.bodies


# ---- 허브 폴더 ----

def test_the_hub_changes_its_own_folders_directly(rig):
    old = rig.record / OLD
    (old / "a.mp4").touch()
    key = rig.key(old)
    rig.desk.mkdir(key, "", "묶음")
    assert rig.desk.rename(key, "a.mp4", "b.mp4") == "b.mp4"
    assert rig.desk.move(key, ["b.mp4"], key, "묶음") == 1
    assert rig.desk.delete(key, ["묶음"], "permanent", False) == 1
    assert [p.name for p in old.iterdir()] == [files.PENDING_DIR] and not any(o.bodies for o in rig.owners.values())


def test_a_hub_folder_change_cannot_leave_through_a_link_swapped_in_later(rig):
    old, own = rig.record / OLD, rig.owners["chzzk"]
    (old / "묶음").mkdir()
    (old / "묶음" / "a.mp4").touch()
    (own.folder / "가" / "a.mp4").write_bytes(b"keep")
    key, place = rig.key(old), rig.desk._place

    def swap(*args, **kwargs):
        found = place(*args, **kwargs)
        (old / "묶음").rename(old / "치움")
        (old / "묶음").symlink_to(own.folder / "가")
        return found

    rig.desk._place = swap
    refused(403, rig.desk.delete, key, ["묶음/a.mp4"], "permanent", False)
    assert (own.folder / "가" / "a.mp4").read_bytes() == b"keep" and not own.bodies


def test_files_used_by_post_processing_are_locked_in_hub_folders(rig):
    old = rig.record / OLD
    (old / "a.mp4").touch()
    rig.locks.append(old / "a.mp4")
    refused(423, rig.desk.delete, rig.key(old), ["a.mp4"], "permanent", False)
    assert (old / "a.mp4").exists()


def test_leftover_deletes_are_finished_at_start_only_in_hub_folders(rig):
    old, own = rig.record / OLD, rig.owners["chzzk"].folder
    for folder in (old, own):
        (folder / files.PENDING_DIR / ("1" * 39) / "x").mkdir(parents=True)
    rig.desk.start()
    rig.desk._cleanup.join(10)
    rig.desk.stop()
    assert not (old / files.PENDING_DIR / ("1" * 39)).exists() and (own / files.PENDING_DIR / ("1" * 39)).exists()


def test_the_list_shows_what_platforms_and_post_processing_are_using(rig):
    own = rig.owners["chzzk"]
    for name in ("쓰는중.mp4", "처리중.mp4", "보통.mp4"):
        (own.folder / name).touch()
    rig.report("chzzk", busy_paths=[str(own.folder / "쓰는중.mp4")])
    rig.locks.append(own.folder / "처리중.mp4")
    listed = rig.desk.reader.list_dir(rig.key(own.folder), "", False)
    assert {e["name"]: e["locked"] for e in listed["entries"] if e["type"] == "file"} == {
        "쓰는중.mp4": True, "처리중.mp4": True, "보통.mp4": False}


# ---- 주소 ----

@pytest.fixture
def file_site(rig, tmp_path, monkeypatch, request):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    s = Site(tmp_path / "web")
    s.ctx.desk = rig.desk
    prepare = getattr(request, "param", None)
    if prepare is not None:
        prepare(s, rig, tmp_path, monkeypatch)
    s.app = HubApp(s.receiver, webapp.create_app(s.ctx))
    yield s
    s.store.close()


@pytest.fixture
def web(file_site):
    with TestClient(file_site.app, follow_redirects=False) as client:
        yield file_site, client


def test_only_a_logged_in_session_reaches_the_file_manager(rig, web):
    s, client = web
    assert client.get("/api/files/roots").status_code == 401
    s.login(client)
    assert client.get("/api/files/roots").status_code == 403                                   # 꺼져 있다(기본)
    assert s.change(client, "PATCH", "/api/settings", json={"fm_enabled": True}).status_code == 200
    shown = client.get("/api/files/roots").json()
    assert [r["source"] for r in shown["roots"]] == ["platform", "platform", "setting"] and shown["delete_mode"] == "permanent"
    value, _ = issue(s, client, "operate")
    assert client.get("/api/files/roots", headers={"Authorization": f"Bearer {value}"}).status_code == 403
    key = rig.key(rig.owners["chzzk"].folder)
    body = {"root": key, "path": "", "name": "새 폴더"}
    assert client.post("/api/files/mkdir", json=body, headers={"Origin": SITE}).status_code == 403                # CSRF 값이 없다
    assert s.change(client, "POST", "/api/files/mkdir", json=body).status_code == 200
    assert (rig.owners["chzzk"].folder / "새 폴더").is_dir()
    assert s.change(client, "PATCH", "/api/settings", json={"fm_readonly": True}).status_code == 200
    assert s.change(client, "POST", "/api/files/mkdir", json={**body, "name": "둘"}).status_code == 403
    assert s.change(client, "POST", "/api/files/mkdir", json={**body, "더": 1}).status_code == 422


def test_roots_show_off_platforms_even_when_they_are_not_open(rig, web):
    s, client = web
    s.login(client)
    rig.store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False)
    rig.store.choose("chzzk", True)
    rig.store.choose("cime", False)
    own = rig.owners["cime"]
    rig.report("cime", roots=[str(own.folder / "가")])
    s.change(client, "PATCH", "/api/settings", json={"fm_enabled": True})
    roots = client.get("/api/files/roots").json()["roots"]
    assert [(r["key"], r["source"], r["off"]) for r in roots] == [
        (rig.key(rig.owners["chzzk"].folder), "platform", False),
        (rig.key(own.folder), "platform", True),
        (rig.key(own.folder / "가"), "channel", True),
        (rig.key(rig.record / OLD), "setting", False),
    ]


def test_listing_downloading_and_zip_are_served_by_the_hub_itself(rig, web):
    s, client = web
    s.login(client)
    assert s.change(client, "PATCH", "/api/settings", json={"fm_enabled": True}).status_code == 200
    own = rig.owners["chzzk"]
    (own.folder / "가" / "a.mp4").write_bytes(b"0123")
    key = rig.key(own.folder)
    seen = []

    def annotate(root, folder, entries):
        seen.append((root, folder))
        return {e["path"]: {"kind": "video"} for e in entries}

    s.ctx.postproc = SimpleNamespace(annotate=annotate)
    entry = client.get("/api/files/list", params={"root": key, "path": "가"}).json()["entries"][0]
    assert entry["path"] == "가/a.mp4" and entry["ext"] == {"reencode": {"kind": "video"}} and seen == [(str(own.folder), "가")]
    s.ctx.postproc = None
    assert "ext" not in client.get("/api/files/list", params={"root": key, "path": "가"}).json()["entries"][0]
    assert client.get("/api/files/download", params={"root": key, "path": "가/a.mp4"}).content == b"0123"
    form = {"root": key, "paths": "가/a.mp4"}
    assert client.post("/api/files/download-zip", data=form, headers={"Origin": SITE}).status_code == 403
    packed = client.post("/api/files/download-zip", data={**form, "csrf_token": s.csrf}, headers={"Origin": SITE})
    assert packed.status_code == 200
    with zipfile.ZipFile(io.BytesIO(packed.content)) as z:
        assert [z.read(n) for n in z.namelist()] == [b"0123"]
    # 폼 필드의 CSRF 값은 그 주소에서만 받는다
    assert client.post("/api/files/mkdir", data={"csrf_token": s.csrf}, headers={"Origin": SITE}).status_code == 403
    assert not own.bodies


def test_the_inbox_is_not_changed_from_the_hub_screen(rig):
    own = rig.owners["chzzk"]
    own.service.open_inbox()
    (own.folder / INBOX / "a.mp4").touch()
    key = rig.key(own.folder)
    refused(400, rig.desk.delete, key, [f"{INBOX}/a.mp4"], "permanent", False)
    assert (own.folder / INBOX / "a.mp4").exists()


def test_settings_that_are_not_paths_are_refused(rig):
    with pytest.raises(ConfigError):
        rig.store.set_settings({"fm_roots": ["상대/경로"]})


def test_hub_filedesk_checks_hidden_and_allows_trash_inner(rig):
    own = rig.owners["chzzk"]
    (own.folder / ".hidden").mkdir()
    (own.folder / ".hidden" / "x.mp4").touch()
    (own.folder / ".trash").mkdir()
    (own.folder / ".trash" / "y.mp4").touch()
    (own.folder / ".trash" / "z.mp4").touch()
    key = rig.key(own.folder)

    refused(403, rig.desk.mkdir, key, ".hidden", "sub", False)
    refused(403, rig.desk.rename, key, ".hidden/x.mp4", "x2.mp4", False)
    refused(403, rig.desk.move, key, [".hidden/x.mp4"], key, "", False)
    refused(403, rig.desk.delete, key, [".hidden/x.mp4"], "permanent", False, False)
    assert not own.bodies

    assert rig.desk.move(key, [".trash/y.mp4"], key, "", False) == 1
    assert (own.folder / "y.mp4").exists()
    assert rig.desk.delete(key, [".trash/z.mp4"], "permanent", False, False) == 1
    assert not (own.folder / ".trash" / "z.mp4").exists()


def test_hub_settings_keeps_existing_new_forbidden_root_and_rejects_new(rig, web, tmp_path, monkeypatch):
    s, client = web
    s.login(client)
    fake_root = tmp_path / "hub_fake_root"
    fake_sub = fake_root / "sub"
    other = tmp_path / "hub_other"
    for d in (fake_sub, other):
        d.mkdir(parents=True)
    s.store.set_settings({"fm_roots": [str(fake_root)]})
    monkeypatch.setattr(files, "NEW_FORBIDDEN_ROOTS", (str(fake_root),))

    assert s.change(client, "PATCH", "/api/settings", json={"fm_roots": [str(fake_root), str(other)]}).status_code == 200
    assert s.change(client, "PATCH", "/api/settings", json={"fm_roots": [str(fake_root), str(fake_sub)]}).status_code == 400
    assert s.change(client, "PATCH", "/api/settings", json={"fm_roots": [str(other)]}).status_code == 200
    assert s.change(client, "PATCH", "/api/settings", json={"fm_roots": [str(other), str(fake_root)]}).status_code == 400
