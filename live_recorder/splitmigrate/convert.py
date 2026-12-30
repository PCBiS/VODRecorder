"""옛 자료 폴더 사본을 플랫폼별 새 자료 폴더로 변환하고 대조한다.

원본 폴더는 읽기 전용(`mode=ro&immutable=1`, `PRAGMA query_only=ON`)으로만 열며 어떤 파일도 바꾸지 않는다.
원본을 쥔 프로세스가 있거나 복사할 SQLite DB에 정리되지 않은 내용이 남아 있으면 시작하지 않는다.
출력(글·`--json`·`splitmigrate.json`)에는 개수·표 이름·설정 키 이름·해시·범주·플랫폼 선택 여부만 담고
주소·제목·파일 이름·채널 이름·쿠키·토큰은 적지 않는다.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Sequence

from ..core import gate as gate_mod
from ..core import store as rec_store
from ..core.config import HUB_STORED_SETTING_TYPES, ConfigError, Settings
from .owners import (
    KNOWN_PLATFORMS,
    PLATFORM_COLUMN_TABLES,
    PLATFORM_DATA_PATHS,
    PLATFORM_DEFAULT_ENABLED,
    STOP_VERDICTS,
    _judge_with_kind,
    classify_analysis_payload,
    classify_download_row,
    classify_job_payload,
    classify_platform_column,
    classify_request_row,
    is_known_platform,
    judge_download_duplicate_group,
    platform_by_url,
)
from .preview import (
    DOWNLOADS_REQUIRED_TABLES,
    DOWNLOADS_SCHEMA_VERSION,
    EXIT_OK,
    EXIT_STOP,
    EXIT_USAGE,
    RECORDER_PLATFORM_TABLES,
    RECORDER_SKIPPED_TABLES,
    RECORDER_SCHEMA_VERSION,
    UnsettledCopyError,
    _open_readonly,
    _table_names,
    format_text as format_preview_text,
    preview_all,
)
from .settings import EXTENSION_OWNERS, LEGACY_ENABLED_EXTENSIONS, classify_setting, setting_rule

EXIT_FAIL = 1
TOOL_VERSION = 1

# 다운로드 작업·분석·수집의 진행 중 상태(downloads/manager.py·catalog.py 기준)
# 작업은 TERMINAL이 아닌 상태(ACTIVE)만 멈추며, interrupted는 끝난 상태라 옮긴다
UNFINISHED_JOB_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "finalizing",
    "cancelling",
    "paused",
)
ACTIVE_ANALYSIS_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "finalizing",
    "cancelling",
    "paused",
)
ACTIVE_CATALOG_STATUSES: tuple[str, ...] = ("queued", "running")
MERGE_ACTIVE_STATUSES: tuple[str, ...] = rec_store.Store.MERGE_ACTIVE_STATUSES
# 옛 후처리 작업 목록의 자리와 끝난 상태(postproc/client.py의 DONE). 확장을 부르지 않고 값을 고정한다.
# 앱의 정의와 같은지는 시험이 대조한다
POSTPROC_JOBS_REL = "ext/reencode/jobs.json"
POSTPROC_DONE_STATES: tuple[str, ...] = ("done", "failed", "canceled")

HUB_SECRET_FILES: frozenset[str] = frozenset({"account.json", "setup-code", "api-keys.json", "telegram.json"})
SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
_SQLITE_MAGIC = b"SQLite format 3\x00"
# 내용이 남았는지 보는 옆 파일과 그 머리(WAL은 두 가지 바이트 순서, 롤백 저널은 한 가지)
_SQLITE_SIDECAR_MAGICS: dict[str, tuple[bytes, ...]] = {
    "-wal": (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"),
    "-journal": (b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7",),
}



class dl_layout:
    """다운로드 저장소의 자리와 2판 표 정의. 이전 도구는 확장을 이름으로 부르지 않으므로 값을 여기에 고정한다.
    이 도구는 2판만 읽고 2판만 만든다. 앱의 정의와 같은지는 시험이 대조한다."""

    STATE_DIR, DB_NAME, LOCK_NAME = "replay", "replay.sqlite3", "manager.lock"  # 역할 없는 실행의 자리
    INSTANCE_DB_NAME = "downloads.sqlite3"  # 플랫폼 역할의 자리
    TABLES: dict[str, str] = {
        "records": (
            "id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL,"
            " platform TEXT NOT NULL DEFAULT 'chzzk'"),
        "downloads": (
            "video TEXT NOT NULL, quality TEXT NOT NULL, title TEXT NOT NULL, filename TEXT NOT NULL, completed_at TEXT NOT NULL,"
            " platform TEXT NOT NULL DEFAULT 'chzzk', PRIMARY KEY(platform,video,quality)"),
        "catalog_videos": (
            "channel TEXT NOT NULL, video TEXT NOT NULL, title TEXT NOT NULL, video_type TEXT NOT NULL,"
            " publish_date TEXT, month TEXT, duration INTEGER, adult INTEGER NOT NULL, thumbnail TEXT,"
            " seen INTEGER NOT NULL DEFAULT 0, platform TEXT NOT NULL DEFAULT 'chzzk', PRIMARY KEY(platform,channel,video)"),
        "catalog_channels": (
            "channel TEXT NOT NULL, status TEXT NOT NULL, mode TEXT NOT NULL, run INTEGER NOT NULL DEFAULT 0,"
            " pages_done INTEGER NOT NULL DEFAULT 0, total_pages INTEGER, fetched INTEGER NOT NULL DEFAULT 0,"
            " error TEXT, started_at TEXT, finished_at TEXT, checked_at TEXT, full_at TEXT,"
            " platform TEXT NOT NULL DEFAULT 'chzzk', PRIMARY KEY(platform,channel)"),
        "replay_channels": (
            "channel TEXT NOT NULL, name TEXT NOT NULL, added_at TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'chzzk',"
            " PRIMARY KEY(platform,channel)"),
        "replay_channels_removed": (
            "channel TEXT NOT NULL, removed_at TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'chzzk',"
            " PRIMARY KEY(platform,channel)"),
    }


LEGACY_REPLAY_DIR_KEY = "ext:downloads:replay_dir"
LEGACY_REPLAY_DIR_TARGET_KEY = "ext:downloads:replay_legacy_dir"
LEGACY_REPLAY_DIR_DEFAULT = "replay"
EXT_ENABLED_KEY = "ext:enabled"
WINDOW_RULES_KEY = "ext:downloads:replay_window_rules"
CHECK_INTERVAL_KEY = "check_interval"
MANIFEST_NAME = "splitmigrate.json"
UNCLAIMED_JSON_NAME = "unclaimed.json"
PLATFORM_LINK_NAME = "link.json"
HUB_SETTINGS_SEED_REL = "hub/settings-seed.json"
HUB_SETTINGS_SEED_TYPES = HUB_STORED_SETTING_TYPES

OLD_SCHEMA_HINT = "사본을 한 프로세스 실행(web --role all)으로 한 번 열어 형식을 올린 뒤 다시 돌리십시오"
_SAFE_NAME_RE = re.compile(r"[a-z0-9_]{1,40}\Z")
# 원본을 쥔 프로세스가 있는지 보는 잠금 파일(역할 없는 실행의 자리). 앱의 정의와 같은지는 시험이 대조한다
SOURCE_LOCK_FILES: tuple[str, ...] = ("instance.lock", f"{dl_layout.STATE_DIR}/{dl_layout.LOCK_NAME}")
_COOKIE_FILE_RE = re.compile(r"([a-z0-9_]{1,20})-cookies\.json\Z")


class StopError(Exception):
    """변환을 시작하거나 끝낼 수 없는 멈춤 사유."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


class UsageError(Exception):
    """인자·경로가 잘못되어 작업을 시작하지 못함."""


class SourceBusyError(UnsettledCopyError):
    """원본 자료 폴더를 쥔 프로세스가 있어 읽는 동안 바뀔 수 있음."""


class UnreadableError(UsageError):
    """폴더 목록이나 항목 상태를 읽지 못해 빠진 것이 없다고 할 수 없음."""


@dataclass(frozen=True)
class FileAction:
    """원본 파일 하나가 갈 곳."""

    src: Path
    rel_src: str
    dst_rel: str
    bucket: str  # platform_cookies | hub_secrets | platform_ext | hub_ext | platform_data | unclaimed
    unclaimed_category: str | None = None


@dataclass
class SettingsPlan:
    per_platform: dict[str, dict[str, str]]
    unclaimed_json: dict[str, Any]
    hub_settings_seed: dict[str, Any]
    by_key: dict[str, list[str]]
    hub_keys_for_p3: list[str]
    replicated_keys: list[str]
    split_keys: list[str]
    extension_owner_keys: list[str]
    special_keys: list[str]
    legacy_keys_mapped: list[str]
    unknown_extensions: list[str]
    nontarget_extensions: list[str]
    unclaimed_settings_keys: list[str]
    replay_legacy_dir_defaulted: bool


@dataclass
class DownloadsPlan:
    per_platform: dict[str, dict[str, list[tuple[Any, ...]]]]
    table_columns: dict[str, list[str]]
    logs_seq: dict[str, int]
    merged_download_pairs: int
    merged_download_losers: int
    split_analysis_rows: int
    split_request_rows: int
    orphan_log_rows: int
    orphan_log_jobs: int
    dropped_gone_request_ids: int


@dataclass
class RecorderPlan:
    meta_rows: list[tuple[str, str]]
    per_platform: dict[str, dict[str, list[tuple[Any, ...]]]]
    table_columns: dict[str, list[str]]
    sequences: dict[str, int]


@dataclass
class FilePlan:
    actions: list[FileAction] = field(default_factory=list)
    copied_counts: dict[str, int] = field(default_factory=dict)
    unclaimed_counts: dict[str, int] = field(default_factory=dict)
    skipped_items: list[str] = field(default_factory=list)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_ext_name(value: object) -> str:
    if isinstance(value, str) and _SAFE_NAME_RE.fullmatch(value):
        return value
    return "<invalid>"


def _paths_overlap(a: Path, b: Path) -> bool:
    for pa, pb in (
        (Path(os.path.abspath(a)), Path(os.path.abspath(b))),
        (Path(os.path.realpath(a)), Path(os.path.realpath(b))),
    ):
        if pa == pb or pa in pb.parents or pb in pa.parents:
            return True
    return False


def _resolve_out_path(out: str | Path) -> Path:
    """출력 경로 자체 링크와 상위 경로의 끊어진·순환·파일 링크를 거부하고 실제 경로를 돌려준다."""
    abs_out = Path(os.path.abspath(out))
    if abs_out.is_symlink():
        raise UsageError("출력 경로가 심볼릭 링크입니다")
    tail: list[str] = []
    cur = abs_out.parent
    while True:
        if cur.is_symlink():
            try:
                resolved_cur = Path(os.path.realpath(cur, strict=True))
            except OSError as exc:
                raise UsageError("출력 경로의 상위에 풀 수 없는 심볼릭 링크가 있습니다") from exc
            if not resolved_cur.is_dir():
                raise UsageError("출력 경로의 상위 경로가 폴더가 아닙니다")
            return resolved_cur.joinpath(*reversed(tail), abs_out.name)
        if cur.exists():
            try:
                resolved_cur = Path(os.path.realpath(cur, strict=True))
            except OSError as exc:
                raise UsageError("출력 경로의 상위를 실제 경로로 풀 수 없습니다") from exc
            if not resolved_cur.is_dir():
                raise UsageError("출력 경로의 상위 경로가 폴더가 아닙니다")
            return resolved_cur.joinpath(*reversed(tail), abs_out.name)
        if cur.parent == cur:
            break
        tail.append(cur.name)
        cur = cur.parent
    return Path(os.path.realpath(abs_out))


def _unreadable(root: Path, path: Path | str, exc: OSError, label: str) -> UnreadableError:
    """읽지 못한 자리를 알리는 오류. 파일 이름 대신 자리와 오류 종류만 적는다."""
    try:
        rel = Path(path).relative_to(root).as_posix()
    except ValueError:
        rel = "."
    place = "맨 위" if rel == "." else _unsettled_place(f"{rel}/-")
    return UnreadableError(
        f"{label} 폴더에 읽지 못한 자리가 있습니다(자리: {place}, {type(exc).__name__}). "
        "빠뜨리고 옮길 수 없으므로 멈춥니다. 이 계정이 폴더 전체를 읽을 수 있게 한 뒤 다시 하십시오"
    )


def _lstat(path: Path, root: Path, label: str = "원본") -> os.stat_result | None:
    """없으면 None이다. 없는 것이 아닌데 보지 못하면(접근 거부 등) 멈춘다.

    `Path.exists()`·`is_file()`은 파이썬 판에 따라 접근 거부도 "없음"으로 답하므로 있는지 볼 때는 이것을 쓴다.
    """
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise _unreadable(root, path, exc, label) from exc


def _is_regular(path: Path, root: Path, label: str = "원본") -> bool:
    st = _lstat(path, root, label)
    return st is not None and stat.S_ISREG(st.st_mode)


def _walk(root: Path, label: str) -> Any:
    """`os.walk`와 같되 목록을 읽지 못한 폴더를 건너뛰지 않고 멈춘다."""

    def _stop(exc: OSError) -> None:
        raise _unreadable(root, exc.filename or root, exc, label) from exc

    return os.walk(root, followlinks=False, onerror=_stop)


def _count_symlinks(root: Path, label: str = "원본") -> int:
    count = 0
    root_st = _lstat(root, root, label)
    if root_st is None:
        return 0
    if stat.S_ISLNK(root_st.st_mode):
        return 1
    for dirpath, dirnames, filenames in _walk(root, label):
        base = Path(dirpath)
        for name in list(dirnames):
            st = _lstat(base / name, root, label)
            if st is not None and stat.S_ISLNK(st.st_mode):
                count += 1
                dirnames.remove(name)
        for name in filenames:
            # 상태를 볼 수 없는 항목은 폴더인지 링크인지도 모른다. 없어진 것이 아니면 _lstat이 멈춘다
            st = _lstat(base / name, root, label)
            if st is not None and stat.S_ISLNK(st.st_mode):
                count += 1
    return count


def _source_db_paths(source: Path) -> tuple[Path, Path]:
    return source / "recorder.sqlite3", source / dl_layout.STATE_DIR / dl_layout.DB_NAME


def _has_sqlite_sequence(db: sqlite3.Connection) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone()
        is not None
    )


def _schema_columns(sql_script: str) -> dict[str, list[str]]:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(sql_script)
        tables = sorted(_table_names(conn))
        return {t: [str(r[1]) for r in conn.execute(f"PRAGMA table_info({t})")] for t in tables}
    finally:
        conn.close()


def _recorder_schema_sql() -> str:
    return rec_store.SCHEMA


def _downloads_schema_sql() -> str:
    return (
        "".join(f"CREATE TABLE IF NOT EXISTS {name}({cols});" for name, cols in dl_layout.TABLES.items())
        + """
        CREATE INDEX IF NOT EXISTS records_queue ON records(kind,status);
        CREATE TABLE IF NOT EXISTS requests(
          owner TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL, ids TEXT NOT NULL,
          PRIMARY KEY(owner,key));
        CREATE TABLE IF NOT EXISTS logs(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
          at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS catalog_videos_month ON catalog_videos(platform,channel,month,publish_date);
        """
    )


def _check_extra_columns(
    db: sqlite3.Connection, expected_cols: dict[str, list[str]], label: str
) -> list[str]:
    stops: list[str] = []
    for table, exp in expected_cols.items():
        if table not in _table_names(db):
            continue
        actual = [str(r[1]) for r in db.execute(f"PRAGMA table_info({table})")]
        extra = [c for c in actual if c not in exp]
        if extra:
            stops.append(f"{label} {table} 표에 이 도구가 모르는 칸 {len(extra)}개가 있습니다")
    return stops


def _check_convert_stops(
    rec_db: sqlite3.Connection,
    dl_db: sqlite3.Connection | None,
    preview: dict[str, Any],
) -> list[str]:
    stops = list(preview["stop_reasons"])

    rec_info = preview["recorder"]
    dl_info = preview["downloads"]
    old_rec = not rec_info["schema_ok"] and (
        not isinstance(rec_info["schema_version"], int) or rec_info["schema_version"] < RECORDER_SCHEMA_VERSION
    )
    old_dl = bool(dl_info.get("present", True)) and not dl_info["schema_ok"] and (
        not isinstance(dl_info["schema_version"], int) or dl_info["schema_version"] < DOWNLOADS_SCHEMA_VERSION
    )
    # 높은 형식 판(도구가 모르는 미래 판)에는 업그레이드 안내를 붙이지 않는다
    if (isinstance(rec_info["schema_version"], int) and rec_info["schema_version"] > RECORDER_SCHEMA_VERSION):
        old_rec = False
    if (isinstance(dl_info["schema_version"], int) and dl_info["schema_version"] > DOWNLOADS_SCHEMA_VERSION):
        old_dl = False
    if old_rec or old_dl:
        stops.append(OLD_SCHEMA_HINT)

    if stops:
        return stops

    # 녹화 DB: 모르는 칸, 처리 전 제어 요청, 열린 세션, 진행 중 마무리, 진행 중 합치기
    stops.extend(_check_extra_columns(rec_db, _schema_columns(_recorder_schema_sql()), "녹화 DB"))
    pending_ctrl = int(rec_db.execute("SELECT count(*) FROM control WHERE done_at IS NULL").fetchone()[0])
    if pending_ctrl:
        stops.append(f"녹화 DB control 표에 처리 전 요청 {pending_ctrl}개가 있습니다. 옮기기 전에 모두 처리하십시오")

    open_sess = int(rec_db.execute("SELECT count(*) FROM sessions WHERE ended_at IS NULL").fetchone()[0])
    if open_sess:
        stops.append(f"녹화 DB sessions 표에 열려 있는 세션 {open_sess}개가 있습니다. 녹화를 끝낸 뒤 다시 돌리십시오")

    fin_sess = int(
        rec_db.execute(
            "SELECT count(*) FROM sessions WHERE ended_at IS NOT NULL AND finalize_status IN ('pending', 'running')"
        ).fetchone()[0]
    )
    if fin_sess:
        stops.append(f"녹화 DB sessions 표에 마무리 중인 세션 {fin_sess}개가 있습니다. 마무리를 끝낸 뒤 다시 돌리십시오")

    merge_marks = ",".join("?" for _ in MERGE_ACTIVE_STATUSES)
    active_merges = int(
        rec_db.execute(f"SELECT count(*) FROM merges WHERE status IN ({merge_marks})", MERGE_ACTIVE_STATUSES).fetchone()[0]
    )
    if active_merges:
        stops.append(f"녹화 DB merges 표에 진행 중인 합치기 {active_merges}개가 있습니다. 합치기를 끝낸 뒤 다시 돌리십시오")

    if dl_db is None:
        return stops

    # 다운로드 DB: 모르는 칸, 끝나지 않은 작업·분석·수집
    stops.extend(_check_extra_columns(dl_db, _schema_columns(_downloads_schema_sql()), "다운로드 DB"))
    job_marks = ",".join("?" for _ in UNFINISHED_JOB_STATUSES)
    unfinished_jobs = int(
        dl_db.execute(
            f"SELECT count(*) FROM records WHERE kind='job' AND status IN ({job_marks})",
            UNFINISHED_JOB_STATUSES,
        ).fetchone()[0]
    )
    if unfinished_jobs:
        stops.append(
            f"다운로드 DB에 끝나지 않은 작업 {unfinished_jobs}개가 있습니다. "
            "옮기기 전에 끝내거나 취소하십시오(옛 폴더는 옮긴 뒤 읽기 전용이라 이어받을 수 없습니다)"
        )

    an_marks = ",".join("?" for _ in ACTIVE_ANALYSIS_STATUSES)
    active_analyses = int(
        dl_db.execute(
            f"SELECT count(*) FROM records WHERE kind='analysis' AND status IN ({an_marks})",
            ACTIVE_ANALYSIS_STATUSES,
        ).fetchone()[0]
    )
    if active_analyses:
        stops.append(
            f"다운로드 DB에 진행 중인 분석 {active_analyses}개가 있습니다. "
            "옮기기 전에 끝내거나 취소하십시오"
        )

    cat_marks = ",".join("?" for _ in ACTIVE_CATALOG_STATUSES)
    active_catalogs = int(
        dl_db.execute(
            f"SELECT count(*) FROM catalog_channels WHERE status IN ({cat_marks})",
            ACTIVE_CATALOG_STATUSES,
        ).fetchone()[0]
    )
    if active_catalogs:
        stops.append(
            f"다운로드 DB에 진행 중인 목록 수집 {active_catalogs}개가 있습니다. "
            "옮기기 전에 끝내거나 취소하십시오"
        )

    return stops


def _check_postproc_stops(source: Path) -> list[str]:
    """옛 후처리 작업 목록에 끝나지 않은 작업이 있거나 목록을 해석할 수 없으면 멈춘다. 파일이 없으면 통과한다.

    옛 방식으로 넣은 작업은 예약과 주인 기록이 없어, 옮긴 뒤 작업기가 끝내도 새 허브가 결과를 제자리에 놓지 못한다.
    """
    path = source / POSTPROC_JOBS_REL
    if _lstat(path, source) is None:
        return []
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        saved = None
    if not isinstance(saved, list):
        return [
            f"후처리 작업 목록({POSTPROC_JOBS_REL})을 해석할 수 없습니다. "
            "끝나지 않은 작업이 없는지 알 수 없어 옮기지 않습니다"
        ]
    unfinished = sum(
        1 for job in saved if not isinstance(job, dict) or job.get("state") not in POSTPROC_DONE_STATES
    )
    if unfinished:
        return [
            f"후처리 작업 목록에 끝나지 않은 작업 {unfinished}개가 있습니다. 옮기기 전에 끝내거나 취소하십시오"
            "(옛 방식의 작업은 옮긴 뒤 작업기가 끝내도 결과를 제자리에 놓지 못합니다)"
        ]
    return []


def _safe_json_loads(raw: Any) -> tuple[bool, Any]:
    if not isinstance(raw, str):
        return False, None
    try:
        return True, json.loads(raw)
    except ValueError:
        return False, None


def _resolve_target_platforms(
    rec_db: sqlite3.Connection,
    dl_db: sqlite3.Connection | None,
    selected: set[str],
) -> list[str]:
    present: set[str] = set()
    for table in RECORDER_PLATFORM_TABLES:
        for (raw_plat,) in rec_db.execute(f"SELECT DISTINCT platform FROM {table}"):
            if is_known_platform(raw_plat):
                present.add(str(raw_plat))

    if dl_db is not None:
        # 다운로드 DB: 변환 후 주인 플랫폼 기준(섞인 분석·요청 포함)
        for (video, col_plat) in dl_db.execute("SELECT video, platform FROM downloads"):
            dec = classify_download_row(video, col_plat)
            if dec.platform is not None and dec.verdict not in STOP_VERDICTS:
                present.add(dec.platform)

        job_owners: dict[str, str | None] = {}
        for rec_id, rec_kind, col_plat, raw_payload in dl_db.execute(
            "SELECT id, kind, platform, payload FROM records"
        ):
            ok, payload = _safe_json_loads(raw_payload)
            if not ok:
                continue
            if rec_kind == "job":
                dec = classify_job_payload(payload, col_plat)
                owner = dec.platform if dec.verdict not in STOP_VERDICTS else None
                job_owners[str(rec_id)] = owner
                if owner is not None:
                    present.add(owner)
            elif rec_kind == "analysis":
                dec = classify_analysis_payload(payload, col_plat)
                if dec.verdict == "mixed":
                    present.update(dec.platforms)
                elif dec.platform is not None and dec.verdict not in STOP_VERDICTS:
                    present.add(dec.platform)

        for raw_body, raw_ids in dl_db.execute("SELECT body, ids FROM requests"):
            ok_b, body = _safe_json_loads(raw_body)
            ok_i, ids = _safe_json_loads(raw_ids)
            if ok_b and ok_i:
                dec, _ = classify_request_row(ids, body, job_owners)
                if dec.verdict == "mixed":
                    present.update(dec.platforms)
                elif dec.platform is not None and dec.verdict not in STOP_VERDICTS:
                    present.add(dec.platform)

        for table in PLATFORM_COLUMN_TABLES:
            for (col_plat,) in dl_db.execute(f"SELECT DISTINCT platform FROM {table}"):
                dec = classify_platform_column(col_plat)
                if dec.platform is not None:
                    present.add(dec.platform)

    return [pid for pid in KNOWN_PLATFORMS if pid in present or pid in selected]


def _selected_platforms(rec_db: sqlite3.Connection) -> set[str]:
    """옛 선택 규칙으로 켜져 있던 플랫폼을 구한다."""
    settings_raw = dict(rec_db.execute(
        "SELECT key, value FROM settings WHERE key IN (?, ?)",
        (rec_store.PLATFORMS_ENABLED_KEY, rec_store.PLATFORMS_DISABLED_KEY),
    ))
    _, enabled = _safe_json_loads(settings_raw.get(rec_store.PLATFORMS_ENABLED_KEY))
    _, disabled = _safe_json_loads(settings_raw.get(rec_store.PLATFORMS_DISABLED_KEY))
    enabled_list = enabled if isinstance(enabled, list) else []
    disabled_list = disabled if isinstance(disabled, list) else []
    return {
        pid for pid in KNOWN_PLATFORMS
        if (pid not in disabled_list if PLATFORM_DEFAULT_ENABLED.get(pid, False) else pid in enabled_list)
    }


def _hub_settings_seed(effective: dict[str, str]) -> dict[str, Any]:
    seed: dict[str, Any] = {}
    for key, expected_type in HUB_SETTINGS_SEED_TYPES.items():
        if key not in effective:
            continue
        ok, value = _safe_json_loads(effective[key])
        if not ok or type(value) is not expected_type:
            raise StopError([f"설정 {key} 형식을 읽지 못했습니다"])
        try:
            Settings.validate(key, value)
        except ConfigError:
            raise StopError([f"설정 {key} 형식을 읽지 못했습니다"]) from None
        seed[key] = value
    return seed


def _plan_settings(rec_db: sqlite3.Connection, targets: Sequence[str]) -> SettingsPlan:
    raw: dict[str, str] = {
        str(k): str(v) for k, v in rec_db.execute("SELECT key, value FROM settings ORDER BY key")
    }
    effective: dict[str, str] = {}
    legacy_mapped: list[str] = []
    for key, val in raw.items():
        rule = setting_rule(key)
        if rule.category != "legacy":
            effective[key] = val

    for key in sorted(raw):
        rule = setting_rule(key)
        if rule.category != "legacy":
            continue
        legacy_mapped.append(key)
        target = rule.target
        if target is None or target in effective:
            continue
        if key == "replay_enabled":
            ok, parsed = _safe_json_loads(raw[key])
            if not ok or not isinstance(parsed, bool):
                raise StopError(["설정 replay_enabled 값이 참/거짓이 아닙니다"])
            effective[target] = _canonical(list(LEGACY_ENABLED_EXTENSIONS[key]) if parsed else [])
        else:
            effective[target] = raw[key]

    per_platform: dict[str, dict[str, str]] = {p: {} for p in targets}
    by_key: dict[str, list[str]] = {}
    hub_keys: list[str] = []
    replicated_keys: list[str] = []
    split_keys: list[str] = []
    ext_owner_keys: list[str] = []
    special_keys: list[str] = []
    unknown_exts: list[str] = []
    nontarget_exts: list[str] = []
    unclaimed_settings: dict[str, Any] = {}

    def _add_dest(key: str, dest: str) -> None:
        lst = by_key.setdefault(key, [])
        if dest not in lst:
            lst.append(dest)

    # platform:gate와 check_interval은 함께 계산한다
    gate_raw = effective.get(rec_store.GATE_KEY)
    gate_dict: dict[str, Any] = {}
    if gate_raw is not None:
        ok, parsed = _safe_json_loads(gate_raw)
        if not ok or not isinstance(parsed, dict):
            raise StopError(["설정 platform:gate 형식을 읽지 못했습니다"])
        gate_dict = parsed

    check_raw = effective.get(CHECK_INTERVAL_KEY)
    check_val: int | float | None = None
    if check_raw is not None:
        _, parsed = _safe_json_loads(check_raw)
        try:
            gate_mod.validate_scan(parsed)
        except (ValueError, OverflowError):
            check_val = gate_mod.DEFAULT_SCAN
        else:
            check_val = parsed

    for key in sorted(effective):
        if key in (rec_store.GATE_KEY, CHECK_INTERVAL_KEY, LEGACY_REPLAY_DIR_KEY, LEGACY_REPLAY_DIR_TARGET_KEY):
            continue
        # 새 설치에서 다시 동의하기 전에는 켜지 않는다.
        val = "0" if key in ("past_fill_seconds", "past_start_hours") else effective[key]
        rule = setting_rule(key)

        if rule.category == "hub":
            hub_keys.append(key)
            for p in targets:
                per_platform[p][key] = val
                _add_dest(key, p)
        elif rule.category == "replicate":
            replicated_keys.append(key)
            for p in targets:
                per_platform[p][key] = val
                _add_dest(key, p)
        elif key == WINDOW_RULES_KEY:
            split_keys.append(key)
            ok, parsed = _safe_json_loads(val)
            if not ok or not isinstance(parsed, list):
                raise StopError(["설정 ext:downloads:replay_window_rules 형식을 읽지 못했습니다"])
            # 모든 항목의 꼴과 대상 플랫폼을 먼저 검사해 조용한 누락을 막는다
            classified_rules: list[tuple[dict[str, Any], str | None]] = []
            for item in parsed:
                if not isinstance(item, dict):
                    raise StopError(["시간대 규칙에 객체가 아닌 항목이 있습니다"])
                target = item.get("target")
                if not target:
                    classified_rules.append((item, None))
                elif isinstance(target, str) and ":" in target:
                    t_plat, t_channel = target.split(":", 1)
                    if not is_known_platform(t_plat) or not t_channel:
                        raise StopError(["시간대 규칙에 대상을 알 수 없는 항목이 있습니다"])
                    classified_rules.append((item, t_plat))
                else:
                    raise StopError(["시간대 규칙에 대상을 알 수 없는 항목이 있습니다"])
            unclaimed_rules: list[Any] = []
            for p in targets:
                p_rules = [item for item, t_plat in classified_rules if t_plat is None or t_plat == p]
                per_platform[p][key] = _canonical(p_rules)
                _add_dest(key, p)
            for item, rule_plat in classified_rules:
                if rule_plat is not None and rule_plat not in targets:
                    unclaimed_rules.append(item)
            if unclaimed_rules:
                unclaimed_settings[key] = unclaimed_rules
                _add_dest(key, "hub_unclaimed")
        elif key == EXT_ENABLED_KEY:
            ext_owner_keys.append(key)
            ok, parsed = _safe_json_loads(val)
            if not ok or not isinstance(parsed, list):
                raise StopError(["설정 ext:enabled 형식을 읽지 못했습니다"])
            for p in targets:
                p_exts = [
                    item
                    for item in parsed
                    if isinstance(item, str) and EXTENSION_OWNERS.get(item) in (p, "downloads", "hub")
                ]
                per_platform[p][key] = _canonical(p_exts)
                _add_dest(key, p)
            seen_u: set[str] = set()
            seen_nt: set[str] = set()
            for item in parsed:
                if not isinstance(item, str):
                    unknown_exts.append("<non-string>")
                    continue
                owner = EXTENSION_OWNERS.get(item)
                if owner is None:
                    if item not in seen_u:
                        seen_u.add(item)
                        unknown_exts.append(item)
                elif owner in KNOWN_PLATFORMS and owner not in targets:
                    if item not in seen_nt:
                        seen_nt.add(item)
                        nontarget_exts.append(item)
            if unknown_exts or nontarget_exts:
                _add_dest(key, "hub_unclaimed")
        elif rule.category == "extension_owner":
            ext_owner_keys.append(key)
            owner = rule.owner
            if owner is not None and owner in targets:
                per_platform[owner][key] = val
                _add_dest(key, owner)
            else:
                ok, parsed = _safe_json_loads(val)
                unclaimed_settings[key] = parsed if ok else val
                _add_dest(key, "hub_unclaimed")
        elif key in (rec_store.PLATFORMS_ENABLED_KEY, rec_store.PLATFORMS_DISABLED_KEY):
            special_keys.append(key)
            ok, parsed = _safe_json_loads(val)
            if not ok or not isinstance(parsed, list):
                raise StopError([f"설정 {key} 형식을 읽지 못했습니다"])
            for p in targets:
                per_platform[p][key] = _canonical([x for x in parsed if x == p])
                _add_dest(key, p)
            leftover = [x for x in parsed if not isinstance(x, str) or x not in targets]
            if leftover:
                unclaimed_settings[key] = leftover
                _add_dest(key, "hub_unclaimed")
        else:
            raise StopError([f"처리 규칙이 없는 설정 키가 있습니다: {key}"])

    # check_interval
    if check_raw is not None:
        special_keys.append(CHECK_INTERVAL_KEY)
        for p in targets:
            per_platform[p][CHECK_INTERVAL_KEY] = check_raw
            _add_dest(CHECK_INTERVAL_KEY, p)

    # platform:gate (check_interval 채우기 포함)
    if gate_raw is not None or check_val is not None:
        if gate_raw is not None:
            split_keys.append(rec_store.GATE_KEY)
        for p in targets:
            raw_entry = gate_dict.get(p)
            entry: dict[str, Any] = copy.deepcopy(raw_entry) if isinstance(raw_entry, dict) else {}
            scan = entry.get("scan")
            if check_val is not None and (not isinstance(scan, (int, float)) or isinstance(scan, bool)):
                entry["scan"] = check_val
            if entry:
                per_platform[p][rec_store.GATE_KEY] = _canonical({p: entry})
                _add_dest(rec_store.GATE_KEY, p)
        unclaimed_gate = {k: v for k, v in gate_dict.items() if k not in targets}
        if unclaimed_gate:
            unclaimed_settings[rec_store.GATE_KEY] = unclaimed_gate
            _add_dest(rec_store.GATE_KEY, "hub_unclaimed")

    # ext:downloads:replay_dir → 옮기지 않고 옛 값을 ext:downloads:replay_legacy_dir에 적는다
    defaulted = False
    if LEGACY_REPLAY_DIR_KEY in effective:
        special_keys.append(LEGACY_REPLAY_DIR_KEY)
        legacy_dir_raw = effective[LEGACY_REPLAY_DIR_KEY]
        _add_dest(LEGACY_REPLAY_DIR_KEY, f"mapped:{LEGACY_REPLAY_DIR_TARGET_KEY}")
    elif LEGACY_REPLAY_DIR_TARGET_KEY in effective:
        legacy_dir_raw = effective[LEGACY_REPLAY_DIR_TARGET_KEY]
    else:
        legacy_dir_raw = _canonical(LEGACY_REPLAY_DIR_DEFAULT)
        defaulted = True
    special_keys.append(LEGACY_REPLAY_DIR_TARGET_KEY)
    for p in targets:
        per_platform[p][LEGACY_REPLAY_DIR_TARGET_KEY] = legacy_dir_raw
        _add_dest(LEGACY_REPLAY_DIR_TARGET_KEY, p)

    unclaimed_json: dict[str, Any] = {}
    if unknown_exts or nontarget_exts or unclaimed_settings:
        unclaimed_json = {
            "nontarget_extensions": nontarget_exts,
            "settings": dict(sorted(unclaimed_settings.items())),
            "unknown_extensions": unknown_exts,
        }

    return SettingsPlan(
        per_platform=per_platform,
        unclaimed_json=unclaimed_json,
        hub_settings_seed=_hub_settings_seed(effective),
        by_key=dict(sorted(by_key.items())),
        hub_keys_for_p3=sorted(set(hub_keys)),
        replicated_keys=sorted(set(replicated_keys)),
        split_keys=sorted(set(split_keys)),
        extension_owner_keys=sorted(set(ext_owner_keys)),
        special_keys=sorted(set(special_keys)),
        legacy_keys_mapped=sorted(set(legacy_mapped)),
        unknown_extensions=[_safe_ext_name(x) for x in unknown_exts],
        nontarget_extensions=[_safe_ext_name(x) for x in nontarget_exts],
        unclaimed_settings_keys=sorted(unclaimed_settings),
        replay_legacy_dir_defaulted=defaulted,
    )


def _plan_recorder(rec_db: sqlite3.Connection, targets: Sequence[str]) -> RecorderPlan:
    meta_rows = [(str(k), str(v)) for k, v in rec_db.execute("SELECT key, value FROM meta ORDER BY key")]
    per_platform: dict[str, dict[str, list[tuple[Any, ...]]]] = {
        p: {t: [] for t in RECORDER_PLATFORM_TABLES} for p in targets
    }
    table_columns: dict[str, list[str]] = {}
    for table in RECORDER_PLATFORM_TABLES:
        cols = [str(r[1]) for r in rec_db.execute(f"PRAGMA table_info({table})")]
        table_columns[table] = cols
        plat_idx = cols.index("platform")
        order_col = "id" if "id" in cols else "platform, channel_id"
        col_sql = ", ".join(f'"{c}"' for c in cols)
        for row in rec_db.execute(f"SELECT {col_sql} FROM {table} ORDER BY {order_col}"):
            plat = str(row[plat_idx])
            if plat not in per_platform:
                raise StopError([f"녹화 DB {table} 표에 대상이 아닌 플랫폼 줄이 있습니다"])
            per_platform[plat][table].append(tuple(row))

    sequences: dict[str, int] = {}
    if _has_sqlite_sequence(rec_db):
        for name, seq in rec_db.execute("SELECT name, seq FROM sqlite_sequence"):
            if str(name) in ("sessions", "control", "merges") and isinstance(seq, int):
                sequences[str(name)] = seq

    return RecorderPlan(
        meta_rows=meta_rows,
        per_platform=per_platform,
        table_columns=table_columns,
        sequences=sequences,
    )


def _item_owner(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    if all(item.get(name) in (None, "") for name in ("kind", "platform", "url")):
        return None
    owner, verdict = _judge_with_kind(item.get("kind"), None, item.get("platform"), item.get("url"))
    if verdict in STOP_VERDICTS:
        return None
    return owner


def _split_analysis_payload(payload: dict[str, Any], platforms: Sequence[str]) -> dict[str, dict[str, Any]]:
    raw_items = payload.get("items")
    raw_urls = payload.get("_urls")
    items: list[Any] = raw_items if isinstance(raw_items, list) else []
    urls: list[Any] = raw_urls if isinstance(raw_urls, list) else []

    url_owners: list[str] = []
    item_by_url: dict[str, str] = {}
    item_owners: list[str | None] = []
    for item in items:
        owner = _item_owner(item)
        item_owners.append(owner)
        if owner is not None and isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
            item_by_url[item["url"]] = owner

    for url in urls:
        u_owner: str | None = item_by_url.get(url) if isinstance(url, str) else None
        if u_owner is None:
            u_owner = platform_by_url(url)
        if u_owner is None or u_owner not in platforms:
            raise StopError(["섞인 분석 줄에 주인 플랫폼을 가리지 못한 주소가 있습니다"])
        url_owners.append(u_owner)

    resolved_item_owners: list[str] = []
    for idx, owner in enumerate(item_owners):
        if owner is not None:
            if owner not in platforms:
                raise StopError(["섞인 분석 줄에 대상 밖 플랫폼 항목이 있습니다"])
            resolved_item_owners.append(owner)
            continue
        if len(items) == len(urls) and idx < len(url_owners):
            resolved_item_owners.append(url_owners[idx])
        else:
            raise StopError(["섞인 분석 줄의 실패 항목을 주소와 짝짓지 못했습니다"])

    auto = payload.get("_auto")
    out: dict[str, dict[str, Any]] = {}
    for plat in platforms:
        keep_url_idxs = [i for i, o in enumerate(url_owners) if o == plat]
        keep_items = [item for item, o in zip(items, resolved_item_owners) if o == plat]
        part = copy.deepcopy(payload)
        part["items"] = keep_items
        part["_urls"] = [urls[i] for i in keep_url_idxs]
        if isinstance(auto, dict):
            new_auto = copy.deepcopy(auto)
            for list_key in ("titles", "targets"):
                raw_list = auto.get(list_key)
                if isinstance(raw_list, list):
                    new_auto[list_key] = [raw_list[i] for i in keep_url_idxs if i < len(raw_list)]
            part["_auto"] = new_auto
        out[plat] = part
    return out


def _plan_downloads(dl_db: sqlite3.Connection, targets: Sequence[str]) -> DownloadsPlan:
    all_tables = ("downloads", "records", "requests", "logs") + PLATFORM_COLUMN_TABLES
    table_columns: dict[str, list[str]] = {
        t: [str(r[1]) for r in dl_db.execute(f"PRAGMA table_info({t})")] for t in all_tables
    }
    per_platform: dict[str, dict[str, list[tuple[Any, ...]]]] = {
        p: {t: [] for t in all_tables} for p in targets
    }

    # 1. downloads (겹친 줄 합치기, 옛 칸 고치기)
    dl_cols = table_columns["downloads"]
    dl_plat_idx = dl_cols.index("platform")
    dl_vid_idx = dl_cols.index("video")
    dl_qual_idx = dl_cols.index("quality")
    dl_col_sql = ", ".join(f'"{c}"' for c in dl_cols)
    groups: dict[tuple[str, str], list[tuple[tuple[Any, ...], str, Any]]] = {}
    for row in dl_db.execute(f"SELECT {dl_col_sql} FROM downloads ORDER BY video, quality, platform"):
        tup = tuple(row)
        dec = classify_download_row(tup[dl_vid_idx], tup[dl_plat_idx])
        if dec.verdict in STOP_VERDICTS or dec.platform is None:
            raise StopError(["다운로드 DB downloads 표에 판정하지 못한 줄이 있습니다"])
        groups.setdefault((str(tup[dl_vid_idx]), str(tup[dl_qual_idx])), []).append((tup, dec.platform, tup[dl_plat_idx]))

    merged_pairs = 0
    merged_losers = 0
    for key in sorted(groups):
        entries = groups[key]
        if len(entries) == 1:
            tup, owner, _ = entries[0]
            fixed = list(tup)
            fixed[dl_plat_idx] = owner
            per_platform[owner]["downloads"].append(tuple(fixed))
        else:
            check = judge_download_duplicate_group(
                [(col, classify_download_row(tup[dl_vid_idx], col)) for tup, _, col in entries]
            )
            if check != "merge":
                raise StopError(["다운로드 DB downloads 표에 합칠 수 없는 겹침 묶음이 있습니다"])
            chosen = next(tup for tup, owner, col in entries if col == owner)
            owner = entries[0][1]
            fixed = list(chosen)
            fixed[dl_plat_idx] = owner
            per_platform[owner]["downloads"].append(tuple(fixed))
            merged_pairs += 1
            merged_losers += len(entries) - 1

    # 2. records (job & analysis)
    rec_cols = table_columns["records"]
    rec_id_idx = rec_cols.index("id")
    rec_kind_idx = rec_cols.index("kind")
    rec_plat_idx = rec_cols.index("platform")
    rec_payload_idx = rec_cols.index("payload")
    rec_col_sql = ", ".join(f'"{c}"' for c in rec_cols)

    job_owners: dict[str, str] = {}
    job_url_owners: dict[str, str] = {}
    split_analysis_rows = 0
    # 앱은 작업 목록·분석 이력 정리·기동 때 받은 기록 채우기를 줄 순서(rowid)로 한다(downloads/manager.py).
    # 번호는 만든 순서와 무관하므로 원본의 줄 순서대로 읽어 그대로 넣는다. 나눈 줄도 플랫폼마다 제자리를 지킨다
    for row in dl_db.execute(f"SELECT {rec_col_sql} FROM records ORDER BY rowid"):
        tup = tuple(row)
        rec_id = str(tup[rec_id_idx])
        rec_kind = str(tup[rec_kind_idx])
        ok, payload = _safe_json_loads(tup[rec_payload_idx])
        if not ok or not isinstance(payload, dict):
            raise StopError(["다운로드 DB records 표에 읽을 수 없는 본문이 있습니다"])
        if rec_kind == "job":
            dec = classify_job_payload(payload, tup[rec_plat_idx])
            if dec.verdict in STOP_VERDICTS or dec.platform is None:
                raise StopError(["다운로드 DB records(job) 표에 판정하지 못한 줄이 있습니다"])
            job_owners[rec_id] = dec.platform
            url = payload.get("url")
            if isinstance(url, str) and url:
                job_url_owners[url] = dec.platform
            fixed = list(tup)
            fixed[rec_plat_idx] = dec.platform
            per_platform[dec.platform]["records"].append(tuple(fixed))
        elif rec_kind == "analysis":
            dec = classify_analysis_payload(payload, tup[rec_plat_idx])
            if dec.verdict in STOP_VERDICTS:
                raise StopError(["다운로드 DB records(analysis) 표에 판정하지 못한 줄이 있습니다"])
            if dec.verdict == "mixed":
                split_analysis_rows += 1
                parts = _split_analysis_payload(payload, dec.platforms)
                for plat in dec.platforms:
                    fixed = list(tup)
                    fixed[rec_plat_idx] = plat
                    fixed[rec_payload_idx] = _canonical(parts[plat])
                    per_platform[plat]["records"].append(tuple(fixed))
            else:
                assert dec.platform is not None
                fixed = list(tup)
                fixed[rec_plat_idx] = dec.platform
                per_platform[dec.platform]["records"].append(tuple(fixed))
        else:
            raise StopError(["다운로드 DB records 표에 모르는 kind가 있습니다"])

    # 3. requests
    req_cols = table_columns["requests"]
    req_body_idx = req_cols.index("body")
    req_ids_idx = req_cols.index("ids")
    req_col_sql = ", ".join(f'"{c}"' for c in req_cols)
    split_request_rows = 0
    dropped_gone_ids = 0
    for row in dl_db.execute(f"SELECT {req_col_sql} FROM requests ORDER BY owner, key"):
        tup = tuple(row)
        ok_b, body = _safe_json_loads(tup[req_body_idx])
        ok_i, ids = _safe_json_loads(tup[req_ids_idx])
        if not ok_b or not ok_i or not isinstance(body, dict) or not isinstance(ids, list):
            raise StopError(["다운로드 DB requests 표에 읽을 수 없는 줄이 있습니다"])
        dec, _ = classify_request_row(ids, body, job_owners)
        if dec.verdict in STOP_VERDICTS:
            raise StopError(["다운로드 DB requests 표에 판정하지 못한 줄이 있습니다"])
        if dec.verdict == "mixed":
            split_request_rows += 1
            dropped_gone_ids += sum(1 for jid in ids if not isinstance(jid, str) or jid not in job_owners)
            raw_items = body.get("items")
            items_by_plat: dict[str, list[Any]] = {plat: [] for plat in dec.platforms}
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, dict):
                        raise StopError(["섞인 요청 줄에 객체가 아닌 항목이 있습니다"])
                    url = item.get("url")
                    i_owner = job_url_owners.get(url) if isinstance(url, str) else None
                    if i_owner is None:
                        i_owner = platform_by_url(url)
                    if i_owner is None or i_owner not in items_by_plat or i_owner not in per_platform:
                        raise StopError(["섞인 요청 줄에 주인 플랫폼을 가리지 못하거나 대상 밖인 항목이 있습니다"])
                    items_by_plat[i_owner].append(item)
            elif raw_items is not None:
                raise StopError(["섞인 요청 줄의 items가 목록이 아닙니다"])
            for plat in dec.platforms:
                p_ids = [jid for jid in ids if isinstance(jid, str) and job_owners.get(jid) == plat]
                p_body = copy.deepcopy(body)
                if isinstance(raw_items, list):
                    p_body["items"] = items_by_plat[plat]
                fixed = list(tup)
                fixed[req_body_idx] = _canonical(p_body)
                fixed[req_ids_idx] = _canonical(p_ids)
                per_platform[plat]["requests"].append(tuple(fixed))
        else:
            assert dec.platform is not None
            kept_ids = [jid for jid in ids if isinstance(jid, str) and jid in job_owners]
            gone_here = len(ids) - len(kept_ids)
            dropped_gone_ids += gone_here
            if gone_here:
                fixed = list(tup)
                fixed[req_ids_idx] = _canonical(kept_ids)
                per_platform[dec.platform]["requests"].append(tuple(fixed))
            else:
                per_platform[dec.platform]["requests"].append(tup)

    # 4. logs (주인 작업을 따라가고 주인 없는 로그는 옮기지 않는다)
    log_cols = table_columns["logs"]
    log_job_idx = log_cols.index("job")
    log_col_sql = ", ".join(f'"{c}"' for c in log_cols)
    orphan_log_rows = 0
    orphan_log_job_ids: set[str] = set()
    for row in dl_db.execute(f"SELECT {log_col_sql} FROM logs ORDER BY seq"):
        tup = tuple(row)
        job_id = str(tup[log_job_idx])
        log_owner: str | None = job_owners.get(job_id)
        if log_owner is None:
            orphan_log_rows += 1
            orphan_log_job_ids.add(job_id)
            continue
        per_platform[log_owner]["logs"].append(tup)

    logs_seq: dict[str, int] = {}
    if _has_sqlite_sequence(dl_db):
        seq_row = dl_db.execute("SELECT seq FROM sqlite_sequence WHERE name='logs'").fetchone()
        if seq_row is not None and isinstance(seq_row[0], int):
            for plat in targets:
                logs_seq[plat] = seq_row[0]

    # 5. 수집 목록·채널 표(수집 목록은 게시 날짜가 같은 영상을 줄 순서로 보이므로 이것도 원본의 줄 순서대로 넣는다)
    for table in PLATFORM_COLUMN_TABLES:
        cols = table_columns[table]
        plat_idx = cols.index("platform")
        col_sql = ", ".join(f'"{c}"' for c in cols)
        for row in dl_db.execute(f"SELECT {col_sql} FROM {table} ORDER BY rowid"):
            tup = tuple(row)
            dec = classify_platform_column(tup[plat_idx])
            if dec.verdict in STOP_VERDICTS or dec.platform is None:
                raise StopError([f"다운로드 DB {table} 표에 판정하지 못한 줄이 있습니다"])
            per_platform[dec.platform][table].append(tup)

    return DownloadsPlan(
        per_platform=per_platform,
        table_columns=table_columns,
        logs_seq=logs_seq,
        merged_download_pairs=merged_pairs,
        merged_download_losers=merged_losers,
        split_analysis_rows=split_analysis_rows,
        split_request_rows=split_request_rows,
        orphan_log_rows=orphan_log_rows,
        orphan_log_jobs=len(orphan_log_job_ids),
        dropped_gone_request_ids=dropped_gone_ids,
    )


def _walk_files(root: Path, label: str = "원본") -> list[Path]:
    files: list[Path] = []
    if _lstat(root, root, label) is None:
        return files
    for dirpath, dirnames, filenames in _walk(root, label):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in filenames:
            files.append(base / name)
    return files


def _lock_held(path: Path) -> bool:
    """다른 프로세스가 이 잠금 파일을 `flock`으로 쥐고 있는지 본다.

    원본을 바꾸지 않도록 읽기 전용으로 열고 만들지 않는다. 파일이 없거나 쥔 프로세스가 없으면(남은 찌꺼기) 거짓이다.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _check_source_not_running(source: Path) -> None:
    """실행 중인 인스턴스나 다운로드 저장소가 쥔 원본은 읽는 동안 바뀌므로 시작하지 않는다."""
    held: list[str] = []
    for rel in SOURCE_LOCK_FILES:
        try:
            if _lock_held(source / rel):
                held.append(rel)
        except OSError as exc:
            # 열어 보지 못한 잠금은 쥔 프로세스가 없다고 할 수 없다
            raise _unreadable(source, source / rel, exc, "원본") from exc
    if held:
        raise SourceBusyError(
            f"원본 자료 폴더를 쓰는 프로세스가 있습니다(잠금이 잡혀 있음: {', '.join(held)}). "
            "녹화기를 멈춘 뒤 다시 하십시오"
        )


def _file_head(path: Path, size: int, root: Path) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(size)
    except OSError as exc:
        # 머리를 읽지 못한 파일을 "SQLite가 아님"으로 넘기지 않는다
        raise _unreadable(root, path, exc, "원본") from exc


def _unsettled_place(rel: str) -> str:
    """파일 이름 대신 찍을 자리. 확장 폴더는 이름이 안전한 꼴일 때만 밝힌다."""
    parts = rel.split("/")
    if parts[0] == "ext" and len(parts) >= 3:
        return f"ext/{parts[1]}" if _SAFE_NAME_RE.fullmatch(parts[1]) else "ext/<invalid>"
    return parts[0] if len(parts) > 1 and parts[0] in ("secrets", "vendor", "replay") else "기타"


def _check_unsettled_extra_dbs(source: Path, *, has_downloads_db: bool) -> None:
    """그대로 복사할 파일 가운데 SQLite DB 옆에 내용이 남은 `-wal`·`-journal`이 있으면 멈춘다.

    본체 두 DB는 `_open_readonly`가 따로 본다. 여기서는 확장 폴더처럼 도구가 열지 않고 옮기는 자리를 본다.
    SQLite인지는 본체의 머리나 옆 파일의 머리로만 가린다(확장 코드를 부르지 않는다). `-shm`은 다시 만들어지므로 보지 않는다.
    """
    skipped_exact = _skipped_exact_files(has_downloads_db=has_downloads_db)
    places: Counter[str] = Counter()
    for side in _walk_files(source):
        rel = side.relative_to(source).as_posix()
        if rel.split("/", 1)[0] == "logs" or rel in skipped_exact:
            continue
        for suffix, magics in _SQLITE_SIDECAR_MAGICS.items():
            if not side.name.endswith(suffix) or len(side.name) == len(suffix):
                continue
            side_st = _lstat(side, source)
            if side_st is None or side_st.st_size == 0:
                continue
            base = side.with_name(side.name[: -len(suffix)])
            is_sqlite = _file_head(side, 8, source).startswith(magics) or (
                _is_regular(base, source) and _file_head(base, len(_SQLITE_MAGIC), source) == _SQLITE_MAGIC
            )
            if is_sqlite:
                places[_unsettled_place(rel)] += 1
    if places:
        listed = ", ".join(f"{place} {count}개" for place, count in sorted(places.items()))
        raise UnsettledCopyError(
            f"정리되지 않은 DB가 원본에 있습니다(내용이 남은 -wal·-journal: {listed}). "
            "녹화기를 멈춘 뒤 다시 하십시오. 멈춘 뒤에도 남아 있으면 그 DB에 체크포인트(PRAGMA wal_checkpoint(TRUNCATE))를 "
            "돌려 정리해야 합니다(열었다 닫기만 해서는 정리되지 않습니다)"
        )


def _check_orphan_sidecars(source: Path, db_path: Path, label: str) -> None:
    """DB 본체 없이 내용이 남은 -wal·-journal 옆 파일이 있으면 불완전한 사본으로 거부한다."""
    if _lstat(db_path, source) is not None:
        return
    nonempty: list[str] = []
    for suffix in ("-wal", "-journal"):
        side = Path(f"{db_path}{suffix}")
        side_st = _lstat(side, source)
        if side_st is not None and stat.S_ISREG(side_st.st_mode) and side_st.st_size > 0:
            nonempty.append(side.name)
    if nonempty:
        raise UsageError(
            f"불완전한 사본입니다. {label} 본체({db_path.name}) 없이 "
            f"내용이 남은 옆 파일({', '.join(nonempty)})이 있습니다"
        )


def _skipped_exact_files(*, has_downloads_db: bool) -> set[str]:
    rec_db_name = "recorder.sqlite3"
    dl_db_rel = f"{dl_layout.STATE_DIR}/{dl_layout.DB_NAME}"
    dl_lock_rel = f"{dl_layout.STATE_DIR}/{dl_layout.LOCK_NAME}"
    skipped = {
        rec_db_name,
        *(f"{rec_db_name}{s}" for s in SIDECAR_SUFFIXES),
        "instance.lock",
        dl_lock_rel,
    }
    if has_downloads_db:
        skipped.add(dl_db_rel)
        skipped.update(f"{dl_db_rel}{s}" for s in SIDECAR_SUFFIXES)
    return skipped


def _plan_files(source: Path, targets: Sequence[str], *, has_downloads_db: bool = True) -> FilePlan:
    target_set = set(targets)
    actions: list[FileAction] = []
    copied_counts: Counter[str] = Counter()
    unclaimed_counts: Counter[str] = Counter()
    skipped: list[str] = []

    skipped_exact = _skipped_exact_files(has_downloads_db=has_downloads_db)

    for src_path in _walk_files(source):
        rel = src_path.relative_to(source).as_posix()
        parts = rel.split("/")

        # 로그 폴더와 잠금 파일, 변환한 DB 원본과 빈 sidecar는 복사하지 않는다
        if parts[0] == "logs":
            if "logs" not in skipped:
                skipped.append("logs")
            continue
        if rel in skipped_exact:
            if rel not in skipped:
                skipped.append(rel)
            continue

        # 비밀 파일
        matched_action: FileAction | None = None
        if parts[0] == "secrets" and len(parts) == 2:
            name = parts[1]
            cookie_match = _COOKIE_FILE_RE.fullmatch(name)
            if cookie_match and is_known_platform(cookie_match.group(1)):
                plat = cookie_match.group(1)
                if plat in target_set:
                    matched_action = FileAction(src_path, rel, f"{plat}/secrets/cookies.json", "platform_cookies")
                else:
                    matched_action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", "secrets")
            elif name in HUB_SECRET_FILES:
                matched_action = FileAction(src_path, rel, f"hub/secrets/{name}", "hub_secrets")
            else:
                matched_action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", "secrets")
        else:
            # 플랫폼별 고정 파일·폴더(owners.PLATFORM_DATA_PATHS)
            for prefix, owner_plat, is_dir, bucket in PLATFORM_DATA_PATHS:
                if not is_dir and rel == prefix:
                    if owner_plat in target_set:
                        matched_action = FileAction(src_path, rel, f"{owner_plat}/{rel}", bucket)
                    else:
                        matched_action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", "other")
                    break
                if is_dir and rel.startswith(prefix + "/"):
                    if owner_plat in target_set:
                        matched_action = FileAction(src_path, rel, f"{owner_plat}/{rel}", bucket)
                    else:
                        matched_action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", "vendor")
                    break

        if matched_action is not None:
            action = matched_action
        # 확장 자료 폴더
        elif parts[0] == "ext" and len(parts) >= 3:
            ext_name = parts[1]
            sub = "/".join(parts[2:])
            owner = EXTENSION_OWNERS.get(ext_name)
            if owner == "hub":
                action = FileAction(src_path, rel, f"hub/ext/{ext_name}/{sub}", "hub_ext")
            elif owner is not None and owner in target_set:
                action = FileAction(src_path, rel, f"{owner}/ext/{ext_name}/{sub}", "platform_ext")
            else:
                # 모르는 확장, 비대상 플랫폼 확장, 공용 downloads 폴더의 예기치 못한 파일은 보관한다
                action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", "ext")
        else:
            cat = parts[0] if parts[0] in ("secrets", "ext", "vendor", "replay") else "other"
            action = FileAction(src_path, rel, f"hub/unclaimed/{rel}", "unclaimed", cat)

        actions.append(action)
        copied_counts[action.bucket] += 1
        if action.unclaimed_category is not None:
            unclaimed_counts[action.unclaimed_category] += 1

    return FilePlan(
        actions=actions,
        copied_counts=dict(sorted(copied_counts.items())),
        unclaimed_counts=dict(sorted(unclaimed_counts.items())),
        skipped_items=sorted(skipped),
    )


def _mkdir_private_tracked(path: Path) -> list[Path]:
    """폴더를 0700으로 만들고 새로 만든 폴더 목록(깊은 순서)을 돌려준다. 실패하면 새로 만든 폴더를 지운다."""
    missing: list[Path] = []
    cur = path
    while not cur.exists() and not cur.is_symlink():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    created: list[Path] = []
    try:
        for d in reversed(missing):
            d.mkdir(mode=0o700)
            created.append(d)
            os.chmod(d, 0o700)
    except BaseException:
        for d in reversed(created):
            try:
                d.rmdir()
            except OSError:
                pass
        raise
    created.reverse()
    return created


def _mkdir_private(path: Path) -> None:
    _mkdir_private_tracked(path)


def _write_private_bytes(path: Path, data: bytes) -> None:
    _mkdir_private(path.parent)
    path.write_bytes(data)
    os.chmod(path, 0o600)


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _write_private_bytes(path, encoded.encode("utf-8"))


def _copy_private_file(src: Path, dst: Path) -> None:
    _mkdir_private(dst.parent)
    shutil.copyfile(src, dst, follow_symlinks=False)
    os.chmod(dst, 0o600)


def _set_sequence(conn: sqlite3.Connection, table: str, target_seq: int) -> None:
    cur_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
    if cur_row is None:
        conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES(?, ?)", (table, target_seq))
    elif int(cur_row[0]) < target_seq:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", (target_seq, table))


def _write_recorder_db(
    dst: Path,
    plat: str,
    rec_plan: RecorderPlan,
    settings_map: dict[str, str],
) -> None:
    _mkdir_private(dst.parent)
    conn = sqlite3.connect(dst)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.executescript(_recorder_schema_sql())
        with conn:
            conn.executemany("INSERT INTO meta(key, value) VALUES(?, ?)", rec_plan.meta_rows)
            for table in RECORDER_PLATFORM_TABLES:
                cols = rec_plan.table_columns[table]
                rows = rec_plan.per_platform[plat][table]
                if not rows:
                    continue
                col_sql = ", ".join(f'"{c}"' for c in cols)
                marks = ", ".join("?" for _ in cols)
                conn.executemany(f"INSERT INTO {table}({col_sql}) VALUES({marks})", rows)
            for table, seq in rec_plan.sequences.items():
                if table in ("sessions", "control", "merges") and seq > 0:
                    _set_sequence(conn, table, seq)
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?)",
                sorted(settings_map.items()),
            )
        check = conn.execute("PRAGMA integrity_check").fetchall()
        if check != [("ok",)]:
            raise RuntimeError(f"녹화 DB 무결성 검사에 실패했습니다: {plat}")
    finally:
        conn.close()
    os.chmod(dst, 0o600)


def _write_downloads_db(
    dst: Path,
    plat: str,
    dl_plan: DownloadsPlan,
) -> None:
    _mkdir_private(dst.parent)
    conn = sqlite3.connect(dst)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.executescript(_downloads_schema_sql())
        with conn:
            for table, rows in dl_plan.per_platform[plat].items():
                if not rows:
                    continue
                cols = dl_plan.table_columns[table]
                col_sql = ", ".join(f'"{c}"' for c in cols)
                marks = ", ".join("?" for _ in cols)
                conn.executemany(f"INSERT INTO {table}({col_sql}) VALUES({marks})", rows)
            if plat in dl_plan.logs_seq and dl_plan.logs_seq[plat] > 0:
                _set_sequence(conn, "logs", dl_plan.logs_seq[plat])
            conn.execute(f"PRAGMA user_version={DOWNLOADS_SCHEMA_VERSION}")
        check = conn.execute("PRAGMA integrity_check").fetchall()
        if check != [("ok",)]:
            raise RuntimeError(f"다운로드 DB 무결성 검사에 실패했습니다: {plat}")
    finally:
        conn.close()
    os.chmod(dst, 0o600)


def _build_manifest(
    source_hashes: dict[str, str | None],
    targets: Sequence[str],
    selected: set[str],
    rec_plan: RecorderPlan,
    dl_plan: DownloadsPlan | None,
    settings_plan: SettingsPlan,
    file_plan: FilePlan,
) -> dict[str, Any]:
    recorder_rows: dict[str, dict[str, int]] = {}
    for table in RECORDER_PLATFORM_TABLES:
        recorder_rows[table] = {p: len(rec_plan.per_platform[p][table]) for p in targets}
    recorder_rows["meta"] = {p: len(rec_plan.meta_rows) for p in targets}
    recorder_rows["settings"] = {p: len(settings_plan.per_platform[p]) for p in targets}

    downloads_rows: dict[str, dict[str, int]] = {}
    if dl_plan is not None:
        for table in ("downloads", "requests", "logs") + PLATFORM_COLUMN_TABLES:
            downloads_rows[table] = {p: len(dl_plan.per_platform[p][table]) for p in targets}
        rec_cols = dl_plan.table_columns["records"]
        kind_idx = rec_cols.index("kind")
        downloads_rows["records_job"] = {
            p: sum(1 for r in dl_plan.per_platform[p]["records"] if r[kind_idx] == "job") for p in targets
        }
        downloads_rows["records_analysis"] = {
            p: sum(1 for r in dl_plan.per_platform[p]["records"] if r[kind_idx] == "analysis") for p in targets
        }

    return {
        "created_at": _now_iso(),
        "downloads_db_present": dl_plan is not None,
        "downloads_rows": downloads_rows,
        "files": {
            "copied_counts": file_plan.copied_counts,
            "skipped_items": file_plan.skipped_items,
            "unclaimed_counts": file_plan.unclaimed_counts,
            "unclaimed_nontarget_extensions": settings_plan.nontarget_extensions,
            "unclaimed_settings_keys": settings_plan.unclaimed_settings_keys,
            "unclaimed_unknown_extensions": settings_plan.unknown_extensions,
        },
        "hub_settings_seed_keys": sorted(settings_plan.hub_settings_seed),
        "platform_selection": {p: p in selected for p in targets},
        "recorder_rows": recorder_rows,
        "schema_versions": {
            "downloads": DOWNLOADS_SCHEMA_VERSION if dl_plan is not None else None,
            "recorder": RECORDER_SCHEMA_VERSION,
        },
        "settings_routing": {
            "by_key": settings_plan.by_key,
            "extension_owner_keys": settings_plan.extension_owner_keys,
            "hub_keys_for_p3": settings_plan.hub_keys_for_p3,
            "replay_legacy_dir_defaulted": settings_plan.replay_legacy_dir_defaulted,
            "replicated_keys": settings_plan.replicated_keys,
            "special_keys": settings_plan.special_keys,
            "split_keys": settings_plan.split_keys,
        },
        "source_hashes": source_hashes,
        "target_platforms": list(targets),
        "tool_version": TOOL_VERSION,
        "transforms": {
            "dropped_gone_request_ids": dl_plan.dropped_gone_request_ids if dl_plan is not None else 0,
            "legacy_keys_mapped": settings_plan.legacy_keys_mapped,
            "merged_download_pairs": dl_plan.merged_download_pairs if dl_plan is not None else 0,
            "orphan_log_jobs": dl_plan.orphan_log_jobs if dl_plan is not None else 0,
            "orphan_log_rows": dl_plan.orphan_log_rows if dl_plan is not None else 0,
            "split_analysis_rows": dl_plan.split_analysis_rows if dl_plan is not None else 0,
            "split_request_rows": dl_plan.split_request_rows if dl_plan is not None else 0,
        },
    }


def _place_output(staging: Path, out: Path, out_existed: bool) -> None:
    if not out_existed:
        os.rename(staging, out)
        return
    if any(out.iterdir()):
        raise UsageError("출력 폴더가 변환 도중 채워졌습니다")
    try:
        os.rename(staging, out)
    except OSError:
        moved: list[Path] = []
        try:
            for item in sorted(staging.iterdir()):
                dest = out / item.name
                os.rename(item, dest)
                moved.append(dest)
            staging.rmdir()
        except BaseException:
            for dest in moved:
                if dest.is_dir() and not dest.is_symlink():
                    shutil.rmtree(dest, ignore_errors=True)
                else:
                    dest.unlink(missing_ok=True)
            raise


def convert_data_dir(
    source: str | Path, out: str | Path, *, disabled_platforms: Collection[str] = (),
) -> dict[str, Any]:
    """옛 자료 폴더 사본을 새 자료 폴더로 변환하고 `splitmigrate.json` 내용을 돌려준다."""
    src_path = Path(os.path.abspath(source))
    out_path = _resolve_out_path(out)

    if _paths_overlap(src_path, out_path):
        raise UsageError("원본 폴더와 출력 폴더가 같거나 서로의 안에 있습니다")

    if src_path.is_symlink():
        raise StopError(["원본 폴더가 심볼릭 링크입니다. 링크를 따라가지 않고 멈춥니다"])
    if not src_path.is_dir():
        raise UsageError("원본 폴더를 찾지 못했습니다")

    out_existed = out_path.exists()
    if out_existed:
        if not out_path.is_dir():
            raise UsageError("출력 경로가 폴더가 아닙니다")
        if any(out_path.iterdir()):
            raise UsageError("출력 폴더가 비어 있지 않습니다")

    symlink_count = _count_symlinks(src_path)
    if symlink_count:
        raise StopError([f"원본 폴더에 심볼릭 링크 {symlink_count}개가 있습니다. 링크를 따라가지 않고 멈춥니다"])
    _check_source_not_running(src_path)

    rec_db_path, dl_db_path = _source_db_paths(src_path)
    _check_orphan_sidecars(src_path, rec_db_path, "녹화 DB")
    if not _is_regular(rec_db_path, src_path):
        raise UsageError("원본 폴더에 녹화 DB(recorder.sqlite3)가 없습니다")
    has_downloads_db = _is_regular(dl_db_path, src_path)
    if not has_downloads_db and _lstat(dl_db_path, src_path) is not None:
        raise UsageError("원본 다운로드 DB 경로가 파일이 아닙니다")
    if not has_downloads_db:
        _check_orphan_sidecars(src_path, dl_db_path, "다운로드 DB")
    _check_unsettled_extra_dbs(src_path, has_downloads_db=has_downloads_db)

    # 미리 보기(읽기 전용, -wal 잔류 시 UnsettledCopyError → EXIT_USAGE)
    preview = preview_all(rec_db_path, dl_db_path if has_downloads_db else None)

    rec_conn = _open_readonly(rec_db_path)
    dl_conn = _open_readonly(dl_db_path) if has_downloads_db else None
    try:
        stops = _check_convert_stops(rec_conn, dl_conn, preview)
        stops.extend(_check_postproc_stops(src_path))
        if stops:
            raise StopError(stops)

        saved_selection = _selected_platforms(rec_conn)
        targets = _resolve_target_platforms(rec_conn, dl_conn, saved_selection)
        selected = saved_selection.difference(disabled_platforms)
        rec_plan = _plan_recorder(rec_conn, targets)
        settings_plan = _plan_settings(rec_conn, targets)
        dl_plan = _plan_downloads(dl_conn, targets) if dl_conn is not None else None
    finally:
        rec_conn.close()
        if dl_conn is not None:
            dl_conn.close()

    file_plan = _plan_files(src_path, targets, has_downloads_db=has_downloads_db)
    source_hashes: dict[str, str | None] = {
        "downloads_db": _sha256_file(dl_db_path) if has_downloads_db else None,
        "recorder_db": _sha256_file(rec_db_path),
    }
    manifest = _build_manifest(source_hashes, targets, selected, rec_plan, dl_plan, settings_plan, file_plan)

    created_parents: list[Path] = []
    staging: Path | None = None
    staging_created = False
    try:
        created_parents = _mkdir_private_tracked(out_path.parent)
        staging = out_path.parent / f".splitmigrate-tmp-{secrets.token_hex(8)}"
        staging.mkdir(mode=0o700)
        staging_created = True
        os.chmod(staging, 0o700)
        for plat in targets:
            plat_dir = staging / plat
            _mkdir_private(plat_dir)
            _write_recorder_db(plat_dir / "recorder.sqlite3", plat, rec_plan, settings_plan.per_platform[plat])
            _write_private_json(plat_dir / PLATFORM_LINK_NAME, {"selection": 1, "selected": plat in selected})
            if dl_plan is not None:
                _write_downloads_db(plat_dir / dl_layout.INSTANCE_DB_NAME, plat, dl_plan)

        for action in file_plan.actions:
            _copy_private_file(action.src, staging / action.dst_rel)

        if settings_plan.unclaimed_json:
            _write_private_json(staging / "hub" / UNCLAIMED_JSON_NAME, settings_plan.unclaimed_json)
        _write_private_json(staging / HUB_SETTINGS_SEED_REL, {"settings": settings_plan.hub_settings_seed})
        _write_private_json(staging / MANIFEST_NAME, manifest)
        _place_output(staging, out_path, out_existed)
    except BaseException:
        if staging_created and staging is not None and (staging.exists() or staging.is_symlink()):
            shutil.rmtree(staging, ignore_errors=True)
        if not out_existed and out_path.exists():
            shutil.rmtree(out_path, ignore_errors=True)
        for parent in created_parents:
            try:
                parent.rmdir()
            except OSError:
                pass
        raise

    return manifest


def _order_kept(src_seq: Sequence[Any], out_seq: Sequence[Any]) -> bool:
    """out_seq가 src_seq에서의 앞뒤를 지키는지 본다. 원본에 없는 것은 다른 검사가 잡으므로 건너뛴다."""
    pos = {key: i for i, key in enumerate(src_seq)}
    last = -1
    for key in out_seq:
        at = pos.get(key)
        if at is None:
            continue
        if at <= last:
            return False
        last = at
    return True


def _verify_independent(
    rec_db_path: Path,
    dl_db_path: Path | None,
    out_path: Path,
    manifest: dict[str, Any],
    fail: Any,
) -> None:
    """`_plan_*` 함수를 쓰지 않고 보존 다중집합과 주인 일치를 독립으로 대조한다."""
    out_platforms = sorted(
        p.name for p in out_path.iterdir() if p.is_dir() and not p.is_symlink() and is_known_platform(p.name)
    )
    raw_transforms = manifest.get("transforms")
    transforms: dict[str, Any] = raw_transforms if isinstance(raw_transforms, dict) else {}

    # 1. 녹화 DB 플랫폼 표 보존 다중집합과 주인
    src_rec = _open_readonly(rec_db_path)
    try:
        for table in RECORDER_PLATFORM_TABLES:
            cols = [str(r[1]) for r in src_rec.execute(f"PRAGMA table_info({table})")]
            plat_idx = cols.index("platform")
            col_sql = ", ".join(f'"{c}"' for c in cols)
            src_rows: Counter[tuple[Any, ...]] = Counter(
                tuple(r) for r in src_rec.execute(f"SELECT {col_sql} FROM {table}")
            )
            out_rows: Counter[tuple[Any, ...]] = Counter()
            for plat in out_platforms:
                odb_path = out_path / plat / "recorder.sqlite3"
                if not odb_path.is_file():
                    continue
                odb = _open_readonly(odb_path)
                try:
                    for raw_row in odb.execute(f"SELECT {col_sql} FROM {table}"):
                        tup = tuple(raw_row)
                        if tup[plat_idx] != plat:
                            fail("recorder_rows", f"독립 검사: {plat} 녹화 DB {table} 표에 다른 플랫폼 줄이 있습니다")
                        out_rows[tup] += 1
                except sqlite3.Error as exc:
                    fail("schema_and_integrity", f"독립 검사: {plat} 녹화 DB 읽기 오류({type(exc).__name__})")
                finally:
                    odb.close()
            if src_rows != out_rows:
                fail("recorder_rows", f"독립 검사: 녹화 DB {table} 표의 전체 줄 보존이 어긋났습니다")
    finally:
        src_rec.close()

    if dl_db_path is None:
        return

    # 2. 다운로드 DB 보존 다중집합(줄·낱개)과 주인 판정
    src_dl = _open_readonly(dl_db_path)
    try:
        src_log_seq = 0
        if _has_sqlite_sequence(src_dl):
            seq_row = src_dl.execute("SELECT seq FROM sqlite_sequence WHERE name='logs'").fetchone()
            if seq_row is not None and isinstance(seq_row[0], int):
                src_log_seq = seq_row[0]

        # (가) downloads
        dl_cols = [str(r[1]) for r in src_dl.execute("PRAGMA table_info(downloads)")]
        dl_vid_i, dl_qual_i, dl_plat_i = dl_cols.index("video"), dl_cols.index("quality"), dl_cols.index("platform")
        dl_col_sql = ", ".join(f'"{c}"' for c in dl_cols)
        dl_groups: dict[tuple[str, str], list[tuple[tuple[Any, ...], str, Any]]] = {}
        for raw_row in src_dl.execute(f"SELECT {dl_col_sql} FROM downloads"):
            tup = tuple(raw_row)
            dec = classify_download_row(tup[dl_vid_i], tup[dl_plat_i])
            if dec.verdict in STOP_VERDICTS or dec.platform is None:
                fail("downloads_rows", "독립 검사: 원본 downloads 표에 판정하지 못한 줄이 있습니다")
                continue
            dl_groups.setdefault((str(tup[dl_vid_i]), str(tup[dl_qual_i])), []).append((tup, dec.platform, tup[dl_plat_i]))
        expected_downloads: Counter[tuple[Any, ...]] = Counter()
        for entries in dl_groups.values():
            if len(entries) == 1:
                tup, owner, _ = entries[0]
            else:
                if judge_download_duplicate_group(
                    [(col, classify_download_row(tup[dl_vid_i], col)) for tup, _, col in entries]
                ) != "merge":
                    fail("downloads_rows", "독립 검사: 원본 downloads 표에 합칠 수 없는 겹침 묶음이 있습니다")
                    continue
                tup, owner, _ = next(e for e in entries if e[2] == e[1])
            norm = list(tup)
            norm[dl_plat_i] = owner
            expected_downloads[tuple(norm)] += 1

        out_downloads: Counter[tuple[Any, ...]] = Counter()
        # (나) 플랫폼 칸 표 4종
        src_col_tables: dict[str, Counter[tuple[Any, ...]]] = {}
        out_col_tables: dict[str, Counter[tuple[Any, ...]]] = {}
        col_table_sql: dict[str, tuple[str, int]] = {}
        src_col_order: dict[str, list[tuple[Any, ...]]] = {}
        for table in PLATFORM_COLUMN_TABLES:
            t_cols = [str(r[1]) for r in src_dl.execute(f"PRAGMA table_info({table})")]
            t_sql = ", ".join(f'"{c}"' for c in t_cols)
            col_table_sql[table] = (t_sql, t_cols.index("platform"))
            src_col_order[table] = [tuple(r) for r in src_dl.execute(f"SELECT {t_sql} FROM {table} ORDER BY rowid")]
            src_col_tables[table] = Counter(src_col_order[table])
            out_col_tables[table] = Counter()

        # (다) records (job 줄 / analysis 낱개)
        rec_cols = [str(r[1]) for r in src_dl.execute("PRAGMA table_info(records)")]
        r_id_i, r_kind_i, r_owner_i = rec_cols.index("id"), rec_cols.index("kind"), rec_cols.index("owner")
        r_status_i, r_payload_i, r_plat_i = rec_cols.index("status"), rec_cols.index("payload"), rec_cols.index("platform")
        rec_col_sql = ", ".join(f'"{c}"' for c in rec_cols)

        src_jobs: Counter[tuple[Any, ...]] = Counter()
        src_job_ids: set[str] = set()
        src_an_items: Counter[tuple[Any, ...]] = Counter()
        src_an_urls: Counter[tuple[Any, ...]] = Counter()
        # 줄 순서(rowid): 앱이 최신 작업·분석을 이 순서로 가린다. 값 대조와 따로 본다
        src_record_order = [str(r[0]) for r in src_dl.execute("SELECT id FROM records ORDER BY rowid")]
        for raw_row in src_dl.execute(f"SELECT {rec_col_sql} FROM records"):
            tup = tuple(raw_row)
            ok, payload = _safe_json_loads(tup[r_payload_i])
            if not ok or not isinstance(payload, dict):
                fail("downloads_rows", "독립 검사: 원본 records 표에 읽을 수 없는 본문이 있습니다")
                continue
            if tup[r_kind_i] == "job":
                dec = classify_job_payload(payload, tup[r_plat_i])
                if dec.verdict in STOP_VERDICTS or dec.platform is None:
                    fail("downloads_rows", "독립 검사: 원본 job 줄을 판정하지 못했습니다")
                    continue
                src_job_ids.add(str(tup[r_id_i]))
                norm = list(tup)
                norm[r_plat_i] = dec.platform
                src_jobs[tuple(norm)] += 1
            elif tup[r_kind_i] == "analysis":
                meta = (str(tup[r_id_i]), str(tup[r_owner_i]), str(tup[r_status_i]))
                raw_items = payload.get("items")
                if isinstance(raw_items, list):
                    for item in raw_items:
                        src_an_items[(meta, _canonical(item))] += 1
                raw_urls = payload.get("_urls")
                if isinstance(raw_urls, list):
                    for url in raw_urls:
                        src_an_urls[(meta, _canonical(url))] += 1
            else:
                fail("downloads_rows", "독립 검사: 원본 records 표에 모르는 kind가 있습니다")

        # (라) requests (body.items 낱개 / ids)
        req_cols = [str(r[1]) for r in src_dl.execute("PRAGMA table_info(requests)")]
        q_owner_i, q_key_i, q_body_i, q_ids_i = (
            req_cols.index("owner"),
            req_cols.index("key"),
            req_cols.index("body"),
            req_cols.index("ids"),
        )
        req_col_sql = ", ".join(f'"{c}"' for c in req_cols)
        src_req_items: Counter[tuple[Any, ...]] = Counter()
        src_req_ids: Counter[tuple[Any, ...]] = Counter()
        src_gone_count = 0
        for raw_row in src_dl.execute(f"SELECT {req_col_sql} FROM requests"):
            tup = tuple(raw_row)
            req_meta = (str(tup[q_owner_i]), str(tup[q_key_i]))
            ok_b, body = _safe_json_loads(tup[q_body_i])
            ok_i, ids = _safe_json_loads(tup[q_ids_i])
            if not ok_b or not ok_i or not isinstance(body, dict) or not isinstance(ids, list):
                fail("downloads_rows", "독립 검사: 원본 requests 표에 읽을 수 없는 줄이 있습니다")
                continue
            raw_items = body.get("items")
            if isinstance(raw_items, list):
                for item in raw_items:
                    src_req_items[(req_meta, _canonical(item))] += 1
            for jid in ids:
                if isinstance(jid, str) and jid in src_job_ids:
                    src_req_ids[(req_meta, jid)] += 1
                else:
                    src_gone_count += 1

        # (마) logs
        log_cols = [str(r[1]) for r in src_dl.execute("PRAGMA table_info(logs)")]
        l_job_i = log_cols.index("job")
        log_col_sql = ", ".join(f'"{c}"' for c in log_cols)
        src_logs: Counter[tuple[Any, ...]] = Counter()
        src_orphan_logs = 0
        for raw_row in src_dl.execute(f"SELECT {log_col_sql} FROM logs"):
            tup = tuple(raw_row)
            if str(tup[l_job_i]) in src_job_ids:
                src_logs[tup] += 1
            else:
                src_orphan_logs += 1

        # 출력 플랫폼 DB 전체를 훑어 주인·다중집합·시퀀스를 확인
        out_jobs: Counter[tuple[Any, ...]] = Counter()
        out_job_owners: dict[str, str] = {}
        out_an_items: Counter[tuple[Any, ...]] = Counter()
        out_an_urls: Counter[tuple[Any, ...]] = Counter()
        out_req_rows_to_check: list[tuple[str, Any, Any]] = []
        out_req_items: Counter[tuple[Any, ...]] = Counter()
        out_req_ids: Counter[tuple[Any, ...]] = Counter()
        out_logs: Counter[tuple[Any, ...]] = Counter()
        out_log_rows_to_check: list[tuple[str, str]] = []

        for plat in out_platforms:
            odb_path = out_path / plat / dl_layout.INSTANCE_DB_NAME
            if not odb_path.is_file():
                continue
            odb = _open_readonly(odb_path)
            try:
                if src_log_seq > 0:
                    actual_seq = 0
                    if _has_sqlite_sequence(odb):
                        row_s = odb.execute("SELECT seq FROM sqlite_sequence WHERE name='logs'").fetchone()
                        if row_s is not None and isinstance(row_s[0], int):
                            actual_seq = row_s[0]
                    if actual_seq < src_log_seq:
                        fail("downloads_rows", f"독립 검사: {plat} 다운로드 DB logs 다음 번호(sqlite_sequence) 불일치")

                for raw_row in odb.execute(f"SELECT {dl_col_sql} FROM downloads"):
                    tup = tuple(raw_row)
                    dec = classify_download_row(tup[dl_vid_i], tup[dl_plat_i])
                    if dec.platform != plat or dec.verdict != "ok":
                        fail("downloads_rows", f"독립 검사: {plat} downloads 표에 다른 플랫폼·비정상 줄이 있습니다")
                    out_downloads[tup] += 1

                for table in PLATFORM_COLUMN_TABLES:
                    t_sql, p_i = col_table_sql[table]
                    out_col_order: list[tuple[Any, ...]] = []
                    for raw_row in odb.execute(f"SELECT {t_sql} FROM {table} ORDER BY rowid"):
                        tup = tuple(raw_row)
                        dec = classify_platform_column(tup[p_i])
                        if dec.platform != plat or dec.verdict != "ok":
                            fail("downloads_rows", f"독립 검사: {plat} {table} 표에 다른 플랫폼·비정상 줄이 있습니다")
                        out_col_tables[table][tup] += 1
                        out_col_order.append(tup)
                    if not _order_kept(src_col_order[table], out_col_order):
                        fail("downloads_rows", f"독립 검사: {plat} {table} 표의 줄 순서가 원본과 다릅니다")

                out_record_order = [str(r[0]) for r in odb.execute("SELECT id FROM records ORDER BY rowid")]
                if not _order_kept(src_record_order, out_record_order):
                    fail("downloads_rows", f"독립 검사: {plat} records 표의 줄 순서가 원본과 다릅니다")

                for raw_row in odb.execute(f"SELECT {rec_col_sql} FROM records"):
                    tup = tuple(raw_row)
                    ok, payload = _safe_json_loads(tup[r_payload_i])
                    if not ok or not isinstance(payload, dict):
                        fail("downloads_rows", f"독립 검사: {plat} records 표에 읽을 수 없는 본문이 있습니다")
                        continue
                    if tup[r_kind_i] == "job":
                        dec = classify_job_payload(payload, tup[r_plat_i])
                        if dec.platform != plat or dec.verdict != "ok":
                            fail("downloads_rows", f"독립 검사: {plat} job 줄의 주인이 맞지 않습니다")
                        out_job_owners[str(tup[r_id_i])] = plat
                        out_jobs[tup] += 1
                    elif tup[r_kind_i] == "analysis":
                        dec = classify_analysis_payload(payload, tup[r_plat_i])
                        if dec.platform != plat or dec.verdict != "ok":
                            fail("downloads_rows", f"독립 검사: {plat} analysis 줄의 주인이 맞지 않습니다")
                        meta = (str(tup[r_id_i]), str(tup[r_owner_i]), str(tup[r_status_i]))
                        raw_items = payload.get("items")
                        if isinstance(raw_items, list):
                            for item in raw_items:
                                out_an_items[(meta, _canonical(item))] += 1
                        raw_urls = payload.get("_urls")
                        if isinstance(raw_urls, list):
                            for url in raw_urls:
                                out_an_urls[(meta, _canonical(url))] += 1
                    else:
                        fail("downloads_rows", f"독립 검사: {plat} records 표에 모르는 kind가 있습니다")

                for raw_row in odb.execute(f"SELECT {req_col_sql} FROM requests"):
                    tup = tuple(raw_row)
                    req_meta = (str(tup[q_owner_i]), str(tup[q_key_i]))
                    ok_b, body = _safe_json_loads(tup[q_body_i])
                    ok_i, ids = _safe_json_loads(tup[q_ids_i])
                    if not ok_b or not ok_i or not isinstance(body, dict) or not isinstance(ids, list):
                        fail("downloads_rows", f"독립 검사: {plat} requests 표에 읽을 수 없는 줄이 있습니다")
                        continue
                    out_req_rows_to_check.append((plat, ids, body))
                    raw_items = body.get("items")
                    if isinstance(raw_items, list):
                        for item in raw_items:
                            out_req_items[(req_meta, _canonical(item))] += 1
                    for jid in ids:
                        if isinstance(jid, str) and jid in src_job_ids:
                            out_req_ids[(req_meta, jid)] += 1
                        else:
                            fail("downloads_rows", f"독립 검사: {plat} requests 표에 사라진 작업 번호가 남았습니다")

                for raw_row in odb.execute(f"SELECT {log_col_sql} FROM logs"):
                    tup = tuple(raw_row)
                    out_log_rows_to_check.append((plat, str(tup[l_job_i])))
                    out_logs[tup] += 1
            except sqlite3.Error as exc:
                fail("schema_and_integrity", f"독립 검사: {plat} 다운로드 DB 읽기 오류({type(exc).__name__})")
            finally:
                odb.close()

        for plat, ids, body in out_req_rows_to_check:
            dec, _ = classify_request_row(ids, body, out_job_owners)
            if dec.platform != plat or dec.verdict != "ok":
                fail("downloads_rows", f"독립 검사: {plat} requests 줄의 주인이 맞지 않습니다")
        for plat, job_id in out_log_rows_to_check:
            if out_job_owners.get(job_id) != plat:
                fail("downloads_rows", f"독립 검사: {plat} logs 줄의 주인 작업이 다른 곳에 있습니다")

        if expected_downloads != out_downloads:
            fail("downloads_rows", "독립 검사: downloads 표의 전체 줄 보존이 어긋났습니다")
        for table in PLATFORM_COLUMN_TABLES:
            if src_col_tables[table] != out_col_tables[table]:
                fail("downloads_rows", f"독립 검사: {table} 표의 전체 줄 보존이 어긋났습니다")
        if src_jobs != out_jobs:
            fail("downloads_rows", "독립 검사: records(job) 줄의 전체 보존이 어긋났습니다")
        if src_an_items != out_an_items:
            fail("downloads_rows", "독립 검사: analysis items 낱개 보존이 어긋났습니다")
        if src_an_urls != out_an_urls:
            fail("downloads_rows", "독립 검사: analysis _urls 낱개 보존이 어긋났습니다")
        if src_req_items != out_req_items:
            fail("downloads_rows", "독립 검사: requests body.items 낱개 보존이 어긋났습니다")
        if src_req_ids != out_req_ids:
            fail("downloads_rows", "독립 검사: requests ids 보존이 어긋났습니다")
        if src_gone_count != transforms.get("dropped_gone_request_ids"):
            fail("downloads_rows", "독립 검사: 사라진 요청 작업 번호 수가 기록과 다릅니다")
        if src_logs != out_logs:
            fail("downloads_rows", "독립 검사: logs 줄의 전체 보존이 어긋났습니다")
        if src_orphan_logs != transforms.get("orphan_log_rows"):
            fail("downloads_rows", "독립 검사: 주인 없는 로그 줄 수가 기록과 다릅니다")
    finally:
        src_dl.close()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _read_db_schema(db: sqlite3.Connection) -> tuple[dict[str, set[str]], set[str], set[tuple[str, str]]]:
    """DB의 일반 표·칸 집합, sqlite_sequence 외 sqlite_% 표, 명시적 인덱스·트리거·뷰를 읽는다."""
    tables: dict[str, set[str]] = {}
    for (raw_name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        name = str(raw_name)
        cols = {str(r[1]) for r in db.execute(f"PRAGMA table_info({_quote_ident(name)})")}
        tables[name] = cols
    extra_sqlite = {
        str(r[0])
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sqlite_%' AND name != 'sqlite_sequence'"
        )
    }
    objects = {
        (str(r[0]), str(r[1]))
        for r in db.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('index', 'trigger', 'view') AND name NOT LIKE 'sqlite_autoindex_%'"
        )
    }
    return tables, extra_sqlite, objects


def _verify_db_schema(
    src_schema: tuple[dict[str, set[str]], set[str], set[tuple[str, str]]],
    out_db: sqlite3.Connection,
    label: str,
    plat: str,
    fail: Any,
    expected_layout: dict[str, list[str]] | None = None,
    may_add: Collection[tuple[str, str]] = (),
) -> None:
    """may_add는 앱이 형식 판을 올리지 않고 더하는 칸(표, 칸)이다. 원본에 없던 것이면 출력에서 모두 비어 있어야 한다."""
    src_tables, src_sqlite, src_objects = src_schema
    out_tables, out_sqlite, out_objects = _read_db_schema(out_db)

    missing_tables = set(src_tables) - set(out_tables)
    extra_tables = set(out_tables) - set(src_tables)
    if missing_tables:
        fail("schema_and_integrity", f"{plat} {label}에 원본에 있는 표 {len(missing_tables)}개가 없습니다")
    if extra_tables:
        fail("schema_and_integrity", f"{plat} {label}에 원본에 없는 여분 표 {len(extra_tables)}개가 있습니다")

    for table in sorted(set(src_tables) & set(out_tables)):
        missing_cols = src_tables[table] - out_tables[table]
        extra_cols = out_tables[table] - src_tables[table]
        added = {c for c in extra_cols if (table, c) in may_add}
        extra_cols -= added
        for col in sorted(added):
            if out_db.execute(f"SELECT 1 FROM {_quote_ident(table)} WHERE {_quote_ident(col)} IS NOT NULL LIMIT 1").fetchone():
                fail("schema_and_integrity", f"{plat} {label} {table} 표의 새 칸이 비어 있지 않습니다")
        if missing_cols:
            fail("schema_and_integrity", f"{plat} {label} {table} 표에 누락된 칸 {len(missing_cols)}개가 있습니다")
        if extra_cols:
            fail("schema_and_integrity", f"{plat} {label} {table} 표에 여분 칸 {len(extra_cols)}개가 있습니다")

    extra_sqlite = out_sqlite - src_sqlite
    if extra_sqlite:
        fail("schema_and_integrity", f"{plat} {label}에 원본에 없는 내부 표 {len(extra_sqlite)}개가 있습니다")

    extra_objects = out_objects - src_objects
    if extra_objects:
        by_type = Counter(obj_type for obj_type, _ in extra_objects)
        summary = ", ".join(f"{t} {by_type[t]}개" for t in sorted(by_type))
        fail("schema_and_integrity", f"{plat} {label}에 원본에 없는 객체가 있습니다({summary})")

    if expected_layout is not None:
        exp_table_set = set(expected_layout)
        if set(out_tables) != exp_table_set or any(
            out_tables[t] != set(expected_layout[t]) for t in exp_table_set if t in out_tables
        ):
            fail("schema_and_integrity", f"{plat} {label}의 표·칸 구조가 도구 정의와 다릅니다")


def _classify_output_rel_file(rel: str, out_platforms: set[str]) -> tuple[str, str | None] | None:
    """출력 폴더의 복사 파일 상대 경로를 (버킷, 보관 범주)로 분류한다."""
    parts = rel.split("/")
    if len(parts) < 2:
        return None
    top = parts[0]
    if top == "hub":
        if parts[1] == "secrets" and len(parts) == 3 and parts[2] in HUB_SECRET_FILES:
            return ("hub_secrets", None)
        if parts[1] == "ext" and len(parts) >= 4:
            return ("hub_ext", None)
        if parts[1] == "unclaimed" and len(parts) >= 3:
            sub_top = parts[2]
            cat = sub_top if sub_top in ("secrets", "ext", "vendor", "replay") else "other"
            return ("unclaimed", cat)
        return None
    if top not in out_platforms:
        return None
    sub_rel = "/".join(parts[1:])
    if sub_rel == "secrets/cookies.json":
        return ("platform_cookies", None)
    for prefix, owner_plat, is_dir, bucket in PLATFORM_DATA_PATHS:
        if owner_plat != top:
            continue
        if not is_dir and sub_rel == prefix:
            return (bucket, None)
        if is_dir and sub_rel.startswith(prefix + "/"):
            return (bucket, None)
    if len(parts) >= 4 and parts[1] == "ext":
        return ("platform_ext", None)
    return None


def _recompute_manifest_from_output(
    src_path: Path,
    rec_db_path: Path,
    dl_db_path: Path | None,
    out_path: Path,
    source_hashes: dict[str, str | None],
    disabled_platforms: Collection[str],
) -> dict[str, Any]:
    """`_plan_*` 함수를 쓰지 않고 원본과 출력에서 직접 다시 센 기록 값을 만든다."""
    has_downloads_db = dl_db_path is not None
    out_plat_set = {
        p.name for p in out_path.iterdir() if p.is_dir() and not p.is_symlink() and is_known_platform(p.name)
    }
    out_platforms = [pid for pid in KNOWN_PLATFORMS if pid in out_plat_set]

    recorder_rows: dict[str, dict[str, int]] = {t: {} for t in (*RECORDER_PLATFORM_TABLES, "meta", "settings")}
    downloads_rows: dict[str, dict[str, int]] = {}
    if has_downloads_db:
        for t in ("downloads", "requests", "logs", *PLATFORM_COLUMN_TABLES, "records_job", "records_analysis"):
            downloads_rows[t] = {}

    by_key: dict[str, list[str]] = {}
    analysis_platforms: dict[str, set[str]] = {}
    request_platforms: dict[tuple[str, str], set[str]] = {}
    rec_versions: set[int | None] = set()
    dl_versions: set[int | None] = set()

    for plat in out_platforms:
        out_rec_path = out_path / plat / "recorder.sqlite3"
        if out_rec_path.is_file():
            odb = _open_readonly(out_rec_path)
            try:
                ver_row = odb.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if ver_row is not None and str(ver_row[0]).isascii() and str(ver_row[0]).isdigit():
                    rec_versions.add(int(str(ver_row[0])))
                else:
                    rec_versions.add(None)
                for table in (*RECORDER_PLATFORM_TABLES, "meta", "settings"):
                    recorder_rows[table][plat] = int(odb.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for (raw_k,) in odb.execute("SELECT key FROM settings ORDER BY key"):
                    by_key.setdefault(str(raw_k), []).append(plat)
            finally:
                odb.close()

        if has_downloads_db:
            out_dl_path = out_path / plat / dl_layout.INSTANCE_DB_NAME
            if out_dl_path.is_file():
                odb = _open_readonly(out_dl_path)
                try:
                    ver_row = odb.execute("PRAGMA user_version").fetchone()
                    dl_versions.add(int(ver_row[0]) if ver_row is not None else None)
                    for table in ("downloads", "requests", "logs", *PLATFORM_COLUMN_TABLES):
                        downloads_rows[table][plat] = int(odb.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                    downloads_rows["records_job"][plat] = int(
                        odb.execute("SELECT count(*) FROM records WHERE kind='job'").fetchone()[0]
                    )
                    downloads_rows["records_analysis"][plat] = int(
                        odb.execute("SELECT count(*) FROM records WHERE kind='analysis'").fetchone()[0]
                    )
                    for (an_id,) in odb.execute("SELECT id FROM records WHERE kind='analysis'"):
                        analysis_platforms.setdefault(str(an_id), set()).add(plat)
                    for req_owner, req_key in odb.execute("SELECT owner, key FROM requests"):
                        request_platforms.setdefault((str(req_owner), str(req_key)), set()).add(plat)
                finally:
                    odb.close()

    # 원본 settings 직접 읽어 분류 목록 계산
    src_rec = _open_readonly(rec_db_path)
    try:
        selected = _selected_platforms(src_rec).difference(disabled_platforms)
        raw_settings: dict[str, str] = {
            str(k): str(v) for k, v in src_rec.execute("SELECT key, value FROM settings ORDER BY key")
        }
    finally:
        src_rec.close()

    effective_keys: set[str] = set()
    legacy_keys_mapped: list[str] = []
    for key in sorted(raw_settings):
        rule = setting_rule(key)
        if rule.category == "legacy":
            legacy_keys_mapped.append(key)
        else:
            effective_keys.add(key)
    for key in legacy_keys_mapped:
        target = setting_rule(key).target
        if target is not None and target not in effective_keys:
            effective_keys.add(target)

    hub_keys: list[str] = []
    replicated_keys: list[str] = []
    split_keys: list[str] = []
    ext_owner_keys: list[str] = []
    special_keys: list[str] = [LEGACY_REPLAY_DIR_TARGET_KEY]
    for key in sorted(effective_keys):
        if key in (rec_store.GATE_KEY, CHECK_INTERVAL_KEY, LEGACY_REPLAY_DIR_KEY, LEGACY_REPLAY_DIR_TARGET_KEY):
            continue
        rule = setting_rule(key)
        if rule.category == "hub":
            hub_keys.append(key)
        elif rule.category == "replicate":
            replicated_keys.append(key)
        elif key == WINDOW_RULES_KEY:
            split_keys.append(key)
        elif key == EXT_ENABLED_KEY:
            ext_owner_keys.append(key)
        elif rule.category == "extension_owner":
            ext_owner_keys.append(key)
        elif key in (rec_store.PLATFORMS_ENABLED_KEY, rec_store.PLATFORMS_DISABLED_KEY):
            special_keys.append(key)

    if CHECK_INTERVAL_KEY in effective_keys:
        special_keys.append(CHECK_INTERVAL_KEY)
    if rec_store.GATE_KEY in effective_keys:
        split_keys.append(rec_store.GATE_KEY)
    if LEGACY_REPLAY_DIR_KEY in effective_keys:
        special_keys.append(LEGACY_REPLAY_DIR_KEY)
        by_key.setdefault(LEGACY_REPLAY_DIR_KEY, []).append(f"mapped:{LEGACY_REPLAY_DIR_TARGET_KEY}")
    replay_legacy_dir_defaulted = (
        LEGACY_REPLAY_DIR_KEY not in effective_keys and LEGACY_REPLAY_DIR_TARGET_KEY not in effective_keys
    )

    # hub/unclaimed.json 직접 읽기
    unclaimed_unknown_exts: list[str] = []
    unclaimed_nontarget_exts: list[str] = []
    unclaimed_settings_keys: list[str] = []
    unclaimed_json_path = out_path / "hub" / UNCLAIMED_JSON_NAME
    if unclaimed_json_path.is_file():
        try:
            u_data = json.loads(unclaimed_json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            u_data = None
        if isinstance(u_data, dict):
            raw_u = u_data.get("unknown_extensions")
            if isinstance(raw_u, list):
                unclaimed_unknown_exts = [_safe_ext_name(x) for x in raw_u]
            raw_nt = u_data.get("nontarget_extensions")
            if isinstance(raw_nt, list):
                unclaimed_nontarget_exts = [_safe_ext_name(x) for x in raw_nt]
            raw_st = u_data.get("settings")
            if isinstance(raw_st, dict):
                unclaimed_settings_keys = sorted(str(k) for k in raw_st)
                for sk in unclaimed_settings_keys:
                    lst = by_key.setdefault(sk, [])
                    if "hub_unclaimed" not in lst:
                        lst.append("hub_unclaimed")
            if unclaimed_unknown_exts or unclaimed_nontarget_exts:
                lst = by_key.setdefault(EXT_ENABLED_KEY, [])
                if "hub_unclaimed" not in lst:
                    lst.append("hub_unclaimed")

    # 원본 다운로드 DB에서 변환 집계 직접 계산
    merged_pairs = 0
    dropped_gone_ids = 0
    orphan_log_rows = 0
    orphan_log_jobs = 0
    split_analysis_rows = sum(1 for plats in analysis_platforms.values() if len(plats) > 1)
    split_request_rows = sum(1 for plats in request_platforms.values() if len(plats) > 1)
    if dl_db_path is not None:
        src_dl = _open_readonly(dl_db_path)
        try:
            group_counts: Counter[tuple[str, str]] = Counter(
                (str(v), str(q)) for v, q in src_dl.execute("SELECT video, quality FROM downloads")
            )
            merged_pairs = sum(1 for c in group_counts.values() if c > 1)
            src_job_ids = {str(r[0]) for r in src_dl.execute("SELECT id FROM records WHERE kind='job'")}
            for (raw_ids,) in src_dl.execute("SELECT ids FROM requests"):
                ok_i, ids = _safe_json_loads(raw_ids)
                if ok_i and isinstance(ids, list):
                    dropped_gone_ids += sum(1 for jid in ids if not isinstance(jid, str) or jid not in src_job_ids)
            orphan_job_set: set[str] = set()
            for (raw_job,) in src_dl.execute("SELECT job FROM logs"):
                jid = str(raw_job)
                if jid not in src_job_ids:
                    orphan_log_rows += 1
                    orphan_job_set.add(jid)
            orphan_log_jobs = len(orphan_job_set)
        finally:
            src_dl.close()

    # 파일 집계 직접 계산
    copied_counts: Counter[str] = Counter()
    unclaimed_counts: Counter[str] = Counter()
    generated_rels = {MANIFEST_NAME, HUB_SETTINGS_SEED_REL}
    for plat in out_platforms:
        generated_rels.update((f"{plat}/recorder.sqlite3", f"{plat}/{PLATFORM_LINK_NAME}"))
        if has_downloads_db:
            generated_rels.add(f"{plat}/{dl_layout.INSTANCE_DB_NAME}")
    if unclaimed_json_path.is_file():
        generated_rels.add(f"hub/{UNCLAIMED_JSON_NAME}")
    for fp in _walk_files(out_path, "출력"):
        rel = fp.relative_to(out_path).as_posix()
        if rel in generated_rels:
            continue
        classified = _classify_output_rel_file(rel, out_plat_set)
        if classified is not None:
            bucket, cat = classified
            copied_counts[bucket] += 1
            if cat is not None:
                unclaimed_counts[cat] += 1

    skipped_exact = _skipped_exact_files(has_downloads_db=has_downloads_db)
    skipped_items_set: set[str] = set()
    for src_fp in _walk_files(src_path):
        rel = src_fp.relative_to(src_path).as_posix()
        if rel.split("/", 1)[0] == "logs":
            skipped_items_set.add("logs")
        elif rel in skipped_exact:
            skipped_items_set.add(rel)

    rec_ver_out: int | None = next(iter(rec_versions)) if len(rec_versions) == 1 else None
    dl_ver_out: int | None = None
    if has_downloads_db and len(dl_versions) == 1:
        dl_ver_out = next(iter(dl_versions))

    return {
        "downloads_db_present": has_downloads_db,
        "downloads_rows": downloads_rows,
        "files": {
            "copied_counts": dict(sorted(copied_counts.items())),
            "skipped_items": sorted(skipped_items_set),
            "unclaimed_counts": dict(sorted(unclaimed_counts.items())),
            "unclaimed_nontarget_extensions": unclaimed_nontarget_exts,
            "unclaimed_settings_keys": unclaimed_settings_keys,
            "unclaimed_unknown_extensions": unclaimed_unknown_exts,
        },
        "hub_settings_seed_keys": sorted(effective_keys.intersection(HUB_SETTINGS_SEED_TYPES)),
        "platform_selection": {p: p in selected for p in out_platforms},
        "recorder_rows": recorder_rows,
        "schema_versions": {
            "downloads": dl_ver_out,
            "recorder": rec_ver_out,
        },
        "settings_routing": {
            "by_key": dict(sorted(by_key.items())),
            "extension_owner_keys": sorted(set(ext_owner_keys)),
            "hub_keys_for_p3": sorted(set(hub_keys)),
            "replay_legacy_dir_defaulted": replay_legacy_dir_defaulted,
            "replicated_keys": sorted(set(replicated_keys)),
            "special_keys": sorted(set(special_keys)),
            "split_keys": sorted(set(split_keys)),
        },
        "source_hashes": source_hashes,
        "target_platforms": out_platforms,
        "tool_version": TOOL_VERSION,
        "transforms": {
            "dropped_gone_request_ids": dropped_gone_ids,
            "legacy_keys_mapped": legacy_keys_mapped,
            "merged_download_pairs": merged_pairs,
            "orphan_log_jobs": orphan_log_jobs,
            "orphan_log_rows": orphan_log_rows,
            "split_analysis_rows": split_analysis_rows,
            "split_request_rows": split_request_rows,
        },
    }


def _read_table_rows(db: sqlite3.Connection, table: str, cols: Sequence[str], order_sql: str) -> list[tuple[Any, ...]]:
    col_sql = ", ".join(f'"{c}"' for c in cols)
    return [tuple(r) for r in db.execute(f"SELECT {col_sql} FROM {table} ORDER BY {order_sql}")]


def verify_data_dir(
    source: str | Path, out: str | Path, *, disabled_platforms: Collection[str] = (),
) -> dict[str, Any]:
    """원본 사본과 변환 결과를 둘 다 읽기 전용으로 열어 대조한다."""
    src_path = Path(os.path.abspath(source))
    out_abs = Path(os.path.abspath(out))
    out_path = out_abs if out_abs.is_symlink() else _resolve_out_path(out)

    if _paths_overlap(src_path, out_path):
        raise UsageError("원본 폴더와 출력 폴더가 같거나 서로의 안에 있습니다")
    if not src_path.is_dir():
        raise UsageError("원본 폴더를 찾지 못했습니다")
    if not out_path.is_dir():
        raise UsageError("출력 폴더를 찾지 못했습니다")

    mismatches: list[str] = []
    checks: dict[str, bool] = {
        "symlinks": True,
        "schema_and_integrity": True,
        "manifest": True,
        "recorder_rows": True,
        "downloads_rows": True,
        "settings": True,
        "files": True,
    }

    def _fail(group: str, message: str) -> None:
        checks[group] = False
        mismatches.append(message)

    src_links = _count_symlinks(src_path)
    out_links = _count_symlinks(out_path, "출력")
    if src_links:
        _fail("symlinks", f"원본 폴더에 심볼릭 링크 {src_links}개가 있습니다")
    if out_links:
        _fail("symlinks", f"출력 폴더에 심볼릭 링크 {out_links}개가 있습니다")
    if src_links or out_links:
        return {
            "checks": checks,
            "mismatches": mismatches,
            "ok": False,
            "source_hashes": {},
            "target_platforms": [],
        }
    _check_source_not_running(src_path)

    rec_db_path, dl_db_path = _source_db_paths(src_path)
    _check_orphan_sidecars(src_path, rec_db_path, "녹화 DB")
    if not _is_regular(rec_db_path, src_path):
        raise UsageError("원본 폴더에 녹화 DB(recorder.sqlite3)가 없습니다")
    has_downloads_db = _is_regular(dl_db_path, src_path)
    if not has_downloads_db and _lstat(dl_db_path, src_path) is not None:
        raise UsageError("원본 다운로드 DB 경로가 파일이 아닙니다")
    if not has_downloads_db:
        _check_orphan_sidecars(src_path, dl_db_path, "다운로드 DB")
    _check_unsettled_extra_dbs(src_path, has_downloads_db=has_downloads_db)

    source_hashes: dict[str, str | None] = {
        "downloads_db": _sha256_file(dl_db_path) if has_downloads_db else None,
        "recorder_db": _sha256_file(rec_db_path),
    }

    preview = preview_all(rec_db_path, dl_db_path if has_downloads_db else None)
    source_stops = list(preview["stop_reasons"]) if preview["stop"] else []
    # 변환을 막는 옛 후처리 작업은 대조도 막는다(먼저 만든 출력이 있어도 통과시키지 않는다)
    source_stops.extend(_check_postproc_stops(src_path))
    if source_stops:
        for reason in source_stops:
            _fail("schema_and_integrity", reason)
        return {
            "checks": checks,
            "downloads_db_present": has_downloads_db,
            "mismatches": mismatches,
            "ok": False,
            "source_hashes": source_hashes,
            "target_platforms": [],
        }

    rec_conn = _open_readonly(rec_db_path)
    dl_conn = _open_readonly(dl_db_path) if has_downloads_db else None
    dl_plan: DownloadsPlan | None = None
    src_dl_counts: dict[str, int] = {}
    src_rec_schema: tuple[dict[str, set[str]], set[str], set[tuple[str, str]]]
    src_dl_schema: tuple[dict[str, set[str]], set[str], set[tuple[str, str]]] | None = None
    try:
        src_rec_schema = _read_db_schema(rec_conn)
        for skipped in RECORDER_SKIPPED_TABLES:  # 옮기지 않는 표는 출력에 없는 것이 맞다
            src_rec_schema[0].pop(skipped, None)
        if dl_conn is not None:
            src_dl_schema = _read_db_schema(dl_conn)
        saved_selection = _selected_platforms(rec_conn)
        targets = _resolve_target_platforms(rec_conn, dl_conn, saved_selection)
        selected = saved_selection.difference(disabled_platforms)
        try:
            rec_plan = _plan_recorder(rec_conn, targets)
            settings_plan = _plan_settings(rec_conn, targets)
            if dl_conn is not None:
                dl_plan = _plan_downloads(dl_conn, targets)
        except StopError as exc:
            for reason in exc.reasons:
                _fail("downloads_rows", reason)
            return {
                "checks": checks,
                "downloads_db_present": has_downloads_db,
                "mismatches": mismatches,
                "ok": False,
                "source_hashes": source_hashes,
                "target_platforms": targets,
            }
        if dl_conn is not None:
            src_dl_counts = {
                "downloads": int(dl_conn.execute("SELECT count(*) FROM downloads").fetchone()[0]),
                "records": int(dl_conn.execute("SELECT count(*) FROM records").fetchone()[0]),
                "requests": int(dl_conn.execute("SELECT count(*) FROM requests").fetchone()[0]),
                "logs": int(dl_conn.execute("SELECT count(*) FROM logs").fetchone()[0]),
            }
            for t in PLATFORM_COLUMN_TABLES:
                src_dl_counts[t] = int(dl_conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
    finally:
        rec_conn.close()
        if dl_conn is not None:
            dl_conn.close()

    expected_dl_layout = _schema_columns(_downloads_schema_sql()) if has_downloads_db else None
    file_plan = _plan_files(src_path, targets, has_downloads_db=has_downloads_db)

    # (마) 기록 파일 대조 (모든 칸을 출력·원본에서 직접 다시 센 값과 비교)
    manifest_data: dict[str, Any] = {}
    manifest_path = out_path / MANIFEST_NAME
    if not manifest_path.is_file():
        _fail("manifest", f"기록 파일({MANIFEST_NAME})이 없습니다")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _fail("manifest", f"기록 파일({MANIFEST_NAME})을 읽지 못했습니다")
        else:
            if not isinstance(manifest, dict):
                _fail("manifest", f"기록 파일({MANIFEST_NAME}) 형식이 객체가 아닙니다")
            else:
                manifest_data = manifest
                try:
                    expected_manifest = _recompute_manifest_from_output(
                        src_path,
                        rec_db_path,
                        dl_db_path if has_downloads_db else None,
                        out_path,
                        source_hashes,
                        disabled_platforms,
                    )
                except (UnsettledCopyError, sqlite3.Error, OSError) as exc:
                    _fail("manifest", f"기록 파일 대조를 위해 출력을 읽지 못했습니다: {type(exc).__name__}")
                else:
                    expected_keys = set(expected_manifest) | {"created_at"}
                    actual_keys = set(manifest)
                    missing_mk = sorted(expected_keys - actual_keys)
                    extra_mk = sorted(actual_keys - expected_keys)
                    if missing_mk:
                        _fail("manifest", f"기록 파일에 빠진 항목이 있습니다: {', '.join(missing_mk)}")
                    if extra_mk:
                        _fail("manifest", f"기록 파일에 예상 밖 항목이 있습니다: {', '.join(extra_mk)}")
                    created_at = manifest.get("created_at")
                    if "created_at" in actual_keys and (not isinstance(created_at, str) or not created_at):
                        _fail("manifest", "기록 파일의 created_at 값이 비어 있거나 문자열이 아닙니다")
                    for key in sorted(expected_manifest):
                        if key not in actual_keys:
                            continue
                        # JSON에서는 참·거짓과 숫자가 서로 다른 값이다.
                        actual_json = json.dumps(manifest[key], sort_keys=True)
                        expected_json = json.dumps(expected_manifest[key], sort_keys=True)
                        if actual_json != expected_json:
                            _fail("manifest", f"기록 파일의 {key} 값이 원본·출력에서 다시 센 값과 다릅니다")

    # (가)·(다)·(나)·(마) 플랫폼 DB 대조
    expected_top: set[str] = set(targets) | {MANIFEST_NAME, "hub"}
    actual_top = {p.name for p in out_path.iterdir()}
    extra_top = sorted(actual_top - expected_top)
    if extra_top:
        _fail("files", f"출력 폴더 맨 위에 예상 밖 항목 {len(extra_top)}개가 있습니다")

    for plat in targets:
        plat_dir = out_path / plat
        if not plat_dir.is_dir():
            _fail("recorder_rows", f"대상 플랫폼 폴더가 없습니다: {plat}")
            _fail("downloads_rows", f"대상 플랫폼 폴더가 없습니다: {plat}")
            _fail("settings", f"대상 플랫폼 폴더가 없습니다: {plat}")
            continue

        # 녹화 DB
        out_rec_path = plat_dir / "recorder.sqlite3"
        if not out_rec_path.is_file():
            _fail("recorder_rows", f"{plat} 녹화 DB가 없습니다")
            _fail("settings", f"{plat} 녹화 DB가 없습니다")
        else:
            try:
                odb = _open_readonly(out_rec_path)
            except (UnsettledCopyError, sqlite3.Error) as exc:
                _fail("schema_and_integrity", f"{plat} 녹화 DB를 열지 못했습니다: {exc}")
            else:
                try:
                    if odb.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        _fail("schema_and_integrity", f"{plat} 녹화 DB 무결성 검사 실패")
                    _verify_db_schema(src_rec_schema, odb, "녹화 DB", plat, _fail,
                                      may_add={(t, c) for t, c, _ in rec_store.COMPAT_COLUMNS})
                    ver_row = odb.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                    if ver_row is None or str(ver_row[0]) != str(RECORDER_SCHEMA_VERSION):
                        _fail("schema_and_integrity", f"{plat} 녹화 DB 형식 판 불일치")
                    actual_meta = [(str(k), str(v)) for k, v in odb.execute("SELECT key, value FROM meta ORDER BY key")]
                    if actual_meta != rec_plan.meta_rows:
                        _fail("recorder_rows", f"{plat} 녹화 DB meta 표 불일치")
                    for table in RECORDER_PLATFORM_TABLES:
                        cols = rec_plan.table_columns[table]
                        order_col = "id" if "id" in cols else "platform, channel_id"
                        actual_rows = _read_table_rows(odb, table, cols, order_col)
                        expected_rows = rec_plan.per_platform[plat][table]
                        if actual_rows != expected_rows:
                            _fail(
                                "recorder_rows",
                                f"{plat} 녹화 DB {table} 표 불일치(기대 {len(expected_rows)}줄, 실제 {len(actual_rows)}줄)",
                            )
                    if _has_sqlite_sequence(odb):
                        actual_seq = {
                            str(n): int(s) for n, s in odb.execute("SELECT name, seq FROM sqlite_sequence")
                        }
                    else:
                        actual_seq = {}
                    for table, exp_seq in rec_plan.sequences.items():
                        if exp_seq > 0 and actual_seq.get(table, 0) < exp_seq:
                            _fail("recorder_rows", f"{plat} 녹화 DB {table} 다음 번호(sqlite_sequence) 불일치")

                    # 설정
                    actual_settings = {
                        str(k): str(v) for k, v in odb.execute("SELECT key, value FROM settings ORDER BY key")
                    }
                    expected_settings = settings_plan.per_platform[plat]
                    if actual_settings != expected_settings:
                        missing_k = sorted(set(expected_settings) - set(actual_settings))
                        extra_k = sorted(set(actual_settings) - set(expected_settings))
                        changed_k = sorted(
                            k
                            for k in set(expected_settings) & set(actual_settings)
                            if expected_settings[k] != actual_settings[k]
                        )
                        parts: list[str] = []
                        if missing_k:
                            parts.append(f"누락={','.join(missing_k)}")
                        if extra_k:
                            parts.append(f"초과={','.join(extra_k)}")
                        if changed_k:
                            parts.append(f"값다름={','.join(changed_k)}")
                        _fail("settings", f"{plat} 설정 불일치({'; '.join(parts)})")
                except sqlite3.Error as exc:
                    _fail("schema_and_integrity", f"{plat} 녹화 DB 읽기 오류: {type(exc).__name__}")
                finally:
                    odb.close()

        # 다운로드 DB (원본에 있을 때만 기대한다)
        out_dl_path = plat_dir / dl_layout.INSTANCE_DB_NAME
        if dl_plan is None:
            if out_dl_path.exists():
                _fail("downloads_rows", f"{plat} 다운로드 DB가 원본에 없는데 생성되어 있습니다")
        elif not out_dl_path.is_file():
            _fail("downloads_rows", f"{plat} 다운로드 DB가 없습니다")
        else:
            try:
                odb = _open_readonly(out_dl_path)
            except (UnsettledCopyError, sqlite3.Error) as exc:
                _fail("schema_and_integrity", f"{plat} 다운로드 DB를 열지 못했습니다: {exc}")
            else:
                try:
                    if odb.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        _fail("schema_and_integrity", f"{plat} 다운로드 DB 무결성 검사 실패")
                    assert src_dl_schema is not None
                    _verify_db_schema(
                        src_dl_schema,
                        odb,
                        "다운로드 DB",
                        plat,
                        _fail,
                        expected_layout=expected_dl_layout,
                    )
                    ver_row = odb.execute("PRAGMA user_version").fetchone()
                    if ver_row is None or int(ver_row[0]) != DOWNLOADS_SCHEMA_VERSION:
                        _fail("schema_and_integrity", f"{plat} 다운로드 DB 형식 판 불일치")

                    # 작업·분석과 수집 표는 줄 순서(rowid)까지 원본과 같아야 한다
                    orders = {
                        "downloads": "video, quality, platform",
                        "requests": "owner, key",
                        "logs": "seq",
                    }
                    for table in ("downloads", "records", "requests", "logs") + PLATFORM_COLUMN_TABLES:
                        cols = dl_plan.table_columns[table]
                        actual_rows = _read_table_rows(odb, table, cols, orders.get(table, "rowid"))
                        expected_rows = dl_plan.per_platform[plat][table]
                        if actual_rows == expected_rows:
                            continue
                        if Counter(actual_rows) == Counter(expected_rows):
                            _fail("downloads_rows", f"{plat} 다운로드 DB {table} 표의 줄 순서가 원본과 다릅니다")
                        else:
                            _fail(
                                "downloads_rows",
                                f"{plat} 다운로드 DB {table} 표 불일치(기대 {len(expected_rows)}줄, 실제 {len(actual_rows)}줄)",
                            )
                    if _has_sqlite_sequence(odb):
                        actual_dl_seq = {
                            str(n): int(s) for n, s in odb.execute("SELECT name, seq FROM sqlite_sequence")
                        }
                    else:
                        actual_dl_seq = {}
                    exp_log_seq = dl_plan.logs_seq.get(plat, 0)
                    if exp_log_seq > 0 and actual_dl_seq.get("logs", 0) < exp_log_seq:
                        _fail("downloads_rows", f"{plat} 다운로드 DB logs 다음 번호(sqlite_sequence) 불일치")
                except sqlite3.Error as exc:
                    _fail("schema_and_integrity", f"{plat} 다운로드 DB 읽기 오류: {type(exc).__name__}")
                finally:
                    odb.close()

    # 옮기지 않은 줄이 주인 없는 로그와 합친 중복 패자 줄뿐인지 합계 검증
    if dl_plan is not None:
        expected_dl_total = sum(len(dl_plan.per_platform[p]["downloads"]) for p in targets)
        if expected_dl_total + dl_plan.merged_download_losers != src_dl_counts["downloads"]:
            _fail("downloads_rows", "다운로드 DB downloads 줄 수 합계가 원본과 맞지 않습니다")
        expected_log_total = sum(len(dl_plan.per_platform[p]["logs"]) for p in targets)
        if expected_log_total + dl_plan.orphan_log_rows != src_dl_counts["logs"]:
            _fail("downloads_rows", "다운로드 DB logs 줄 수 합계가 원본과 맞지 않습니다")

    # hub/unclaimed.json 대조
    unclaimed_json_path = out_path / "hub" / UNCLAIMED_JSON_NAME
    if settings_plan.unclaimed_json:
        if not unclaimed_json_path.is_file():
            _fail("settings", f"보관 파일(hub/{UNCLAIMED_JSON_NAME})이 없습니다")
        else:
            try:
                actual_unclaimed = json.loads(unclaimed_json_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _fail("settings", f"보관 파일(hub/{UNCLAIMED_JSON_NAME})을 읽지 못했습니다")
            else:
                if actual_unclaimed != settings_plan.unclaimed_json:
                    _fail("settings", f"보관 파일(hub/{UNCLAIMED_JSON_NAME}) 내용이 기대값과 다릅니다")
    elif unclaimed_json_path.exists():
        _fail("settings", f"예상 밖 보관 파일(hub/{UNCLAIMED_JSON_NAME})이 있습니다")

    generated_seeds: dict[str, dict[str, Any]] = {
        f"{p}/{PLATFORM_LINK_NAME}": {"selection": 1, "selected": p in selected} for p in targets
    }
    generated_seeds[HUB_SETTINGS_SEED_REL] = {"settings": settings_plan.hub_settings_seed}
    for rel, expected in generated_seeds.items():
        path = out_path / rel
        if not path.is_file():
            _fail("files", f"변환 파일({rel})이 없습니다")
            continue
        try:
            actual = _canonical(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError):
            _fail("files", f"변환 파일({rel})을 읽지 못했습니다")
        else:
            if actual != _canonical(expected):
                _fail("files", f"변환 파일({rel}) 내용이 기대값과 다릅니다")

    # (라) 파일 SHA-256 대조
    expected_files: dict[str, Path] = {a.dst_rel: a.src for a in file_plan.actions}
    for rel_dst, src_file in sorted(expected_files.items()):
        dst_file = out_path / rel_dst
        if not dst_file.is_file() or dst_file.is_symlink():
            _fail("files", f"복사되어야 할 파일이 없습니다(범주: {rel_dst.split('/', 1)[0]})")
            continue
        if _sha256_file(src_file) != _sha256_file(dst_file):
            _fail("files", f"복사한 파일의 SHA-256이 원본과 다릅니다(범주: {rel_dst.split('/', 1)[0]})")

    # 출력 폴더에 예상 밖 파일이 없는지 확인
    allowed_generated = {MANIFEST_NAME, *generated_seeds}
    for plat in targets:
        allowed_generated.add(f"{plat}/recorder.sqlite3")
        if has_downloads_db:
            allowed_generated.add(f"{plat}/{dl_layout.INSTANCE_DB_NAME}")
    if settings_plan.unclaimed_json:
        allowed_generated.add(f"hub/{UNCLAIMED_JSON_NAME}")
    actual_rel_files = {p.relative_to(out_path).as_posix() for p in _walk_files(out_path, "출력")}
    unexpected_files = actual_rel_files - set(expected_files) - allowed_generated
    if unexpected_files:
        _fail("files", f"출력 폴더에 예상 밖 파일 {len(unexpected_files)}개가 있습니다")

    # (바) _plan_*과 독립인 보존 다중집합·주인·logs 시퀀스 검사
    _verify_independent(rec_db_path, dl_db_path if has_downloads_db else None, out_path, manifest_data, _fail)

    return {
        "checks": checks,
        "downloads_db_present": has_downloads_db,
        "merged_download_pairs": dl_plan.merged_download_pairs if dl_plan is not None else 0,
        "mismatches": mismatches,
        "ok": not mismatches,
        "orphan_log_jobs": dl_plan.orphan_log_jobs if dl_plan is not None else 0,
        "orphan_log_rows": dl_plan.orphan_log_rows if dl_plan is not None else 0,
        "source_hashes": source_hashes,
        "split_analysis_rows": dl_plan.split_analysis_rows if dl_plan is not None else 0,
        "split_request_rows": dl_plan.split_request_rows if dl_plan is not None else 0,
        "target_platforms": targets,
    }


def format_convert_text(manifest: dict[str, Any]) -> str:
    dl_present = bool(manifest.get("downloads_db_present", True))
    dl_ver = manifest["schema_versions"]["downloads"] if dl_present else "없음"
    dl_hash_raw = manifest["source_hashes"]["downloads_db"]
    dl_hash = f"{dl_hash_raw[:12]}..." if dl_present and isinstance(dl_hash_raw, str) else "없음"
    lines = [
        "[변환 완료]",
        f"  대상 플랫폼: {', '.join(manifest['target_platforms']) or '(없음)'}",
        f"  원본 형식 판: 녹화={manifest['schema_versions']['recorder']} 다운로드={dl_ver}",
        f"  원본 해시: 녹화={manifest['source_hashes']['recorder_db'][:12]}... 다운로드={dl_hash}",
        "  녹화 DB 줄 수:",
    ]
    for table, counts in manifest["recorder_rows"].items():
        lines.append(f"    {table}: {counts}")
    if not dl_present:
        lines.append("  다운로드 DB: 다운로드 DB 없음")
    else:
        lines.append("  다운로드 DB 줄 수:")
        for table, counts in manifest["downloads_rows"].items():
            lines.append(f"    {table}: {counts}")
        tr = manifest["transforms"]
        lines.append(
            f"  변환: 합친받은기록={tr['merged_download_pairs']} 나눈분석={tr['split_analysis_rows']} "
            f"나눈요청={tr['split_request_rows']} 주인없는로그={tr['orphan_log_rows']}(작업 {tr['orphan_log_jobs']})"
        )
    tr = manifest["transforms"]
    if tr["legacy_keys_mapped"]:
        lines.append(f"  옛 이름 설정 변환: {', '.join(tr['legacy_keys_mapped'])}")
    sr = manifest["settings_routing"]
    lines.append(f"  허브로 옮긴 설정 키({len(sr['hub_keys_for_p3'])}개): {', '.join(sr['hub_keys_for_p3'])}")
    fl = manifest["files"]
    lines.append(f"  파일 복사 수: {fl['copied_counts']}")
    if fl["unclaimed_counts"]:
        lines.append(f"  보관(unclaimed) 수: {fl['unclaimed_counts']}")
    if fl["unclaimed_unknown_extensions"]:
        lines.append(f"  모르는 확장(보관): {', '.join(fl['unclaimed_unknown_extensions'])}")
    if fl["unclaimed_nontarget_extensions"]:
        lines.append(f"  비대상 플랫폼 확장(보관): {', '.join(fl['unclaimed_nontarget_extensions'])}")
    return "\n".join(lines)


def format_verify_text(report: dict[str, Any]) -> str:
    dl_note = "" if report.get("downloads_db_present", True) else " (다운로드 DB 없음)"
    lines = [
        f"[대조] 결과={'통과' if report['ok'] else '어긋남'} 대상={', '.join(report['target_platforms']) or '(없음)'}{dl_note}",
        f"  항목: {report['checks']}",
    ]
    if report["mismatches"]:
        lines.append(f"  어긋남 {len(report['mismatches'])}건:")
        for item in report["mismatches"]:
            lines.append(f"    - {item}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m live_recorder.splitmigrate", description="플랫폼 분리 자료 이전 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("preview", help="DB 사본을 읽기 전용으로 점검하고 판정 집계를 출력합니다")
    p.add_argument("--recorder-db", required=True, help="녹화 DB 사본 경로")
    p.add_argument("--downloads-db", required=False, default=None, help="다운로드 DB 사본 경로(없으면 생략 가능)")
    p.add_argument("--json", action="store_true", help="JSON으로 출력합니다")

    c = sub.add_parser("convert", help="옛 자료 폴더 사본을 플랫폼별 새 자료 폴더로 변환합니다")
    c.add_argument("--source", required=True, help="옛 자료 폴더 사본 경로")
    c.add_argument("--out", required=True, help="새 자료 폴더 경로(없거나 비어 있어야 합니다)")
    c.add_argument("--json", action="store_true", help="JSON으로 출력합니다")

    v = sub.add_parser("verify", help="원본 사본과 변환된 새 자료 폴더를 읽기 전용으로 대조합니다")
    v.add_argument("--source", required=True, help="옛 자료 폴더 사본 경로")
    v.add_argument("--out", required=True, help="새 자료 폴더 경로")
    v.add_argument("--json", action="store_true", help="JSON으로 출력합니다")

    for command in (c, v):
        command.add_argument(
            "--disable-platform", action="append", choices=KNOWN_PLATFORMS, default=[],
            help="환경변수로 꺼 두었던 플랫폼 이름입니다(플랫폼마다 한 번씩 적습니다)",
        )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "preview":
        try:
            report = preview_all(args.recorder_db, args.downloads_db)
        except (FileNotFoundError, UnsettledCopyError, sqlite3.Error) as exc:
            print(f"오류: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(format_preview_text(report))
        return EXIT_STOP if report["stop"] else EXIT_OK

    if args.command == "convert":
        try:
            manifest = convert_data_dir(args.source, args.out, disabled_platforms=args.disable_platform)
        except (UsageError, FileNotFoundError, UnsettledCopyError, sqlite3.Error) as exc:
            print(f"오류: {exc}", file=sys.stderr)
            return EXIT_USAGE
        except StopError as exc:
            payload = {"stop": True, "stop_reasons": exc.reasons}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"[판정] 멈춤 ({len(exc.reasons)}건)")
                for reason in exc.reasons:
                    print(f"  - {reason}")
            return EXIT_STOP
        except Exception as exc:
            print(f"오류: 변환에 실패하여 만든 자료를 정리했습니다({type(exc).__name__})", file=sys.stderr)
            return EXIT_FAIL
        if args.json:
            print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(format_convert_text(manifest))
        return EXIT_OK

    if args.command == "verify":
        try:
            report = verify_data_dir(args.source, args.out, disabled_platforms=args.disable_platform)
        except (UsageError, FileNotFoundError, UnsettledCopyError, sqlite3.Error) as exc:
            print(f"오류: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(format_verify_text(report))
        return EXIT_OK if report["ok"] else EXIT_STOP

    parser.error(f"지원하지 않는 명령입니다: {args.command}")
    return EXIT_USAGE
