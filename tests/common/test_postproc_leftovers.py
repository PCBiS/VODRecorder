"""남은 후처리 결과를 직접 읽고, 지우기 직전에 다시 확인한다."""

import json
import time

import pytest

from live_recorder.postproc import client as rc
from live_recorder.postproc.owned import INBOX, stamp
from reencode_worker import protocol as rp
from test_postproc_place import hub

KEY = "1-" + "b" * 32
INCOMING = "vr-" + "a" * 32 + ".mp4"


def hello(hub, running=None, seq=1):
    rp.write_json(hub.queue / "worker" / "hello.json", dict(seq=seq, at=time.time(), running=running))
    hub.client._read_hello()


def listing(hub):
    from live_recorder.postproc import leftovers

    return leftovers.listing(hub.client)


def single(hub):
    item, = listing(hub)["items"]
    return item


@pytest.fixture
def result(hub):
    hello(hub)
    path = hub.client.staging / (KEY + ".mp4")
    path.write_bytes(b"result")
    return path


def test_list_includes_inactive_platform_and_preserves_precision(hub, result):
    inbox = hub.rec / "other" / INBOX / INCOMING
    inbox.touch()
    failed = result.with_suffix(".failed.mp4")
    failed.touch()
    hub.off.add("other")
    data = listing(hub)
    assert not data["truncated"] and str(hub.rec) not in json.dumps(data)
    rows = {r["name"]: r for r in data["items"]}
    assert set(rows) == {result.name, inbox.name, failed.name}
    for path in (result, failed, inbox):
        row = rows[path.name]
        assert (row["kind"], row["platform"]) == (("inbox", "other") if path == inbox else ("staging", ""))
        assert row["deletable"] and not row["reason"]
        st = path.stat()
        assert row["stamp"] == {k: str(v) for k, v in stamp(st).items()}
        assert row["size"] == st.st_size and row["mtime"] == st.st_mtime


def test_listing_is_bounded(hub, result, monkeypatch):
    from live_recorder.postproc import leftovers

    monkeypatch.setattr(leftovers, "LIMIT", 1)
    assert not listing(hub)["truncated"]
    (hub.rec / "other" / INBOX / INCOMING).touch()
    data = listing(hub)
    assert data["truncated"] and len(data["items"]) == 1


def test_listing_never_follows_platform_links(hub, result):
    folder = hub.rec / "other" / INBOX
    outside = hub.rec.parent / "outside"
    folder.rename(outside)
    (outside / INCOMING).touch()
    folder.symlink_to(outside)
    assert single(hub)["name"] == result.name


def selection(item):
    return {field: item[field] for field in ("kind", "platform", "name", "stamp")}


def delete(hub, item):
    from live_recorder.postproc import leftovers

    leftovers.delete(hub.client, selection(item))


def protected(hub, item):
    path = hub.rec / item["platform"] / INBOX if item["kind"] == "inbox" else hub.client.staging
    target = path / item["name"]
    before = target.lstat()
    with pytest.raises(rc.JobError):
        delete(hub, item)
    assert target.lstat() == before


def job_for(path, hub, state="failed"):
    job = dict(id=1, key=KEY, token=KEY.split("-")[1], state=state, result_path=str(path.relative_to(hub.rec)))
    hub.client.jobs.append(job)
    return job


@pytest.mark.parametrize("state", ["done", "failed", "canceled"])
def test_finished_state_is_enough_only_without_request(hub, result, state):
    job = job_for(result, hub)
    hub.worker_says(job, 1, state)
    assert single(hub)["deletable"]
    (hub.queue / "requests" / (KEY + ".json")).touch()
    assert not single(hub)["deletable"]


@pytest.mark.parametrize("field", ["source", "output", "side_output", "final_output", "target", "dest", "inbox",
                                   "result_path", "change", "request", "handoff"])
def test_each_unfinished_reference_blocks_inbox(hub, result, field):
    path = hub.rec / "other" / INBOX / INCOMING
    result.rename(path)
    rel = str(path.relative_to(hub.rec))
    nested = {"change": {"inbox": rel}, "request": {"source": rel}, "handoff": {"path": rel}}
    hub.client.jobs.append({"state": "waiting", "key": KEY, field: nested.get(field, rel)})
    item = single(hub)
    assert not item["deletable"] and item["reason"]
    protected(hub, item)


@pytest.mark.parametrize("case", ["active_key", "request", "request_link", "state", "bad_state", "wrong_key",
                                  "state_folder", "running", "no_hello", "invalid_hello", "stale", "old_hello",
                                  "unknown_running", "no_queue", "broken", "marker"])
def test_one_unsafe_condition_is_enough(hub, result, case):
    job = job_for(result, hub)
    state = hub.queue / "state" / (KEY + ".json")
    worker = hub.queue / "worker" / "hello.json"
    request = hub.queue / "requests" / state.name
    if case == "active_key":
        job.pop("result_path")
        job["state"] = "verifying"
    elif case == "request":
        request.touch()
    elif case == "request_link":
        request.symlink_to(hub.rec / "missing")
    elif case == "state":
        hub.worker_says(job, 1, "paused")
    elif case == "bad_state":
        state.write_text("broken")
    elif case == "wrong_key":
        hub.worker_says({**job, "token": "c" * 32}, 1, "done")
    elif case == "state_folder":
        state.parent.rmdir()
    elif case == "running":
        rp.write_json(worker, dict(seq=2, at=time.time(), running=KEY))
    elif case == "no_hello":
        worker.unlink()
    elif case == "invalid_hello":
        worker.write_text("broken")
    elif case == "stale":
        hub.client.hello_hb.changed -= rc.HELLO_STALE + 1
    elif case == "old_hello":
        rp.write_json(worker, dict(seq=1, at=time.time() - 100, running=None))
    elif case == "unknown_running":
        rp.write_json(worker, dict(seq=2, at=time.time(), running="bad"))
    elif case == "no_queue":
        hub.client.queue = None
    elif case == "broken":
        hub.client.list_broken = True
    elif case == "marker":
        hub.client.state_path.with_name("jobs.json.broken").touch()
    item = single(hub)
    assert not item["deletable"] and item["reason"]
    protected(hub, item)


@pytest.mark.parametrize("case", ["symlink", "hardlink", "directory", "part", "name", "uppercase", "wrong_folder"])
def test_unsafe_entries_are_visible_but_protected(hub, result, case):
    if case in ("symlink", "hardlink", "directory"):
        target = hub.rec.parent / "other-file"
        result.rename(target)
        if case == "symlink":
            result.symlink_to(target)
        elif case == "hardlink":
            result.hardlink_to(target)
        else:
            result.mkdir()
    else:
        names = {"part": result.name + ".part", "name": "1-short.mp4",
                 "uppercase": KEY.upper() + ".mp4", "wrong_folder": INCOMING}
        result = result.rename(result.parent / names[case])
    item = single(hub)
    assert item["name"] == result.name and not item["deletable"] and item["reason"]
    protected(hub, item)


@pytest.mark.parametrize("kind", ["staging", "failed", "inbox"])
def test_delete_saves_first_and_logs_only_location(hub, result, kind, caplog, monkeypatch):
    if kind == "inbox":
        hub.off.add("other")
        result = result.rename(hub.rec / "other" / INBOX / INCOMING)
    elif kind == "failed":
        result = result.rename(result.with_suffix(".failed.mp4"))
    job = job_for(result, hub, "waiting")
    hub.client._save()
    job["state"] = "failed"
    item = single(hub)
    assert item["deletable"]
    import os

    original = os.unlink

    def checked(name, *, dir_fd=None):
        assert dir_fd is not None and name == result.name
        assert os.path.samestat(os.fstat(dir_fd), result.parent.stat())
        assert hub.saved()[0]["state"] == "failed"
        return original(name, dir_fd=dir_fd)

    with caplog.at_level("INFO"), monkeypatch.context() as patch:
        patch.setattr(os, "unlink", checked)
        delete(hub, item)
    assert not result.exists()
    record, = [r for r in caplog.records if getattr(r, "event", "") == "reencode_leftover_deleted"]
    assert (record.reason, record.platform, record.count) == (item["kind"], item["platform"], 1)
    assert item["name"] not in record.message


@pytest.mark.parametrize("field", ["dev", "ino", "size", "mtime_ns"])
def test_each_stamp_field_is_rechecked(hub, result, field):
    item = single(hub)
    item["stamp"][field] = str(int(item["stamp"][field]) + 1)
    protected(hub, item)


@pytest.mark.parametrize("case", ["swap", "link", "folder", "hardlink", "active", "running", "request", "save"])
def test_delete_checks_again_after_save(hub, result, case, monkeypatch):
    item = single(hub)
    assert item["deletable"]
    original = hub.client._save
    other = hub.rec / "other-file"
    other.write_bytes(b"other")

    def save():
        if case == "save":
            raise OSError("full")
        original()
        if case == "swap":
            other.replace(result)
        elif case == "link":
            result.unlink()
            result.symlink_to(other)
        elif case == "folder":
            folder = result.parent
            folder.rename(hub.rec / "moved")
            folder.symlink_to(hub.rec / "moved")
        elif case == "hardlink":
            (hub.rec / "another").hardlink_to(result)
        elif case == "active":
            job_for(result, hub, "waiting")
        elif case == "running":
            hello(hub, running=KEY)
        elif case == "request":
            (hub.queue / "requests" / (KEY + ".json")).touch()

    monkeypatch.setattr(hub.client, "_save", save)
    with pytest.raises(rc.JobError) as exc:
        delete(hub, item)
    assert exc.value.status == (503 if case == "save" else 409)
    assert result.read_bytes() == (b"other" if case in ("swap", "link") else b"result")


@pytest.mark.parametrize("case", ["request", "state", "running"])
def test_finished_inbox_job_still_checks_worker_by_key(hub, result, case):
    result = result.rename(hub.rec / "other" / INBOX / INCOMING)
    job = job_for(result, hub)
    item = single(hub)
    assert item["deletable"]
    if case == "request":
        (hub.queue / "requests" / (KEY + ".json")).touch()
    elif case == "state":
        hub.worker_says(job, 1, "running")
    else:
        hello(hub, running=KEY)
    protected(hub, item)
