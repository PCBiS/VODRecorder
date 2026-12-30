"""허브·플랫폼 분리의 의존 방향을 지키는 시험.

1. hub/·instance/는 플랫폼 폴더(chzzk·youtube·cime)와 ext, downloads를 import하지 않는다. 폴더가 없거나 비어 있으면 통과한다.
2. 플랫폼 폴더끼리는 서로 import하지 않는다.
3. 공용부의 파이썬 소스에 플랫폼 식별자가 나오는 곳을 파일별로 센다. 공용부는 core/, recording/, web/, downloads/,
   ext/reencode/, instance/, postproc/와 live_recorder 바로 아래의 .py 모듈이다(platforms/는 아니다).

세는 규칙(3번)
- 대상 식별자는 chzzk, youtube, cime. 대소문자를 가리지 않는 부분 문자열로 본다(youtube_video, CHZZK_URL, chzzk.naver.com도 걸린다).
- 단위는 출현 횟수다. 한 문자열에 두 번 나오면 2로 센다.
- 문자열 상수(str, bytes)를 센다. f-string은 글자 그대로인 조각만 세고, 중괄호 안의 이름은 세지 않는다(그 안의 문자열 상수는 센다).
- import 대상 이름을 센다: `import a.b`의 a.b, `from m import n`의 m과 n. `as` 뒤의 별칭은 세지 않는다.
- 주석과 docstring(모듈·클래스·함수의 첫 문장인 문자열)은 세지 않는다. 다른 자리에 홀로 있는 문자열은 센다.
- 변수·함수·속성·인자 이름은 문자열 상수도 import도 아니므로 세지 않는다.

한계: 소스만 읽는 검사다. 문자열로 하는 동적 import(importlib.import_module에 이름을 넘기는 것 등)는 1·2번에서 보지 못한다.
"""

from __future__ import annotations

import ast
from pathlib import Path

PKG = Path(__file__).resolve().parents[2] / "live_recorder"

PLATFORM_IDS = ("chzzk", "youtube", "cime")
NEUTRAL_DIRS = ("hub", "instance")
NEUTRAL_FORBIDDEN = tuple(f"live_recorder.platforms.{p}" for p in PLATFORM_IDS) + ("live_recorder.ext", "live_recorder.downloads")
SHARED_DIRS = ("core", "recording", "web", "downloads", "ext/reencode", "instance", "postproc")

# 2번의 허용 목록: "파일 경로 → 다른 플랫폼 폴더를 import하는 곳의 수". 늘리지 않는다
ALLOWED_CROSS_PLATFORM: dict[str, int] = {}

# 3번의 허용 목록: "파일 경로 → 플랫폼 식별자 출현 수". 늘리지 않는다. 줄였으면 여기 값도 줄인다
ALLOWED_SHARED: dict[str, int] = {
    "live_recorder/core/naming.py": 1,  # 이름 규칙 설명의 예시
    "live_recorder/downloads/store.py": 1,  # 기본 플랫폼
    "live_recorder/migrate.py": 11,  # 옛 설치본(치지직 전용) 가져오기
}


# ---- 읽기와 검사 (root는 live_recorder 꾸러미 폴더. 결과의 파일 경로는 root의 부모 기준) ----
def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def relative_name(root: Path, path: Path) -> str:
    return path.relative_to(root.parent).as_posix()


def imports_of(root: Path, path: Path) -> list[tuple[int, str]]:
    """(줄 번호, 절대 모듈 이름). 상대 import는 풀고, `from m import n`은 m과 m.n을 둘 다 낸다."""
    package = path.relative_to(root.parent).with_suffix("").parts[:-1]
    out = []
    for node in ast.walk(parse(path)):
        if isinstance(node, ast.Import):
            out += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join(package[:len(package) - node.level + 1] + ((node.module,) if node.module else ()))
            out.append((node.lineno, base))
            out += [(node.lineno, f"{base}.{a.name}") for a in node.names]
    return out


def is_within(module: str, parent: str) -> bool:
    return module == parent or module.startswith(parent + ".")


def forbidden_imports(root: Path, folder: str, forbidden: tuple[str, ...]) -> list[tuple[str, int, str]]:
    """root/folder 아래 파일이 forbidden(과 그 하위)을 import하는 곳. import 문 하나에서 대상마다 한 번만 낸다."""
    found = []
    for path in sorted((root / folder).rglob("*.py")):
        hits: dict[tuple[int, str], str] = {}
        for line, module in imports_of(root, path):
            for target in forbidden:
                if is_within(module, target):
                    hits.setdefault((line, target), module)
        found += [(relative_name(root, path), line, module) for (line, _), module in sorted(hits.items())]
    return found


def neutral_violations(root: Path) -> list[tuple[str, int, str]]:
    return [hit for folder in NEUTRAL_DIRS for hit in forbidden_imports(root, folder, NEUTRAL_FORBIDDEN)]


def cross_platform_violations(root: Path) -> list[tuple[str, int, str]]:
    found = []
    for me in PLATFORM_IDS:
        others = tuple(f"live_recorder.platforms.{p}" for p in PLATFORM_IDS if p != me)
        found += forbidden_imports(root, f"platforms/{me}", others)
    return found


def shared_files(root: Path) -> list[Path]:
    files = list(root.glob("*.py"))
    for folder in SHARED_DIRS:
        files += (root / folder).rglob("*.py")
    return sorted(files)


def docstring_nodes(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, owners) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def identifier_hits(path: Path) -> list[tuple[int, str]]:
    """(줄 번호, 식별자). 출현 한 번이 한 항목이다. 규칙은 파일 맨 위."""
    tree = parse(path)
    docstrings = docstring_nodes(tree)
    hits = []
    for node in ast.walk(tree):
        texts: list[str] = []
        if isinstance(node, ast.Constant) and id(node) not in docstrings:
            if isinstance(node.value, str):
                texts = [node.value]
            elif isinstance(node.value, bytes):
                texts = [node.value.decode("latin-1")]
        elif isinstance(node, ast.Import):
            texts = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            texts = [node.module or ""] + [a.name for a in node.names]
        for text in texts:
            lower = text.lower()
            for pid in PLATFORM_IDS:
                hits += [(node.lineno, pid)] * lower.count(pid)
    return sorted(hits)


def shared_identifier_hits(root: Path) -> dict[str, list[tuple[int, str]]]:
    found = {relative_name(root, path): identifier_hits(path) for path in shared_files(root)}
    return {name: hits for name, hits in found.items() if hits}


def by_file(violations: list[tuple[str, int, str]]) -> dict[str, list[tuple[int, str]]]:
    out: dict[str, list[tuple[int, str]]] = {}
    for name, line, what in violations:
        out.setdefault(name, []).append((line, what))
    return out


def compare(found: dict[str, list[tuple[int, str]]], allowed: dict[str, int]) -> list[str]:
    """허용 목록과 다른 파일마다 설명 한 덩이. 같으면 빈 목록."""
    problems = []
    for name in sorted(set(found) | set(allowed)):
        hits, limit = found.get(name, []), allowed.get(name, 0)
        if len(hits) == limit:
            continue
        where = "".join(f"\n    {name}:{line} {what}" for line, what in hits)
        if name not in allowed:
            problems.append(f"{name}: 허용 목록에 없는 파일에 위반 {len(hits)}개. 코드를 고친다(목록은 늘리지 않는다){where}")
        elif len(hits) > limit:
            problems.append(f"{name}: 위반이 늘었다(허용 {limit}개, 지금 {len(hits)}개). 코드를 고친다{where}")
        else:
            todo = f"값을 {len(hits)}(으)로 줄인다" if hits else "항목을 지운다"
            problems.append(f"{name}: 위반이 줄었다(허용 {limit}개, 지금 {len(hits)}개). 허용 목록을 줄여라: {todo}{where}")
    return problems


# ---- 제품 소스 검사 ----
def test_hub_and_instance_do_not_import_platforms_or_extensions():
    bad = [f"{name}:{line} {module}" for name, line, module in neutral_violations(PKG)]
    assert not bad, "hub/·instance/가 플랫폼 폴더나 ext를 import한다:\n" + "\n".join(bad)


def test_platform_folders_do_not_import_each_other():
    for pid in PLATFORM_IDS:  # 폴더가 옮겨지면 빈 곳을 검사하고 통과하지 않게
        assert list((PKG / "platforms" / pid).rglob("*.py")), f"플랫폼 폴더에 소스가 없다: platforms/{pid}"
    problems = compare(by_file(cross_platform_violations(PKG)), ALLOWED_CROSS_PLATFORM)
    assert not problems, "\n".join(problems)


def test_shared_code_platform_identifiers_match_allow_list():
    for folder in SHARED_DIRS:
        assert list((PKG / folder).rglob("*.py")), f"공용부 폴더에 소스가 없다(옮겼으면 SHARED_DIRS를 고친다): {folder}"
    problems = compare(shared_identifier_hits(PKG), ALLOWED_SHARED)
    assert not problems, "\n".join(problems)


# ---- 검사 함수가 실제로 위반을 잡는지 (임시 폴더의 가짜 소스) ----
def fake_package(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "live_recorder"
    root.mkdir()
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def test_neutral_check_passes_without_folders_or_sources(tmp_path):
    root = fake_package(tmp_path, {"core/a.py": "from ..platforms import chzzk\n"})
    assert neutral_violations(root) == []
    (root / "hub").mkdir()
    assert neutral_violations(root) == []


def test_neutral_check_catches_every_import_form(tmp_path):
    root = fake_package(tmp_path, {
        "hub/__init__.py": "from ..platforms import cime\n",
        "hub/a.py": ("from ..platforms import chzzk, registry\n"
                     "from .. import ext\n"
                     "import live_recorder.platforms.youtube.platform as p\n"
                     "def f():\n"
                     "    from live_recorder.platforms.chzzk.replay import catalog\n"),
        "instance/deep/b.py": "from ...platforms.youtube import platform\nfrom ...ext import downloads\n",
    })
    assert [(name, line) for name, line, _ in neutral_violations(root)] == [
        ("live_recorder/hub/__init__.py", 1),
        ("live_recorder/hub/a.py", 1), ("live_recorder/hub/a.py", 2), ("live_recorder/hub/a.py", 3),
        ("live_recorder/hub/a.py", 5),
        ("live_recorder/instance/deep/b.py", 1), ("live_recorder/instance/deep/b.py", 2),
    ]


def test_neutral_check_allows_the_public_interfaces(tmp_path):
    root = fake_package(tmp_path, {"hub/a.py": ("from ..platforms import registry\n"
                                                "from ..platforms.base import Platform\n"
                                                "from ..core import extensions\n"
                                                "import live_recorder.extra\n")})
    assert neutral_violations(root) == []


def test_cross_platform_check_catches_imports_between_platforms(tmp_path):
    root = fake_package(tmp_path, {
        "platforms/chzzk/a.py": "from ..youtube import platform\nfrom . import api\nfrom ..base import Platform\n",
        "platforms/youtube/b.py": "import live_recorder.platforms.youtube.vendor\nfrom .. import cime\n",
        "platforms/cime/c.py": "from live_recorder.platforms.chzzk.api import X\n",
    })
    assert [(name, line) for name, line, _ in cross_platform_violations(root)] == [
        ("live_recorder/platforms/chzzk/a.py", 1),
        ("live_recorder/platforms/youtube/b.py", 2),
        ("live_recorder/platforms/cime/c.py", 1),
    ]


def test_identifier_counting_rules(tmp_path):
    root = fake_package(tmp_path, {"core/a.py": (
        '"""chzzk 모듈 설명."""\n'
        '# youtube 주석\n'
        'from ..platforms import chzzk as other\n'
        'import json as cime\n'
        'class A:\n'
        '    """cime 클래스."""\n'
        '    def f(self, youtube=None):\n'
        '        """youtube 함수."""\n'
        '        chzzk_name = "CHZZK youtube_video chzzk"\n'
        '        return f"cime/{youtube}/{self.x[\'chzzk\']}", b"youtube"\n'
    )})
    assert identifier_hits(root / "core" / "a.py") == [
        (3, "chzzk"),
        (9, "chzzk"), (9, "chzzk"), (9, "youtube"),
        (10, "chzzk"), (10, "cime"), (10, "youtube"),
    ]


def test_shared_scope(tmp_path):
    source = 'X = "chzzk"\n'
    inside = ["cli.py", "core/a.py", "recording/a.py", "web/routes/a.py", "downloads/a.py", "ext/reencode/a.py"]
    outside = ["platforms/registry.py", "platforms/chzzk/a.py", "ext/__init__.py", "platforms/chzzk/replay/a.py", "hub/a.py"]
    root = fake_package(tmp_path, {name: source for name in inside + outside})
    assert sorted(shared_identifier_hits(root)) == sorted(f"live_recorder/{name}" for name in inside)


def test_compare_with_allow_list():
    hits = {"a.py": [(1, "chzzk"), (7, "cime")]}
    assert compare(hits, {"a.py": 2}) == []
    [grown] = compare(hits, {"a.py": 1})
    assert "늘었다" in grown and "a.py:7 cime" in grown
    [shrunk] = compare(hits, {"a.py": 3})
    assert "줄여라" in shrunk and "a.py:1 chzzk" in shrunk
    [new] = compare(hits, {})
    assert "허용 목록에 없는" in new and "a.py:1 chzzk" in new
    [gone] = compare({}, {"b.py": 4})
    assert "줄여라" in gone and "항목을 지운다" in gone


def test_extension_tables_are_split_between_shared_code_and_the_platform_registry():
    """공용 확장 표(core.extensions.COMMON)에는 플랫폼 폴더의 모듈이 없고, 플랫폼에 딸린 확장(platforms.registry.EXTENSIONS)의
    모듈은 모두 어느 플랫폼 폴더 안에 있다. 켜는 순서는 두 표의 순서 번호를 한 줄로 세운 것이다."""
    from live_recorder.core import extensions
    from live_recorder.platforms import registry

    for name, (_, module) in extensions.COMMON.items():
        assert not is_within(module, "live_recorder.platforms"), name
    for name, (_, module, owner) in registry.EXTENSIONS.items():
        assert owner in PLATFORM_IDS, name
        assert is_within(module, f"live_recorder.platforms.{owner}"), name
    merged = {**extensions.COMMON, **{name: (order, module) for name, (order, module, _) in registry.EXTENSIONS.items()}}
    assert len(merged) == len(extensions.COMMON) + len(registry.EXTENSIONS)
    assert len({order for order, _ in merged.values()}) == len(merged)
    assert list(extensions._builtin()) == sorted(merged, key=lambda name: merged[name][0])
    assert extensions._builtin() == {name: module for name, (_, module) in merged.items()}
