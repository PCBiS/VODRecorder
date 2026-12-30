"""받는 쪽이 끊긴 내려받기는 곧바로 자리와 파일을 돌려준다. 가비지 수집을 끄고 앱 경로로 본다."""

from __future__ import annotations

import asyncio
import json
import os
import threading

import anyio
import pytest

from live_recorder import files
from live_recorder.streaming import ClosingResponse, once

from asgi_probe import Fds, drive, hold_after_start, no_gc
from test_files_zip import fm  # noqa: F401  (픽스처)

MIB = 1 << 20


def zip_ends(web):
    return [json.loads(line) for line in web.h.log_text().splitlines() if '"files_zip_end"' in line]


def make(web, name, size):
    path = web.ch_dir / name
    path.write_bytes(os.urandom(1024) * (size // 1024))
    return path


def zip_request(web, mode, names, **kwargs):
    body = json.dumps({"root": web.ch, "paths": names}).encode()
    return drive(web, "POST", "/api/files/download-zip", mode=mode, body=body,
                 headers={"content-type": "application/json"}, **kwargs)


def watch_streamers(monkeypatch):
    made = []
    real = files.ZipStreamer.__init__

    def init(self, *args, **kwargs):
        real(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(files.ZipStreamer, "__init__", init)
    return made


def plan_fds(made):
    return [e.fd for s in made for e in s.plan.entries if e.fd is not None] + [s._cur_fd for s in made if s._cur_fd is not None]


@pytest.mark.parametrize("mode", ["mid", "early", "unstarted"])
def test_zip_disconnect_releases_at_once(fm, monkeypatch, mode):  # noqa: F811
    make(fm, "big.bin", 4 * MIB)
    made = watch_streamers(monkeypatch)
    with no_gc(), monkeypatch.context() as held:
        if mode == "unstarted":
            hold_after_start(held)
        for n in (1, 2):
            r = zip_request(fm, "early" if mode == "unstarted" else mode, ["big.bin"],
                            after=lambda: (zip_ends(fm), plan_fds(made)))
            ends, open_fds = r["after"]
            assert len(ends) == n, ends
            assert ends[-1]["disconnected"] is True and ends[-1]["level"] == "WARNING"
            assert open_fds == []
            if mode == "unstarted":
                assert made[-1].sent_bytes == 0  # 본문을 한 조각도 만들지 않았다
    assert zip_request(fm, "done", ["big.bin"])["status"] == 200  # 자리가 돌아왔다


def test_zip_complete_releases_before_last_message(fm):  # noqa: F811
    make(fm, "a.bin", 2 * MIB)
    seen = []

    def on_message(message):
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            seen.append(len(zip_ends(fm)))

    with no_gc():
        r = zip_request(fm, "done", ["a.bin"], on_message=on_message, after=lambda: zip_ends(fm))
    assert r["status"] == 200 and len(r["body"]) == int(r["headers"]["content-length"])
    assert r["headers"]["content-type"] == "application/zip"
    assert seen == [1]  # 마지막 알림 전에 자리를 돌려주고 기록한다
    assert len(r["after"]) == 1
    end = r["after"][0]
    assert end["disconnected"] is False and end["level"] == "INFO" and end["bytes"] == len(r["body"])


def test_zip_cleanup_error_still_releases(fm, monkeypatch):  # noqa: F811
    make(fm, "big.bin", 4 * MIB)
    real = files.ZipStreamer.close
    failing = [True]

    def close(self):
        real(self)
        if failing[0]:
            raise OSError("close failed")

    monkeypatch.setattr(files.ZipStreamer, "close", close)
    with no_gc():
        for _ in range(2):
            with pytest.raises(OSError, match="close failed"):
                zip_request(fm, "mid", ["big.bin"])
        failing[0] = False
        assert len(zip_ends(fm)) == 2
        assert zip_request(fm, "done", ["big.bin"])["status"] == 200


def test_zip_disconnect_while_thread_reads(fm, monkeypatch):  # noqa: F811
    """조각을 만드는 스레드가 도는 중에 끊겨도 그 스레드가 끝난 뒤에 닫는다."""
    make(fm, "big.bin", 4 * MIB)
    inside, order = threading.Event(), []
    real_step, real_close = files.ZipStreamer._step, files.ZipStreamer.close

    def step(self):
        if self._entry_started and not inside.is_set():
            inside.set()
            threading.Event().wait(0.3)
            order.append("step")
        return real_step(self)

    def close(self):
        real_close(self)
        order.append("close")

    monkeypatch.setattr(files.ZipStreamer, "_step", step)
    monkeypatch.setattr(files.ZipStreamer, "close", close)
    with no_gc():
        r = zip_request(fm, "thread", ["big.bin"], gone_when=inside, after=lambda: (list(order), zip_ends(fm)))
    done, ends = r["after"]
    assert done == ["step", "close"]
    assert len(ends) == 1 and ends[0]["disconnected"] is True


# ---- 파일 하나 내려받기 (파일 관리자, 다시보기 완료 파일) ----
def watch_download(web, monkeypatch, which):
    """받기 경로마다 (ASGI 요청 값, 연 fd를 보는 Fds)를 낸다."""
    path = make(web, "one.mp4", 4 * MIB)
    fds = Fds(monkeypatch)
    if which == "files":
        manager = web.app.state.files
        real = manager.open_file

        def open_file(*args, **kwargs):
            out = real(*args, **kwargs)
            fds.watch(out[0])
            return out

        monkeypatch.setattr(manager, "open_file", open_file)
        return {"path": "/api/files/download", "query": f"root={web.ch}&path=one.mp4"}, fds, path
    from live_recorder.downloads import manager as downloads

    monkeypatch.setattr(downloads.ReplayManager, "resolve_file", lambda self, owner, ident: path)
    real_open = os.open

    def open_(target, *args, **kwargs):
        fd = real_open(target, *args, **kwargs)
        if target == path:
            fds.watch(fd)
        return fd

    monkeypatch.setattr(os, "open", open_)
    return {"path": "/api/replay/jobs/x/file"}, fds, path


@pytest.mark.parametrize("which", ["files", "replay"])
@pytest.mark.parametrize("mode", ["mid", "early", "unstarted", "done"])
def test_file_download_closes_fd_once(fm, monkeypatch, which, mode):  # noqa: F811
    request, fds, path = watch_download(fm, monkeypatch, which)
    target = request.pop("path")
    if mode == "unstarted":
        hold_after_start(monkeypatch)
    with no_gc():
        r = drive(fm, "GET", target, mode="early" if mode == "unstarted" else mode,
                  after=lambda: (fds.counts(), list(fds.bad)), **request)
    counts, bad = r["after"]
    assert r["status"] in (200, None), r["body"]
    assert counts == [1] and bad == []
    if mode == "done":
        assert r["body"] == path.read_bytes()
        assert r["headers"]["content-length"] == str(path.stat().st_size)
        assert r["headers"]["content-type"] == "application/octet-stream"
        assert r["headers"]["content-disposition"] == "attachment; filename*=UTF-8''one.mp4"


@pytest.mark.parametrize("which", ["files", "replay"])
def test_file_download_cleanup_error(fm, monkeypatch, which):  # noqa: F811
    """닫기가 실패해도 다시 닫지 않는다."""
    request, fds, _ = watch_download(fm, monkeypatch, which)
    counted = os.close

    def close(fd):
        mine = any(fd == number for number, _ in fds.opened) and not fds.events
        counted(fd)
        if mine:
            raise OSError("close failed")

    monkeypatch.setattr(os, "close", close)
    target = request.pop("path")
    with no_gc():
        with pytest.raises(OSError, match="close failed"):
            drive(fm, "GET", target, mode="mid", **request)
    assert fds.counts() == [1] and fds.bad == []


def test_file_download_disconnect_while_thread_reads(fm, monkeypatch):  # noqa: F811
    request, fds, _ = watch_download(fm, monkeypatch, "files")
    inside = threading.Event()
    real_read = os.read

    def read(fd, size):
        if fds.opened and fd == fds.opened[0][0] and not inside.is_set():
            inside.set()
            threading.Event().wait(0.3)
            data = real_read(fd, size)
            fds.events.append("read")
            return data
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", read)
    target = request.pop("path")
    with no_gc():
        r = drive(fm, "GET", target, mode="thread", gone_when=inside, after=lambda: list(fds.events), **request)
    assert r["after"] == ["read", "close"] and fds.bad == []


# ---- 응답 객체의 닫기 순서와 스레드 ----
def call_close(response):
    asyncio.run(response.aclose())


def test_close_steps_run_even_if_earlier_step_fails():
    ran = []

    class Body:
        def __init__(self, label):
            self.label = label

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            ran.append("body")
            raise OSError("body")

    with pytest.raises(OSError):
        call_close(ClosingResponse(Body("a"), cleanup=lambda: ran.append("cleanup")))
    assert ran == ["body", "cleanup"]

    class SyncBody:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def close(self):
            ran.append("sync")
            raise OSError("sync")

    ran.clear()
    with pytest.raises(OSError):
        call_close(ClosingResponse(SyncBody(), cleanup=lambda: ran.append("cleanup")))
    assert ran == ["sync", "cleanup"]


def test_sync_body_is_not_closed_while_running():
    """다른 스레드가 조각을 만드는 중이면 끝난 뒤에 닫는다."""
    inside, leave, order = threading.Event(), threading.Event(), []

    def body():
        try:
            inside.set()
            leave.wait(5)
            order.append("made")
            yield b"x"
        finally:
            order.append("closed")

    response = ClosingResponse(body())
    reader = threading.Thread(target=lambda: next(response._sync))
    reader.start()
    assert inside.wait(5)
    timer = threading.Timer(0.3, leave.set)
    timer.start()
    call_close(response)
    reader.join(5)
    assert order == ["made", "closed"]


def test_once_waits_for_the_running_call():
    inside, leave, order = threading.Event(), threading.Event(), []

    def work():
        inside.set()
        leave.wait(5)
        order.append("work")

    run = once(work)
    first = threading.Thread(target=run)
    first.start()
    assert inside.wait(5)
    threading.Timer(0.3, leave.set).start()
    run()
    order.append("second")
    first.join(5)
    assert order == ["work", "second"]


def test_cleanup_finishes_when_the_whole_request_is_cancelled():
    """바깥(미들웨어, 서버)이 요청을 통째로 취소해도 정리를 마친다."""
    ran = []

    def body():
        try:
            while True:
                yield b"x"
        finally:
            ran.append("body")

    async def main():
        sending = anyio.Event()

        async def send(message):
            if message["type"] == "http.response.body":
                sending.set()
                await anyio.sleep_forever()

        response = ClosingResponse(body(), cleanup=lambda: ran.append("cleanup"))
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}}
        async with anyio.create_task_group() as group:
            group.start_soon(response, scope, anyio.sleep_forever, send)
            await sending.wait()
            group.cancel_scope.cancel()

    with no_gc():
        asyncio.run(main())
        assert ran == ["body", "cleanup"]
