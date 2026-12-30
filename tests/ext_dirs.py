"""들어 있는 확장의 꾸러미 이름과 폴더. 확장 표(core.extensions.BUILTIN)에서 얻는다.

확장은 공용(`live_recorder/downloads`, `live_recorder/ext/reencode`)과 플랫폼 폴더 아래(`platforms/<플랫폼>/…`)에 나뉘어 있다.
"확장 폴더 전체"를 훑는 시험이 자리를 직접 적으면, 확장이 옮겨 갈 때 훑는 범위가 조용히 줄어든다.
공용 후처리 화면처럼 확장 코드와 화면의 위치가 다른 곳은 asset_dirs()가 가리킨다.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def package_of(name: str) -> str:
    """확장 이름 → 꾸러미 이름(예: "replay" → "live_recorder.platforms.chzzk.replay")."""
    from live_recorder.core import extensions

    return extensions.BUILTIN[name].rsplit(".", 1)[0]


def dir_of(name: str) -> Path:
    path = ROOT.joinpath(*package_of(name).split("."))
    assert path.is_dir(), path
    return path


def packages() -> list[str]:
    from live_recorder.core import extensions

    return [package_of(name) for name in extensions.BUILTIN]


def dirs() -> list[Path]:
    from live_recorder.core import extensions

    return [dir_of(name) for name in extensions.BUILTIN]


def asset_dirs() -> list[Path]:
    from live_recorder.core import extensions
    from live_recorder.postproc import ASSET_DIR

    return [ASSET_DIR if name == "reencode" else dir_of(name) for name in extensions.BUILTIN]
