"""화면 자산의 접두 경로 정적 검사와 동작 시험.

허브 뒤에서 플랫폼 화면을 `/p/<플랫폼>/...`로 열 때 브라우저가 모든 주소를 제자리로 보내도록,
화면 JS의 뿌리 절대 경로가 도우미(`lrUrl`·`lrHub`·`api`)를 거치는지와 서버가 문서에 접두를 심는 동작을 본다.
"""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from live_recorder import NAME_SLOT, PROGRAM_NAME, web
from live_recorder.web import app as web_app
from live_recorder.web import guide_page
from live_recorder.web.page import pick_parts
from test_hub_gate import attached_env, chat_dirs, fresh_watch_probe, rig  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "live_recorder"
UI_DIR = Path(web.UI_DIR)

URL_PREFIXES = ("/api/", "/static/", "/status", "/login", "/setup")


def _load_hub_root_paths() -> tuple[str, ...]:
    boot_text = (UI_DIR / "boot.js").read_text(encoding="utf-8")
    match = re.search(r"const\s+HUB_ROOT_PATHS\s*=\s*(\[[^\]]*\])", boot_text)
    assert match is not None, "boot.js에서 HUB_ROOT_PATHS 목록을 찾지 못했습니다"
    return tuple(json.loads(match.group(1)))


# 허브 뿌리 주소 목록은 boot.js 한 곳에서만 읽는다
HUB_ROOT_PATHS = _load_hub_root_paths()
ALLOWED_CALLS = {"lrUrl", "lrHub", "api"}

# 반환값이 api()의 인자로만 들어가거나 허브 뿌리 목록의 단일 선언 줄이라 도우미를 직접 감싸지 않는다
ALLOWLIST: tuple[tuple[str, str, str], ...] = (
    (
        "live_recorder/webui/boot.js",
        'const HUB_ROOT_PATHS = ["/login", "/setup", "/api/login", "/api/logout", "/api/session", "/api/mode", "/api/setup", "/api/account/password", "/api/keys"];',
        "허브 뿌리 주소 목록을 정의하는 단일 선언 줄입니다",
    ),
    (
        "live_recorder/downloads/static/catalog.js",
        "return `/api/replay/channels/${encodeURIComponent(channel)}${suffix}`;",
        "호출부가 모두 api()의 인자입니다",
    ),
    (
        "live_recorder/webui/views/channels.js",
        "return `/api/channels/${ch.channel_id}${tail}${query}`;",
        "호출부가 모두 api()의 인자입니다",
    ),
)

_REGEX_PREV_KEYWORDS = {
    "return", "throw", "case", "delete", "void", "typeof", "yield", "await", "new", "in", "of", "instanceof",
}


def _is_hub_path(value: str) -> bool:
    for base in HUB_ROOT_PATHS:
        if value == base or value.startswith((base + "/", base + "?", base + "#")):
            return True
    return False


def _nearest_call(call_stack: list[str]) -> str:
    for name in reversed(call_stack):
        if name:
            return name
    return ""


def _can_start_regex(prev_kind: str, prev_text: str) -> bool:
    if prev_kind in ("start", "punct"):
        return prev_text not in (")", "]", "}", "++", "--")
    if prev_kind == "word":
        return prev_text in _REGEX_PREV_KEYWORDS
    return False


def scan_js_text(text: str) -> list[tuple[int, str, str]]:
    """JS 글에서 검사 대상 문자열 리터럴의 `(줄 번호, 값, 가장 가까운 호출 이름)`을 찾는다.

    주석(`//`, `/* */`)과 정규식 리터럴은 건너뛰고, 템플릿 문자열 안의 `${...}` 중첩을 따라간다.
    """
    hits: list[tuple[int, str, str]] = []
    i, n, line = 0, len(text), 1
    call_stack: list[str] = []
    # 템플릿 문자열 안의 `${...}` 복귀를 위한 스택: 각 항목은 열린 중괄호 깊이
    template_braces: list[int] = []
    brace_depth = 0
    prev_kind, prev_text = "start", ""

    def read_template_chunk(start_pos: int, start_line: int, is_head: bool) -> tuple[int, int, str, bool]:
        pos, cur_line = start_pos, start_line
        buf: list[str] = []
        while pos < n:
            ch = text[pos]
            if ch == "\\" and pos + 1 < n:
                if text[pos + 1] == "\n":
                    cur_line += 1
                buf.append(text[pos + 1])
                pos += 2
                continue
            if ch == "`":
                val = "".join(buf)
                if is_head and val.startswith(URL_PREFIXES):
                    hits.append((start_line, val, _nearest_call(call_stack)))
                return pos + 1, cur_line, val, False
            if ch == "$" and pos + 1 < n and text[pos + 1] == "{":
                val = "".join(buf)
                if is_head and val.startswith(URL_PREFIXES):
                    hits.append((start_line, val, _nearest_call(call_stack)))
                return pos + 2, cur_line, val, True
            if ch == "\n":
                cur_line += 1
            buf.append(ch)
            pos += 1
        return pos, cur_line, "".join(buf), False

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    line += 1
                i += 1
            i += 2
            continue
        if c == "/" and _can_start_regex(prev_kind, prev_text):
            i += 1
            in_class = False
            while i < n:
                rc = text[i]
                if rc == "\\" and i + 1 < n:
                    i += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    break
                elif rc == "\n":
                    break
                i += 1
            while i < n and text[i].isalpha():
                i += 1
            prev_kind, prev_text = "literal", ""
            continue
        if c in ('"', "'"):
            quote = c
            start_line = line
            i += 1
            buf: list[str] = []
            while i < n and text[i] != quote:
                if text[i] == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        line += 1
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if text[i] == "\n":
                    line += 1
                buf.append(text[i])
                i += 1
            i += 1
            val = "".join(buf)
            if val.startswith(URL_PREFIXES):
                hits.append((start_line, val, _nearest_call(call_stack)))
            prev_kind, prev_text = "literal", ""
            continue
        if c == "`":
            i, line, _, opened = read_template_chunk(i + 1, line, is_head=True)
            if opened:
                brace_depth += 1
                template_braces.append(brace_depth)
                prev_kind, prev_text = "punct", "{"
            else:
                prev_kind, prev_text = "literal", ""
            continue
        if c == "{":
            brace_depth += 1
            prev_kind, prev_text = "punct", "{"
            i += 1
            continue
        if c == "}":
            if template_braces and template_braces[-1] == brace_depth:
                template_braces.pop()
                brace_depth -= 1
                i, line, _, opened = read_template_chunk(i + 1, line, is_head=False)
                if opened:
                    brace_depth += 1
                    template_braces.append(brace_depth)
                    prev_kind, prev_text = "punct", "{"
                else:
                    prev_kind, prev_text = "literal", ""
                continue
            brace_depth = max(0, brace_depth - 1)
            prev_kind, prev_text = "punct", "}"
            i += 1
            continue
        if c.isalnum() or c in ("_", "$"):
            j = i
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            prev_kind, prev_text = "word", text[i:j]
            i = j
            continue
        if c == "(":
            call_stack.append(prev_text if prev_kind == "word" else "")
            prev_kind, prev_text = "punct", "("
            i += 1
            continue
        if c == ")":
            if call_stack:
                call_stack.pop()
            prev_kind, prev_text = "punct", ")"
            i += 1
            continue
        if text[i:i + 2] in ("++", "--"):
            prev_kind, prev_text = "punct", text[i:i + 2]
            i += 2
            continue
        prev_kind, prev_text = "punct", c
        i += 1
    return hits


def find_violations(root: Path) -> list[str]:
    """`root` 아래 모든 JS 파일에서 도우미를 거치지 않은 뿌리 절대 경로와 허브 경로 오용을 찾는다."""
    problems: list[str] = []
    for path in sorted(root.rglob("*.js")):
        rel = path.relative_to(root.parent).as_posix()
        raw = path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        for lineno, value, call in scan_js_text(raw):
            line_text = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
            if any(rel == f and snippet in line_text for f, snippet, _ in ALLOWLIST):
                continue
            if call not in ALLOWED_CALLS:
                problems.append(f"{rel}:{lineno}: 도우미를 거치지 않은 주소 {value!r} ({call or '호출 밖'})")
            elif call == "api" and _is_hub_path(value):
                problems.append(f"{rel}:{lineno}: 허브 뿌리 주소를 api()로 불렀습니다 {value!r}")
    return problems


def test_scanner_catches_unwrapped_urls_and_skips_comments(tmp_path):
    """정적 검사가 감싸지 않은 주소·허브 경로 오용을 잡고, 주석·정규식·감싼 주소는 통과시킵니다."""
    sample = tmp_path / "live_recorder" / "sample.js"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        '\n'.join([
            '// fetch("/api/ignored")',
            '/* const x = "/static/ignored.js"; */',
            'const r = /[\'"`]/;',
            'fetch("/api/bare");',
            'img.src = "/static/a.png";',
            'location.replace("/login");',
            'const err = `/api/mode ${status}`;',
            'api("GET", "/api/session");',
            'api("GET", (flag ? "/api/view/a" : "/api/a"));',
            'fetch(lrUrl(`/api/x?q=${encodeURIComponent(q)}`));',
            'fetch(lrUrl(`/api/x?q=${encodeURIComponent("/api/inner")}`));',
            'fetch(lrHub("/api/mode"));',
            'rawApi("POST", lrHub("/api/logout"));',
        ]),
        encoding="utf-8",
    )
    problems = find_violations(sample.parent)
    assert len(problems) == 6, problems
    assert any(":4:" in p and "/api/bare" in p for p in problems)
    assert any(":5:" in p and "/static/a.png" in p for p in problems)
    assert any(":6:" in p and "/login" in p for p in problems)
    assert any(":7:" in p and "/api/mode" in p for p in problems)
    assert any(":8:" in p and "/api/session" in p for p in problems)
    assert any(":11:" in p and "/api/inner" in p for p in problems)


def test_ui_js_wraps_root_urls():
    """화면 JS 파일의 모든 뿌리 절대 주소가 lrUrl·lrHub·api를 거칩니다."""
    problems = find_violations(PKG)
    assert problems == [], "접두 도우미를 거치지 않은 주소가 남았습니다:\n" + "\n".join(problems)


def _run_boot_helpers(prefix: str) -> dict[str, str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node가 없습니다")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const prefix = {json.dumps(prefix)};
const meta = {{ getAttribute: (k) => (k === "content" ? prefix : null) }};
const sandbox = {{
  document: {{
    readyState: "complete",
    getElementById: (id) => (id === "lr-prefix" ? meta : null),
    addEventListener() {{}},
    querySelectorAll: () => [],
  }},
  console: {{ error() {{}} }},
  location: {{ reload() {{}} }},
  addEventListener() {{}},
  removeEventListener() {{}},
  Error, Promise, String,
}};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(UI_DIR / "boot.js"))}, "utf8"), sandbox);
const out = {{
  api: sandbox.lrUrl("/api/channels"),
  stat: sandbox.lrUrl("/static/app.js"),
  protoRel: sandbox.lrUrl("//cdn.example/a.js"),
  absHttps: sandbox.lrUrl("https://cdn.example/a.js"),
  hash: sandbox.lrUrl("#settings"),
  rel: sandbox.lrUrl("sub/page"),
  hubMode: sandbox.lrHub("/api/mode"),
  hubLogin: sandbox.lrHub("/login"),
}};
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_api_helper_sends_every_instance_request_through_the_prefix():
    """정적 검사는 `api(` 안의 주소를 믿는다. 그 믿음의 근거(api가 받은 주소에 접두 도우미를 건다)를 따로 고정한다."""
    text = (ROOT / "live_recorder" / "webui" / "app.js").read_text(encoding="utf-8")
    found = re.search(r"\nfunction api\(method, path, body, opts\) \{\n(.*?)\n\}\n", text, re.S)
    assert found is not None
    assert found.group(1).strip() == "return rawApi(method, lrUrl(path), body, opts);"
    raw = re.search(r"\nasync function rawApi\(method, url, body, opts\) \{\n(.*?)\n\}\n", text, re.S)
    assert raw is not None and "lrUrl" not in raw.group(1) and "fetch(url," in raw.group(1)


def test_boot_helpers_with_and_without_prefix():
    """접두가 없으면 그대로이고, 접두가 있으면 뿌리 절대 경로에만 붙습니다."""
    empty = _run_boot_helpers("")
    assert empty == {
        "api": "/api/channels",
        "stat": "/static/app.js",
        "protoRel": "//cdn.example/a.js",
        "absHttps": "https://cdn.example/a.js",
        "hash": "#settings",
        "rel": "sub/page",
        "hubMode": "/api/mode",
        "hubLogin": "/login",
    }
    prefixed = _run_boot_helpers("/p/chzzk")
    assert prefixed == {
        "api": "/p/chzzk/api/channels",
        "stat": "/p/chzzk/static/app.js",
        "protoRel": "//cdn.example/a.js",
        "absHttps": "https://cdn.example/a.js",
        "hash": "#settings",
        "rel": "sub/page",
        "hubMode": "/api/mode",
        "hubLogin": "/login",
    }


def test_index_page_empty_prefix_matches_source():
    """접두가 비면 lr-prefix 메타 한 줄만 더해진 채 기존 문서와 바이트까지 같습니다."""
    page = web_app.IndexPage(UI_DIR, list(web_app.CORE_SCRIPTS), list(web_app.CORE_STYLES))
    default_body = page().body
    empty_body = page("").body
    assert default_body == empty_body

    source = web_app.render_slots(pick_parts((UI_DIR / "index.html").read_text(encoding="utf-8"), "all"), {})
    source = source.replace(NAME_SLOT, html.escape(PROGRAM_NAME))
    assert empty_body == source.encode("utf-8")

    meta_line = '<meta id="lr-prefix" name="lr-prefix" content="">\n'
    assert meta_line in empty_body.decode("utf-8")
    assert "/p/" not in empty_body.decode("utf-8")


def test_index_page_applies_prefix_to_head_meta_and_body():
    """접두가 있으면 메타·머리 자산·본문 링크에 붙고, 목록 메타·외부·해시·허브 경로는 그대로입니다."""
    fragment = (
        '<!-- <a href="/api/comment">ignored</a> -->\n'
        '<a href="/api/custom">커스텀</a>'
        '<a href="//cdn.example/a">외부</a>'
        '<a href="#top">위</a>'
        '<form action="/api/submit"></form>'
        '<img src="/static/ext/custom/icon.png">'
    )
    page = web_app.IndexPage(
        UI_DIR,
        list(web_app.CORE_SCRIPTS) + ["/static/ext/custom/view.js"],
        ["/static/ext/custom/view.css"],
        {"views": fragment},
    )
    doc = page("/p/chzzk").body.decode("utf-8")
    assert '<meta id="lr-prefix" name="lr-prefix" content="/p/chzzk">' in doc
    assert '<meta id="lr-styles" name="lr-styles" content="/static/ext/custom/view.css">' in doc
    assert '<meta id="lr-scripts" name="lr-scripts" content="/static/views/channels.js ' in doc
    assert 'href="/p/chzzk/static/style.css"' in doc
    assert 'src="/p/chzzk/static/theme.js"' in doc
    assert 'src="/p/chzzk/static/boot.js"' in doc
    assert 'src="/p/chzzk/static/app.js"' in doc
    assert 'href="/p/chzzk/api/guide"' in doc
    assert 'href="/p/chzzk/api/openapi.json"' in doc
    assert 'href="#settings/about/export"' in doc
    assert 'href="/setup"' in doc
    assert '<!-- <a href="/api/comment">ignored</a> -->' in doc
    assert 'href="/p/chzzk/api/custom"' in doc
    assert 'href="//cdn.example/a"' in doc
    assert 'href="#top"' in doc
    assert 'action="/p/chzzk/api/submit"' in doc
    assert 'src="/p/chzzk/static/ext/custom/icon.png"' in doc


@pytest.mark.parametrize(
    "bad",
    [
        "/p/",
        "/p/CHZZK",
        "/p/chzzk/",
        "/p/a-b",
        "/p/1abc",
        "/p/chzzk\n",
        "/x/chzzk",
        "chzzk",
        "//evil",
        '/p/a"b',
        "/p/" + "a" * 33,
    ],
)
def test_index_page_rejects_invalid_prefix(bad):
    """허용하지 않는 접두 형식은 거부합니다."""
    page = web_app.IndexPage(UI_DIR, list(web_app.CORE_SCRIPTS), list(web_app.CORE_STYLES))
    with pytest.raises(ValueError):
        page(bad)
    with pytest.raises(ValueError):
        guide_page.render("# 안내", PROGRAM_NAME, bad)


def test_guide_page_prefix_handling():
    """안내 문서는 접두가 없으면 같고, 접두가 있으면 머리 자산·위쪽 링크·내부 절대 링크에만 붙습니다."""
    md = (
        "# API 안내\n\n"
        "개요 [내부](#s1) [문서](/api/openapi.json) [바깥](https://example.com/a) [상대프로토콜](//cdn.example/x)\n\n"
        "## 첫 절\n\n본문입니다.\n"
    )
    default_html = guide_page.render(md, PROGRAM_NAME)
    empty_html = guide_page.render(md, PROGRAM_NAME, "")
    assert default_html == empty_html
    assert 'href="/static/style.css"' in empty_html
    assert 'src="/static/theme.js"' in empty_html
    assert 'href="/api/guide?format=md"' in empty_html
    assert 'href="/api/openapi.json"' in empty_html
    assert 'href="/"' in empty_html

    prefixed = guide_page.render(md, PROGRAM_NAME, "/p/chzzk")
    assert 'href="/p/chzzk/static/style.css"' in prefixed
    assert 'src="/p/chzzk/static/theme.js"' in prefixed
    assert 'class="brand" href="/p/chzzk/"' in prefixed
    assert 'href="/p/chzzk/api/guide?format=md"' in prefixed
    assert 'href="/p/chzzk/api/openapi.json"' in prefixed
    assert '>화면으로</a>' in prefixed and 'href="/p/chzzk/">화면으로</a>' in prefixed
    assert 'href="#s1"' in prefixed
    assert 'href="https://example.com/a"' in prefixed
    assert 'href="//cdn.example/x"' in prefixed


def test_attached_app_injects_prefix_from_signed_identity(rig):  # noqa: F811
    """허브에 물린 플랫폼 앱은 서명된 신원의 접두를 화면 문서에 심습니다."""
    first = rig.send("GET", "/")
    assert first.status_code == 200
    body = first.text
    assert '<meta id="lr-prefix" name="lr-prefix" content="/p/chzzk">' in body
    assert 'href="/p/chzzk/static/style.css"' in body
    assert 'src="/p/chzzk/static/boot.js"' in body
    assert 'src="/p/chzzk/static/app.js"' in body
    assert '<meta id="lr-scripts" name="lr-scripts" content="/static/views/channels.js ' in body
    assert 'href="/setup"' in body

    # 다른 접두의 신원은 관문이 받지 않는다: 화면에 남의 접두가 심길 길이 없다
    second = rig.send("GET", "/", identity=rig.hub.identity(prefix="/p/sample_1"))
    assert second.status_code == 403 and "sample_1" not in second.text


def test_shared_index_page_accepts_a_filename_and_loads_guide_on_render(tmp_path):
    shutil.copy(UI_DIR / "boot.js", tmp_path)
    shutil.copy(UI_DIR / "index.html", tmp_path / "other.html")
    code = """
import sys
from pathlib import Path
from live_recorder.web.page import IndexPage

assert 'live_recorder.web.guide_page' not in sys.modules
page = IndexPage(Path(sys.argv[1]), [], [], filename='other.html')
assert 'live_recorder.web.guide_page' not in sys.modules
assert page().status_code == 200
assert 'live_recorder.web.guide_page' in sys.modules
"""
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
