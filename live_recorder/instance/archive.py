"""관문을 붙인 플랫폼의 아카이브 목록."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Collection, Mapping

from ..archive_scan import scan
from ..core import link
from ..core.link_http import MAX_BODY, Refused
from .file_change import FileChanges
from .state_link import StateClient


def page(owner: FileChanges, query: dict[str, Any], metadata: dict[Path, tuple[str, str]],
         active: bool, channel_dirs: Collection[str] = (), downloads: Mapping[str, str] = MappingProxyType({})) -> dict[str, Any]:
    """channel_dirs는 채널 저장 폴더(`<플랫폼>/<폴더>`), downloads는 받은 파일의 경로별 채널 저장 폴더다."""
    def folder(path: str, kind: str) -> str:
        parent = str(Path(path).parent)
        if parent in channel_dirs or (kind in ("recording", "merge") and len(Path(path).parts) == 3):
            return parent
        return downloads.get(path, "")

    items: list[dict[str, Any]] = []
    cursor = None
    remaining = MAX_BODY - 32_768  # 다음 쪽의 경로와 바깥 필드
    with closing(scan(owner.fm, owner.owner(), prefix=Path(owner.platform),
                      after=query.get("cursor", ""), metadata=metadata)) as rows:
        for item in rows:
            item["folder"] = folder(item["path"], item["kind"])
            remaining -= len(json.dumps(item, ensure_ascii=False).encode()) + 2
            if len(items) >= min(query["limit"], link.MAX_ITEMS) or remaining < 0:
                cursor = items[-1]["path"]
                break
            items.append(item)
    return link.ARCHIVE_PAGE.build(items=items, cursor=cursor, recording="yes" if active else "no")


def attach(client: StateClient, owner: FileChanges) -> None:
    def handle(platform: str, query: dict[str, Any]) -> dict[str, Any]:
        store = owner.store
        if store is None:
            raise Refused(503, "not_ready")
        active = bool(store.open_sessions() or store.unfinalized_sessions())
        if owner.root.is_dir() and not (owner.root / platform).exists():   # 아직 녹화한 적이 없는 플랫폼
            return link.ARCHIVE_PAGE.build(items=[], cursor=None, recording="yes" if active else "no")
        records = store.archive_records(platform)
        root = Path(owner.owner().path)

        def inside(path: Path | str) -> str:
            """녹화 루트 기준의 경로. 그 플랫폼의 폴더 밖이면 빈 글자다."""
            return str(Path(platform) / Path(path).relative_to(root)) if Path(path).is_relative_to(root) else ""

        # 채널 저장 폴더는 플랫폼 폴더 바로 아래의 것만 쓴다. 더 깊거나 얕으면 옮길 곳을 정하지 않는다
        dirs = {ch.channel_id: where for ch in store.list_channels()
                if ch.platform == platform and len(Path(where := inside(ch.output_dir)).parts) == 2}
        downloads: dict[str, str] = {}
        host = client.extensions
        if host is not None:
            for ext in host.active:
                for path, (channel, name) in ext.archive_downloads(host.ctx(ext)).items():
                    records.setdefault(path, ("download", name))
                    downloads[inside(path)] = dirs.get(channel, "")
        return page(owner, query, records, active, set(dirs.values()), downloads)

    client.web_endpoint().register(link.ARCHIVE_QUERY.name, handle)
