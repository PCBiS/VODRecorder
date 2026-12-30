"""없는 플랫폼의 처리와 설치 목록."""

import importlib

import pytest

import fake_platform
from live_recorder import cli
from live_recorder.core import extensions, installed, roles
from live_recorder.platforms import registry

# 모듈 자체가 없는 경우와 부모 꾸러미가 없는 경우
ABSENT = ["live_recorder.platforms.nothere", "live_recorder.nothere.plat"]


@pytest.fixture
def tables():
    """플랫폼·확장의 BUILTIN을 바꾼다. 끝나면 BUILTIN·등록 표·없는 이름 표를 되돌린다.
    공용 monkeypatch를 쓰지 않는다: 다른 fixture의 해제보다 늦게 되돌려지면 바꾼 표가 남는다."""
    registry.all_platforms()
    extensions.known()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(registry, "_registered", dict(registry._registered))
        patch.setattr(registry, "_missing", set(registry._missing))
        patch.setattr(extensions, "_known", dict(extensions._known))
        patch.setattr(extensions, "_missing", set(extensions._missing))

        def put(owner, name, module):
            """BUILTIN 항목을 더하거나 바꾼다. 이미 불러온 객체는 뺀다."""
            patch.setitem(owner.BUILTIN, name, module)
            (registry._registered if owner is registry else extensions._known).pop(name, None)

        yield put


@pytest.mark.parametrize("module", ABSENT)
def test_absent_platform_is_left_out(tables, module):
    """모듈이 없는 플랫폼은 없는 것으로 보고 나머지는 그대로다."""
    before = [p.id for p in registry.all_platforms()]
    tables(registry, "nothere", module)
    for _ in range(2):
        assert registry.find("nothere") is None
        with pytest.raises(KeyError):
            registry.get("nothere")
        assert [p.id for p in registry.all_platforms()] == before


def test_absent_platform_is_judged_only_once(tmp_path, monkeypatch, tables):
    """한 번 없다고 본 플랫폼은 다시 import하지 않는다(뒤에 모듈이 생겨도)."""
    name = "lr_late_platform"
    tables(registry, "late", name)
    assert registry.find("late") is None
    (tmp_path / f"{name}.py").write_text("raise RuntimeError('다시 불러왔다')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    assert registry.find("late") is None
    assert "late" not in [p.id for p in registry.all_platforms()]
    assert "late" not in installed.platforms()


@pytest.mark.parametrize("body, error", [
    ("import live_recorder_no_such_dependency\n", ModuleNotFoundError),
    ("from live_recorder.platforms import no_such_name\n", ImportError),
    ("def broken(:\n", SyntaxError),
])
def test_error_inside_a_platform_module_is_not_swallowed(tmp_path, monkeypatch, tables, body, error):
    """플랫폼 모듈은 있는데 그 안에서 난 오류는 그대로 올라온다(되풀이해 불러도)."""
    name = f"lr_broken_platform_{error.__name__.lower()}"
    (tmp_path / f"{name}.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    tables(registry, "broken", name)
    for _ in range(2):
        for call in (lambda: registry.find("broken"), lambda: registry.get("broken"), registry.all_platforms,
                     installed.platforms):
            with pytest.raises(error):
                call()
    assert "broken" not in registry._missing


def test_installed_lists_are_the_builtin_tables_when_nothing_is_left_out():
    assert installed.platforms() == tuple(registry.BUILTIN)
    assert installed.extensions() == tuple(extensions.BUILTIN)


def test_installed_lists_skip_absent_ones_and_registered_fakes(tables):
    """없는 것은 빼고 BUILTIN 순서로 돌려준다. register로 더한 것은 넣지 않는다."""
    platforms, exts = tuple(registry.BUILTIN), tuple(extensions.BUILTIN)
    gone_platform, gone_ext = platforms[1], exts[0]
    tables(registry, gone_platform, ABSENT[0])
    tables(extensions, gone_ext, "live_recorder.ext.nothere.extension")

    class Fake(extensions.Extension):
        name = "installedfake"

    registry.register(fake_platform.PLATFORM)
    extensions.register(Fake())
    assert installed.platforms() == tuple(p for p in platforms if p != gone_platform)
    assert installed.extensions() == tuple(e for e in exts if e != gone_ext)


def test_fake_registered_under_an_absent_platform_name_is_not_installed(tables):
    """설치 목록은 등록 표가 아니라 모듈이 있는지를 본다."""
    tables(registry, fake_platform.PLATFORM.id, ABSENT[0])
    registry.register(fake_platform.PLATFORM)
    assert fake_platform.PLATFORM.id not in installed.platforms()


def test_cli_refuses_a_platform_that_is_not_installed(tmp_path, capsys, monkeypatch, tables):
    """표에는 있어도 이 설치본에 없는 플랫폼은 거부한다. 자료 폴더는 만들지 않는다."""
    monkeypatch.delenv(roles.ENV_ROLE, raising=False)
    monkeypatch.delenv(roles.ENV_PLATFORM, raising=False)
    gone = tuple(registry.BUILTIN)[1]
    tables(registry, gone, ABSENT[0])
    data, rec = tmp_path / "data", tmp_path / "rec"
    argv = ["--data-dir", str(data), "--record-root", str(rec), "serve", "--role", "platform", "--platform", gone]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith("거부: ") and f"들어 있지 않은 플랫폼입니다: {gone}" in err
    assert not data.exists() and not rec.exists()
