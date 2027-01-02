"""파일 관리자 일괄 ZIP 다운로드."""

from __future__ import annotations

import io
import json
import os
import re
import socket
import struct
import threading
import time
import zipfile
import zlib
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from live_recorder import files, web
from live_recorder.core import logs, secretstore
from live_recorder.core.config import Settings

from conftest import CHANNEL, REPLAY_EXTENSIONS
from test_web import PASSWORD, USER, Web


@pytest.fixture
def fm(tmp_path, server, tools):
    with Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS) as w:
        w.login()
        w.h.store.add_channel(CHANNEL, "채널", "ch1")
        w.ch_dir = w.h.root / "ch1"
        w.ch_dir.mkdir(exist_ok=True)
        assert w.call("PATCH", "/api/settings", json={"fm_enabled": True}).status_code == 200
        time.sleep(1.1)
        w.ch = next(r["key"] for r in w.client.get("/api/files/roots").json()["roots"] if r["source"] == "channel")
        yield w


class SparseZipBuffer:
    """4 GiB 초과 희소 ZIP 스트림을 메모리와 디스크 없이 열어 확인하는 읽기 전용 버퍼."""

    def __init__(self, chunks):
        self._segments: list[tuple[int, bytes]] = []
        self._size = 0
        self._pos = 0
        zero_1m = b"\x00" * (1 << 20)
        for chunk in chunks:
            n = len(chunk)
            if n and not (chunk == (zero_1m if n == len(zero_1m) else b"\x00" * n)):
                self._segments.append((self._size, chunk))
            self._size += n

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        elif whence == io.SEEK_END:
            self._pos = self._size + offset
        else:
            raise ValueError(f"unsupported whence: {whence}")
        self._pos = max(0, min(self._pos, self._size))
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        if size is None or size < 0:
            end = self._size
        else:
            end = min(self._size, self._pos + size)
        want = end - self._pos
        if want <= 0:
            return b""
        out = bytearray(want)
        start = self._pos
        for seg_start, seg_data in self._segments:
            seg_end = seg_start + len(seg_data)
            if seg_end <= start:
                continue
            if seg_start >= end:
                break
            lo = max(start, seg_start)
            hi = min(end, seg_end)
            out[lo - start:hi - start] = seg_data[lo - seg_start:hi - seg_start]
        self._pos = end
        return bytes(out)


def _open_zip(raw: bytes) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(raw), "r")


def test_zip_download_korean_subdirs_mtime_and_content_length(fm):
    """한글 파일·폴더 이름, 하위 폴더 상대 경로, STORE 압축, UTF-8 플래그, mtime, Content-Length 일치를 확인한다."""
    sub = fm.ch_dir / "2026년" / "11월 방송"
    (sub / "하위 폴더").mkdir(parents=True)
    f1 = sub / "영상 하나.mp4"
    f2 = sub / "하위 폴더" / "클립 둘.ts"
    f1.write_bytes(b"hello-" * 500)
    f2.write_bytes(bytes(range(256)) * 200)
    fixed_mtime = 1763000000.0  # 2025-11-13
    os.utime(f1, (fixed_mtime, fixed_mtime))

    # 1) 폼 제출(application/x-www-form-urlencoded + csrf_token, X-CSRF-Token 헤더 없음)
    r = fm.client.post(
        "/api/files/download-zip",
        data={
            "root": fm.ch,
            "paths": ["2026년/11월 방송/영상 하나.mp4", "2026년/11월 방송/하위 폴더"],
            "csrf_token": fm.csrf,
        },
    )
    assert r.status_code == 200, r.text
    assert int(r.headers["content-length"]) == len(r.content)
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment; filename*=UTF-8''")
    fname = unquote(disp.split("UTF-8''", 1)[1])
    assert re.fullmatch(r"11월 방송_\d{8}-\d{6}\.zip", fname), fname

    with _open_zip(r.content) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["영상 하나.mp4", "하위 폴더/클립 둘.ts"]
        info1 = zf.getinfo("영상 하나.mp4")
        assert info1.compress_type == zipfile.ZIP_STORED
        assert info1.flag_bits & 0x800  # UTF-8
        assert info1.flag_bits & 0x8    # data descriptor
        lt = time.localtime(fixed_mtime)
        assert info1.date_time == (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec - (lt.tm_sec % 2))
        assert zf.read("영상 하나.mp4") == f1.read_bytes()
        assert zf.read("하위 폴더/클립 둘.ts") == f2.read_bytes()

    # 2) JSON 제출 + X-CSRF-Token 헤더도 동일하게 동작한다
    r2 = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["2026년/11월 방송/하위 폴더"]})
    assert r2.status_code == 200
    assert int(r2.headers["content-length"]) == len(r2.content)
    with _open_zip(r2.content) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["하위 폴더/클립 둘.ts"]

    # 3) 로그 이벤트(files_zip_start, files_zip_end)가 기록된다
    log_lines = [json.loads(line) for line in fm.h.log_text().splitlines() if "files_zip_" in line]
    events = {e["event"]: e for e in log_lines}
    assert {"files_zip_start", "files_zip_end"} <= set(events)
    assert events["files_zip_end"]["file_count"] == 1
    assert events["files_zip_end"]["missing_count"] == 0
    assert events["files_zip_end"]["disconnected"] is False
    assert events["files_zip_end"]["bytes"] == len(r2.content)


def test_zip_csrf_and_api_key_permissions(fm):
    """폼 제출에서도 CSRF 토큰이 없거나 틀리면 403이며, 보기 권한 API 키로는 허용된다."""
    (fm.ch_dir / "a.mp4").write_bytes(b"aaa")
    (fm.ch_dir / "b.mp4").write_bytes(b"bbb")

    assert fm.client.post("/api/files/download-zip", data={"root": fm.ch, "paths": "a.mp4"}).status_code == 403
    assert fm.client.post(
        "/api/files/download-zip", data={"root": fm.ch, "paths": "a.mp4", "csrf_token": "wrong"}
    ).status_code == 403
    assert fm.client.post(
        "/api/files/download-zip",
        headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        data={"root": fm.ch, "paths": "a.mp4", "csrf_token": fm.csrf},
    ).status_code == 403
    assert fm.client.post(
        "/api/files/download-zip",
        headers={"Origin": "null"},
        data={"root": fm.ch, "paths": "a.mp4", "csrf_token": fm.csrf},
    ).status_code == 403
    assert fm.client.post(
        "/api/files/download-zip",
        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
        data={"root": fm.ch, "paths": ["a.mp4", "b.mp4"], "csrf_token": fm.csrf},
    ).status_code == 200

    key = fm.call("POST", "/api/keys", json={"name": "zip-view", "scope": "view", "expiry": "none"}).json()["value"]
    r = fm.client.post(
        "/api/files/download-zip",
        headers={"Authorization": f"Bearer {key}"},
        json={"root": fm.ch, "paths": ["a.mp4", "b.mp4"]},
    )
    assert r.status_code == 200, r.text
    with _open_zip(r.content) as zf:
        assert zf.testzip() is None and zf.namelist() == ["a.mp4", "b.mp4"]


def test_zip_locked_and_unreadable_files_produce_missing_notice_or_4xx(fm, server):
    """잠긴 파일은 빼고 _빠진_파일.txt를 맨 끝에 넣으며, 담을 파일이 하나도 없으면 4xx를 반환한다."""
    folder = fm.h.root / "ch1" / "live"
    folder.mkdir(parents=True)
    (folder / "done.mp4").write_bytes(b"done-video")
    fm.h.store.update_channel(CHANNEL, output_dir="ch1/live")
    fm.h.store.set_settings({"rewind_seconds": 0, "fm_show_hidden": True})
    time.sleep(1.1)

    server.go_live(title="잠금 시험")
    fm.wait(fm.h.recording, what="녹화")
    ch_root = next(r["key"] for r in fm.client.get("/api/files/roots").json()["roots"] if r["source"] == "channel")
    part_files = list(folder.glob("*.part"))
    assert part_files
    part_name = part_files[0].name

    # 잠긴 파일 + 정상 파일 섞여 있을 때: 정상 파일만 담기고 맨 끝에 _빠진_파일.txt가 붙는다
    r = fm.call("POST", "/api/files/download-zip", json={"root": ch_root, "paths": [part_name, "done.mp4"]})
    assert r.status_code == 200, r.text
    assert int(r.headers["content-length"]) == len(r.content)
    with _open_zip(r.content) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["done.mp4", "_빠진_파일.txt"]
        assert zf.read("done.mp4") == b"done-video"
        notice = zf.read("_빠진_파일.txt").decode("utf-8")
        assert part_name in notice and "잠긴" in notice

    # 잠긴 파일만 고르면 ZIP을 만들지 않고 4xx 오류
    r_only_locked = fm.call("POST", "/api/files/download-zip", json={"root": ch_root, "paths": [part_name]})
    assert 400 <= r_only_locked.status_code < 500
    assert r_only_locked.status_code == 423

    # 빈 폴더만 고르면 4xx 오류
    (folder / "empty").mkdir()
    r_empty = fm.call("POST", "/api/files/download-zip", json={"root": ch_root, "paths": ["empty"]})
    assert r_empty.status_code == 400


def test_zip_hidden_symlinks_and_path_escape_rules(fm, tmp_path):
    """숨김 파일 규칙, 루트 밖·심볼릭 링크 거부를 지킨다."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    (fm.ch_dir / "ok.mp4").write_bytes(b"ok")
    (fm.ch_dir / ".hidden.mp4").write_bytes(b"hidden")
    (fm.ch_dir / "rec.mp4.part").write_bytes(b"part")
    sub = fm.ch_dir / "sub"
    sub.mkdir()
    (sub / "in.mp4").write_bytes(b"in")
    (sub / ".subhidden").write_bytes(b"sh")
    (sub / "link-out").symlink_to(outside / "secret.txt")
    (fm.ch_dir / "dir-link-out").symlink_to(outside)
    (fm.ch_dir / "file-link-out").symlink_to(outside / "secret.txt")

    # 경로 탈출 및 루트 밖 심볼릭 링크 직접 지정은 거부
    for bad in ("../", "/etc/passwd", "dir-link-out", "file-link-out", "sub\\..\\ok.mp4", "a\x00b", ""):
        r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": [bad]})
        assert r.status_code in (400, 403, 404), (bad, r.status_code)
        assert b"top-secret" not in r.content

    # fm_show_hidden=False일 때 숨김 경로 직접 지정 거부
    assert fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": [".hidden.mp4"]}).status_code == 404

    # 폴더 안의 숨김 파일과 심볼릭 링크는 담기지 않는다
    r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["sub"]})
    assert r.status_code == 200
    with _open_zip(r.content) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["sub/in.mp4"]
        assert b"top-secret" not in r.content

    # fm_show_hidden=True면 숨김 파일은 담긴다(그래도 심볼릭 링크는 안 따라간다)
    assert fm.call("PATCH", "/api/settings", json={"fm_show_hidden": True}).status_code == 200
    time.sleep(1.1)
    r2 = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["sub"]})
    assert r2.status_code == 200
    with _open_zip(r2.content) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["sub/.subhidden", "sub/in.mp4"]


def test_zip_size_limit_setting_and_enforcement(fm):
    """fm_zip_max_gib 범위 검증(1~10000)과 상한 초과 거부를 확인한다(희소 파일 사용)."""
    assert Settings().fm_zip_max_gib == 100
    assert fm.call("PATCH", "/api/settings", json={"fm_zip_max_gib": 0}).status_code == 400
    assert fm.call("PATCH", "/api/settings", json={"fm_zip_max_gib": 10001}).status_code == 400
    assert fm.call("PATCH", "/api/settings", json={"fm_zip_max_gib": 1}).status_code == 200
    time.sleep(1.1)

    big = fm.ch_dir / "too-big.mp4"
    with open(big, "wb") as fh:
        fh.truncate(1024 ** 3 + 1)

    r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["too-big.mp4"]})
    assert 400 <= r.status_code < 500
    assert r.status_code == 413
    assert "최대 한도" in r.json()["error"]


def test_zip64_over_4gib_sparse_file_and_65535_entries_header():
    """4 GiB가 넘는 희소 파일(truncate)을 ZIP64 스트림으로 만들고 zipfile로 열 수 있는지, 65535+ 항목 크기를 확인한다."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        base_dir = Path(td)
        data_dir = base_dir / "_data"
        root_dir = base_dir / "files"
        data_dir.mkdir()
        root_dir.mkdir()
        huge_name = "대용량_4GiB_이상.mp4"
        huge = root_dir / huge_name
        huge_size = 4 * 1024 ** 3 + 12345  # 4 GiB 초과
        with open(huge, "wb") as fh:
            fh.truncate(huge_size)

        fm_mgr = files.FileManager(data_dir, lambda: [(str(root_dir), "root", "setting")], lambda: [])
        plan = fm_mgr.prepare_zip(fm_mgr.roots()[0].key, [huge_name], show_hidden=False, max_bytes=10 * 1024 ** 3)
        assert plan.total_bytes == files.zip_total_bytes([(len(huge_name.encode("utf-8")), huge_size)])
        assert plan.total_bytes > 4 * 1024 ** 3

        streamer = files.ZipStreamer(plan)

        def chunks():  # 조각을 모아 두지 않고 하나씩 넘긴다(모으면 4 GiB를 메모리에 쥔다)
            try:
                while (chunk := streamer.next_chunk()) is not None:
                    yield chunk
            finally:
                streamer.close()

        buf = SparseZipBuffer(chunks())
        assert streamer.sent_bytes == plan.total_bytes
        with zipfile.ZipFile(buf, "r") as zf:
            assert zf.namelist() == [huge_name]
            info = zf.getinfo(huge_name)
            assert info.file_size == huge_size
            assert info.compress_size == huge_size
            assert info.compress_type == zipfile.ZIP_STORED
            assert info.flag_bits & 0x800
            # 희소 파일(0으로 채워짐)의 앞·뒤 및 CRC32 검증
            with zf.open(huge_name, "r") as member:
                crc = 0
                read_total = 0
                while block := member.read(1 << 20):
                    crc = zlib.crc32(block, crc)
                    read_total += len(block)
                assert read_total == huge_size
                assert (crc & 0xFFFFFFFF) == info.CRC

    # 65535 초과 항목일 때 ZIP64 EOCD/크기 계산 검증
    many = 65540
    assert files.zip_total_bytes([(5, 10)] * many) == files.ZIP_FOOTER_BYTES + many * (files.ZIP_ENTRY_OVERHEAD + 10 + 10)
    plan_many = files.ZipPlan(
        folder_name="many",
        entries=[
            files.ZipEntry(arcname=f"f{i}", name_bytes=f"f{i}".encode(), size=0, dostime=0, dosdate=0x21, inline_data=b"")
            for i in range(many)
        ],
        total_bytes=0,
        file_count=many,
        missing_count=0,
        file_manager=fm_mgr,
    )
    plan_many.total_bytes = files.zip_total_bytes((len(e.name_bytes), e.size) for e in plan_many.entries)
    sm = files.ZipStreamer(plan_many)
    out = bytearray()
    while (c := sm.next_chunk()) is not None:
        out.extend(c)
    assert len(out) == plan_many.total_bytes
    with zipfile.ZipFile(io.BytesIO(out), "r") as zf:
        assert len(zf.namelist()) == many
        assert zf.testzip() is None


def test_zip_size_change_during_transfer_keeps_content_length(fm):
    """전송 중 파일 크기가 줄거나 늘어도 Content-Length와 실제 전송 바이트가 일치하고 유효한 ZIP을 낸다."""
    f_shrink = fm.ch_dir / "shrink.bin"
    f_grow = fm.ch_dir / "grow.bin"
    f_shrink.write_bytes(b"A" * 2048)
    f_grow.write_bytes(b"B" * 2048)

    mgr = fm.app.state.files
    plan = mgr.prepare_zip(fm.ch, ["shrink.bin", "grow.bin"], show_hidden=False, max_bytes=1024 ** 3)
    # 스트리밍 시작 전/도중에 한 파일은 줄고 한 파일은 늘어남
    f_shrink.write_bytes(b"A" * 500)
    f_grow.write_bytes(b"B" * 4096)

    streamer = files.ZipStreamer(plan)
    data = bytearray()
    try:
        while (c := streamer.next_chunk()) is not None:
            data.extend(c)
    finally:
        streamer.close()

    assert len(data) == plan.total_bytes == streamer.sent_bytes
    with _open_zip(bytes(data)) as zf:
        assert zf.testzip() is None
        assert zf.read("shrink.bin") == (b"A" * 500) + (b"\x00" * 1548)
        assert zf.read("grow.bin") == b"B" * 2048


def test_zip_reopens_beyond_keep_fd_limit(fm):
    """FD 유지 상한(ZIP_MAX_KEEP_FDS)보다 많은 파일도 열어 둔 fd를 고갈하지 않고 모두 ZIP으로 묶는다."""
    count = files.ZIP_MAX_KEEP_FDS + 10
    sub = fm.ch_dir / "many"
    sub.mkdir()
    for i in range(count):
        (sub / f"f{i:03d}.txt").write_bytes(f"item-{i}".encode())

    r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["many"]})
    assert r.status_code == 200
    assert int(r.headers["content-length"]) == len(r.content)
    with _open_zip(r.content) as zf:
        assert zf.testzip() is None
        assert len(zf.namelist()) == count


def test_zip_concurrency_limit_and_disconnect_cleanup(tmp_path, server, tools, monkeypatch):
    """동시 실행은 서버 전체 2개까지(3번째는 429), 연결 끊김 뒤 fd와 자리를 돌려준다."""
    import uvicorn
    from conftest import Harness

    h = Harness(tmp_path, server, tools)
    secretstore.create_account(h.cfg.account_path, USER, PASSWORD)
    logs.setup(h.cfg.log_dir, console=False)
    h.store.set_settings({"fm_enabled": True})
    h.store.add_channel(CHANNEL, "채널", "ch1")
    ch_dir = h.root / "ch1"
    ch_dir.mkdir(exist_ok=True)
    # 여러 청크로 나뉘도록 3 MiB 파일과 연결 끊김 시험용 64 MiB 희소 파일 생성
    (ch_dir / "big1.mp4").write_bytes(b"1" * (3 << 20))
    (ch_dir / "big2.mp4").write_bytes(b"2" * (3 << 20))
    with open(ch_dir / "abort.mp4", "wb") as fh:
        fh.truncate(64 << 20)

    app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
    # 잡은 소켓을 닫지 않고 넘긴다. 닫은 뒤 같은 포트로 다시 bind하면 그사이 병렬 시험이 가져갈 수 있다
    t = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.05)

    base = f"http://127.0.0.1:{port}"
    first_chunk = threading.Event()
    release_stream = threading.Event()
    orig_next = files.ZipStreamer.next_chunk
    seen_streams = 0
    seen_lock = threading.Lock()

    def slow_next(self):
        nonlocal seen_streams
        chunk = orig_next(self)
        if chunk is not None and len(chunk) >= (1 << 20):
            with seen_lock:
                seen_streams += 1
            first_chunk.set()
            release_stream.wait(10)
        return chunk

    monkeypatch.setattr(files.ZipStreamer, "next_chunk", slow_next)

    try:
        with httpx.Client(base_url=base, timeout=15.0) as client:
            assert client.post("/api/login", json={"username": USER, "password": PASSWORD}).status_code == 200
            csrf = client.get("/api/session").json()["csrf"]
            root_key = client.get("/api/files/roots").json()["roots"][0]["key"]
            headers = {"X-CSRF-Token": csrf}

            fd_before = len(os.listdir("/proc/self/fd"))

            # 동시 2개 스트림을 열어 둔 상태에서 3번째 요청은 429
            results: dict[str, int] = {}

            def hold(name: str):
                with httpx.Client(base_url=base, cookies=client.cookies, timeout=15.0) as c2:
                    with c2.stream("POST", "/api/files/download-zip", headers=headers,
                                   json={"root": root_key, "paths": ["big1.mp4", "big2.mp4"]}) as resp:
                        results[name] = resp.status_code
                        for _ in resp.iter_bytes():
                            pass

            t1 = threading.Thread(target=hold, args=("r1",), daemon=True)
            t2 = threading.Thread(target=hold, args=("r2",), daemon=True)
            t1.start()
            t2.start()
            deadline = time.monotonic() + 5
            while seen_streams < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert seen_streams >= 2

            r3 = client.post("/api/files/download-zip", headers=headers, json={"root": root_key, "paths": ["big1.mp4"]})
            assert r3.status_code == 429
            assert "2개" in r3.json()["error"]

            release_stream.set()
            t1.join(10)
            t2.join(10)
            assert results == {"r1": 200, "r2": 200}

            # 이제 자리를 돌려줬으니 다시 된다; 중간에 연결을 끊어도 fd와 자리가 정리된다
            release_stream.clear()
            first_chunk.clear()

            def open_and_abort():
                with httpx.Client(base_url=base, cookies=client.cookies, timeout=15.0) as c3:
                    with c3.stream("POST", "/api/files/download-zip", headers=headers,
                                   json={"root": root_key, "paths": ["abort.mp4"]}) as resp:
                        assert resp.status_code == 200
                        for _ in resp.iter_bytes():
                            # 첫 조각만 받고, 서버가 큰 조각을 만드는 중에 끊는다. 머리글만 받고 곧바로 끊으면 큰 조각까지 가지 않는다
                            assert first_chunk.wait(5)
                            break

            t_abort = threading.Thread(target=open_and_abort, daemon=True)
            t_abort.start()
            assert first_chunk.wait(5)
            t_abort.join(10)
            release_stream.set()
            deadline = time.monotonic() + 5
            while '"disconnected": true' not in h.log_text() and time.monotonic() < deadline:
                time.sleep(0.05)

            # 끊긴 뒤에도 자리 2개 모두 돌아왔는지 확인
            r_after = client.post("/api/files/download-zip", headers=headers, json={"root": root_key, "paths": ["big1.mp4"]})
            assert r_after.status_code == 200
            fd_after = len(os.listdir("/proc/self/fd"))
            assert fd_after <= fd_before + 2  # fd 누수 없음
            assert '"disconnected": true' in h.log_text()
    finally:
        release_stream.set()
        srv.should_exit = True
        t.join(10)
        logs.setup(None, console=False)
        h.store.close()


def test_files_menu_ui_shows_batch_zip_and_submits_form():
    """화면(files.js)이 여러 파일·폴더 선택 시 ZIP 메뉴 문구와 숨은 폼 제출을 사용한다."""
    from webui_files import all_js, index_html

    js = all_js()
    html = index_html()
    assert "ZIP으로 한 번에 받기" in js
    assert "압축하지 않음" in js
    assert "폴더 포함" in js
    assert "/api/files/download-zip" in js
    assert 'name="fm_zip_max_gib"' in html


def test_files_zip_browser_e2e(tmp_path, server, tools, monkeypatch):
    """실제 브라우저(Playwright)에서 파일 탭 일괄 ZIP 다운로드 메뉴·숨은 폼 다운로드와 설정 칸이 동작한다."""
    import socket
    import uvicorn
    from conftest import Harness
    from live_recorder.core import logs
    from test_settings_tabs import WORK, _playwright, open_page, until

    libs = [WORK / "syslibs/usr/lib/x86_64-linux-gnu", WORK / "syslibs/lib/x86_64-linux-gnu"]
    libs = [p for p in libs if p.exists()]
    if libs:
        monkeypatch.setenv("LD_LIBRARY_PATH", ":".join(str(p) for p in libs))
    if (WORK / "fonts.conf").exists():
        monkeypatch.setenv("FONTCONFIG_FILE", str(WORK / "fonts.conf"))
    sync_playwright = _playwright()

    h = Harness(tmp_path, server, tools)
    secretstore.create_account(h.cfg.account_path, USER, PASSWORD)
    logs.setup(h.cfg.log_dir, console=False)
    h.store.set_settings({"fm_enabled": True})
    h.store.add_channel(CHANNEL, "채널", "ch1")
    ch_dir = h.root / "ch1"
    (ch_dir / "폴더").mkdir(parents=True, exist_ok=True)
    (ch_dir / "하나.mp4").write_bytes(b"one-data")
    (ch_dir / "폴더" / "둘.mp4").write_bytes(b"two-data")

    app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
    # 잡은 소켓을 닫지 않고 넘긴다. 닫은 뒤 같은 포트로 다시 bind하면 그사이 병렬 시험이 가져갈 수 있다
    t = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while not srv.started:
        if not t.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("시험 서버 시작 실패")
        time.sleep(0.05)

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:
                pytest.skip(f"브라우저를 띄우지 못했다: {type(e).__name__}")
            try:
                page = open_page({"url": f"http://127.0.0.1:{port}", "browser": browser})
                page.click(".tab[data-view=files]")
                page.wait_for_selector("#fm-body tr[data-entry='하나.mp4']")
                # 한 파일만 고르면 기존 단일 다운로드 메뉴
                page.locator("#fm-body tr[data-entry='하나.mp4'] .fm-more").click()
                single_dl = page.inner_text("#fm-menu [data-action=download]")
                assert "다운로드" in single_dl and "ZIP으로 한 번에 받기" not in single_dl
                page.keyboard.press("Escape")
                # 전체 선택(파일 + 폴더) 후 메뉴 확인 및 실제 ZIP 다운로드
                page.check("#fm-all")
                page.locator("#fm-body tr[data-entry='하나.mp4'] .fm-more").click()
                dl_text = page.inner_text("#fm-menu [data-action=download]")
                assert "ZIP으로 한 번에 받기" in dl_text
                assert "압축하지 않음" in dl_text and "폴더 포함" in dl_text
                with page.expect_download() as dl_info:
                    page.click("#fm-menu [data-action=download]")
                dl_path = dl_info.value.path()
                with zipfile.ZipFile(dl_path, "r") as zf:
                    assert zf.testzip() is None
                    assert zf.namelist() == ["폴더/둘.mp4", "하나.mp4"]
                    assert zf.read("하나.mp4") == b"one-data"
                    assert zf.read("폴더/둘.mp4") == b"two-data"
                # 설정 > 일반 탭의 일괄 다운로드 최대 크기(GiB) 저장 확인
                page.click(".tab[data-view=settings]")
                page.click("#stab-general")
                until(page, "document.querySelector('#settings-general-form [name=fm_zip_max_gib]').value === '100'")
                page.fill("#settings-general-form [name=fm_zip_max_gib]", "250")
                page.click("#settings-general-form button[type=submit]")
                page.wait_for_selector("#toast:has-text('설정을 저장')")
                assert h.store.get_settings().fm_zip_max_gib == 250
                assert page.errors == []
            finally:
                browser.close()
    finally:
        srv.should_exit = True
        t.join(10)
        logs.setup(None, console=False)
        h.store.close()


def test_zip_non_utf8_names_and_collisions(fm):
    """UTF-8이 아닌 바이트가 든 파일·폴더 이름도 U+FFFD로 바꿔 ZIP에 담고, 겹치면 확장자 앞에 번호를 붙인다."""
    folder = fm.ch_dir / "혼합폴더"
    folder.mkdir()
    good = folder / "normal.mp4"
    bad1 = folder / os.fsdecode(b"clip-\xff.mp4")
    bad2 = folder / os.fsdecode(b"clip-\xfe.mp4")
    bad_dir = folder / os.fsdecode(b"sub-\xff")
    bad_dir.mkdir()
    bad_in_dir = bad_dir / os.fsdecode(b"inner-\x80.txt")
    locked_bad = folder / os.fsdecode(b"locked-\xff.mp4")

    good.write_bytes(b"good-data")
    bad1.write_bytes(b"bad1-data")
    bad2.write_bytes(b"bad2-data")
    bad_in_dir.write_bytes(b"inner-data")
    locked_bad.write_bytes(b"locked-data")

    mgr = fm.app.state.files
    orig_locked = mgr._locked_source
    mgr._locked_source = lambda: [str(locked_bad)]
    try:
        # 1) HTTP 내려받기 (Content-Length와 zipfile 검증)
        r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["혼합폴더"]})
        assert r.status_code == 200, r.text
        assert int(r.headers["content-length"]) == len(r.content)
        with _open_zip(r.content) as zf:
            assert zf.testzip() is None
            names = zf.namelist()
            assert "혼합폴더/normal.mp4" in names
            assert "혼합폴더/clip-\ufffd.mp4" in names
            assert "혼합폴더/clip-\ufffd (2).mp4" in names
            assert "혼합폴더/sub-\ufffd/inner-\ufffd.txt" in names
            assert names[-1] == "_빠진_파일.txt"
            contents = {zf.read(n) for n in names if n != "_빠진_파일.txt"}
            assert contents == {b"good-data", b"bad1-data", b"bad2-data", b"inner-data"}
            missing_txt = zf.read("_빠진_파일.txt").decode("utf-8")
            assert "혼합폴더/locked-\ufffd.mp4" in missing_txt and "잠긴" in missing_txt

        # 2) 폴더 이름 자체가 비UTF-8인 경우도 _safe_zip_label이 U+FFFD로 바꿔 헤더에 쓸 수 있다
        plan = mgr.prepare_zip(fm.ch, [f"혼합폴더/{os.fsdecode(b'sub-\xff')}"])
        try:
            assert "\ufffd" in plan.folder_name
            plan.folder_name.encode("utf-8")
        finally:
            plan.close()
    finally:
        mgr._locked_source = orig_locked


def test_zip_non_utf8_reopen_uses_raw_rel_parts(fm):
    """ZIP 유지 FD 상한을 넘어 다시 열 때도 디스크의 원본 이름(rel_parts)으로 연다."""
    folder = fm.ch_dir / "많은비UTF8"
    folder.mkdir()
    target = folder / os.fsdecode(b"file-\xff.txt")
    target.write_bytes(b"raw-bytes")
    for i in range(files.ZIP_MAX_KEEP_FDS + 2):
        (folder / f"a{i:03d}.txt").write_bytes(f"x{i}".encode())

    r = fm.call("POST", "/api/files/download-zip", json={"root": fm.ch, "paths": ["많은비UTF8"]})
    assert r.status_code == 200, r.text
    assert int(r.headers["content-length"]) == len(r.content)
    with _open_zip(r.content) as zf:
        assert zf.testzip() is None
        assert zf.read("많은비UTF8/file-\ufffd.txt") == b"raw-bytes"


def test_zip_prepare_resource_limits(tmp_path, monkeypatch):
    """prepare_zip은 입력 개수·총 항목 수·재귀 깊이·메타데이터 포함 크기·계획 시간 상한을 강제한다."""
    data_dir = tmp_path / "data"
    root_dir = tmp_path / "files"
    data_dir.mkdir()
    root_dir.mkdir()
    locked: list[str] = []
    mgr = files.FileManager(data_dir, lambda: [(str(root_dir), "root", "setting")], locked.copy)
    key = mgr.roots()[0].key

    # 1) 입력 paths 상한(MAX_ITEMS = 200)
    too_many_inputs = [f"item-{i}.txt" for i in range(files.MAX_ITEMS + 1)]
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, too_many_inputs)
    assert exc.value.status == 400

    # 2) 총 항목 수 상한(ZIP_MAX_ENTRIES) — 상수/인자 및 누락 안내 파일 포함
    flat = root_dir / "flat"
    flat.mkdir()
    for i in range(4):
        (flat / f"f{i}.txt").write_bytes(b"ok")
    plan = mgr.prepare_zip(key, ["flat"], max_entries=4)
    plan.close()
    assert plan.file_count == 4

    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["flat"], max_entries=3)
    assert exc.value.status == 413

    monkeypatch.setattr(files, "ZIP_MAX_ENTRIES", 3)
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["flat"])
    assert exc.value.status == 413

    # 정상 3개 + 잠긴 1개(_빠진_파일.txt 포함 4개) -> 상한 3 초과
    locked.append(str(flat / "f3.txt"))
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["flat"])
    assert exc.value.status == 413
    locked.clear()

    # 3) 재귀 깊이 상한(ZIP_MAX_DEPTH)
    deep_ok = root_dir / "d1" / "d2" / "d3"
    deep_ok.mkdir(parents=True)
    (deep_ok / "ok.txt").write_bytes(b"ok")
    plan = mgr.prepare_zip(key, ["d1"], max_depth=3)
    plan.close()
    deep_too_far = deep_ok / "d4"
    deep_too_far.mkdir()
    (deep_too_far / "no.txt").write_bytes(b"no")
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["d1"], max_depth=3)
    assert exc.value.status == 413

    monkeypatch.setattr(files, "ZIP_MAX_DEPTH", 3)
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["d1"])
    assert exc.value.status == 413

    # 4) max_bytes에 ZIP 메타데이터 오버헤드(ZIP_ENTRY_OVERHEAD + 2 * len(name_bytes)) 포함
    sample = root_dir / "abc.txt"
    sample.write_bytes(b"0123456789")
    name_len = len(b"abc.txt")
    exact_zip = files.zip_total_bytes([(name_len, 10)])
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["abc.txt"], max_bytes=10)
    assert exc.value.status == 413
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["abc.txt"], max_bytes=10 + files.ZIP_ENTRY_OVERHEAD + 2 * name_len - 1)
    assert exc.value.status == 413
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["abc.txt"], max_bytes=exact_zip - 1)
    assert exc.value.status == 413
    plan = mgr.prepare_zip(key, ["abc.txt"], max_bytes=exact_zip)
    plan.close()
    assert plan.total_bytes == exact_zip

    # 5) 계획 단계 시간 상한(ZIP_PLAN_TIMEOUT)
    ticks = iter([100.0, 131.0, 132.0])
    monkeypatch.setattr(files.time, "monotonic", lambda: next(ticks, 132.0))
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["abc.txt"], plan_timeout=30.0)
    assert exc.value.status == 503


def test_zip_api_key_reserves_one_slot_for_session(tmp_path, server, tools, monkeypatch):
    """API 키 요청은 동시 1슬롯만 점유해 관리자 세션용 최소 1슬롯을 항상 보존한다."""
    import uvicorn
    from conftest import Harness
    from live_recorder.hub import filedesk

    h = Harness(tmp_path, server, tools)
    secretstore.create_account(h.cfg.account_path, USER, PASSWORD)
    logs.setup(h.cfg.log_dir, console=False)
    h.store.set_settings({"fm_enabled": True})
    h.store.add_channel(CHANNEL, "채널", "ch1")
    ch_dir = h.root / "ch1"
    ch_dir.mkdir(exist_ok=True)
    (ch_dir / "big1.mp4").write_bytes(b"1" * (3 << 20))
    (ch_dir / "big2.mp4").write_bytes(b"2" * (3 << 20))

    app = web.create_app(h.cfg, h.timings, disk_free=h.disk_free)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
    t = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.05)

    base = f"http://127.0.0.1:{port}"
    release_stream = threading.Event()
    entered: list[str] = []
    entered_lock = threading.Lock()
    orig_next = files.ZipStreamer.next_chunk

    def slow_next(self):
        chunk = orig_next(self)
        if chunk is not None and len(chunk) >= (1 << 20):
            with entered_lock:
                entered.append("chunk")
            release_stream.wait(10)
        return chunk

    monkeypatch.setattr(files.ZipStreamer, "next_chunk", slow_next)

    try:
        with httpx.Client(base_url=base, timeout=15.0) as client:
            assert client.post("/api/login", json={"username": USER, "password": PASSWORD}).status_code == 200
            csrf = client.get("/api/session").json()["csrf"]
            root_key = client.get("/api/files/roots").json()["roots"][0]["key"]
            sess_headers = {"X-CSRF-Token": csrf}
            key_val = client.post(
                "/api/keys", headers=sess_headers, json={"name": "zip-slot", "scope": "view", "expiry": "none"}
            ).json()["value"]
            key_headers = {"Authorization": f"Bearer {key_val}"}
            results: dict[str, int] = {}

            def hold(label: str, hdrs: dict[str, str], use_cookies: bool):
                with httpx.Client(base_url=base, cookies=client.cookies if use_cookies else None, timeout=15.0) as c2:
                    with c2.stream("POST", "/api/files/download-zip", headers=hdrs,
                                   json={"root": root_key, "paths": ["big1.mp4", "big2.mp4"]}) as resp:
                        results[label] = resp.status_code
                        for _ in resp.iter_bytes():
                            pass

            t_key = threading.Thread(target=hold, args=("key1", key_headers, False), daemon=True)
            t_key.start()
            deadline = time.monotonic() + 5
            while len(entered) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(entered) >= 1

            # 두 번째 API 키 요청은 429로 거부된다
            r_key2 = client.post(
                "/api/files/download-zip", headers=key_headers, json={"root": root_key, "paths": ["big1.mp4"]}
            )
            assert r_key2.status_code == 429

            # 관리자 세션 요청은 남은 1슬롯을 써서 200으로 시작할 수 있다
            t_sess = threading.Thread(target=hold, args=("sess1", sess_headers, True), daemon=True)
            t_sess.start()
            deadline = time.monotonic() + 5
            while len(entered) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(entered) >= 2

            # 두 슬롯이 모두 찬 상태에서는 두 번째 관리자 세션도 429
            r_sess2 = client.post(
                "/api/files/download-zip", headers=sess_headers, json={"root": root_key, "paths": ["big1.mp4"]}
            )
            assert r_sess2.status_code == 429

            release_stream.set()
            t_key.join(10)
            t_sess.join(10)
            assert results == {"key1": 200, "sess1": 200}

            # 종료 후 API 키 슬롯도 정상 반환된다
            r_key_after = client.post(
                "/api/files/download-zip", headers=key_headers, json={"root": root_key, "paths": ["big1.mp4"]}
            )
            assert r_key_after.status_code == 200

        # FileDesk.api()도 zip_semaphore(2)와 zip_key_semaphore(1)를 공유한다
        fake_store = type("S", (), {"settings": lambda self: {"fm_roots": []}})()
        fake_recv = type("R", (), {"peers": {}})()
        fd = filedesk.FileDesk(h.cfg, fake_store, fake_recv)
        host = type("H", (), {"postproc": None, "current_settings": lambda self: None})()
        d1 = fd.api(host)
        d2 = fd.api(host)
        assert d1.zip_semaphore is d2.zip_semaphore
        assert d1.zip_key_semaphore is d2.zip_key_semaphore
        assert d1.zip_key_semaphore.acquire(blocking=False)
        assert not d1.zip_key_semaphore.acquire(blocking=False)
        d1.zip_key_semaphore.release()
    finally:
        release_stream.set()
        srv.should_exit = True
        t.join(10)
        logs.setup(None, console=False)
        h.store.close()


def test_zip_non_regular_file_closes_fd_once(tmp_path, monkeypatch):
    """일반 파일이 아닌 항목에서 add_missing이 413을 내더라도 열린 fd는 한 번만 닫는다."""
    data_dir = tmp_path / "data"
    root_dir = tmp_path / "files"
    data_dir.mkdir()
    root_dir.mkdir()
    fifo = root_dir / "pipe"
    os.mkfifo(fifo)
    mgr = files.FileManager(data_dir, lambda: [(str(root_dir), "root", "setting")], lambda: [])
    key = mgr.roots()[0].key

    real_close = os.close
    closed_fds: list[int] = []

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(files.os, "close", tracking_close)
    with pytest.raises(files.FileError) as exc:
        mgr.prepare_zip(key, ["pipe"], max_entries=0)
    assert exc.value.status == 413
    assert len(closed_fds) == len(set(closed_fds))


def test_zip_send_timeout_releases_slot_and_fd(fm, monkeypatch, caplog):
    """ZIP 전송 중 수신자가 멈추면 유휴 타임아웃으로 응답을 끊고 세마포어 슬롯과 fd를 돌려준다."""
    import asyncio
    import anyio
    from live_recorder.web import filesapi

    (fm.ch_dir / "big.mp4").write_bytes(b"z" * (3 << 20))
    key_val = fm.call("POST", "/api/keys", json={"name": "zip-timeout", "scope": "view", "expiry": "none"}).json()["value"]
    payload = json.dumps({"root": fm.ch, "paths": ["big.mp4"]}).encode("utf-8")
    monkeypatch.setattr(filesapi, "ZIP_SEND_TIMEOUT", 0.05)

    sent: list[dict] = []
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await anyio.sleep(5.0)
        return {"type": "http.disconnect"}

    async def stalled_send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            await anyio.sleep(1.0)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/files/download-zip",
        "raw_path": b"/api/files/download-zip",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
            (b"authorization", f"Bearer {key_val}".encode("ascii")),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }

    fd_before = len(os.listdir("/proc/self/fd"))
    with caplog.at_level("WARNING"):
        asyncio.run(fm.app(scope, receive, stalled_send))

    assert any(m["type"] == "http.response.start" and m["status"] == 200 for m in sent)
    start = next(m for m in sent if m["type"] == "http.response.start")
    declared = int(dict(start["headers"])[b"content-length"])
    sent_bytes = sum(len(m.get("body", b"")) for m in sent if m["type"] == "http.response.body")
    assert sent_bytes < declared
    assert any(getattr(r, "event", "") == "files_zip_timeout" for r in caplog.records)
    assert any(getattr(r, "event", "") == "files_zip_end" and getattr(r, "disconnected", False) for r in caplog.records)
    fd_after = len(os.listdir("/proc/self/fd"))
    assert fd_after <= fd_before + 2

    # ZipStreamResponse 자체는 타임아웃 시 more_body=False를 보내지 않고 cleanup을 1회 실행한다
    cleaned: list[int] = []
    direct_sent: list[dict] = []

    async def slow_chunks():
        yield b"part1"
        yield b"part2"

    async def direct_stalled(message):
        direct_sent.append(message)
        if message["type"] == "http.response.body":
            await anyio.sleep(1.0)

    resp = filesapi.ZipStreamResponse(
        slow_chunks(),
        cleanup=lambda: cleaned.append(1),
        headers={"Content-Length": "10"},
        send_timeout=0.05,
    )
    asyncio.run(resp({"type": "http", "method": "GET"}, receive, direct_stalled))
    assert not any(m["type"] == "http.response.body" and not m.get("more_body", False) for m in direct_sent)
    assert cleaned == [1]

    # 슬롯(zip_semaphore, zip_key_semaphore)이 모두 반환되어 즉시 다음 요청이 200으로 성공한다
    r_next = fm.client.post(
        "/api/files/download-zip",
        headers={"Authorization": f"Bearer {key_val}"},
        json={"root": fm.ch, "paths": ["big.mp4"]},
    )
    assert r_next.status_code == 200
