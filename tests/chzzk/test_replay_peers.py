"""다른 플랫폼과 저장 공간을 나눠 쓰는 다운로드. 가짜 서버에서 끝까지 받는다."""

import asyncio
import time

import pytest

from live_recorder.downloads import admission, resume
from live_recorder.downloads import media as vod
from live_recorder.downloads.manager import RESUME_WAIT_OTHERS
from live_recorder.instance.peers import HubPeers

from conftest import REPLAY_EXTENSIONS
from replay_fake import FakeVod
from test_replay import DASH, FAST, analyze, enqueue, job, replay_dir, vod_media, wait_job  # noqa: F401 (vod_media는 준비물)
from test_replay_pause import FILE_Q, _blocks, _range_setup, logs, pause, ranges_len
from test_web import Web

GIB = 1024**3
FLOOR = 10**15  # 실제 저장소의 여유보다 크다


class Link:
    """허브 없이 답만 흉내 낸다. 알린 양이 바뀔 때마다 적는다."""

    def __init__(self):
        self.reply = {"others_recording": "no", "others_reserved_bytes": 0, "platform_count": 2}
        self.ok = True
        self.gate = None
        self.announced = []
        self.trail = []
        self.peers = HubPeers(self.sync, lambda: self.trail.append(self.peers.reserved()))
        self.tell()

    def tell(self, **over):
        self.reply.update(over)
        self.peers.accept(self.reply)

    async def sync(self):
        self.announced.append(self.peers.reserved())
        while self.gate is not None and not self.gate():
            await asyncio.sleep(0.02)
        if self.ok:
            self.peers.accept(self.reply)
        return self.ok


@pytest.fixture
def site(tmp_path, server, tools, vod_media):  # noqa: F811
    fake = FakeVod(server, vod_media)
    hub = Link()
    free = {"bytes": 100 * GIB}
    w = Web(tmp_path, server, tools, extensions=REPLAY_EXTENSIONS, disk_free=lambda path: free["bytes"])
    w.app.state.engine.peers = hub.peers
    with w:
        w.fake, w.hub, w.free = fake, hub, free
        w.login()
        w.call("PATCH", "/api/settings", json={"replay_min_free_bytes": GIB, "replay_connections": 2})
        yield w


def add(w, url=DASH, quality=FILE_Q, key="peers-key-0001"):
    a = analyze(w, [url])
    return enqueue(w, a, [{"url": url, "quality": quality or a["items"][0]["qualities"][0]["id"]}], key=key)[0]["id"]


def test_the_whole_budget_is_announced_before_allocating_and_released_after(site):
    ident = add(site)
    done = wait_job(site, ident)
    assert done["status"] == "completed", done
    assert (replay_dir(site) / done["filename"]).read_bytes() == site.fake.file_bytes
    assert site.hub.announced == [99 * GIB]  # 여유에서 최소 여유를 뺀 전체
    assert any("미리 잡았습니다" in m for m in logs(site, ident))
    # 답을 받은 뒤 예산을 정하고, 잡은 뒤에는 0으로 낮춘다
    assert site.hub.trail[-1] == 0 and site.hub.peers.reserved() == 0


def test_nothing_is_received_until_the_answer_and_no_allocation_without_it(site):
    opened = {"ok": False}
    site.hub.gate = lambda: opened["ok"]
    site.hub.ok = False
    ident = add(site)
    site.wait(lambda: site.hub.announced, what="예약 알림")
    time.sleep(0.5)
    assert job(site, ident)["status"] != "completed" and ranges_len(site.fake.ranges) == 0
    opened["ok"] = True
    done = wait_job(site, ident)
    assert done["status"] == "completed"
    assert not any("미리 잡" in m for m in logs(site, ident)) and site.hub.peers.reserved() == 0


def test_the_answer_with_another_reservation_makes_the_job_wait(site):
    """알린 사이 다른 플랫폼이 먼저 잡겠다고 했다. 잡지 않고 기다리다 그 양이 풀리면 받는다."""
    site.hub.gate = lambda: site.hub.reply.update(others_reserved_bytes=99 * GIB) or True
    ident = add(site)
    held = site.wait(lambda: (j := job(site, ident))["status"] == "paused" and j, what="공간 대기")
    assert held["pause_reason"] == "space" and held["prealloc_need"] == len(site.fake.file_bytes)
    assert ranges_len(site.fake.ranges) == 0 and site.hub.peers.reserved() == 0
    site.hub.gate = None
    site.on_loop(lambda: site.hub.tell(others_reserved_bytes=0))
    assert wait_job(site, ident)["status"] == "completed"


def test_a_running_job_is_not_stopped_by_what_others_announce(site):
    site.fake.delay = 0.3
    ident = add(site)
    site.wait(lambda: job(site, ident).get("downloaded_bytes"), what="받은 양")
    assert any("미리 잡았습니다" in m for m in logs(site, ident))
    site.on_loop(lambda: site.hub.tell(others_reserved_bytes=200 * GIB))
    for _ in range(12):  # 감시가 여러 번 돈다
        assert site.hub.peers.reserved() == 0  # 이미 잡은 파일은 더 쓸 양이 없다
        assert site.client.get("/api/replay/status").json()["admission"]["open"] is True
        time.sleep(0.1)
    assert job(site, ident)["status"] not in ("completed", "paused")
    site.fake.delay = 0
    done = wait_job(site, ident)
    assert done["status"] == "completed" and not any("일시정지했습니다" in m for m in logs(site, ident))


def test_a_new_job_does_not_start_on_space_others_announced(site):
    site.on_loop(lambda: site.hub.tell(others_reserved_bytes=200 * GIB))
    ident = add(site)
    time.sleep(1.5)
    assert job(site, ident)["status"] == "queued" and site.hub.announced == [] and ranges_len(site.fake.ranges) == 0
    assert site.client.get("/api/replay/status").json()["admission"]["reason"] == "space"
    site.on_loop(lambda: site.hub.tell(others_reserved_bytes=0))
    assert wait_job(site, ident)["status"] == "completed"


def test_the_receiver_measures_the_space_again_after_allocating(site):
    """관리자가 잰 값은 넉넉한데 저장소의 여유가 최소보다 적다: 잡은 것을 놓고 기다린다."""
    site.call("PATCH", "/api/settings", json={"replay_min_free_bytes": FLOOR})
    site.free["bytes"] = 2 * FLOOR
    ident = add(site)
    site.wait(lambda: any("여유 공간이 모자랍니다" in m for m in logs(site, ident)), what="다시 잰 뒤의 대기")
    site.free["bytes"] = 0
    held = site.wait(lambda: (j := job(site, ident))["status"] == "paused" and j, what="공간 대기")
    assert held["pause_reason"] == "space" and ranges_len(site.fake.ranges) == 0
    assert not any("미리 잡았습니다" in m for m in logs(site, ident)) and site.hub.peers.reserved() == 0


@pytest.mark.parametrize("how", ["pause", "cancel", "fail"])
def test_every_way_out_releases_the_announcement(site, how):
    if how == "fail":
        site.fake.media_status = 403
    # 답을 준 뒤 수신 프로세스가 아직 잡지 못한 동안 알린 양이 남아 있다
    site.fake.delay = 0.3
    ident = add(site)
    if how == "fail":
        assert wait_job(site, ident)["status"] == "failed"
    else:
        site.wait(lambda: site.hub.announced, what="예약 알림")
        if how == "pause":
            pause(site, ident)
            site.wait(lambda: job(site, ident)["status"] == "paused", what="일시정지")
        else:
            assert site.call("POST", f"/api/replay/jobs/{ident}/cancel").status_code == 200
            site.wait(lambda: job(site, ident)["status"] == "cancelled", what="취소")
    assert site.hub.announced and site.hub.peers.reserved() == 0


def test_segmented_downloads_announce_what_is_left(site):
    site.fake.delay = 0.1
    ident = add(site, FAST, None)
    site.wait(lambda: "size_estimate" in job(site, ident) and job(site, ident)["size_estimate"], what="크기 추정")
    left = site.wait(lambda: site.hub.peers.reserved(), what="남은 양")
    assert 0 < left <= 2 * job(site, ident)["size_estimate"] + 1
    site.fake.delay = 0
    assert wait_job(site, ident)["status"] == "completed" and site.hub.peers.reserved() == 0


def test_a_sparse_download_announces_what_is_left(site):
    site.call("PATCH", "/api/settings", json={"replay_preallocate": False})
    site.fake.delay = 0.3
    ident = add(site)
    left = site.wait(lambda: site.hub.peers.reserved(), what="남은 양")
    assert site.hub.announced == [] and 0 < left < len(site.fake.file_bytes)
    site.fake.delay = 0
    assert wait_job(site, ident)["status"] == "completed" and site.hub.peers.reserved() == 0


def test_without_the_hub_downloads_go_on_with_a_smaller_share(site):
    site.on_loop(lambda: setattr(site.hub.peers, "_answered", site.hub.peers._answered - 31))
    size = len(site.fake.file_bytes)
    site.free["bytes"] = GIB + size  # 절반만 제 몫이다. 미리 잡지 않으므로 받기는 한다
    ident = add(site)
    done = wait_job(site, ident)
    assert done["status"] == "completed" and site.hub.announced == []
    assert not any("미리 잡" in m for m in logs(site, ident))
    extras = site.app.state.extensions.contexts["downloads"].service._extras()
    assert extras["connections"] == 1
    site.on_loop(site.hub.tell)
    assert site.app.state.extensions.contexts["downloads"].service._extras()["connections"] == 2


def test_downloads_wait_while_another_platform_records(site):
    site.call("PATCH", "/api/settings", json={"replay_pause_while_recording": True})
    site.fake.delay = 0.3
    ident = add(site)
    site.wait(lambda: site.fake.ranges, what="받기 시작")
    site.on_loop(lambda: site.hub.tell(others_recording="yes"))
    held = site.wait(lambda: (j := job(site, ident))["status"] == "paused" and j, what="녹화 중 멈춤")
    assert held["pause_reason"] == "recording"
    assert any(f"일시정지했습니다({admission.OTHERS_LABEL})" in m for m in logs(site, ident))
    gate = site.client.get("/api/replay/status").json()["admission"]
    assert gate["others_recording"] is True and gate["reason_label"] == admission.OTHERS_LABEL
    pause(site, ident)
    r = site.call("POST", f"/api/replay/jobs/{ident}/resume")
    assert r.json()["notice"] == RESUME_WAIT_OTHERS
    site.fake.delay = 0
    site.on_loop(lambda: site.hub.tell(others_recording="no"))
    assert wait_job(site, ident)["status"] == "completed"


# ---- 잡은 직후 다시 재기 ----

def test_space_taken_by_others_after_the_budget_releases_a_fresh_file(server, vod_media, tmp_path, monkeypatch):  # noqa: F811
    fake, url, out = _range_setup(server, vod_media, tmp_path, monkeypatch, budget=10**12)
    total = len(fake.file_bytes)
    monkeypatch.setattr(vod, "SPACE_FLOOR", 1000)
    monkeypatch.setattr(vod, "_free", lambda fd: 999)
    events = []
    with pytest.raises(vod.ReplayFailure) as e:
        vod.RangeDownloader(url, str(out), 2, variant_id="q", on_event=lambda n, **d: events.append((n, d))).run()
    assert e.value.code == "space_wait" and events == [("space", {"mode": "file", "estimate": total, "need": total})]
    assert not out.exists() and ranges_len(fake.ranges) == 0 and vod.SPACE_BUDGET == 10**12
    monkeypatch.setattr(vod, "_free", lambda fd: 1000)  # 최소 여유와 같으면 받는다
    vod.RangeDownloader(url, str(out), 2, variant_id="q").run()
    assert out.read_bytes() == fake.file_bytes


def test_releasing_on_resume_keeps_the_received_data(server, vod_media, tmp_path, monkeypatch):  # noqa: F811
    fake, url, out = _range_setup(server, vod_media, tmp_path, monkeypatch, prealloc=False)

    def stop_after(amount, total):
        if amount > 300_000:
            raise RuntimeError("멈춤")

    fake.delay = 0.1
    first = vod.RangeDownloader(url, str(out), 2, variant_id="q", on_bytes=stop_after)
    first.part = first.MIN_PART
    with pytest.raises(Exception):
        first.run()
    fake.delay = 0
    done, have = resume.load(out.parent)["done"], _blocks(out)
    monkeypatch.setattr(vod, "PREALLOCATE", True)
    monkeypatch.setattr(vod, "SPACE_FLOOR", 1000)
    monkeypatch.setattr(vod, "_free", lambda fd: 0)
    with pytest.raises(vod.ReplayFailure) as e:
        vod.RangeDownloader(url, str(out), 2, variant_id="q").run()
    assert e.value.code == "space_wait"
    assert have <= _blocks(out) + 2 * 1024**2 and _blocks(out) < len(fake.file_bytes)  # 잡은 것을 놓았다
    assert resume.load(out.parent)["done"] == done
    data = out.read_bytes()
    assert all(data[a:b] == fake.file_bytes[a:b] for a, b in done)
    monkeypatch.setattr(vod, "_free", lambda fd: 10**12)
    vod.RangeDownloader(url, str(out), 2, variant_id="q").run()
    assert out.read_bytes() == fake.file_bytes
