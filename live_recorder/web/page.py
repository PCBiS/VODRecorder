"""플랫폼과 허브가 함께 쓰는 화면 문서 조립."""

from __future__ import annotations

import html
import re
from pathlib import Path

from fastapi.responses import HTMLResponse, Response

from .. import NAME_SLOT, PROGRAM_NAME
from .shell import hub_root_paths, is_hub_root

SLOT = re.compile(r"<!-- lr-slot:([a-z0-9-]+) -->\n?")
# 문서의 한 부분을 어느 화면에 둘지 적는다: 역할 없는 실행(all), 허브에 물린 플랫폼(attached). 허브 문서는 이름으로 가져다 쓴다
PART = re.compile(r"<!-- lr-part:([a-z0-9-]+) ([a-z,]+) -->\n?(.*?)<!-- /lr-part -->\n?", re.DOTALL)
INCLUDE = re.compile(r" *<!-- lr-include:([a-z0-9-]+) -->\n?")


def render_slots(text: str, fragments: dict[str, str]) -> str:
    """켜진 확장의 HTML 조각을 자리에 넣는다(조각 안의 자리도 채운다). 빈 자리는 지운다."""
    for _ in range(4):
        new = SLOT.sub(lambda m: fragments.get(m.group(1), ""), text)
        if new == text:
            break
        text = new
    return text


def pick_parts(text: str, role: str) -> str:
    """그 화면에 둘 부분만 남기고 표시를 지운다."""
    return PART.sub(lambda m: m.group(3) if role in m.group(2).split(",") else "", text)


def include_parts(text: str, source: str) -> str:
    """허브 문서에 플랫폼 문서의 부분을 넣는다. 없는 이름은 KeyError다."""
    parts = {m.group(1): m.group(3) for m in PART.finditer(source)}
    return INCLUDE.sub(lambda m: parts[m.group(1)], text)


class IndexPage:
    """화면 문서. 불러올 스크립트·스타일 목록과 접두를 meta에 넣고, 켜진 확장의 조각을 자리에 넣어 내려 준다."""

    _HTML_TAG = re.compile(r"<!--.*?-->|<[a-zA-Z][^>]*>", re.DOTALL)
    _ATTR_VALUE = re.compile(r'(\s(?:href|src|action)=["\'])(/(?!/))([^"\']*)', re.IGNORECASE)

    def __init__(self, ui_dir: Path, scripts: list[str], styles: list[str], fragments: dict[str, str] | None = None,
                 *, filename: str = "index.html", role: str = "all"):
        self.filename, self.role = filename, role
        self.ui_dir = ui_dir
        self.scripts, self.styles = scripts, styles
        self.fragments = fragments or {}
        # 허브 뿌리 목록은 boot.js 한 곳에서만 읽는다
        self._hub_root = hub_root_paths(ui_dir)

    def _is_hub_path(self, path: str) -> bool:
        return path.startswith("/#") or is_hub_root(path, self._hub_root)   # `/#…`는 허브 화면의 자리다

    def _apply_prefix(self, text: str, escaped_prefix: str) -> str:
        def rewrite_attr(m: re.Match[str]) -> str:
            path = m.group(2) + m.group(3)
            if self._is_hub_path(path):
                return m.group(0)
            return f"{m.group(1)}{escaped_prefix}{path}"

        def rewrite_tag(m: re.Match[str]) -> str:
            token = m.group(0)
            if token.startswith("<!--"):
                return token
            return self._ATTR_VALUE.sub(rewrite_attr, token)

        return self._HTML_TAG.sub(rewrite_tag, text)

    def __call__(self, prefix: str = "") -> Response:
        from . import guide_page

        guide_page.check_prefix(prefix)
        escaped_prefix = html.escape(prefix)
        text = (self.ui_dir / self.filename).read_text(encoding="utf-8")
        if INCLUDE.search(text):
            text = include_parts(text, (self.ui_dir / "index.html").read_text(encoding="utf-8"))
        text = render_slots(pick_parts(text, self.role), self.fragments)
        text = text.replace(NAME_SLOT, html.escape(PROGRAM_NAME))
        # lr-scripts·lr-styles는 뿌리 기준 그대로 두고, 불러오는 스크립트가 도우미로 접두를 붙인다
        for name, value in (("lr-scripts", " ".join(self.scripts)), ("lr-styles", " ".join(self.styles)),
                            ("lr-prefix", prefix)):
            start = text.index(f'<meta id="{name}" name="{name}" content="')
            end = text.index('">', start)
            text = text[:start] + f'<meta id="{name}" name="{name}" content="{html.escape(value)}' + text[end:]
        if prefix:
            text = self._apply_prefix(text, escaped_prefix)
        return HTMLResponse(text)
