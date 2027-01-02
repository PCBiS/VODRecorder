"""P3-1 묶음 2: 허브의 플랫폼 목록·비밀 읽기와 허브 DB의 선택 규칙."""

import json
import sqlite3

import pytest

from live_recorder.core import childenv, link
from live_recorder.core.config import ConfigError
from live_recorder.hub import peers
from live_recorder.hub.store import (CONSENT_AGREED, CONSENT_INHERITED, MAX_NUMBER, MAX_SEED_BYTES, SEED_IMPORTED,
                                     SEED_NAME, SEED_NONE, ConsentRequired, HubStore, HubStoreError, UnknownPlatform)

A, B = "a" * 40, "b" * 40


def env(**over):
    base = {peers.ENV_PLATFORMS: "chzzk=http://chzzk:8080, youtube=https://yt.internal",
            "LIVE_RECORDER_LINK_SECRET_CHZZK": A, "LIVE_RECORDER_LINK_SECRET_YOUTUBE": B, "PATH": "/bin"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


@pytest.fixture
def store(tmp_path):
    s = HubStore(tmp_path / "hub" / "hub.sqlite3")
    yield s
    s.close()


# ---- 플랫폼 목록과 비밀 ----

def test_peers_are_read_and_their_secrets_leave_the_environment(tmp_path):
    file = tmp_path / "yt-secret"
    file.write_text(B + "\n")
    e = env(LIVE_RECORDER_LINK_SECRET_YOUTUBE=None, LIVE_RECORDER_LINK_SECRET_FILE_YOUTUBE=str(file))
    found = peers.read_peers(e)
    assert list(found) == ["chzzk", "youtube"]
    assert (found["chzzk"].origin, found["youtube"].origin) == ("http://chzzk:8080", "https://yt.internal")
    assert found["chzzk"].secret.same_as(link.Secret.from_text(A)) and found["youtube"].secret.same_as(link.Secret.from_text(B))
    assert not [name for name in e if "SECRET" in name] and e["PATH"] == "/bin"
    assert A not in repr(found) and B not in repr(found)


@pytest.mark.parametrize("change, why", [
    ({peers.ENV_PLATFORMS: ""}, "목록 없음"),
    ({peers.ENV_PLATFORMS: None}, "목록 없음"),
    ({peers.ENV_PLATFORMS: "chzzk"}, "주소 없음"),
    ({peers.ENV_PLATFORMS: "Chzzk=http://chzzk:8080"}, "이름 꼴"),
    ({peers.ENV_PLATFORMS: "file_x=http://x:1", "LIVE_RECORDER_LINK_SECRET_FILE_X": A}, "비밀 변수 이름이 겹치는 플랫폼 이름"),
    ({peers.ENV_PLATFORMS: "chzzk=http://chzzk:8080,chzzk=http://other:1"}, "같은 플랫폼 둘"),
    ({peers.ENV_PLATFORMS: "chzzk=ftp://chzzk"}, "주소 방식"),
    ({peers.ENV_PLATFORMS: "chzzk=http://chzzk:8080/p"}, "주소에 경로"),
    ({peers.ENV_PLATFORMS: "chzzk=http://user@chzzk:8080"}, "주소에 사용자"),
    ({peers.ENV_PLATFORMS: "chzzk=http://chzzk:0"}, "포트 0"),
    ({"LIVE_RECORDER_LINK_SECRET_CHZZK": None}, "비밀 없음"),
    ({"LIVE_RECORDER_LINK_SECRET_CHZZK": "  "}, "빈 비밀"),
    ({"LIVE_RECORDER_LINK_SECRET_CHZZK": "k" * 31}, "짧은 비밀"),
    ({"LIVE_RECORDER_LINK_SECRET_FILE_CHZZK": "/nonexistent/secret"}, "값과 파일 둘 다"),
    ({"LIVE_RECORDER_LINK_SECRET_CHZZK": None, "LIVE_RECORDER_LINK_SECRET_FILE_CHZZK": "/nonexistent/secret"}, "파일 없음"),
    ({"LIVE_RECORDER_LINK_SECRET_YOUTUBE": A}, "두 플랫폼이 같은 비밀"),
    ({"LIVE_RECORDER_LINK_SECRET_CIME": "c" * 40}, "목록에 없는 플랫폼의 비밀"),
])
def test_bad_peer_settings_stop_the_hub_without_showing_values(change, why):
    e = env(**change)
    with pytest.raises(ConfigError) as err:
        peers.read_peers(e)
    text = str(err.value)
    assert peers.ENV_PLATFORMS in text, why
    assert A not in text and B not in text and "user@" not in text and "/nonexistent" not in text
    assert not [name for name in e if name.startswith("LIVE_RECORDER_LINK_SECRET")], why   # 실패해도 지운다


def test_a_secret_given_both_ways_or_a_name_that_collides_is_refused_even_when_readable(tmp_path):
    """다른 검사에 기대지 않고 그 까닭만으로 거부되는지 본다: 읽을 수 있는 파일과 값을 함께 준 경우, `file_`로 시작하는 이름."""
    file = tmp_path / "secret"
    file.write_text(A)
    one = {peers.ENV_PLATFORMS: "chzzk=http://chzzk:8080"}
    assert list(peers.read_peers({**one, "LIVE_RECORDER_LINK_SECRET_FILE_CHZZK": str(file)})) == ["chzzk"]
    with pytest.raises(ConfigError):
        peers.read_peers({**one, "LIVE_RECORDER_LINK_SECRET_CHZZK": A, "LIVE_RECORDER_LINK_SECRET_FILE_CHZZK": str(file)})
    with pytest.raises(ConfigError):   # 이 이름을 받으면 `…_SECRET_FILE_X`가 x 플랫폼의 파일 경로인지 file_x의 비밀 값인지 가릴 수 없다
        peers.read_peers({peers.ENV_PLATFORMS: "file_x=http://x:1", "LIVE_RECORDER_LINK_SECRET_FILE_X": A})


def test_hub_link_secrets_never_reach_child_processes():
    source = env(LIVE_RECORDER_LINK_SECRET_FILE_CIME="/run/secrets/cime", LIVE_RECORDER_HUB_PLATFORMS="x=http://x:1")
    out = childenv.child_env(source=source)
    assert not [name for name in out if "LINK_SECRET" in name]
    assert out["LIVE_RECORDER_HUB_PLATFORMS"] == "x=http://x:1"


def test_loose_link_secret_file_mode_warns_without_path_or_value(tmp_path, caplog):
    """INFO-06. 연결 비밀 파일 권한이 넓으면(group/other 비트) 값·경로 없이 플랫폼 이름만 1회 경고하고 기동은 막지 않는다."""
    import logging
    import os

    secret_file = tmp_path / "sensitive-dir" / "chzzk.secret"
    secret_file.parent.mkdir()
    secret_file.write_text(A)
    os.chmod(secret_file, 0o644)
    peers._warned_secret_platforms.clear()
    one = {peers.ENV_PLATFORMS: "chzzk=http://chzzk:8080", "LIVE_RECORDER_LINK_SECRET_FILE_CHZZK": str(secret_file)}
    with caplog.at_level(logging.WARNING, logger="live_recorder.hub.peers"):
        assert list(peers.read_peers(dict(one))) == ["chzzk"]
        assert list(peers.read_peers(dict(one))) == ["chzzk"]
    warns = [r for r in caplog.records if getattr(r, "event", None) == "link_secret_file_mode"]
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "chzzk" in msg and A not in msg and str(secret_file) not in msg and "sensitive-dir" not in msg

    os.chmod(secret_file, 0o600)
    peers._warned_secret_platforms.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="live_recorder.hub.peers"):
        assert list(peers.read_peers(dict(one))) == ["chzzk"]
    assert [r for r in caplog.records if getattr(r, "event", None) == "link_secret_file_mode"] == []



# ---- 허브 DB: 선택과 변경 번호 ----

def report(store, platform="chzzk", number=0, selected=False, opt_in=False):
    return store.observe(platform, applied_number=number, applied_selected=selected, opt_in=opt_in)


def test_a_new_install_starts_with_nothing_selected(store):
    """새 설치: 플랫폼이 적용한 것이 없으면(번호 0) 허브는 아무것도 고르지 않은 채로 둔다. 기본 켜짐은 없다."""
    for platform, opt_in in (("chzzk", False), ("youtube", True)):
        got = report(store, platform, opt_in=opt_in)
        assert (got.number, got.selected, got.consent) == (0, False, "")
        assert store.selection(platform).number == 0
    assert report(store, "chzzk").number == 0          # 몇 번을 보고해도 그대로다


def test_choosing_raises_the_number_and_survives_a_restart(store, tmp_path):
    report(store)
    first = store.choose("chzzk", True)
    assert (first.number, first.selected, first.origin) == (1, True, "user")
    assert store.choose("chzzk", False).number == 2
    assert store.choose("chzzk", False).number == 3    # 같은 상태를 다시 골라도 올린다
    assert report(store, number=1, selected=True) == store.selection("chzzk")   # 플랫폼이 뒤져 있으면 허브 값 그대로
    store.close()
    again = HubStore(tmp_path / "hub" / "hub.sqlite3")
    assert (again.selection("chzzk").number, again.selection("chzzk").selected) == (3, False)
    assert again.opt_in("chzzk") is False
    again.close()


def test_a_platform_that_already_applied_a_selection_is_continued(store):
    """이전한 자료(변환 도구가 번호 1로 표시)와 허브 DB를 잃은 경우: 플랫폼이 적용해 둔 선택을 그대로 잇는다."""
    got = report(store, "chzzk", number=1, selected=True)
    assert (got.number, got.selected, got.origin, got.consent) == (1, True, "inherited", "")
    off = report(store, "cime", number=7, selected=False, opt_in=True)
    assert (off.number, off.selected, off.consent) == (7, False, "")
    assert store.choose("chzzk", False).number == 2     # 그 뒤로는 사람이 바꾼다
    assert report(store, "chzzk", number=1, selected=True).selected is False    # 이어받기는 한 번뿐이다


def test_inherited_on_for_an_opt_in_platform_counts_as_consent(store):
    """옮겨 온 "켜야 쓰는 플랫폼"은 옛 체계에서 동의하고 켠 것이다. 다시 동의를 받지 않고 이어 간다."""
    got = report(store, "youtube", number=1, selected=True, opt_in=True)
    assert (got.selected, got.consent) == (True, CONSENT_INHERITED)
    assert store.choose("youtube", False).consent == CONSENT_INHERITED     # 꺼도 동의는 남는다
    assert store.choose("youtube", True).selected is True                  # 다시 켤 때 묻지 않는다


def test_an_opt_in_platform_is_never_on_without_a_consent_record(store):
    """동의는 허브가 지킨다(플랫폼은 묻지 않는다): 동의 기록 없이는 어떤 길로도 "켜짐"을 내보내지 않는다."""
    report(store, "youtube", opt_in=True)
    with pytest.raises(ConsentRequired):
        store.choose("youtube", True)
    assert store.selection("youtube").number == 0 and report(store, "youtube", opt_in=True).selected is False
    agreed = store.choose("youtube", True, agree=True)
    assert (agreed.selected, agreed.consent, agreed.number) == (True, CONSENT_AGREED, 1)
    assert report(store, "chzzk").number == 0
    assert store.choose("chzzk", True, agree=False).selected is True       # 동의가 필요 없는 플랫폼은 그냥 켠다
    assert store.selection("chzzk").consent == ""


def test_turning_on_a_platform_the_hub_has_never_heard_from_is_refused(store):
    """동의가 필요한 플랫폼인지 모르는 채로는 켜지 않는다. 끄기는 된다."""
    with pytest.raises(UnknownPlatform):
        store.choose("cime", True, agree=True)
    assert store.selection("cime").number == 0
    assert store.choose("cime", False).number == 1


def test_a_hub_number_behind_the_platform_is_raised_past_it(store):
    """허브 DB를 옛 사본으로 되돌린 경우. 플랫폼은 더 큰 번호만 적용하므로 허브가 번호를 올려 희망 상태를 다시 보낸다."""
    report(store)
    store.choose("chzzk", True)                                            # 허브: 1번, 켜짐
    got = report(store, number=5, selected=False)                          # 플랫폼: 5번까지 적용했고 꺼져 있다
    assert (got.number, got.selected, got.origin) == (6, True, "user")
    assert report(store, number=6, selected=True).number == 6              # 따라오면 더 올리지 않는다
    with pytest.raises(HubStoreError):
        report(store, number=MAX_NUMBER)                                   # 더 올릴 수 없는 번호
    for bad in (-1, MAX_NUMBER + 1, True, "1"):
        with pytest.raises(HubStoreError):
            report(store, "cime", number=bad)


def test_the_same_number_with_another_value_is_raised_so_the_hub_wins(store):
    """번호가 같고 값이 다르면 플랫폼은 무시한다(더 큰 번호만 적용): 허브가 희망 상태를 그대로 두고 번호를 올린다."""
    assert store.choose("chzzk", False).number == 1                        # 보고한 적 없는 플랫폼을 끈다
    got = report(store, number=1, selected=True)                           # 1번·켜짐을 적용해 둔 플랫폼
    assert (got.number, got.selected, got.consent, got.origin) == (2, False, "", "user")
    assert store.selection("chzzk") == got
    # 플랫폼이 거부하면 옛 번호의 보고가 계속 온다: 번호는 더 오르지 않는다
    for _ in range(3):
        assert report(store, number=1, selected=True).number == 2
    assert report(store, number=2, selected=False).number == 2             # 따라오면 그대로
    # 플랫폼이 둘 넘게 뒤져 있으면 값이 달라도 허브 번호를 그대로 둔다(번호는 내려가지 않는다)
    for _ in range(3):
        last = store.choose("chzzk", False).number
    assert report(store, number=2, selected=True).number == last == 5


def test_the_same_number_keeps_consent_and_origin_and_needs_a_stated_value(store):
    report(store, "youtube", opt_in=True)
    store.choose("youtube", True, agree=True)                              # 1번, 켜짐, 동의
    same = store.selection("youtube")
    assert report(store, "youtube", number=1, selected=True, opt_in=True) == same          # 값이 같으면 올리지 않는다
    assert store.observe("youtube", applied_number=1, applied_selected=None, opt_in=True) == same   # 알리지 않으면 올리지 않는다
    got = report(store, "youtube", number=1, selected=False, opt_in=True)
    assert (got.number, got.selected, got.consent, got.origin) == (2, True, CONSENT_AGREED, "user")


def test_the_same_number_at_the_limit_is_refused(store):
    report(store)
    assert report(store, number=MAX_NUMBER, selected=True).number == MAX_NUMBER            # 이어받기
    assert report(store, number=MAX_NUMBER, selected=True).number == MAX_NUMBER            # 같은 값은 그대로
    with pytest.raises(HubStoreError):
        report(store, number=MAX_NUMBER, selected=False)


def test_the_first_report_does_not_overwrite_a_choice_made_at_the_same_moment(store):
    """사람의 고르기가 먼저 들어간 뒤에 온 첫 보고는 이어받기를 하지 않는다."""
    store.choose("chzzk", False)
    got = report(store, number=1, selected=True)
    assert (got.selected, got.origin) == (False, "user")


def test_opt_in_is_remembered_and_updated_only_when_reported(store):
    assert store.opt_in("cime") is None
    report(store, "cime", opt_in=True)
    assert store.opt_in("cime") is True
    store.observe("cime", applied_number=0, applied_selected=False, opt_in=None)   # 옛 판 플랫폼은 싣지 않는다
    assert store.opt_in("cime") is True
    with pytest.raises(ConsentRequired):
        store.choose("cime", True)


# ---- 허브의 설정과 파일 ----

def test_settings_have_defaults_and_refuse_unknown_keys(store):
    from live_recorder.hub.store import SETTING_DEFAULTS

    assert store.settings() == SETTING_DEFAULTS
    assert store.settings()["trusted_proxies"] == [] and store.settings()["session_minutes"] == 60
    assert store.settings()["login_limit_enabled"] is True and store.settings()["notify_enabled"] is False
    assert store.settings()["fm_enabled"] is False and store.settings()["dotdir_quarantine_enabled"] is True
    store.set_settings({"trusted_proxies": ["10.0.0.0/8"], "session_minutes": 0, "fm_enabled": True})
    assert store.settings() == {**SETTING_DEFAULTS, "trusted_proxies": ["10.0.0.0/8"], "session_minutes": 0, "fm_enabled": True}
    with pytest.raises(HubStoreError):
        store.set_settings({"check_interval": 30})


def test_settings_are_checked_like_the_recorders_and_a_bad_value_changes_nothing(store):
    from live_recorder.hub.store import SETTING_DEFAULTS

    for bad in ({"trusted_proxies": ["not-a-network"]}, {"session_minutes": -1}, {"session_minutes": 525601},
                {"fm_zip_max_gib": 0}, {"notify_dedupe_seconds": -1}):
        with pytest.raises(ConfigError):
            store.set_settings({"login_limit_enabled": False, **bad})
        assert store.settings() == SETTING_DEFAULTS
    store.set_settings({"trusted_proxies": "10.1.2.3/8, 192.0.2.7"})      # 환경변수 꼴(쉼표)도 받고 망 주소로 고쳐 적는다
    assert store.settings()["trusted_proxies"] == ["10.0.0.0/8", "192.0.2.7/32"]


# ---- 설정 씨앗 ----

SEED = {"trusted_proxies": ["192.0.2.0/24"], "session_minutes": 180, "login_limit_enabled": False}


def write_seed(tmp_path, settings=SEED, raw=None):
    path = tmp_path / "hub" / SEED_NAME
    path.parent.mkdir(exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps({"settings": settings}), encoding="utf-8")
    return path


def test_the_seed_is_imported_once_and_later_changes_are_kept(store, tmp_path):
    from live_recorder.hub.store import SETTING_DEFAULTS

    path = write_seed(tmp_path)
    before = path.read_bytes()
    assert store.import_seed(path) == SEED_IMPORTED and store.settings() == {**SETTING_DEFAULTS, **SEED}
    store.set_settings({"session_minutes": 30})
    store.close()
    again = HubStore(tmp_path / "hub" / "hub.sqlite3")                    # 다시 떠도 씨앗을 또 읽지 않는다
    try:
        assert again.import_seed(path) == "" and again.settings() == {**SETTING_DEFAULTS, **SEED, "session_minutes": 30}
    finally:
        again.close()
    assert path.read_bytes() == before                                     # 파일은 그대로 둔다


def test_only_stored_seed_keys_are_applied_and_an_empty_seed_keeps_defaults(store, tmp_path):
    from live_recorder.hub.store import SETTING_DEFAULTS

    assert store.import_seed(write_seed(tmp_path, {"session_minutes": 0})) == SEED_IMPORTED
    assert store.settings() == {**SETTING_DEFAULTS, "session_minutes": 0}
    other = HubStore(tmp_path / "other" / "hub.sqlite3")
    try:
        assert other.import_seed(write_seed(tmp_path, {})) == SEED_IMPORTED
        assert other.settings() == SETTING_DEFAULTS
    finally:
        other.close()


def test_a_seed_that_appears_after_the_first_start_is_not_read(store, tmp_path):
    path = tmp_path / "hub" / SEED_NAME
    assert store.import_seed(path) == SEED_NONE                            # 새 설치: 씨앗이 없다
    store.set_settings({"session_minutes": 15})
    write_seed(tmp_path)
    assert store.import_seed(path) == "" and store.settings()["session_minutes"] == 15


@pytest.mark.parametrize("raw", [
    "{", "[]", '{"settings": []}', '{"settings": {}, "more": 1}', '{}',
    '{"settings": {"check_interval": 30}}',                                # 허브의 설정이 아닌 키
    '{"settings": {"session_minutes": "60"}}', '{"settings": {"session_minutes": true}}',
    '{"settings": {"session_minutes": 99999999}}', '{"settings": {"login_limit_enabled": 1}}',
    '{"settings": {"trusted_proxies": "192.0.2.0/24"}}', '{"settings": {"trusted_proxies": ["leak-me.example"]}}',
    '{"settings": {"session_minutes": 5, "login_limit_enabled": "leak-me"}}',
])
def test_a_bad_seed_stops_the_hub_without_values_and_is_read_again_once_fixed(store, tmp_path, raw):
    from live_recorder.hub.store import SETTING_DEFAULTS

    path = write_seed(tmp_path, raw=raw)
    with pytest.raises(HubStoreError) as caught:
        store.import_seed(path)
    assert SEED_NAME in str(caught.value) and "leak-me" not in str(caught.value) and "192.0.2" not in str(caught.value)
    assert store.settings() == SETTING_DEFAULTS
    write_seed(tmp_path)                                                   # 고친 뒤에는 처음처럼 읽는다
    assert store.import_seed(path) == SEED_IMPORTED and store.settings() == {**SETTING_DEFAULTS, **SEED}


def test_a_seed_that_is_a_link_a_folder_or_too_large_is_refused(store, tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps({"settings": SEED}), encoding="utf-8")
    path = tmp_path / "hub" / SEED_NAME
    path.symlink_to(real)
    with pytest.raises(HubStoreError):
        store.import_seed(path)
    path.unlink()
    path.mkdir()
    with pytest.raises(HubStoreError):
        store.import_seed(path)
    path.rmdir()
    write_seed(tmp_path, raw=json.dumps({"settings": {}}) + " " * MAX_SEED_BYTES)
    with pytest.raises(HubStoreError):
        store.import_seed(path)
    assert store.settings()["session_minutes"] == 60


def test_opening_the_hub_store_imports_the_seed_and_the_proxy_variable_wins_on_every_start(tmp_path, monkeypatch):
    from live_recorder.core.config import AppConfig
    from live_recorder.hub import app as hub_app

    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False)
    cfg.instance_dir.mkdir(parents=True)
    (cfg.instance_dir / SEED_NAME).write_text(json.dumps({"settings": SEED}), encoding="utf-8")
    monkeypatch.delenv(hub_app.ENV_TRUSTED_PROXIES, raising=False)
    from live_recorder.hub.store import SETTING_DEFAULTS

    opened = hub_app.open_store(cfg)
    assert opened.settings() == {**SETTING_DEFAULTS, **SEED}
    opened.close()
    monkeypatch.setenv(hub_app.ENV_TRUSTED_PROXIES, "198.51.100.0/24")
    opened = hub_app.open_store(cfg)
    assert opened.settings() == {**SETTING_DEFAULTS, **SEED, "trusted_proxies": ["198.51.100.0/24"]}
    opened.close()
    monkeypatch.setenv(hub_app.ENV_TRUSTED_PROXIES, "")                    # 빈 값이면 비운다
    opened = hub_app.open_store(cfg)
    assert opened.settings()["trusted_proxies"] == []
    opened.close()
    monkeypatch.setenv(hub_app.ENV_TRUSTED_PROXIES, "어딘가")
    with pytest.raises(ConfigError):
        hub_app.open_store(cfg)
    probe = HubStore(cfg.hub_db_path)                                      # 닫고 끝났다(잠긴 채 남지 않는다)
    try:
        probe.set_settings({"session_minutes": 1})
    finally:
        probe.close()


def test_the_database_is_private_leaves_no_side_files_and_checks_its_version(store, tmp_path):
    path = tmp_path / "hub" / "hub.sqlite3"
    report(store, number=1, selected=True)
    store.choose("chzzk", False)
    assert (path.stat().st_mode & 0o777) == 0o600
    assert sorted(p.name for p in path.parent.iterdir()) == ["hub.sqlite3"]   # -wal·-shm·-journal이 남지 않는다
    store.close()
    db = sqlite3.connect(path)
    db.execute("UPDATE meta SET value='99' WHERE key='schema'")
    db.commit()
    db.close()
    with pytest.raises(HubStoreError):
        HubStore(path)
    (tmp_path / "broken.sqlite3").write_bytes(b"not a database" * 100)
    with pytest.raises(HubStoreError):
        HubStore(tmp_path / "broken.sqlite3")
