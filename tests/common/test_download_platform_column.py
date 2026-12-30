"""다운로드 저장소의 플랫폼 칸: 넣을 때 칸의 기본값에 기대지 않는다."""

import json

from live_recorder.downloads.manager import ReplayManager, video_key, video_key_and_platform
from live_recorder.downloads.store import DEFAULT_PLATFORM, SCHEMA_VERSION

YT_ID = "dQw4w9WgXcQ"
YT_URL = f"https://www.youtube.com/watch?v={YT_ID}"
YT_KEY = f"youtube:{YT_ID}"
CHZZK_URL = "https://chzzk.naver.com/video/777"
AT = "2026-11-11T00:00:00+00:00"


def manager(tmp_path):
    root = tmp_path / "rec" / "replay"
    root.mkdir(parents=True, exist_ok=True)
    return ReplayManager(tmp_path / "state", root, 0, download_base=tmp_path / "rec")


def rows(m, sql):
    return [tuple(r) for r in m.db.execute(sql)]


def job(ident, url, platform, **more):
    return dict({"id": ident, "status": "completed", "url": url, "platform": platform, "title": "제목", "quality": "q",
                 "filename": f"{ident}.mp4", "completed_at": AT, "updated_at": AT}, **more)


def test_key_and_platform_come_from_the_job_kind():
    assert video_key_and_platform(YT_URL) == (YT_KEY, "youtube")
    assert video_key_and_platform(CHZZK_URL) == ("777", DEFAULT_PLATFORM)
    assert video_key_and_platform("https://example.com/x") is None and video_key_and_platform(None) is None
    assert video_key(YT_URL) == YT_KEY and video_key("https://example.com/x") is None  # 예전 함수의 결과는 그대로다


def test_record_rows_carry_the_platform_of_the_job_and_analysis_rows_carry_none(tmp_path):
    m = manager(tmp_path)
    try:
        with m.db:
            m.store.save("job", "admin", job("a" * 32, YT_URL, "youtube", status="queued"))
            m.store.save("job", "admin", job("b" * 32, CHZZK_URL, "chzzk", status="queued"))
            m.store.save("job", "admin", job("c" * 32, YT_URL, None, status="queued"))        # 플랫폼을 모르는 옛 본문
            m.store.save("analysis", "admin", {"id": "d" * 32, "status": "queued", "platform": "youtube",
                                               "_urls": [YT_URL, CHZZK_URL]})            # 주소 여러 개에 플랫폼이 섞인다
        assert rows(m, "SELECT substr(id,1,1), kind, platform FROM records ORDER BY id") == [
            ("a", "job", "youtube"), ("b", "job", "chzzk"), ("c", "job", ""), ("d", "analysis", "")]
        with m.db:  # 다시 저장하면 칸도 본문을 따라간다
            m.store.save("job", "admin", job("c" * 32, YT_URL, "youtube", status="running"))
        assert rows(m, "SELECT status, platform FROM records WHERE id='" + "c" * 32 + "'") == [("running", "youtube")]
        assert json.loads(m.db.execute("SELECT payload FROM records WHERE id=?", ("c" * 32,)).fetchone()[0])["platform"] == "youtube"
        assert m.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2  # 저장소 형식은 올리지 않는다
    finally:
        m.db.close()


def test_a_row_stamped_by_the_default_is_left_alone_until_it_is_saved_again(tmp_path):
    m = manager(tmp_path)
    try:
        old = job("e" * 32, YT_URL, "youtube", status="failed")
        with m.db:  # 앞 판이 넣던 방식: 칸을 쓰지 않아 기본값이 찍힌다
            m.db.execute("INSERT INTO records(id,kind,owner,status,payload) VALUES(?,?,?,?,?)",
                         (old["id"], "job", "admin", "failed", json.dumps(old)))
        assert rows(m, "SELECT platform FROM records") == [(DEFAULT_PLATFORM,)]
        assert m.get_job("admin", old["id"])["status"] == "failed"  # 칸이 틀려도 읽는 데는 쓰이지 않는다
    finally:
        m.db.close()


def test_downloaded_memory_carries_the_real_platform_and_old_rows_still_count_once(tmp_path):
    m = manager(tmp_path)
    try:
        (m.root / "old.mp4").write_bytes(b"x")
        with m.db:  # 앞 판이 남긴 줄: 유튜브 영상인데 기본값(치지직)이 찍혀 있다
            m.db.execute("INSERT INTO downloads(video,quality,title,filename,completed_at) VALUES(?,?,?,?,?)",
                         (YT_KEY, "q", "옛 줄", "old.mp4", AT))
        assert m.video_states([YT_KEY]) == {YT_KEY: "downloaded"}
        (m.root / "new.mp4").write_bytes(b"x")
        with m.db:  # 같은 영상을 이 판에서 다시 받았다
            m._remember(job("f" * 32, YT_URL, "youtube", filename="new.mp4"))
            m._remember(job("g" * 32, CHZZK_URL, "chzzk", filename="c.mp4"))
        assert rows(m, "SELECT platform, video, filename FROM downloads ORDER BY platform, video") == [
            (DEFAULT_PLATFORM, "777", "c.mp4"), (DEFAULT_PLATFORM, YT_KEY, "old.mp4"), ("youtube", YT_KEY, "new.mp4")]
        assert m.video_states([YT_KEY, "777"]) == {YT_KEY: "downloaded", "777": "missing"}  # 두 줄이어도 영상 하나로 본다
        (m.root / "old.mp4").unlink()
        assert m.video_states([YT_KEY]) == {YT_KEY: "downloaded"}  # 새 파일이 남아 있다
        (m.root / "new.mp4").unlink()
        assert m.video_states([YT_KEY]) == {YT_KEY: "missing"}
        with m.db:  # 같은 줄을 다시 기억해도 줄이 늘지 않는다
            m._remember(job("f" * 32, YT_URL, "youtube", filename="new2.mp4"))
        assert rows(m, "SELECT filename FROM downloads WHERE platform='youtube'") == [("new2.mp4",)]
    finally:
        m.db.close()


def test_going_back_to_the_previous_version_still_finds_the_video(tmp_path):
    """앞 판으로 되돌리면 그 판은 칸을 쓰지 않고 넣는다. 이 판이 넣은 줄과 나란히 있어도 영상을 찾는다."""
    m = manager(tmp_path)
    try:
        (m.root / "new.mp4").write_bytes(b"x")
        with m.db:
            m._remember(job("h" * 32, YT_URL, "youtube", filename="new.mp4"))
            m.db.execute("INSERT OR REPLACE INTO downloads(video,quality,title,filename,completed_at) VALUES(?,?,?,?,?)",
                         (YT_KEY, "q", "되돌린 판", "back.mp4", AT))
        assert len(rows(m, "SELECT 1 FROM downloads")) == 2
        assert m.video_states([YT_KEY]) == {YT_KEY: "downloaded"}
    finally:
        m.db.close()


def test_first_start_fills_the_real_platform_next_to_the_old_row(tmp_path):
    """시작할 때 완료 작업 내역으로 받은 영상 기억을 채운다. 앞 판이 남긴 줄은 그대로 두고 실제 플랫폼의 줄이 더해진다."""
    m = manager(tmp_path)
    try:
        (m.root / "y.mp4").write_bytes(b"x")
        done_yt, done_chzzk = job("i" * 32, YT_URL, "youtube", filename="y.mp4"), job("j" * 32, CHZZK_URL, "chzzk", filename="c.mp4")
        with m.db:  # 앞 판이 남긴 모양: 작업 줄과 받은 기억 모두 칸을 쓰지 않아 기본값이 찍혀 있다
            for old in (done_yt, done_chzzk):
                m.db.execute("INSERT INTO records(id,kind,owner,status,payload) VALUES(?,?,?,?,?)",
                             (old["id"], "job", "admin", "completed", json.dumps(old)))
            m.db.execute("INSERT INTO downloads(video,quality,title,filename,completed_at) VALUES(?,?,?,?,?)",
                         (YT_KEY, "q", "제목", "y.mp4", AT))
            m.db.execute("INSERT INTO downloads(video,quality,title,filename,completed_at) VALUES(?,?,?,?,?)",
                         ("777", "q", "제목", "c.mp4", AT))
    finally:
        m.store.close()  # 잠금까지 풀어야 다시 열 수 있다
    expected = [(DEFAULT_PLATFORM, "777", "c.mp4"), (DEFAULT_PLATFORM, YT_KEY, "y.mp4"), ("youtube", YT_KEY, "y.mp4")]
    for _ in range(2):  # 다시 시작해도 줄이 더 늘지 않는다
        m = manager(tmp_path)
        try:
            assert rows(m, "SELECT platform, video, filename FROM downloads ORDER BY platform, video") == expected
            assert rows(m, "SELECT platform FROM records ORDER BY id") == [(DEFAULT_PLATFORM,), (DEFAULT_PLATFORM,)]  # 작업 줄은 고쳐 쓰지 않는다
            assert m.video_states([YT_KEY, "777"]) == {YT_KEY: "downloaded", "777": "missing"}
        finally:
            m.store.close()  # 잠금까지 풀어야 다시 열 수 있다
