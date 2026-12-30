"""지난 부분 받기 작업 표와 등록 트랜잭션."""

from __future__ import annotations

import sqlite3

import pytest

from live_recorder.core import store as st
from live_recorder.instance import scope
from test_store_migration import _make_v2

YT = "youtube"
CH = "UC" + "a" * 22
LIVE = "vid00000001"
VARIANT = {"codec": "h264", "width": 1920, "height": 1080, "fps": 60.0, "codecs": "avc1.64002a,mp4a.40.2", "separate_audio": True}
COLUMNS = {
    "id", "platform", "channel_id", "live_id", "title", "folder", "part_path", "final_path", "quality_label", "video_codec",
    "start_seq", "stop_seq", "stop_time", "segment_seconds", "variant", "low", "status", "reason", "tries", "next_try_at",
    "deadline_at", "pid", "session_id", "created_at", "started_at", "ended_at",
}


@pytest.fixture
def store(tmp_path):
    s = st.Store(tmp_path / "db.sqlite3", tmp_path / "rec")
    yield s
    s.close()


def _job(store: st.Store, live_id: str = LIVE, **over) -> int | None:
    fields = dict(
        platform=YT, channel_id=CH, live_id=live_id, title="처음부터 방송", folder="/rec/youtube/ch",
        part_path=f"/rec/youtube/ch/{live_id}.part", final_path=f"/rec/youtube/ch/{live_id}.mp4", quality_label="1080p60",
        video_codec="h264", start_seq=0, stop_seq=120, stop_time="2026-12-28T10:10:00.000+00:00", segment_seconds=5.0,
        variant=VARIANT,
    )
    fields.update(over)
    return store.create_past_job(**fields)


def _session(**over) -> dict:
    """세션 줄. 값은 부르는 쪽(엔진)이 준다."""
    row = dict(
        title="처음부터 방송", first_seq=0, last_seq=119, clean_exit=1, end_reason=st.END_BROADCAST, finalize_status="pending",
        started_at="2026-12-28T10:20:00.000+00:00", ended_at="2026-12-28T10:40:00.000+00:00",
        first_media_time="2026-12-28T10:00:00.000+00:00", last_media_time="2026-12-28T10:10:00.000+00:00",
        part_path=f"/rec/youtube/ch/{LIVE}.part", final_path=f"/rec/youtube/ch/{LIVE}.mp4", bytes=1234, quality_label="1080p60",
        video_codec="h264",
    )
    row.update(over)
    return row


def _count(store: st.Store, table: str) -> int:
    return store._one(f"SELECT COUNT(*) FROM {table}")[0]


def test_one_job_per_broadcast_even_after_it_ended(store):
    job_id = _job(store)
    assert job_id is not None
    assert _job(store) is None and _job(store, channel_id="UC" + "b" * 22) is None  # 방송(플랫폼, 방송 ID)당 하나
    assert store.finish_past_job(job_id, "done", "past_done") is None
    assert _job(store) is None  # 끝난 일도 줄이 남아 다시 만들어지지 않는다
    assert _count(store, "past_jobs") == 1 and store.past_job_of(YT, LIVE)["id"] == job_id
    other = _job(store, "vid00000002")
    same_id_elsewhere = _job(store, platform="chzzk")
    assert other and same_id_elsewhere and len({job_id, other, same_id_elsewhere}) == 3
    assert store.past_job_of(YT, "vid00000009") is None and store.past_job(999) is None


def test_columns_hold_what_the_design_lists_and_nothing_about_urls(store):
    cols = {r[1] for r in store._all("PRAGMA table_info(past_jobs)")}
    assert cols == COLUMNS
    assert not [c for c in cols if any(word in c for word in ("url", "uri", "cookie", "header", "token"))]
    job = store.past_job(_job(store))
    assert job["status"] == "queued" and job["tries"] == 0 and job["variant"] == VARIANT and job["created_at"]
    assert (job["start_seq"], job["stop_seq"], job["segment_seconds"], job["folder"]) == (0, 120, 5.0, "/rec/youtube/ch")
    assert job["session_id"] is None and job["low"] is None and job["started_at"] is None and job["ended_at"] is None
    with pytest.raises(st.StoreError):
        _job(store, "vid00000003", master_url="https://example.invalid/master.m3u8")  # 표에 없는 열은 받지 않는다
    with pytest.raises(st.StoreError):
        _job(store, "vid00000003", status="done")
    with pytest.raises(sqlite3.IntegrityError):
        _job(store, "")
    with pytest.raises(sqlite3.IntegrityError):  # 빠진 값을 "이미 있음"으로 읽지 않는다
        store.create_past_job(platform=YT, channel_id=CH, live_id="vid00000003")
    assert _count(store, "past_jobs") == 1


def test_update_changes_running_jobs_only(store):
    first, second, third = _job(store), _job(store, "vid00000002"), _job(store, "vid00000003")
    assert store.update_past_job(first, status="running", pid=4242, started_at="2026-12-28T10:20:00.000+00:00", low=60, tries=1,
                                 variant={**VARIANT, "fps": 30.0}) is True
    job = store.past_job(first)
    assert (job["status"], job["pid"], job["low"], job["tries"], job["variant"]["fps"]) == ("running", 4242, 60, 1, 30.0)
    assert store.update_past_job(999, status="running") is False and store.update_past_job(first) is False
    for bad in ({"live_id": "x"}, {"folder": "/elsewhere"}, {"session_id": 1}, {"ended_at": "x"}, {"status": "done"},
                {"status": "nonsense"}, {"master_url": "x"}):
        with pytest.raises(st.StoreError):
            store.update_past_job(first, **bad)
    assert store.past_job(first) == job

    store.finish_past_job(second, "gave_up", "past_gone")
    ended = store.past_job(second)
    assert (ended["status"], ended["reason"], ended["pid"]) == ("gave_up", "past_gone", None) and ended["ended_at"]
    assert store.update_past_job(second, status="queued", reason=None, tries=3) is False  # 끝난 줄은 바꾸지 않는다
    assert store.past_job(second) == ended
    assert [j["id"] for j in store.past_jobs()] == [first, second, third]  # 만든 순서
    assert [j["id"] for j in store.past_jobs(active=True)] == [first, third]
    for status in ("waiting", "assembling", "queued"):
        assert store.update_past_job(third, status=status) is True
        assert [j["id"] for j in store.past_jobs(active=True)] == [first, third]


def test_finish_registers_the_session_once(store):
    job_id = _job(store)
    store.update_past_job(job_id, status="assembling", pid=4242)
    sid = store.finish_past_job(job_id, "done", "past_done", session=_session(platform="chzzk", channel_id="x", live_id="y", source="live"))
    session = store.get_session(sid)
    # 방송과 source는 일에서 온다. 나머지는 준 값 그대로다
    assert (session["platform"], session["channel_id"], session["live_id"], session["source"]) == (YT, CH, LIVE, st.SOURCE_PAST)
    assert (session["first_seq"], session["last_seq"], session["clean_exit"], session["end_reason"]) == (0, 119, 1, st.END_BROADCAST)
    assert (session["finalize_status"], session["bytes"], session["media_seconds"]) == ("pending", 1234, None)
    assert session["started_at"] == "2026-12-28T10:20:00.000+00:00" and session["ended_at"] == "2026-12-28T10:40:00.000+00:00"
    job = store.past_job(job_id)
    assert (job["status"], job["reason"], job["session_id"], job["pid"]) == ("done", "past_done", sid, None) and job["ended_at"]
    assert [s["id"] for s in store.unfinalized_sessions()] == [sid]  # 기존 마무리가 이 줄을 집는다
    assert store.last_session(CH, YT) is None  # 실시간 녹화가 이어받을 자리가 아니다

    # 다시 불러도 세션은 하나고 일은 그대로다
    assert store.finish_past_job(job_id, "stopped", "signal", session=_session(bytes=1)) == sid
    assert store.finish_past_job(job_id, "done", "past_done") == sid
    assert _count(store, "sessions") == 1 and store.past_job(job_id) == job

    # 받은 것 없이 끝난 일: 세션 줄이 없고, 뒤늦게 세션을 줘도 넣지 않는다
    empty = _job(store, "vid00000002")
    assert store.finish_past_job(empty, "gave_up", "past_variant") is None
    assert store.finish_past_job(empty, "done", "past_done", session=_session()) is None
    assert _count(store, "sessions") == 1 and store.past_job(empty)["status"] == "gave_up"

    with pytest.raises(st.StoreError):
        store.finish_past_job(_job(store, "vid00000003"), "running", None)
    with pytest.raises(st.StoreError):
        store.finish_past_job(999, "done", None)


def test_finish_is_all_or_nothing(store):
    """세션 줄을 넣은 뒤 일 줄을 고치다 실패하면 둘 다 없던 일이 된다."""
    job_id = _job(store)
    store.update_past_job(job_id, status="assembling")
    before = store.past_job(job_id)
    store._db.execute("CREATE TRIGGER fail_past_update BEFORE UPDATE ON past_jobs BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.DatabaseError, match="boom"):
        store.finish_past_job(job_id, "done", "past_done", session=_session())
    assert _count(store, "sessions") == 0 and store.past_job(job_id) == before
    assert store._db.in_transaction is False
    store._db.execute("DROP TRIGGER fail_past_update")

    with pytest.raises(st.StoreError):  # 세션 표에 없는 열
        store.finish_past_job(job_id, "done", "past_done", session=_session(master_url="https://example.invalid/"))
    session = _session()
    del session["started_at"]
    with pytest.raises(sqlite3.IntegrityError):  # 세션 줄을 넣지 못하면 일도 끝나지 않는다
        store.finish_past_job(job_id, "done", "past_done", session=session)
    assert _count(store, "sessions") == 0 and store.past_job(job_id) == before

    sid = store.finish_past_job(job_id, "done", "past_done", session=_session())
    assert _count(store, "sessions") == 1 and store.past_job(job_id)["session_id"] == sid


@pytest.mark.parametrize("status", st.PAST_ACTIVE)
def test_hold_while_the_job_runs(store, status):
    job_id = _job(store)
    store.update_past_job(job_id, status=status)
    assert store.past_hold(YT, CH, LIVE) is True
    assert store.past_hold(YT, CH, "vid00000002") is False  # 다른 방송
    assert store.past_hold(YT, "UC" + "b" * 22, LIVE) is False and store.past_hold("chzzk", CH, LIVE) is False


@pytest.mark.parametrize("end_status", st.PAST_ENDED)
def test_hold_until_the_past_session_is_finalized(store, end_status):
    assert store.past_hold(YT, CH, LIVE) is False  # 일이 없는 방송
    job_id = _job(store)
    sid = store.finish_past_job(job_id, end_status, "past_done", session=_session())
    assert store.past_hold(YT, CH, LIVE) is True
    store.update_session(sid, finalize_status="running")
    assert store.past_hold(YT, CH, LIVE) is True
    for finished in ("done", "failed", "skipped"):
        store.update_session(sid, finalize_status=finished)
        assert store.past_hold(YT, CH, LIVE) is False
    store.update_session(sid, finalize_status="pending")
    store.delete_session(sid)
    assert store.past_hold(YT, CH, LIVE) is False  # 세션 줄이 사라졌으면 기다릴 것이 없다

    nothing = _job(store, "vid00000002")
    store.finish_past_job(nothing, end_status, "past_variant")
    assert store.past_hold(YT, CH, "vid00000002") is False  # 받은 것 없이 끝난 일


def test_deleting_the_channel_leaves_job_rows_harmlessly(store, tmp_path):
    channel = "a" * 32
    store.add_channel(channel, "채널", output_dir=str(tmp_path / "rec" / "ch"))
    running = _job(store, platform="chzzk", channel_id=channel)
    ended = _job(store, "vid00000002", platform="chzzk", channel_id=channel)
    sid = store.finish_past_job(ended, "done", "past_done", session=_session())
    store.delete_channel(channel)
    assert store.get_channel(channel) is None and store.list_channels() == []
    assert [j["id"] for j in store.past_jobs()] == [running, ended] and store.get_session(sid)["source"] == st.SOURCE_PAST
    assert store.past_hold("chzzk", channel, LIVE) is True
    assert store.finish_past_job(running, "stopped", "channel_deleted") is None and store.past_hold("chzzk", channel, LIVE) is False
    store.add_channel(channel, "채널", output_dir=str(tmp_path / "rec" / "ch"))  # 같은 채널을 다시 더해도 걸리지 않는다
    assert _job(store, platform="chzzk", channel_id=channel) is None and store.list_sessions(channel)[0]["id"] == sid


def test_platform_role_sees_only_its_own_jobs(store, monkeypatch):
    mine, theirs = _job(store), _job(store, platform="chzzk", channel_id="a" * 32)
    monkeypatch.setattr(scope, "_scope", scope.Scope(YT))
    assert [j["id"] for j in store.past_jobs()] == [mine] and store.past_job(theirs) is None
    assert store.update_past_job(theirs, status="running") is False
    with pytest.raises(st.StoreError):
        store.finish_past_job(theirs, "done", None)
    with pytest.raises(scope.PlatformMismatch):
        _job(store, "vid00000002", platform="chzzk")
    assert store.update_past_job(mine, status="running") is True
    assert _job(store, "vid00000003", platform=None) is not None and store.past_job_of(YT, "vid00000003")["platform"] == YT


def _table_sql(path) -> str:
    db = sqlite3.connect(path)
    try:
        row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='past_jobs'").fetchone()
        return row[0] if row else ""
    finally:
        db.close()


def test_older_stores_gain_the_table_without_a_version_bump(tmp_path):
    assert st.SCHEMA_VERSION == 5 and "past_jobs" not in st.SCHEMA  # 분리 이전 도구는 SCHEMA로 새 저장소를 만든다
    # 이 표가 없던 같은 판의 저장소
    path = tmp_path / "v5.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(st.SCHEMA)
    db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '5')")
    db.commit()
    db.close()
    assert _table_sql(path) == ""
    store = st.Store(path, tmp_path / "rec")
    job_id = _job(store)
    sid = store.finish_past_job(job_id, "done", "past_done", session=_session())
    assert store._one("SELECT value FROM meta WHERE key='schema_version'")[0] == "5"
    assert not store.backup_path(5).exists()  # 옮기기가 아니다
    store.close()
    created = _table_sql(path)
    assert created

    # 표가 있는 저장소를 다시 열어도 그대로다
    store = st.Store(path, tmp_path / "rec")
    job = store.past_job(job_id)
    assert (job["status"], job["session_id"], job["variant"]) == ("done", sid, VARIANT) and _job(store) is None
    store.close()
    assert _table_sql(path) == created

    # 이 표를 모르는 이전 빌드처럼 SCHEMA만 다시 걸어도 걸리지 않고 줄이 남는다
    db = sqlite3.connect(path)
    db.executescript(st.SCHEMA)
    assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    assert db.execute("SELECT COUNT(*) FROM past_jobs").fetchone()[0] == 1
    db.close()

    # 옛 형식(v2)에서 올라올 때도 생긴다
    old = tmp_path / "v2.sqlite3"
    _make_v2(old, tmp_path)
    store = st.Store(old, tmp_path)
    assert _job(store) is not None and store.past_hold(YT, CH, LIVE) is True
    store.close()
