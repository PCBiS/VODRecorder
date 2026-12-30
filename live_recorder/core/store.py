"""SQLite 저장소.

동기 API다. 코어는 `asyncio.to_thread`로 불러 이벤트 루프를 막지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat as stat_mod
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import secretstore
from .config import ConfigError, Settings, stored_pattern_problem
from .pathguard import guard
from ..instance import scope
from ..platforms import registry
from . import naming
from . import codec as codec_mod
from . import quality as quality_mod

log = logging.getLogger("live_recorder.store")

SCHEMA_VERSION = 5  # 5: 표는 4와 같다. 이전 빌드에서 올라온 것을 알아 확장 설정을 한 번 옮긴다
# v4에서 채널·채널 상태·세션·조작에 플랫폼을 더했다. 옮기기 전 사본의 이름: <DB 파일>.schema<옛 버전>.bak
DEFAULT_PLATFORM = registry.DEFAULT

# 나중에 더한 세션 열. 옛 저장소를 열 때 없는 열만 더한다(기존 행은 빈 값). 값은 열 정의다.
#   v2: time_machine_active
#   v3: quality_label(화질 표시), url_refreshes(주소 갱신 횟수), finalize_retries
#       live_id·title은 처음부터 있던 열이지만, 없는 저장소를 만나도 열리게 함께 검사한다
SESSION_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("live_id", "TEXT"),
    ("title", "TEXT"),
    ("time_machine_active", "INTEGER"),
    ("quality_label", "TEXT"),
    ("url_refreshes", "INTEGER"),
    ("finalize_retries", "INTEGER NOT NULL DEFAULT 0"),
)
# 버전을 올리지 않고 더하는 열(값이 없어도 되는 열만). 열 때마다 없는 것을 더한다.
# 이전 빌드는 이 열을 읽지도 쓰지도 않으므로, 이 열이 생긴 저장소를 이전 빌드로 그대로 열 수 있다.
COMPAT_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("channels", "video_codec", "TEXT"),  # 코덱 우선순위. 비면 기본값(h264)
    ("sessions", "video_codec", "TEXT"),  # 이 파일에 받은 영상 코덱
    ("sessions", "last_seq", "INTEGER"),  # 마지막으로 쓴 영상 조각
    ("sessions", "first_seq", "INTEGER"),  # 처음 쓴 영상 조각
    ("sessions", "archived_at", "TEXT"),
    ("merges", "archived_at", "TEXT"),
    ("merges", "allow_gaps", "INTEGER"),  # MRG. 빈틈을 포함해 잇기로 한 합치기. 이 열이 없던 줄은 비어 있다
    ("sessions", "file_missing_at", "TEXT"),  # 주기 검사에서 파일이 처음 없어진 것을 본 시각
    ("sessions", "deleted_in_app_at", "TEXT"),  # 파일 관리자에서 지운 시각
    ("merges", "file_missing_at", "TEXT"),  # 주기 검사에서 합본 파일이 처음 없어진 것을 본 시각
    ("merges", "deleted_in_app_at", "TEXT"),  # 파일 관리자에서 합본 파일을 지운 시각
)

# 채널 상태
STOPPED = "stopped"  # 정지
WATCHING = "watching"  # 감시
RECORDING = "recording"  # 녹화
FINALIZING = "finalizing"  # 마무리
BACKOFF = "backoff"  # 대기(백오프)
STATE_LABELS = {STOPPED: "정지", WATCHING: "감시", RECORDING: "녹화", FINALIZING: "마무리", BACKOFF: "대기(백오프)"}

# 종료 사유
SOURCE_PAST = "past"  # 방송 처음부터 녹화의 지난 부분

END_BROADCAST = "broadcast_end"
END_USER = "user_stop"
END_STALL = "stalled"
END_ERROR = "error"
END_SHUTDOWN = "server_shutdown"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS channels (
    platform TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    name TEXT NOT NULL,
    output_dir TEXT NOT NULL,
    quality TEXT NOT NULL,
    extension TEXT NOT NULL CHECK (extension IN ('.ts', '.mp4')),
    auto_record INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    video_codec TEXT,
    PRIMARY KEY (platform, channel_id)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS channel_state (
    platform TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    state TEXT NOT NULL,
    live_id TEXT,
    live_title TEXT,
    session_id INTEGER,
    error TEXT,
    error_count INTEGER NOT NULL DEFAULT 0,
    error_flag INTEGER NOT NULL DEFAULT 0,
    skip_live_id TEXT,
    finalizing INTEGER NOT NULL DEFAULT 0,
    last_check_at TEXT,
    last_check TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (platform, channel_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    live_id TEXT,
    title TEXT,
    source TEXT,
    note TEXT,
    time_machine_active INTEGER,
    pid INTEGER,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT,
    end_detail TEXT,
    exit_code INTEGER,
    part_path TEXT,
    final_path TEXT,
    bytes INTEGER,
    media_seconds REAL,
    first_media_time TEXT,
    last_media_time TEXT,
    last_seq INTEGER,
    first_seq INTEGER,
    clean_exit INTEGER NOT NULL DEFAULT 0,
    finalize_status TEXT,
    finalize_detail TEXT,
    output_path TEXT,
    quality_label TEXT,
    url_refreshes INTEGER,
    finalize_retries INTEGER NOT NULL DEFAULT 0,
    platform TEXT NOT NULL DEFAULT '{DEFAULT_PLATFORM}',
    video_codec TEXT,
    file_missing_at TEXT,
    deleted_in_app_at TEXT,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS sessions_channel_v4 ON sessions (platform, channel_id, id);
CREATE TABLE IF NOT EXISTS control (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL,
    done_at TEXT,
    result TEXT,
    platform TEXT NOT NULL DEFAULT '{DEFAULT_PLATFORM}'
);
CREATE TABLE IF NOT EXISTS merges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    live_id TEXT NOT NULL,
    session_ids TEXT NOT NULL,
    output_path TEXT NOT NULL,
    fragment_dir TEXT NOT NULL,
    moved_map TEXT,
    status TEXT NOT NULL,
    detail TEXT,
    auto INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER,
    source_bytes INTEGER,
    media_seconds REAL,
    progress REAL NOT NULL DEFAULT 0.0,
    verify_result TEXT,
    output_renamed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    fragments_deleted_at TEXT,
    file_missing_at TEXT,
    deleted_in_app_at TEXT,
    archived_at TEXT,
    allow_gaps INTEGER
);
CREATE INDEX IF NOT EXISTS merges_group ON merges (platform, channel_id, live_id, id);
"""

# 지난 부분 받기 작업. 버전을 올리지 않고 더하는 표다(이전 빌드는 이 표를 보지 않아 그대로 열 수 있다).
# SCHEMA에 넣지 않는다: 분리 이전 도구가 SCHEMA로 새 저장소를 만들고, 이 표는 옮기지 않는다. 주소·쿠키 열은 두지 않는다
PAST_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS past_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    live_id TEXT NOT NULL CHECK (live_id != ''),
    title TEXT,
    folder TEXT NOT NULL,
    part_path TEXT NOT NULL,
    final_path TEXT NOT NULL,
    quality_label TEXT,
    video_codec TEXT,
    start_seq INTEGER NOT NULL,
    stop_seq INTEGER NOT NULL,
    stop_time TEXT NOT NULL,
    segment_seconds REAL NOT NULL,
    variant TEXT,
    low INTEGER,
    status TEXT NOT NULL DEFAULT 'queued',
    reason TEXT,
    tries INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT,
    deadline_at TEXT,
    pid INTEGER,
    session_id INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    UNIQUE (platform, live_id)
);
"""
PAST_ACTIVE = ("queued", "running", "waiting", "assembling")
PAST_ENDED = ("done", "gave_up", "stopped")
# 만든 뒤 바꿀 수 있는 열. 방송·경로·범위(S·T·d)는 만들 때 값으로 고정이고, 끝난 상태·세션 번호는 finish_past_job만 적는다
PAST_MUTABLE = frozenset({"title", "quality_label", "video_codec", "start_seq", "variant", "low", "status", "reason", "tries",
                          "next_try_at", "deadline_at", "pid", "started_at"})

# v3 → v4. 기본 키가 바뀌는 표는 새로 만들어 옮긴다. 기존 줄은 기본 플랫폼이다
# v3 → v4. 채널·채널 상태는 기본 키가 (플랫폼, 채널 ID)로 바뀌어 새로 만들어 옮기고, 세션·제어 요청은 열을 더한다.
# 기존 줄은 기본 플랫폼(치지직) 몫이다. 옛 표에 없는 열은 새 표의 기본값이 된다
REBUILD_V4 = {
    "channels": "CREATE TABLE channels_v4 (platform TEXT NOT NULL, channel_id TEXT NOT NULL, name TEXT NOT NULL, output_dir TEXT NOT NULL,"
                " quality TEXT NOT NULL, extension TEXT NOT NULL CHECK (extension IN ('.ts', '.mp4')), auto_record INTEGER NOT NULL DEFAULT 1,"
                " created_at TEXT NOT NULL, PRIMARY KEY (platform, channel_id))",
    "channel_state": "CREATE TABLE channel_state_v4 (platform TEXT NOT NULL, channel_id TEXT NOT NULL, state TEXT NOT NULL, live_id TEXT,"
                     " live_title TEXT, session_id INTEGER, error TEXT, error_count INTEGER NOT NULL DEFAULT 0,"
                     " error_flag INTEGER NOT NULL DEFAULT 0, skip_live_id TEXT, finalizing INTEGER NOT NULL DEFAULT 0, last_check_at TEXT,"
                     " last_check TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (platform, channel_id))",
}
ADD_PLATFORM_V4 = ("sessions", "control")


EXTRA_PREFIXES = ("ext:", "platform:")  # 설정 표에 함께 두는 키(확장 설정, 플랫폼 상태)
PLATFORMS_ENABLED_KEY = "platform:enabled"  # 켠 "켜야 쓰는 플랫폼" 목록
PLATFORMS_DISABLED_KEY = "platform:disabled"  # 기본 켜짐 플랫폼 중 끈 목록(없으면 켜진 채)
GATE_KEY = "platform:gate"  # 플랫폼 ID → {"scan": 스캔 주기, "gap": 채널 사이 간격}


class StoreError(Exception):
    pass


class PastFillConsentRequired(StoreError):
    pass


class StoreCorrupt(StoreError):
    pass


class ValidationError(StoreError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _earlier(candidate: str | None, fallback: str) -> str:
    """두 ISO 시각 중 앞선 것. candidate가 비었거나 읽을 수 없으면 fallback."""
    try:
        when = datetime.fromisoformat(candidate) if candidate else None
    except ValueError:
        when = None
    if when is None:
        return fallback
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return min(when.astimezone(timezone.utc), datetime.fromisoformat(fallback)).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Channel:
    channel_id: str
    name: str
    output_dir: str
    quality: str
    extension: str
    auto_record: bool
    platform: str = field(default_factory=registry.default_id)
    video_codec: str = codec_mod.DEFAULT_PREFERENCE  # 코덱 우선순위(h264·hevc·av1·any)


# 저장 폴더로 쓸 수 없는 폴더. 자료 폴더 아래 전체와 로그 폴더 아래 전체.
# 다만 녹화 루트가 자료 폴더 안에 있는 배치는 녹화 루트와 그 하위를 허용한다(비밀 폴더·로그 폴더는 그래도 막는다).
# 설정 저장소를 열 때와 앱이 시작할 때 채운다
_RESERVED_DATA: set[Path] = set()
_RESERVED_TREES: set[Path] = set()


def reserve_dirs(data_dir: Path | None = None, log_dir: Path | None = None) -> None:
    if data_dir:
        real = Path(os.path.realpath(data_dir))
        _RESERVED_DATA.add(real)
        _RESERVED_TREES.add(real / "secrets")
    if log_dir:
        _RESERVED_TREES.add(Path(os.path.realpath(log_dir)))


def reserve_tree(path: Path) -> None:
    """저장 폴더로 쓸 수 없는 폴더를 하나 더한다(그 아래 전체)."""
    _RESERVED_TREES.add(Path(os.path.realpath(path)))


def reserved_paths(record_root: Path, data_dir: Path | None = None, log_dir: Path | None = None,
                   *, hub: bool = False) -> tuple[Path, ...]:
    """녹화 루트 기준으로 저장 폴더가 될 수 없는 자료·로그·비밀 폴더 목록."""
    root = Path(os.path.realpath(record_root))
    data_set = set(_RESERVED_DATA)
    tree_set = set(_RESERVED_TREES)
    if data_dir is not None:
        real = Path(os.path.realpath(data_dir))
        data_set.add(real)
        tree_set.add(real / "secrets")
        if hub:
            tree_set.add(real / "hub")
    if log_dir is not None:
        tree_set.add(Path(os.path.realpath(log_dir)))
    out = [d for d in sorted(data_set) if not _inside(root, d)]
    out.extend(sorted(tree_set))
    return tuple(dict.fromkeys(out))


def _inside(path: Path, top: Path) -> bool:
    return path == top or top in path.parents


def _is_inside_str(path: str, root: str) -> bool:
    if path == root:
        return True
    return path.startswith(root.rstrip(os.sep) + os.sep)


def _realpath_cached(raw: str, cache: dict[str, str]) -> str:
    parent, name = os.path.split(os.path.normpath(raw))
    if not name:
        real = cache.get(parent)
        if real is None:
            real = cache[parent] = os.path.realpath(parent)
        return real
    real_parent = cache.get(parent)
    if real_parent is None:
        real_parent = cache[parent] = os.path.realpath(parent)
    return os.path.join(real_parent, name)


def session_check_path(session: dict[str, Any]) -> str | None:
    """파일 존재 여부를 확인할 세션 파일 경로. 열린 세션·마무리 전·건너뛴 세션은 None."""
    if session.get("ended_at") is None:
        return None
    fstat = session.get("finalize_status")
    if fstat in ("pending", "running", "skipped"):
        return None
    if fstat == "failed" and not session.get("output_path"):
        return None
    raw = session.get("output_path") or session.get("final_path")
    return str(raw) if raw else None


def is_existing_file(raw: str | None, cache: dict[str, bool] | None = None) -> bool:
    """일반 파일(심볼릭 링크가 가리키는 일반 파일 포함)이 디스크에 있는지 확인한다."""
    if not raw:
        return False
    if cache is not None and raw in cache:
        return cache[raw]
    try:
        ok = stat_mod.S_ISREG(os.stat(raw).st_mode)
    except OSError:
        ok = False
    if cache is not None:
        cache[raw] = ok
    return ok


def _platform_bound(record_root: Path, own: str) -> Path:
    """`<녹화 루트>/<플랫폼>` 경계를 구한다. 링크이거나 위치가 벗어나면 ValidationError."""
    root = Path(os.path.realpath(record_root))
    raw_bound = root / own
    if raw_bound.is_symlink():
        raise ValidationError(f"저장 폴더가 이 플랫폼의 폴더({own}/) 밖입니다")
    bound = Path(os.path.realpath(raw_bound))
    if bound != raw_bound or (bound != root and root not in bound.parents):
        raise ValidationError(f"저장 폴더가 이 플랫폼의 폴더({own}/) 밖입니다")
    return bound


def output_root(record_root: Path) -> Path:
    """저장 폴더 상한. 플랫폼 역할이면 `<녹화 루트>/<플랫폼>`, 역할 없는 실행은 `<녹화 루트>`."""
    root = Path(record_root)
    own = scope.platform()
    return _platform_bound(root, own) if own else root


def resolve_output_dir(record_root: Path, value: str, *, scoped: bool = True) -> Path:
    """녹화 루트 아래만 받는다. 플랫폼 역할(scoped=True)에서는 `<녹화 루트>/<플랫폼>` 아래로 좁힌다.
    `..`과 상한 밖 경로, 자료·로그 폴더(와 그 아래)는 거부한다. 상한 자체는 받는다."""
    if not value or "\x00" in value:
        raise ValidationError("저장 폴더가 비었습니다")
    raw = Path(value)
    if ".." in raw.parts:
        raise ValidationError("저장 폴더에 '..'을 쓸 수 없습니다")
    root = Path(os.path.realpath(record_root))
    cand = raw if raw.is_absolute() else root / raw
    resolved = Path(os.path.realpath(cand))  # 심볼릭 링크를 풀고 본다
    own = scope.platform() if scoped else None
    if own:
        bound = _platform_bound(root, own)
        if resolved != bound and bound not in resolved.parents:
            raise ValidationError(f"저장 폴더가 이 플랫폼의 폴더({own}/) 밖입니다")
    elif resolved != root and root not in resolved.parents:
        raise ValidationError("저장 폴더가 녹화 루트 밖입니다")
    in_data = any(_inside(resolved, d) and not _inside(root, d) for d in _RESERVED_DATA)
    if resolved != root and (in_data or any(_inside(resolved, r) for r in _RESERVED_TREES)):
        raise ValidationError("저장 폴더로 자료 폴더나 로그 폴더를 쓸 수 없습니다")
    return resolved


def output_dir_problem(record_root: Path, value: str, *, scoped: bool = True) -> str | None:
    """저장 폴더가 상한 안인지 검사해 문제 문장을 돌려준다. 정상이면 None."""
    try:
        resolve_output_dir(record_root, value, scoped=scoped)
    except ValidationError as e:
        return str(e)
    return None


def normalize_codec_preference(value: object) -> str:
    """채널의 코덱 우선순위. 비면 기본값."""
    try:
        return codec_mod.normalize_preference(value)
    except ValueError as e:
        raise ValidationError(str(e)) from None


def _stored_codec_preference(value: object) -> str:
    """저장된 값을 읽는다. 비었거나 모르는 값이면 기본값으로 읽는다(멈추지 않는다)."""
    try:
        return codec_mod.normalize_preference(value)
    except ValueError:
        return codec_mod.DEFAULT_PREFERENCE


def normalize_extension(value: str) -> str:
    ext = (value or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    if ext not in (".ts", ".mp4"):
        raise ValidationError("확장자는 .ts 또는 .mp4입니다")
    return ext


class Store:
    def __init__(self, path: Path, record_root: Path, telegram_path: Path | None = None):
        self.path = Path(path)
        self.record_root = Path(record_root)
        reserve_dirs(self.path.parent)  # 설정 저장소가 든 자료 폴더
        self.telegram_path = telegram_path
        self._lock = threading.RLock()
        existed = self.path.exists() and self.path.stat().st_size > 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
            self._db.row_factory = sqlite3.Row
            if existed:
                rows = self._db.execute("PRAGMA quick_check").fetchall()
                if [r[0] for r in rows] != ["ok"]:
                    raise StoreCorrupt(f"저장소 검사 실패: {self.path}")
                legacy_ver = self._version()
                if legacy_ver is not None and legacy_ver <= 3 and scope.platform() not in (None, DEFAULT_PLATFORM):
                    self._db.close()
                    raise StoreError(
                        f"플랫폼 역할({scope.platform()})에서는 플랫폼 열이 없는 옛 저장소(v{legacy_ver})를 열 수 없습니다. "
                        "자료 이전 도구로 먼저 옮기십시오"
                    )
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            version = self._version() if existed else None
            if version is not None and version > SCHEMA_VERSION:
                raise StoreError(f"모르는 저장소 버전: {version}")
            if version is not None and version < SCHEMA_VERSION:
                self._migrate(version)
            self._db.executescript(SCHEMA + PAST_JOBS_SCHEMA)
            self._ensure_compat_columns()
            if self._version() is None:
                self._db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            self._ensure_installed_at()
        except sqlite3.DatabaseError as e:
            # 열리지 않으면 멈춘다. 빈 상태로 조용히 뜨지 않는다.
            raise StoreCorrupt(f"저장소를 열 수 없습니다: {self.path}: {e}") from e
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._pattern_warned: str | None = None
        self.handoff_hooks: list[Callable[[], None]] = []
        if scope.platform() is not None:
            self._ensure_handoffs_table(self._db)
        self.filename_pattern_problem()  # 뜰 때 저장된 패턴을 쓸 수 없으면 경고를 남긴다

    @staticmethod
    def _ensure_handoffs_table(db: sqlite3.Connection) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS handoffs ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " key TEXT NOT NULL UNIQUE,"
            " session_id INTEGER NOT NULL,"
            " path TEXT NOT NULL,"
            " size INTEGER NOT NULL,"
            " mtime_ns INTEGER NOT NULL,"
            " kind TEXT NOT NULL,"
            " state TEXT NOT NULL DEFAULT 'pending',"
            " job TEXT,"
            " created_at REAL NOT NULL,"
            " updated_at REAL NOT NULL,"
            " finished_at REAL)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS handoffs_pending ON handoffs (state, created_at, id)")

    def _has_handoffs_table(self) -> bool:
        return self._one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoffs'") is not None

    def _ensure_compat_columns(self) -> None:
        """버전과 상관없이 없는 열만 더한다. 기존 행은 빈 값이다."""
        for table, name, decl in COMPAT_COLUMNS:
            cols = {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}
            if name not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def _ensure_installed_at(self) -> None:
        """처음 설치한 시각을 한 번만 적는다. 이 값이 없던 저장소는 가장 이른 채널 등록·녹화 시작 시각으로 채운다."""
        if self._db.execute("SELECT 1 FROM meta WHERE key='installed_at'").fetchone():
            return
        row = self._db.execute("SELECT MIN(t) FROM (SELECT MIN(created_at) AS t FROM channels"
                               " UNION ALL SELECT MIN(started_at) FROM sessions)").fetchone()
        self._db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('installed_at', ?)", (_earlier(row[0], now_iso()),))

    def _version(self) -> int | None:
        has_meta = self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if not has_meta:
            has_channels = self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channels'").fetchone()
            return 1 if has_channels else None
        row = self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else None

    def backup_path(self, version: int) -> Path:
        """옮기기 전 사본: 같은 폴더의 `<파일 이름>.schema<옛 버전>.bak`."""
        return self.path.with_name(f"{self.path.name}.schema{version}.bak")

    def _migrate(self, version: int) -> None:
        """옛 형식에서 옮긴다. 먼저 사본(0600, 한 번만)을 남기고, 한 트랜잭션으로 옮긴다. 실패하면 원래대로 두고 멈춘다."""
        if version <= 3 and scope.platform() not in (None, DEFAULT_PLATFORM):
            raise StoreError(
                f"플랫폼 역할({scope.platform()})에서는 플랫폼 열이 없는 옛 저장소(v{version})를 열 수 없습니다. "
                "자료 이전 도구로 먼저 옮기십시오"
            )
        backup = self.backup_path(version)
        if not backup.exists():
            target = sqlite3.connect(backup)
            try:
                self._db.backup(target)
            finally:
                target.close()
            os.chmod(backup, 0o600)
            log.info("저장소를 옮기기 전 사본을 남겼다", extra={"event": "store_backup", "from_version": version})
        try:
            with self.tx() as db:
                if version in (1, 2):  # v1·v2 → v3: 없는 세션 열을 더한다. 기존 행은 빈 값(기본값)이다
                    cols = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
                    for name, decl in SESSION_ADDED_COLUMNS:
                        if name not in cols:
                            db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {decl}")
                if version <= 3:  # v3 → v4: 플랫폼
                    self._migrate_v4(db)
                if version <= 4:  # v4 → v5: 이전 빌드의 켜고 끄기·설정 키를 확장 몫으로. 확장이 정한 대로 옮긴다
                    from .extensions import upgrade_legacy_settings

                    upgrade_legacy_settings(db, version)
                db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (str(SCHEMA_VERSION),))
        except sqlite3.DatabaseError as e:
            log.error("저장소를 새 형식으로 옮기지 못했다. 원래대로 두었다",
                      extra={"event": "store_migration_failed", "from_version": version, "reason": type(e).__name__})
            raise StoreError(f"저장소를 새 형식으로 옮기지 못했습니다(원래대로 두었습니다): {e}") from None
        log.info("저장소를 새 형식으로 옮겼다", extra={"event": "store_migrated", "from_version": version})

    @staticmethod
    def _migrate_v4(db: sqlite3.Connection) -> None:
        def columns(table: str) -> list[str]:
            return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]

        for table, create in REBUILD_V4.items():
            if not columns(table):
                continue  # 옛 저장소에 없던 표는 아래 SCHEMA가 새로 만든다
            db.execute(create)
            keep = [c for c in columns(f"{table}_v4") if c != "platform" and c in columns(table)]
            names = ", ".join(keep)
            db.execute(f"INSERT INTO {table}_v4 (platform, {names}) SELECT ?, {names} FROM {table}", (DEFAULT_PLATFORM,))
            db.execute(f"DROP TABLE {table}")
            db.execute(f"ALTER TABLE {table}_v4 RENAME TO {table}")
        for table in ADD_PLATFORM_V4:
            cols = columns(table)
            if cols and "platform" not in cols:
                db.execute(f"ALTER TABLE {table} ADD COLUMN platform TEXT NOT NULL DEFAULT '{DEFAULT_PLATFORM}'")
        db.execute("DROP INDEX IF EXISTS sessions_channel")

    def filename_pattern_problem(self) -> tuple[str, str] | None:
        """저장된 파일명 패턴을 쓸 수 없으면 (저장된 값, 까닭). 그때는 기본 패턴을 쓴다. 저장된 값은 고치지 않는다.
        같은 값에는 경고를 한 번만 남긴다."""
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key='filename_pattern'").fetchone()
        if row is None:
            return None
        try:
            stored = json.loads(row[0])
        except ValueError:
            stored = row[0]
        problem = stored_pattern_problem(stored)
        if problem is None:
            return None
        stored = str(stored)
        if self._pattern_warned != stored:
            self._pattern_warned = stored
            log.warning("저장된 파일명 패턴을 쓸 수 없어 기본 패턴을 쓴다", extra={"event": "filename_pattern_invalid"})
        return stored, problem

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def tx(self, *, full: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            # 덩어리를 지우기 전 등록 커밋만 디스크에 확정한다. 연결 설정은 잠금 안에서 되돌린다.
            if full:
                previous = self._db.execute("PRAGMA synchronous").fetchone()[0]
                self._db.execute("PRAGMA synchronous=FULL")
            try:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    yield self._db
                    self._db.execute("COMMIT")
                except BaseException:
                    if self._db.in_transaction:
                        self._db.execute("ROLLBACK")
                    raise
            finally:
                if full:
                    self._db.execute(f"PRAGMA synchronous={previous}")

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    @staticmethod
    def _owned_where(condition: str = "", args: tuple = ()) -> tuple[str, tuple]:
        """플랫폼 열이 있는 표에서 이 프로세스가 다룰 행의 WHERE 절."""
        if own := scope.platform():
            condition = f"({condition}) AND platform=?" if condition else "platform=?"
            args += (own,)
        return (f" WHERE {condition}" if condition else ""), args

    def foreign_platform_counts(self, platform: str) -> dict[str, dict[str, int]]:
        """시작 로그에 넣을 다른 플랫폼의 채널·세션 수. 행 본문은 읽지 않는다."""
        rows = self._all(
            "SELECT platform, 'channels' AS kind, COUNT(*) AS n FROM channels WHERE platform != ? GROUP BY platform"
            " UNION ALL SELECT platform, 'sessions', COUNT(*) FROM sessions WHERE platform != ? GROUP BY platform"
            " ORDER BY platform, kind", (platform, platform),
        )
        counts: dict[str, dict[str, int]] = {}
        for row in rows:
            counts.setdefault(row["platform"], {"channels": 0, "sessions": 0})[row["kind"]] = row["n"]
        return counts

    # ---- 채널 ----
    @staticmethod
    def _channel(row: sqlite3.Row) -> Channel:
        return Channel(row["channel_id"], row["name"], row["output_dir"], row["quality"], row["extension"], bool(row["auto_record"]),
                       row["platform"], _stored_codec_preference(row["video_codec"]))

    def resolve_platform(self, channel_id: str, platform: str | None) -> str:
        """플랫폼을 적지 않은 요청: 그 채널 ID를 가진 채널의 플랫폼(기본 플랫폼 먼저). 없으면 기본 플랫폼."""
        if scope.platform() is not None:
            return scope.select(platform, DEFAULT_PLATFORM)
        if platform:
            return platform
        row = self._one("SELECT platform FROM channels WHERE channel_id=? ORDER BY platform != ? LIMIT 1",
                        (channel_id, DEFAULT_PLATFORM))
        return row["platform"] if row else DEFAULT_PLATFORM

    def add_channel(self, channel_id: str, name: str, output_dir: str | None = None, quality: str = "best",
                    extension: str = ".mp4", auto_record: bool = True, platform: str | None = None,
                    video_codec: str | None = None) -> Channel:
        platform = scope.select(platform, DEFAULT_PLATFORM)
        plat = registry.find(platform)
        if plat is None:
            raise ValidationError(f"모르는 플랫폼입니다: {platform}")
        channel_id = (channel_id or "").strip()
        if plat.valid_channel_id(channel_id.lower()):
            channel_id = channel_id.lower()
        if not plat.valid_channel_id(channel_id):
            raise ValidationError(plat.channel_id_error)
        name = (name or "").strip()
        if not name:
            raise ValidationError("표시 이름이 비었습니다")
        if not (output_dir or "").strip():
            output_dir = self.default_output_dir(plat.id, channel_id, name)
        folder = resolve_output_dir(self.record_root, output_dir)
        ext = normalize_extension(extension)
        self._check_ts_needs_remux(ext)
        codec_pref = normalize_codec_preference(video_codec)
        try:
            with self.tx() as db:
                db.execute(
                    "INSERT INTO channels (platform, channel_id, name, output_dir, quality, extension, auto_record, created_at,"
                    " video_codec) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (platform, channel_id, name, str(folder), quality_mod.normalize(quality), ext, int(bool(auto_record)), now_iso(),
                     codec_pref),
                )
        except sqlite3.IntegrityError:
            raise ValidationError("이미 등록된 채널 ID입니다") from None
        return self.get_channel(channel_id, platform)  # type: ignore[return-value]

    def default_output_dir(self, platform_id: str, channel_id: str, name: str) -> str:
        """저장 폴더를 비워 두었을 때: `<플랫폼 식별자>/<채널 이름>`(녹화 루트 기준). 플랫폼 폴더 이름은 플랫폼 모듈의
        식별자 그대로다. 채널 이름은 표시 이름에 파일 이름 규칙을 건 것이고, 비거나 `.`·`..`이면 채널 ID다.
        같은 폴더를 다른 채널이 이미 쓰면 `<채널 이름>_<채널 ID 앞 8자>`. 더할 때 한 번 정해 저장한다(이름을 바꿔도 따라가지 않는다)."""
        part = naming.sanitize(name).rstrip(".").strip()
        part = naming._truncate_bytes(part, 200).rstrip(". ")  # 폴더 이름의 255바이트 안(뒤에 _ID 8자를 붙일 자리도 남긴다)
        if part in ("", ".", ".."):
            part = channel_id
        candidate = f"{platform_id}/{part}"
        taken = {row["output_dir"] for row in self._all("SELECT output_dir FROM channels")}
        if str(resolve_output_dir(self.record_root, candidate)) in taken:
            candidate = f"{platform_id}/{part}_{channel_id[:8]}"
        return candidate

    def update_channel(self, channel_id: str, platform: str | None = None, **changes: Any) -> Channel:
        platform = self.resolve_platform(channel_id, platform)
        allowed = {"name", "output_dir", "quality", "extension", "auto_record", "video_codec"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValidationError(f"바꿀 수 없는 항목: {sorted(unknown)}")  # 채널 ID는 못 바꾼다
        sets, args = [], []
        if not str(changes.get("output_dir", "x") or "").strip():
            changes.pop("output_dir")  # 수정에서 빈 폴더는 "바꾸지 않음"
        for key, value in changes.items():
            if key == "name":
                value = (value or "").strip()
                if not value:
                    raise ValidationError("표시 이름이 비었습니다")
            elif key == "output_dir":
                value = str(resolve_output_dir(self.record_root, value))
            elif key == "quality":
                value = quality_mod.normalize(value)
            elif key == "extension":
                value = normalize_extension(value)
                self._check_ts_needs_remux(value)
            elif key == "auto_record":
                value = int(bool(value))
            elif key == "video_codec":
                value = normalize_codec_preference(value)
            sets.append(f"{key}=?")
            args.append(value)
        if sets:
            with self.tx() as db:
                cur = db.execute(f"UPDATE channels SET {', '.join(sets)} WHERE platform=? AND channel_id=?",
                                 (*args, platform, channel_id))
                if cur.rowcount == 0:
                    raise ValidationError("없는 채널입니다")
        ch = self.get_channel(channel_id, platform)
        if ch is None:
            raise ValidationError("없는 채널입니다")
        return ch

    def _check_ts_needs_remux(self, ext: str) -> None:
        """변환을 끈 채 `.ts`를 고르는 조합은 거부한다. 받은 파일은 조각난 MP4라서다."""
        if ext == ".ts" and not self.get_settings().remux_enabled:
            raise ValidationError("마무리 변환이 꺼져 있으면 확장자 .ts를 쓸 수 없습니다")

    def delete_channel(self, channel_id: str, platform: str | None = None) -> None:
        platform = self.resolve_platform(channel_id, platform)
        with self.tx() as db:
            db.execute("DELETE FROM channels WHERE platform=? AND channel_id=?", (platform, channel_id))
            db.execute("DELETE FROM channel_state WHERE platform=? AND channel_id=?", (platform, channel_id))

    def get_channel(self, channel_id: str, platform: str | None = None) -> Channel | None:
        if scope.platform() is not None:
            platform = scope.select(platform, DEFAULT_PLATFORM)
        if platform:
            row = self._one("SELECT * FROM channels WHERE platform=? AND channel_id=?", (platform, channel_id))
        else:
            row = self._one("SELECT * FROM channels WHERE channel_id=? ORDER BY platform != ? LIMIT 1", (channel_id, DEFAULT_PLATFORM))
        return self._channel(row) if row else None

    def list_channels(self) -> list[Channel]:
        where, args = self._owned_where()
        return [self._channel(r) for r in self._all(f"SELECT * FROM channels{where} ORDER BY created_at, platform, channel_id", args)]

    # ---- 설정 ----
    def get_settings(self) -> Settings:
        stored = {r["key"]: json.loads(r["value"]) for r in self._all("SELECT key, value FROM settings")}
        return Settings.from_mapping(stored)

    def set_settings(self, changes: dict[str, Any], *, past_fill_agree: bool = False,
                     past_start_agree: bool = False) -> Settings:
        """전부 검증한 뒤 한 트랜잭션으로 쓴다. 넘기지 않은 키는 그대로 둔다."""
        clean = {k: Settings.validate(k, v) for k, v in changes.items()}
        if clean.get("remux_enabled") is False:
            ts = [c.name for c in self.list_channels() if c.extension == ".ts"]
            if ts:
                raise ConfigError("확장자가 .ts인 채널이 있어 마무리 변환을 끌 수 없습니다: " + ", ".join(ts))
        if clean.get("notify_enabled") is True and self.telegram_path is not None:
            secret = secretstore.telegram_load(self.telegram_path)
            if not secret.get("bot_token") or not secret.get("chat_id"):
                raise ConfigError("봇 토큰과 chat_id를 먼저 저장해야 알림을 켤 수 있습니다")
        agreed = []
        with self.tx() as db:
            for key, agree in (("past_fill_seconds", past_fill_agree), ("past_start_hours", past_start_agree)):
                if not clean.get(key):
                    continue
                row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                if not (row and json.loads(row[0])):  # 꺼진 것을 켤 때마다 동의를 받는다
                    if agree is not True:
                        raise PastFillConsentRequired(key)
                    agreed.append(key)
            for k, v in clean.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (k, json.dumps(v)))
        if "past_fill_seconds" in agreed:
            log.info("끊긴 구간 메우기 위험 고지에 동의했습니다", extra={"event": "past_fill_consent"})
        if "past_start_hours" in agreed:
            log.info("방송 처음부터 녹화 위험 고지에 동의했습니다", extra={"event": "past_start_consent"})
        return self.get_settings()

    # ---- 설정 표의 다른 값(확장) ----
    # `ext:`로 시작하는 키는 Settings 밖이다. get_settings는 읽지 않는다
    def enabled_platforms(self) -> list[str]:
        """켠 "켜야 쓰는 플랫폼"의 ID. 키가 없으면(처음 설치, 이전 빌드의 저장소) 아무것도 켜지 않은 것이다."""
        value = self.get_extra(PLATFORMS_ENABLED_KEY, [])
        return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []

    def set_platform_enabled(self, platform_id: str, on: bool) -> None:
        platform_id = scope.select(platform_id, platform_id)
        current = [x for x in self.enabled_platforms() if x != platform_id]
        self.set_extra({PLATFORMS_ENABLED_KEY: current + ([platform_id] if on else [])})

    def disabled_platforms(self) -> list[str]:
        """기본은 켜져 있고 끌 수 있는 플랫폼의 끈 기록. 키가 없으면 아무것도 끄지 않은 것이다."""
        value = self.get_extra(PLATFORMS_DISABLED_KEY, [])
        return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []

    def set_platform_disabled(self, platform_id: str, off: bool) -> None:
        platform_id = scope.select(platform_id, platform_id)
        current = [x for x in self.disabled_platforms() if x != platform_id]
        self.set_extra({PLATFORMS_DISABLED_KEY: current + ([platform_id] if off else [])})

    def gate_settings(self, platform_id: str) -> dict[str, float]:
        """플랫폼의 스캔 주기와 채널 사이 간격. 저장한 값이 없으면 초깃값: 스캔 주기는 이전 빌드의 전역 확인 주기
        (`check_interval`, 저장돼 있을 때. 올라올 때 옮기는 규칙)나 기본 60초, 채널 사이 간격은 기본 15초."""
        from . import gate as gate_mod

        stored = self.get_extra(GATE_KEY, {}) or {}
        mine = stored.get(platform_id) if isinstance(stored, dict) else None
        mine = mine if isinstance(mine, dict) else {}
        legacy = self._one("SELECT value FROM settings WHERE key='check_interval'")
        scan = mine.get("scan")
        if not isinstance(scan, (int, float)) or isinstance(scan, bool):
            scan = gate_mod.DEFAULT_SCAN
            if legacy is not None:
                try:
                    scan = gate_mod.validate_scan(json.loads(legacy["value"]))
                except (ValueError, TypeError):
                    scan = gate_mod.DEFAULT_SCAN
        gap = mine.get("gap")
        if not isinstance(gap, (int, float)) or isinstance(gap, bool):
            gap = gate_mod.DEFAULT_GAP
        return {"scan": float(scan), "gap": float(gap)}

    def set_gate_settings(self, platform_id: str, scan: float | None = None, gap: float | None = None) -> dict[str, float]:
        from . import gate as gate_mod

        platform_id = scope.select(platform_id, platform_id)
        current = self.gate_settings(platform_id)
        if scan is not None:
            current["scan"] = gate_mod.validate_scan(scan)
        if gap is not None:
            current["gap"] = gate_mod.validate_gap(gap)
        stored = self.get_extra(GATE_KEY, {}) or {}
        stored = dict(stored) if isinstance(stored, dict) else {}
        stored[platform_id] = current
        self.set_extra({GATE_KEY: stored})
        return current

    def get_extra(self, key: str, default: Any = None) -> Any:
        if not key.startswith(EXTRA_PREFIXES):
            raise KeyError(key)
        row = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_extra(self, values: dict[str, Any]) -> None:
        if not all(k.startswith(EXTRA_PREFIXES) for k in values):
            raise KeyError("ext:·platform: 키만 쓸 수 있습니다")
        with self.tx() as db:
            for k, v in values.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (k, json.dumps(v)))

    # ---- 채널 상태 ----
    def set_state(self, channel_id: str, state: str | None = None, platform: str | None = None, **fields: Any) -> None:
        platform = self.resolve_platform(channel_id, platform)
        allowed = {"live_id", "live_title", "session_id", "error", "error_count", "error_flag", "skip_live_id",
                   "last_check_at", "last_check"}
        bad = set(fields) - allowed
        if bad:
            raise StoreError(f"모르는 상태 항목: {bad}")
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO channel_state (platform, channel_id, state, updated_at) VALUES (?, ?, ?, ?)",
                       (platform, channel_id, state or STOPPED, now_iso()))
            sets, args = ["updated_at=?"], [now_iso()]
            if state is not None:
                sets.append("state=?")
                args.append(state)
            for k, v in fields.items():
                sets.append(f"{k}=?")
                args.append(v)
            db.execute(f"UPDATE channel_state SET {', '.join(sets)} WHERE platform=? AND channel_id=?", (*args, platform, channel_id))

    def add_finalizing(self, channel_id: str, delta: int, platform: str | None = None) -> None:
        platform = self.resolve_platform(channel_id, platform)
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO channel_state (platform, channel_id, state, updated_at) VALUES (?, ?, ?, ?)",
                       (platform, channel_id, STOPPED, now_iso()))
            db.execute("UPDATE channel_state SET finalizing=MAX(0, finalizing+?), updated_at=? WHERE platform=? AND channel_id=?",
                       (delta, now_iso(), platform, channel_id))

    def reset_runtime_state(self) -> None:
        """기동할 때. 지난 실행의 진행 표시를 지운다. 건너뛸 방송 ID(live_id)는 남긴다."""
        where, args = self._owned_where(args=(STOPPED, now_iso()))
        with self.tx() as db:
            db.execute(f"UPDATE channel_state SET state=?, session_id=NULL, finalizing=0, updated_at=?{where}", args)

    def get_state(self, channel_id: str, platform: str | None = None) -> dict[str, Any]:
        platform = self.resolve_platform(channel_id, platform)
        row = self._one("SELECT * FROM channel_state WHERE platform=? AND channel_id=?", (platform, channel_id))
        if row is None:
            return {"channel_id": channel_id, "platform": platform, "state": STOPPED, "live_id": None, "live_title": None, "session_id": None,
                    "error": None, "error_count": 0, "error_flag": 0, "skip_live_id": None, "finalizing": 0,
                    "last_check_at": None, "last_check": None, "updated_at": None}
        return dict(row)

    @staticmethod
    def display_state(state_row: dict[str, Any]) -> str:
        """녹화 중이 아니고 마무리가 돌고 있으면 '마무리'로 보인다."""
        st = state_row["state"]
        if state_row.get("finalizing") and st != RECORDING:
            return FINALIZING
        return st

    # ---- 녹화 세션 ----
    def create_session(self, **fields: Any) -> int:
        fields.setdefault("started_at", now_iso())
        if scope.platform() is not None or not fields.get("platform"):
            fields["platform"] = self.resolve_platform(fields.get("channel_id", ""), fields.get("platform"))
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with self.tx() as db:
            cur = db.execute(f"INSERT INTO sessions ({cols}) VALUES ({marks})", tuple(fields.values()))
            return int(cur.lastrowid)

    def update_session(self, session_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        if scope.platform() is not None and "platform" in fields:
            fields["platform"] = scope.select(fields["platform"], DEFAULT_PLATFORM)
        where, args = self._owned_where("id=?", (*fields.values(), session_id))
        with self.tx() as db:
            db.execute(f"UPDATE sessions SET {sets}{where}", args)

    def finish_finalize(
        self,
        session_id: int,
        status: str,
        detail: str | None,
        output: str | Path | None,
        *,
        handoff: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> str | None:
        """마무리의 끝 상태를 기록한다. 플랫폼 역할의 성공이면 같은 트랜잭션에서 인계 줄을 넣는다."""
        output_str = str(output) if output else None
        own = scope.platform()
        key: str | None = None
        wake = False
        where, args = self._owned_where("id=?", (status, detail, output_str, session_id))
        with self.tx() as db:
            db.execute(f"UPDATE sessions SET finalize_status=?, finalize_detail=?, output_path=?{where}", args)
            if own is not None and status == "done" and handoff is not None:
                row = db.execute(
                    "SELECT finalize_retries FROM sessions WHERE id=? AND platform=?",
                    (session_id, own),
                ).fetchone()
                if row is not None:
                    self._ensure_handoffs_table(db)
                    retries = int(row["finalize_retries"] or 0)
                    key = f"{own}:{session_id}:{retries}"
                    rel_path = str(handoff["path"])
                    size = int(handoff["size"])
                    mtime_ns = int(handoff["mtime_ns"])
                    kind = str(handoff.get("kind") or "recording")
                    ts = time.time() if now is None else float(now)
                    existing = db.execute(
                        "SELECT path, size, mtime_ns, state FROM handoffs WHERE key=?",
                        (key,),
                    ).fetchone()
                    if existing is None:
                        db.execute(
                            "INSERT INTO handoffs"
                            " (key, session_id, path, size, mtime_ns, kind, state, job, created_at, updated_at, finished_at)"
                            " VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?, NULL)",
                            (key, session_id, rel_path, size, mtime_ns, kind, ts, ts),
                        )
                        wake = True
                    elif (existing["path"], int(existing["size"]), int(existing["mtime_ns"])) != (rel_path, size, mtime_ns):
                        db.execute(
                            "UPDATE handoffs SET session_id=?, path=?, size=?, mtime_ns=?, kind=?,"
                            " state='pending', job=NULL, updated_at=?, finished_at=NULL WHERE key=?",
                            (session_id, rel_path, size, mtime_ns, kind, ts, key),
                        )
                        wake = True
                    elif existing["state"] == "pending":
                        wake = True
        if wake:
            for hook in tuple(self.handoff_hooks):
                try:
                    hook()
                except Exception as exc:  # noqa: BLE001
                    log.warning("후처리 인계 알림 훅 실행 실패: %s", type(exc).__name__,
                                extra={"event": "handoff_hook_failed", "reason": type(exc).__name__})
        return key

    def pending_handoffs(self, limit: int | None = 50) -> list[dict[str, Any]]:
        """아직 보내지 않은 인계 줄을 오래된 것부터 돌려준다."""
        if scope.platform() is None or not self._has_handoffs_table():
            return []
        if limit is not None:
            if limit <= 0:
                return []
            rows = self._all(
                "SELECT id, key, session_id, path, size, mtime_ns, kind, state, job, created_at, updated_at, finished_at"
                " FROM handoffs WHERE state='pending' ORDER BY created_at, id LIMIT ?",
                (limit,),
            )
        else:
            rows = self._all(
                "SELECT id, key, session_id, path, size, mtime_ns, kind, state, job, created_at, updated_at, finished_at"
                " FROM handoffs WHERE state='pending' ORDER BY created_at, id",
            )
        return [dict(r) for r in rows]

    def get_handoff(self, key: str) -> dict[str, Any] | None:
        if scope.platform() is None or not self._has_handoffs_table():
            return None
        row = self._one(
            "SELECT id, key, session_id, path, size, mtime_ns, kind, state, job, created_at, updated_at, finished_at"
            " FROM handoffs WHERE key=?",
            (key,),
        )
        return dict(row) if row is not None else None

    def list_handoffs(self) -> list[dict[str, Any]]:
        if scope.platform() is None or not self._has_handoffs_table():
            return []
        rows = self._all(
            "SELECT id, key, session_id, path, size, mtime_ns, kind, state, job, created_at, updated_at, finished_at"
            " FROM handoffs ORDER BY created_at, id",
        )
        return [dict(r) for r in rows]

    def mark_handoff_accepted(
        self,
        key: str,
        *,
        path: str,
        size: int,
        mtime_ns: int,
        job: str | None = None,
        now: float | None = None,
    ) -> bool:
        if scope.platform() is None or not self._has_handoffs_table():
            return False
        ts = time.time() if now is None else float(now)
        with self.tx() as db:
            cur = db.execute(
                "UPDATE handoffs SET state='accepted', job=?, updated_at=?, finished_at=?"
                " WHERE key=? AND state='pending' AND path=? AND size=? AND mtime_ns=?",
                (job, ts, ts, key, path, size, mtime_ns),
            )
            return cur.rowcount == 1

    def mark_handoff_rejected(
        self,
        key: str,
        *,
        path: str,
        size: int,
        mtime_ns: int,
        now: float | None = None,
    ) -> bool:
        if scope.platform() is None or not self._has_handoffs_table():
            return False
        ts = time.time() if now is None else float(now)
        with self.tx() as db:
            cur = db.execute(
                "UPDATE handoffs SET state='rejected', job=NULL, updated_at=?, finished_at=?"
                " WHERE key=? AND state='pending' AND path=? AND size=? AND mtime_ns=?",
                (ts, ts, key, path, size, mtime_ns),
            )
            return cur.rowcount == 1

    def prune_handoffs(self, *, older_than: float) -> int:
        """받음·거부가 된 오래된 인계 줄만 지운다. 보내지 않은 줄은 남긴다."""
        if scope.platform() is None or not self._has_handoffs_table():
            return 0
        with self.tx() as db:
            cur = db.execute(
                "DELETE FROM handoffs WHERE state IN ('accepted', 'rejected')"
                " AND finished_at IS NOT NULL AND finished_at <= ?",
                (float(older_than),),
            )
            return cur.rowcount

    def delete_session(self, session_id: int) -> None:
        """받은 것 없이 방송 종료로 본 재시작은 세션 기록으로 남기지 않는다."""
        where, args = self._owned_where("id=?", (session_id,))
        with self.tx() as db:
            db.execute(f"DELETE FROM sessions{where}", args)

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        where, args = self._owned_where("id=?", (session_id,))
        row = self._one(f"SELECT * FROM sessions{where}", args)
        return dict(row) if row else None

    def chat_recordings(self, platform: str, ids):
        """ ids(방송 번호) 가운데 platform의 녹화 세션이 있는 것."""
        platform = scope.select(platform, platform)
        result = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            slots = ",".join("?" for _ in chunk)
            rows = self._all(f"SELECT DISTINCT live_id FROM sessions WHERE platform=? AND live_id IN ({slots})", (platform, *chunk))
            result.update(str(row["live_id"]) for row in rows)
        return result

    def list_sessions(self, channel_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        condition, args = ("channel_id=?", (channel_id,)) if channel_id else ("", ())
        where, args = self._owned_where(condition, args)
        rows = self._all(f"SELECT * FROM sessions{where} ORDER BY id DESC LIMIT ?", (*args, limit))
        return [dict(r) for r in reversed(rows)]

    def last_session(self, channel_id: str, platform: str | None = None) -> dict[str, Any] | None:
        """이 채널의 가장 최근 실시간 녹화. 지난 부분은 이어받을 자리가 아니다."""
        platform = self.resolve_platform(channel_id, platform)
        row = self._one("SELECT * FROM sessions WHERE platform=? AND channel_id=? AND source IS NOT ? ORDER BY id DESC LIMIT 1",
                        (platform, channel_id, SOURCE_PAST))
        return dict(row) if row else None

    def open_sessions(self) -> list[dict[str, Any]]:
        where, args = self._owned_where("ended_at IS NULL")
        return [dict(r) for r in self._all(f"SELECT * FROM sessions{where} ORDER BY id", args)]

    def unfinalized_sessions(self) -> list[dict[str, Any]]:
        where, args = self._owned_where("ended_at IS NOT NULL AND finalize_status IN ('pending', 'running')")
        return [dict(r) for r in self._all(f"SELECT * FROM sessions{where} ORDER BY id", args)]

    def last_recorded_session(self, channel_id: str, platform: str | None = None) -> dict[str, Any] | None:
        """마지막으로 끝난, 받은 것이 있는 실시간 녹화."""
        platform = self.resolve_platform(channel_id, platform)
        row = self._one("SELECT * FROM sessions WHERE platform=? AND channel_id=? AND ended_at IS NOT NULL AND COALESCE(bytes, 0) > 0"
                        " AND source IS NOT ? ORDER BY id DESC LIMIT 1", (platform, channel_id, SOURCE_PAST))
        return dict(row) if row else None

    def sessions_of_live(self, channel_id: str, live_id: str, platform: str | None = None) -> list[dict[str, Any]]:
        """같은 방송에서 나뉜 세션."""
        platform = self.resolve_platform(channel_id, platform)
        return [dict(r) for r in self._all("SELECT * FROM sessions WHERE platform=? AND channel_id=? AND live_id=? ORDER BY id",
                                           (platform, channel_id, live_id))]

    def retryable_sessions(self) -> list[dict[str, Any]]:
        """마무리 실패로 남았고 아직 자동으로 다시 시도하지 않은 세션. 원본이 있는지는 부르는 쪽이 본다."""
        where, args = self._owned_where(
            "finalize_status='failed' AND output_path IS NOT NULL AND COALESCE(finalize_retries, 0)=0")
        return [dict(r) for r in self._all(f"SELECT * FROM sessions{where} ORDER BY id", args)]

    def sessions_between(self, start_iso: str, end_iso: str, channel_id: str | None = None) -> list[dict[str, Any]]:
        """구간과 겹치는 세션(시작 < 끝, 끝 > 시작 또는 진행 중). 시각은 UTC ISO 문자열로 견준다."""
        condition = "started_at < ? AND (ended_at IS NULL OR ended_at > ?)" + (" AND channel_id=?" if channel_id else "")
        args: tuple = (end_iso, start_iso, channel_id) if channel_id else (end_iso, start_iso)
        where, args = self._owned_where(condition, args)
        return [dict(r) for r in self._all(f"SELECT * FROM sessions{where} ORDER BY started_at, id", args)]

    def history_start(self) -> str:
        """기록이 있을 수 있는 가장 이른 시각(UTC ISO): 설치 시각과 가장 이른 녹화 시작 중 앞선 것."""
        where, args = self._owned_where()
        row = self._one("SELECT (SELECT value FROM meta WHERE key='installed_at'), "
                        f"(SELECT MIN(started_at) FROM sessions{where})", args)
        return _earlier(row[1], _earlier(row[0], now_iso()))

    def archive_records(self, platform: str) -> dict[Path, tuple[str, str]]:
        """완성 경로별 종류와 채널 이름. 합친 파일은 원래 조각과 구별한다."""
        names = {ch.channel_id: ch.name for ch in self.list_channels() if ch.platform == platform}
        records = {}
        for kind, sql in (
            ("recording", "SELECT COALESCE(output_path, final_path), channel_id FROM sessions"),
            ("merge", "SELECT output_path, channel_id FROM merges"),
        ):
            for path, channel in self._all(sql + " WHERE platform=? AND deleted_in_app_at IS NULL AND archived_at IS NULL ORDER BY id", (platform,)):
                if path:
                    records[Path(path)] = (kind, names.get(channel, channel))
        return records

    def known_final_paths(self) -> set[str]:
        where, args = self._owned_where("final_path IS NOT NULL")
        return {r[0] for r in self._all(f"SELECT final_path FROM sessions{where}", args)}

    def known_part_paths(self) -> set[str]:
        where, args = self._owned_where("part_path IS NOT NULL")
        return {r[0] for r in self._all(f"SELECT part_path FROM sessions{where}", args)}

    # ---- 조작 대기열 (CLI → 서버) ----
    def push_control(self, channel_id: str, action: str, platform: str | None = None) -> int:
        platform = self.resolve_platform(channel_id, platform)
        with self.tx() as db:
            cur = db.execute("INSERT INTO control (platform, channel_id, action, created_at) VALUES (?, ?, ?, ?)",
                             (platform, channel_id, action, now_iso()))
            return int(cur.lastrowid)

    def pending_controls(self) -> list[dict[str, Any]]:
        where, args = self._owned_where("done_at IS NULL")
        return [dict(r) for r in self._all(f"SELECT * FROM control{where} ORDER BY id", args)]

    def finish_control(self, control_id: int, result: str) -> None:
        where, args = self._owned_where("id=?", (now_iso(), result, control_id))
        with self.tx() as db:
            db.execute(f"UPDATE control SET done_at=?, result=?{where}", args)

    def get_control(self, control_id: int) -> dict[str, Any] | None:
        where, args = self._owned_where("id=?", (control_id,))
        row = self._one(f"SELECT * FROM control{where}", args)
        return dict(row) if row else None

    # ---- 나뉜 녹화 합치기 ----
    MERGE_ACTIVE_STATUSES = ("queued", "waiting", "running", "paused", "verifying", "moving")

    def create_merge(self, **fields: Any) -> int:
        fields.setdefault("created_at", now_iso())
        fields.setdefault("status", "queued")
        if scope.platform() is not None:
            fields["platform"] = scope.select(fields.get("platform"), DEFAULT_PLATFORM)
        if "session_ids" in fields and not isinstance(fields["session_ids"], str):
            fields["session_ids"] = json.dumps(list(fields["session_ids"]))
        if "moved_map" in fields and fields["moved_map"] is not None and not isinstance(fields["moved_map"], str):
            fields["moved_map"] = json.dumps(fields["moved_map"], ensure_ascii=False)
        if "verify_result" in fields and fields["verify_result"] is not None and not isinstance(fields["verify_result"], str):
            fields["verify_result"] = json.dumps(fields["verify_result"], ensure_ascii=False)
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with self.tx() as db:
            cur = db.execute(f"INSERT INTO merges ({cols}) VALUES ({marks})", tuple(fields.values()))
            return int(cur.lastrowid)

    def update_merge(self, merge_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "moved_map" in fields and fields["moved_map"] is not None and not isinstance(fields["moved_map"], str):
            fields["moved_map"] = json.dumps(fields["moved_map"], ensure_ascii=False)
        if "verify_result" in fields and fields["verify_result"] is not None and not isinstance(fields["verify_result"], str):
            fields["verify_result"] = json.dumps(fields["verify_result"], ensure_ascii=False)
        sets = ", ".join(f"{k}=?" for k in fields)
        if scope.platform() is not None and "platform" in fields:
            fields["platform"] = scope.select(fields["platform"], DEFAULT_PLATFORM)
        where, args = self._owned_where("id=?", (*fields.values(), merge_id))
        with self.tx() as db:
            db.execute(f"UPDATE merges SET {sets}{where}", args)

    @staticmethod
    def _decode_merge(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["session_ids"] = json.loads(d["session_ids"]) if isinstance(d.get("session_ids"), str) else []
        except ValueError:
            d["session_ids"] = []
        for col in ("moved_map", "verify_result"):
            val = d.get(col)
            if isinstance(val, str):
                try:
                    d[col] = json.loads(val)
                except ValueError:
                    d[col] = None
        d["auto"] = bool(d.get("auto"))
        d["output_renamed"] = bool(d.get("output_renamed"))
        return d

    def get_merge(self, merge_id: int) -> dict[str, Any] | None:
        where, args = self._owned_where("id=?", (merge_id,))
        return self._decode_merge(self._one(f"SELECT * FROM merges{where}", args))

    def list_merges(self, statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict[str, Any]]:
        condition = "status IN (" + ", ".join("?" for _ in statuses) + ")" if statuses else ""
        where, args = self._owned_where(condition, statuses or ())
        rows = self._all(f"SELECT * FROM merges{where} ORDER BY id DESC LIMIT ?", (*args, limit))
        return [self._decode_merge(r) for r in rows if r is not None]

    def active_merges(self) -> list[dict[str, Any]]:
        marks = ", ".join("?" for _ in self.MERGE_ACTIVE_STATUSES)
        where, args = self._owned_where(f"status IN ({marks})", self.MERGE_ACTIVE_STATUSES)
        rows = self._all(f"SELECT * FROM merges{where} ORDER BY id", args)
        return [self._decode_merge(r) for r in rows if r is not None]

    def merges_for_live(self, platform: str, channel_id: str, live_id: str) -> list[dict[str, Any]]:
        platform = scope.select(platform, platform)
        rows = self._all("SELECT * FROM merges WHERE platform=? AND channel_id=? AND live_id=? ORDER BY id DESC",
                         (platform, channel_id, live_id))
        return [self._decode_merge(r) for r in rows if r is not None]

    def fragment_merges(self) -> list[dict[str, Any]]:
        where, args = self._owned_where("status='done' AND fragments_deleted_at IS NULL")
        rows = self._all(f"SELECT * FROM merges{where} ORDER BY id DESC", args)
        return [self._decode_merge(r) for r in rows if r is not None]

    def list_all_ended_live_groups(self, since_iso: str | None = None) -> list[tuple[str, str, str]]:
        where, args = self._owned_where("live_id IS NOT NULL AND live_id != ''")
        recent = " AND MAX(COALESCE(ended_at, started_at)) >= ?" if since_iso else ""
        rows = self._all(
            f"SELECT platform, channel_id, live_id FROM sessions{where} "
            f"GROUP BY platform, channel_id, live_id HAVING COUNT(*) >= 2{recent}",
            (*args, since_iso) if since_iso else args,
        )
        return [(r["platform"], r["channel_id"], r["live_id"]) for r in rows]

    # ---- 지난 부분 받기 작업 ----
    @staticmethod
    def _past_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["variant"] = json.loads(d["variant"]) if isinstance(d["variant"], str) else None
        except ValueError:
            d["variant"] = None
        return d

    @staticmethod
    def _past_job_columns(db: sqlite3.Connection, table: str, fields: dict[str, Any]) -> None:
        """열 이름은 SQL에 그대로 들어가므로 표에 있는 열만 받는다."""
        unknown = set(fields) - {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if unknown:
            raise StoreError(f"{table} 표에 없는 열: {sorted(unknown)}")

    def create_past_job(self, **fields: Any) -> int | None:
        """방송(platform, live_id)당 하나다. 끝난 일도 줄이 남아 다시 만들어지지 않는다. 이미 있으면 None."""
        fields.setdefault("created_at", now_iso())
        fields["platform"] = scope.select(fields.get("platform"), DEFAULT_PLATFORM)
        if fields.get("status", "queued") not in PAST_ACTIVE:
            raise StoreError(f"새 작업의 상태가 아닙니다: {fields['status']}")
        if "variant" in fields and not isinstance(fields["variant"], (str, type(None))):
            fields["variant"] = json.dumps(fields["variant"], ensure_ascii=False)
        with self.tx() as db:
            self._past_job_columns(db, "past_jobs", fields)
            cur = db.execute(f"INSERT INTO past_jobs ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})"
                             " ON CONFLICT(platform, live_id) DO NOTHING", tuple(fields.values()))
            return int(cur.lastrowid) if cur.rowcount else None

    def past_job(self, job_id: int) -> dict[str, Any] | None:
        where, args = self._owned_where("id=?", (job_id,))
        return self._past_job(self._one(f"SELECT * FROM past_jobs{where}", args))

    def past_job_of(self, platform: str, live_id: str) -> dict[str, Any] | None:
        return self._past_job(self._one("SELECT * FROM past_jobs WHERE platform=? AND live_id=?", (platform, live_id)))

    def past_jobs(self, *, active: bool = False) -> list[dict[str, Any]]:
        """만든 순서. active면 끝나지 않은 것만."""
        marks = ", ".join("?" for _ in PAST_ACTIVE)
        where, args = self._owned_where(f"status IN ({marks})", PAST_ACTIVE) if active else self._owned_where()
        return [d for r in self._all(f"SELECT * FROM past_jobs{where} ORDER BY id", args) if (d := self._past_job(r)) is not None]

    def update_past_job(self, job_id: int, **fields: Any) -> bool:
        """끝난 상태의 줄은 바꾸지 않고 False. 끝난 상태로는 finish_past_job만 보낸다."""
        if bad := set(fields) - PAST_MUTABLE:
            raise StoreError(f"바꿀 수 없는 항목: {sorted(bad)}")
        if "status" in fields and fields["status"] not in PAST_ACTIVE:
            raise StoreError(f"update_past_job으로 갈 수 없는 상태입니다: {fields['status']}")
        if not fields:
            return False
        if "variant" in fields and not isinstance(fields["variant"], (str, type(None))):
            fields["variant"] = json.dumps(fields["variant"], ensure_ascii=False)
        marks = ", ".join("?" for _ in PAST_ACTIVE)
        where, args = self._owned_where(f"id=? AND status IN ({marks})", (*fields.values(), job_id, *PAST_ACTIVE))
        with self.tx() as db:
            return db.execute(f"UPDATE past_jobs SET {', '.join(f'{k}=?' for k in fields)}{where}", args).rowcount == 1

    def finish_past_job(self, job_id: int, status: str, reason: str | None, *,
                        session: dict[str, Any] | None = None) -> int | None:
        """한 트랜잭션에서 끝난 세션 줄을 넣고 일을 끝난 상태로 바꾼다. 돌려주는 값은 세션 번호(받은 것이 없으면 None).
        이미 끝난 일에는 아무것도 하지 않고 그 세션 번호를 돌려준다(다시 불러도 세션은 하나다).
        세션 줄의 방송(플랫폼·채널·방송 ID)과 source는 일에서 오고, 나머지 값은 부르는 쪽이 준다."""
        if status not in PAST_ENDED:
            raise StoreError(f"끝난 상태가 아닙니다: {status}")
        where, args = self._owned_where("id=?", (job_id,))
        with self.tx(full=True) as db:
            job = db.execute(f"SELECT * FROM past_jobs{where}", args).fetchone()
            if job is None:
                raise StoreError(f"없는 지난 부분 받기 작업입니다: {job_id}")
            if job["session_id"] is not None or job["status"] in PAST_ENDED:
                return job["session_id"]
            session_id = None
            if session is not None:
                row = {**session, "platform": job["platform"], "channel_id": job["channel_id"], "live_id": job["live_id"],
                       "source": SOURCE_PAST}
                self._past_job_columns(db, "sessions", row)
                cols = ", ".join(row)
                session_id = db.execute(f"INSERT INTO sessions ({cols}) VALUES ({', '.join('?' for _ in row)})",
                                        tuple(row.values())).lastrowid
            db.execute("UPDATE past_jobs SET status=?, reason=?, session_id=?, ended_at=?, pid=NULL WHERE id=?",
                       (status, reason, session_id, now_iso(), job_id))
            return session_id

    def past_hold(self, platform: str, channel_id: str, live_id: str) -> bool:
        """이 방송의 지난 부분을 받는 중이거나, 받은 것의 마무리가 끝나지 않았으면 참. 그동안 이 방송은 합치지 않는다."""
        row = self._one("SELECT j.status, s.finalize_status FROM past_jobs j LEFT JOIN sessions s ON s.id=j.session_id"
                        " WHERE j.platform=? AND j.channel_id=? AND j.live_id=?", (platform, channel_id, live_id))
        return row is not None and (row["status"] not in PAST_ENDED or row["finalize_status"] in ("pending", "running"))

    # ---- 파일 없는 기록 보정 ----
    def list_checkable_sessions(self) -> list[dict[str, Any]]:
        """열린 세션과 마무리 전 세션을 뺀 모든 종료 세션."""
        where, args = self._owned_where("ended_at IS NOT NULL AND COALESCE(finalize_status, '') NOT IN ('pending', 'running', 'skipped')")
        rows = self._all(f"SELECT * FROM sessions{where} ORDER BY id", args)
        return [dict(r) for r in rows]

    def list_done_merges(self) -> list[dict[str, Any]]:
        where, args = self._owned_where("status='done'")
        rows = self._all(f"SELECT * FROM merges{where} ORDER BY id", args)
        return [self._decode_merge(r) for r in rows if r is not None]

    def set_session_file_state(self, session_id: int, *, file_missing_at: str | None, deleted_in_app_at: str | None) -> None:
        where, args = self._owned_where("id=?", (file_missing_at, deleted_in_app_at, session_id))
        with self.tx() as db:
            db.execute(f"UPDATE sessions SET file_missing_at=?, deleted_in_app_at=?, archived_at=NULL{where}"
                       + (" AND archived_at IS NULL" if file_missing_at else ""), args)

    def set_merge_file_state(self, merge_id: int, *, file_missing_at: str | None, deleted_in_app_at: str | None) -> None:
        where, args = self._owned_where("id=?", (file_missing_at, deleted_in_app_at, merge_id))
        with self.tx() as db:
            db.execute(f"UPDATE merges SET file_missing_at=?, deleted_in_app_at=?, archived_at=NULL{where}"
                       + (" AND archived_at IS NULL" if file_missing_at else ""), args)

    def _file_rows(self, db: sqlite3.Connection) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        def rows(table: str, other: str) -> list[sqlite3.Row]:
            where, args = self._owned_where(f"output_path IS NOT NULL OR {other} IS NOT NULL")
            return db.execute(
                f"SELECT id, output_path, {other}, file_missing_at, deleted_in_app_at, archived_at FROM {table}{where}",
                args,
            ).fetchall()
        return rows("sessions", "final_path"), rows("merges", "fragment_dir")

    @staticmethod
    def _file_target(row: sqlite3.Row, other: str) -> bytes:
        # 두 표의 번호는 겹친다. 번호가 같아도 어느 한 경로가 바뀐 줄은 제외한다.
        data = (other, row["id"], row["output_path"], row[other])
        return hashlib.sha256(json.dumps(data).encode()).digest()

    def folder_targets(self, old: str, new: str | None) -> bytes:
        """폴더 변경 직전의 대상 줄만 기억한다. 옮길 자리에 있던 기록도 재등장 판정에 쓰인다."""
        cache: dict[str, str] = {}
        roots = [_realpath_cached(p, cache) for p in (old, new) if p]
        with self._lock:
            sessions, merges = self._file_rows(self._db)

        def matches(path: str | None) -> bool:
            if not path:
                return False
            real = _realpath_cached(path, cache)
            return any(_is_inside_str(real, root) for root in roots)

        return b"".join(self._file_target(row, other)
                        for group, other in ((sessions, "final_path"), (merges, "fragment_dir"))
                        for row in group if matches(row["output_path"]) or matches(row[other]))

    def handle_file_change(self, op: str, old_path: str, new_path: str | None = None,
                           *, change_id: str | None = None, archived: bool = False,
                           targets: bytes | None = None) -> dict[str, int]:
        """파일 관리자의 이름 바꾸기·옮기기·지우기를 세션·합치기 기록에 반영한다. 상한 밖은 무시한다."""
        try:
            root_real = os.path.realpath(output_root(self.record_root))
        except ValidationError:
            return {"sessions": 0, "merges": 0}
        cache: dict[str, str] = {}
        old_real = _realpath_cached(old_path, cache)
        if not _is_inside_str(old_real, root_real) or old_real == root_real:
            return {"sessions": 0, "merges": 0}
        old_prefix = old_real.rstrip(os.sep) + os.sep

        def match_rewrite(raw: str | None, target_root: str) -> str | None:
            if not raw:
                return None
            p_real = _realpath_cached(raw, cache)
            if p_real == old_real:
                return target_root
            if p_real.startswith(old_prefix):
                return os.path.join(target_root, p_real[len(old_prefix):])
            return None

        def matches_old(raw: str | None) -> bool:
            if not raw:
                return False
            p_real = _realpath_cached(raw, cache)
            return p_real == old_real or p_real.startswith(old_prefix)

        def is_target(raw: str | None) -> bool:
            """바뀐 것이 상위 폴더가 아니라 바로 이 경로인가."""
            return bool(raw) and _realpath_cached(str(raw), cache) == old_real

        # 아카이브한 기록(archived_at)은 상위 폴더의 이름 변경·이동·삭제만으로 표시를 잃지 않는다.
        # 표시를 지우는 때는 파일이 그 자리에 실제로 있거나(이름 변경·이동), 바로 그 파일을 지운 때뿐이다
        updated_sessions = 0
        updated_merges = 0
        with self.tx() as db:
            if change_id is not None:
                # 접점의 재확인은 경로가 재사용돼도 새 녹화에 영향을 주지 않는다.
                # 경로 갱신과 같은 트랜잭션이므로 전원이 끊겨 둘 다 사라지면 다시 반영한다.
                db.execute("CREATE TABLE IF NOT EXISTS applied_file_changes (change_id TEXT PRIMARY KEY)")
                if not db.execute("INSERT OR IGNORE INTO applied_file_changes VALUES (?)", (change_id,)).rowcount:
                    return {"sessions": 0, "merges": 0}
            sess_rows, merge_rows = self._file_rows(db)
            if targets is not None:
                size = hashlib.sha256().digest_size
                before = {targets[i:i + size] for i in range(0, len(targets), size)}
            else:
                before = None

            new_real = _realpath_cached(new_path, cache) if (op in ("rename", "move") and new_path) else None
            inside_new = new_real is not None and _is_inside_str(new_real, root_real)

            if inside_new and new_real is not None:
                new_prefix = new_real.rstrip(os.sep) + os.sep
                for row in sess_rows:
                    new_out = match_rewrite(row["output_path"], new_real)
                    new_fin = match_rewrite(row["final_path"], new_real)
                    primary = new_out or row["output_path"] or new_fin or row["final_path"]
                    reappeared = False
                    if (row["file_missing_at"] is not None or row["deleted_in_app_at"] is not None or row["archived_at"] is not None) and primary:
                        cur_real = _realpath_cached(primary, cache)
                        if cur_real == new_real or cur_real.startswith(new_prefix):
                            reappeared = True
                    if new_out is None and new_fin is None and not reappeared:
                        continue
                    if before is not None and self._file_target(row, "final_path") not in before:
                        continue
                    sets, args = [], []
                    if new_out is not None:
                        sets.append("output_path=?")
                        args.append(new_out)
                    if new_fin is not None:
                        sets.append("final_path=?")
                        args.append(new_fin)
                    back = reappeared or new_out is not None or (new_fin is not None and row["output_path"] is None)
                    if back and row["archived_at"] is not None:
                        back = is_existing_file(primary)
                    if back:
                        sets.extend(["file_missing_at=NULL", "deleted_in_app_at=NULL", "archived_at=NULL"])
                    if not sets:
                        continue
                    db.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE id=?", (*args, row["id"]))
                    updated_sessions += 1

                for row in merge_rows:
                    new_out = match_rewrite(row["output_path"], new_real)
                    new_frag = match_rewrite(row["fragment_dir"], new_real)
                    cur_out = new_out or row["output_path"]
                    reappeared = False
                    if (row["file_missing_at"] is not None or row["deleted_in_app_at"] is not None or row["archived_at"] is not None) and cur_out:
                        cur_real = _realpath_cached(cur_out, cache)
                        if cur_real == new_real or cur_real.startswith(new_prefix):
                            reappeared = True
                    if new_out is None and new_frag is None and not reappeared:
                        continue
                    if before is not None and self._file_target(row, "fragment_dir") not in before:
                        continue
                    sets, args = [], []
                    if new_out is not None:
                        sets.append("output_path=?")
                        args.append(new_out)
                    if new_frag is not None:
                        sets.append("fragment_dir=?")
                        args.append(new_frag)
                    back = reappeared or new_out is not None
                    if back and row["archived_at"] is not None:
                        back = is_existing_file(cur_out)
                    if back:
                        sets.extend(["file_missing_at=NULL", "deleted_in_app_at=NULL", "archived_at=NULL"])
                    if not sets:
                        continue
                    db.execute(f"UPDATE merges SET {', '.join(sets)} WHERE id=?", (*args, row["id"]))
                    updated_merges += 1
            else:
                ts = now_iso()
                times = (None, ts) if archived else (ts, None)
                for row in sess_rows:
                    if matches_old(row["output_path"]) or (row["output_path"] is None and matches_old(row["final_path"])):
                        if before is not None and self._file_target(row, "final_path") not in before:
                            continue
                        if row["archived_at"] is not None and not is_target(row["output_path"] or row["final_path"]):
                            continue
                        db.execute("UPDATE sessions SET deleted_in_app_at=?, archived_at=?, file_missing_at=NULL WHERE id=?", (*times, row["id"]))
                        updated_sessions += 1
                for row in merge_rows:
                    if matches_old(row["output_path"]):
                        if before is not None and self._file_target(row, "fragment_dir") not in before:
                            continue
                        if row["archived_at"] is not None and not is_target(row["output_path"]):
                            continue
                        db.execute("UPDATE merges SET deleted_in_app_at=?, archived_at=?, file_missing_at=NULL WHERE id=?", (*times, row["id"]))
                        updated_merges += 1

        return {"sessions": updated_sessions, "merges": updated_merges}

    MISSING_CLEAN_CHUNK = 200  # 파일 자리 잠금을 한 번 쥐고 다시 판정해 지우는 후보 수

    def missing_records(self, dry_run: bool = True) -> dict[str, int]:
        """지울 수 있는 파일 없는 기록 수(또는 실제 삭제). 열린·마무리 전·진행 중 합치기·남은 합본의 원본 세션은 제외한다.

        지울 때는 후보를 먼저 고른 뒤, 파일 자리 잠금(pathguard) 아래에서 그 후보만 다시 판정해 지운다.
        파일 변경이 폴더를 동기화하는 동안에는 예약된 경로 아래 기록도 지키고,
        잠금은 자리 잠금 다음 DB 순서로만 잡고,
        녹화 시작을 오래 막지 않게 후보를 나눠 잡는다. 자리 잠금을 쥔 스레드에서 부르지 않는다.
        """
        where, args = self._owned_where()

        def evaluate(db: sqlite3.Connection, only: tuple[set[int], set[int]] | None = None,
                     held: list[Path] | None = None) -> tuple[list[int], list[int]]:
            """only(세션 번호, 합치기 번호)를 주면 그 후보만 판정한다. 후보와 무관한 파일은 보지 않는다."""
            stat_cache: dict[str, bool] = {}
            cache: dict[str, str] = {}
            reserved = {_realpath_cached(str(p), cache) for p in held or ()}

            def protected(raw: str) -> bool:
                if is_existing_file(raw, stat_cache):
                    return True
                return any(_is_inside_str(_realpath_cached(raw, cache), p) for p in reserved)

            merges = [self._decode_merge(r) for r in db.execute(f"SELECT * FROM merges{where} ORDER BY id", args).fetchall()]
            active_sids: set[int] = set()
            protected_done_sids: set[int] = set()
            missing_merge_ids: list[int] = []
            for m in merges:
                if m is None:
                    continue
                sids = [int(x) for x in (m.get("session_ids") or [])]
                if m["status"] in self.MERGE_ACTIVE_STATUSES:
                    active_sids.update(sids)
                elif m["status"] == "done" and m.get("output_path"):
                    if only is not None and int(m["id"]) not in only[1] and only[0].isdisjoint(sids):
                        continue
                    if m.get("archived_at") or protected(m["output_path"]):
                        protected_done_sids.update(sids)
                    elif only is None or int(m["id"]) in only[1]:
                        missing_merge_ids.append(int(m["id"]))

            missing_session_ids: list[int] = []
            if only is None:
                sess_where, sess_args = where, args
            else:
                picked = sorted(only[0])
                sess_where, sess_args = self._owned_where(f"id IN ({', '.join('?' for _ in picked)})", tuple(picked))
            for r in db.execute(f"SELECT * FROM sessions{sess_where} ORDER BY id", sess_args).fetchall():
                s = dict(r)
                sid = int(s["id"])
                if s.get("archived_at") or sid in active_sids or sid in protected_done_sids:
                    continue
                path = session_check_path(s)
                if not path:
                    continue
                if not protected(path):
                    missing_session_ids.append(sid)
            return missing_session_ids, missing_merge_ids

        with self._lock:
            sess_ids, merge_ids = evaluate(self._db)
        if dry_run:
            return {"sessions": len(sess_ids), "merges": len(merge_ids), "total": len(sess_ids) + len(merge_ids)}

        deleted = {"sessions": 0, "merges": 0}
        for table, ids in (("sessions", sess_ids), ("merges", merge_ids)):
            for i in range(0, len(ids), self.MISSING_CLEAN_CHUNK):
                chunk = set(ids[i:i + self.MISSING_CLEAN_CHUNK])
                only = (chunk, set()) if table == "sessions" else (set(), chunk)
                with guard.change() as held, self.tx() as db:
                    still = evaluate(db, only, held)[0 if table == "sessions" else 1]
                    if still:
                        marks = ", ".join("?" for _ in still)
                        db.execute(f"DELETE FROM {table} WHERE id IN ({marks})", tuple(still))
                deleted[table] += len(still)
        return {**deleted, "total": deleted["sessions"] + deleted["merges"]}
