"""splitmigrate.owners 단위 시험 및 실제 코드 대조 시험."""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from live_recorder.downloads import store as dl_store
from live_recorder.splitmigrate import owners


def _make_downloads_db(path: Path | str = ":memory:", *, user_version: int = 2) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(
        "".join(f"CREATE TABLE {name}({cols});" for name, cols in dl_store.TABLES.items())
        + """
        CREATE TABLE requests(
            owner TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL, ids TEXT NOT NULL,
            PRIMARY KEY(owner, key));
        CREATE TABLE logs(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
            at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
        """
    )
    db.execute(f"PRAGMA user_version={user_version}")
    return db


def test_owners_module_does_not_import_platform_packages():
    src = Path(owners.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=owners.__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("live_recorder.platforms"), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("live_recorder.platforms"), mod
            if node.level > 0:
                assert "platforms" not in mod.split("."), mod


def test_job_kinds_and_key_prefixes_match_actual_extensions():
    """세 플랫폼이 모두 들어 있는 시험 환경에서 실제 JobKind·분석 모듈 key()·호스트 규칙과 대조한다."""
    from live_recorder.core import extensions
    from live_recorder.platforms.chzzk.clips import chzzk_clip, extension as clips_ext
    from live_recorder.platforms.chzzk.replay import chzzk_video, extension as replay_ext
    from live_recorder.platforms.cime import platform as cime_platform
    from live_recorder.platforms.cime.media import clip as cime_clip, extension as cime_ext, vod as cime_vod
    from live_recorder.platforms.youtube.video import extension as yt_ext, handler as yt_handler

    expected_kinds = {
        replay_ext.VIDEO_KIND: (chzzk_video, "12345678"),
        clips_ext.CLIP_KIND: (chzzk_clip, "abcdEFGH1234"),
        cime_ext.VOD: (cime_vod, "123"),
        cime_ext.CLIP: (cime_clip, "123"),
        yt_ext.KIND: (yt_handler, "aqz-KE-bpKQ"),
    }

    # 들어 있는 모든 확장의 job_kinds가 owners.JOB_KINDS와 정확히 같다
    discovered_kinds = {}
    for ext in extensions.known():
        for kind in getattr(ext, "job_kinds", ()):
            discovered_kinds[kind.kind] = kind.platform
    assert discovered_kinds == owners.JOB_KINDS

    # 각 작업 종류의 이름·플랫폼·열쇠 접두·예시 주소가 모두 맞다
    for kind, (mod, sample_id) in expected_kinds.items():
        assert owners.JOB_KINDS[kind.kind] == kind.platform
        key = mod.key({"video_id": sample_id})
        expected_prefix = owners.KIND_KEY_PREFIXES[kind.kind]
        assert key == f"{expected_prefix}{sample_id}"
        assert owners.platform_by_key(key) == kind.platform
        parsed = mod.parse(kind.example)
        assert parsed is not None
        assert parsed["platform"] == kind.platform
        assert parsed["kind"] == kind.kind
        assert owners.platform_by_url(parsed["url"]) == kind.platform
        assert owners.platform_by_key(mod.key(parsed)) == kind.platform

    # 호스트 표가 실제 모듈의 허용 호스트를 모두 포함한다
    for host in yt_handler.HOSTS + yt_handler.SHORT_HOSTS:
        assert owners.HOSTS.get(host.lower()) == "youtube", host
    for host in cime_platform.SITE_HOSTS:
        assert owners.HOSTS.get(host.lower()) == "cime", host
    for host in ("chzzk.naver.com", "www.chzzk.naver.com"):
        assert owners.HOSTS.get(host) == "chzzk", host


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("12345678", "chzzk"),
        ("0", "chzzk"),
        ("clip:abcdEFGH1234", "chzzk"),
        ("youtube:aqz-KE-bpKQ", "youtube"),
        ("cime:vod:12345", "cime"),
        ("cime:clip:67890", "cime"),
        ("", None),
        (None, None),
        (12345, None),
        ("clip:", None),
        ("youtube:", None),
        ("cime:vod:", None),
        ("cime:clip:", None),
        ("soop:123", None),
        ("cime:123", None),
        ("١٢٣", None),  # 아라비아-인도 숫자(ASCII 숫자만 인정)
    ],
)
def test_platform_by_key(key, expected):
    assert owners.platform_by_key(key) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://chzzk.naver.com/video/123", "chzzk"),
        ("https://WWW.CHZZK.NAVER.COM/clips/abc", "chzzk"),
        ("https://m.chzzk.naver.com/video/123", "chzzk"),
        ("https://www.youtube.com/watch?v=aqz-KE-bpKQ", "youtube"),
        ("https://music.youtube.com/watch?v=aqz-KE-bpKQ", "youtube"),
        ("https://m.youtube.com/shorts/aqz-KE-bpKQ", "youtube"),
        ("https://youtu.be/aqz-KE-bpKQ?t=10", "youtube"),
        ("https://www.youtu.be/aqz-KE-bpKQ", "youtube"),
        ("https://ci.me/@demo/vods/123", "cime"),
        ("https://www.ci.me/clips/456", "cime"),
        ("https://example.com/video/1", None),
        ("ftp://chzzk.naver.com/video/1", None),
        ("chzzk.naver.com/video/1", None),
        ("", None),
        (None, None),
    ],
)
def test_platform_by_url(url, expected):
    assert owners.platform_by_url(url) == expected


def test_judge_verdicts():
    assert owners.judge("chzzk", "chzzk", "chzzk") == ("chzzk", "ok")
    assert owners.judge("youtube", "youtube", "youtube") == ("youtube", "ok")
    assert owners.judge("youtube", "chzzk", "youtube") == ("youtube", "stale")
    assert owners.judge("cime", "", "cime") == ("cime", "stale")
    assert owners.judge("youtube", "cime", "youtube") == ("youtube", "conflict")
    assert owners.judge("youtube", "youtube", "cime") == ("youtube", "conflict")
    assert owners.judge("youtube", "youtube", 123) == ("youtube", "conflict")
    assert owners.judge(None, None, "cime") == ("cime", "ok")
    assert owners.judge(None, None, "cime", "youtube") == (None, "conflict")
    assert owners.judge(None, None, "soop") == (None, "unknown")
    assert owners.judge(None, None) == (None, "unknown")


def test_job_classification_cases():
    # 정상
    assert owners.classify_job_payload(
        {"kind": "youtube", "platform": "youtube", "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ", "filename": None},
        "youtube",
    ) == owners.RowDecision("youtube", "ok")

    # 옛 형식: 플랫폼 칸만 chzzk
    assert owners.classify_job_payload(
        {"kind": "cime_vod", "platform": "cime", "url": "https://ci.me/@demo/vods/12", "filename": None},
        "chzzk",
    ) == owners.RowDecision("cime", "stale")

    # kind와 platform 어긋남
    assert owners.classify_job_payload(
        {"kind": "video", "platform": "youtube", "url": "https://chzzk.naver.com/video/123"},
        "chzzk",
    ) == owners.RowDecision("chzzk", "conflict")

    # kind와 url 호스트 어긋남
    assert owners.classify_job_payload(
        {"kind": "cime_clip", "platform": "cime", "url": "https://youtu.be/aqz-KE-bpKQ"},
        "cime",
    ) == owners.RowDecision("cime", "conflict")

    # 모르는 kind는 platform이 chzzk여도 덮어쓰지 않고 unknown
    assert owners.classify_job_payload(
        {"kind": "soop_vod", "platform": "chzzk", "url": "https://chzzk.naver.com/video/1"},
        "chzzk",
    ) == owners.RowDecision(None, "unknown")

    # kind가 비어 있는 아주 옛 줄은 약한 근거로 판정
    assert owners.classify_job_payload(
        {"platform": "chzzk", "url": "https://chzzk.naver.com/video/1"},
        "chzzk",
    ) == owners.RowDecision("chzzk", "ok")

    # 깨진 payload
    assert owners.classify_job_payload(None, "chzzk") == owners.RowDecision(None, "unknown")


def test_analysis_classification_cases():
    # 세 플랫폼이 섞인 분석(줄의 플랫폼 칸은 빈 값)
    mixed = {
        "_urls": [
            "https://chzzk.naver.com/video/101",
            "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
            "https://ci.me/@demo/vods/202",
        ],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/101"},
            {"kind": "youtube", "platform": "youtube", "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"},
            {"kind": "cime_vod", "platform": "cime", "url": "https://ci.me/@demo/vods/202"},
        ],
    }
    assert owners.classify_analysis_payload(mixed, "") == owners.RowDecision(
        platform=None, verdict="mixed", platforms=("chzzk", "cime", "youtube")
    )

    # 끝나지 않은 분석(items 없음, _urls만 있음)
    unfinished = {"_urls": ["https://ci.me/clips/99"], "items": []}
    assert owners.classify_analysis_payload(unfinished, "") == owners.RowDecision(
        platform="cime", verdict="stale", platforms=("cime",)
    )
    assert owners.classify_analysis_payload(unfinished, "cime") == owners.RowDecision(
        platform="cime", verdict="ok", platforms=("cime",)
    )

    # 분석 줄의 플랫폼 칸은 다른 플랫폼이어도 멈추지 않고 stale로 본다
    only_yt = {"_urls": ["https://youtu.be/aqz-KE-bpKQ"], "items": [{"kind": "youtube", "platform": "youtube", "url": "https://youtu.be/aqz-KE-bpKQ"}]}
    assert owners.classify_analysis_payload(only_yt, "cime") == owners.RowDecision(
        platform="youtube", verdict="stale", platforms=("youtube",)
    )

    # 항목도 주소도 없음
    assert owners.classify_analysis_payload({"_urls": [], "items": []}, "") == owners.RowDecision(None, "unknown")

    # 주소 해석에 실패한 항목(세 칸이 모두 빔)은 근거가 없으므로 처음 넣은 주소의 호스트로 가린다
    empty = {"url": "", "platform": "", "kind": "", "error_code": "invalid_url"}
    failed_item = {"_urls": ["https://chzzk.naver.com/video/1"], "items": [empty]}
    assert owners.classify_analysis_payload(failed_item, "") == owners.RowDecision("chzzk", "stale", ("chzzk",))
    # 실패 항목과 성공 항목이 섞이면 성공 항목과 처음 넣은 주소를 함께 본다
    partly = {
        "_urls": ["https://chzzk.naver.com/video/1", "https://youtu.be/aqz-KE-bpKQ"],
        "items": [{"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/1"}, empty],
    }
    assert owners.classify_analysis_payload(partly, "") == owners.RowDecision(None, "mixed", ("chzzk", "youtube"))
    # 실패 항목뿐이고 처음 넣은 주소도 없거나 모르는 호스트면 모름(멈춤)
    assert owners.classify_analysis_payload({"_urls": [], "items": [empty]}, "") == owners.RowDecision(None, "unknown")
    assert owners.classify_analysis_payload({"_urls": ["https://example.com/v/1"], "items": [empty]}, "") == owners.RowDecision(
        None, "unknown"
    )

    # 항목의 kind와 platform 어긋남
    conflict_item = {"_urls": ["https://ci.me/@a/vods/1"], "items": [{"url": "https://ci.me/@a/vods/1", "platform": "youtube", "kind": "cime_vod"}]}
    assert owners.classify_analysis_payload(conflict_item, "") == owners.RowDecision("cime", "conflict", ("cime",))


def test_analysis_checks_urls_alongside_items():
    """items가 정상이어도 _urls에만 남은 다른 플랫폼·모르는 호스트 주소를 함께 본다."""
    extra_plat = {
        "_urls": [
            "https://chzzk.naver.com/video/101",
            "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
            "https://ci.me/@demo/vods/202",
        ],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/101"},
            {"kind": "youtube", "platform": "youtube", "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"},
        ],
    }
    assert owners.classify_analysis_payload(extra_plat, "") == owners.RowDecision(
        platform=None, verdict="mixed", platforms=("chzzk", "cime", "youtube")
    )

    unknown_extra_url = {
        "_urls": ["https://chzzk.naver.com/video/101", "https://example.org/mystery"],
        "items": [{"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/101"}],
    }
    assert owners.classify_analysis_payload(unknown_extra_url, "") == owners.RowDecision(
        platform="chzzk", verdict="unknown", platforms=("chzzk",)
    )


def test_request_and_duplicate_download_rules():
    job_owners = {"j1": "chzzk", "j2": "youtube", "j3": "cime", "bad": None}
    dec, gone = owners.classify_request_row(["j1", "j2", "j3"], {"items": []}, job_owners)
    assert dec == owners.RowDecision(None, "mixed", ("chzzk", "cime", "youtube"))
    assert gone == 0

    # 작업이 사라졌으면 본문 항목의 주소로 판정
    dec, gone = owners.classify_request_row(["missing"], {"items": [{"url": "https://ci.me/clips/77"}]}, job_owners)
    assert dec == owners.RowDecision("cime", "ok", ("cime",))
    assert gone == 1

    # 작업도 없고 주소도 모름
    dec, gone = owners.classify_request_row(["missing"], {"items": [{"url": "https://example.org/x"}]}, job_owners)
    assert dec == owners.RowDecision(None, "unknown")
    assert gone == 1


def test_request_checks_body_items_alongside_ids():
    """ids가 한 플랫폼이어도 body.items에 남은 다른 플랫폼·모르는 호스트 항목을 함께 본다."""
    job_owners = {"j1": "chzzk", "j2": "youtube"}
    pruned_mixed = {
        "items": [
            {"url": "https://chzzk.naver.com/video/111"},
            {"url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"},
        ]
    }
    dec, gone = owners.classify_request_row(["j2"], pruned_mixed, job_owners)
    assert dec == owners.RowDecision(None, "mixed", ("chzzk", "youtube"))
    assert gone == 0

    unknown_item = {"items": [{"url": "https://chzzk.naver.com/video/111"}, {"url": "https://example.org/x"}]}
    dec, gone = owners.classify_request_row(["j1"], unknown_item, job_owners)
    assert dec.verdict == "unknown"
    assert gone == 0

    # 받은 기록 겹침: 기본값 줄 + 실제 값 줄 = merge
    assert owners.judge_download_duplicate_group([
        ("chzzk", owners.RowDecision("youtube", "stale")),
        ("youtube", owners.RowDecision("youtube", "ok")),
    ]) == "merge"

    # 기본값 줄 둘 = stop
    assert owners.judge_download_duplicate_group([
        ("chzzk", owners.RowDecision("youtube", "stale")),
        ("", owners.RowDecision("youtube", "stale")),
    ]) == "stop"

    # 멈춤 판정 포함 = stop
    assert owners.judge_download_duplicate_group([
        ("cime", owners.RowDecision("youtube", "conflict")),
        ("youtube", owners.RowDecision("youtube", "ok")),
    ]) == "stop"


def test_classify_downloads_db_full_scenario():
    db = _make_downloads_db()
    # 정상 + 옛 형식 + 겹침(merge) + 모르는 열쇠
    db.executemany(
        "INSERT INTO downloads(video,quality,title,filename,completed_at,platform) VALUES(?,?,?,?,?,?)",
        [
            ("111", "1080p", "t1", "f1.mp4", "2026-12-25T00:00:00+00:00", "chzzk"),
            ("clip:abc", "720p", "t2", "f2.mp4", "2026-12-25T00:00:00+00:00", "chzzk"),
            ("youtube:aqz-KE-bpKQ", "1080p", "t3", "f3.mp4", "2026-12-25T00:00:00+00:00", "chzzk"),  # 옛 칸
            ("youtube:aqz-KE-bpKQ", "1080p", "t3", "f3.mp4", "2026-12-25T00:00:00+00:00", "youtube"),  # 실제 값(합침)
            ("cime:vod:123", "1080p", "t4", "f4.mp4", "2026-12-25T00:00:00+00:00", "chzzk"),  # 옛 칸
            ("cime:clip:456", "clip", "t5", "f5.mp4", "2026-12-25T00:00:00+00:00", "cime"),
            ("soop:999", "1080p", "t6", "f6.mp4", "2026-12-25T00:00:00+00:00", "chzzk"),  # 모름
        ],
    )
    # 작업: 취소/실패/멈춤/중단(filename=None), 어긋남 1건
    jobs = [
        ("jc", "cancelled", "chzzk", {"id": "jc", "kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/111", "filename": None, "_download_root": "/r"}),
        ("jf", "failed", "chzzk", {"id": "jf", "kind": "youtube", "platform": "youtube", "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ", "filename": None}),
        ("jp", "paused", "cime", {"id": "jp", "kind": "cime_vod", "platform": "cime", "url": "https://ci.me/@h/vods/123", "filename": None}),
        ("ji", "interrupted", "chzzk", {"id": "ji", "kind": "clip", "platform": "chzzk", "url": "https://chzzk.naver.com/clips/abc", "filename": None}),
        ("jb", "failed", "chzzk", {"id": "jb", "kind": "video", "platform": "youtube", "url": "https://chzzk.naver.com/video/222", "filename": None}),
    ]
    for jid, status, plat, payload in jobs:
        db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", (jid, "job", "admin", status, json.dumps(payload), plat))

    # 분석: 섞임 1, 항목 없음 1
    a_mixed = {
        "id": "am",
        "_urls": ["https://chzzk.naver.com/video/1", "https://youtu.be/aqz-KE-bpKQ", "https://ci.me/clips/1"],
        "items": [
            {"kind": "video", "platform": "chzzk", "url": "https://chzzk.naver.com/video/1"},
            {"kind": "youtube", "platform": "youtube", "url": "https://youtu.be/aqz-KE-bpKQ"},
            {"kind": "cime_clip", "platform": "cime", "url": "https://ci.me/clips/1"},
        ],
    }
    a_empty = {"id": "ae", "_urls": ["https://ci.me/@h/vods/5"], "items": []}
    db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", ("am", "analysis", "admin", "completed", json.dumps(a_mixed), ""))
    db.execute("INSERT INTO records(id,kind,owner,status,payload,platform) VALUES(?,?,?,?,?,?)", ("ae", "analysis", "admin", "running", json.dumps(a_empty), ""))

    # 요청: 섞임 1, 사라진 작업이지만 주소 있음 1
    db.execute("INSERT INTO requests(owner,key,body,ids) VALUES(?,?,?,?)", ("admin", "k1", json.dumps({"items": []}), json.dumps(["jc", "jf", "jp"])))
    db.execute("INSERT INTO requests(owner,key,body,ids) VALUES(?,?,?,?)", ("admin", "k2", json.dumps({"items": [{"url": "https://youtu.be/aqz-KE-bpKQ"}]}), json.dumps(["gone"])))

    # 로그: 정상 + 어긋난 작업(주인 미판정) + 사라진 작업(orphan)
    db.executemany(
        "INSERT INTO logs(job,at,level,message) VALUES(?,?,?,?)",
        [
            ("jc", "2026-12-25T00:00:00+00:00", "info", "m1"),
            ("jc", "2026-12-25T00:00:01+00:00", "info", "m2"),
            ("jb", "2026-12-25T00:00:02+00:00", "error", "m3"),
            ("orphan-job", "2026-12-25T00:00:03+00:00", "info", "m4"),
        ],
    )
    # 수집 목록·채널 표
    db.execute("INSERT INTO catalog_videos(channel,video,title,video_type,adult,platform) VALUES('c1','v1','t','VOD',0,'chzzk')")
    db.execute("INSERT INTO catalog_channels(channel,status,mode,platform) VALUES('c1','done','full','cime')")
    db.execute("INSERT INTO replay_channels(channel,name,added_at,platform) VALUES('c1','n','2026','chzzk')")
    db.execute("INSERT INTO replay_channels_removed(channel,removed_at,platform) VALUES('c2','2026','cime')")

    result = owners.classify_downloads_db(db)
    assert result.downloads_merge_pairs == 1
    assert result.downloads_merge_stop_pairs == 0
    assert result.tables["downloads"].by_verdict == {"ok": 4, "stale": 2, "unknown": 1}
    assert result.tables["records_job"].by_verdict == {"conflict": 1, "ok": 3, "stale": 1}
    assert result.tables["records_analysis"].by_verdict == {"mixed": 1, "stale": 1}
    assert result.tables["records_analysis"].mixed == 1
    assert result.tables["requests"].by_verdict == {"mixed": 1, "ok": 1}
    assert result.logs.total_rows == 4
    assert result.logs.by_platform_rows == {"chzzk": 2}
    assert result.logs.orphan_rows == 1
    assert result.logs.orphan_jobs == 1
    assert result.logs.unknown_owner_rows == 1
    assert result.logs.unknown_owner_jobs == 1
    assert result.stop_count == 2  # downloads unknown 1 + records_job conflict 1
    db.close()
