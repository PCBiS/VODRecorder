"""시청 확장 화면 규칙: 요소 ID, HTML 넣기 금지, 광고 건너뛰기·원격 화면 없음."""

import ast
import re
from pathlib import Path

from live_recorder.platforms.chzzk.watch import extension as watch_ext

ROOT = Path(__file__).resolve().parents[2]
EXT = ROOT / "live_recorder" / "platforms" / "chzzk" / "watch"
UI = sorted((EXT / "ui").glob("*.html"))
JS = EXT / "static" / "watch.js"
FIXED = {"view-watch", "stab-watch", "spanel-watch"}
AD_PASS = re.compile(r"광고.{0,10}건너뛰(?!지 않)")


def test_element_ids_are_prefixed():
    ids = set()
    for path in UI:
        ids |= set(re.findall(r'\bid="([^"]+)"', path.read_text(encoding="utf-8")))
    js = JS.read_text(encoding="utf-8")
    ids |= {x for x in re.findall(r'\$\("([^"]+)"\)', js)}
    ids |= {x for x in re.findall(r"\$\(`([^`$]+)", js)}
    ids |= set(re.findall(r'"(watch-[a-z0-9-]+)"', js))
    assert ids
    bad = [i for i in ids if not (i.startswith("watch-") or i in FIXED)]
    assert bad == [], bad


def test_no_html_injection_in_script():
    js = JS.read_text(encoding="utf-8")
    for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML", "eval(", "new Function", "localStorage", "sessionStorage"):
        assert banned not in js, banned


def test_no_ad_skipping_or_remote_screen_anywhere():
    for path in sorted(EXT.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            text = path.read_text(encoding="utf-8")
            assert not re.search(r"(?i)\bskip\b|vnc", text), path
    shown = [p.read_text(encoding="utf-8") for p in UI] + [JS.read_text(encoding="utf-8")]
    for name in ("present.py", "alerts.py"):
        tree = ast.parse((EXT / name).read_text(encoding="utf-8"))
        shown += [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for text in shown:
        assert not AD_PASS.search(text), text[:80]
    assert "건너뛰지 않습니다" in JS.read_text(encoding="utf-8")


def test_no_skip_names_in_commands_config_or_api_inputs():
    from ssalmuk_worker import protocol as P

    names = set(P.COMMANDS) | set(P.CONFIG_DEFAULTS) | {"queue", "ext", "daily_notify", "hours", "name", "kind", "text",
                                                         "group", "before_id", "limit", "day"}
    names |= set(watch_ext.CMD_NAMES)
    for n in names:
        low = n.lower()
        assert not (low == "skip" or low.startswith("skip") or low.endswith("skip")), n
        assert low not in ("ad", "ads"), n


def test_screen_files_readable_by_container_user():
    for path in UI + [JS, EXT / "static" / "watch.css"]:
        assert path.stat().st_mode & 0o044 == 0o044, path
