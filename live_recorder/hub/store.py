"""허브 DB: 고른 플랫폼과 변경 번호, 고지 동의, 허브의 설정.

`<자료>/hub/hub.sqlite3` 하나다. 허브만 연다. 쓰는 일이 드물어(고르기, 설정 저장) 옆 파일을 남기지 않는 저널 방식으로 연다.

선택의 규칙(설계 9.17의 3번):
- 허브에 적힌 것이 희망 상태다. 사람이 바꿀 때마다 변경 번호가 늘고, 플랫폼은 더 큰 번호만 적용한다.
- 허브에 그 플랫폼의 기록이 없을 때, 플랫폼이 이미 적용해 둔 선택(적용 번호가 0보다 큼)을 보고하면 그대로 잇는다.
  이전한 자료(변환 도구가 적용 번호 1로 표시)와 허브 DB를 잃은 경우가 여기다. 적용 번호가 0이면 선택 안 됨으로 둔다(새 설치).
- 허브의 번호가 플랫폼의 적용 번호보다 작으면(허브 DB를 옛 사본으로 되돌림) 번호를 그보다 크게 올린다.
  번호가 같은데 플랫폼이 알린 저장 선택이 허브의 희망 값과 다를 때도 올린다(허브의 값이 이긴다).
- 고지에 동의해야 켤 수 있는 플랫폼은 동의 기록이 있을 때만 "켜짐"이 된다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from typing import Any

from ..core import telegram
from ..core.config import HUB_STORED_SETTING_TYPES, ConfigError, Settings

SCHEMA_VERSION = 1
MAX_NUMBER = 2 ** 63 - 1
HANDOFF_RETENTION_SECONDS = 90 * 86400
HANDOFF_RESULTS = ("job", "skipped")

CONSENT_AGREED = "agreed"        # 허브 화면에서 고지에 동의했다
CONSENT_INHERITED = "inherited"  # 옛 체계에서 동의하고 켠 것을 이어받았다

_DEFAULTS = Settings()
SETTING_DEFAULTS: dict[str, Any] = {key: kind(getattr(_DEFAULTS, key)) for key, kind in HUB_STORED_SETTING_TYPES.items()}

# 자료 이전 도구가 옛 설정에서 뽑아 둔 허브 설정. 이 DB가 처음 뜰 때 한 번만 읽는다
SEED_NAME = "settings-seed.json"
MAX_SEED_BYTES = 64 * 1024
SEED_IMPORTED, SEED_NONE = "imported", "none"
_SEED_TYPES = HUB_STORED_SETTING_TYPES


class HubStoreError(RuntimeError):
    """허브 DB를 열 수 없거나 형식이 맞지 않는다."""


class ConsentRequired(ValueError):
    """고지에 동의해야 켤 수 있는 플랫폼을 동의 없이 켜려 했다."""


class UnknownPlatform(ValueError):
    """고지 동의가 필요한지 아직 모르는 플랫폼이다(한 번도 보고받지 못했다)."""


class NoticeConflict(ValueError):
    """같은 알림 번호에 다른 내용이 왔다."""


@dataclass(frozen=True)
class NoticeRow:
    platform: str
    notice_id: str
    extension: str
    event: str
    text: str
    markup: dict[str, Any] | None
    dedupe_key: str | None
    dedupe_token: str | None
    created_at: float
    expires_at: float
    first_attempt_at: float | None
    attempt_count: int
    uncertain_used: bool
    next_attempt_at: float


@dataclass(frozen=True)
class ButtonPressRow:
    press_id: str
    update_id: int
    ref: str
    platform: str
    extension: str
    value: str
    chat_id: str
    message_id: int | None
    pressed_at: int
    expires_at: float
    state: str
    answered: bool
    markup_cleared: bool
    answer_text: str
    next_attempt_at: float


@dataclass(frozen=True)
class Selection:
    platform: str
    number: int      # 변경 번호. 0은 "정한 적 없음"
    selected: bool
    consent: str     # "", CONSENT_AGREED, CONSENT_INHERITED
    origin: str      # "user"(사람이 골랐다) 또는 "inherited"(플랫폼이 적용해 둔 것을 이었다)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HubStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA busy_timeout=5000")
            with self._tx():
                self._db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                row = self._db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
                if row is None:
                    self._create()
                elif row[0] != str(SCHEMA_VERSION):
                    raise HubStoreError("허브 DB의 형식 판이 이 프로그램과 맞지 않습니다")
                self._ensure_notify_tables()
                self._ensure_handoff_tables()
                self._db.execute("CREATE TABLE IF NOT EXISTS platform_names(platform TEXT PRIMARY KEY, name TEXT NOT NULL)")
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS archive_candidates("
                    "id TEXT PRIMARY KEY, item TEXT NOT NULL, expires REAL NOT NULL, result TEXT)")
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS archive_attempts(id TEXT PRIMARY KEY, started REAL NOT NULL, mode TEXT NOT NULL)")
                self._db.execute("CREATE INDEX IF NOT EXISTS archive_expiry ON archive_candidates(expires)")
            path.chmod(0o600)
        except sqlite3.Error:
            self._db.close()
            raise HubStoreError("허브 DB를 열 수 없습니다") from None
        except BaseException:
            self._db.close()
            raise

    def _create(self) -> None:
        self._db.execute("INSERT INTO meta(key, value) VALUES('schema', ?)", (str(SCHEMA_VERSION),))
        self._db.execute(
            "CREATE TABLE selection(platform TEXT PRIMARY KEY, number INTEGER NOT NULL, selected INTEGER NOT NULL,"
            " consent TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL, updated_at TEXT NOT NULL)")
        # 플랫폼이 보고한 성질 가운데 허브가 다시 떠도 알아야 하는 것(동의가 필요한 플랫폼인가)
        self._db.execute("CREATE TABLE platforms(platform TEXT PRIMARY KEY, opt_in INTEGER NOT NULL, seen_at TEXT NOT NULL)")
        self._db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _ensure_notify_tables(self) -> None:
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS notices("
            " platform TEXT NOT NULL, notice_id TEXT NOT NULL, digest TEXT NOT NULL,"
            " accepted TEXT NOT NULL, outcome TEXT NOT NULL,"
            " extension TEXT NOT NULL DEFAULT '', event TEXT NOT NULL DEFAULT '',"
            " text TEXT NOT NULL, markup TEXT,"
            " dedupe_key TEXT, dedupe_token TEXT,"
            " created_at REAL NOT NULL, accepted_at REAL NOT NULL, expires_at REAL NOT NULL,"
            " first_attempt_at REAL, attempt_count INTEGER NOT NULL DEFAULT 0,"
            " uncertain_used INTEGER NOT NULL DEFAULT 0, in_flight INTEGER NOT NULL DEFAULT 0,"
            " next_attempt_at REAL NOT NULL DEFAULT 0, finished_at REAL,"
            " PRIMARY KEY(platform, notice_id))")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS notice_dedupe("
            " platform TEXT NOT NULL, dedupe_key TEXT NOT NULL, token TEXT NOT NULL, until REAL NOT NULL,"
            " PRIMARY KEY(platform, dedupe_key))")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS notice_rates("
            " platform TEXT NOT NULL, extension TEXT NOT NULL, at REAL NOT NULL)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS button_refs("
            " ref TEXT PRIMARY KEY, platform TEXT NOT NULL, extension TEXT NOT NULL,"
            " value TEXT NOT NULL, created_at REAL NOT NULL)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS button_presses("
            " press_id TEXT PRIMARY KEY, update_id INTEGER NOT NULL, ref TEXT NOT NULL,"
            " platform TEXT NOT NULL, extension TEXT NOT NULL, value TEXT NOT NULL,"
            " chat_id TEXT NOT NULL, message_id INTEGER, pressed_at INTEGER NOT NULL,"
            " expires_at REAL NOT NULL, state TEXT NOT NULL,"
            " answered INTEGER NOT NULL DEFAULT 0, markup_cleared INTEGER NOT NULL DEFAULT 0,"
            " answer_text TEXT NOT NULL DEFAULT '', next_attempt_at REAL NOT NULL DEFAULT 0,"
            " finished_at REAL)")

    def _ensure_handoff_tables(self) -> None:
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS handoffs("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " platform TEXT NOT NULL,"
            " key TEXT NOT NULL,"
            " session INTEGER NOT NULL,"
            " path TEXT NOT NULL,"
            " size INTEGER NOT NULL,"
            " mtime_ns INTEGER NOT NULL,"
            " kind TEXT NOT NULL,"
            " state TEXT NOT NULL DEFAULT 'pending',"
            " job TEXT,"
            " received_at REAL NOT NULL,"
            " finished_at REAL,"
            " UNIQUE(key, path, size, mtime_ns))"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS handoffs_pending ON handoffs(state, id)")

    class _Tx:
        def __init__(self, store: "HubStore") -> None:
            self.store = store

        def __enter__(self) -> None:
            self.store._lock.acquire()
            try:
                self.store._db.execute("BEGIN IMMEDIATE")
            except BaseException:
                self.store._lock.release()
                raise

        def __exit__(self, kind: Any, *_: Any) -> None:
            try:
                self.store._db.execute("ROLLBACK" if kind else "COMMIT")
            finally:
                self.store._lock.release()

    def _tx(self) -> "HubStore._Tx":
        return HubStore._Tx(self)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def issue_archive(self, items: list[dict[str, Any]], now: float, ttl: float = 86400) -> None:
        """목록에서 본 경로·주인·잠금과 식별값을 한 번호에 묶는다."""
        ttl_sec = ttl if ttl > 0 else 86400
        with self._tx():
            self._db.execute("DELETE FROM archive_candidates WHERE expires<=?", (now - ttl_sec,))
            self._db.execute("DELETE FROM archive_attempts WHERE started<=?", (now - max(86400, ttl_sec),))
            for item in items:
                item["id"] = secrets.token_hex(16)
                item["expires_at"] = now + ttl_sec
                self._db.execute("INSERT INTO archive_candidates(id, item, expires) VALUES(?,?,?)",
                                 (item["id"], json.dumps(item, ensure_ascii=False), item["expires_at"]))

    def prepare_archive(self, ids: list[str], now: float, limit: int) -> dict[str, dict[str, Any]] | None:
        """한도와 첫 요청의 삭제 방식을 함께 확정한다. 바깥의 직렬 잠금은 마지막 답 저장까지 유지한다."""
        jobs: dict[str, dict[str, Any]] = {}
        with self._tx():
            new = []
            mode = "permanent"
            for ident in dict.fromkeys(ids):
                row = self._db.execute(
                    "SELECT c.item, c.expires, c.result, a.mode FROM archive_candidates c "
                    "LEFT JOIN archive_attempts a ON a.id=c.id WHERE c.id=?", (ident,)).fetchone()
                if not row or row[1] <= now:
                    reason = "expired" if row else "unknown"
                    jobs[ident] = dict(result=dict(id=ident, ok=False, reason=reason))
                elif row[2] is not None:
                    jobs[ident] = dict(result=json.loads(row[2]))
                else:
                    jobs[ident] = dict(item=json.loads(row[0]), mode=row[3] or mode, resumed=row[3] is not None)
                    if row[3] is None:
                        new.append((ident, now, mode))
            used = self._db.execute("SELECT COUNT(*) FROM archive_attempts WHERE started>?", (now - 3600,)).fetchone()[0]
            if new and used + len(new) > limit:
                return None
            self._db.executemany("INSERT INTO archive_attempts(id, started, mode) VALUES(?,?,?)", new)
        return jobs

    def finish_archive(self, ident: str, result: dict[str, Any]) -> None:
        with self._tx():
            self._db.execute("UPDATE archive_candidates SET result=? WHERE id=?", (json.dumps(result), ident))

    # ---- 선택 ----
    def _selection(self, platform: str) -> Selection | None:
        row = self._db.execute("SELECT number, selected, consent, origin FROM selection WHERE platform=?",
                               (platform,)).fetchone()
        return Selection(platform, row[0], bool(row[1]), row[2], row[3]) if row else None

    def selection(self, platform: str) -> Selection:
        """그 플랫폼의 희망 상태. 정한 적이 없으면 번호 0의 "선택 안 됨"이다."""
        with self._lock:
            return self._selection(platform) or Selection(platform, 0, False, "", "")

    def opt_in(self, platform: str) -> bool | None:
        """고지 동의가 필요한 플랫폼인가. 한 번도 보고받지 못했으면 None이다."""
        with self._lock:
            row = self._db.execute("SELECT opt_in FROM platforms WHERE platform=?", (platform,)).fetchone()
            return bool(row[0]) if row else None

    def platform_name(self, platform: str) -> str:
        """플랫폼이 마지막으로 알린 표시 이름. 한 번도 받지 못했으면 식별자다."""
        with self._lock:
            row = self._db.execute("SELECT name FROM platform_names WHERE platform=?", (platform,)).fetchone()
            return str(row[0]) if row else platform

    def _write(self, platform: str, number: int, selected: bool, consent: str, origin: str) -> Selection:
        if not 0 < number <= MAX_NUMBER:
            raise HubStoreError("선택 변경 번호가 범위를 벗어났습니다")
        self._db.execute(
            "INSERT INTO selection(platform, number, selected, consent, origin, updated_at) VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(platform) DO UPDATE SET number=excluded.number, selected=excluded.selected,"
            " consent=excluded.consent, origin=excluded.origin, updated_at=excluded.updated_at",
            (platform, number, int(selected), consent, origin, _now()))
        return Selection(platform, number, selected, consent, origin)

    def choose(self, platform: str, selected: bool, *, agree: bool = False) -> Selection:
        """사람이 플랫폼을 켜거나 끈다. 변경 번호를 하나 올린다(같은 상태를 다시 골라도 올린다: 플랫폼이 다시 시도한다).

        고지 동의가 필요한 플랫폼은 동의 기록이 있거나 이번에 동의(agree)해야 켤 수 있다. 끄기에는 동의가 필요 없고
        한 번 한 동의는 꺼도 남는다.
        """
        with self._tx():
            current = self._selection(platform)
            consent = current.consent if current else ""
            if selected:
                needs = self.opt_in(platform)
                if needs is None:
                    raise UnknownPlatform(platform)
                if needs and not consent:
                    if not agree:
                        raise ConsentRequired(platform)
                    consent = CONSENT_AGREED
            return self._write(platform, (current.number if current else 0) + 1, selected, consent, "user")

    def busy(self, platform: str) -> bool | None:
        """보고가 끊긴 뒤 녹화나 마무리를 할 수 있는가. 마지막 보고에 일이 남았거나, 플랫폼이 켜져 있었거나, 그 답으로
        켜라고 했으면 참이다. 그 뒤 고른 꺼짐은 적용됐다고 보지 않는다. 보고받은 적이 없으면 None이다."""
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?", (f"busy:{platform}",)).fetchone()
            return row[0] == "1" if row else None

    def observe(self, platform: str, *, applied_number: int, applied_selected: bool | None,
                opt_in: bool | None, busy: bool | None = None, name: str | None = None) -> Selection:
        """플랫폼의 상태 보고를 받아 답에 실을 희망 상태를 돌려준다(위 규칙). 기록이 없을 때의 이어받기는
        "없을 때만 넣기"라 같은 순간의 사람 고르기를 덮지 않는다."""
        if type(applied_number) is not int or not 0 <= applied_number <= MAX_NUMBER:
            raise HubStoreError("적용 번호가 범위를 벗어났습니다")
        with self._tx():
            if name is not None and self.platform_name(platform) != name:
                self._db.execute("INSERT INTO platform_names(platform, name) VALUES(?, ?)"
                                 " ON CONFLICT(platform) DO UPDATE SET name=excluded.name", (platform, name))
            if opt_in is not None and self.opt_in(platform) is not opt_in:
                # 보고는 몇 초마다 온다. 값이 바뀔 때만 쓴다(seen_at은 처음 보았거나 값이 바뀐 때다)
                self._db.execute(
                    "INSERT INTO platforms(platform, opt_in, seen_at) VALUES(?, ?, ?)"
                    " ON CONFLICT(platform) DO UPDATE SET opt_in=excluded.opt_in, seen_at=excluded.seen_at",
                    (platform, int(opt_in), _now()))
            chosen = self._settle(platform, applied_number, applied_selected)
            if busy is not None:
                busy = busy or applied_selected is True or chosen.selected
                if self.busy(platform) is not busy:
                    self._db.execute("INSERT INTO meta(key, value) VALUES(?, ?)"
                                     " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"busy:{platform}", str(int(busy))))
            return chosen

    def _settle(self, platform: str, applied_number: int, applied_selected: bool | None) -> Selection:
        """보고에 답할 희망 상태를 정한다. `observe`의 트랜잭션 안에서만 부른다."""
        current = self._selection(platform)
        if current is None:
            if applied_number == 0 or applied_selected is None:
                # 적용한 것이 없거나, 저장해 둔 선택을 알리지 않는 상대다: 잇지 않는다
                return Selection(platform, 0, False, "", "")
            return self._inherit(platform, applied_number, applied_selected)
        differs = applied_selected is not None and applied_selected != current.selected
        if current.number < applied_number or (current.number == applied_number and differs):
            if applied_number >= MAX_NUMBER:
                raise HubStoreError("적용 번호가 범위를 벗어났습니다")
            return self._write(platform, applied_number + 1, current.selected, current.consent, current.origin)
        return current

    def _inherit(self, platform: str, number: int, selected: bool) -> Selection:
        """기록이 없는 플랫폼이 적용해 둔 선택을 잇는다.

        이어받은 "켜짐"은 고지에 동의한 것으로 적는다: 옛 체계는 동의를 따로 저장하지 않고, 동의해야 켤 수 있으며
        켠 목록에 든 것이 곧 동의하고 켠 것이다. 이 규칙은 이 함수 한 곳에만 있다.
        """
        needs = self.opt_in(platform)
        consent = CONSENT_INHERITED if selected and needs is not False else ""
        return self._write(platform, number, selected, consent, "inherited")

    # ---- 허브의 설정 (알림·로그인·파일 관리자·격리) ----
    def settings(self) -> dict[str, Any]:
        with self._lock:
            rows = dict(self._db.execute("SELECT key, value FROM settings"))
        out = dict(SETTING_DEFAULTS)
        for key in SETTING_DEFAULTS:
            if key in rows:
                out[key] = json.loads(rows[key])
        return out

    def set_settings(self, values: dict[str, Any], *, telegram_path: Path | None = None) -> None:
        """값은 녹화 쪽과 같은 규칙으로 검사한다(범위 밖이면 ConfigError). 하나라도 틀리면 아무것도 바꾸지 않는다."""
        with self._tx():
            self._put_settings(values, telegram_path=telegram_path)

    def _put_settings(self, values: dict[str, Any], *, telegram_path: Path | None = None) -> None:
        unknown = sorted(set(values) - set(SETTING_DEFAULTS))
        if unknown:
            raise HubStoreError(f"허브의 설정이 아닙니다: {unknown[0]}")
        checked = {key: Settings.validate(key, value) for key, value in values.items()}
        if checked.get("notify_enabled") is True and telegram_path is not None:
            from ..core import telegram

            if not telegram.is_configured(telegram_path):
                raise ConfigError("봇 토큰과 chat_id를 먼저 저장해야 알림을 켤 수 있습니다")
        for key, value in checked.items():
            self._db.execute("INSERT INTO settings(key, value) VALUES(?, ?)"
                             " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, json.dumps(list(value) if isinstance(value, tuple) else value)))

    def import_seed(self, path: Path) -> str:
        """이전 도구가 만든 설정 씨앗을 이 DB에 한 번만 넣는다. 한 일을 돌려준다: 넣음·없음·""(이미 정함).

        넣을지는 이 DB가 처음 뜰 때 한 번 정한다: 그때 파일이 없었으면 나중에 생겨도 읽지 않는다(화면에서 바꾼 설정을
        덮지 않게). 파일은 그대로 둔다. 읽을 수 없거나 형식이 틀리면 값 없이 HubStoreError다(기본값으로 조용히 뜨지 않는다).
        """
        with self._tx():
            if self._db.execute("SELECT 1 FROM meta WHERE key='settings_seed'").fetchone():
                return ""
            values = _read_seed(path)
            done = SEED_NONE if values is None else SEED_IMPORTED
            if values:
                try:
                    self._put_settings(values)
                except ConfigError:
                    raise _seed_error() from None
            self._db.execute("INSERT INTO meta(key, value) VALUES('settings_seed', ?)", (done,))
            return done

    # ---- 알림 접수·발송 상태·정리 ----
    def _release_dedupe(self, platform: str, dedupe_key: str | None, dedupe_token: str | None) -> None:
        if dedupe_key and dedupe_token:
            self._db.execute("DELETE FROM notice_dedupe WHERE platform=? AND dedupe_key=? AND token=?",
                             (platform, dedupe_key, dedupe_token))

    def accept_notice(
        self,
        *,
        platform: str,
        notice_id: str,
        digest: str,
        extension: str,
        event: str,
        channel_id: str,
        rate: tuple[tuple[int, int], ...],
        text: str,
        dedupe_key_ext: str,
        dedupe_seconds_ext: int,
        buttons: list[dict[str, str]],
        created_at: float,
        expires_at: float,
        now: float,
        telegram_ready: bool,
    ) -> tuple[str, bool]:
        """알림 접수를 트랜잭션으로 판정·저장하고 (접수 결과, 새로 대기열에 넣었는가)를 돌려준다."""
        with self._tx():
            existing = self._db.execute(
                "SELECT digest, accepted FROM notices WHERE platform=? AND notice_id=?",
                (platform, notice_id),
            ).fetchone()
            if existing is not None:
                if existing[0] != digest:
                    raise NoticeConflict(notice_id)
                return str(existing[1]), False

            current = self.settings()
            is_ext = bool(extension)

            def reject(reason: str) -> tuple[str, bool]:
                self._db.execute(
                    "INSERT INTO notices(platform, notice_id, digest, accepted, outcome, extension, event,"
                    " text, created_at, accepted_at, expires_at, next_attempt_at, finished_at)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (platform, notice_id, digest, reason, reason, extension, event,
                     text, created_at, now, expires_at, now, now),
                )
                return reason, False

            if not current["notify_enabled"] or not telegram_ready:
                return reject("off")

            if not is_ext and event in telegram.EVENTS and not current.get(f"notify_{event}", False):
                return reject("off")

            pending_count = int(self._db.execute("SELECT COUNT(*) FROM notices WHERE outcome='pending'").fetchone()[0])
            if is_ext and pending_count >= telegram.EXT_QUEUE_SHARE:
                return reject("full")
            if not is_ext and pending_count >= telegram.QUEUE_MAX:
                return reject("full")

            if is_ext:
                horizon = max(w for w, _ in rate)
                self._db.execute("DELETE FROM notice_rates WHERE platform=? AND extension=? AND at <= ?",
                                 (platform, extension, now - horizon))
                for window, limit in rate:
                    count = int(self._db.execute(
                        "SELECT COUNT(*) FROM notice_rates WHERE platform=? AND extension=? AND at > ?",
                        (platform, extension, now - window),
                    ).fetchone()[0])
                    if count >= limit:
                        return reject("limited")

            dedupe_key: str | None = None
            dedupe_window = 0
            if is_ext:
                if dedupe_seconds_ext > 0:
                    dedupe_key = f"ext:{extension}:{dedupe_key_ext[:telegram.EXT_KEY_MAX]}"
                    dedupe_window = dedupe_seconds_ext
            else:
                dedupe_window = int(current["notify_dedupe_seconds"])
                if dedupe_window > 0:
                    dedupe_key = f"core:{event}:{channel_id}"

            if dedupe_key is not None and dedupe_window > 0:
                drow = self._db.execute(
                    "SELECT until FROM notice_dedupe WHERE platform=? AND dedupe_key=?",
                    (platform, dedupe_key),
                ).fetchone()
                if drow is not None and float(drow[0]) > now:
                    return reject("repeat")
                self._db.execute(
                    "INSERT INTO notice_dedupe(platform, dedupe_key, token, until) VALUES(?, ?, ?, ?)"
                    " ON CONFLICT(platform, dedupe_key) DO UPDATE SET token=excluded.token, until=excluded.until",
                    (platform, dedupe_key, notice_id, now + dedupe_window),
                )

            if is_ext:
                self._db.execute("INSERT INTO notice_rates(platform, extension, at) VALUES(?, ?, ?)",
                                 (platform, extension, now))

            markup_json: str | None = None
            if is_ext and buttons:
                row_buttons: list[dict[str, str]] = []
                for btn in buttons:
                    ref = "b:" + secrets.token_urlsafe(12)
                    self._db.execute(
                        "INSERT INTO button_refs(ref, platform, extension, value, created_at) VALUES(?, ?, ?, ?, ?)",
                        (ref, platform, extension, btn["value"], now),
                    )
                    row_buttons.append({"text": telegram.clean_button_label(btn["label"]), "callback_data": ref})
                markup_json = json.dumps({"inline_keyboard": [row_buttons]}, ensure_ascii=False)

            self._db.execute(
                "INSERT INTO notices(platform, notice_id, digest, accepted, outcome, extension, event,"
                " text, markup, dedupe_key, dedupe_token, created_at, accepted_at, expires_at, next_attempt_at)"
                " VALUES(?, ?, ?, 'queued', 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (platform, notice_id, digest, extension, event, text, markup_json,
                 dedupe_key, notice_id if dedupe_key else None, created_at, now, expires_at, now),
            )
            return "queued", True

    def notice_outcome(self, platform: str, notice_id: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT outcome FROM notices WHERE platform=? AND notice_id=?",
                (platform, notice_id),
            ).fetchone()
            return str(row[0]) if row is not None else "unknown"

    def recover_in_flight_notices(self, now: float) -> int:
        """재기동 시 전송 도중 중단된 줄을 복구한다. 불확실 재시도는 한 번 넘게 하지 않는다."""
        with self._tx():
            rows = self._db.execute(
                "SELECT platform, notice_id, uncertain_used, attempt_count, dedupe_key, dedupe_token"
                " FROM notices WHERE outcome='pending' AND in_flight=1",
            ).fetchall()
            for platform, notice_id, uncertain_used, attempt_count, dedupe_key, dedupe_token in rows:
                if uncertain_used or attempt_count >= len(telegram.RETRY_DELAYS):
                    self._db.execute(
                        "UPDATE notices SET outcome='failed', in_flight=0, finished_at=?"
                        " WHERE platform=? AND notice_id=?",
                        (now, platform, notice_id),
                    )
                    self._release_dedupe(platform, dedupe_key, dedupe_token)
                else:
                    self._db.execute(
                        "UPDATE notices SET in_flight=0, uncertain_used=1, attempt_count=attempt_count+1,"
                        " next_attempt_at=? WHERE platform=? AND notice_id=?",
                        (now, platform, notice_id),
                    )
            return len(rows)

    def drop_pending_notices(self, now: float) -> int:
        """수신처가 바뀌었다: 보내는 중이 아닌 대기 알림(재시도 대기 포함)을 실패로 끝내고 억제를 푼다."""
        with self._tx():
            rows = self._db.execute(
                "SELECT platform, notice_id, dedupe_key, dedupe_token FROM notices"
                " WHERE outcome='pending' AND in_flight=0",
            ).fetchall()
            for platform, notice_id, dedupe_key, dedupe_token in rows:
                self._db.execute(
                    "UPDATE notices SET outcome='failed', finished_at=? WHERE platform=? AND notice_id=?",
                    (now, platform, notice_id),
                )
                self._release_dedupe(platform, dedupe_key, dedupe_token)
            return len(rows)

    def next_due_notice(self, now: float) -> tuple[NoticeRow | None, float | None]:
        with self._lock:
            row = self._db.execute(
                "SELECT platform, notice_id, extension, event, text, markup, dedupe_key, dedupe_token,"
                " created_at, expires_at, first_attempt_at, attempt_count, uncertain_used, next_attempt_at"
                " FROM notices WHERE outcome='pending' AND in_flight=0"
                " ORDER BY next_attempt_at, rowid LIMIT 1",
            ).fetchone()
            if row is None:
                return None, None
            next_at = float(row[13])
            if next_at > now:
                return None, next_at
            markup = json.loads(row[5]) if row[5] else None
            return NoticeRow(
                platform=row[0], notice_id=row[1], extension=row[2], event=row[3], text=row[4],
                markup=markup, dedupe_key=row[6], dedupe_token=row[7],
                created_at=float(row[8]), expires_at=float(row[9]),
                first_attempt_at=float(row[10]) if row[10] is not None else None,
                attempt_count=int(row[11]), uncertain_used=bool(row[12]), next_attempt_at=next_at,
            ), now

    def mark_notice_expired(self, platform: str, notice_id: str, dedupe_key: str | None,
                            dedupe_token: str | None, now: float) -> None:
        with self._tx():
            changed = self._db.execute(
                "UPDATE notices SET outcome='expired', in_flight=0, finished_at=?"
                " WHERE platform=? AND notice_id=? AND outcome='pending'",
                (now, platform, notice_id),
            )
            if changed.rowcount == 1:
                self._release_dedupe(platform, dedupe_key, dedupe_token)

    def begin_notice_attempt(self, platform: str, notice_id: str, text: str, now: float) -> float | None:
        """보내는 중으로 적고 첫 시도 시각을 돌려준다. 그사이 끝난 알림이면 None(보내지 않는다)."""
        with self._tx():
            changed = self._db.execute(
                "UPDATE notices SET first_attempt_at=COALESCE(first_attempt_at, ?), text=?, in_flight=1"
                " WHERE platform=? AND notice_id=? AND outcome='pending'",
                (now, text, platform, notice_id),
            )
            if changed.rowcount != 1:
                return None
            row = self._db.execute(
                "SELECT first_attempt_at FROM notices WHERE platform=? AND notice_id=?",
                (platform, notice_id),
            ).fetchone()
            return float(row[0]) if row and row[0] is not None else now

    def finish_notice_attempt(
        self,
        platform: str,
        notice_id: str,
        *,
        ok: bool,
        retry: str | None,
        retry_after: int | None,
        now: float,
        first_attempt_at: float,
        attempt_count: int,
        uncertain_used: bool,
        dedupe_key: str | None,
        dedupe_token: str | None,
    ) -> tuple[str, int | None]:
        with self._tx():
            if ok:
                self._db.execute(
                    "UPDATE notices SET outcome='sent', in_flight=0, finished_at=?"
                    " WHERE platform=? AND notice_id=?",
                    (now, platform, notice_id),
                )
                return "sent", None
            can_retry = (
                retry is not None
                and not (retry == "uncertain" and uncertain_used)
                and attempt_count < len(telegram.RETRY_DELAYS)
            )
            wait = 0
            if can_retry:
                wait = telegram.RETRY_DELAYS[attempt_count] if retry_after is None else retry_after
                if (now - first_attempt_at) + wait > telegram.RETRY_MAX_AGE:
                    can_retry = False
            if can_retry:
                next_attempt = attempt_count + 1
                next_uncertain = 1 if (uncertain_used or retry == "uncertain") else 0
                self._db.execute(
                    "UPDATE notices SET in_flight=0, attempt_count=?, uncertain_used=?, next_attempt_at=?"
                    " WHERE platform=? AND notice_id=?",
                    (next_attempt, next_uncertain, now + wait, platform, notice_id),
                )
                return "retry", next_attempt
            self._db.execute(
                "UPDATE notices SET outcome='failed', in_flight=0, finished_at=?"
                " WHERE platform=? AND notice_id=?",
                (now, platform, notice_id),
            )
            self._release_dedupe(platform, dedupe_key, dedupe_token)
            return "failed", None

    def prune_notices(self, now: float) -> None:
        """끝난 알림은 하루, 단추 참조는 30일 뒤 지운다."""
        with self._tx():
            self._db.execute(
                "DELETE FROM notices WHERE outcome!='pending' AND finished_at IS NOT NULL AND finished_at <= ?",
                (now - 86400,),
            )
            self._db.execute("DELETE FROM button_refs WHERE created_at <= ?", (now - 30 * 86400,))
            self._db.execute("DELETE FROM notice_dedupe WHERE until <= ?", (now,))
            self._db.execute("DELETE FROM notice_rates WHERE at <= ?", (now - 3600,))
            self._db.execute(
                "DELETE FROM button_presses WHERE state!='pending' AND finished_at IS NOT NULL AND finished_at <= ?",
                (now - 86400,),
            )
            self._db.execute(
                "DELETE FROM handoffs WHERE state!='pending' AND finished_at IS NOT NULL AND finished_at <= ?",
                (now - HANDOFF_RETENTION_SECONDS,),
            )

    def count_button_refs(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM button_refs").fetchone()[0])

    # ---- 알림 단추 누름과 갱신 위치 ----
    def telegram_offset(self) -> int | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key='telegram_update_offset'").fetchone()
            return int(row[0]) if row is not None else None

    def _advance_offset_in_tx(self, update_id: int) -> int:
        next_offset = update_id + 1
        row = self._db.execute("SELECT value FROM meta WHERE key='telegram_update_offset'").fetchone()
        if row is not None:
            next_offset = max(int(row[0]), next_offset)
        self._db.execute(
            "INSERT INTO meta(key, value) VALUES('telegram_update_offset', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(next_offset),),
        )
        return next_offset

    def advance_telegram_offset(self, update_id: int) -> int:
        with self._tx():
            return self._advance_offset_in_tx(update_id)

    @staticmethod
    def _press_row(row: tuple[Any, ...]) -> ButtonPressRow:
        return ButtonPressRow(
            press_id=row[0], update_id=int(row[1]), ref=row[2], platform=row[3], extension=row[4], value=row[5],
            chat_id=row[6], message_id=int(row[7]) if row[7] is not None else None, pressed_at=int(row[8]),
            expires_at=float(row[9]), state=row[10], answered=bool(row[11]), markup_cleared=bool(row[12]),
            answer_text=row[13], next_attempt_at=float(row[14]),
        )

    def record_button_press(
        self,
        press_id: str,
        update_id: int,
        ref: str,
        chat_id: str,
        message_id: int | None,
        now: float,
    ) -> tuple[str, ButtonPressRow | None]:
        """단추 누름을 저장한 뒤 갱신 위치를 한 트랜잭션에서 전진시킨다."""
        with self._tx():
            exists = self._db.execute("SELECT 1 FROM button_presses WHERE press_id=?", (press_id,)).fetchone()
            if exists is not None:
                self._advance_offset_in_tx(update_id)
                return "duplicate", None
            found = self._db.execute(
                "SELECT platform, extension, value FROM button_refs WHERE ref=?", (ref,),
            ).fetchone()
            if found is None:
                self._advance_offset_in_tx(update_id)
                return "unknown", None
            platform, extension, value = str(found[0]), str(found[1]), str(found[2])
            pressed_at = max(1, int(now))
            expires_at = now + 600.0
            self._db.execute(
                "INSERT INTO button_presses(press_id, update_id, ref, platform, extension, value,"
                " chat_id, message_id, pressed_at, expires_at, state, answered, markup_cleared,"
                " answer_text, next_attempt_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, '', ?)",
                (press_id, update_id, ref, platform, extension, value, chat_id, message_id,
                 pressed_at, expires_at, now),
            )
            self._advance_offset_in_tx(update_id)
            return "pending", ButtonPressRow(
                press_id=press_id, update_id=update_id, ref=ref, platform=platform, extension=extension,
                value=value, chat_id=chat_id, message_id=message_id, pressed_at=pressed_at,
                expires_at=expires_at, state="pending", answered=False, markup_cleared=False,
                answer_text="", next_attempt_at=now,
            )

    def has_pending_presses(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM button_presses WHERE state='pending' LIMIT 1").fetchone() is not None

    def next_due_press(self, now: float) -> tuple[ButtonPressRow | None, float | None]:
        with self._lock:
            row = self._db.execute(
                "SELECT press_id, update_id, ref, platform, extension, value, chat_id, message_id,"
                " pressed_at, expires_at, state, answered, markup_cleared, answer_text, next_attempt_at"
                " FROM button_presses WHERE state='pending' ORDER BY next_attempt_at, rowid LIMIT 1",
            ).fetchone()
            if row is None:
                return None, None
            next_at = float(row[14])
            if next_at > now:
                return None, next_at
            return self._press_row(row), now

    def mark_press_answered(self, press_id: str, *, next_attempt_at: float) -> None:
        with self._tx():
            self._db.execute(
                "UPDATE button_presses SET answered=1, next_attempt_at=? WHERE press_id=? AND state='pending'",
                (next_attempt_at, press_id),
            )

    def finish_button_press(
        self,
        press_id: str,
        *,
        state: str,
        answered: bool,
        markup_cleared: bool,
        answer_text: str,
        now: float,
    ) -> None:
        with self._tx():
            self._db.execute(
                "UPDATE button_presses SET state=?, answered=MAX(answered, ?),"
                " markup_cleared=MAX(markup_cleared, ?), answer_text=?, finished_at=? WHERE press_id=?",
                (state, int(answered), int(markup_cleared), answer_text, now, press_id),
            )

    def get_button_press(self, press_id: str) -> ButtonPressRow | None:
        with self._lock:
            row = self._db.execute(
                "SELECT press_id, update_id, ref, platform, extension, value, chat_id, message_id,"
                " pressed_at, expires_at, state, answered, markup_cleared, answer_text, next_attempt_at"
                " FROM button_presses WHERE press_id=?",
                (press_id,),
            ).fetchone()
            return self._press_row(row) if row is not None else None

    # ---- 후처리 인계 ----
    def record_handoff(
        self,
        *,
        platform: str,
        key: str,
        session: int,
        path: str,
        size: int,
        mtime_ns: int,
        kind: str,
        now: float | None = None,
        skipped: bool = False,
    ) -> tuple[bool, str | None]:
        """후처리 인계를 저장한 뒤 (새 줄 여부, 적힌 job)을 돌려준다(FULL).

        후처리 기능이 없는 허브는 새 줄을 받으면서 건너뜀으로 끝낸다.
        같은 키·경로·크기·시각이면 기존 줄을 그대로 두고 그 줄의 job을 돌려준다.
        """
        ts = time.time() if now is None else float(now)
        with self._tx():
            row = self._db.execute(
                "SELECT job FROM handoffs WHERE key=? AND path=? AND size=? AND mtime_ns=?",
                (key, path, size, mtime_ns),
            ).fetchone()
            if row is not None:
                return False, str(row[0]) if row[0] is not None else None
            state, finished_at = ("skipped", ts) if skipped else ("pending", None)
            self._db.execute(
                "INSERT INTO handoffs(platform, key, session, path, size, mtime_ns, kind, state, job, received_at, finished_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (platform, key, session, path, size, mtime_ns, kind, state, ts, finished_at),
            )
            return True, None

    def next_handoffs(self, limit: int) -> list[dict[str, Any]]:
        """아직 처리하지 않은 인계 줄을 받은 순서로 돌려준다."""
        if limit <= 0:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT id, platform, key, session, path, size, mtime_ns, kind, received_at"
                " FROM handoffs WHERE state='pending' ORDER BY id LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "platform": str(r[1]),
                "key": str(r[2]),
                "session": int(r[3]),
                "path": str(r[4]),
                "size": int(r[5]),
                "mtime_ns": int(r[6]),
                "kind": str(r[7]),
                "received_at": float(r[8]),
            }
            for r in rows
        ]

    def finish_handoff(self, id: int, result: str, job: str | None = None, *, now: float | None = None) -> bool:
        """인계 줄 하나를 끝낸다(`job` 또는 `skipped`). 이미 끝난 줄은 바꾸지 않고 거짓을 돌려준다."""
        if result not in HANDOFF_RESULTS:
            raise ValueError(f"허용하지 않는 인계 결과입니다: {result}")
        if job is not None and not isinstance(job, str):
            raise ValueError("job은 문자열이어야 합니다")
        ts = time.time() if now is None else float(now)
        with self._tx():
            cur = self._db.execute(
                "UPDATE handoffs SET state=?, job=?, finished_at=? WHERE id=? AND state='pending'",
                (result, job if result == "job" else None, ts, int(id)),
            )
            return cur.rowcount == 1

    def prune_handoffs(self, now: float) -> int:
        """끝난 인계 줄 가운데 90일이 지난 것만 지운다. 대기 중인 줄은 지우지 않는다."""
        with self._tx():
            cur = self._db.execute(
                "DELETE FROM handoffs WHERE state!='pending' AND finished_at IS NOT NULL AND finished_at <= ?",
                (float(now) - HANDOFF_RETENTION_SECONDS,),
            )
            return cur.rowcount


def _seed_error() -> HubStoreError:
    return HubStoreError(f"허브 설정 씨앗({SEED_NAME})을 읽을 수 없거나 형식이 맞지 않습니다. "
                         "자료 이전 도구의 verify로 확인한 뒤 다시 띄우십시오")


def _read_seed(path: Path) -> dict[str, Any] | None:
    """씨앗의 settings 객체. 파일이 없으면 None이다."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise _seed_error() from None
    try:
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError
            raw = file.read(MAX_SEED_BYTES + 1)
        if len(raw) > MAX_SEED_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or set(data) != {"settings"} or not isinstance(data["settings"], dict):
            raise ValueError
        values: dict[str, Any] = data["settings"]
        # 저장돼 있던 값 그대로여야 한다: 글자를 숫자나 참·거짓으로 바꿔 읽지 않는다
        if any(key not in _SEED_TYPES or type(value) is not _SEED_TYPES[key] for key, value in values.items()):
            raise ValueError
        return values
    except (OSError, ValueError, RecursionError):
        raise _seed_error() from None
