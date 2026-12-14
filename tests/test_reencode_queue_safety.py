"""후처리 작업 폴더 규약의 파일 안전 검사.

- 하위 폴더(requests·control 등)가 링크이면 만들기·읽기·쓰기를 모두 거부하고 링크 대상에 파일을 만들지 않는다
- 하드 링크된 파일, 너무 깊은 JSON, 큰 파일, FIFO를 멈추지 않고 거부하거나 끝까지 읽는다
- 쓴 바이트는 고치기 전과 같다(한쪽만 새 코드여도 서로 읽는다)
- 녹화기 쪽 확장과 작업기가 링크 하위 폴더에서 예외로 죽지 않는다
"""

import json
import logging
import os
import threading
from pathlib import Path

import pytest

from live_recorder.ext.reencode import client as rc
from live_recorder.ext.reencode import extension as reencode_ext
from reencode_worker import protocol as rp
from reencode_worker import worker as rw


def make_queue(tmp_path: Path) -> Path:
    q = tmp_path / "queue"
    rp.ensure_dirs(q)
    return q


def link_control(q: Path, tmp_path: Path) -> Path:
    """control 하위 폴더를 다른 곳으로 가는 링크로 바꾼다. 링크 대상 폴더를 돌려준다."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    (q / "control").rmdir()
    (q / "control").symlink_to(target, target_is_directory=True)
    return target


def old_write_body(data: dict) -> bytes:
    """고치기 전 write_json이 쓰던 본문(판 1)."""
    return json.dumps({"version": 1, **data}, ensure_ascii=False).encode("utf-8")


def test_linked_subdir_is_refused_everywhere(tmp_path):
    q = make_queue(tmp_path)
    target = link_control(q, tmp_path)
    (target / "busy.json").write_text('{"version": 1, "busy": true}')
    with pytest.raises(rp.ProtocolError):
        rp.ensure_dirs(q)
    with pytest.raises(rp.ProtocolError):
        rp.read_json(q / "control" / "busy.json")
    with pytest.raises(rp.ProtocolError):
        rp.write_json(q / "control" / "stop.json", {"nonce": "x"})
    assert sorted(p.name for p in target.iterdir()) == ["busy.json"]  # 링크 대상에 아무것도 생기지 않았다
    # 다른 하위 폴더는 그대로 쓰고 읽는다
    rp.write_json(q / "worker" / "hello.json", {"seq": 1})
    assert rp.read_json(q / "worker" / "hello.json") == {"version": 1, "seq": 1}


def test_subdir_that_is_not_a_directory_is_refused(tmp_path):
    q = make_queue(tmp_path)
    (q / "state").rmdir()
    (q / "state").write_text("x")
    with pytest.raises(rp.ProtocolError):
        rp.ensure_dirs(q)
    with pytest.raises(rp.ProtocolError):
        rp.read_json(q / "state" / "a.json")


def test_missing_queue_or_file_reads_as_none_and_paths_outside_are_refused(tmp_path):
    assert rp.read_json(tmp_path / "nope" / "state" / "a.json") is None
    q = make_queue(tmp_path)
    assert rp.read_json(q / "state" / "a.json") is None
    (q / "cancel").rmdir()
    assert rp.read_json(q / "cancel" / "a.json") is None
    with pytest.raises(FileNotFoundError):
        rp.write_json(q / "cancel" / "a.json", {})
    for bad in (q / "a.json", q / "other" / "a.json"):
        with pytest.raises(rp.ProtocolError):
            rp.read_json(bad)
        with pytest.raises(rp.ProtocolError):
            rp.write_json(bad, {})


def test_hard_linked_file_is_refused(tmp_path):
    q = make_queue(tmp_path)
    rp.write_json(q / "state" / "a.json", {"seq": 1})
    os.link(q / "state" / "a.json", tmp_path / "other.json")
    with pytest.raises(rp.ProtocolError):
        rp.read_json(q / "state" / "a.json")


def test_deep_json_is_a_protocol_error(tmp_path):
    q = make_queue(tmp_path)
    (q / "state" / "a.json").write_text("[" * 200000)
    with pytest.raises(rp.ProtocolError):
        rp.read_json(q / "state" / "a.json")


def test_large_file_is_read_to_the_end(tmp_path):
    q = make_queue(tmp_path)
    data = {"pad": "x" * (400 * 1024), "seq": 7}
    rp.write_json(q / "worker" / "hello.json", data)
    assert (q / "worker" / "hello.json").stat().st_size > 400 * 1024
    assert rp.read_json(q / "worker" / "hello.json") == {"version": 1, **data}
    (q / "worker" / "big.json").write_bytes(b" " * (rp.MAX_BYTES + 1))
    with pytest.raises(rp.ProtocolError):
        rp.read_json(q / "worker" / "big.json")


def test_old_pid_temp_name_cannot_truncate_another_file(tmp_path):
    q = make_queue(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    os.link(victim, q / "control" / f".busy.json.{os.getpid()}.tmp")
    rp.write_json(q / "control" / "busy.json", {"busy": False, "seq": 1})
    assert victim.read_text() == "keep"
    assert rp.read_json(q / "control" / "busy.json")["seq"] == 1
    assert sorted(p.name for p in (q / "control").iterdir()) == [f".busy.json.{os.getpid()}.tmp", "busy.json"]


def test_written_bytes_match_the_old_format(tmp_path):
    q = make_queue(tmp_path)
    data = {"busy": True, "mode": "pause", "user_hold": False, "seq": 3, "at": 1767225600.5, "이름": "한글"}
    rp.write_json(q / "control" / "busy.json", data)
    assert (q / "control" / "busy.json").read_bytes() == old_write_body(data)
    assert oct((q / "control" / "busy.json").stat().st_mode & 0o777) == "0o600"
    # 고치기 전 코드가 쓴 파일(같은 바이트, rename)을 새 코드가 읽는다
    (q / "state" / "b.json").write_bytes(old_write_body({"seq": 9}))
    assert rp.read_json(q / "state" / "b.json") == {"version": 1, "seq": 9}


def test_fifo_does_not_block(tmp_path):
    q = make_queue(tmp_path)
    os.mkfifo(q / "state" / "f.json")
    done = threading.Event()
    errors = []

    def read():
        try:
            rp.read_json(q / "state" / "f.json")
        except rp.ProtocolError as e:
            errors.append(e)
        done.set()

    threading.Thread(target=read, daemon=True).start()
    assert done.wait(2) and errors


@pytest.fixture
def fresh_probe(monkeypatch):
    monkeypatch.setattr(reencode_ext.EXTENSION, "_queue", None)
    monkeypatch.delenv("REENCODE_WORKER_QUEUE", raising=False)
    yield monkeypatch
    reencode_ext.EXTENSION._queue = None


def test_recorder_side_survives_a_linked_subdir(tmp_path, fresh_probe, caplog):
    """확장 사용 판단은 예외 없이 거짓이고 사유가 있다. busy 쓰기는 죽지 않고 로그를 한 번 남긴다."""
    q = make_queue(tmp_path)
    link_control(q, tmp_path)
    rec = tmp_path / "rec"
    (rec / rp.STAGING_NAME).mkdir(parents=True)
    fresh_probe.setenv("REENCODE_WORKER_QUEUE", str(q))
    fresh_probe.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
    cfg = type("Cfg", (), {"record_root": str(rec), "ffprobe": "ffprobe"})()
    assert reencode_ext.EXTENSION.available(cfg) is False
    problem = reencode_ext.EXTENSION._queue[1]
    assert problem.startswith("작업 폴더를 만들 수 없습니다: ") and len(problem) > len("작업 폴더를 만들 수 없습니다: ")
    data = tmp_path / "data"
    data.mkdir()
    log = logging.getLogger("test.reencode.client")
    client = rc.Client(cfg, data, log, queue=q)
    with caplog.at_level(logging.WARNING, logger="test.reencode.client"):
        client._write_busy()
        client._write_busy()
    assert len([r for r in caplog.records if r.name == "test.reencode.client"]) == 1
    with pytest.raises(rc.JobError):
        client.stop()


def test_worker_side_survives_a_linked_subdir(tmp_path, caplog):
    """작업기의 상태·hello 쓰기는 하위 폴더가 링크여도 예외로 끝나지 않는다. 시작 때 링크면 사유를 내고 끝난다."""
    q = make_queue(tmp_path)
    rec = tmp_path / "rec"
    (rec / rp.STAGING_NAME).mkdir(parents=True)
    for sub in ("state", "worker"):
        target = tmp_path / f"elsewhere-{sub}"
        target.mkdir()
        (q / sub).rmdir()
        (q / sub).symlink_to(target, target_is_directory=True)
    log = logging.getLogger("test.reencode.worker")
    w = rw.Worker(q, rec, "ffmpeg", "ffprobe", log, mock=True)
    with caplog.at_level(logging.WARNING, logger="test.reencode.worker"):
        w._write_state({"key": "1-" + "0" * 32, "id": 1, "token": "0" * 32, "state": "queued"})
        w._write_hello()
    assert not list((tmp_path / "elsewhere-state").iterdir()) and not list((tmp_path / "elsewhere-worker").iterdir())
    assert len([r for r in caplog.records if r.name == "test.reencode.worker"]) == 2
    import asyncio
    with pytest.raises(SystemExit) as e:
        asyncio.run(w.run())
    assert "작업 폴더가 올바르지 않습니다" in str(e.value)


def test_busy_write_on_loop_thread_skips_fsync(tmp_path, monkeypatch):
    """busy.json은 이벤트 루프에서 1초마다 쓰고 다음 주기에 다시 쓰므로 fsync하지 않는다(디스크가 바쁠 때 루프가 막히지 않게).
    작업 요청처럼 다른 파일은 지금처럼 fsync한다."""
    q = make_queue(tmp_path)
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    rp.write_json(q / "requests" / "a.json", {"x": 1})
    assert len(calls) == 1
    rp.write_json(q / "control" / "busy.json", {"busy": False, "seq": 1}, sync=False)
    assert len(calls) == 1 and rp.read_json(q / "control" / "busy.json")["seq"] == 1
    rec = tmp_path / "rec"
    (rec / rp.STAGING_NAME).mkdir(parents=True)
    cfg = type("Cfg", (), {"record_root": str(rec), "ffprobe": "ffprobe"})()
    data = tmp_path / "data"
    data.mkdir()
    client = rc.Client(cfg, data, logging.getLogger("test.reencode.client"), queue=q)
    client._write_busy()
    assert len(calls) == 1 and rp.read_json(q / "control" / "busy.json")["seq"] == client.busy_seq
