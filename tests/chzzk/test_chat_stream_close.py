"""끊긴 채팅 내려받기는 곧바로 연 파일을 닫는다. 가비지 수집을 끄고 앱 경로로 본다."""

import gzip
import hashlib
import json
import os
from urllib.parse import quote

import pytest

from asgi_probe import drive, hold_after_start, no_gc, track_fdopen
from live_recorder.platforms.chzzk.chat import export
from test_chat_integration import chat_dirs, chat_site  # noqa: F401

WHICH = ["download", "export"]


@pytest.fixture
def chat(chat_site, chat_dirs, monkeypatch):  # noqa: F811
    """여러 조각이 되는 기록 하나와 그 내보내기 목록을 둔다. (site, which → (요청, 받을 내용))"""
    root = chat_dirs[1]
    path = next(root.glob("*/*_live.jsonl"))
    path.write_text("".join(json.dumps({"n": i, "pad": os.urandom(400).hex()}) + "\n" for i in range(3000)))
    raw = path.read_bytes()
    name = path.relative_to(root).as_posix()
    entries = [(name, len(raw))]
    packed = b"".join(block for _, block in export.chunks(root, entries, "live", "99999999"))
    item = dict(id="probe", path="probe.chat.jsonl.gz", video="v", bytes=len(packed),
                sha256=hashlib.sha256(packed).hexdigest())

    def manifest(db, ctx):
        ctx.chat.exports = {"probe": (item, entries, "live", "99999999", "")}
        return dict(files=[item], pending=0)

    monkeypatch.setattr(export, "manifest", manifest)
    assert chat_site.client.get("/api/chat/exports").status_code == 200
    requests = {"download": ({"path": "/api/chat/download", "query": "broadcast=" + quote(name)}, raw),
                "export": ({"path": "/api/chat/exports/probe"}, packed)}
    return chat_site, requests


@pytest.mark.parametrize("which", WHICH)
@pytest.mark.parametrize("mode", ["mid", "early", "unstarted", "done"])
def test_chat_download_closes_file(chat, monkeypatch, which, mode):
    site, requests = chat
    request, expected = requests[which]
    request = dict(request)
    opened = track_fdopen(monkeypatch)
    target = request.pop("path")
    unstarted = mode == "unstarted"
    if unstarted:
        hold_after_start(monkeypatch)
    with no_gc():
        r = drive(site, "GET", target, mode="early" if unstarted else mode, after=lambda: [f.closed for f in opened], **request)
    if which == "download" or mode in ("mid", "done"):
        assert r["after"], "파일을 열지 않았다"  # 내보내기는 본문을 만들기 전에 끊기면 연 것이 없다
    assert all(r["after"]), r["after"]
    if mode == "done":
        assert r["status"] == 200 and r["body"] == expected
        if which == "export":
            assert gzip.decompress(r["body"])
            assert r["headers"]["content-type"] == "application/gzip" and r["headers"]["cache-control"] == "no-store"
            assert r["headers"]["content-length"] == str(len(expected))
        else:
            assert r["headers"]["content-type"] == "application/octet-stream"
            assert r["headers"]["content-disposition"] == 'attachment; filename="chat.jsonl"'


@pytest.mark.parametrize("which", WHICH)
def test_chat_download_cleanup_error(chat, monkeypatch, which):
    """닫는 중에 실패해도 연 파일은 닫는다."""
    site, requests = chat
    request = dict(requests[which][0])
    opened = track_fdopen(monkeypatch)
    if which == "download":
        tracked = os.fdopen

        def fdopen(*args, **kwargs):
            file = tracked(*args, **kwargs)
            real = file.__class__

            class Failing(real):
                def close(self):
                    first = not self.closed
                    super().close()
                    if first:
                        raise OSError("close failed")

            return Failing(file.detach())

        made = []
        monkeypatch.setattr(os, "fdopen", lambda *a, **k: made.append(fdopen(*a, **k)) or made[-1])
        opened = made
    else:
        real_download = export.download

        def download(root, plan):
            try:
                yield from real_download(root, plan)
            finally:
                raise OSError("close failed")

        monkeypatch.setattr(export, "download", download)
    target = request.pop("path")
    with no_gc():
        with pytest.raises(OSError, match="close failed"):
            drive(site, "GET", target, mode="mid", **request)
        assert opened and all(f.closed for f in opened)
