"""파일 변경 접점의 실행과 중단 복구."""

import time
from types import SimpleNamespace

import pytest

from live_recorder import files
from live_recorder.core import link
from live_recorder.core.pathguard import guard
from live_recorder.instance.link_journal import LinkJournal


@pytest.fixture
def env(tmp_path):
    from live_recorder.instance.file_change import FileChanges

    root = tmp_path / "record"
    own = root / "own"
    own.mkdir(parents=True)
    calls = []
    active = []
    settings = SimpleNamespace(fm_enabled=True, fm_readonly=False, fm_trash=False)
    def changed(*args):
        assert guard.checking
        calls.append(args)

    fm = files.FileManager(tmp_path / "data", lambda: [(str(own), "own", "platform")],
                           active.copy, on_change=changed)
    with LinkJournal(tmp_path / "data", link.new_boot(time.time_ns())) as journal:
        service = FileChanges("own", root, fm, lambda: settings)
        try:
            e = SimpleNamespace(**locals())
            yield e
        finally:
            service.close()
            e.journal.close()


def send(e, op, path="own/a", *, actor="user", number=None, **kwargs):
    body = link.FILE_CHANGE.build(op=op, path=path, actor=actor, request_id=number or op, **kwargs)
    return link.FILE_CHANGE_RESULT.build(**e.service.handle(e.journal, body))


def test_user_changes(env):
    e = env
    (e.own / "a").touch()
    assert send(e, "mkdir", "own/sub")["ok"]
    assert send(e, "rename", dest="own/b")["dest"] == "own/b"
    assert send(e, "move", "own/b", dest="own/sub/b")["ok"]
    assert send(e, "delete", "own/sub/b", delete_mode="permanent")["ok"]
    assert list((e.own / "sub").iterdir()) == []
    assert [c[0] for c in e.calls] == ["rename", "move", "delete"]


def test_retry_and_conflict(env):
    (env.own / "a").touch()
    first = send(env, "rename", dest="own/b")
    assert first["ok"]
    assert send(env, "rename", dest="own/b") == first
    assert send(env, "rename", dest="own/c")["reason"] == "conflict"
    assert len(env.calls) == 1


@pytest.mark.parametrize("target", ["a", "b"])
def test_active(env, target):
    (env.own / "a").touch()
    env.active.append(env.own / target)
    assert send(env, "rename", dest="own/b")["reason"] == "in_use"
    assert (env.own / "a").exists()


@pytest.mark.parametrize("path", ["own//a", "own/./a", "own/a/", "own/../own/a", "/own/a", "own/.hidden/a",
                                  "own/link/a", "own/alias", "own", "own/downloads", "own/channel"])
def test_path_refusals(env, path):
    for name in ("downloads", "channel", ".hidden"):
        (env.own / name).mkdir()
    (env.own / "a").touch()
    (env.own / ".hidden/a").touch()
    (env.own / "alias").symlink_to("a")
    (env.own / "link").symlink_to(".")
    env.fm._roots_source = lambda: [(str(env.own / "channel"), "channel", "channel")]
    env.fm._protected = lambda: [env.own / "downloads"]
    assert not send(env, "delete", path, delete_mode="permanent")["ok"]
    assert (env.own / "a").exists() and (env.own / "alias").is_symlink()
    assert not env.calls


@pytest.mark.parametrize("src,dst", [("other/a", "own/b"), ("own/a", "other/b")])
def test_owner(env, src, dst):
    (env.root / "other").mkdir()
    (env.root / src).touch()
    assert send(env, "move", src, dest=dst)["reason"] == "not_owner"
    assert (env.root / src).exists()


def test_trash_and_inbox(env):
    for name in (".trash", ".reencode-inbox"):
        (env.own / name).mkdir()
        (env.own / name / "a").touch()
    assert send(env, "move", "own/.trash/a", dest="own/a")["ok"]
    assert not send(env, "delete", "own/.reencode-inbox/a", delete_mode="permanent")["ok"]
    assert (env.own / ".reencode-inbox/a").exists()


def test_link_destination(env):
    (env.own / "a").touch()
    (env.own / "b").symlink_to("a")
    assert send(env, "rename", dest="own/b")["reason"] == "refused"
    assert (env.own / "b").is_symlink()


def expected(path):
    st = path.stat()
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


@pytest.mark.parametrize("actor", ["user", "archive", "reencode"])
@pytest.mark.parametrize("field", ["dev", "ino", "size", "mtime_ns", "absent"])
def test_expected(env, actor, field):
    src = env.own / "a"
    src.touch()
    kwargs = {}
    if field != "absent":
        data = expected(src)
        data[field] += 1
        kwargs["expected"] = data
    result = send(env, "delete", actor=actor, delete_mode="permanent", **kwargs)
    if field == "absent" and actor == "user":
        assert result["ok"] and not src.exists()
    else:
        assert result["reason"] == ("refused" if field == "absent" else "changed")
        assert src.exists() and not env.calls


@pytest.mark.parametrize("actor", ["archive", "reencode"])
@pytest.mark.parametrize("op", ["move", "delete"])
def test_no_service_folder_changes(env, actor, op):
    src = env.own / "a"
    src.mkdir()
    kwargs = dict(dest="own/b") if op == "move" else dict(delete_mode="permanent")
    result = send(env, op, actor=actor, expected=expected(src), **kwargs)
    assert result["reason"] == "refused" and src.is_dir()


@pytest.mark.parametrize("flag", ["fm_enabled", "fm_readonly"])
def test_user_only_settings(env, flag):
    src = env.own / "a"
    src.touch()
    setattr(env.settings, flag, flag == "fm_readonly")
    assert send(env, "delete", delete_mode="permanent")["reason"] == "refused"
    assert send(env, "delete", actor="archive", number="other", expected=expected(src),
                delete_mode="permanent")["ok"]
    assert not src.exists()


@pytest.mark.parametrize("trash", [False, True])
def test_delete_mode(env, trash):
    src = env.own / "a"
    src.touch()
    env.settings.fm_trash = trash
    assert send(env, "delete")["reason"] == "refused"
    assert send(env, "delete", number="wrong", delete_mode="permanent" if trash else "trash")["reason"] == "refused"
    assert src.exists()
    assert send(env, "delete", number="right", delete_mode="trash" if trash else "permanent")["ok"]
    assert not src.exists() and (env.own / ".trash/a").exists() == trash


def test_delete_mode_archive_permanent_ignores_trash_only(env):
    """archive의 permanent만 휴지통 설정과 무관하게 허용하고, 다른 주체와 그 밖의 방식은 그대로 검사한다."""
    src = env.own / "a"
    src.write_bytes(b"video")
    env.settings.fm_trash = True
    exp = expected(src)
    # user·reencode는 휴지통이 켜져 있으면 permanent가 여전히 거부된다
    assert send(env, "delete", actor="user", number="u1", delete_mode="permanent")["reason"] == "refused"
    assert send(env, "delete", actor="reencode", number="r1", expected=exp, delete_mode="permanent")["reason"] == "refused"
    assert send(env, "delete", actor="archive", number="a0", expected=exp)["reason"] == "refused"
    assert src.exists()
    # archive의 permanent는 휴지통이 켜져 있어도 바로 지우고 .trash에 남기지 않는다
    assert send(env, "delete", actor="archive", number="a1", expected=exp, delete_mode="permanent")["ok"]
    assert not src.exists() and not (env.own / ".trash").exists()
    # user의 trash는 그대로 휴지통으로 간다
    user_file = env.own / "u"
    user_file.write_bytes(b"user")
    assert send(env, "delete", path="own/u", actor="user", number="u2", delete_mode="trash")["ok"]
    assert not user_file.exists() and (env.own / ".trash/u").exists()
    # archive의 trash는 휴지통 설정을 그대로 따른다(켜짐이면 휴지통, 꺼짐이면 거부)
    legacy_on = env.own / "legacy_on"
    legacy_on.write_bytes(b"old")
    assert send(env, "delete", path="own/legacy_on", actor="archive", number="a2",
                expected=expected(legacy_on), delete_mode="trash")["ok"]
    assert not legacy_on.exists() and (env.own / ".trash/legacy_on").exists()
    env.settings.fm_trash = False
    legacy_off = env.own / "legacy_off"
    legacy_off.write_bytes(b"old2")
    assert send(env, "delete", path="own/legacy_off", actor="archive", number="a3",
                expected=expected(legacy_off), delete_mode="trash")["reason"] == "refused"
    assert send(env, "delete", path="own/legacy_off", actor="reencode", number="r2",
                expected=expected(legacy_off), delete_mode="trash")["reason"] == "refused"
    assert legacy_off.exists()


def reserve(env, dest="own/b", *, number="reserve", rid="r"):
    src = env.own / "a"
    if not src.exists():
        src.write_bytes(b"source")
    return send(env, "reserve", actor="reencode", expected=expected(src), dest=dest,
                number=number, reservation_id=rid)


def test_reservation(env):
    from unittest.mock import Mock
    from live_recorder.recording import engine, merge

    assert reserve(env)["ok"]
    src = env.own / "a"
    assert {src, env.own / "b"} <= set(guard.paths())
    assert reserve(env, number="second", rid="s")["reason"] == "in_use"
    assert send(env, "delete", delete_mode="permanent")["reason"] == "in_use"
    with pytest.raises(files.FileError) as exc:
        env.fm.delete(env.fm.roots()[0].key, ["a"], "permanent", False)
    assert exc.value.status == 423
    store = Mock(merges_for_live=lambda *_: [], sessions_of_live=lambda *_: [dict(id=1, output_path=str(src))],
                 past_hold=lambda *_: False)
    merger = merge.Merger(engine.AppConfig(env.tmp_path / "data", env.root), store)
    with pytest.raises(merge.MergeError) as exc:
        merger.enqueue("own", "id", "live")
    assert exc.value.status == 409
    store.create_merge.assert_not_called()
    env.service.close()
    assert src not in guard.paths()
    env.service.restore(env.tmp_path / "data")
    assert {src, env.own / "b"} <= set(guard.paths())
    for n in ("one", "two"):
        assert send(env, "release", actor="reencode", number=n, reservation_id="r", expected=expected(src))["ok"]
    env.service.close()
    env.service.restore(env.tmp_path / "data")
    assert src not in guard.paths()
    assert send(env, "delete", number="again", delete_mode="permanent")["ok"]


@pytest.mark.parametrize("name", ["a", "b"])
def test_reserve_busy(env, name):
    env.active.append(env.own / name)
    assert reserve(env)["reason"] == "in_use"
    assert env.own / "a" not in guard.paths()


def test_release_other(env):
    assert reserve(env)["ok"]
    assert not send(env, "release", actor="reencode", path="own/x", reservation_id="r",
                    expected=expected(env.own / "a"))["ok"]
    assert env.own / "a" in guard.paths()


def prepare(e, dest="own/b"):
    assert reserve(e, dest)["ok"]
    inbox = e.own / ".reencode-inbox/result"
    inbox.parent.mkdir(exist_ok=True)
    inbox.write_bytes(b"result")
    return dict(actor="reencode", dest=dest, inbox="own/.reencode-inbox/result", reservation_id="r",
                expected=expected(e.own / "a"), result_expected=expected(inbox))


@pytest.mark.parametrize("op,dest", [("publish", "own/b"), ("replace", "own/b"), ("replace", "own/a")])
def test_publish_replace(env, op, dest):
    from live_recorder.core import store
    from conftest import CHANNEL

    kwargs = prepare(env, dest)
    src = env.own / "a"
    dst = env.root / dest
    db = store.Store(env.tmp_path / "record.sqlite3", env.root)
    try:
        db.add_channel(CHANNEL, "시험", output_dir="own")
        sid = db.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=store.now_iso(),
                                finalize_status="done", output_path=str(src), final_path=str(src))

        def changed(action, old, new):
            assert guard.checking and action == "rename" and src.exists()
            assert dst.read_bytes() == b"result"
            db.handle_file_change(action, old, new)

        env.fm.on_change = changed
        result = send(env, op, **kwargs)
        assert result["ok"] and result["dest"] == dest
        assert send(env, op, **kwargs) == result
        assert dst.read_bytes() == b"result" and not (env.root / kwargs["inbox"]).exists()
        if op == "publish":
            assert src.read_bytes() == b"source"
        elif src != dst:
            assert not src.exists()
        row = db.get_session(sid)
        assert row["final_path"] == row["output_path"] == str(src if op == "publish" else dst)
        assert row["deleted_in_app_at"] is None
        assert not ({src, dst} & set(guard.paths()))
        env.service.close()
        env.service.store = db
        env.service.restore(env.tmp_path / "data")
        assert src not in guard.paths()
    finally:
        db.close()


@pytest.mark.parametrize("field", ["dev", "ino", "size", "mtime_ns"])
def test_result_expected(env, field):
    kwargs = prepare(env)
    kwargs["result_expected"][field] += 1
    assert send(env, "replace", **kwargs)["reason"] == "changed"
    assert (env.own / "a").exists() and (env.root / kwargs["inbox"]).exists()


@pytest.mark.parametrize("case,reason", [
    ("collision", "exists"), ("merged", "changed"), ("other", "refused"), ("dest", "refused"),
    ("missing", "refused"), ("outside", "refused"), ("link", "refused"), ("hardlink", "refused"),
    ("busy", "in_use"), ("device", "cross_device"), ("same", "exists")])
def test_publish_refused(env, monkeypatch, case, reason):
    import errno
    import os
    kwargs = prepare(env, "own/a" if case == "same" else "own/b")
    src = env.own / "a"
    result = env.root / kwargs["inbox"]
    if case == "collision":
        (env.own / "b").write_bytes(b"other")
    if case == "merged":
        (env.own / "merged").write_bytes(b"merged")
        (env.own / "merged").replace(src)
        kwargs["expected"] = expected(src)
    if case == "other":
        kwargs["reservation_id"] = "other"
    if case == "dest":
        kwargs["dest"] = "own/other"
    if case == "missing":
        del kwargs["result_expected"]
    if case == "outside":
        kwargs["inbox"] = "own/result"
        result = result.rename(env.own / "result")
    if case == "link":
        target = result.rename(result.with_name("other"))
        result.symlink_to(target)
    if case == "hardlink":
        os.link(result, env.own / "link")
    if case == "busy":
        env.active.append(src)
    if case == "device":
        def fail(*args):
            raise OSError(errno.EXDEV, "")
        monkeypatch.setattr(files, "_renameat2", fail)
    assert send(env, "replace" if case == "merged" else "publish", **kwargs)["reason"] == reason
    assert src.read_bytes() == (b"merged" if case == "merged" else b"source")
    assert result.read_bytes() == b"result" and not env.calls
    if case == "collision":
        assert (env.own / "b").read_bytes() == b"other"
    else:
        assert not (env.own / "b").exists()


class Crash(BaseException):
    """완료 처리를 거치지 않는 중단을 흉내 낸다."""


def reboot(e):
    e.service.close()
    directory = e.tmp_path / "data"
    e.service.restore(directory)
    e.journal.close()
    e.journal = LinkJournal(directory, link.new_boot(time.time_ns()))
    e.journal.recover({"file_change": e.service.recover})


@pytest.mark.parametrize("op,dest", [("replace", "own/b"), ("replace", "own/a"),
                                      ("publish", "own/b"), ("rename", "own/b")])
@pytest.mark.parametrize("point", ["before", "after", "placed", "complete"])
def test_crash(env, monkeypatch, op, dest, point):
    e = env
    src = e.own / "a"
    src.write_bytes(b"source")
    kwargs = dict(dest=dest) if op == "rename" else prepare(e, dest)
    advance = e.journal.advance

    def interrupt(job, phase, intent=None):
        if point == "after" and phase == "placed":
            raise Crash
        advance(job, phase, intent)
        if (point == "before" and phase == "ready") or point == phase:
            raise Crash

    def stop(*args):
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(e.journal, "advance", interrupt)
        if point == "complete":
            m.setattr(e.journal, "complete", stop)
        with pytest.raises(Crash):
            send(e, op, **kwargs)
    reboot(e)
    result = send(e, op, **kwargs)
    if point == "before":
        assert result["reason"] == "error" and not e.calls
        assert src.read_bytes() == b"source"
        if op != "rename":
            assert src in guard.paths()
    else:
        assert result["ok"] and result["dest"] == dest
        assert (e.root / dest).read_bytes() == (b"source" if op == "rename" else b"result")
        if src != e.root / dest:
            assert src.exists() == (op == "publish")
        if op != "publish":
            assert e.calls[-1] == ("rename", str(src), str(e.root / dest))
        assert src not in guard.paths()
    assert result == send(e, op, **kwargs)


@pytest.mark.parametrize("changed", [False, True])
def test_interrupted_unlink(env, monkeypatch, changed):
    import os
    kwargs = prepare(env)
    src = env.own / "a"
    def stop(*args, **kw):
        assert env.calls and src.exists()
        raise Crash
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", stop)
        with pytest.raises(Crash):
            send(env, "replace", **kwargs)
    if changed:
        src.write_bytes(b"new video")
    reboot(env)
    result = send(env, "replace", **kwargs)
    if changed:
        assert result["reason"] == "unknown" and src.read_bytes() == b"new video"
    else:
        assert result["ok"] and not src.exists()


def test_exception_finishes_job(env):
    src = env.own / "a"
    src.touch()
    def fail(*args):
        raise RuntimeError
    env.fm.on_change = fail
    assert send(env, "rename", dest="own/b")["reason"] == "unknown"
    assert send(env, "rename", dest="own/b")["reason"] == "unknown"


def test_recent_db_restore(env, monkeypatch):
    import live_recorder.instance.file_change as changes
    (env.own / "a").touch()
    assert send(env, "rename", dest="own/b")["ok"]
    env.calls.clear()
    reboot(env)
    assert env.calls == [("rename", str(env.own / "a"), str(env.own / "b"))]
    env.calls.clear()
    now = time.time()
    monkeypatch.setattr(changes.time, "time", lambda: now + 86401)
    reboot(env)
    assert not env.calls


def test_db_once_per_change(env):
    from conftest import CHANNEL
    from live_recorder.core import store

    db = store.Store(env.tmp_path / "record.sqlite3", env.root)
    try:
        db.add_channel(CHANNEL, "시험", output_dir="own")
        def record():
            return db.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=store.now_iso(),
                                     finalize_status="done", output_path=str(env.own / "a"))
        old = record()
        db.handle_file_change("delete", str(env.own / "a"), change_id="first")
        new = record()
        db.handle_file_change("delete", str(env.own / "a"), change_id="first")
        assert db.get_session(old)["deleted_in_app_at"]
        assert db.get_session(new)["deleted_in_app_at"] is None
    finally:
        db.close()


@pytest.mark.parametrize("mode,folder", [("permanent", True), ("permanent", False), ("trash", False)])
def test_interrupted_delete(env, monkeypatch, mode, folder):
    src = env.own / "a"
    if folder:
        src.mkdir()
    else:
        src.touch()
    env.settings.fm_trash = mode == "trash"
    def stop(*args):
        raise Crash
    env.fm.on_change = stop
    with pytest.raises(Crash):
        send(env, "delete", delete_mode=mode)
    assert not src.exists()
    env.fm.on_change = lambda *args: env.calls.append(args)
    reboot(env)
    assert send(env, "delete", delete_mode=mode)["ok"]
    assert env.calls == [("delete", str(src), None)]
    if folder:
        env.fm.cleanup_pending()
        assert not list((env.own / files.PENDING_DIR).iterdir())


def test_busy_and_serial(env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, resume = Event(), Event()
    def wait(*args):
        entered.set()
        assert resume.wait(10)
    env.fm.on_change = wait
    (env.own / "a").touch()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(send, env, "rename", dest="own/b")
        try:
            assert entered.wait(10)
            assert send(env, "rename", dest="own/b")["reason"] == "busy"
            assert send(env, "rename", dest="own/c")["reason"] == "conflict"
            second = pool.submit(send, env, "mkdir", "own/folder")
            assert not (env.own / "folder").exists()
        finally:
            resume.set()
        assert first.result()["ok"] and second.result()["ok"]


def failing(real, times):
    """times번(음수면 늘) 권한 오류를 낸 뒤 원래 함수로 넘긴다."""
    import errno
    left = [times]

    def call(*args, **kwargs):
        if left[0]:
            left[0] -= 1
            raise PermissionError(errno.EACCES, "")
        return real(*args, **kwargs)

    return call


@pytest.mark.parametrize("op", ["rename", "move", "delete", "trash"])
@pytest.mark.parametrize("times", [1, -1])
def test_error_after_change(env, op, times):
    """파일을 바꾼 뒤의 오류는 바뀌지 않았다는 까닭으로 답하지 않는다."""
    src = env.own / "a"
    src.touch()
    (env.own / "sub").mkdir()
    env.settings.fm_trash = op == "trash"
    kwargs = dict(delete_mode="trash") if op == "trash" else dict(delete_mode="permanent") if op == "delete" else \
        dict(dest="own/b" if op == "rename" else "own/sub/a")
    env.fm.on_change = failing(env.fm.on_change, times)
    name = "delete" if op == "trash" else op
    result = send(env, name, **kwargs)
    assert not src.exists()
    if times == 1:
        assert result["ok"] and [c[:2] for c in env.calls] == [(name, str(src))]
    else:
        assert result["reason"] == "unknown" and not env.calls
    assert send(env, name, **kwargs) == result
    env.calls.clear()
    reboot(env)
    # 판정하지 못한 줄은 다시 실행하지도, 하루 안의 DB 반영에 넣지도 않는다.
    assert [c[:2] for c in env.calls] == ([(name, str(src))] if times == 1 else [])
    assert send(env, name, **kwargs) == result


@pytest.mark.parametrize("step", ["fsync", "record", "unlink"])
@pytest.mark.parametrize("times", [1, -1])
def test_error_after_placing(env, monkeypatch, step, times):
    import os
    kwargs = prepare(env)
    src, dst = env.own / "a", env.own / "b"
    with monkeypatch.context() as m:
        if step == "record":
            env.fm.on_change = failing(env.fm.on_change, times)
        else:
            m.setattr(os, step, failing(getattr(os, step), times))
        result = send(env, "replace", **kwargs)
    assert dst.read_bytes() == b"result" and not (env.root / kwargs["inbox"]).exists()
    if times == 1:
        assert result["ok"] and not src.exists() and src not in guard.paths()
        # 저장소 없이 받는 시험용 기록에는 같은 반영이 다시 올 수 있다. 저장소는 변경 번호로 한 번만 받는다.
        assert set(env.calls) == {("rename", str(src), str(dst))}
    else:
        # 마저 하지 못한 일은 남기고, 예약은 허브가 놓을 때까지 쥔다.
        assert result["reason"] == "unknown" and {src, dst} <= set(guard.paths())
        assert src.exists() == (step != "fsync") and bool(env.calls) == (step != "record")
    assert send(env, "replace", **kwargs) == result
    reboot(env)
    assert (src in guard.paths()) == (times != 1)
    assert send(env, "replace", **kwargs) == result


def test_source_changed_after_placing(env):
    """새 이름을 놓은 뒤 원본이 달라졌으면 원본을 지우지 않고, 바뀌지 않았다고도 답하지 않는다."""
    kwargs = prepare(env)
    src, dst = env.own / "a", env.own / "b"
    env.fm.on_change = lambda *args: src.write_bytes(b"new video")
    result = send(env, "replace", **kwargs)
    assert result["reason"] == "unknown"
    assert src.read_bytes() == b"new video" and dst.read_bytes() == b"result"
    assert send(env, "replace", **kwargs) == result


def stop_before_placed(env, monkeypatch, *args, **kwargs):
    """파일을 바꾼 뒤 그 단계를 적기 전에 죽는다."""
    advance = env.journal.advance

    def interrupt(job, phase, intent=None):
        if phase == "placed":
            raise Crash
        advance(job, phase, intent)

    with monkeypatch.context() as m:
        m.setattr(env.journal, "advance", interrupt)
        with pytest.raises(Crash):
            send(env, *args, **kwargs)


def test_restart_leaves_a_changed_source_and_its_record(env, monkeypatch):
    """새 이름을 놓고 죽은 사이 원본이 달라졌으면 원본도 기록도 건드리지 않는다."""
    kwargs = prepare(env)
    src = env.own / "a"
    stop_before_placed(env, monkeypatch, "replace", **kwargs)
    src.write_bytes(b"new video")
    reboot(env)
    assert send(env, "replace", **kwargs)["reason"] == "unknown"
    assert src.read_bytes() == b"new video" and env.calls == []


def test_restart_finds_a_folder_moved_for_deletion(env, monkeypatch):
    folder = env.own / "a"
    folder.mkdir()
    (folder / "x").touch()
    stop_before_placed(env, monkeypatch, "delete", delete_mode="permanent")
    assert not folder.exists() and env.calls == []
    reboot(env)
    assert send(env, "delete", delete_mode="permanent")["ok"]
    assert env.calls[0][:2] == ("delete", str(folder))


def test_reserve_refuses_a_taken_result_name(env):
    (env.own / "b").write_bytes(b"other")
    assert reserve(env)["reason"] == "exists"
    assert env.own / "a" not in guard.paths()


def test_folder_purge_outside_turn(env, monkeypatch):
    """삭제 대기 폴더를 지우는 동안 결과는 이미 적혀 있고 다음 변경이 차례를 받는다."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, resume = Event(), Event()
    purge = env.fm._purge

    def wait(*args, **kwargs):
        entered.set()
        assert resume.wait(10)
        purge(*args, **kwargs)

    monkeypatch.setattr(env.fm, "_purge", wait)
    folder = env.own / "a"
    folder.mkdir()
    (folder / "x").touch()
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(send, env, "delete", delete_mode="permanent")
        try:
            assert entered.wait(10)
            assert send(env, "delete", delete_mode="permanent")["ok"]
            assert send(env, "mkdir", "own/next")["ok"]
            assert list((env.own / files.PENDING_DIR).iterdir())
        finally:
            resume.set()
        assert first.result()["ok"]
    assert not folder.exists() and not list((env.own / files.PENDING_DIR).iterdir())


@pytest.mark.parametrize("op", ["mkdir", "rename", "move", "delete", "trash", "publish", "replace"])
def test_folder_synced_before_next_step(env, monkeypatch, op):
    """끝난 줄은 기동 때 다시 반영하므로 바뀐 폴더를 내려 쓴 뒤에 다음 단계를 적는다."""
    import os
    (env.own / "sub").mkdir()
    env.settings.fm_trash = op == "trash"
    if op in ("publish", "replace"):
        kwargs = prepare(env)
    else:
        (env.own / "a").touch()
        kwargs = {"mkdir": {}, "rename": dict(dest="own/b"), "move": dict(dest="own/sub/a"),
                  "delete": dict(delete_mode="permanent"), "trash": dict(delete_mode="trash")}[op]
    seen = []
    advance, fsync = env.journal.advance, os.fsync

    def step(job, phase, intent=None):
        seen.append(phase)
        advance(job, phase, intent)

    def sync(fd):
        assert not guard.checking
        reserved = guard.paths()
        assert env.root / path in reserved
        if "dest" in kwargs:
            assert env.root / kwargs["dest"] in reserved
        if op == "trash":
            assert env.own / files.TRASH_DIR / "a" in reserved
        seen.append("sync")
        fsync(fd)

    monkeypatch.setattr(env.journal, "advance", step)
    monkeypatch.setattr(os, "fsync", sync)
    path = "own/new" if op == "mkdir" else "own/a"
    assert send(env, "delete" if op == "trash" else op, path, **kwargs)["ok"]
    assert "sync" in seen[seen.index("ready"):seen.index("placed")]


@pytest.mark.parametrize("squat", ["link", "file"])
def test_reserve_needs_inbox(env, squat):
    """결과를 받을 인수 폴더가 진짜 폴더가 아니면 예약하지 않는다."""
    inbox = env.own / ".reencode-inbox"
    if squat == "link":
        (env.root / "elsewhere").mkdir()
        inbox.symlink_to(env.root / "elsewhere")
    else:
        inbox.touch()
    assert reserve(env)["reason"] == "refused"
    assert not guard.paths() and not list((env.root / "elsewhere").iterdir()) if squat == "link" else not guard.paths()


def test_inbox_made_and_held(env):
    env.service.restore(env.tmp_path / "data")
    inbox = env.own / ".reencode-inbox"
    assert inbox.is_dir() and guard.paths() == [inbox]
    (inbox / "result").touch()
    key = env.fm.roots()[0].key
    with pytest.raises(files.FileError) as exc:
        env.fm.delete(key, [".reencode-inbox/result"], "permanent", False)
    assert exc.value.status == 423 and (inbox / "result").exists()
    env.service.close()
    assert not guard.paths()


def test_restore_without_owner_folder(env):
    env.own.rmdir()
    env.service.restore(env.tmp_path / "data")
    assert not guard.paths() and not env.own.exists()


def test_merged_over_original(env):
    """합본이 원본 이름을 다시 쓴 뒤에는 허브가 아는 전제로도 교체하지 않는다."""
    kwargs = prepare(env)
    src = env.own / "a"
    (env.own / "merged").write_bytes(b"merged")
    (env.own / "merged").replace(src)
    for op in ("replace", "publish"):
        assert send(env, op, number=op, **kwargs)["reason"] == "changed"
    assert src.read_bytes() == b"merged" and (env.root / kwargs["inbox"]).exists() and not (env.own / "b").exists()
    assert src in guard.paths() and not env.calls


def test_old_reservation_survives_restart(env, monkeypatch):
    import live_recorder.instance.file_change as changes
    assert reserve(env)["ok"]
    now = time.time()
    monkeypatch.setattr(changes.time, "time", lambda: now + 30 * 86400)
    reboot(env)
    assert {env.own / "a", env.own / "b"} <= set(guard.paths())
    assert send(env, "delete", delete_mode="permanent")["reason"] == "in_use"


@pytest.mark.parametrize("op", ["reserve", "release"])
def test_crash_in_reservation(env, monkeypatch, op):
    """결과를 적기 전에 죽은 예약과 해제는 하지 않은 것으로 답한다."""
    src = env.own / "a"
    src.write_bytes(b"source")
    if op == "release":
        assert reserve(env)["ok"]
    kwargs = dict(actor="reencode", reservation_id="r", expected=expected(src), number="work")
    if op == "reserve":
        kwargs["dest"] = "own/b"

    def stop(*args):
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(env.journal, "complete", stop)
        with pytest.raises(Crash):
            send(env, op, **kwargs)
    reboot(env)
    assert send(env, op, **kwargs)["reason"] == "error"
    assert (src in guard.paths()) == (op == "release")


@pytest.mark.parametrize("op", ["mkdir", "move", "delete", "trash"])
@pytest.mark.parametrize("point", ["before", "after", "placed"])
def test_crash_other_changes(env, monkeypatch, op, point):
    e = env
    src = e.own / "a"
    src.write_bytes(b"source")
    (e.own / "sub").mkdir()
    e.settings.fm_trash = op == "trash"
    path = "own/new" if op == "mkdir" else "own/a"
    kwargs = {"mkdir": {}, "move": dict(dest="own/sub/a"), "delete": dict(delete_mode="permanent"),
              "trash": dict(delete_mode="trash")}[op]
    name = "delete" if op == "trash" else op
    advance = e.journal.advance
    seen = []

    def interrupt(job, phase, intent=None):
        if point == "after" and phase == "placed":
            raise Crash
        advance(job, phase, intent)
        seen.append(phase)
        # 휴지통은 옮길 이름까지 적은 뒤, 옮기기 전에 멈춘다.
        if point == phase or (point == "before" and seen.count("ready") == (2 if op == "trash" else 1)):
            raise Crash

    with monkeypatch.context() as m:
        m.setattr(e.journal, "advance", interrupt)
        with pytest.raises(Crash):
            send(e, name, path, **kwargs)
    reboot(e)
    result = send(e, name, path, **kwargs)
    done = {"mkdir": (e.own / "new").is_dir(), "move": (e.own / "sub/a").exists(), "delete": not src.exists(),
            "trash": (e.own / ".trash/a").exists()}[op]
    assert done == (point != "before")
    if point == "before":
        assert result["reason"] == "error" and src.exists() and not e.calls
    elif (op, point) in (("mkdir", "after"), ("delete", "after")):
        # 만든 폴더와 지운 파일은 단계를 적기 전이면 이 요청이 한 일인지 알 수 없다. 다시 하지 않는다.
        assert result["reason"] == "unknown" and not e.calls
    else:
        assert result["ok"]
        assert [c[:2] for c in e.calls] == ([] if op == "mkdir" else [(name, str(src))])
    assert send(e, name, path, **kwargs) == result


def test_error_before_change(env, monkeypatch):
    """바꾸기 전에 난 알 수 없는 오류는 판정 불가가 아니라 하지 않은 것으로 답한다."""
    src = env.own / "a"
    src.touch()

    def fail(*args):
        raise RuntimeError

    with monkeypatch.context() as m:
        m.setattr(env.journal, "advance", fail)
        result = send(env, "rename", dest="own/b")
    assert result["reason"] == "error" and src.exists() and not env.calls
    assert send(env, "rename", dest="own/b") == result


def test_empty_work_number(env):
    (env.own / "a").touch()
    body = link.FILE_CHANGE.build(op="delete", path="own/a", actor="user", request_id="", delete_mode="permanent")
    assert env.service.handle(env.journal, body)["reason"] == "refused"
    assert (env.own / "a").exists()


def test_rename_stays_in_folder(env):
    (env.own / "a").touch()
    (env.own / "sub").mkdir()
    assert send(env, "rename", dest="own/sub/a")["reason"] == "refused"
    assert (env.own / "a").exists() and not (env.own / "sub/a").exists()


@pytest.mark.parametrize("actor,premise", [("archive", True), ("reencode", True), ("archive", False), ("user", True)])
def test_mkdir_only_by_user(env, actor, premise):
    kwargs = dict(expected=expected(env.own)) if premise else {}
    assert send(env, "mkdir", "own/new", actor=actor, **kwargs)["reason"] == "refused"
    assert not (env.own / "new").exists()


@pytest.mark.parametrize("op", ["publish", "replace"])
@pytest.mark.parametrize("found", ["nothing", "other"])
def test_recover_needs_result_at_dest(env, monkeypatch, op, found):
    """놓기 직전에 멈췄는데 결과가 인수 폴더에도 최종 이름에도 없으면 원본을 지우지 않는다."""
    kwargs = prepare(env)
    src, dst, result = env.own / "a", env.own / "b", env.root / kwargs["inbox"]
    advance = env.journal.advance

    def interrupt(job, phase, intent=None):
        advance(job, phase, intent)
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(env.journal, "advance", interrupt)
        with pytest.raises(Crash):
            send(env, op, **kwargs)
    result.unlink()
    if found == "other":
        dst.write_bytes(b"someone else")
    reboot(env)
    assert send(env, op, **kwargs)["reason"] == "unknown"
    assert src.read_bytes() == b"source" and not env.calls and src in guard.paths()


@pytest.mark.parametrize("op", ["rename", "delete"])
def test_recover_needs_moved_file(env, monkeypatch, op):
    """옮기기 직전에 멈췄는데 원본도 옮긴 것도 없으면 기록에 반영하지 않는다."""
    src = env.own / "a"
    src.touch()
    env.settings.fm_trash = True
    kwargs = dict(dest="own/b") if op == "rename" else dict(delete_mode="trash")
    advance = env.journal.advance
    seen = []

    def interrupt(job, phase, intent=None):
        advance(job, phase, intent)
        seen.append(phase)
        if len(seen) == (1 if op == "rename" else 2):
            raise Crash

    with monkeypatch.context() as m:
        m.setattr(env.journal, "advance", interrupt)
        with pytest.raises(Crash):
            send(env, op, **kwargs)
    src.unlink()
    reboot(env)
    assert send(env, op, **kwargs)["reason"] == "unknown" and not env.calls


def test_folder_callback_without_store_keeps_guard(env, monkeypatch):
    import os
    (env.own / "a").mkdir()
    seen = []
    monkeypatch.setattr(os, "fsync", lambda fd: seen.append(guard.checking))
    assert send(env, "rename", dest="own/b")["ok"]
    assert seen and all(seen)
    assert env.calls == [("rename", str(env.own / "a"), str(env.own / "b"))]
