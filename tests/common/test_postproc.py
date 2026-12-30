"""후처리 대기열을 허브와 함께 쓰기와 작업 목록의 내구성. 인코딩은 하지 않고 작업기의 상태 파일을 흉내 낸다."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from live_recorder.hub import postproc, statelink, webapp
from live_recorder.hub.app import HubApp
from live_recorder.hub.store import HubStoreError
from live_recorder.postproc import client as rc
from reencode_worker import protocol as rp
from test_hub_web import Site, issue

INFO = {**rc.media.EMPTY, "duration": 60.0}


class Desk:
    """녹화 폴더 하나와 대기열. `open()`은 다시 뜬 것과 같다."""

    def __init__(self, tmp_path):
        self.rec, self.queue, self.data = tmp_path / "rec", tmp_path / "queue", tmp_path / "data"
        (self.rec / rp.STAGING_NAME).mkdir(parents=True)
        self.data.mkdir()
        rp.ensure_dirs(self.queue)
        self.open()

    def open(self):
        self.client = rc.Client(SimpleNamespace(record_root=str(self.rec), ffprobe="ffprobe"), self.data,
                                logging.getLogger("test.postproc"), queue=self.queue)
        return self.client

    def source(self, name="방송.mp4"):
        (self.rec / name).write_bytes(b"source")
        return name

    def add(self, name="방송.mp4", **body):
        return asyncio.run(self.client.create({"path": self.source(name), **body}, auto=True))

    def saved(self):
        return json.loads((self.data / "jobs.json").read_text(encoding="utf-8"))

    def requests(self):
        return sorted(p.stem for p in (self.queue / "requests").glob("*.json"))

    def worker_says(self, job, seq, state, **values):
        rp.write_json(self.queue / "state" / f"{job['key']}.json",
                      {"id": job["id"], "token": job["token"], "seq": seq, "state": state, **values})

    def result(self, job, data=b"re"):
        path = self.rec / rp.STAGING_NAME / f"{job['key']}.mp4"
        path.write_bytes(data)
        return path

    def poll(self):
        asyncio.run(self.client._poll())


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(rc.media, "probe", lambda _exe, path: {**INFO, "codec": "hevc" if path.parent.name == rp.STAGING_NAME else "h264"})
    return Desk(tmp_path)


# ---- 작업 목록의 내구성 ----

def test_the_job_is_on_disk_before_the_request_and_the_request_is_not_left_in_the_list(desk, monkeypatch):
    order = []
    real_save, real_send = rc.write_saved, rc.write_json

    def save(path, value):
        real_save(path, value)
        if path.name == "jobs.json":
            order.append(("saved", [j["id"] for j in value], [bool(j.get("request")) for j in value]))

    def send(path, data, **kwargs):
        if path.parent.name == "requests":
            order.append(("sent", data["id"]))
        real_send(path, data, **kwargs)

    monkeypatch.setattr(rc, "write_saved", save)
    monkeypatch.setattr(rc, "write_json", send)
    job = desk.add()
    assert order == [("saved", [1], [True]), ("sent", 1), ("saved", [1], [False])]
    assert "request" not in job and desk.requests() == [job["key"]]


def test_a_job_saved_but_not_sent_is_sent_once_after_a_restart(desk, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(_job):
        raise Killed

    monkeypatch.setattr(desk.client, "_send", killed)
    with pytest.raises(Killed):
        desk.add()
    assert desk.requests() == [] and len(desk.saved()) == 1
    client = desk.open()
    job = client.jobs[0]
    client._send_left()
    request = rp.read_json(desk.queue / "requests" / f"{job['key']}.json")
    assert rp.check_request(request, job["key"])["source"] == "방송.mp4"
    assert desk.requests() == [job["key"]] and "request" not in desk.saved()[0]
    (desk.queue / "requests" / f"{job['key']}.json").unlink()
    client._send_left()
    desk.open()._send_left()
    assert desk.requests() == []


def test_the_running_queue_sends_what_was_left(desk, monkeypatch):
    monkeypatch.setattr(desk.client, "_send", lambda _job: None)
    desk.add()
    client = desk.open()

    async def run():
        client.start()
        try:
            async with asyncio.timeout(10):
                while client.jobs[0].get("request"):
                    await asyncio.sleep(0.01)
        finally:
            await client.stop_loop()

    asyncio.run(run())
    assert desk.requests() == [client.jobs[0]["key"]]


def test_a_finished_job_is_not_sent_again(desk):
    job = desk.add()
    job["request"], job["state"] = {"id": 1}, "canceled"
    (desk.queue / "requests" / f"{job['key']}.json").unlink()
    desk.client._send_left()
    assert desk.requests() == []


@pytest.mark.parametrize("error, shown", [(rp.ProtocolError("링크"), rc.JobError), (OSError(28, "No space"), OSError)])
def test_a_request_that_cannot_be_written_leaves_no_job(desk, monkeypatch, error, shown):
    real = rc.write_json

    def fail(path, data, **kwargs):
        if path.parent.name == "requests":
            raise error
        real(path, data, **kwargs)

    monkeypatch.setattr(rc, "write_json", fail)
    with pytest.raises(shown):
        desk.add()
    assert desk.client.jobs == [] and desk.saved() == []


def test_a_list_that_cannot_be_saved_sends_nothing(desk, monkeypatch):
    def fail(_path, _value):
        raise OSError(28, "No space")

    monkeypatch.setattr(rc, "write_saved", fail)
    with pytest.raises(OSError):
        desk.add()
    assert desk.client.jobs == [] and desk.requests() == []


def test_a_sent_job_survives_a_failure_to_save_afterwards(desk, monkeypatch):
    real, calls = rc.write_saved, []

    def fail_later(path, value):
        if path.name == "jobs.json":
            calls.append(path)
            if len(calls) > 1:
                raise OSError(28, "No space")
        real(path, value)

    monkeypatch.setattr(rc, "write_saved", fail_later)
    job = desk.add()
    assert desk.client.jobs == [job] and desk.requests() == [job["key"]]


def test_saved_files_reach_the_disk_before_they_replace_the_old_ones(tmp_path, monkeypatch):
    steps = []
    real_sync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (steps.append("fsync"), real_sync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (steps.append("replace"), real_replace(a, b))[1])
    rc.write_saved(tmp_path / "jobs.json", [{"id": 1}])
    assert steps == ["fsync", "replace", "fsync"]
    assert json.loads((tmp_path / "jobs.json").read_text()) == [{"id": 1}] and len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("content", [b"", b"[{", b'{"id": 1}'])
def test_an_unreadable_list_is_kept_aside_and_ids_are_not_reused(desk, content):
    first = desk.add()
    (desk.data / "jobs.json").write_bytes(content)
    client = desk.open()
    assert client.list_broken and client.jobs == []
    assert (desk.data / "jobs.json.broken").read_bytes() == content
    assert desk.add("다음.mp4")["id"] == first["id"] + 1
    assert not desk.open().list_broken


def test_a_missing_list_is_an_ordinary_first_start(desk):
    assert not desk.client.list_broken and not list(desk.data.glob("*.broken"))


def test_unfinished_jobs_are_always_saved_and_only_old_finished_ones_drop_out(desk):
    first = desk.add()
    done = [{"id": n, "state": "done"} for n in range(2, rc.KEEP_DONE + 5)]
    desk.client.jobs += done
    desk.client._save()
    saved = [j["id"] for j in desk.saved()]
    assert saved == [first["id"], *[j["id"] for j in done[-rc.KEEP_DONE:]]]


def test_progress_alone_does_not_write_the_list(desk, monkeypatch):
    job = desk.add()
    desk.worker_says(job, 1, "running", progress=0.1)
    desk.poll()
    assert desk.saved()[0]["state"] == "running" and desk.saved()[0]["started_at"]
    writes, real = [], rc.write_saved
    monkeypatch.setattr(rc, "write_saved", lambda path, value: (writes.append(path.name), real(path, value)))
    desk.worker_says(job, 2, "running", progress=0.5)
    desk.poll()
    assert job["progress"] == 0.5 and writes == []
    desk.worker_says(job, 3, "paused", progress=0.5)
    desk.poll()
    assert "jobs.json" in writes and desk.saved()[0]["state"] == "paused"


# ---- 끝난 작업의 오류 ----

def finish(desk, job, seq=5):
    desk.worker_says(job, seq, "done", progress=1.0, verify={"checks": {"decode_errors": True, "frames": True, "quality": True}})
    desk.poll()


def test_an_error_while_placing_the_result_ends_the_job_with_the_reason(desk, monkeypatch):
    job = desk.add()
    result = desk.result(job)

    def fail(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "link", fail)
    finish(desk, job)
    assert job["state"] == "failed" and "Permission denied" in job["detail"] and "원본은 그대로 있고" in job["detail"]
    assert result.name in job["detail"] and result.exists() and (desk.rec / "방송.mp4").exists()
    assert desk.saved()[0]["state"] == "failed" and job["ended_at"]


def test_the_reason_says_where_the_files_are_when_the_source_is_already_gone(desk, monkeypatch):
    job = desk.add(keep_original=False)
    assert not job["keep_original"]
    desk.result(job, b"r")
    real = os.link

    def second_fails(src, dst, **kwargs):
        if dst.name == "방송.mp4":
            raise OSError(5, "Input/output error")
        real(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", second_fails)
    finish(desk, job)
    side = desk.rec / job["side_output"]
    assert job["state"] == "failed" and "원본은 이미 지웠고" in job["detail"] and side.name in job["detail"] and side.exists()


def test_leftovers_that_cannot_be_removed_do_not_turn_a_good_result_into_a_failure(desk, monkeypatch, caplog):
    job = desk.add()
    desk.result(job)
    real = rc.Path.unlink

    def unlink(path, *args, **kwargs):
        if path.parent.name in ("requests", "state"):
            raise PermissionError(13, "Permission denied")
        real(path, *args, **kwargs)

    monkeypatch.setattr(rc.Path, "unlink", unlink)
    with caplog.at_level(logging.WARNING, logger="test.postproc"):
        finish(desk, job)
    assert job["state"] == "done" and (desk.rec / job["output"]).read_bytes() == b"re"
    assert len([r for r in caplog.records if "정리 실패" in r.getMessage()]) == 1


# ---- 녹화 중인지 모르는 플랫폼 ----

def busy_file(desk):
    return rp.read_json(desk.queue / "control" / "busy.json")


def test_an_unknown_platform_counts_as_recording(desk, caplog):
    client, answer = desk.client, {"recording": 0, "finalizing": 0, "unknown": ["cime"]}
    client.activity = lambda: answer
    with caplog.at_level(logging.WARNING, logger="test.postproc"):
        asyncio.run(client.refresh())
        asyncio.run(client.refresh())
    assert client.busy() and client.unknown == ["cime"] and busy_file(desk)["busy"] is True and busy_file(desk)["mode"] == "pause"
    assert len([r for r in caplog.records if "cime" in r.getMessage()]) == 1
    answer = {"recording": 0, "finalizing": 0}
    asyncio.run(client.refresh())
    assert not client.busy() and client.unknown == [] and busy_file(desk)["busy"] is False


def test_a_refused_source_makes_no_job(desk):
    desk.client.refuse_source = lambda relative: f"받지 않음 {relative}"
    with pytest.raises(rc.JobError, match="받지 않음 방송.mp4"):
        desk.add()
    assert desk.client.jobs == [] and desk.requests() == []


# ---- 허브 ----

@pytest.fixture
def hub(tmp_path, monkeypatch):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS", rc.QUEUE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
    made = []

    def make(*, queue=True, ffprobe="true", account=True):
        s = Site(tmp_path, account=account)
        made.append(s)
        s.queue = tmp_path / "queue"
        if queue:
            s.queue.mkdir()
            (tmp_path / "rec" / rp.STAGING_NAME).mkdir(parents=True)
            monkeypatch.setenv(rc.QUEUE_ENV, str(s.queue))
        s.cfg = type(s.cfg)(**{**s.cfg.__dict__, "ffprobe": ffprobe})
        s.ctx.cfg = s.cfg
        s.ctx.postproc = postproc.build(s.cfg, s.receiver)
        s.app = HubApp(s.receiver, webapp.create_app(s.ctx))
        return s

    yield make
    for s in made:
        s.store.close()


def test_hub_without_a_worker_has_no_queue_and_no_addresses(hub):
    s = hub(queue=False)
    assert s.ctx.postproc is None and not (s.cfg.hub_extensions_dir / postproc.NAME).exists()
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        assert client.get("/api/reencode/jobs").status_code == 404
        assert client.get(LEFTOVERS).status_code == 404
        assert s.change(client, "POST", LEFTOVERS + "/delete", json={}).status_code == 404


def test_hub_runs_the_queue_and_only_a_session_reaches_it(hub):
    s = hub()
    assert s.ctx.postproc.state_path.parent == s.cfg.data_dir / "hub" / "ext" / "reencode"
    with TestClient(s.app, follow_redirects=False) as client:
        assert client.get("/api/reencode/jobs").status_code == 401
        s.login(client)
        value, _ = issue(s, client, "operate")
        jobs = client.get("/api/reencode/jobs").json()
        assert jobs["jobs"] == [] and jobs["worker"]["state"] == "absent"
        assert client.post("/api/reencode/pause", headers={"Origin": "http://testserver"}).status_code == 403   # CSRF 값이 없다
        assert s.change(client, "POST", "/api/reencode/pause").json()["user_paused"] is True
        keyed = client.get("/api/reencode/jobs", headers={"Authorization": f"Bearer {value}"})
        assert keyed.status_code == 403
        assert s.ctx.postproc._task is not None and not s.ctx.postproc._task.done()
        stopped, stop = [], s.ctx.postproc.stop_loop

        async def stop_loop():
            await stop()
            stopped.append(s.ctx.postproc._task.done())

        s.ctx.postproc.stop_loop = stop_loop
        (s.cfg.record_root / "a.mp4").write_bytes(b"x")
        refused = s.change(client, "POST", "/api/reencode/jobs", json={"path": "a.mp4"})
        assert refused.status_code == 400 and "등록된 폴더" in refused.text and (s.cfg.record_root / "a.mp4").exists()
    assert stopped == [True]


@pytest.mark.parametrize("status", [503, 423, 400])
def test_create_route_keeps_job_error_status(hub, monkeypatch, status):
    s = hub()

    async def refused(body):
        raise rc.JobError("등록할 수 없습니다", status)

    monkeypatch.setattr(s.ctx.postproc, "create", refused)
    with TestClient(s.app) as client:
        s.login(client)
        assert s.change(client, "POST", "/api/reencode/jobs", json={}).status_code == status


LEFTOVERS = "/api/reencode/leftovers"


def test_leftovers_are_only_for_signed_in_hub_sessions(hub):
    from test_postproc_leftovers import KEY, selection
    import time

    s = hub()
    queue = s.ctx.postproc
    path = queue.staging / (KEY + ".mp4")
    path.touch()
    rp.write_json(s.queue / "worker" / "hello.json", dict(seq=1, at=time.time(), running=None))
    queue._read_hello()
    remove = LEFTOVERS + "/delete"
    with TestClient(s.app) as client:
        assert client.get(LEFTOVERS).status_code == client.post(remove, json={}).status_code == 401
        s.login(client)
        item, = client.get(LEFTOVERS).json()["items"]
        assert item["deletable"]
        body = selection(item)
        for scope in ("view", "operate", "archive"):
            value, _ = issue(s, client, scope)
            headers = {"Authorization": f"Bearer {value}"}
            assert client.get(LEFTOVERS, headers=headers).status_code == 403
            assert s.change(client, "POST", remove, headers=headers, json=body).status_code == 403
        assert client.post(remove, headers={"Origin": "http://testserver"}, json=body).status_code == 403
        for invalid in ({"name": "../" + path.name}, {"platform": ".."}, {"kind": "other"},
                        {"path": str(path)}, {"stamp": {}}, {"stamp": None}):
            assert s.change(client, "POST", remove, json={**body, **invalid}).status_code == 400
        assert path.exists()
        assert s.change(client, "POST", remove, json=body).json() == {"deleted": 1}
        assert not path.exists()
        assert s.change(client, "POST", remove, json=body).status_code == 409


def test_leftovers_block_view_only(hub):
    s = hub(account=False)
    with TestClient(s.app) as client:
        assert client.get(LEFTOVERS).status_code == 403
        assert client.post(LEFTOVERS + "/delete", json={}).status_code == 403


def test_leftovers_are_not_in_shared_routes(desk):
    from live_recorder.postproc import routes

    assert not any(r.path.startswith(LEFTOVERS) for r in routes.build(lambda: desk.client).routes)


def test_hub_holds_the_queue_until_every_platform_is_known(hub):
    s = hub()
    assert s.ctx.postproc.busy()                                                   # 첫 보고를 읽기 전에도 녹화 중으로 본다
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        for platform in s.peers:                                                   # 켠 적이 있는 플랫폼만 응답이 없을 때 모른다
            assert s.report(client, platform, activity_count=0).status_code == 200
            s.store.choose(platform, True)
        shown = client.get("/api/reencode/jobs").json()
        assert shown["recording"] is False and shown["unknown"] == []
        assert s.report(client, "cime", seq=2, activity_count=2, unfinished=1).status_code == 200
        shown = client.get("/api/reencode/jobs").json()
        assert shown["recording"] is True and shown["unknown"] == []
        s.mono += statelink.STALE_AFTER + 1
        assert s.report(client, "chzzk", seq=2, activity_count=0).status_code == 200
        shown = client.get("/api/reencode/jobs").json()
        assert shown["recording"] is True and shown["unknown"] == ["cime"]
        assert rp.read_json(s.queue / "control" / "busy.json")["busy"] is True


@pytest.mark.parametrize("ffprobe", ["/없는/ffprobe", "false"])
def test_hub_without_a_working_ffprobe_starts_and_says_why(hub, ffprobe):
    s = hub(ffprobe=ffprobe)
    with TestClient(s.app, follow_redirects=False) as client:
        s.login(client)
        worker = client.get("/api/reencode/worker").json()
        assert worker["state"] == "unconfigured" and "ffprobe" in worker["detail"]
        assert s.change(client, "POST", "/api/reencode/jobs", json={"path": "a.mp4"}).status_code == 400
        assert client.get("/api/platforms").status_code == 200


def test_activity_splits_recording_from_finalizing_and_names_the_unknown(hub, monkeypatch):
    s = hub(queue=False)
    assert s.receiver.activity() == {"recording": 0, "finalizing": 0, "unknown": []}      # 켠 적도 보고한 적도 없다
    with TestClient(s.app, follow_redirects=False) as client:
        assert s.report(client, "chzzk", activity_count=3, unfinished=2).status_code == 200
        assert s.receiver.activity() == {"recording": 1, "finalizing": 2, "unknown": []}
        assert s.report(client, "cime").status_code == 200                                # 수를 알리지 않은 보고
        assert s.receiver.activity()["unknown"] == ["cime"]
        assert s.report(client, "cime", seq=2, activity_count=0).status_code == 200
        assert s.receiver.activity()["unknown"] == []
        s.receiver._snapshots["cime"] = dataclasses.replace(s.receiver.snapshot("cime"), version_ok=False)      # 판이 다른 보고
        assert s.receiver.activity()["unknown"] == ["cime"]
        s.mono += statelink.STALE_AFTER + 1

        def broken(_platform):
            raise HubStoreError("DB")

        monkeypatch.setattr(s.receiver, "_may_be_busy", broken)
        assert s.receiver.activity() == {"recording": 0, "finalizing": 0, "unknown": ["chzzk", "cime"]}


def test_local_adapter_preserves_names_and_messages(desk):
    assert type(desk.client.placement).__name__ == "LocalPlacement"
    job = desk.add(keep_original=False)
    desk.result(job)
    finish(desk, job)
    assert job["output"] == "방송.mp4" and (desk.rec / job["output"]).read_bytes() == b"re"
    assert job["detail"] == "검증 통과. 원본을 지우고 결과를 원본 이름(방송.mp4)으로 바꿨습니다"
    job = desk.add("실패.mp4")
    (desk.client.staging / f"{job['key']}.failed.mp4").write_bytes(b"bad")
    desk.worker_says(job, 1, "failed", detail="실패")
    desk.poll()
    assert job["detail"] == "실패. 결과는 실패.re-hevc.mp4.failed로 남겼습니다"
    assert (desk.rec / "실패.re-hevc.mp4.failed").read_bytes() == b"bad"
