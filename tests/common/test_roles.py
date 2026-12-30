"""프로세스의 역할 인자."""

import pytest

from live_recorder import cli
from live_recorder.core import roles
from live_recorder.core.config import ConfigError
from live_recorder.instance import scope
from live_recorder.platforms import registry

KNOWN = ("chzzk", "youtube", "cime")


def test_legacy_resolve_keeps_its_fallback_for_non_server_commands():
    role = roles.resolve(None, None, {}, KNOWN)
    assert role == roles.Role(roles.ALL) and role.single_process and role.label() == "all"
    assert roles.resolve(None, None, {roles.ENV_ROLE: "", roles.ENV_PLATFORM: "  "}, KNOWN) == role  # 빈 환경변수는 없는 것


def test_arguments_come_before_the_environment():
    env = {roles.ENV_ROLE: "platform", roles.ENV_PLATFORM: "youtube"}
    assert roles.resolve(None, None, env, KNOWN) == roles.Role(roles.PLATFORM, "youtube")
    assert roles.resolve(None, "cime", env, KNOWN) == roles.Role(roles.PLATFORM, "cime")
    assert roles.resolve("hub", "", env, KNOWN) == roles.Role(roles.HUB)  # 빈 인자는 환경변수를 덮는다
    assert roles.resolve("platform", "chzzk", {}, KNOWN).label() == "platform:chzzk"
    assert not roles.resolve("hub", None, {}, KNOWN).single_process


@pytest.mark.parametrize("role, platform, words", [
    ("worker", None, "모르는 역할"),
    ("HUB", None, "모르는 역할"),
    ("platform", None, "플랫폼을 주어야"),
    ("platform", "soop", "들어 있지 않은 플랫폼"),
    ("hub", "chzzk", "줄 수 없습니다"),
    ("all", "chzzk", "줄 수 없습니다"),
    (None, "chzzk", "줄 수 없습니다"),
])
def test_wrong_combinations_are_refused(role, platform, words):
    with pytest.raises(ConfigError) as e:
        roles.resolve(role, platform, {}, KNOWN)
    assert words in str(e.value)


def test_parser_takes_the_two_new_arguments_on_serve_and_web_only():
    parser = cli.build_parser()
    for cmd in ("serve", "web"):
        plain = parser.parse_args([cmd])
        assert plain.role is None and plain.platform is None  # 주지 않은 것과 환경변수를 가리려고 기본값이 없다
        got = parser.parse_args([cmd, "--role", "platform", "--platform", "chzzk"])
        assert (got.role, got.platform) == ("platform", "chzzk")
    with pytest.raises(SystemExit):
        parser.parse_args(["status", "--role", "hub"])


@pytest.mark.parametrize("cmd", ["serve", "web"])
def test_invalid_roles_and_hub_stop_before_touching_the_data_folder(tmp_path, capsys, monkeypatch, cmd):
    data, rec = tmp_path / "data", tmp_path / "rec"
    base = ["--data-dir", str(data), "--record-root", str(rec), cmd]
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    # 검사에 걸리면 "거부"와 1
    for extra in (["--role", "worker"], ["--role", "platform"], ["--role", "platform", "--platform", "soop"],
                  ["--role", "hub", "--platform", "chzzk"], ["--platform", "chzzk"]):
        assert cli.main(base + extra) == 1, extra
        assert capsys.readouterr().err.startswith("거부: "), extra
    # 검사를 통과한 hub: serve는 받지 않고, web은 플랫폼 목록이 없으면 뜨지 않는다. 어느 쪽이든 안내와 2
    monkeypatch.delenv("LIVE_RECORDER_HUB_PLATFORMS", raising=False)
    monkeypatch.setattr(scope, "_scope", None)  # 허브 web은 범위를 정한 뒤 설정을 읽는다. 시험이 끝나면 되돌린다
    assert cli.main(base + ["--role", "hub"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("기동 실패: ") and ("web으로" if cmd == "serve" else "LIVE_RECORDER_HUB_PLATFORMS") in err
    assert not data.exists() and not rec.exists()  # 자료 폴더·녹화 루트를 만들지 않았다


def test_single_process_start_is_untouched_by_the_role_check(tmp_path, monkeypatch):
    """인자나 환경변수로 all을 밝히면 예전과 같은 길로 간다(서버를 띄우는 함수에 그대로 닿는다)."""
    reached = []
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    monkeypatch.setattr(cli, "cmd_serve", lambda cfg, args: reached.append(("serve", args.role, cfg.data_dir)) or 0)
    base = ["--data-dir", str(tmp_path / "data"), "--record-root", str(tmp_path / "rec"), "serve"]
    monkeypatch.setenv(roles.ENV_ROLE, "all")
    assert cli.main(base) == 0 and cli.main(base + ["--role", "all"]) == 0
    assert [r[:2] for r in reached] == [("serve", None), ("serve", "all")]


def test_platform_list_is_only_asked_for_when_a_platform_is_checked():
    """역할도 플랫폼도 주지 않은 실행은 플랫폼 목록을 묻지 않는다(플랫폼 모듈을 미리 불러오지 않는다)."""
    asked = []

    def known(name):
        asked.append(name)
        return KNOWN

    assert roles.resolve(None, None, {}, known) == roles.Role(roles.ALL)
    assert roles.resolve("hub", None, {}, known) == roles.Role(roles.HUB)
    with pytest.raises(ConfigError):
        roles.resolve("hub", "chzzk", {}, known)
    assert asked == []
    assert roles.resolve("platform", "cime", {}, known) == roles.Role(roles.PLATFORM, "cime") and asked == ["cime"]


def test_known_platforms_are_the_builtin_ones():
    assert set(registry.BUILTIN) == set(KNOWN)


@pytest.mark.parametrize("names,kind", [(None, "supervisor"), ((), "hub"), (("cime",), "platform"),
                                         (("chzzk", "cime"), "supervisor")])
def test_default_server_and_healthcheck_agree(names, kind, monkeypatch, tmp_path, capsys):
    from live_recorder import healthcheck, supervisor
    from live_recorder.core import assembly

    monkeypatch.setattr(assembly, "platforms", lambda: names)
    monkeypatch.setattr(scope, "_scope", None)
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    data = tmp_path / "data"
    base = ["--data-dir", str(data), "--record-root", str(tmp_path / "rec")]
    got = []
    monkeypatch.setattr(supervisor, "run", lambda cfg, host, port, quiet: got.append(("supervisor", host, port, quiet)))
    monkeypatch.setattr(cli, "cmd_web", lambda cfg, args: got.append(("web", cfg.hub, cfg.platform)))
    monkeypatch.setattr(cli, "cmd_serve", lambda cfg, args: got.append(("serve", cfg.hub, cfg.platform)))
    assert roles.specified(None, {}) == "" and roles.default_server().kind == kind
    assert healthcheck.target({}) == ("/status" if kind == "platform" else "/status/hub")
    assert healthcheck.target({roles.ENV_HUB_URL: "http://hub"}) == (
        "/internal/health" if kind == "platform" else "/status/hub")
    assert cli.main(base + ["web", "--host", "::", "--port", "43210", "--quiet"]) == 0
    if kind == "supervisor":
        assert got.pop() == ("supervisor", "::", 43210, True)
    else:
        assert got.pop() == ("web", kind == "hub", "cime" if kind == "platform" else None)
    if kind == "platform":
        assert cli.main(base + ["serve"]) == 0 and got.pop() == ("serve", False, "cime")
    else:
        assert cli.main(base + ["serve"]) == 2
        assert "web" in capsys.readouterr().err
    assert not data.exists() and not got


@pytest.mark.parametrize("names", [(), ("cime",)])
def test_default_image_rejects_mixed_data_before_start(tmp_path, names, monkeypatch, capsys):
    from live_recorder.core import assembly
    monkeypatch.setattr(assembly, "platforms", lambda: names)
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub/hub.sqlite3").touch()
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/account.json").touch()
    before = set(tmp_path.rglob("*"))
    assert cli.main(["--data-dir", str(tmp_path), "web"]) == 1
    assert "splitmigrate convert" in capsys.readouterr().err
    assert set(tmp_path.rglob("*")) == before
