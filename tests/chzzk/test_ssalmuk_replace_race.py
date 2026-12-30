"""시청 작업기 공유 폴더(/watchq) 파일을 읽는 직후 os.replace로 바뀌어도(nlink 0) 거부하지 않는다."""

from __future__ import annotations

import os
import threading
import time

import pytest

from live_recorder.platforms.chzzk.watch.link import QueueLink
from ssalmuk_worker import protocol as P

BOOT = "a" * 16


def hello_doc(**kw):
    doc = {
        "boot": BOOT,
        "worker": "0.1.15",
        "core": "0.6.1",
        "account": P.ACCOUNT,
        "dev": False,
        "started_at": "2026-12-23T00:00:00+09:00",
        "commands": list(P.COMMANDS),
        "events": list(P.EVENT_TYPES),
    }
    doc.update(kw)
    return doc


def status_doc(seq: int = 1, **kw):
    doc = {
        "boot": BOOT,
        "seq": seq,
        "at": "2026-12-23T00:00:00+09:00",
        "phase": "running",
        "config": {"rev": 1},
        "busy": {},
        "cookie": {},
        "export": {},
    }
    doc.update(kw)
    return doc


def config_doc(rev: int = 1, **kw):
    doc = {"rev": rev, "account": P.ACCOUNT}
    doc.update(kw)
    return doc


def replace_after_open(monkeypatch, dir_fd: int, name: str, times: int, value: dict, limit: int):
    """name을 여는 다음 times번 호출에서 연 직후 os.replace로 바꿔 nlink 0을 만든다."""
    real_open, left = os.open, [times]

    def opener(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if kw.get("dir_fd") == dir_fd and path == name and left[0] > 0:
            left[0] -= 1
            P.write_json(dir_fd, name, value, limit)
        return fd

    monkeypatch.setattr(P.os, "open", opener)
    return left


@pytest.fixture
def q(tmp_path):
    root = tmp_path / "q"
    root.mkdir(mode=0o700)
    fd = P.open_root(root)
    yield root, fd
    os.close(fd)


def test_replaced_after_open_reads_new_file(q, monkeypatch):
    _, fd = q
    P.write_json(fd, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
    left = replace_after_open(monkeypatch, fd, P.STATUS, 1, status_doc(seq=2), P.STATUS_MAX)
    assert P.read_json(fd, P.STATUS, P.STATUS_MAX)["seq"] == 2
    assert left == [0]


def test_replaced_every_time_reads_complete_copy(q, monkeypatch):
    _, fd = q
    P.write_json(fd, P.STATUS, status_doc(seq=0), P.STATUS_MAX)
    real_open, n = os.open, [0]

    def opener(path, flags, *a, **kw):
        opened = real_open(path, flags, *a, **kw)
        if kw.get("dir_fd") == fd and path == P.STATUS:
            n[0] += 1
            P.write_json(fd, P.STATUS, status_doc(seq=n[0]), P.STATUS_MAX)
        return opened

    monkeypatch.setattr(P.os, "open", opener)
    data = P.read_json(fd, P.STATUS, P.STATUS_MAX)
    assert n[0] == P.REOPEN and data["seq"] == P.REOPEN - 1


def test_fstat_called_once_per_open(q, monkeypatch):
    _, fd = q
    P.write_json(fd, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
    calls = [0]
    real_fstat = os.fstat

    def counting_fstat(target_fd):
        calls[0] += 1
        return real_fstat(target_fd)

    monkeypatch.setattr(P.os, "fstat", counting_fstat)
    assert P.read_json(fd, P.STATUS, P.STATUS_MAX)["seq"] == 1
    assert calls[0] == 1

    calls[0] = 0
    replace_after_open(monkeypatch, fd, P.STATUS, 1, status_doc(seq=2), P.STATUS_MAX)
    assert P.read_json(fd, P.STATUS, P.STATUS_MAX)["seq"] == 2
    assert calls[0] == 2


def test_link_readers_survive_replace(q, monkeypatch):
    root, _ = q
    link = QueueLink(str(root))
    assert link.open()
    try:
        P.write_json(link.root, P.HELLO, hello_doc(worker="1.0.0"), P.HELLO_MAX)
        replace_after_open(monkeypatch, link.root, P.HELLO, 1, hello_doc(worker="2.0.0"), P.HELLO_MAX)
        assert link.read_hello()["worker"] == "2.0.0"

        P.write_json(link.root, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
        replace_after_open(monkeypatch, link.root, P.STATUS, 1, status_doc(seq=2), P.STATUS_MAX)
        assert link.read_status()["seq"] == 2

        P.write_json(link.root, P.CONFIG, config_doc(rev=1), P.CONFIG_MAX)
        replace_after_open(monkeypatch, link.root, P.CONFIG, 1, config_doc(rev=2), P.CONFIG_MAX)
        assert link.read_queue_config()["rev"] == 2
    finally:
        link.close()


def test_replaced_then_deleted_returns_none(q, monkeypatch):
    _, fd = q
    P.write_json(fd, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
    real_open, done = os.open, [False]

    def opener(path, flags, *a, **kw):
        opened = real_open(path, flags, *a, **kw)
        if kw.get("dir_fd") == fd and path == P.STATUS and not done[0]:
            done[0] = True
            os.unlink(P.STATUS, dir_fd=fd)
        return opened

    monkeypatch.setattr(P.os, "open", opener)
    assert P.read_json(fd, P.STATUS, P.STATUS_MAX) is None


def test_replaced_with_oversized_or_hardlink_still_refused(q, tmp_path, monkeypatch):
    root, fd = q
    outside = tmp_path / "outside.json"
    outside.write_text('{"version":2}')

    # 처음은 정상이나 연 직후 하드 링크로 바뀌면 재시도에서 거부한다
    P.write_json(fd, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
    real_open, swapped, opens = os.open, [False], [0]

    def swap_hardlink(path, flags, *a, **kw):
        opened = real_open(path, flags, *a, **kw)
        if kw.get("dir_fd") == fd and path == P.STATUS:
            opens[0] += 1
            if not swapped[0]:
                swapped[0] = True
                os.unlink(P.STATUS, dir_fd=fd)
                os.link(outside, root / P.STATUS)
        return opened

    monkeypatch.setattr(P.os, "open", swap_hardlink)
    with pytest.raises(P.ProtocolError, match="not_regular"):
        P.read_json(fd, P.STATUS, P.STATUS_MAX)
    assert opens[0] == 2

    # 마지막 시도까지 계속 바뀌어도 크기 상한은 그대로 검사한다
    os.unlink(root / P.STATUS)
    big = b'{"version":2,"pad":"' + b"x" * 200 + b'"}'
    P.write_bytes(fd, "big.json", big, 4096)
    swapped[0] = False

    def replace_big(path, flags, *a, **kw):
        opened = real_open(path, flags, *a, **kw)
        if kw.get("dir_fd") == fd and path == "big.json":
            P.write_bytes(fd, "big.json", big, 4096)
        return opened

    monkeypatch.setattr(P.os, "open", replace_big)
    with pytest.raises(P.ProtocolError, match="too_large"):
        P.read_bytes(fd, "big.json", 64)


def test_hardlink_symlink_dir_fifo_still_refused(q, tmp_path):
    root, fd = q
    outside = tmp_path / "real.json"
    outside.write_text('{"version":2}')
    os.link(outside, root / "hard.json")
    os.symlink(outside, root / "sym.json")
    os.mkfifo(root / "fifo.json")
    (root / "dir.json").mkdir()
    for name in ("hard.json", "sym.json", "fifo.json", "dir.json"):
        assert P.regular_file(fd, name) is None
        with pytest.raises(P.ProtocolError, match="not_regular"):
            P.read_json(fd, name, P.STATUS_MAX)


def test_concurrent_writer_never_not_regular(q):
    root, fd = q
    P.write_json(fd, P.STATUS, status_doc(seq=1), P.STATUS_MAX)
    stop, seq = threading.Event(), [1]
    link = QueueLink(str(root))
    assert link.open()

    def writer():
        while not stop.is_set():
            seq[0] += 1
            P.write_json(fd, P.STATUS, status_doc(seq=seq[0]), P.STATUS_MAX)

    t = threading.Thread(target=writer)
    t.start()
    errors, reads, start = [], 0, time.monotonic()
    try:
        # 쓰기는 fsync를 하므로 저장소가 바쁘면 느리다. 2초 이상, 읽고 쓴 횟수가 찰 때까지(최대 30초) 겹쳐 본다
        while (took := time.monotonic() - start) < 2.0 or (took < 30.0 and (reads <= 100 or seq[0] <= 100)):
            reads += 1
            try:
                st = link.read_status()
                if st is None:
                    errors.append("none")
            except P.ProtocolError as e:
                errors.append(str(e))
    finally:
        stop.set()
        t.join()
        link.close()
    assert reads > 100 and seq[0] > 100
    assert not errors, f"{len(errors)}/{reads} reads failed: {errors[:5]}"
