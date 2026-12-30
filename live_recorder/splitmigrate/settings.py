"""녹화 DB 설정 키의 소속 표 (DESIGN-modular 9.9·9.16).

`ext:downloads:replay_dir`(따로 처리)와 `ext:downloads:replay_paused`·`replay_pause_while_recording`(플랫폼마다 복제)의
소속은 아직 굳지 않은 제안을 따른 것이다. 바뀌면 이 표와 대조 시험을 함께 고친다.

표에 없는 키는 `"unknown"`(모름)으로 돌려주며 미리 보기에서 멈춤 사유가 된다.
코드에 설정 키가 늘거나 빠졌을 때 바로 알 수 있게 `tests/common/test_splitmigrate_settings.py`가
`core/config.py`의 `Settings` 필드 46개, `SettingSpec(` 선언 12개, 옛 이름 11개를 모두 대조한다.
이 모듈은 플랫폼 폴더를 import하지 않고 자료만 둔다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

SettingCategory = Literal[
    "hub",  # 허브 DB로 옮김
    "replicate",  # 플랫폼마다 초깃값으로 복제
    "split",  # 플랫폼별로 나눔(`platform:gate`, `ext:downloads:replay_window_rules`)
    "extension_owner",  # 확장의 주인 플랫폼(`ext:enabled`의 항목, `ext:youtube_video:*`)
    "special",  # 따로 처리(`ext:downloads:replay_dir`, `check_interval`, `platform:enabled`·`platform:disabled`)
    "legacy",  # 옛 판에서만 읽는 이름 11개(`replay_*`)
    "unknown",  # 표에 없는 키(미리 보기에서 멈춤 사유)
]

CATEGORIES: tuple[SettingCategory, ...] = (
    "hub",
    "replicate",
    "split",
    "extension_owner",
    "special",
    "legacy",
    "unknown",
)


@dataclass(frozen=True)
class SettingRule:
    """설정 키 하나의 소속과 이전 방식 설명."""

    category: SettingCategory
    owner: str | None = None  # extension_owner일 때 주인 플랫폼(또는 확장 표 참조)
    target: str | None = None  # legacy일 때 현재 접두 키 이름
    hub_copy: bool = False  # 플랫폼마다 복제하고 허브 화면에도 같은 값을 하나 둘 때(날짜·시각 형식)
    note: str = ""


# 확장 이름 → 주인 범위("hub" | "downloads" | 플랫폼 ID).
# `downloads`는 여러 플랫폼이 함께 쓰는 공용 대기열 확장이다(그 플랫폼의 다운로드 기능에 필요하면 유지).
EXTENSION_OWNERS: dict[str, str] = {
    "downloads": "downloads",
    "reencode": "hub",
    "replay": "chzzk",
    "clips": "chzzk",
    "youtube_video": "youtube",
    "cime_media": "cime",
    "chzzk_chat": "chzzk",
    "chzzk_log_ssalmuk": "chzzk",
}

_HUB_KEYS: tuple[str, ...] = (
    # 알림 (15)
    "notify_enabled",
    "notify_dedupe_seconds",
    "notify_start_failed",
    "notify_abnormal_end",
    "notify_timemachine_fallback",
    "notify_codec_changed",
    "notify_finalize_failed",
    "notify_disk_low",
    "notify_cookie_expired",
    "notify_record_start",
    "notify_record_end",
    "notify_user_stop",
    "notify_finalize_done",
    "notify_merge_done",
    "notify_merge_failed",
    # 로그인·접근 보호 (3)
    "session_minutes",
    "login_limit_enabled",
    "trusted_proxies",
    # 파일 관리자 (6)
    "fm_enabled",
    "fm_roots",
    "fm_readonly",
    "fm_trash",
    "fm_show_hidden",
    "fm_zip_max_gib",
    # 공용 점 폴더 격리 (1)
    "dotdir_quarantine_enabled",
)

_REPLICATE_KEYS: tuple[str, ...] = (
    # 녹화 파일 이름 규칙 (3)
    "filename_pattern",
    "filename_date_format",
    "filename_time_format",
    # 녹화·마무리·합치기 (16)
    "timemachine_enabled",
    "rewind_seconds",
    "past_fill_seconds",
    "past_start_hours",
    "remux_enabled",
    "delete_original",
    "merge_auto",
    "merge_pause_mode",
    "merge_fragment_auto_delete",
    "merge_fragment_delete_days",
    "min_free_bytes",
    "stall_seconds",
    "finalize_concurrency",
    "finalize_low_priority",
    "url_refresh_seconds",
    "endlist_wait_seconds",
    # 다운로드 공통 설정 (8)
    "ext:downloads:replay_min_free_bytes",
    "ext:downloads:replay_connections",
    "ext:downloads:replay_segment_connections",
    "ext:downloads:replay_paused",
    "ext:downloads:replay_window_enabled",
    "ext:downloads:replay_window_end_action",
    "ext:downloads:replay_pause_while_recording",
    "ext:downloads:replay_preallocate",
)

# 플랫폼마다 복제하고 허브 화면에도 같은 값을 하나 두는 키
_REPLICATE_WITH_HUB_COPY_KEYS: tuple[str, ...] = (
    "display_date_format",
    "display_time_format",
)

# 옛 판에서만 읽는 이름 11개 → 현재 접두 키
LEGACY_KEY_TARGETS: dict[str, str] = {
    "replay_enabled": "ext:enabled",
    "replay_dir": "ext:downloads:replay_dir",
    "replay_min_free_bytes": "ext:downloads:replay_min_free_bytes",
    "replay_connections": "ext:downloads:replay_connections",
    "replay_segment_connections": "ext:downloads:replay_segment_connections",
    "replay_paused": "ext:downloads:replay_paused",
    "replay_window_enabled": "ext:downloads:replay_window_enabled",
    "replay_window_rules": "ext:downloads:replay_window_rules",
    "replay_window_end_action": "ext:downloads:replay_window_end_action",
    "replay_pause_while_recording": "ext:downloads:replay_pause_while_recording",
    "replay_preallocate": "ext:downloads:replay_preallocate",
}

# 옛 켜고 끄기 키가 참일 때 함께 켜는 확장 목록(앱의 upgrade_legacy_settings 순서와 같다)
LEGACY_ENABLED_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "replay_enabled": ("downloads", "replay", "clips"),
}


def _build_rules() -> dict[str, SettingRule]:
    rules: dict[str, SettingRule] = {}
    for key in _HUB_KEYS:
        rules[key] = SettingRule("hub")
    for key in _REPLICATE_KEYS:
        rules[key] = SettingRule("replicate")
    for key in _REPLICATE_WITH_HUB_COPY_KEYS:
        rules[key] = SettingRule("replicate", hub_copy=True, note="플랫폼마다 복제하고 허브 화면용으로 하나 둡니다")

    # 플랫폼별로 나눔
    rules["platform:gate"] = SettingRule("split", note="플랫폼별 맵 항목으로 나눕니다")
    rules["ext:downloads:replay_window_rules"] = SettingRule(
        "split",
        note="대상 없는 규칙은 복제하고 플랫폼:채널 대상 규칙은 해당 플랫폼으로 순서를 지켜 나눕니다",
    )

    # 확장의 주인 플랫폼
    rules["ext:enabled"] = SettingRule("extension_owner", note="확장 목록의 항목마다 주인 플랫폼으로 나눕니다")
    rules["ext:youtube_video:youtube_video_codec"] = SettingRule("extension_owner", owner="youtube")

    # 따로 처리
    rules["check_interval"] = SettingRule("special", note="platform:gate에 scan이 없는 플랫폼만 채우고 복제합니다")
    rules["ext:downloads:replay_dir"] = SettingRule(
        "special",
        note="복제하지 않습니다. 새 값은 플랫폼 기본 폴더이고 옛 값은 옛 다운로드 폴더로 적습니다",
    )
    rules["ext:downloads:replay_legacy_dir"] = SettingRule(
        "special",
        note="옛 다운로드 폴더 경로를 적는 키입니다(이전 도구가 옛 값 또는 기본값으로 채웁니다)",
    )
    rules["platform:enabled"] = SettingRule("special", note="옛 선택 규칙으로 허브의 고른 플랫폼을 계산합니다")
    rules["platform:disabled"] = SettingRule("special", note="옛 선택 규칙으로 허브의 고른 플랫폼을 계산합니다")

    # 옛 이름 11개
    for old, target in LEGACY_KEY_TARGETS.items():
        rules[old] = SettingRule("legacy", target=target, note="현재 접두 키로 먼저 옮긴 뒤 소속 규칙을 따릅니다")

    return rules


SETTING_RULES: dict[str, SettingRule] = _build_rules()
_UNKNOWN_RULE = SettingRule("unknown", note="표에 없는 키")


def setting_rule(key: str) -> SettingRule:
    """설정 키 하나의 규칙을 돌려준다. 표에 없으면 `unknown` 규칙이다."""
    return SETTING_RULES.get(key, _UNKNOWN_RULE)


def classify_setting(key: str) -> SettingCategory:
    """설정 키 하나의 분류를 돌려준다. 표에 없으면 `"unknown"`이다."""
    return setting_rule(key).category
