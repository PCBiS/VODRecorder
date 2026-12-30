"""유튜브 선택 의존 분리와 PLATFORMS 빌드 인자 검증."""

import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# 분리 전(커밋 ec20586) 기본 의존 6개와 잠금 파일 20개(주석 제외 202줄)의 정렬된 정본 SHA-256.
# 판을 올리면 올린 묶음의 줄만 바뀐 것을 확인하고 판과 해시 값을 함께 고친다
OLD_DEPS = [
    "deno==2.9.8",
    "fastapi==0.162.4",
    "httpx==0.28.1",
    "uvicorn==0.54.0",
    "yt-dlp-ejs==0.9.0",
    "yt-dlp==2026.12.12",
]
OLD_LOCK_PKG_COUNT = 20
OLD_LOCK_LINE_COUNT = 202
OLD_LOCK_SHA256 = "5ea8fb2bc74833729aff635d003a72ef46f62f25064d8f6126a995d898315ecd"
YOUTUBE_NAMES = {"yt-dlp", "yt-dlp-ejs", "deno"}


def _req_lines(name: str) -> list[str]:
    return [r for line in (ROOT / name).read_text(encoding="utf-8").splitlines() if (r := line.split("#")[0].strip())]


def _lock_blocks(name: str) -> dict[str, str]:
    text = (ROOT / name).read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")) + "\n"
    matches = re.findall(r"(?m)^([A-Za-z0-9_.-]+)==(\S+) \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", body)
    full = re.findall(r"(?m)^[A-Za-z0-9_.-]+==\S+ \\\n(?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+", body)
    assert "".join(full) == body, name
    assert ";" not in text, name
    return {f"{pkg}=={ver}": block for (pkg, ver, _), block in zip(matches, full)}


def _stages(dockerfile: str) -> dict[str, str]:
    parts = re.split(r"(?m)^(?=FROM )", dockerfile)
    stages = {"global": parts[0]}
    for part in parts[1:]:
        first = part.splitlines()[0]
        m = re.search(r"\bAS\s+(\S+)", first)
        stages[m.group(1) if m else "final"] = part
    return stages


def test_split_dependencies_equal_previous_default():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    core = project["dependencies"]
    youtube = project["optional-dependencies"]["youtube"]
    assert {d.split("==")[0].lower() for d in core} == {"httpx", "fastapi", "uvicorn"}
    assert {d.split("==")[0].lower() for d in youtube} == YOUTUBE_NAMES
    assert sorted(core + youtube) == sorted(OLD_DEPS)
    assert sorted(_req_lines("requirements.txt")) == sorted(core)
    assert sorted(_req_lines("requirements-youtube.txt")) == sorted(youtube)


def test_split_locks_equal_previous_lock_line_for_line():
    core = _lock_blocks("requirements.lock")
    youtube = _lock_blocks("requirements-youtube.lock")
    assert len(core) == 17 and len(youtube) == 3
    assert {k.split("==")[0].lower() for k in youtube} == YOUTUBE_NAMES
    assert not (set(core) & set(youtube))
    merged = sorted({**core, **youtube}.items(), key=lambda kv: kv[0].split("==")[0].lower())
    assert len(merged) == OLD_LOCK_PKG_COUNT
    text = "".join(block for _, block in merged)
    assert len(text.splitlines()) == OLD_LOCK_LINE_COUNT
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == OLD_LOCK_SHA256


def test_dockerfile_platforms_structure():
    """PLATFORMS 값은 한 단계만 해석하고, 나머지는 그 단계가 적은 목록을 쓴다."""
    stages = _stages((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    assert "ARG PLATFORMS=chzzk,youtube,cime" in stages["global"]
    assert [name for name, text in stages.items() if re.search(r"(?m)^[^#\n]*PLATFORMS", text)] == ["global", "platforms"]
    assert 'RUN python /assemble.py list "$PLATFORMS" /assembly.json' in stages["platforms"]
    assert "COPY --from=assemble /app /app" in stages["final"]
    assert "COPY live_recorder" not in stages["final"] and "--from=platforms" not in stages["final"]
    assert "COPY --from=platforms /assembly.json /tmp/" in stages["deps"]
    assert "COPY --from=platforms /assemble.py /assembly.json /\nRUN python /assemble.py prune /app /assembly.json" in stages["assemble"]

    deps = stages["deps"]
    yt_blocks = re.findall(r'if \[ "\$has_youtube" = 1 \]; then(.*?)fi', deps, re.S)
    assert len(yt_blocks) == 2
    assert "/tmp/youtube-tools.txt" in yt_blocks[0] and "--require-hashes -r /tmp/youtube-tools.txt" in yt_blocks[0]
    assert "/opt/venv/bin/deno --version" in yt_blocks[1]
    outside_yt = re.sub(r'if \[ "\$has_youtube" = 1 \]; then.*?fi', "", deps, flags=re.S)
    assert "pip install" in outside_yt and "-r /tmp/requirements.lock" in outside_yt
    assert "-r /tmp/youtube-tools.txt" not in outside_yt and "deno --version" not in outside_yt


def _assemble(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "assemble.py"), *args], capture_output=True, text=True, timeout=30)


def _youtube_flag(listed: Path) -> str:
    """deps 단계가 유튜브 도구를 깔지 정하는 줄을 실제 /bin/sh로 돌린다."""
    deps = _stages((ROOT / "Dockerfile").read_text(encoding="utf-8"))["deps"]
    line, = re.findall(r"if grep .*?; fi;", deps)
    script = f"has_youtube=0; {line.replace('/tmp/assembly.json', str(listed))} echo $has_youtube"
    return subprocess.run(["sh", "-euc", script], capture_output=True, text=True, timeout=10, check=True).stdout.strip()


@pytest.mark.parametrize("value, chosen", [
    ("chzzk,youtube,cime", ["chzzk", "youtube", "cime"]),
    ("chzzk", ["chzzk"]),
    ("youtube", ["youtube"]),
    ("cime", ["cime"]),
    ("youtube, chzzk", ["chzzk", "youtube"]),
    ("cime,cime", ["cime"]),
    ("", []),
    (" ", []),
])
def test_platforms_value_picks_sources(tmp_path, value, chosen):
    from live_recorder.core import assembly

    listed = tmp_path / "assembly.json"
    result = _assemble("list", value, str(listed))
    assert result.returncode == 0, result.stderr
    assert json.loads(listed.read_text(encoding="utf-8")) == {"platforms": chosen}
    assert _youtube_flag(listed) == ("1" if "youtube" in chosen else "0")

    app = tmp_path / "app"
    for name in ("live_recorder", "reencode_worker", "chat_worker", "ssalmuk_worker"):
        shutil.copytree(ROOT / name, app / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    assert _assemble("prune", str(app), str(listed)).returncode == 0
    package = app / "live_recorder"
    assert sorted(p.name for p in (package / "platforms").iterdir() if p.is_dir()) == sorted(chosen)
    for name in ("chat_worker", "ssalmuk_worker"):   # 치지직만 쓰는 규약 모듈
        assert (app / name).exists() == ("chzzk" in chosen)
    assert (app / "reencode_worker").is_dir()
    assert assembly.platforms(package / "assembly.json") == tuple(chosen)


@pytest.mark.parametrize("value, message", [
    ("chzzk,typo", "알 수 없는 플랫폼"),
    ("chzzk,*", "알 수 없는 플랫폼"),
    ("chzzk youtube", "알 수 없는 플랫폼"),
    ("chzzk,", "빈 항목"),
    (",chzzk", "빈 항목"),
    ("chzzk,,cime", "빈 항목"),
    ("chzzk, ,cime", "빈 항목"),
])
def test_wrong_platforms_value_stops_the_build(tmp_path, value, message):
    result = _assemble("list", value, str(tmp_path / "assembly.json"))
    assert result.returncode != 0 and message in result.stderr
    assert not (tmp_path / "assembly.json").exists()


def test_assembly_knows_every_platform_and_its_modules():
    """표에 플랫폼이 늘면 조립도 알아야 하고, 규약 모듈을 치지직 밖에서 쓰면 함께 뺄 수 없다."""
    from live_recorder.platforms import registry

    source = (ROOT / "scripts" / "assemble.py").read_text(encoding="utf-8")
    table = ast.literal_eval(re.search(r"SOURCES = (\{.*?\n\})", source, re.S).group(1))
    assert set(table) == set(registry.BUILTIN)
    inside = ROOT / "live_recorder" / "platforms" / "chzzk"
    users = [p for p in (ROOT / "live_recorder").rglob("*.py")
             if re.search(r"(?m)^\s*(?:from|import) (?:chat|ssalmuk)_worker\b", p.read_text(encoding="utf-8"))]
    assert users and all(inside in p.parents for p in users)


def test_default_wheel_marks_youtube_as_optional_extra(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(ROOT / "live_recorder", src / "live_recorder", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "reencode_worker", src / "reencode_worker", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "chat_worker", src / "chat_worker", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("pyproject.toml", "LICENSE", "THIRD_PARTY_NOTICES"):
        shutil.copy(ROOT / name, src / name)
    (src / "docs").mkdir()
    shutil.copy(ROOT / "docs" / "INSTALL.md", src / "docs" / "INSTALL.md")
    dist = tmp_path / "dist"
    out = subprocess.run(
        [sys.executable, "-c", "import sys, setuptools.build_meta as b; print(b.build_wheel(sys.argv[1]))", str(dist)],
        cwd=src, capture_output=True, text=True, timeout=300,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    wheel = dist / out.stdout.strip().splitlines()[-1]
    with zipfile.ZipFile(wheel) as z:
        meta_text = z.read(next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))).decode("utf-8")
    meta = Parser().parsestr(meta_text, headersonly=True)
    assert "youtube" in (meta.get_all("Provides-Extra") or [])
    req_dists = meta.get_all("Requires-Dist") or []
    base = [r for r in req_dists if ";" not in r]
    yt_extra = [r for r in req_dists if r.split(";", 1)[0].split("==")[0].strip().lower() in YOUTUBE_NAMES]
    assert sorted(base) == ["fastapi==0.162.4", "httpx==0.28.1", "uvicorn==0.54.0"]
    assert sorted(yt_extra) == [
        'deno==2.9.8; extra == "youtube"',
        'yt-dlp-ejs==0.9.0; extra == "youtube"',
        'yt-dlp==2026.12.12; extra == "youtube"',
    ]
