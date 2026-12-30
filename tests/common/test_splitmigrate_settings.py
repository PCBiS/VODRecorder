"""splitmigrate.settings 단위 시험 및 실제 코드 설정 키 대조 시험."""

from __future__ import annotations

import ast
from pathlib import Path

from live_recorder.core import config, extensions, store
from live_recorder.platforms import registry
from live_recorder.splitmigrate import settings

PKG = Path(settings.__file__).resolve().parents[1]


def test_settings_module_does_not_import_platform_packages():
    src = Path(settings.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=settings.__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("live_recorder.platforms"), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("live_recorder.platforms"), mod
            if node.level > 0:
                assert "platforms" not in mod.split("."), mod


def _scan_setting_specs() -> dict[str, tuple[str, list[str]]]:
    """코드 전체에서 `SettingSpec(` 선언이 들어 있는 dict 키를 찾는다(파일 경로 → 선언 키 목록)."""
    found: dict[str, list[str]] = {}
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key_node, val_node in zip(node.keys, node.values):
                    if (
                        isinstance(val_node, ast.Call)
                        and isinstance(val_node.func, ast.Name)
                        and val_node.func.id == "SettingSpec"
                    ):
                        assert isinstance(key_node, ast.Constant) and isinstance(key_node.value, str)
                        rel = path.relative_to(PKG.parent).as_posix()
                        found.setdefault(rel, []).append(key_node.value)
    # 확장 이름도 함께 반환
    ext_names: dict[str, str] = {}
    for ext in extensions.known():
        mod_path = Path(extensions.BUILTIN[ext.name].replace(".", "/") + ".py").as_posix()
        ext_names[mod_path] = ext.name
    return {rel: (ext_names[rel], keys) for rel, keys in found.items()}


def test_all_core_settings_fields_are_mapped():
    core_keys = config.Settings.keys()
    assert len(core_keys) == 47
    missing = [key for key in core_keys if settings.classify_setting(key) == "unknown"]
    assert not missing, f"표에 없는 core Settings 필드: {missing}"


def test_all_setting_spec_declarations_are_mapped():
    specs = _scan_setting_specs()
    assert sum(len(keys) for _, keys in specs.values()) == 12
    assert len(specs["live_recorder/downloads/extension.py"][1]) == 11
    assert len(specs["live_recorder/platforms/youtube/video/extension.py"][1]) == 1

    missing: list[str] = []
    for _rel, (ext_name, keys) in specs.items():
        for key in keys:
            full = extensions.setting_key(ext_name, key)
            if settings.classify_setting(full) == "unknown":
                missing.append(full)
    assert not missing, f"표에 없는 확장 SettingSpec 키: {missing}"


def test_all_selection_gate_and_legacy_keys_are_mapped():
    # 선택·창구·확장 목록 4개
    assert settings.classify_setting(store.PLATFORMS_ENABLED_KEY) == "special"
    assert settings.classify_setting(store.PLATFORMS_DISABLED_KEY) == "special"
    assert settings.classify_setting(store.GATE_KEY) == "split"
    assert settings.classify_setting(extensions.ENABLED_KEY) == "extension_owner"

    # 옛 이름 11개
    legacy_keys: set[str] = set()
    for ext in extensions.known():
        if ext.legacy_enabled_key:
            legacy_keys.add(ext.legacy_enabled_key)
        legacy_keys.update(ext.legacy_settings)
    assert len(legacy_keys) == 11
    for key in sorted(legacy_keys):
        rule = settings.setting_rule(key)
        assert rule.category == "legacy", key
        assert rule.target is not None and rule.target in settings.SETTING_RULES, (key, rule.target)
        assert settings.classify_setting(rule.target) != "legacy", (key, rule.target)


def test_extension_owners_match_registered_extensions():
    all_ext_names = set(extensions.COMMON) | set(registry.EXTENSIONS)
    assert set(settings.EXTENSION_OWNERS) == all_ext_names
    for name, (_, _, owner) in registry.EXTENSIONS.items():  # 등록부의 주인 칸과 같다
        assert settings.EXTENSION_OWNERS[name] == owner, name
    for ext in extensions.known():
        owner = settings.EXTENSION_OWNERS[ext.name]
        if ext.requires_platforms:
            assert owner == ext.requires_platforms[0], (ext.name, owner, ext.requires_platforms)
        elif ext.name == "downloads":
            assert owner == "downloads"
        else:
            assert owner == "hub", (ext.name, owner)
    hub_owned = {name for name, owner in settings.EXTENSION_OWNERS.items() if owner == "hub"}
    assert extensions.HUB_EXTENSIONS == hub_owned
    assert extensions.HUB_EXTENSIONS <= set(extensions.COMMON)


def test_categories_and_total_count():
    # 47 core + 12 ext + 4 control/meta + 11 legacy = 74
    assert len(settings.SETTING_RULES) == 74
    assert settings.classify_setting("past_fill_seconds") == settings.classify_setting("past_start_hours") == "replicate"

    assert settings.classify_setting("ext:downloads:replay_window_rules") == "split"
    assert settings.classify_setting("ext:downloads:replay_dir") == "special"
    assert settings.classify_setting("ext:downloads:replay_legacy_dir") == "special"
    assert settings.classify_setting("ext:downloads:replay_paused") == "replicate"
    assert settings.classify_setting("ext:downloads:replay_pause_while_recording") == "replicate"
    assert settings.classify_setting("ext:youtube_video:youtube_video_codec") == "extension_owner"
    assert settings.setting_rule("ext:youtube_video:youtube_video_codec").owner == "youtube"
    assert settings.classify_setting("check_interval") == "special"
    assert settings.classify_setting("notify_enabled") == "hub"
    assert settings.classify_setting("dotdir_quarantine_enabled") == "hub"
    assert settings.classify_setting("filename_pattern") == "replicate"
    assert settings.setting_rule("display_date_format").hub_copy is True
    assert settings.setting_rule("display_time_format").hub_copy is True
    assert settings.classify_setting("does_not_exist_key") == "unknown"
    assert settings.setting_rule("does_not_exist_key").category == "unknown"
