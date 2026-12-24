"""Queue files are replaced with os.replace while the other side reads them (vodrecorder#24)."""
import os
import threading
import time

import pytest

from chat_worker import protocol as p
from live_recorder.ext.chzzk_chat import control


def replace_after_open(monkeypatch, queue, name, times, value):
    """Make the next `times` opens of `name` see the file replaced right after open (nlink 0)."""
    real_open, left = os.open, [times]

    def opener(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if os.path.basename(str(path)) == name and left[0] > 0:
            left[0] -= 1
            p.atomic(queue / name, value)
        return fd

    monkeypatch.setattr(p.os, "open", opener)
    return left


def status(**kw):
    return dict(version=1, state="running", channels={}, at=int(time.time()), **kw)


def test_replaced_after_open_reads_new_file(tmp_path, monkeypatch):
    p.atomic(tmp_path / "status.json", status(seq=1))
    left = replace_after_open(monkeypatch, tmp_path, "status.json", 1, status(seq=2))
    assert p.read_json(tmp_path, "status.json", p.MAX_CONFIG)["seq"] == 2
    assert left == [0]


def test_safe_status_stays_online_while_replaced(tmp_path, monkeypatch):
    p.atomic(tmp_path / "status.json", status(seq=1))
    replace_after_open(monkeypatch, tmp_path, "status.json", 1, status(seq=2))
    s = control.safe_status(tmp_path)
    assert (s["problem"], s["online"]) == (None, True)


def test_replaced_every_time_reads_complete_copy(tmp_path, monkeypatch):
    p.atomic(tmp_path / "status.json", status(seq=0))
    real_open, n = os.open, [0]

    def opener(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if os.path.basename(str(path)) == "status.json":
            n[0] += 1
            p.atomic(tmp_path / "status.json", status(seq=n[0]))
        return fd

    monkeypatch.setattr(p.os, "open", opener)
    data = p.read_json(tmp_path, "status.json", p.MAX_CONFIG)
    assert n[0] == p.REOPEN and data["seq"] == p.REOPEN - 1  # the last file opened, whole


def test_directory_still_refused(tmp_path):
    (tmp_path / "status.json").mkdir()
    with pytest.raises((OSError, ValueError)):
        p.read_json(tmp_path, "status.json", p.MAX_CONFIG)


def test_hardlink_still_refused(tmp_path):
    p.atomic(tmp_path / "real.json", status())
    os.link(tmp_path / "real.json", tmp_path / "status.json")
    with pytest.raises(ValueError):
        p.read_json(tmp_path, "status.json", p.MAX_CONFIG)
    assert control.safe_status(tmp_path)["problem"] == "invalid"


def test_concurrent_writer_never_invalid(tmp_path):
    """A writer replacing the file as fast as it can must not make the reader see a bad file."""
    p.atomic(tmp_path / "status.json", status(seq=0))
    stop, seq = threading.Event(), [0]

    def writer():
        while not stop.is_set():
            seq[0] += 1
            p.atomic(tmp_path / "status.json", status(seq=seq[0]))

    t = threading.Thread(target=writer)
    t.start()
    bad, reads, end = 0, 0, time.monotonic() + 2
    try:
        while time.monotonic() < end:
            reads += 1
            if control.safe_status(tmp_path)["problem"] is not None:
                bad += 1
    finally:
        stop.set()
        t.join()
    assert reads > 100 and seq[0] > 100
    assert bad == 0, f"{bad}/{reads} reads saw a problem"


def test_config_survives_replace(tmp_path, monkeypatch):
    cfg = dict(version=1, channelId="a" * 32, name="x", enabled=True)
    p.atomic(tmp_path / "config.json", cfg)
    replace_after_open(monkeypatch, tmp_path, "config.json", 1, cfg)
    assert p.read_config(tmp_path) == p.Channel("a" * 32, "x")
