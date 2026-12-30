"""다운로드 DB 줄마다 주인 플랫폼을 가리는 판정 (DESIGN-modular 9.16).

플랫폼 폴더(`live_recorder/platforms/<이름>/`)를 import하지 않고 이 모듈 안의 자료 표로만 판정한다.
플랫폼 폴더를 뺀 설치본에서도 그 플랫폼의 줄을 알아보고 보관할 수 있어야 하기 때문이다.
표가 실제 코드와 어긋나지 않는지는 `tests/common/test_splitmigrate_owners.py`의 대조 시험이 지킨다.

근거가 센 순서(앞의 근거로 정하고 뒤의 것은 대조에만 쓴다):
- 받은 기록(`downloads`): 열쇠 꼴 → 대조: 플랫폼 칸
- 작업(`records`의 `job`): 본문의 `kind` → 대조: 본문의 `platform`, 주소의 호스트, 플랫폼 칸
- 분석(`records`의 `analysis`): 항목마다 `kind`(항목이 없으면 `_urls`의 호스트) → 대조: 항목의 `platform`, 주소의 호스트
  (줄의 플랫폼 칸은 주인 판정 근거로 쓰지 않고 같음/옛 칸 표시에서만 본다)
- 요청 기록(`requests`): `ids`가 가리키는 작업들의 주인(작업이 없으면 본문 항목의 주소)
- 작업 로그(`logs`): 작업 번호의 주인(주인 작업이 없는 로그는 옮기지 않고 수만 센다)
- 수집 목록·채널 표(`catalog_videos`, `catalog_channels`, `replay_channels`, `replay_channels_removed`): 플랫폼 칸

판정 다섯 가지:
- `ok`(같음): 근거가 모두 같다.
- `stale`(옛 칸): 센 근거와 다른 것이 기본값(`chzzk`)이나 빈 값으로 찍힌 플랫폼 칸뿐이다.
- `mixed`(섞임): 분석이나 요청 한 줄에 플랫폼이 여럿이다.
- `conflict`(어긋남): 센 근거와 대조 근거가 서로 다르다(멈춤 사유).
- `unknown`(모름): 근거가 없거나 모르는 종류·열쇠·플랫폼이다(멈춤 사유).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import urlsplit

Verdict = Literal["ok", "stale", "mixed", "conflict", "unknown"]
STOP_VERDICTS: frozenset[str] = frozenset({"conflict", "unknown"})

DEFAULT_PLATFORM = "chzzk"
KNOWN_PLATFORMS: tuple[str, ...] = ("chzzk", "youtube", "cime")
_KNOWN_PLATFORM_SET: frozenset[str] = frozenset(KNOWN_PLATFORMS)

# 작업 종류 이름 → 주인 플랫폼. 플랫폼 폴더를 import하지 않고 여기에 자료로 둔다
JOB_KINDS: dict[str, str] = {
    "video": "chzzk",
    "clip": "chzzk",
    "youtube": "youtube",
    "cime_vod": "cime",
    "cime_clip": "cime",
}

# 작업 종류 이름 → `downloads.video` 열쇠 접두(빈 문자열이면 숫자만인 열쇠)
KIND_KEY_PREFIXES: dict[str, str] = {
    "video": "",
    "clip": "clip:",
    "youtube": "youtube:",
    "cime_vod": "cime:vod:",
    "cime_clip": "cime:clip:",
}

# `downloads.video` 열쇠 접두 → 주인 플랫폼(숫자만인 열쇠는 치지직 다시보기)
KEY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("clip:", "chzzk"),
    ("youtube:", "youtube"),
    ("cime:vod:", "cime"),
    ("cime:clip:", "cime"),
)

# 주소의 호스트(소문자) → 주인 플랫폼. 각 플랫폼 주소 인식 규칙이 받는 호스트를 모두 적는다
HOSTS: dict[str, str] = {
    "chzzk.naver.com": "chzzk",
    "www.chzzk.naver.com": "chzzk",
    "m.chzzk.naver.com": "chzzk",
    "youtube.com": "youtube",
    "www.youtube.com": "youtube",
    "m.youtube.com": "youtube",
    "music.youtube.com": "youtube",
    "youtu.be": "youtube",
    "www.youtu.be": "youtube",
    "ci.me": "cime",
    "www.ci.me": "cime",
}

PLATFORM_COLUMN_TABLES: tuple[str, ...] = (
    "catalog_videos",
    "catalog_channels",
    "replay_channels",
    "replay_channels_removed",
)

# 기본 켜짐 여부(opt_in=False인 플랫폼이 참). 플랫폼 폴더를 불러오지 않고 자료로 둔다
PLATFORM_DEFAULT_ENABLED: dict[str, bool] = {
    "chzzk": True,
    "youtube": False,
    "cime": False,
}

# 플랫폼 폴더 바로 아래로 옮기는 고정 파일·폴더: (원본 상대 접두, 주인 플랫폼, 폴더 여부, 보고 범주)
PLATFORM_DATA_PATHS: tuple[tuple[str, str, bool, str], ...] = (
    ("cime-channels.json", "cime", False, "cime_channels"),
    ("vendor/yt-dlp", "youtube", True, "youtube_vendor"),
)

_DIGITS_RE = re.compile(r"[0-9]+\Z")


@dataclass(frozen=True)
class RowDecision:
    """한 줄의 판정 결과(값·주소·제목 같은 민감 자료는 담지 않는다)."""

    platform: str | None
    verdict: Verdict
    platforms: tuple[str, ...] = ()  # 섞임(mixed)일 때 정렬된 플랫폼 목록


@dataclass(frozen=True)
class TableSummary:
    """한 표의 판정 집계."""

    total: int = 0
    by_verdict: dict[str, int] = field(default_factory=dict)
    by_platform: dict[str, int] = field(default_factory=dict)
    mixed: int = 0


@dataclass(frozen=True)
class LogsSummary:
    """작업 로그 표 집계(주인 작업이 없는 로그는 옮기지 않고 수만 센다)."""

    total_rows: int = 0
    total_jobs: int = 0
    by_platform_rows: dict[str, int] = field(default_factory=dict)
    by_platform_jobs: dict[str, int] = field(default_factory=dict)
    orphan_rows: int = 0
    orphan_jobs: int = 0
    unknown_owner_rows: int = 0
    unknown_owner_jobs: int = 0


@dataclass(frozen=True)
class DownloadsClassification:
    """다운로드 DB 전체 판정 집계."""

    tables: dict[str, TableSummary]
    logs: LogsSummary
    downloads_merge_pairs: int
    downloads_merge_stop_pairs: int
    stop_count: int


def is_known_platform(value: object) -> bool:
    return isinstance(value, str) and value in _KNOWN_PLATFORM_SET


def platform_by_key(key: object) -> str | None:
    """받은 기록의 열쇠(`downloads.video`)로 주인 플랫폼을 가린다."""
    if not isinstance(key, str) or not key:
        return None
    if _DIGITS_RE.fullmatch(key):
        return "chzzk"
    for prefix, platform in KEY_PREFIXES:
        if key.startswith(prefix) and len(key) > len(prefix):
            return platform
    return None


def platform_by_kind(kind: object) -> str | None:
    """작업·분석 항목의 종류(`kind`)로 주인 플랫폼을 가린다."""
    if not isinstance(kind, str) or not kind:
        return None
    return JOB_KINDS.get(kind)


def platform_by_url(url: object) -> str | None:
    """http(s) 주소의 호스트로 주인 플랫폼을 가린다."""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return HOSTS.get(parts.hostname.lower())


def judge(strong: str | None, column: object = None, *weak: object) -> tuple[str | None, Verdict]:
    """센 근거(`strong`)와 대조 근거(`weak`), 플랫폼 칸(`column`)으로 판정한다.

    - `strong`이 없으면 서로 같은 알려진 `weak` 하나를 주인으로 삼는다(항목 없는 분석 등).
    - `weak`가 문자열이 아니거나 서로 다르거나 `strong`과 다르면 `conflict`.
    - `weak`에 모르는 플랫폼 이름만 있으면 `unknown`.
    - `column`이 None이거나 `strong`과 같으면 `ok`, 기본값(`chzzk`)이나 빈 값이면 `stale`, 다른 값이면 `conflict`.
    """
    seen: list[str] = []
    for item in weak:
        if item is None or item == "":
            continue
        if not isinstance(item, str):
            return (strong if strong in _KNOWN_PLATFORM_SET else None, "conflict")
        seen.append(item)

    resolved: str | None = strong
    if resolved is None:
        unique = set(seen)
        if not unique:
            return (None, "unknown")
        if len(unique) > 1:
            return (None, "conflict")
        only = next(iter(unique))
        if only not in _KNOWN_PLATFORM_SET:
            return (None, "unknown")
        resolved = only
    elif resolved not in _KNOWN_PLATFORM_SET:
        return (None, "unknown")

    if any(item != resolved for item in seen):
        return (resolved, "conflict")

    if column is None or column == resolved:
        return (resolved, "ok")
    if isinstance(column, str) and column in (DEFAULT_PLATFORM, ""):
        return (resolved, "stale")
    return (resolved, "conflict")


def _judge_with_kind(raw_kind: object, column: object, payload_platform: object, url: object) -> tuple[str | None, Verdict]:
    """종류 칸이 적혀 있는데 표에 없는 종류면 약한 근거로 덮어쓰지 않고 바로 `unknown`으로 돌려준다."""
    if raw_kind is not None and raw_kind != "":
        if not isinstance(raw_kind, str) or raw_kind not in JOB_KINDS:
            return (None, "unknown")
        strong: str | None = JOB_KINDS[raw_kind]
    else:
        strong = None
    return judge(strong, column, payload_platform, platform_by_url(url))


def classify_download_row(video: object, column_platform: object) -> RowDecision:
    """받은 기록(`downloads`) 한 줄의 주인을 판정한다."""
    platform, verdict = judge(platform_by_key(video), column_platform)
    return RowDecision(platform=platform, verdict=verdict)


def classify_job_payload(payload: object, column_platform: object) -> RowDecision:
    """작업(`records`의 `job`) 한 줄의 주인을 판정한다."""
    if not isinstance(payload, dict):
        return RowDecision(platform=None, verdict="unknown")
    platform, verdict = _judge_with_kind(payload.get("kind"), column_platform, payload.get("platform"), payload.get("url"))
    return RowDecision(platform=platform, verdict=verdict)


def classify_analysis_payload(payload: object, column_platform: object) -> RowDecision:
    """분석(`records`의 `analysis`) 한 줄의 주인을 판정한다.

    항목(`items`)이 있으면 항목마다 `kind`(대조: `platform`·주소 호스트)로 판정하고,
    `_urls`의 호스트도 항상 함께 본다(항목이 정상이더라도 `_urls`에만 남은 다른 플랫폼·모르는 주소를 놓치지 않는다).
    줄의 플랫폼 칸은 주인 판정에는 쓰지 않고 `ok`/`stale` 표시에만 쓴다.
    """
    if not isinstance(payload, dict):
        return RowDecision(platform=None, verdict="unknown")
    raw_items = payload.get("items")
    raw_urls = payload.get("_urls")
    items = raw_items if isinstance(raw_items, list) else []
    urls = raw_urls if isinstance(raw_urls, list) else []

    per: list[tuple[str | None, Verdict]] = []
    for item in items:
        if not isinstance(item, dict):
            per.append((None, "unknown"))
            continue
        if all(item.get(name) in (None, "") for name in ("kind", "platform", "url")):
            # 주소 해석에 실패한 항목(`downloads/manager.py`의 `_analysis_items`)은 세 칸이 모두 비어 근거가 없다.
            # 아래에서 함께 보는 처음 넣은 주소(`_urls`)의 호스트로 주인을 가린다
            continue
        per.append(_judge_with_kind(item.get("kind"), None, item.get("platform"), item.get("url")))
    for url in urls:
        per.append(judge(None, None, platform_by_url(url)))

    if not per:
        return RowDecision(platform=None, verdict="unknown")

    bad = [verdict for _, verdict in per if verdict in STOP_VERDICTS]
    plats = sorted({platform for platform, _ in per if platform is not None})
    if bad:
        verdict: Verdict = "conflict" if "conflict" in bad else "unknown"
        return RowDecision(platform=plats[0] if len(plats) == 1 else None, verdict=verdict, platforms=tuple(plats))
    if len(plats) > 1:
        return RowDecision(platform=None, verdict="mixed", platforms=tuple(plats))
    sole = plats[0]
    row_verdict: Verdict = "ok" if column_platform == sole else "stale"
    return RowDecision(platform=sole, verdict=row_verdict, platforms=(sole,))


def classify_request_row(ids: object, body: object, job_owners: Mapping[str, str | None]) -> tuple[RowDecision, int]:
    """요청 기록(`requests`) 한 줄의 주인을 판정하고 (판정, 사라진 작업 수)를 돌려준다.

    만료 정리(`_forget`)는 작업 번호만 `ids`에서 빼고 `body`는 그대로 두므로,
    `ids`가 한 플랫폼이어도 `body.items`의 주인을 항상 함께 본다.
    """
    if not isinstance(ids, list) or not isinstance(body, dict):
        return (RowDecision(platform=None, verdict="unknown"), 0)
    gone = 0
    known: set[str] = set()
    has_unknown_item = False
    for job_id in ids:
        if not isinstance(job_id, str) or job_id not in job_owners:
            gone += 1
            continue
        owner = job_owners[job_id]
        if owner is not None:
            known.add(owner)
    items = body.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                has_unknown_item = True
                continue
            guessed = platform_by_url(item.get("url"))
            if guessed is None:
                has_unknown_item = True
            else:
                known.add(guessed)
    elif items is not None:
        has_unknown_item = True
    ordered = tuple(sorted(known))
    if has_unknown_item or not ordered:
        return (RowDecision(platform=ordered[0] if len(ordered) == 1 else None, verdict="unknown", platforms=ordered), gone)
    if len(ordered) > 1:
        return (RowDecision(platform=None, verdict="mixed", platforms=ordered), gone)
    return (RowDecision(platform=ordered[0], verdict="ok", platforms=ordered), gone)


def classify_platform_column(column_platform: object) -> RowDecision:
    """수집 목록·채널 표처럼 넣을 때부터 실제 플랫폼 칸을 쓰는 줄의 판정."""
    if is_known_platform(column_platform):
        assert isinstance(column_platform, str)
        return RowDecision(platform=column_platform, verdict="ok")
    return RowDecision(platform=None, verdict="unknown")


def judge_download_duplicate_group(rows: Sequence[tuple[object, RowDecision]]) -> Literal["merge", "stop"]:
    """받은 기록에서 열쇠·화질이 같은 줄 묶음이 한 줄로 합칠 수 있는지 본다.

    실제 플랫폼이 찍힌 줄이 정확히 하나이고, 묶음 안의 모든 줄이 같은 주인 플랫폼이며
    멈춤 판정(`conflict`·`unknown`)이 없을 때만 `"merge"`, 아니면 `"stop"`이다.
    """
    if len(rows) <= 1:
        return "merge"
    if any(decision.verdict in STOP_VERDICTS or decision.platform is None for _, decision in rows):
        return "stop"
    owners = {decision.platform for _, decision in rows if decision.platform is not None}
    real = [column for column, decision in rows if column == decision.platform]
    if len(owners) == 1 and len(real) == 1:
        return "merge"
    return "stop"


class _TableAcc:
    def __init__(self) -> None:
        self.total = 0
        self.by_verdict: Counter[str] = Counter()
        self.by_platform: Counter[str] = Counter()
        self.mixed = 0

    def add(self, decision: RowDecision) -> None:
        self.total += 1
        self.by_verdict[decision.verdict] += 1
        if decision.verdict == "mixed":
            self.mixed += 1
        elif decision.platform is not None and decision.verdict not in STOP_VERDICTS:
            self.by_platform[decision.platform] += 1

    def freeze(self) -> TableSummary:
        return TableSummary(
            total=self.total,
            by_verdict=dict(sorted(self.by_verdict.items())),
            by_platform=dict(sorted(self.by_platform.items())),
            mixed=self.mixed,
        )


def _safe_json(text: object) -> Any:
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def classify_downloads_db(db: sqlite3.Connection) -> DownloadsClassification:
    """형식 2판 다운로드 DB 연결(읽기 전용)을 훑어 표별 판정 집계를 돌려준다."""
    downloads_acc = _TableAcc()
    groups: dict[tuple[str, str], list[tuple[object, RowDecision]]] = {}
    for video, quality, column_platform in db.execute("SELECT video, quality, platform FROM downloads"):
        decision = classify_download_row(video, column_platform)
        downloads_acc.add(decision)
        groups.setdefault((str(video), str(quality)), []).append((column_platform, decision))

    merge_pairs = 0
    merge_stop_pairs = 0
    for rows in groups.values():
        if len(rows) > 1:
            if judge_download_duplicate_group(rows) == "merge":
                merge_pairs += 1
            else:
                merge_stop_pairs += 1

    job_acc = _TableAcc()
    analysis_acc = _TableAcc()
    unknown_kind_acc = _TableAcc()
    job_owners: dict[str, str | None] = {}
    for rec_id, rec_kind, column_platform, raw_payload in db.execute("SELECT id, kind, platform, payload FROM records"):
        payload = _safe_json(raw_payload)
        if rec_kind == "job":
            decision = classify_job_payload(payload, column_platform)
            job_owners[str(rec_id)] = decision.platform if decision.verdict not in STOP_VERDICTS else None
            job_acc.add(decision)
        elif rec_kind == "analysis":
            decision = classify_analysis_payload(payload, column_platform)
            analysis_acc.add(decision)
        else:
            unknown_kind_acc.add(RowDecision(platform=None, verdict="unknown"))

    requests_acc = _TableAcc()
    for raw_body, raw_ids in db.execute("SELECT body, ids FROM requests"):
        decision, _gone = classify_request_row(_safe_json(raw_ids), _safe_json(raw_body), job_owners)
        requests_acc.add(decision)

    log_rows_by_platform: Counter[str] = Counter()
    log_jobs_by_platform: Counter[str] = Counter()
    total_log_rows = 0
    total_log_jobs = 0
    orphan_rows = 0
    orphan_jobs = 0
    unknown_owner_rows = 0
    unknown_owner_jobs = 0
    for job_id, count in db.execute("SELECT job, count(*) FROM logs GROUP BY job"):
        c = int(count)
        total_log_rows += c
        total_log_jobs += 1
        key = str(job_id)
        if key not in job_owners:
            orphan_rows += c
            orphan_jobs += 1
        elif job_owners[key] is None:
            unknown_owner_rows += c
            unknown_owner_jobs += 1
        else:
            owner = job_owners[key]
            assert owner is not None
            log_rows_by_platform[owner] += c
            log_jobs_by_platform[owner] += 1

    logs_summary = LogsSummary(
        total_rows=total_log_rows,
        total_jobs=total_log_jobs,
        by_platform_rows=dict(sorted(log_rows_by_platform.items())),
        by_platform_jobs=dict(sorted(log_jobs_by_platform.items())),
        orphan_rows=orphan_rows,
        orphan_jobs=orphan_jobs,
        unknown_owner_rows=unknown_owner_rows,
        unknown_owner_jobs=unknown_owner_jobs,
    )

    tables: dict[str, TableSummary] = {
        "downloads": downloads_acc.freeze(),
        "records_job": job_acc.freeze(),
        "records_analysis": analysis_acc.freeze(),
        "records_unknown_kind": unknown_kind_acc.freeze(),
        "requests": requests_acc.freeze(),
    }
    for table in PLATFORM_COLUMN_TABLES:
        acc = _TableAcc()
        for (column_platform,) in db.execute(f"SELECT platform FROM {table}"):
            acc.add(classify_platform_column(column_platform))
        tables[table] = acc.freeze()

    stop_count = merge_stop_pairs
    for summary in tables.values():
        stop_count += sum(count for verdict, count in summary.by_verdict.items() if verdict in STOP_VERDICTS)

    return DownloadsClassification(
        tables=tables,
        logs=logs_summary,
        downloads_merge_pairs=merge_pairs,
        downloads_merge_stop_pairs=merge_stop_pairs,
        stop_count=stop_count,
    )
