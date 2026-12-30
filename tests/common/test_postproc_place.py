"""허브 대기열과 플랫폼의 실제 파일 변경 접점을 연결한다."""

import asyncio
from contextlib import ExitStack
import time
from types import SimpleNamespace

import pytest

from live_recorder import files
from live_recorder.core import link
from live_recorder.core.config import AppConfig
from live_recorder.hub import postproc
from live_recorder.hub.store import HubStore
from live_recorder.instance.file_change import FileChanges, INBOX, stamp
from live_recorder.instance.link_journal import LinkJournal
from live_recorder.postproc import client as rc
from reencode_worker import protocol as rp
from test_postproc import Desk, INFO


class Hub(Desk):
    def __init__(self, tmp_path, monkeypatch, stack):
        self.rec, self.queue = tmp_path / "rec", tmp_path / "queue"
        self.cfg = AppConfig(tmp_path / "data", self.rec, ffprobe="true", hub=True)
        self.data = self.cfg.hub_extensions_dir / postproc.NAME
        (self.rec / rp.STAGING_NAME).mkdir(parents=True)
        self.queue.mkdir()
        monkeypatch.setenv(rc.QUEUE_ENV, str(self.queue))
        monkeypatch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
        monkeypatch.setattr(rc.media, "probe", lambda exe, path: {**INFO, "codec": "hevc"})
        self.store = HubStore(tmp_path / "hub.db")
        stack.callback(self.store.close)
        self.stack, self.peers, self.journals = stack, {}, {}
        self.calls, self.changes, self.drop, self.off = [], [], set(), set()
        for name in ("own", "other"):
            folder = self.rec / name
            folder.mkdir()
            fm = files.FileManager(tmp_path / name, lambda f=folder: [(str(f), f.name, "platform")],
                                   list, on_change=lambda *args: self.changes.append(args))
            self.peers[name] = FileChanges(name, self.rec, fm, lambda: SimpleNamespace(fm_enabled=True, fm_readonly=False, fm_trash=False))
            self.restart(name)
        self.open()

    def restart(self, name="own"):
        service = self.peers[name]
        if name in self.journals:
            service.close()
            self.journals[name].close()
        directory = self.rec.parent / name
        service.restore(directory)
        journal = self.stack.enter_context(LinkJournal(directory, link.new_boot(time.time_ns())))
        self.stack.callback(service.close)
        journal.recover({"file_change": service.recover})
        self.journals[name] = journal

    def activity(self):
        return {}

    def open(self):
        self.client = postproc.build(self.cfg, self)
        return self.client

    def send(self, platform, path, body):
        assert path == link.FILE_PATH
        saved = next(j for j in self.saved() if j.get("change") == body)
        assert saved["state"] == "waiting"
        self.calls.append(body.copy())
        if platform in self.off:
            raise link.LinkError("stale", unsent=True)
        reply = self.peers[platform].handle(self.journals[platform], body)
        if body["op"] in self.drop:
            self.drop.remove(body["op"])
            raise link.LinkError("timeout")
        return link.FILE_CHANGE_RESULT.build(**reply)

    def add(self, name="own/a.mp4", **body):
        return super().add(name, **body)

    def poll(self):
        async def once():
            self.client._send_left()
            await self.client._poll()
            await self.client.placement.drain()
        asyncio.run(once())


@pytest.fixture
def hub(tmp_path, monkeypatch):
    with ExitStack() as stack:
        yield Hub(tmp_path, monkeypatch, stack)


def test_owner_and_unavailable(hub):
    (hub.rec / "loose").mkdir()
    for name in ("a.mp4", "loose/a.mp4"):
        with pytest.raises(rc.JobError, match="폴더"):
            hub.add(name)
    hub.off.add("own")
    with pytest.raises(rc.JobError, match="응답"):
        hub.add()
    assert hub.requests() == [] and hub.client.jobs == []
    hub.store.set_settings({"fm_roots": [str(hub.rec / "loose")]})
    assert hub.add("loose/a.mp4")["state"] == "queued"


def test_first_reserve_unsent_leaves_handoff_for_retry(hub, monkeypatch):
    def unavailable(*args):
        raise link.LinkError("transport", unsent=True)

    hub.client.config["enabled"] = True
    handoff(hub, 1)
    with monkeypatch.context() as patch:
        patch.setattr(hub, "send", unavailable)
        with pytest.raises(rc.JobError) as exc:
            hub.add()
        assert exc.value.status == 503
        consume(hub)
        assert not hub.saved() and not hub.requests() and len(hub.store.next_handoffs(1)) == 1
    hub.client.placement.later.clear()
    consume(hub)
    assert len(hub.requests()) == 1 and not hub.store.next_handoffs(1)


def test_resumed_reserve_is_not_a_first_send(hub, monkeypatch):
    def wrong_version(*args):
        raise link.LinkError("link_version")

    with monkeypatch.context() as patch:
        patch.setattr(hub, "send", wrong_version)
        job = hub.add()
    assert job["state"] == "waiting"
    hub.off.add("own")
    hub.open()
    hub.poll()
    assert hub.saved()[0]["change"] == job["change"] and not hub.requests()
    hub.off.clear()
    hub.poll()
    assert hub.requests() == [job["key"]]


def test_lost_reserve_and_cancel_release_across_restarts(hub):
    hub.drop.add("reserve")
    job = hub.add()
    assert job["state"] == "waiting" and not hub.requests()
    hub.restart()
    assert hub.peers["own"].held
    job = hub.open().jobs[0]
    hub.poll()
    assert hub.calls[0] == hub.calls[1] and hub.requests() == [job["key"]]
    hub.client.cancel(job["id"])
    hub.worker_says(job, 1, "canceled")
    hub.off.add("own")
    hub.poll()
    assert hub.peers["own"].held and job["state"] == "waiting"
    hub.off.clear()
    hub.drop.add("release")
    hub.poll()
    assert not hub.peers["own"].held
    job = hub.open().jobs[0]
    hub.poll()
    assert job["state"] == "canceled" and hub.calls[-3] == hub.calls[-2] == hub.calls[-1]


def test_failed_start_releases(hub, monkeypatch):
    def fail(job):
        raise OSError("full")
    monkeypatch.setattr(hub.client, "_send", fail)
    with pytest.raises(rc.JobError):
        hub.add()
    assert [c["op"] for c in hub.calls] == ["reserve", "release"]
    assert not hub.peers["own"].held and not hub.requests()


def ready(hub, job, data=b"re", **checks):
    path = hub.result(job, data)
    hub.worker_says(job, 1, "done", verify={"checks": {"decode_errors": True, "frames": True, "quality": True, **checks}})
    return path


@pytest.mark.parametrize("op,source", [("publish", "own/a.mp4"), ("replace", "own/a.mp4"), ("replace", "own/a.ts")])
def test_place_then_lose_reply(hub, op, source):
    job = hub.add(source, keep_original=op == "publish")
    ready(hub, job)
    hub.drop.add(op)
    hub.poll()
    assert job["state"] == "waiting" and hub.calls[-1]["op"] == op
    dest = hub.rec / hub.calls[-1]["dest"]
    assert dest.read_bytes() == b"re"
    hub.restart()
    changes = list(hub.changes)
    job = hub.open().jobs[0]
    hub.poll()
    assert hub.calls[-1] == hub.calls[-2] and hub.changes == changes
    assert job["state"] == "done" and hub.rec / job["output"] == dest
    if op == "publish":
        assert not changes and (hub.rec / source).read_bytes() == b"source"
    elif source.endswith(".ts"):
        assert not (hub.rec / source).exists() and changes[0][0] == "rename"


@pytest.mark.parametrize("op,source", [("publish", "own/오늘... 갑니다..mp4"), ("replace", "own/오늘... 갑니다.ts")])
def test_a_title_with_dots_in_a_row_is_processed(hub, op, source):
    """방송 제목의 `...`은 앱이 지은 녹화 이름에 그대로 들어간다."""
    job = hub.add(source, keep_original=op == "publish")
    ready(hub, job)
    hub.poll()
    assert job["state"] == "done" and (hub.rec / job["output"]).read_bytes() == b"re"
    assert "..." in job["output"] and (hub.rec / source).exists() is (op == "publish")


@pytest.mark.parametrize("dest", ["own/.b.mp4", "own/b.mp4.part", "own/b\n.mp4", "own/../b.mp4"])
def test_reserve_still_refuses_other_bad_names(hub, dest):
    st = (hub.rec / hub.source("own/a.mp4")).stat()
    body = link.FILE_CHANGE.build(request_id="1" * 32, actor="reencode", op="reserve", path="own/a.mp4", dest=dest,
                                  reservation_id="2" * 32, expected=stamp(st))
    assert hub.peers["own"].handle(hub.journals["own"], body)["ok"] is False
    assert not hub.peers["own"].held


class Crash(BaseException):
    pass


@pytest.mark.parametrize("point", ["before", "after", "send", "reply"])
def test_interrupted_move(hub, monkeypatch, point):
    job = hub.add()
    stage = ready(hub, job)
    rename, send = files._renameat2, hub.send

    def move(*args):
        if args[1] != stage.name:
            return rename(*args)
        saved = hub.saved()[0]
        assert saved["phase"] == "moving" and saved["result_expected"]["size"] == 2
        if point == "before":
            raise Crash
        rename(*args)
        if point == "after":
            raise Crash

    def stop(*args):
        if point == "send":
            raise Crash
        send(*args)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(files, "_renameat2", move)
        patch.setattr(hub, "send", stop)
        with pytest.raises(Crash):
            hub.poll()
    assert stage.exists() == (point == "before")
    saved = hub.saved()[0]
    job = hub.open().jobs[0]
    hub.poll()
    assert job["state"] == "done" and (hub.rec / job["output"]).read_bytes() == b"re"
    assert not list((hub.rec / "own" / INBOX).iterdir())
    if point in ("send", "reply"):
        assert hub.calls[-1] == saved["change"]


@pytest.mark.parametrize("code", ["changed", "exists", "unknown", "not_owner", "cross_device"])
def test_refusal_preserves_both(hub, monkeypatch, code):
    job = hub.add(keep_original=code != "changed")
    source = hub.rec / job["source"]
    stage = ready(hub, job)
    if code == "changed":
        (source.parent / "merged").write_bytes(b"merged")
        (source.parent / "merged").replace(source)
    elif code == "exists":
        (hub.rec / job["output"]).write_bytes(b"other")
    elif code == "cross_device":
        def cross(*args):
            import errno
            raise OSError(errno.EXDEV, "cross")
        monkeypatch.setattr(files, "_renameat2", cross)
    else:
        send = hub.send

        def refuse(platform, path, body):
            if body["op"] == "publish":
                return dict(ok=False, reason=code, request_id=body["request_id"])
            return send(platform, path, body)
        monkeypatch.setattr(hub, "send", refuse)
    hub.poll()
    assert job["state"] == "failed" and code in job["detail"]
    assert (hub.rec / job["result_path"]).read_bytes() == b"re"
    assert stage.exists() == (code == "cross_device")
    assert source.read_bytes() == (b"merged" if code == "changed" else b"source")
    assert not hub.peers["own"].held
    if code == "exists":
        assert (hub.rec / job["output"]).read_bytes() == b"other"
    hub.open()
    hub.poll()
    assert hub.calls[-1]["op"] == "release"


@pytest.mark.parametrize("mode", ["failed", "codec", "short", "unchecked"])
def test_publish_alternate_name(hub, mode):
    job = hub.add(keep_original=False)
    if mode == "failed":
        (hub.client.staging / f"{job['key']}.failed.mp4").write_bytes(b"bad")
        hub.worker_says(job, 1, "failed", detail="실패")
    elif mode == "codec":
        ready(hub, job, quality=False)
    elif mode == "short":
        ready(hub, job, b"toolarge")
    else:
        ready(hub, job, quality=None)
    hub.poll()
    failed = mode in ("failed", "codec")
    assert job["state"] == ("failed" if failed else "done")
    assert (hub.rec / job["source"]).read_bytes() == b"source"
    assert job["output"] == job["side_output"] + (".failed" if failed else "")
    assert (hub.rec / job["output"]).is_file() and hub.calls[-1]["op"] == "publish"
    assert not hub.peers["own"].held


def test_one_slow_owner_does_not_block_another(hub, monkeypatch):
    import threading
    slow, fast = hub.add(), hub.add("other/a.mp4")
    ready(hub, slow)
    ready(hub, fast)
    opened = threading.Event()
    send = hub.send

    def wait(platform, path, body):
        if platform == "own":
            assert opened.wait(5)
            raise link.LinkError("timeout")
        return send(platform, path, body)

    async def run():
        await hub.client._poll()
        try:
            await asyncio.wait_for(hub.client.placement.running[fast["id"]], 3)
            assert fast["state"] == "done"
        finally:
            opened.set()
            await hub.client.placement.drain()
        assert slow["state"] == "waiting"
    monkeypatch.setattr(hub, "send", wait)
    asyncio.run(run())


def test_hub_folder_rechecks_source(hub):
    folder = hub.rec / "old"
    folder.mkdir()
    hub.store.set_settings({"fm_roots": [str(folder)]})
    job = hub.add("old/a.mp4", keep_original=False)
    ready(hub, job)
    (folder / "a.mp4").write_bytes(b"new")
    hub.poll()
    assert job["state"] == "failed" and (folder / "a.mp4").read_bytes() == b"new"
    job = hub.add("old/b.mp4", keep_original=False)
    ready(hub, job)
    hub.poll()
    assert job["state"] == "done" and (folder / "b.mp4").read_bytes() == b"re" and not hub.calls


@pytest.mark.parametrize("problem", ["probe", "size", "links", "inode", "collision"])
def test_inbox_checks_and_no_overwrite(hub, monkeypatch, problem):
    job = hub.add(keep_original=False)
    stage = ready(hub, job)
    probe, rename = rc.media.probe, files._renameat2

    def move(*args):
        dest = hub.rec / "own" / INBOX / args[-1]
        if problem == "collision":
            dest.write_bytes(b"existing")
        rename(*args)
        if problem == "size":
            dest.write_bytes(b"longer")
        elif problem == "links":
            (dest.parent / "link").hardlink_to(dest)
        elif problem == "inode":
            extra = dest.parent / "other"
            extra.write_bytes(b"ab")
            extra.replace(dest)

    def check(exe, path):
        if problem == "probe" and path.parent.name == INBOX:
            return {**INFO, "codec": "h264"}
        return probe(exe, path)

    monkeypatch.setattr(files, "_renameat2", move)
    monkeypatch.setattr(rc.media, "probe", check)
    hub.poll()
    assert job["state"] == "failed" and (hub.rec / job["source"]).read_bytes() == b"source"
    assert [c["op"] for c in hub.calls] == ["reserve", "release"]
    if problem == "collision":
        assert stage.exists() and (hub.rec / job["inbox"]).read_bytes() == b"existing"


@pytest.mark.parametrize("broken", [False, True])
def test_restart_preserves_even_unlisted_inbox_results(hub, broken):
    job = hub.add()
    ready(hub, job)
    hub.off.add("own")
    hub.poll()
    folder = hub.rec / "own" / INBOX
    kept = hub.rec / job["inbox"]
    orphan = folder / ("vr-" + "1" * 32 + ".mp4")
    orphan.write_bytes(b"orphan")
    (folder / ("vr-" + "2" * 32 + ".mp4")).symlink_to(kept)
    (folder / ("vr-" + "3" * 32 + ".mp4")).mkdir()
    (folder / ("vr-" + "4" * 32 + ".mp4")).hardlink_to(hub.rec / job["source"])
    (folder / "unknown.mp4").touch()
    if broken:
        hub.client.state_path.write_text("broken")
    before = set(folder.iterdir())
    assert hub.open().list_broken == broken
    assert set(folder.iterdir()) == before
    assert orphan.read_bytes() == b"orphan"
    assert kept.read_bytes() == b"re"
    if broken:
        hub.client._save()
        hub.open()
        assert orphan.exists() and kept.exists()


def test_cleanup_skips_symlink_directory(hub):
    folder = hub.rec / "own" / INBOX
    outside = hub.rec / "outside"
    outside.mkdir()
    path = outside / ("vr-" + "5" * 32 + ".mp4")
    path.touch()
    folder.rmdir()
    folder.symlink_to(outside)
    hub.open()
    assert path.exists()


def handoff(hub, i, *, name=None, size=None, mtime=None):
    path = name or f"own/{i}.mp4"
    st = (hub.rec / hub.source(path)).stat()
    row = dict(platform="own", key=f"own:{i}:0", session=i, path=path, kind="video", now=time.time(),
               size=st.st_size if size is None else size, mtime_ns=st.st_mtime_ns if mtime is None else mtime)
    assert hub.store.record_handoff(**row) == (True, None)
    return row


def consume(hub):
    asyncio.run(hub.client.placement.consume())


@pytest.mark.parametrize("case", ["disabled", "missing", "size", "mtime", "existing"])
def test_handoff_skipped(hub, case):
    hub.client.config["enabled"] = case != "disabled"
    row = handoff(hub, 1, size=99 if case == "size" else None, mtime=1 if case == "mtime" else None)
    if case == "missing":
        (hub.rec / row["path"]).unlink()
    if case == "existing":
        (hub.rec / "own/1.re-hevc.mp4").touch()
    consume(hub)
    assert not hub.store.next_handoffs(1) and not hub.requests()
    assert hub.store.record_handoff(**row) == (False, None)
    hub.client.config["enabled"] = True
    consume(hub)
    assert not hub.client.jobs


def test_handoff_once_after_restart(hub, monkeypatch):
    hub.client.config["enabled"] = True
    row = handoff(hub, 1)

    def crash(*args):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(hub.store, "finish_handoff", crash)
        with pytest.raises(Crash):
            consume(hub)
    assert len(hub.requests()) == len(hub.store.next_handoffs(1)) == 1
    hub.open().config["enabled"] = True
    consume(hub)
    assert len(hub.requests()) == len(hub.client.jobs) == 1
    assert hub.store.record_handoff(**row) == (False, str(hub.client.jobs[0]["id"]))
    assert not hub.store.next_handoffs(1)


def test_handoff_backlog_respects_capacity(hub, monkeypatch):
    from live_recorder.postproc import owned
    monkeypatch.setattr(owned, "MAX_ACTIVE", 3)
    hub.client.config["enabled"] = True
    for i in range(8):
        handoff(hub, i)
    for left in (5, 2, 0):
        consume(hub)
        consume(hub)
        assert len(hub.store.next_handoffs(20)) == left
        assert len(hub.requests()) == (3 if left else 2)
        for job in hub.client.jobs:
            if job["state"] == "queued":
                hub.worker_says(job, 1, "canceled")
        hub.poll()
    assert len({j["source"] for j in hub.client.jobs}) == len(hub.client.jobs) == 8


@pytest.mark.parametrize("case", ["stale", "in_use", "send", "lost"])
def test_handoff_temporary_failure(hub, monkeypatch, case):
    hub.client.config["enabled"] = True
    row = handoff(hub, 1)
    with monkeypatch.context() as patch:
        if case == "stale":
            hub.off.add("own")
        elif case == "in_use":
            patch.setattr(hub.peers["own"].fm, "_locked_source", lambda: [str(hub.rec / row["path"])])
        elif case == "send":
            def full(job):
                raise OSError("full")
            patch.setattr(hub.client, "_send", full)
        else:
            hub.drop.add("reserve")
        consume(hub)
        assert len(hub.store.next_handoffs(1)) == 1 and not hub.requests()
    hub.off.clear()
    hub.poll()
    hub.client.placement.later.clear()   # 미뤄 둔 때가 지났다
    consume(hub)
    assert not hub.store.next_handoffs(1) and len(hub.requests()) == 1


def test_handoff_cancel_while_reserving_is_not_taken_again(hub):
    """예약을 기다리는 자동 작업을 취소하면 인계도 끝난다. 남겨 두면 다음 돌기에 같은 작업이 다시 생긴다."""
    hub.client.config["enabled"] = True
    handoff(hub, 1)
    hub.drop.add("reserve")
    consume(hub)
    job, = hub.client.jobs
    hub.client.cancel(job["id"])
    hub.poll()
    assert job["state"] == "canceled" and not hub.peers["own"].held
    hub.client.placement.stopping = False
    consume(hub)
    assert not hub.store.next_handoffs(1) and hub.client.jobs == [job] and not hub.requests()


def test_handoff_waits_before_trying_an_absent_owner_again(hub, monkeypatch):
    """주인이 없는 동안 돌기마다 영상을 다시 읽고 작업 목록을 다시 쓰지 않는다. 그 주인만 미룬다."""
    hub.client.config["enabled"] = True
    now, probes = [100.0], []
    monkeypatch.setattr(hub.client.placement, "clock", lambda: now[0])
    monkeypatch.setattr(rc.media, "probe", lambda exe, path: probes.append(path.name) or {**INFO, "codec": "hevc"})
    handoff(hub, 1)
    handoff(hub, 2)
    hub.off.add("own")
    for _ in range(5):
        consume(hub)
    assert probes == ["1.mp4"] and not hub.client.jobs
    hub.off.clear()
    now[0] += 31
    consume(hub)
    assert len(hub.requests()) == 2 and not hub.store.next_handoffs(1)


def test_handoff_in_use_source_does_not_hold_the_ones_behind(hub, monkeypatch):
    hub.client.config["enabled"] = True
    row = handoff(hub, 1)
    handoff(hub, 2)
    with monkeypatch.context() as patch:
        patch.setattr(hub.peers["own"].fm, "_locked_source", lambda: [str(hub.rec / row["path"])])
        consume(hub)
    assert [r["path"] for r in hub.store.next_handoffs(5)] == [row["path"]]
    assert [j["source"] for j in hub.client.jobs] == ["own/2.mp4"]


def test_handoff_that_cannot_become_a_job_says_why(hub, caplog):
    hub.client.config["enabled"] = True
    handoff(hub, 1, size=99)
    with caplog.at_level("WARNING"):
        consume(hub)
    assert "자동 후처리 작업을 넣지 못했다" in caplog.text


def test_consumer_runs_in_queue_loop(hub):
    hub.client.config["enabled"] = True
    handoff(hub, 1)

    async def run():
        hub.client.start()
        try:
            async with asyncio.timeout(8):
                while hub.store.next_handoffs(1):
                    await asyncio.sleep(.02)
        finally:
            await hub.client.stop_loop()
        assert len(hub.requests()) == 1 and not hub.client.placement.running
    asyncio.run(run())


@pytest.mark.parametrize("keep", [True, False])
def test_only_owner_writes_recording_db(hub, keep):
    from conftest import CHANNEL
    from live_recorder.core import store

    src = hub.rec / hub.source("own/a.ts")
    db = store.Store(hub.rec.parent / "owner.sqlite3", hub.rec)
    hub.stack.callback(db.close)
    hub.peers["own"].bind(db)
    db.add_channel(CHANNEL, "시험", output_dir="own")
    sid = db.create_session(channel_id=CHANNEL, title="시험", live_id="l", ended_at=store.now_iso(),
                            finalize_status="done", output_path=str(src), final_path=str(src))
    hub.client.caps = {"rows": [dict(codec="hevc", method="software", device=None, state="ok",
                                     encoder="test", device_label="", rates=[dict(rate="crf", ok=True)])]}
    job = asyncio.run(hub.client.create({"path": "own/a.ts", "keep_original": keep, "rate": "crf"}))
    assert not job["auto"] and hub.calls[-1]["op"] == "reserve"
    ready(hub, job)
    hub.poll()
    assert job["state"] == "done"
    row = db.get_session(sid)
    assert row["output_path"] == row["final_path"] == str(src if keep else src.with_suffix(".mp4"))
    assert row["deleted_in_app_at"] is None
    assert src.exists() == keep


def test_cancel_unconfirmed_reserve(hub):
    hub.drop.add("reserve")
    job = hub.add()
    hub.client.cancel(job["id"])
    hub.open()
    hub.poll()
    assert not hub.requests() and not hub.peers["own"].held
    assert hub.client.jobs[0]["state"] == "canceled" and hub.calls[0] == hub.calls[1]


def test_release_after_worker_failure(hub):
    job = hub.add()
    hub.worker_says(job, 1, "failed", detail="작업 실패")
    hub.poll()
    assert job["state"] == "failed" and not hub.peers["own"].held
    assert hub.calls[-1]["op"] == "release"


def test_handoff_same_key_different_path(hub):
    hub.client.config["enabled"] = True
    handoff(hub, 1)
    consume(hub)
    handoff(hub, 1, name="own/next.mp4")
    consume(hub)
    assert len(hub.requests()) == 2


def test_release_after_interrupted_platform_operation(hub, monkeypatch):
    job = hub.add()
    hub.worker_says(job, 1, "canceled")
    send = hub.send
    rejected = []

    def interrupted(platform, path, body):
        if not rejected or rejected[0] == body["request_id"]:
            rejected.append(body["request_id"])
            return dict(ok=False, reason="error", request_id=body["request_id"])
        return send(platform, path, body)

    monkeypatch.setattr(hub, "send", interrupted)
    hub.poll()
    assert job["state"] == "waiting" and hub.peers["own"].held
    hub.poll()
    assert job["state"] == "canceled" and not hub.peers["own"].held


def test_handoff_unreachable_first_batch_does_not_hide_other_platform(hub):
    from live_recorder.postproc import owned
    hub.client.config["enabled"] = True
    hub.off.add("own")
    for i in range(owned.BATCH):
        handoff(hub, i)
    path = hub.source("other/new.mp4")
    st = (hub.rec / path).stat()
    hub.store.record_handoff(platform="other", key="other:1:0", session=1, path=path, kind="video",
                             size=st.st_size, mtime_ns=st.st_mtime_ns)
    for _ in range(2):
        consume(hub)
    assert [j["source"] for j in hub.client.jobs] == [path]
    assert len(hub.store.next_handoffs(100)) == owned.BATCH


def test_owner_cannot_fill_executor(hub, monkeypatch):
    """느린 한 주인의 요청들이 공용 스레드를 모두 차지하지 않는다."""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    jobs = [hub.add(f"own/{i}.mp4") for i in range(3)]
    other = hub.add("other/a.mp4")
    for job in [*jobs, other]:
        ready(hub, job)
    hub.off.update(hub.peers)
    hub.poll()
    hub.off.clear()
    send = hub.send
    gate = threading.Event()

    def slow(platform, path, body):
        if platform == "own":
            gate.wait(6)
        else:
            gate.set()
        return send(platform, path, body)

    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=3))
        await hub.client._poll()
        try:
            await asyncio.wait_for(asyncio.shield(hub.client.placement.running[other["id"]]), 2)
            assert other["state"] == "done"
        finally:
            gate.set()
            await hub.client.placement.drain()

    monkeypatch.setattr(hub, "send", slow)
    asyncio.run(run())


def test_hub_never_dispatches_imported_request_without_reservation(hub):
    job = hub.add()
    request = hub.queue / "requests" / (job["key"] + ".json")
    job["request"] = rp.read_json(request)
    request.unlink()
    for field in ("reservation_id", "expected", "dest", "owner"):
        del job[field]
    hub.client._save()
    hub.open()
    hub.poll()
    assert not hub.requests()
    assert hub.client.jobs[0]["state"] == "failed"


def test_nothing_reaches_the_worker_before_the_owner_confirms(hub):
    hub.drop.add("reserve")
    job = hub.add()
    hub.off.add("own")
    hub.poll()
    assert job["state"] == "waiting" and not hub.requests()


@pytest.mark.parametrize("wrong", [dict(ok=False, reason="busy"), dict(ok=True, request_id="other")])
def test_an_answer_that_is_not_the_result_is_asked_again(hub, monkeypatch, wrong):
    job = hub.add()
    ready(hub, job)
    send = hub.send

    def early(platform, path, body):
        if body["op"] == "publish":
            hub.calls.append(body.copy())
            return {**dict(request_id=body["request_id"], reason=None), **wrong}
        return send(platform, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(hub, "send", early)
        hub.poll()
        assert job["state"] == "waiting" and hub.peers["own"].held
        with pytest.raises(rc.JobError, match="취소할 수 없"):
            hub.client.cancel(job["id"])
    hub.poll()
    assert job["state"] == "done" and hub.calls[-1] == hub.calls[-2]


def test_one_source_has_one_running_job(hub):
    job = hub.add(keep_original=True)
    hub.client.config["name_template"] = "{name}-둘째"   # 결과 이름이 겹치지 않아도
    with pytest.raises(rc.JobError) as refused:
        asyncio.run(hub.client.create({"path": job["source"], "keep_original": False}, auto=True))
    assert refused.value.status == 423 and hub.client.jobs == [job] and [c["op"] for c in hub.calls] == ["reserve"]


def test_hub_folder_removed_from_the_settings_is_not_changed(hub):
    folder = hub.rec / "old"
    folder.mkdir()
    hub.store.set_settings({"fm_roots": [str(folder)]})
    job = hub.add("old/a.mp4", keep_original=False)
    ready(hub, job)
    hub.store.set_settings({"fm_roots": []})
    hub.poll()
    assert job["state"] == "failed" and (folder / "a.mp4").read_bytes() == b"source"


def test_unconfirmed_handoff_keeps_its_finished_job(hub, monkeypatch):
    """끝난 작업을 목록에서 먼저 빼면, 확정하지 못한 인계가 같은 영상을 한 번 더 처리한다."""
    hub.client.config["enabled"] = True
    handoff(hub, 1)

    def crash(*_):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(hub.store, "finish_handoff", crash)
        with pytest.raises(Crash):
            consume(hub)
    job, = hub.client.jobs
    hub.worker_says(job, 1, "canceled")
    hub.poll()
    assert job["state"] == "canceled" and job["handoff_id"]
    assert hub.client._prune(time.time() + 10 ** 6) == 0 and hub.client.jobs == [job]
    consume(hub)
    assert not hub.store.next_handoffs(1) and hub.client._prune(time.time() + 10 ** 6) == 1


def test_turning_auto_off_drops_the_job_still_waiting_for_its_owner(hub):
    hub.client.config["enabled"] = True
    handoff(hub, 1)
    hub.drop.add("reserve")
    consume(hub)
    job, = hub.client.jobs
    hub.client.config["enabled"] = False
    consume(hub)
    hub.poll()
    assert job["state"] == "canceled" and not hub.requests() and not hub.peers["own"].held
    assert not hub.store.next_handoffs(1)
