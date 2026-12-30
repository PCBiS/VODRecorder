"""시청 저장소 닫기: 멈춘 뒤에는 DB 옆에 정리되지 않은 내용이 남지 않는다."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from live_recorder.platforms.chzzk.watch import store as ST
from ssalmuk_fixtures import fresh_watch_probe, watch_site  # noqa: F401


def _sides(path: Path) -> dict[str, int]:
    return {s: os.path.getsize(f"{path}{s}") for s in ("-wal", "-shm", "-journal") if os.path.exists(f"{path}{s}")}


def _main_file_value(path: Path, key: str):
    """본체 파일만 읽는다(옆 파일을 보지 않는다). 변환 도구가 본체 DB를 읽는 방식과 같다."""
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    finally:
        db.close()
    return None if row is None else row[0]


def _count(db: sqlite3.Connection) -> int:
    return db.execute("SELECT count(*) FROM meta").fetchone()[0]


def test_close_after_pool_reads_leaves_no_sidecars(tmp_path):
    """서비스의 종료 순서(실행기에서 읽음 → 실행기 종료 → 닫기)를 밟으면 옆 파일이 남지 않는다."""
    path = tmp_path / "watch.sqlite3"
    st = ST.WatchStore(path)
    st.set_meta(probe="1")
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="watch")
    assert all(n >= 1 for n in pool.map(lambda _: _count(st.ro()), range(8)))
    st.set_meta(probe="2")
    assert _sides(path).get("-wal", 0) > 0
    pool.shutdown(wait=True, cancel_futures=True)
    st.close()
    assert _sides(path) == {}
    assert "2" in str(_main_file_value(path, "probe"))


def test_close_with_reader_thread_still_alive_leaves_no_sidecars(tmp_path):
    """읽기 전용 연결을 연 스레드가 살아 있어도(스레드가 끝나기를 기다리지 않고) 닫으면 정리된다."""
    path = tmp_path / "watch.sqlite3"
    st = ST.WatchStore(path)
    st.set_meta(probe="1")
    opened, release = threading.Event(), threading.Event()

    def reader():
        _count(st.ro())
        opened.set()
        release.wait(10)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    assert opened.wait(5)
    _count(st.ro())  # 닫는 스레드 자신의 읽기 전용 연결
    st.set_meta(probe="2")
    try:
        st.close()
        assert _sides(path) == {}
        assert "2" in str(_main_file_value(path, "probe"))
    finally:
        release.set()
        t.join(5)


def test_close_empties_wal_when_an_outside_reader_remains(tmp_path):
    """저장소 밖의 연결(진단·다른 프로세스)이 남아 옆 파일을 지울 수 없어도 내용은 본체로 옮긴다."""
    path = tmp_path / "watch.sqlite3"
    st = ST.WatchStore(path)
    st.set_meta(probe="1")
    outside = ST.ro_connect(path, timeout=1)
    try:
        assert _count(outside) >= 1
        st.set_meta(probe="2")
        assert _sides(path)["-wal"] > 0
        st.close()
        assert _sides(path).get("-wal", 0) == 0
        assert "-journal" not in _sides(path)
        assert "2" in str(_main_file_value(path, "probe"))
    finally:
        outside.close()


def test_close_never_raises_or_hangs_and_is_idempotent(tmp_path):
    """읽는 중인 바깥 연결 때문에 정리를 못 끝내도 예외 없이 곧 돌아오고, 자료는 그대로다."""
    path = tmp_path / "watch.sqlite3"
    st = ST.WatchStore(path)
    st.set_meta(probe="1")
    outside = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    try:
        outside.execute("BEGIN")
        assert _count(outside) >= 1  # 읽기 트랜잭션을 잡고 있다
        st.set_meta(probe="2")
        started = time.monotonic()
        st.close()
        st.close()
        assert time.monotonic() - started < 4
    finally:
        outside.execute("ROLLBACK")
        outside.close()
    db = sqlite3.connect(path)
    try:
        assert "2" in str(db.execute("SELECT v FROM meta WHERE k='probe'").fetchone()[0])
    finally:
        db.close()


def test_ro_after_close_raises_and_does_not_reopen(tmp_path):
    path = tmp_path / "watch.sqlite3"
    st = ST.WatchStore(path)
    _count(st.ro())
    st.close()
    with pytest.raises(sqlite3.Error):
        _count(st.ro())
    fresh: list[BaseException | None] = []

    def other():
        try:
            st.ro()
            fresh.append(None)
        except sqlite3.Error as e:
            fresh.append(e)

    t = threading.Thread(target=other)
    t.start()
    t.join(5)
    assert isinstance(fresh[0], sqlite3.Error)
    assert _sides(path) == {}


def test_extension_stop_leaves_no_sidecars_after_screen_reads(watch_site):
    """확장을 켠 서버에서 화면이 기록을 읽은 뒤 정상으로 내리면 시청 DB 옆에 아무것도 남지 않는다(자료 이전 도구가 막지 않는다)."""
    with watch_site() as s:
        path = s.data_dir / "watch.sqlite3"
        svc = s.svc
        for url in ("/api/watch/events", "/api/watch/balances", "/api/watch/daily"):
            assert s.client.get(url).status_code == 200, url
        s.live()
        assert path.exists() and _sides(path).get("-wal", 0) > 0
    assert svc.pool is None  # 내려갈 때 서비스 stop()이 돌았다
    assert _sides(path) == {}
    with pytest.raises(sqlite3.Error):
        svc.store.ro()
