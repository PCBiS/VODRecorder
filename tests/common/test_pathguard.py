"""자리 잠금과 파일 변경의 교차 실행."""

import asyncio
import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from live_recorder import files
from live_recorder.core import extensions, naming
from live_recorder.recording import engine, finalize


def manager(root, locked=lambda: [], *, roots=(), change=None):
    root.mkdir(exist_ok=True)
    fm = files.FileManager(root.parent / "data", lambda: [(str(root), "root", "setting"), *roots],
                           locked, on_change=change)
    return fm, fm.roots()[0].key


def delete(fm, key, name):
    return fm.delete(key, [name], "permanent", False)


def refused(fn, *args):
    with pytest.raises(files.FileError) as exc:
        fn(*args)
    assert exc.value.status == 423


@pytest.mark.parametrize("op", ["rename", "move", "mkdir"])
def test_reserved_destination(tmp_path, op):
    root = tmp_path / "root"
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    fm, key = manager(root, lambda: [alias / "new"])
    (root / "other").mkdir()
    (root / "other/new").touch()
    if op == "rename":
        refused(fm.rename, key, "other", "new")
    elif op == "move":
        refused(fm.move, key, ["other/new"], key, "")
    else:
        refused(fm.mkdir, key, "", "new")
    assert not (root / "new").exists()


def test_recheck_each_item(tmp_path):
    root = tmp_path / "root"
    active = []
    fm, key = manager(root, lambda: active.copy(), change=lambda *_: active.append(root / "second"))
    for name in ("first", "second"):
        (root / name).touch()
    refused(fm.delete, key, ["first", "second"], "permanent", False)
    assert (root / "second").exists()


def test_extension_failure_only_blocks_changes(tmp_path):
    def broken(ctx):
        raise RuntimeError

    host = SimpleNamespace(active=[SimpleNamespace(name="bad", lock_targets=broken)], ctx=lambda ext: None)
    root = tmp_path / "root"
    fm, key = manager(root, lambda: extensions.ExtensionHost.lock_targets(host))
    (root / "a").touch()
    assert fm.list_dir(key, "", False)["entries"][0]["name"] == "a"
    refused(delete, fm, key, "a")
    assert (root / "a").exists()


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EBUSY, errno.EACCES])
def test_no_recursive_fallback(tmp_path, monkeypatch, code):
    root = tmp_path / "root"
    fm, key = manager(root)
    folder = root / "folder"
    folder.mkdir()
    (folder / "child").touch()

    def fail(*args):
        raise OSError(code, "")

    monkeypatch.setattr(files, "_renameat2", fail)
    with pytest.raises(files.FileError) as exc:
        delete(fm, key, "folder")
    assert exc.value.status in (400, 403, 409)
    assert (folder / "child").exists()


def test_retry_interrupted_delete(tmp_path, monkeypatch, caplog):
    root = tmp_path / "root"
    fm, key = manager(root)
    (root / "folder").mkdir()
    pending = root / ".recorder-trash-pending"

    def fail(name, *, dir_fd):
        assert not (root / "folder").exists()
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(files.shutil, "rmtree", fail)
        assert delete(fm, key, "folder") == 1
    assert caplog.records and len(list(pending.iterdir())) == 1
    assert not fm.list_dir(key, "", True)["entries"]
    with pytest.raises(files.FileError):
        fm.list_dir(key, pending.name, True)
    fm.cleanup_pending()
    assert not list(pending.iterdir())


@pytest.mark.parametrize("source", ["channel", "platform", "replay"])
@pytest.mark.parametrize("op", ["delete", "move", "rename"])
def test_structural_folder(tmp_path, source, op):
    root = tmp_path / "root"
    folder = root / "folder"
    folder.mkdir(parents=True)
    (folder / "child").touch()
    (root / "other").mkdir()
    fm, key = manager(root, roots=[(str(folder), source, source)])
    assert delete(fm, key, "folder/child") == 1
    if op == "delete":
        refused(delete, fm, key, "folder")
    elif op == "move":
        refused(fm.move, key, ["folder"], key, "other")
    else:
        refused(fm.rename, key, "folder", "new")
    assert folder.is_dir()


@pytest.mark.parametrize("raw", [False, True])
def test_audio_locked(tmp_path, raw):
    root = tmp_path / "root"
    part = root / "show.ts.part"
    src = root / "show.raw.ts"
    session = dict(part_path=str(part), final_path=str(root / "show.ts"))
    if raw:
        session.update(output_path=str(src), finalize_status="running")
    store = SimpleNamespace(open_sessions=lambda: [] if raw else [session],
                            unfinalized_sessions=lambda: [session] if raw else [])
    eng = SimpleNamespace(store=store, merger=None, past=SimpleNamespace(locked=lambda: []))
    fm, key = manager(root, lambda: engine.Engine.locked_paths(eng))
    audio = root / "show.raw.audio.aac" if raw else naming.audio_part(part)
    audio.write_bytes(b"a")
    refused(delete, fm, key, audio.name)
    assert audio.exists()


@contextmanager
def paused(operation):
    """작업이 지정한 지점에 도달한 뒤 다른 스레드에서 파일 변경을 시도한다."""
    reached, resume = Event(), Event()

    def pause():
        reached.set()
        assert resume.wait(10)

    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(operation, pause)
        try:
            if not reached.wait(10):
                task.result()
                pytest.fail("걸쇠에 닿지 않았습니다")
            yield
        finally:
            resume.set()
            task.result(timeout=10)


def worker_for(folder, playback):
    from live_recorder.platforms.base import LiveInfo

    cfg = engine.AppConfig(folder.parent / "data", folder)
    store = Mock(open_sessions=lambda: [], unfinalized_sessions=lambda: [], active_merges=lambda: [])
    store.create_session.return_value = 1
    eng = SimpleNamespace(cfg=cfg, t=engine.Timings(), store=store, load_credentials=AsyncMock(return_value=None),
                          client_for=lambda _: SimpleNamespace(playback=playback), notifier=Mock(), merger=None,
                          past=SimpleNamespace(watch=lambda *a: None))
    ch = engine.st.Channel("id", "show", str(folder), "best", ".mp4", False)
    worker = engine.ChannelWorker(eng, ch.platform, ch.channel_id)
    info = LiveInfo("id", "show", "", False, "", "", None)
    return worker.record_once(ch, info, engine.Settings(filename_pattern="{channel_name}"), rewind=0, resume_after=None)


@pytest.mark.parametrize("exit_at", ["change", "cancel", "empty", "spawn"])
def test_record_before_session(tmp_path, monkeypatch, exit_at):
    from live_recorder.platforms.base import Playback

    root = tmp_path / "root"
    fm, key = manager(root)
    folder = root / "folder"
    folder.mkdir()
    monkeypatch.setattr(engine, "stream_allowed", lambda *_: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError()))

    def attempt(pause):
        async def playback(*args, **kwargs):
            pause()
            if exit_at == "change":
                raise engine.BroadcastChanged()
            if exit_at == "cancel":
                raise asyncio.CancelledError
            return Playback("url" if exit_at == "spawn" else "", "live")

        if exit_at in ("change", "cancel"):
            with pytest.raises(engine.BroadcastChanged if exit_at == "change" else asyncio.CancelledError):
                asyncio.run(worker_for(folder, playback))
        else:
            assert asyncio.run(worker_for(folder, playback)).kind == "start_failed"

    with paused(attempt):
        refused(delete, fm, key, "folder")
    assert delete(fm, key, "folder") == 1


def test_two_writers_and_database_handoff(tmp_path):
    from live_recorder.core.pathguard import guard

    def source(_):
        return [str(tmp_path / "show.mp4")]

    with guard.reserve() as first, guard.reserve() as second:
        final = naming.unique_path(tmp_path, "show.mp4", reservation=first)
        assert final.name == "show.mp4"
        assert set(guard.paths()) == {final, tmp_path / "show.mp4.part", tmp_path / "show.mp4.audio.part"}
        assert naming.unique_path(tmp_path, final.name, reservation=second).name == "show (1).mp4"
        guard.track(source, True)
        try:
            first.release()
            first.release()
            with guard.reserve() as third:
                assert naming.unique_path(tmp_path, final.name, reservation=third).name == "show (2).mp4"
        finally:
            guard.track(source, False)
    assert not guard.paths()


def test_record_guard_error(tmp_path, monkeypatch, caplog):
    from live_recorder.core.pathguard import Reservation
    from live_recorder.platforms.base import Playback

    monkeypatch.setattr(Reservation, "choose", Mock(side_effect=RuntimeError))
    playback = AsyncMock(return_value=Playback("", "live"))
    assert asyncio.run(worker_for(tmp_path, playback)).kind == "start_failed"
    playback.assert_awaited_once()
    assert "파일 자리" in caplog.text


def test_finalize_before_db(tmp_path):
    root = tmp_path / "root"
    fm, key = manager(root)
    part = root / "a.mp4.part"
    part.write_bytes(b"ts")
    (root / "a.ts").touch()
    session = dict(channel_id="id", part_path=str(part), final_path=str(root / "a.mp4"))

    def attempt(pause):
        def finish(sid, status, detail, output, **_):
            if status == "done":
                pause()

        store = Mock(get_session=lambda _: session, finish_finalize=finish,
                     get_settings=lambda: engine.Settings(remux_enabled=False))
        fin = finalize.Finalizer(engine.AppConfig(tmp_path / "data", root), store)
        fin.probe = AsyncMock(return_value=finalize.Probe(True, True))
        assert asyncio.run(fin.finalize_session(1)) == "done"

    with paused(attempt):
        refused(delete, fm, key, "a (1).ts")
    assert delete(fm, key, "a (1).ts") == 1


def test_retry_before_running(tmp_path):
    root = tmp_path / "root"
    fm, key = manager(root)
    raw = root / "movie.raw.ts"
    audio = root / "movie.raw.audio.aac"
    for p in (raw, audio):
        p.write_bytes(b"x")
    session = dict(channel_id="id", output_path=str(raw), finalize_status="failed", final_path=str(root / "movie.mp4"))

    def attempt(pause):
        def update(sid, **fields):
            if "finalize_retries" in fields:
                pause()

        store = Mock(get_session=lambda _: session.copy(), update_session=update,
                     get_settings=lambda: engine.Settings())
        fin = finalize.Finalizer(engine.AppConfig(tmp_path / "data", root), store)
        fin.probe = AsyncMock(return_value=finalize.Probe(False))
        assert asyncio.run(fin.finalize_session(1, retry=True)) == "failed"

    with paused(attempt):
        for p in (raw, audio):
            refused(delete, fm, key, p.name)
    assert delete(fm, key, raw.name) == 1


def test_download_publish(tmp_path, monkeypatch):
    from live_recorder.downloads.manager import ReplayManager

    root = tmp_path / "root"
    fm, key = manager(root)
    source = tmp_path / "source"
    source.write_bytes(b"x")
    original = os.link

    def attempt(pause):
        def link(*args, **kwargs):
            original(*args, **kwargs)
            pause()

        monkeypatch.setattr(os, "link", link)
        dl = ReplayManager(tmp_path / "state", root)
        try:
            dl._publish("id", source, "show.mp4")
        finally:
            asyncio.run(dl.close())

    with paused(attempt):
        refused(delete, fm, key, "show.mp4")
    assert delete(fm, key, "show.mp4") == 1


def test_download_work_before_spawn(tmp_path):
    from live_recorder.downloads.manager import ReplayManager

    root = tmp_path / "root"
    fm, key = manager(root)
    ident = "a" * 32

    def attempt(pause):
        dl = ReplayManager(tmp_path / "state", root)
        dl._next = lambda _: dict(owner="owner", payload=json.dumps(dict(id=ident, status="queued")))

        async def analysis(owner, data, work):
            (work / "media").touch()
            dl.stopping = True
            pause()
            return []

        dl._analyze_batch = analysis
        try:
            asyncio.run(dl._loop("analysis"))
        finally:
            asyncio.run(dl.close())

    with paused(attempt):
        refused(delete, fm, key, ".work")


def test_enqueue_before_db(tmp_path, monkeypatch):
    from live_recorder.core.pathguard import guard
    from live_recorder.recording import merge

    root = tmp_path / "root"
    fm, key = manager(root)
    paths = [root / "first", root / "second"]
    for p in paths:
        p.write_bytes(b"x")
    sessions = [dict(id=i, output_path=str(p)) for i, p in enumerate(paths)]
    elig = merge.Eligibility(True, True, sessions=sessions, output_path=paths[0], fragment_dir=root / "bundle",
                             fragments=[SimpleNamespace(path=p, size=1) for p in paths])
    monkeypatch.setattr(merge, "check_group", lambda *a, **kw: elig)

    def attempt(pause):
        store = Mock(merges_for_live=lambda *_: [], active_merges=lambda: [], get_session=lambda i: sessions[i],
                     sessions_of_live=lambda *_: sessions, create_merge=lambda **kw: pause() or 1, past_hold=lambda *_: False)
        merger = merge.Merger(engine.AppConfig(tmp_path / "data", root), store)
        merger.enqueue("p", "id", "live")

    with paused(attempt):
        assert {*paths, elig.fragment_dir, *merge.merge_temp_paths(paths[0])} <= set(guard.paths())
        refused(delete, fm, key, "second")
    assert delete(fm, key, "second") == 1


def test_rollback_and_cleanup(tmp_path, monkeypatch):
    from live_recorder.recording import merge

    root = tmp_path / "root"
    fm, key = manager(root)
    bundle = root / "fragment" / "group"
    bundle.mkdir(parents=True)
    src, dst = root / "clip", bundle / "clip"
    dst.write_bytes(b"v")
    link = merge._link_exclusive

    def rollback(pause):
        def before(*args):
            pause()
            link(*args)

        monkeypatch.setattr(merge, "_link_exclusive", before)
        assert merge.rollback_fragments([dict(src=str(src), dst=str(dst))])[0]

    with paused(rollback):
        refused(delete, fm, key, "fragment/group/clip")
    src.rename(dst)
    rmtree = merge.shutil.rmtree

    def cleanup(pause):
        def before(*args, **kwargs):
            pause()
            rmtree(*args, **kwargs)

        monkeypatch.setattr(merge.shutil, "rmtree", before)
        assert merge.delete_fragment_bundle(root, bundle) == 1

    with paused(cleanup):
        refused(fm.rename, key, "fragment/group/clip", "other")


def test_delete_snapshot_to_database(tmp_path, monkeypatch):
    """삭제가 목록을 읽은 직후에 도착한 녹화는 DB 반영 뒤에만 이름을 고른다."""
    from live_recorder.core.pathguard import guard
    from live_recorder.platforms.base import Playback

    root = tmp_path / "root"
    snapshot, attempted, committed = Event(), Event(), Event()
    mutex = guard._mutex

    class ObservedLock:
        def __enter__(self):
            if snapshot.is_set():
                attempted.set()
            mutex.acquire()

        def __exit__(self, *exc):
            mutex.release()

    def locks():
        snapshot.set()
        assert attempted.wait(10)
        return []

    def db(*args):
        assert mutex.locked()
        committed.set()

    def record():
        assert snapshot.wait(10)

        async def playback(*args, **kwargs):
            assert committed.is_set()
            return Playback("", "live")

        asyncio.run(worker_for(root, playback))

    fm, key = manager(root, locks, change=db)
    (root / "show.mp4").touch()
    monkeypatch.setattr(guard, "_mutex", ObservedLock())
    with ThreadPoolExecutor(2) as pool:
        recording = pool.submit(record)
        deletion = pool.submit(delete, fm, key, "show.mp4")
        assert deletion.result(15) == 1
        recording.result(15)
    assert not guard.paths()


def test_workers_finish_together(tmp_path, monkeypatch):
    """다섯 종류의 작업이 한 저장소와 자리 잠금을 거듭 써도 교착하지 않는다."""
    from threading import Barrier, Lock
    from live_recorder.core.pathguard import guard
    from live_recorder.downloads.manager import ReplayManager
    from live_recorder.platforms.base import Playback
    from live_recorder.recording import merge

    start = Barrier(5, timeout=15)
    store_lock = Lock()
    root = tmp_path / "root"
    cfg = engine.AppConfig(tmp_path / "data", root)

    def rows(*args, **kwargs):
        with store_lock:
            return []

    fm, key = manager(root, rows, change=rows)
    pieces = [root / "one", root / "two"]
    for p in pieces:
        p.write_bytes(b"x")
    sessions = [dict(id=i, output_path=str(p)) for i, p in enumerate(pieces)]
    elig = merge.Eligibility(True, True, sessions=sessions, output_path=pieces[0], fragment_dir=root / "group",
                             fragments=[SimpleNamespace(path=p, size=1) for p in pieces])
    monkeypatch.setattr(merge, "check_group", lambda *a, **kw: elig)
    store = Mock(merges_for_live=rows, sessions_of_live=lambda *_: sessions, create_merge=lambda **kw: rows() or 1,
                 past_hold=lambda *_: False)
    merger = merge.Merger(cfg, store)
    (root / "old").touch()

    def change():
        for _ in range(8):
            start.wait()
            fm.rename(key, "old", "new")
            fm.rename(key, "new", "old")

    def record():
        for _ in range(8):
            start.wait()
            asyncio.run(worker_for(root, AsyncMock(return_value=Playback("", "live"))))

    def finalize_one():
        fin = finalize.Finalizer(cfg, store)
        fin.probe = AsyncMock(return_value=finalize.Probe(True, True))
        for _ in range(8):
            start.wait()
            part = root / "input.part"
            part.write_bytes(b"v")
            result = asyncio.run(fin.finalize_file(part, root / "output.ts", engine.Settings(remux_enabled=False)))
            assert result[0] == "done"

    def enqueue():
        for _ in range(8):
            start.wait()
            merger.enqueue("p", "id", "live")

    def publish():
        dl = ReplayManager(tmp_path / "state", root)
        try:
            for i in range(8):
                start.wait()
                source = tmp_path / "source"
                source.write_bytes(b"v")
                dl._publish(str(i), source, "show.mp4")
        finally:
            asyncio.run(dl.close())

    guard.track(rows, True)
    try:
        with ThreadPoolExecutor(5) as pool:
            tasks = [pool.submit(fn) for fn in (change, record, finalize_one, enqueue, publish)]
            for task in tasks:
                task.result(30)
    finally:
        guard.track(rows, False)
    assert not guard.paths()


def test_pending_cleanup_is_outside_mutex(tmp_path, monkeypatch):
    from live_recorder.core.pathguard import guard
    from live_recorder.recording.maintenance import CORE_DOT_DIRS

    assert files.PENDING_DIR in CORE_DOT_DIRS
    root = tmp_path / "root"
    fm, key = manager(root)
    (root / "folder").mkdir()
    original = files.shutil.rmtree

    def check(*args, **kwargs):
        assert not guard._mutex.locked()
        original(*args, **kwargs)

    monkeypatch.setattr(files.shutil, "rmtree", check)
    assert delete(fm, key, "folder") == 1
    assert not list((root / files.PENDING_DIR).iterdir())


def test_reserved_remux_and_raw_pair(tmp_path):
    from live_recorder.core.pathguard import guard

    root = tmp_path / "root"
    fm, key = manager(root)
    video = root / "show.ts.part"
    audio = naming.audio_part(video)
    video.write_bytes(b"ts")
    audio.write_bytes(b"ID3")
    session = dict(channel_id="id", part_path=str(video), final_path=str(root / "show.ts"))
    temp = root / ("show.mp4" + finalize.REMUX_SUFFIX)

    def attempt(pause):
        def finish(sid, status, detail, output, **_):
            if status == "failed":
                pause()

        async def fail(*args, **kwargs):
            assert temp in await asyncio.to_thread(guard.paths)
            return 1, "", "failed"

        store = Mock(get_session=lambda _: session, finish_finalize=finish, get_settings=engine.Settings)
        fin = finalize.Finalizer(engine.AppConfig(tmp_path / "data", root), store)
        fin.probe = AsyncMock(return_value=finalize.Probe(True, True, has_audio=True, video_codec=finalize.codec_mod.AV1))
        fin._run = fail
        assert asyncio.run(fin.finalize_session(1)) == "failed"

    with paused(attempt):
        for name in ("show.raw.ts", "show.raw.audio.aac"):
            refused(delete, fm, key, name)
    assert not guard.paths()


@pytest.mark.parametrize("conflict", ["held", "changed"])
def test_auto_merge_retries_path_conflict(tmp_path, monkeypatch, conflict):
    from datetime import datetime, timezone
    from live_recorder.core.pathguard import guard
    from live_recorder.recording import merge

    now = datetime.now(timezone.utc)
    paths = [tmp_path / "one", tmp_path / "two"]
    for path in paths:
        path.write_bytes(b"x")
    sessions = [dict(id=i, output_path=str(p), ended_at=now.isoformat(), bytes=1, finalize_status="done")
                for i, p in enumerate(paths)]
    run = SimpleNamespace(mergeable=True, auto_eligible=True, session_ids=[0, 1])
    elig = merge.Eligibility(True, True, sessions=sessions, output_path=paths[0], fragment_dir=tmp_path / "bundle",
                             fragments=[SimpleNamespace(path=p, size=1) for p in paths])
    monkeypatch.setattr(merge, "analyze_group", lambda *args: SimpleNamespace(runs=[run]))
    monkeypatch.setattr(merge, "check_group", lambda *args, **kwargs: elig)
    store = Mock(list_all_ended_live_groups=lambda **kw: [("p", "id", "live")], get_state=lambda *_: {},
                 merges_for_live=lambda *_: [], sessions_of_live=lambda *_: sessions, past_hold=lambda *_: False)
    merger = merge.Merger(engine.AppConfig(tmp_path / "data", tmp_path), store, settle_seconds=0)
    settings = engine.Settings(merge_auto=True)
    with guard.reserve() as other:
        if conflict == "held":
            other.hold(paths[1])
        else:
            paths[1].write_bytes(b"xx")
        merger._maybe_auto_enqueue(settings, now=now)
        store.create_merge.assert_not_called()
    paths[1].write_bytes(b"x")
    merger._maybe_auto_enqueue(settings, now=now)
    store.create_merge.assert_called_once()


@pytest.mark.parametrize("cancel", ["shutdown", "request", "both"])
def test_completed_publish_survives_cancel(tmp_path, cancel):
    from live_recorder.downloads.manager import ReplayManager

    async def scenario():
        dl = ReplayManager(tmp_path / "state", tmp_path / "downloads", min_free_bytes=0)
        ident = "a" * 32
        owner = "owner"
        data = dict(id=ident, status="queued", filename_hint="show.mp4", url="https://example.org/video")
        dl._save("job", owner, data)
        dl._next = lambda _: dict(owner=owner, payload=json.dumps(data))
        dl._operation = AsyncMock(return_value={})
        source = dl.work_root / ident / "video.mp4"

        async def validate(*args):
            source.write_bytes(b"video")
            return source, 1.0

        dl._validate_output = validate
        publish = dl._publish
        placed, resume = Event(), Event()

        def wait_after_publish(*args):
            path = publish(*args)
            placed.set()
            assert resume.wait(10)
            return path

        dl._publish = wait_after_publish
        task = asyncio.create_task(dl._loop("job"))
        request = None
        try:
            assert await asyncio.to_thread(placed.wait, 10)
            if cancel in ("request", "both"):
                request = asyncio.create_task(dl.cancel(owner, ident))
                await asyncio.sleep(0)
                assert dl._get("job", owner, ident)["status"] == "cancelling"
            dl.stopping = True
            if cancel in ("shutdown", "both"):
                task.cancel()
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
            job = dl._get("job", owner, ident)
            assert job["status"] == job["stage"] == "completed"
            assert job["filename"] == "show.mp4" and job["can_download"]
            assert (dl.root / job["filename"]).read_bytes() == b"video"
            if request:
                assert (await request)["status"] == "completed"
        finally:
            resume.set()
            dl.stopping = True
            await asyncio.gather(task, return_exceptions=True)
            await dl.close()

    asyncio.run(scenario())


def test_slow_cleanup_does_not_block_web(tmp_path, server, tools, monkeypatch):
    from test_web import Web

    site = Web(tmp_path, server, tools)
    site.h.store.set_settings({"fm_roots": [str(site.h.root)]})
    pending = site.h.root / files.PENDING_DIR
    for index in range(2):
        (pending / f"{index:039d}").mkdir(parents=True)
    entered, resume, finished = Event(), Event(), Event()
    rmtree = files.shutil.rmtree
    cleanup = site.app.state.files.cleanup_pending

    def slow(name, *args, **kwargs):
        if str(name).isdigit():
            entered.set()
            assert resume.wait(15)
        rmtree(name, *args, **kwargs)

    def watched(*args, **kwargs):
        try:
            cleanup(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(files.shutil, "rmtree", slow)
    monkeypatch.setattr(site.app.state.files, "cleanup_pending", watched)

    def serve():
        with site:
            assert entered.wait(10)
            assert site.client.get("/status").status_code == 200

    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(serve)
        try:
            assert entered.wait(10)
            task.result(5)
            assert not finished.is_set()
        finally:
            resume.set()
            assert finished.wait(10)
    assert len(list(pending.iterdir())) == 1


def test_structural_error_explains_storage_folder(tmp_path):
    root = tmp_path / "root"
    channel = root / "channel"
    channel.mkdir(parents=True)
    fm, key = manager(root, roots=[(str(channel), "channel", "channel")])
    with pytest.raises(files.FileError) as exc:
        delete(fm, key, channel.name)
    assert exc.value.status == 423
    assert "저장 폴더" in exc.value.message and "중인" not in exc.value.message


def test_locks_warning_hides_exception(tmp_path, caplog):
    root = tmp_path / "root"
    fm, key = manager(root, Mock(side_effect=PermissionError("private-path")))
    (root / "file").touch()
    with caplog.at_level("WARNING", logger=files.log.name):
        refused(delete, fm, key, "file")
    assert len(caplog.records) == 1
    assert "PermissionError" in caplog.text
    assert "private-path" not in caplog.text and str(root) not in caplog.text


def test_handoff_does_not_delay_receiver(tmp_path, monkeypatch):
    from live_recorder.core.pathguard import Reservation
    from live_recorder.platforms.base import Playback

    started, release, recording = Event(), Event(), Event()
    original = Reservation.release

    def slow(self):
        started.set()
        assert release.wait(12)
        original(self)

    async def state(worker, *args, **kwargs):
        assert worker.recording
        recording.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(engine, "stream_allowed", lambda *_: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=Mock(pid=1)))
    monkeypatch.setattr(engine.ChannelWorker, "set_state", state)
    monkeypatch.setattr(Reservation, "release", slow)
    playback = AsyncMock(return_value=Playback("url", "live"))
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(asyncio.run, worker_for(tmp_path, playback))
        try:
            assert started.wait(10)
            assert recording.wait(3)
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                task.result(10)


def test_enqueue_conflict_is_409(tmp_path):
    from live_recorder.core.pathguard import guard
    from live_recorder.recording import merge

    part = tmp_path / "a.mp4"
    part.touch()
    rows = [dict(id=1, output_path=str(part))]
    store = Mock(merges_for_live=lambda *_: [], sessions_of_live=lambda *_: rows, past_hold=lambda *_: False)
    merger = merge.Merger(engine.AppConfig(tmp_path / "data", tmp_path), store)
    with guard.reserve() as other:
        other.hold(part)
        with pytest.raises(merge.MergeError) as exc:
            merger.enqueue("p", "id", "live")
    assert exc.value.status == 409
    store.create_merge.assert_not_called()


def test_execute_avoids_other_bundles(tmp_path, monkeypatch):
    from live_recorder.core.pathguard import guard
    from live_recorder.recording import merge

    out = tmp_path / "out"
    row = dict(platform="p", channel_id="id", live_id="live", id=1, session_ids=[1, 2],
               fragment_dir=str(tmp_path / "group"), output_path=str(tmp_path / "old"))
    other = dict(id=2, fragment_dir=row["fragment_dir"])
    store = Mock(active_merges=lambda: [row, other])
    merger = merge.Merger(engine.AppConfig(tmp_path / "data", tmp_path), store)
    elig = merge.Eligibility(True, True, output_path=out, enough_space=False)
    monkeypatch.setattr(merge, "check_group", lambda *a, **kw: elig)
    with guard.reserve() as held:
        held.hold(tmp_path / "group (1)")
        asyncio.run(merger._run_one(row))
    store.update_merge.assert_any_call(1, fragment_dir=str(tmp_path / "group (2)"), output_path=str(out))


def test_cleanup_refuses_reserved_bundle(tmp_path):
    from live_recorder.core.pathguard import guard
    from live_recorder.recording import merge

    bundle = tmp_path / "fragment" / "group"
    bundle.mkdir(parents=True)
    with guard.reserve() as held:
        held.hold(bundle / "future")
        with pytest.raises(merge.MergeError) as exc:
            merge.delete_fragment_bundle(tmp_path, bundle)
    assert exc.value.status == 423 and bundle.is_dir()


def test_retry_busy_input_skipped(tmp_path):
    from live_recorder.core.pathguard import guard

    raw = tmp_path / "film.raw.ts"
    raw.write_bytes(b"v")
    session = dict(channel_id="id", output_path=str(raw), finalize_status="failed", final_path=str(tmp_path / "film.mp4"))
    store = Mock(get_session=lambda _: session.copy(), get_settings=engine.Settings)
    fin = finalize.Finalizer(engine.AppConfig(tmp_path / "data", tmp_path), store)
    fin.probe = AsyncMock(return_value=finalize.Probe(False))
    with guard.reserve() as other:
        other.hold(raw)
        assert asyncio.run(fin.finalize_session(1, retry=True)) == "skipped"
    store.update_session.assert_not_called()
    fin.probe.assert_not_awaited()


def test_finalize_inputs_and_pair_collision(tmp_path):
    root = tmp_path / "root"
    fm, key = manager(root)
    part = root / "film.ts.part"
    audio = naming.audio_part(part)
    part.write_bytes(b"ts")
    audio.write_bytes(b"ID3")
    original = root / "film.raw.audio.aac"
    original.write_bytes(b"other")
    fin = finalize.Finalizer(engine.AppConfig(tmp_path / "data", root), None)

    def attempt(pause):
        async def probe(*args, **kwargs):
            pause()
            return finalize.Probe(False)

        fin.probe = probe
        result = asyncio.run(fin.finalize_file(part, root / "film.ts", engine.Settings(), audio=audio))
        assert result[2] == root / "film.raw (1).ts"

    with paused(attempt):
        for p in (part, audio):
            refused(delete, fm, key, p.name)
    assert original.read_bytes() == b"other"
    assert (root / "film.raw (1).audio.aac").read_bytes() == b"ID3"


def test_engine_tracks_live_session_names(tmp_path, server, tools):
    from conftest import Harness, CHANNEL
    from live_recorder.core.pathguard import guard

    h = Harness(tmp_path, server, tools)
    folder = h.root / "ch1"
    folder.mkdir()
    h.add_channel(auto_record=False)

    def choose():
        with guard.reserve() as reservation:
            return naming.unique_path(folder, "show.mp4", reservation=reservation)

    async def scenario():
        async with h:
            sid = await asyncio.to_thread(h.store.create_session, channel_id=CHANNEL, live_id="live", title="show",
                                          part_path=str(folder / "show.mp4.part"), final_path=str(folder / "show.mp4"))
            assert (await asyncio.to_thread(choose)).name == "show (1).mp4"
            await asyncio.to_thread(h.store.delete_session, sid)

    try:
        asyncio.run(scenario())
    finally:
        h.store.close()
    assert choose().name == "show.mp4"


def test_manager_protects_platform_storage(tmp_path):
    from live_recorder.platforms import registry
    from live_recorder.web.routes.files import make_manager

    root = tmp_path / "root"
    platform = root / registry.known_names()[0]
    downloads = platform / "downloads"
    downloads.mkdir(parents=True)
    cfg = engine.AppConfig(tmp_path / "data", root)
    store = Mock(get_settings=lambda: engine.Settings(fm_roots=[str(root)]), list_channels=lambda: [])
    ctx = SimpleNamespace(cfg=cfg, engine=Mock(store=store, locked_paths=lambda: []),
                          extensions=Mock(file_roots=lambda: [], lock_targets=lambda: []))
    fm = make_manager(ctx)
    key = fm.roots()[0].key
    for path in (downloads, platform):
        refused(delete, fm, key, str(path.relative_to(root)))


def test_pending_cleanup_only_app_numbers(tmp_path):
    root = tmp_path / "root"
    fm, _ = manager(root)
    pending = root / files.PENDING_DIR
    keep = {"short", "1" * 38, "1" * 40, "a" * 39, "０" * 39}
    for name in keep | {"1" * 39}:
        (pending / name).mkdir(parents=True)
        (pending / name / "data").write_bytes(b"x")
    fm.cleanup_pending()
    assert {p.name for p in pending.iterdir()} == keep
    assert all((pending / name / "data").read_bytes() == b"x" for name in keep)


def test_other_device_refused_before_move(tmp_path, monkeypatch):
    root = tmp_path / "root"
    fm, key = manager(root)
    (root / "dir").mkdir()
    move = Mock()
    monkeypatch.setattr(files, "_renameat2", move)
    with fm.resolve(key, "dir") as t, pytest.raises(files.FileError) as exc:
        fm._stage_delete(t, SimpleNamespace(st_dev=t.root.dev + 1))
    assert exc.value.status == 400
    move.assert_not_called()
    assert not (root / files.PENDING_DIR).exists()


def test_staging_is_not_enumerated_during_change(tmp_path, monkeypatch):
    from live_recorder.postproc.client import Client
    from pathlib import Path

    root = tmp_path / "root"
    root.mkdir()
    client = Client(engine.AppConfig(tmp_path / "data", root), tmp_path / "data", Mock())
    client.staging.mkdir()
    (client.staging / "one").touch()
    fm, key = manager(root, client.lock_targets)
    assert client.staging / "one" in client.lock_targets()
    listing = Mock(side_effect=AssertionError)
    monkeypatch.setattr(Path, "iterdir", listing)
    refused(delete, fm, key, f"{client.staging.name}/one")
    listing.assert_not_called()


def test_late_thread_cannot_reopen_released_reservation(tmp_path):
    from live_recorder.core.pathguard import guard

    held = guard.reserve()
    try:
        def late(pause):
            pause()
            with pytest.raises(RuntimeError):
                held.hold(tmp_path / "late")

        with paused(late):
            held.release()
        assert not guard.paths()
    finally:
        held.release()


def test_retry_pending_file(tmp_path, monkeypatch, caplog):
    root = tmp_path / "root"
    fm, key = manager(root)
    (root / "video").touch()
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", Mock(side_effect=PermissionError))
        assert delete(fm, key, "video") == 1
    pending = root / files.PENDING_DIR
    assert caplog.records and len(list(pending.iterdir())) == 1
    assert not (root / "video").exists()
    fm.cleanup_pending()
    assert not list(pending.iterdir())


def test_file_across_mounts(tmp_path, monkeypatch):
    root = tmp_path / "root"
    fm, key = manager(root)
    (root / "video").touch()
    monkeypatch.setattr(files, "_renameat2", Mock(side_effect=OSError(errno.EXDEV, "")))
    assert delete(fm, key, "video") == 1
    assert not (root / "video").exists()
