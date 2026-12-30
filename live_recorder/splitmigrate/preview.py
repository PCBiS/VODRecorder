"""운영 자료 이전 미리 보기 (DESIGN-modular 9.9·9.16).

녹화 DB와 다운로드 DB 사본을 읽기 전용으로 열어 판정 집계와 멈춤 사유만 보고한다.
주소·제목·파일 이름·쿠키·채널 ID 같은 값은 절대 찍지 않는다(개수와 설정 키 이름, 표 이름과 판정만).
원본 폴더의 어떤 파일도 바꾸거나 만들지 않도록 언제나 `mode=ro&immutable=1`로 열고
`PRAGMA query_only = ON`과 `PRAGMA temp_store = MEMORY`를 건다. `mode=ro`만으로는 `-shm`을 고쳐 쓴다.
`-wal`에 내용이 남은 사본은 본체만 읽으면 옛 내용이 되므로 열지 않고 정리된 사본을 다시 받게 한다.

멈춤 사유(`stop_reasons`)는 이전을 시작하면 안 되는 것, 주의(`warnings`)는 이전 전에 알고 있어야 하지만
미리 보기는 통과시키는 것이다(종료 코드는 멈춤 사유만 본다).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

from .owners import KNOWN_PLATFORMS, STOP_VERDICTS, classify_downloads_db, is_known_platform
from .settings import CATEGORIES, EXTENSION_OWNERS, classify_setting

EXIT_OK = 0
EXIT_STOP = 3
EXIT_USAGE = 2

# 이 도구가 아는 DB 형식 판. 앱의 상수와 같은지는 시험이 대조한다
RECORDER_SCHEMA_VERSION = 5
DOWNLOADS_SCHEMA_VERSION = 2
RECORDER_PLATFORM_TABLES: tuple[str, ...] = ("channels", "channel_state", "sessions", "control", "merges")
# 옮기지 않는 표. 분리 전에는 쓰이지 않던 기능의 자료라 없는 것으로 본다(지난 부분 받기 작업)
RECORDER_SKIPPED_TABLES: tuple[str, ...] = ("past_jobs",)
DOWNLOADS_REQUIRED_TABLES: tuple[str, ...] = (
    "downloads",
    "records",
    "requests",
    "logs",
    "catalog_videos",
    "catalog_channels",
    "replay_channels",
    "replay_channels_removed",
)
_SAFE_NAME_RE = re.compile(r"[a-z0-9_]{1,40}\Z")
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9_:.-]{1,80}\Z")


class UnsettledCopyError(Exception):
    """`-wal`에 내용이 남아 본체만으로는 최신이 아닌 DB 사본."""


def _open_readonly(path: Path) -> sqlite3.Connection:
    """원본을 바꾸지 않고 임시 파일도 만들지 않는 읽기 전용 SQLite 연결."""
    abs_path = Path(os.path.abspath(path))
    if not abs_path.is_file():
        raise FileNotFoundError(f"DB 파일을 찾지 못했습니다: {abs_path.name}")
    real_path = Path(os.path.realpath(abs_path))
    candidates = [abs_path] if real_path == abs_path else [abs_path, real_path]
    for cand in candidates:
        # -wal은 아직 본체에 옮기지 않은 내용, -journal은 끝나지 않은 쓰기의 흔적이다. 어느 쪽이든 본체만 읽으면 틀린다
        for suffix in ("-wal", "-journal"):
            side = Path(f"{cand}{suffix}")
            if side.exists() and side.stat().st_size > 0:
                raise UnsettledCopyError(
                    f"정리되지 않은 DB 사본입니다({abs_path.name}의 {suffix}에 내용이 남아 있음). "
                    "앱을 멈춘 뒤의 사본이나 SQLite 백업 기능으로 만든 사본을 쓰십시오"
                )
    quoted = quote(str(real_path), safe="/")
    db = sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA temp_store = MEMORY")
    except BaseException:
        db.close()
        raise
    return db


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _preview_recorder_settings(db: sqlite3.Connection, tables: set[str]) -> tuple[dict[str, Any], list[str], list[str]]:
    stop_reasons: list[str] = []
    warnings: list[str] = []
    if "settings" not in tables:
        return (
            {
                "total": 0,
                "by_category": {cat: 0 for cat in CATEGORIES},
                "unknown_keys": [],
                "legacy_keys": [],
                "ext_enabled_by_owner": {},
                "unknown_extensions": [],
                "replay_window_rules_by_platform": {},
            },
            ["녹화 DB에 settings 표가 없습니다"],
            [],
        )

    by_category: Counter[str] = Counter()
    unknown_keys: list[str] = []
    legacy_keys: list[str] = []
    ext_enabled_by_owner: Counter[str] = Counter()
    unknown_extensions: list[str] = []
    window_rules_by_platform: Counter[str] = Counter()
    total = 0

    for raw_key, raw_value in db.execute("SELECT key, value FROM settings ORDER BY key"):
        key = str(raw_key)
        total += 1
        cat = classify_setting(key)
        by_category[cat] += 1
        if cat == "unknown":
            unknown_keys.append(key if _SAFE_KEY_RE.fullmatch(key) else "<invalid>")
        elif cat == "legacy":
            legacy_keys.append(key)

        if key == "ext:enabled":
            try:
                parsed = json.loads(raw_value)
            except (TypeError, ValueError):
                stop_reasons.append("설정 ext:enabled의 JSON 형식을 읽지 못했습니다")
                continue
            if not isinstance(parsed, list):
                stop_reasons.append("설정 ext:enabled가 목록이 아닙니다")
                continue
            for item in parsed:
                if not isinstance(item, str):
                    unknown_extensions.append("<non-string>")
                    continue
                owner = EXTENSION_OWNERS.get(item)
                if owner is None:
                    safe = item if _SAFE_NAME_RE.fullmatch(item) else "<invalid>"
                    unknown_extensions.append(safe)
                else:
                    ext_enabled_by_owner[owner] += 1
        elif key in ("ext:downloads:replay_window_rules", "replay_window_rules"):
            try:
                rules = json.loads(raw_value)
            except (TypeError, ValueError):
                stop_reasons.append(f"설정 {key}의 JSON 형식을 읽지 못했습니다")
                continue
            if not isinstance(rules, list):
                stop_reasons.append(f"설정 {key}가 목록이 아닙니다")
                continue
            for rule in rules:
                if not isinstance(rule, dict):
                    window_rules_by_platform["unknown"] += 1
                    continue
                target = rule.get("target")
                if not target:
                    window_rules_by_platform["global"] += 1
                elif isinstance(target, str) and ":" in target:
                    plat, channel_part = target.split(":", 1)
                    if is_known_platform(plat) and channel_part:
                        window_rules_by_platform[plat] += 1
                    else:
                        window_rules_by_platform["unknown"] += 1
                else:
                    window_rules_by_platform["unknown"] += 1

    if unknown_keys:
        stop_reasons.append(f"모르는 설정 키 {len(unknown_keys)}개: {', '.join(sorted(set(unknown_keys)))}")
    if unknown_extensions:
        # 앱도 모르는 확장 이름은 기록만 남기고 넘어간다(`extension_missing`). 주인을 알 수 없으므로 허브에 그대로 보관한다
        deduped = sorted(set(unknown_extensions))
        warnings.append(f"모르는 확장 이름 {len(deduped)}개(허브에 그대로 보관): {', '.join(deduped)}")
    if window_rules_by_platform.get("unknown", 0):
        stop_reasons.append(f"시간대 규칙에 대상을 알 수 없는 항목 {window_rules_by_platform['unknown']}개")

    return (
        {
            "total": total,
            "by_category": {cat: by_category.get(cat, 0) for cat in CATEGORIES},
            "unknown_keys": sorted(set(unknown_keys)),
            "legacy_keys": sorted(legacy_keys),
            "ext_enabled_by_owner": dict(sorted(ext_enabled_by_owner.items())),
            "unknown_extensions": sorted(set(unknown_extensions)),
            "replay_window_rules_by_platform": dict(sorted(window_rules_by_platform.items())),
        },
        stop_reasons,
        warnings,
    )


def preview_recorder(path: str | Path) -> dict[str, Any]:
    """녹화 DB 사본을 읽기 전용으로 점검해 요약을 돌려준다."""
    db = _open_readonly(Path(path))
    try:
        tables = _table_names(db) - set(RECORDER_SKIPPED_TABLES)
        stop_reasons: list[str] = []
        warnings: list[str] = []
        schema_version: str | int | None = None
        schema_ok = True
        if "meta" in tables:
            row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is not None:
                raw_ver = str(row[0])
                schema_version = int(raw_ver) if raw_ver.isascii() and raw_ver.isdigit() else "<invalid>"
            if not isinstance(schema_version, int):
                schema_ok = False
                stop_reasons.append("녹화 DB의 형식 판을 읽지 못했습니다")
            elif schema_version < RECORDER_SCHEMA_VERSION:
                schema_ok = False
                stop_reasons.append(
                    f"녹화 DB 형식이 {schema_version}판입니다({RECORDER_SCHEMA_VERSION}판보다 낮음). 먼저 앱으로 열어 형식을 올려야 합니다"
                )
            elif schema_version > RECORDER_SCHEMA_VERSION:
                schema_ok = False
                stop_reasons.append(
                    f"이 도구가 모르는 녹화 DB 형식입니다({schema_version}판, 아는 판: {RECORDER_SCHEMA_VERSION}판). 도구를 새 판으로 올려야 합니다"
                )
        else:
            schema_ok = False
            stop_reasons.append("녹화 DB에 meta 표가 없습니다")

        expected = set(RECORDER_PLATFORM_TABLES) | {"meta", "settings"}
        missing_tables = sorted(expected - tables)
        extra_tables = sorted(tables - expected)
        for name in RECORDER_PLATFORM_TABLES:
            if name not in tables:
                stop_reasons.append(f"녹화 DB에 필수 표가 없습니다: {name}")
        if extra_tables:
            # 어디로 옮길지 정해지지 않은 표가 있으면 그 자료를 잃을 수 있다(표 이름은 찍지 않고 수만 적는다)
            stop_reasons.append(f"녹화 DB에 이 도구가 모르는 표 {len(extra_tables)}개")
        extra_tables = [name if _SAFE_NAME_RE.fullmatch(name) else "<invalid>" for name in extra_tables]

        table_reports: dict[str, dict[str, Any]] = {}
        for name in RECORDER_PLATFORM_TABLES:
            if name not in tables:
                continue
            cols = {str(r[1]) for r in db.execute(f"PRAGMA table_info({name})")}
            if "platform" not in cols:
                stop_reasons.append(f"녹화 DB {name} 표에 platform 칸이 없습니다(먼저 앱으로 형식을 올려야 합니다)")
                schema_ok = False
                table_reports[name] = {"total": 0, "by_platform": {}, "empty_platform": 0, "unknown_platform": 0}
                continue
            total = 0
            by_platform: Counter[str] = Counter()
            empty_count = 0
            unknown_count = 0
            for raw_plat, raw_cnt in db.execute(f"SELECT platform, count(*) FROM {name} GROUP BY platform"):
                cnt = int(raw_cnt)
                total += cnt
                if raw_plat is None or raw_plat == "":
                    empty_count += cnt
                elif is_known_platform(raw_plat):
                    by_platform[str(raw_plat)] += cnt
                else:
                    unknown_count += cnt
            if empty_count:
                stop_reasons.append(f"녹화 DB {name} 표에 플랫폼 칸이 빈 줄 {empty_count}개")
            if unknown_count:
                stop_reasons.append(f"녹화 DB {name} 표에 모르는 플랫폼 값 {unknown_count}개")
            entry: dict[str, Any] = {
                "total": total,
                "by_platform": dict(sorted(by_platform.items())),
                "empty_platform": empty_count,
                "unknown_platform": unknown_count,
            }
            if name == "control" and "done_at" in cols:
                pending = int(db.execute("SELECT count(*) FROM control WHERE done_at IS NULL").fetchone()[0])
                entry["pending"] = pending
                if pending:
                    warnings.append(f"녹화 DB control 표에 처리 전 요청 {pending}개(실제로 옮기기 전에 모두 처리돼 있어야 합니다)")
            table_reports[name] = entry

        settings_report, settings_stops, settings_warnings = _preview_recorder_settings(db, tables)
        stop_reasons.extend(settings_stops)
        warnings.extend(settings_warnings)

        return {
            "schema_version": schema_version,
            "schema_ok": schema_ok,
            "tables": table_reports,
            "extra_tables": extra_tables,
            "missing_tables": missing_tables,
            "settings": settings_report,
            "stop_reasons": stop_reasons,
            "warnings": warnings,
        }
    finally:
        db.close()


def preview_downloads(path: str | Path) -> dict[str, Any]:
    """다운로드 DB 사본을 읽기 전용으로 점검해 요약을 돌려준다."""
    db = _open_readonly(Path(path))
    try:
        version_row = db.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0]) if version_row is not None else 0
        tables = _table_names(db)
        expected = set(DOWNLOADS_REQUIRED_TABLES)
        missing_tables = sorted(expected - tables)
        extra_tables = sorted(tables - expected)
        safe_extra = [name if _SAFE_NAME_RE.fullmatch(name) else "<invalid>" for name in extra_tables]
        stop_reasons: list[str] = []
        warnings: list[str] = []

        if version < DOWNLOADS_SCHEMA_VERSION:
            stop_reasons.append(
                f"다운로드 DB 형식이 {version}판입니다({DOWNLOADS_SCHEMA_VERSION}판보다 낮음). 먼저 앱으로 열어 형식을 올려야 합니다"
            )
        elif version > DOWNLOADS_SCHEMA_VERSION:
            stop_reasons.append(
                f"이 도구가 모르는 다운로드 DB 형식입니다({version}판, 아는 판: {DOWNLOADS_SCHEMA_VERSION}판). 도구를 새 판으로 올려야 합니다"
            )
        elif missing_tables:
            stop_reasons.append(f"다운로드 DB에 필수 표가 없습니다: {', '.join(missing_tables)}")
        if stop_reasons:
            return {
                "present": True,
                "schema_version": version,
                "schema_ok": False,
                "tables": {},
                "logs": {},
                "downloads_merge_pairs": 0,
                "downloads_merge_stop_pairs": 0,
                "mixed_rows": 0,
                "orphan_log_rows": 0,
                "orphan_log_jobs": 0,
                "by_platform_total": {},
                "extra_tables": safe_extra,
                "missing_tables": missing_tables,
                "stop_reasons": stop_reasons,
                "warnings": [],
            }
        if extra_tables:
            stop_reasons.append(f"다운로드 DB에 이 도구가 모르는 표 {len(extra_tables)}개")

        result = classify_downloads_db(db)
        table_reports: dict[str, dict[str, Any]] = {}
        by_platform_total: Counter[str] = Counter()
        mixed_rows = 0
        for name, summary in result.tables.items():
            table_reports[name] = {
                "total": summary.total,
                "by_verdict": summary.by_verdict,
                "by_platform": summary.by_platform,
                "mixed": summary.mixed,
            }
            mixed_rows += summary.mixed
            for plat, cnt in summary.by_platform.items():
                by_platform_total[plat] += cnt
            for verdict in sorted(STOP_VERDICTS):
                cnt = summary.by_verdict.get(verdict, 0)
                if cnt:
                    stop_reasons.append(f"다운로드 DB {name} 표에 {verdict} 판정 {cnt}줄")

        if result.downloads_merge_stop_pairs:
            stop_reasons.append(f"다운로드 DB downloads 표에 합칠 수 없는 겹침 묶음 {result.downloads_merge_stop_pairs}쌍")

        for plat, cnt in result.logs.by_platform_rows.items():
            by_platform_total[plat] += cnt
        if result.logs.orphan_rows:
            warnings.append(f"다운로드 DB logs 표에 주인 작업이 없는 줄 {result.logs.orphan_rows}개(옮기지 않음)")

        logs_report: dict[str, Any] = {
            "total_rows": result.logs.total_rows,
            "total_jobs": result.logs.total_jobs,
            "by_platform_rows": result.logs.by_platform_rows,
            "by_platform_jobs": result.logs.by_platform_jobs,
            "orphan_rows": result.logs.orphan_rows,
            "orphan_jobs": result.logs.orphan_jobs,
            "unknown_owner_rows": result.logs.unknown_owner_rows,
            "unknown_owner_jobs": result.logs.unknown_owner_jobs,
        }

        return {
            "present": True,
            "schema_version": version,
            "schema_ok": True,
            "tables": table_reports,
            "logs": logs_report,
            "downloads_merge_pairs": result.downloads_merge_pairs,
            "downloads_merge_stop_pairs": result.downloads_merge_stop_pairs,
            "mixed_rows": mixed_rows,
            "orphan_log_rows": result.logs.orphan_rows,
            "orphan_log_jobs": result.logs.orphan_jobs,
            "by_platform_total": {p: by_platform_total.get(p, 0) for p in KNOWN_PLATFORMS if by_platform_total.get(p, 0)},
            "extra_tables": safe_extra,
            "missing_tables": missing_tables,
            "stop_reasons": stop_reasons,
            "warnings": warnings,
        }
    finally:
        db.close()


def preview_all(recorder_db: str | Path, downloads_db: str | Path | None = None) -> dict[str, Any]:
    """녹화 DB와(있으면) 다운로드 DB 사본을 점검해 하나의 사전으로 돌려준다."""
    recorder = preview_recorder(recorder_db)
    if downloads_db is None:
        downloads: dict[str, Any] = {
            "present": False,
            "schema_version": None,
            "schema_ok": True,
            "tables": {},
            "logs": {},
            "downloads_merge_pairs": 0,
            "downloads_merge_stop_pairs": 0,
            "mixed_rows": 0,
            "orphan_log_rows": 0,
            "orphan_log_jobs": 0,
            "by_platform_total": {},
            "extra_tables": [],
            "missing_tables": [],
            "stop_reasons": [],
            "warnings": [],
        }
    else:
        downloads = preview_downloads(downloads_db)
    stop_reasons = list(recorder["stop_reasons"]) + list(downloads["stop_reasons"])
    return {
        "stop": bool(stop_reasons),
        "stop_reasons": stop_reasons,
        "warnings": list(recorder["warnings"]) + list(downloads["warnings"]),
        "recorder": recorder,
        "downloads": downloads,
    }


def format_text(report: dict[str, Any]) -> str:
    """미리 보기 결과를 사람이 읽는 글로 만든다(민감 값 없음)."""
    lines: list[str] = []
    rec = report["recorder"]
    dl = report["downloads"]

    lines.append(f"[녹화 DB] 형식 판={rec['schema_version']} 정상={rec['schema_ok']}")
    for name, info in rec["tables"].items():
        extra = f" 대기={info['pending']}" if "pending" in info else ""
        lines.append(
            f"  {name}: 합계={info['total']} 플랫폼={info['by_platform']} "
            f"빈값={info['empty_platform']} 모름={info['unknown_platform']}{extra}"
        )
    settings = rec["settings"]
    lines.append(f"  settings: 합계={settings['total']} 분류={settings['by_category']}")
    if settings["unknown_keys"]:
        lines.append(f"    모르는 키: {', '.join(settings['unknown_keys'])}")
    if settings["legacy_keys"]:
        lines.append(f"    옛 이름 키: {', '.join(settings['legacy_keys'])}")
    if settings["ext_enabled_by_owner"]:
        lines.append(f"    ext:enabled 주인별: {settings['ext_enabled_by_owner']}")
    if settings["unknown_extensions"]:
        lines.append(f"    모르는 확장: {', '.join(settings['unknown_extensions'])}")
    if settings["replay_window_rules_by_platform"]:
        lines.append(f"    시간대 규칙 분포: {settings['replay_window_rules_by_platform']}")

    if not dl.get("present", True):
        lines.append("[다운로드 DB] 다운로드 DB 없음")
    else:
        lines.append(f"[다운로드 DB] 형식 판={dl['schema_version']} 정상={dl['schema_ok']}")
        for name, info in dl["tables"].items():
            mixed = f" 섞임={info['mixed']}" if info["mixed"] else ""
            lines.append(f"  {name}: 합계={info['total']} 판정={info['by_verdict']} 플랫폼={info['by_platform']}{mixed}")
        if dl["logs"]:
            logs = dl["logs"]
            lines.append(
                f"  logs: 줄={logs['total_rows']}(작업 {logs['total_jobs']}) "
                f"플랫폼별줄={logs['by_platform_rows']} "
                f"주인없음={logs['orphan_rows']}(작업 {logs['orphan_jobs']}) "
                f"미판정주인={logs['unknown_owner_rows']}(작업 {logs['unknown_owner_jobs']})"
            )
        lines.append(
            f"  요약: 플랫폼별합계={dl['by_platform_total']} 섞인줄={dl['mixed_rows']} "
            f"합칠쌍={dl['downloads_merge_pairs']} 겹침멈춤={dl['downloads_merge_stop_pairs']} "
            f"주인없는로그={dl['orphan_log_rows']}(작업 {dl['orphan_log_jobs']})"
        )

    if report["warnings"]:
        lines.append(f"[주의] {len(report['warnings'])}건")
        for warning in report["warnings"]:
            lines.append(f"  - {warning}")
    if report["stop"]:
        lines.append(f"[판정] 멈춤 ({len(report['stop_reasons'])}건)")
        for reason in report["stop_reasons"]:
            lines.append(f"  - {reason}")
    else:
        lines.append("[판정] 통과 (멈춤 사유 없음)")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m live_recorder.splitmigrate", description="플랫폼 분리 자료 이전 도구")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("preview", help="DB 사본을 읽기 전용으로 점검하고 판정 집계를 출력합니다")
    p.add_argument("--recorder-db", required=True, help="녹화 DB 사본 경로")
    p.add_argument("--downloads-db", required=False, default=None, help="다운로드 DB 사본 경로(없으면 생략 가능)")
    p.add_argument("--json", action="store_true", help="JSON으로 출력합니다")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command != "preview":
        parser.error(f"지원하지 않는 명령입니다: {args.command}")
    try:
        report = preview_all(args.recorder_db, args.downloads_db)
    except (FileNotFoundError, UnsettledCopyError, sqlite3.Error) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(format_text(report))
    return EXIT_STOP if report["stop"] else EXIT_OK
