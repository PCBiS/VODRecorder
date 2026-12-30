"""한 요청의 분석 작업도 주소마다 플랫폼 자격과 요청 창구를 쓴다."""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from live_recorder.core.gate import EXTRA, FRONT, Gate as RequestGate
from live_recorder.downloads import manager


URLS = [
    "https://chzzk.naver.com/video/1",
    "https://ci.me/vod/2",
    "https://ci.me/vod/3",
    "https://www.youtube.com/watch?v=aaaaaaaaaaa",
    "https://chzzk.naver.com/video/4",
]
PLATFORMS = dict(zip(URLS, ("chzzk", "cime", "cime", "youtube", "chzzk")))
WORKER = """
import json
import sys
from pathlib import Path

task = json.load(sys.stdin)
with Path(sys.argv[1]).open("a") as log:
    log.write(json.dumps(task) + "\\n")
items = [{"url": url, "qualities": [{"id": "best", "label": "Best"}]} for url in task["urls"]]
for row in items:
    if "/vod/2" in row["url"]:
        row["error_code"] = "rate_limited"
print(json.dumps({"event": "result", "data": {"items": items}}))
"""


def test_batch_isolates_each_address_and_stops_only_throttled_platform(tmp_path, monkeypatch):
    async def main():
        expected_platforms = ["chzzk", "cime", "youtube", "chzzk"]
        calls = []
        log = tmp_path / "tasks"
        class Gate:
            def __init__(self, platform):
                self.platform = platform

            @asynccontextmanager
            async def slot(self, rank, min_gap=0):
                assert rank == EXTRA
                assert min_gap == (5 if self.platform == "youtube" else 0)
                calls.append(("enter", self.platform))
                yield SimpleNamespace(blocked=lambda: calls.append(("blocked", self.platform)))
                calls.append(("exit", self.platform))

        dl = manager.ReplayManager(
            tmp_path / "state", tmp_path / "download",
            worker_command=[sys.executable, "-c", WORKER, str(log)],
            request_gate=Gate,
            task_extras=lambda platform: {"cookies": platform + "-fixture",
                                          "api_base": "https://api.example" if platform == "chzzk" else None},
        )
        fake_kinds = {url: SimpleNamespace(platform=platform, handler=f"handler.{platform}",
                                           context=lambda owner=platform: {"platform": owner},
                                           analysis_gap=5 if platform == "youtube" else 0)
                      for url, platform in PLATFORMS.items()}
        monkeypatch.setattr(dl, "_active_kind_of", fake_kinds.get)

        class Kind:
            def message(self, code, default):
                return default

        monkeypatch.setattr(manager.api, "parse_any", lambda url: (
            {"url": url, "platform": PLATFORMS[url], "kind": "video", "video_id": url[-1]}, Kind()))
        try:
            data = {"id": "a" * 32, "status": "queued", "_urls": URLS, "updated_at": manager.now()}
            dl._save("analysis", manager.OWNER, data)
            loop = asyncio.create_task(dl._loop("analysis"))
            dl.tasks.append(loop)
            async with asyncio.timeout(8):
                while (result := dl.get_analysis(manager.OWNER, data["id"]))["status"] in {"queued", "running"}:
                    await asyncio.sleep(.01)
            assert result["status"] == "completed"
            assert [item["url"] for item in result["items"]] == URLS
            assert [item["error_code"] for item in result["items"]] == [None, "rate_limited", "rate_limited", None, None]
            tasks = [json.loads(line) for line in log.read_text().splitlines()]
            assert [task["urls"] for task in tasks] == [[url] for url in (URLS[0], URLS[1], URLS[3], URLS[4])]
            for task, platform in zip(tasks, expected_platforms, strict=True):
                url, = task["urls"]
                assert task["cookies"] == platform + "-fixture"
                assert task["api_base"] == ("https://api.example" if platform == "chzzk" else None)
                assert task["handlers"] == {url: f"handler.{platform}"}
                assert task["contexts"] == {url: {"platform": platform}}
            assert calls == [
                ("enter", "chzzk"), ("exit", "chzzk"),
                ("enter", "cime"), ("blocked", "cime"), ("exit", "cime"),
                ("enter", "youtube"), ("exit", "youtube"),
                ("enter", "chzzk"), ("exit", "chzzk"),
            ]
        finally:
            await dl.close()

    asyncio.run(main())


def test_front_waiter_runs_before_next_url(tmp_path, monkeypatch):
    async def main():
        gate = RequestGate("batch-test", lambda: 0)
        dl = manager.ReplayManager(tmp_path / "state", tmp_path / "download", request_gate=lambda pid: gate)
        monkeypatch.setattr(dl, "_active_kind_of", lambda url: SimpleNamespace(platform="chzzk", analysis_gap=0))
        order = []
        front = None

        async def reconnect():
            async with gate.slot(FRONT):
                order.append("front")

        async def operation(kind, owner, data, work):
            nonlocal front
            url = data["_url"]
            order.append(url)
            if front is None:
                front = asyncio.create_task(reconnect())
                await asyncio.sleep(0)
                assert not front.done()
            return {"items": [{"url": url}]}

        monkeypatch.setattr(dl, "_operation", operation)
        data = {"id": "b" * 32, "status": "running", "_urls": [URLS[0], URLS[-1]]}
        dl._save("analysis", manager.OWNER, data)
        try:
            await dl._analyze_batch(manager.OWNER, data, tmp_path)
            await front
            assert order == [URLS[0], "front", URLS[-1]]
        finally:
            await dl.close()

    asyncio.run(main())


def test_batch_uses_one_timeout_and_releases_gate(tmp_path, monkeypatch):
    async def main():
        gate = RequestGate("timeout-test", lambda: 0)
        dl = manager.ReplayManager(tmp_path / "state", tmp_path / "download", analysis_timeout=.30,
                                   request_gate=lambda pid: gate)
        monkeypatch.setattr(dl, "_active_kind_of", lambda url: SimpleNamespace(platform="chzzk", analysis_gap=0))
        data = {"id": "c" * 32, "status": "running", "_urls": [URLS[0], URLS[-1]]}
        dl._save("analysis", manager.OWNER, data)
        started = []

        async def operation(kind, owner, task, work):
            url = task["_url"]
            started.append(url)
            await asyncio.sleep(.18)
            return {"items": [{"url": url}]}

        monkeypatch.setattr(dl, "_operation", operation)
        try:
            with pytest.raises(ValueError, match="worker_timeout"):
                await dl._analyze_batch(manager.OWNER, data, tmp_path)
            assert started == data["_urls"]
            async with asyncio.timeout(1):
                async with gate.slot(FRONT):
                    assert gate.sent == 2
        finally:
            await dl.close()

    asyncio.run(main())
