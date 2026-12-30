"""아카이브한 기록의 보호: 상위 폴더 변경으로 표시를 잃지 않고, 파일 변경과 겹친 기록 정리가 기록을 지우지 않는다."""

from __future__ import annotations

import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from live_recorder import files
from live_recorder.core import link
from live_recorder.core import store as st
from live_recorder.core.pathguard import guard
from live_recorder.instance.file_change import FileChanges, stamp
from live_recorder.instance.link_journal import LinkJournal

CHANNEL = "a" * 32
NONE = {"sessions": 0, "merges": 0, "total": 0}


@pytest.fixture
def own(tmp_path):
    """플랫폼 폴더 하나, 끝난 세션과 완료 합본 한 줄씩, 실제 파일 변경 접점."""
    root = tmp_path / "rec"
    folder = root / "chzzk" / "old"
    folder.mkdir(parents=True)
    path, merged = folder / "broadcast.mp4", folder / "merged.mp4"
    path.write_bytes(b"original")
    merged.write_bytes(b"merged")
    settings = SimpleNamespace(fm_enabled=True, fm_readonly=False, fm_trash=False)
    with closing(st.Store(tmp_path / "history.sqlite3", root)) as db, LinkJournal(tmp_path / "data", "gen") as journal:
        fm = files.FileManager(tmp_path / "data", lambda: [(str(root / "chzzk"), "p", "platform")], list)
        change = FileChanges("chzzk", root, fm, lambda: settings)
        change.bind(db)
        sid = db.create_session(channel_id=CHANNEL, live_id="1", ended_at=st.now_iso(), finalize_status="done",
                                output_path=str(path))
        mid = db.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="2", session_ids=[],
                              output_path=str(merged), fragment_dir="parts", status="done")
        count = iter(range(1, 1000))

        def send(actor, op, rel, **args):
            body = link.FILE_CHANGE.build(request_id=f"{next(count):032d}", actor=actor, op=op, path=rel, **args)
            result = change.handle(journal, body)
            assert result["ok"], result

        try:
            yield SimpleNamespace(db=db, change=change, root=root, folder=folder, path=path, merged=merged,
                                  sid=sid, mid=mid, send=send, journal=journal)
        finally:
            change.close()


def archive_both(o):
    """아카이브가 원본 둘을 지운다(파일은 없어지고 기록에는 archived_at이 남는다)."""
    for path in (o.path, o.merged):
        o.send("archive", "delete", f"chzzk/old/{path.name}", expected=stamp(path.stat()), delete_mode="permanent")
    assert not o.path.exists() and not o.merged.exists()
    assert_archived(o)


def rows(o):
    return o.db.get_session(o.sid), o.db.get_merge(o.mid)


def assert_archived(o, folder="old"):
    for row, name in zip(rows(o), ("broadcast.mp4", "merged.mp4")):
        assert row is not None
        assert row["archived_at"] and not row["deleted_in_app_at"] and not row["file_missing_at"]
        assert row["output_path"] == str(o.root / "chzzk" / folder / name)
    assert o.db.missing_records() == NONE
    assert o.db.missing_records(False) == NONE  # 정리 단추를 눌러도 지워지지 않는다
    assert all(row is not None for row in rows(o))


# ---- 상위 폴더만 바꾼 경우: 표시를 지키고 경로는 고쳐 둔다 ----


def test_renaming_the_empty_parent_keeps_the_mark_and_follows_the_path(own):
    archive_both(own)
    own.send("user", "rename", "chzzk/old", dest="chzzk/new")
    assert_archived(own, "new")


def test_moving_the_empty_parent_keeps_the_mark_and_follows_the_path(own):
    archive_both(own)
    own.send("user", "mkdir", "chzzk/box")
    own.send("user", "move", "chzzk/old", dest="chzzk/box/old")
    assert_archived(own, "box/old")


def test_deleting_the_empty_parent_keeps_the_mark(own):
    archive_both(own)
    own.send("user", "delete", "chzzk/old", delete_mode="permanent")
    assert not own.folder.exists()
    assert_archived(own)


def test_a_folder_put_back_over_the_path_without_the_file_keeps_the_mark(own):
    """옛 자리에 같은 이름의 폴더가 다시 생겨도 파일이 없으면 돌아온 것이 아니다."""
    archive_both(own)
    own.send("user", "delete", "chzzk/old", delete_mode="permanent")
    own.send("user", "mkdir", "chzzk/tmp")
    own.send("user", "rename", "chzzk/tmp", dest="chzzk/old")
    assert_archived(own)


# ---- 표시를 지우는 경우: 파일이 그 자리에 실제로 있거나, 바로 그 파일을 바꿨을 때 ----


def assert_back(o, folder, *, names=("broadcast.mp4", "merged.mp4")):
    for row, name in zip(rows(o), names):
        assert not row["archived_at"] and not row["deleted_in_app_at"] and not row["file_missing_at"]
        assert row["output_path"] == str(o.root / "chzzk" / folder / name)


def test_renaming_the_parent_of_a_file_that_came_back_clears_the_mark(own):
    archive_both(own)
    own.path.write_bytes(b"again")
    own.merged.write_bytes(b"again")
    own.send("user", "rename", "chzzk/old", dest="chzzk/new")
    assert_back(own, "new")


def test_a_folder_put_back_with_the_file_clears_the_mark(own):
    archive_both(own)
    own.send("user", "delete", "chzzk/old", delete_mode="permanent")
    own.send("user", "mkdir", "chzzk/tmp")
    for name in ("broadcast.mp4", "merged.mp4"):
        (own.root / "chzzk" / "tmp" / name).write_bytes(b"again")
    own.send("user", "rename", "chzzk/tmp", dest="chzzk/old")
    assert_back(own, "old")


def test_changing_the_very_file_that_came_back_clears_the_mark(own):
    archive_both(own)
    own.path.write_bytes(b"again")
    own.merged.write_bytes(b"again")
    own.send("user", "rename", "chzzk/old/broadcast.mp4", dest="chzzk/old/renamed.mp4")
    own.send("user", "rename", "chzzk/old/merged.mp4", dest="chzzk/old/renamed-merge.mp4")
    assert_back(own, "old", names=("renamed.mp4", "renamed-merge.mp4"))
    own.send("user", "delete", "chzzk/old/renamed.mp4", delete_mode="permanent")
    own.send("user", "delete", "chzzk/old/renamed-merge.mp4", delete_mode="permanent")
    for row in rows(own):
        assert row["deleted_in_app_at"] and not row["archived_at"]


def test_deleting_the_very_file_that_came_back_turns_the_mark_into_deleted(own):
    archive_both(own)
    own.path.write_bytes(b"again")
    own.merged.write_bytes(b"again")
    own.send("user", "delete", "chzzk/old/broadcast.mp4", delete_mode="permanent")
    own.send("user", "delete", "chzzk/old/merged.mp4", delete_mode="permanent")
    for row in rows(own):
        assert row["deleted_in_app_at"] and not row["archived_at"]
    assert own.db.missing_records()["total"] == 2  # 사용자가 지운 기록은 정리 대상이다


def test_records_that_were_not_archived_behave_as_before(own):
    """아카이브하지 않은 기록: 상위 폴더를 지우면 앱에서 지운 것으로 적고, 이름을 바꾸면 경로를 따라간다."""
    own.send("user", "rename", "chzzk/old", dest="chzzk/new")
    assert_back(own, "new")
    own.send("user", "delete", "chzzk/new", delete_mode="permanent")
    for row in rows(own):
        assert row["deleted_in_app_at"] and not row["archived_at"]
    assert own.db.missing_records(False)["total"] == 2
    assert rows(own) == (None, None)


# ---- 파일 변경과 겹친 기록 정리 ----


class WatchedGuard:
    """자리 잠금을 잡으러 온 것을 알리고 진짜 잠금으로 넘긴다."""

    def __init__(self, first=None):
        self.asked = threading.Event()
        self.times = 0
        self.first = first  # 처음 잡으러 왔을 때 한 번 부른다(후보를 고른 뒤, 잠금을 잡기 전)

    def change(self):
        self.times += 1
        if self.times == 1 and self.first:
            self.first()
        self.asked.set()
        return guard.change()


def cleanup_in_the_gap(o, monkeypatch, send):
    """파일은 바뀌었고 DB는 아직인 틈(자리 잠금 안)에서 다른 스레드가 정리를 누른다. 정리 결과를 돌려준다."""
    watched = WatchedGuard()
    monkeypatch.setattr(st, "guard", watched)
    apply_db = o.change.apply_db
    done: list[dict] = []
    worker = threading.Thread(target=lambda: done.append(o.db.missing_records(False)))
    gap: list[bool] = []

    def between(job):
        assert guard.checking  # 파일 변경이 자리 잠금을 쥐고 있다
        assert o.db.missing_records() == {"sessions": 1, "merges": 0, "total": 1}  # 잠금 없이 세면 파일 없는 기록이다
        worker.start()
        reached = watched.asked.wait(10)
        worker.join(0.2)
        gap.append(reached and worker.is_alive() and not done)  # 정리는 잠금 앞에서 기다린다
        # 기다리는 정리가 DB를 쥐고 있으면 이 변경과 서로 막힌다(잠금 순서는 자리 잠금 다음 DB)
        if not o.db._lock.acquire(timeout=5):
            raise AssertionError("정리가 DB를 쥔 채 자리 잠금을 기다린다")
        o.db._lock.release()
        apply_db(job)

    monkeypatch.setattr(o.change, "apply_db", between)
    send()
    worker.join(10)
    assert gap == [True] and not worker.is_alive()
    return done[0]


def test_cleanup_during_an_archive_delete_does_not_remove_the_session(own, monkeypatch):
    result = cleanup_in_the_gap(own, monkeypatch, lambda: own.send(
        "archive", "delete", "chzzk/old/broadcast.mp4", expected=stamp(own.path.stat()), delete_mode="permanent"))
    assert result == NONE
    assert own.db.get_session(own.sid)["archived_at"]


def test_cleanup_during_a_rename_does_not_remove_the_session(own, monkeypatch):
    result = cleanup_in_the_gap(own, monkeypatch, lambda: own.send(
        "user", "rename", "chzzk/old/broadcast.mp4", dest="chzzk/old/renamed.mp4"))
    assert result == NONE
    assert own.db.get_session(own.sid)["output_path"] == str(own.folder / "renamed.mp4")


def test_cleanup_takes_the_guard_before_the_db_and_in_small_turns(own, monkeypatch):
    """후보는 자리 잠금 없이 고르고, 지울 때만 자리 잠금 → DB 순서로 나눠 잡는다. 결과는 한 번에 판정한 것과 같다."""
    db = own.db
    made = {}
    for name in ("gone1", "gone2", "gone3", "kept", "piece-kept", "piece-gone", "archived", "running", "open"):
        made[name] = db.create_session(channel_id=CHANNEL, live_id=name, finalize_status="done",
                                       ended_at=None if name == "open" else st.now_iso(),
                                       output_path=str(own.folder / f"{name}.mp4"))
    (own.folder / "kept.mp4").write_bytes(b"x")
    db.handle_file_change("delete", str(own.folder / "archived.mp4"), archived=True)
    merge = lambda name, sids, status="done": db.create_merge(  # noqa: E731
        platform="chzzk", channel_id=CHANNEL, live_id=name, session_ids=sids, fragment_dir="parts", status=status,
        output_path=str(own.folder / f"{name}.mp4"))
    merge_gone = merge("m-gone", [made["piece-gone"]])           # 합본도 없다: 합본과 조각 모두 지운다
    merge_gone2 = merge("m-gone2", [])
    merge_live = merge("m-live", [made["running"]], "running")   # 진행 중인 합치기의 조각은 남긴다
    (own.folder / "m-kept.mp4").write_bytes(b"x")
    merge_kept = merge("m-kept", [made["piece-kept"]])           # 합본이 남아 있으면 조각 기록을 남긴다

    expected = db.missing_records()
    assert expected == {"sessions": 4, "merges": 2, "total": 6}

    watched = WatchedGuard()
    monkeypatch.setattr(st, "guard", watched)
    monkeypatch.setattr(st.Store, "MISSING_CLEAN_CHUNK", 2)
    order: list[bool] = []
    real_tx = db.tx

    def tx():
        order.append(guard.checking)  # DB 트랜잭션을 열 때 이 스레드가 자리 잠금을 쥐고 있는가
        return real_tx()

    monkeypatch.setattr(db, "tx", tx)
    assert db.missing_records() == expected
    assert watched.times == 0 and order == []  # 세기만 할 때는 자리 잠금도 트랜잭션도 없다

    assert db.missing_records(False) == expected
    assert watched.times == 3 and order == [True, True, True]  # 세션 4건은 2건씩 두 번, 합치기 2건은 한 번
    assert not guard.checking
    left = {name for name, sid in made.items() if db.get_session(sid) is not None}
    assert left == {"kept", "piece-kept", "archived", "running", "open"}
    assert db.get_session(own.sid) is not None and db.get_merge(own.mid) is not None  # 파일이 있는 처음 두 줄
    assert [db.get_merge(m) is not None for m in (merge_gone, merge_gone2, merge_live, merge_kept)] == [False, False, True, True]
    assert db.missing_records() == NONE


def test_cleanup_judges_its_candidates_again_under_the_guard(own, monkeypatch):
    """후보로 고른 뒤 잠금을 잡기 전에 사정이 바뀐 기록은 지우지 않는다(파일이 돌아옴, 남아 있는 합본의 조각이 됨)."""
    db = own.db
    back, piece, gone = (db.create_session(channel_id=CHANNEL, live_id=name, ended_at=st.now_iso(), finalize_status="done",
                                           output_path=str(own.folder / f"{name}.mp4")) for name in ("back", "piece", "gone"))
    assert db.missing_records()["sessions"] == 3

    def changed():
        (own.folder / "back.mp4").write_bytes(b"x")
        (own.folder / "whole.mp4").write_bytes(b"x")
        db.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="whole", session_ids=[piece], fragment_dir="parts",
                        status="done", output_path=str(own.folder / "whole.mp4"))

    monkeypatch.setattr(st, "guard", WatchedGuard(changed))
    assert db.missing_records(False) == {"sessions": 1, "merges": 0, "total": 1}
    assert [db.get_session(sid) is not None for sid in (back, piece, gone)] == [True, True, False]


@pytest.mark.parametrize("wait", ["unlink", "fsync"])
def test_recording_chooses_during_delete(own, monkeypatch, wait):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from live_recorder.core.naming import unique_path

    entered, resume = threading.Event(), threading.Event()
    real = getattr(os, wait)

    def slow(*args, **kwargs):
        entered.set()
        assert resume.wait(10)
        return real(*args, **kwargs)

    def choose():
        with guard.reserve() as lock:
            return unique_path(own.folder, own.path.name, reservation=lock)

    fm = own.change.fm
    key = fm.roots()[0].key
    monkeypatch.setattr(os, wait, slow)
    with ThreadPoolExecutor(2) as pool:
        job = pool.submit(own.send, "archive", "delete", "chzzk/old/broadcast.mp4",
                          expected=stamp(own.path.stat()), delete_mode="permanent")
        try:
            assert entered.wait(5)
            picked = pool.submit(choose).result(timeout=2)
            if wait == "fsync":
                assert picked != own.path
                assert own.db.missing_records(False) == NONE
                (own.folder.parent / "other").mkdir()
                for fn, args in [(fm.rename, ("old", "new")), (fm.move, (["old"], key, "other")),
                                 (fm.delete, (["old"], "permanent", False)),
                                 (fm.mkdir, ("old", own.path.name))]:
                    with pytest.raises(files.FileError) as err:
                        fn(key, *args)
                    assert err.value.status == 423
                with pytest.raises(files.FileError) as err:
                    fm.delete(key, ["old/broadcast.mp4"], "permanent", False)
                assert err.value.status == 404
            else:
                assert picked == own.path
        finally:
            resume.set()
        job.result()
    assert own.db.get_session(own.sid)["archived_at"]


def test_folder_sync_protects_records_and_keeps_new_session(own, monkeypatch):
    import os

    created = []
    other = own.folder.parent / "other.mp4"

    def sync(fd):
        assert not guard.checking
        assert own.db.missing_records(False) == NONE
        if not created:
            created.append(own.db.create_session(channel_id=CHANNEL, live_id="3", output_path=str(other)))
            own.db.handle_file_change("rename", str(other), str(other.with_name("later.mp4")))

    monkeypatch.setattr(os, "fsync", sync)
    own.send("user", "rename", "chzzk/old", dest="chzzk/new")
    assert own.db.get_session(created[0])["output_path"] == str(other.with_name("later.mp4"))
    for row in rows(own):
        assert row["output_path"].startswith(str(own.folder.parent / "new") + "/")


@pytest.mark.parametrize("op", ["rename", "move", "delete"])
@pytest.mark.parametrize("point", ["normal", "sync", "placed", "after_crash"])
def test_records_in_recreated_folder(own, tmp_path, monkeypatch, op, point):
    """원래 폴더를 새로 쓰는 녹화와 합치기는 복구 때도 옮기거나 지우지 않는다."""
    import os
    from live_recorder.core.naming import unique_path

    class Crash(BaseException):
        pass

    db = own.db
    parent = own.folder.parent
    (parent / "box").mkdir()
    dest = parent / ("box/new" if op == "move" else "new")
    kwargs = dict(delete_mode="permanent") if op == "delete" else dict(dest=str(dest.relative_to(own.root)))
    db.update_merge(own.mid, fragment_dir=str(own.folder / "parts"))
    sid = db.create_session(channel_id=CHANNEL, live_id="3", output_path=str(parent / "other.mp4"))
    mid = db.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="4", session_ids=[],
                          output_path=str(parent / "other-merge.mp4"), fragment_dir=str(parent / "fragments"))
    fresh = []
    real = os.fsync

    def recreate():
        with guard.reserve() as lock:
            path = unique_path(own.folder, "fresh.mp4", reservation=lock)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            fresh.append(db.create_session(channel_id=CHANNEL, live_id="9", output_path=str(path)))
        merged = own.folder / "fresh-merge.mp4"
        merged.touch()
        fresh.append(db.create_merge(platform="chzzk", channel_id=CHANNEL, live_id="10", session_ids=[],
                                     output_path=str(merged), fragment_dir=str(own.folder / "fresh-parts")))
        db.update_session(sid, output_path=str(own.folder / "changed.mp4"))
        db.update_merge(mid, output_path=str(own.folder / "changed-merge.mp4"),
                        fragment_dir=str(own.folder / "changed-parts"))

    def sync(fd):
        if not fresh and not guard.checking:
            if point == "after_crash":
                raise Crash
            recreate()
            if point == "sync":
                raise Crash
        real(fd)

    def stop(job):
        assert job.phase == "placed"
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        if point == "normal":
            own.send("user", op, "chzzk/old", **kwargs)
        else:
            if point == "placed":
                patch.setattr(own.change, "apply_db", stop)
            with pytest.raises(Crash):
                own.send("user", op, "chzzk/old", **kwargs)
    if point != "normal":
        own.journal.close()
        if point == "after_crash":
            recreate()
        own.change.restore(tmp_path / "data")
        with LinkJournal(tmp_path / "data", "next") as journal:
            journal.recover({"file_change": own.change.recover})
            assert journal._db.execute("SELECT phase FROM operations").fetchone()[0] == "done"
    assert fresh
    for row, name in [(db.get_session(fresh[0]), "fresh"), (db.get_merge(fresh[1]), "fresh-merge"),
                      (db.get_session(sid), "changed"), (db.get_merge(mid), "changed-merge")]:
        assert row["output_path"] == str(own.folder / (name + ".mp4"))
        assert not row["deleted_in_app_at"]
    assert (own.folder / "fresh.mp4").is_file() and (own.folder / "fresh-merge.mp4").is_file()
    assert db.get_merge(fresh[1])["fragment_dir"] == str(own.folder / "fresh-parts")
    assert db.get_merge(mid)["fragment_dir"] == str(own.folder / "changed-parts")
    if op == "delete":
        assert all(row["deleted_in_app_at"] for row in rows(own))
    else:
        assert_back(own, str(dest.relative_to(parent)))
        assert db.get_merge(own.mid)["fragment_dir"] == str(dest / "parts")


def test_recreated_folder_skips_changed_paths_even_for_selected_rows(own, monkeypatch):
    import os

    db = own.db
    changed = str(own.folder / "different.mp4")
    parts = str(own.folder / "replacement-parts")
    db.update_session(own.sid, final_path=str(own.path))

    def sync(fd):
        assert not guard.checking
        db.update_session(own.sid, final_path=changed)
        db.update_merge(own.mid, fragment_dir=parts)

    monkeypatch.setattr(os, "fsync", sync)
    own.send("user", "rename", "chzzk/old", dest="chzzk/new")
    session, merge = rows(own)
    assert session["output_path"] == str(own.path) and session["final_path"] == changed
    assert merge["output_path"] == str(own.merged) and merge["fragment_dir"] == parts


def test_done_folder_change_with_empty_targets_keeps_new_records(own, tmp_path):
    """완료 줄만 남고 앱 DB 반영이 사라져도 빈 대상 목록을 이전 판의 기록과 구별한다."""
    folder = own.folder.parent / "empty"
    folder.mkdir()
    own.send("user", "rename", "chzzk/empty", dest="chzzk/new")
    folder.mkdir()
    path = folder / "fresh.mp4"
    path.touch()
    sid = own.db.create_session(channel_id=CHANNEL, live_id="3", output_path=str(path))
    with own.db.tx() as db:
        db.execute("DELETE FROM applied_file_changes")
    own.change.restore_done(tmp_path / "data")
    assert own.db.get_session(sid)["output_path"] == str(path)
