"""녹화 안에서 다시 확인한 방송 정보로 썸네일과 연령 제한을 갱신한다."""

import asyncio

import pytest

from conftest import CHANNEL, Harness, fast_timings
from live_recorder.core import gate as gate_mod
from live_recorder.core import store as st
from live_recorder.recording import engine as engine_mod
from live_recorder.recording.engine import ChannelWorker, RecResult


OLD_IMAGE = "https://example.com/old.jpg"
NEW_IMAGE = "https://example.com/new.jpg"
DETAIL_PATH = f"/api/service/v3/channels/{CHANNEL}/live-detail"


@pytest.mark.parametrize(
    ("phase", "initial_adult", "changes", "status", "expected"),
    [
        pytest.param("receiver", False, {"adult": True}, 200, (None, True), id="수신 종료 뒤 연령 제한 설정"),
        pytest.param("receiver", True, {"adult": False}, 200, (OLD_IMAGE, False), id="수신 종료 뒤 연령 제한 해제"),
        pytest.param("receiver", False, {"liveImageUrl": NEW_IMAGE}, 200, (NEW_IMAGE, False), id="수신 종료 뒤 주소 변경"),
        pytest.param("receiver", False, None, 400, (OLD_IMAGE, False), id="조회 실패 때 값 유지"),
        pytest.param("receiver", False, {"liveId": 1002, "adult": True}, 200, (OLD_IMAGE, False), id="다른 방송 무시"),
        pytest.param("receiver", False, {"status": "CLOSE", "adult": True}, 200, (OLD_IMAGE, False), id="방송 없음은 감시에 맡김"),
        pytest.param("metadata", False, {"liveImageUrl": NEW_IMAGE}, 200, (NEW_IMAGE, False), id="정보 채우기에서 주소 변경"),
        pytest.param("disk", False, {"adult": True}, 200, (None, True), id="공간 부족 뒤 연령 제한 설정"),
    ],
)
def test_recheck_inside_a_recording_updates_thumbnail_and_age_limit(tmp_path, server, tools, monkeypatch, phase, initial_adult, changes, status, expected):
    """가짜 서버에 감시 확인과 녹화 안 재확인만 나가고 두 번째 응답이 화면에 반영된다."""
    free = 0 if phase == "disk" else 100 * 1024**3

    def disk_free(_path):
        nonlocal free
        available = free
        free = 100 * 1024**3
        return available

    h = Harness(tmp_path, server, tools, timings=fast_timings(), disk_free=disk_free)
    h.add_channel()
    server.go_live(adult=initial_adult)
    _, initial = server.live_detail(CHANNEL)
    _, updated = server.live_detail(CHANNEL)
    initial["content"]["liveImageUrl"] = updated["content"]["liveImageUrl"] = OLD_IMAGE
    if phase == "metadata":
        initial["content"]["liveTitle"] = ""
    if changes is not None:
        updated["content"].update(changes)
    server.detail_queue[:] = [(200, initial), (status, updated if changes is not None else None)]

    first_recording = []
    completed = []
    record_broadcast = ChannelWorker.record_broadcast

    async def record_once(worker, *args, **kwargs):
        # 수신기 종료 시점을 고정해도 엔진의 방송 확인과 그 응답 처리 경로는 그대로 탄다
        if phase == "receiver" and not first_recording:
            first_recording.append((worker.engine.thumbnail(CHANNEL, st.RECORDING), server.count(DETAIL_PATH)))
            return RecResult("disconnected", got_data=True)
        return RecResult("shutdown")

    async def capture(worker, *args, **kwargs):
        await record_broadcast(worker, *args, **kwargs)
        # 방송이 끝났거나 바뀐 경우 감시가 다시 확인하기 전에 값을 본다
        completed.append((worker.engine.thumbnail(CHANNEL, st.RECORDING), server.count(DETAIL_PATH)))

    monkeypatch.setattr(ChannelWorker, "record_once", record_once)
    monkeypatch.setattr(ChannelWorker, "record_broadcast", capture)

    async def scenario():
        async with h:
            return await h.until(lambda: completed and completed[0], what="녹화 안 방송 확인 처리")

    actual, calls = asyncio.run(scenario())
    if phase == "receiver":
        assert first_recording == [((None, True) if initial_adult else (OLD_IMAGE, False), 1)]
    assert calls == 2
    assert actual == expected


def test_an_adult_broadcast_without_an_image_still_shows_the_age_limit(harness, server, monkeypatch):
    """처음 확인한 연령 제한 방송에 썸네일 주소가 없어도 연령 제한으로 표시한다."""
    harness.add_channel()
    server.go_live(adult=True)
    _, initial = server.live_detail(CHANNEL)
    del initial["content"]["liveImageUrl"]
    server.detail_queue[:] = [(200, initial)]
    snapshots = []

    async def record_once(worker, *args, **kwargs):
        snapshots.append((worker.engine.thumbnail(CHANNEL, st.RECORDING), server.count(DETAIL_PATH)))
        return RecResult("shutdown")

    monkeypatch.setattr(ChannelWorker, "record_once", record_once)

    async def scenario():
        async with harness:
            return await harness.until(lambda: snapshots and snapshots[0], what="주소 없는 연령 제한 방송 확인")

    thumbnail, calls = asyncio.run(scenario())
    assert calls == 1
    assert thumbnail == (None, True)


def look_harness(tmp_path, server, tools, answers, monkeypatch, *, record):
    """녹화 중 조회 시험: 첫 확인 뒤 녹화 하나(record)가 도는 동안 answers가 차례로 답한다. (채널 썸네일, 조회 수)를 본다."""
    h = Harness(tmp_path, server, tools, timings=fast_timings(live_look_interval=0.05, check_interval_override=60.0))
    h.add_channel()
    server.go_live()
    _, first = server.live_detail(CHANNEL)
    first["content"]["liveImageUrl"] = OLD_IMAGE
    queue = [(200, first)]
    for change in answers:
        body = {"code": 200, "content": {**first["content"], **change}} if change is not None else None
        queue.append((200 if change is not None else 400, body))
    server.detail_queue[:] = queue
    ranks = []
    check = ChannelWorker.check_live

    async def spy(worker, rank=gate_mod.FRONT):
        ranks.append(rank)
        if len(ranks) > len(queue):  # 준비한 답을 다 썼다
            await asyncio.sleep(3600)
        return await check(worker, rank)
    monkeypatch.setattr(ChannelWorker, "check_live", spy)
    monkeypatch.setattr(ChannelWorker, "record_once", record)
    return h, ranks


@pytest.mark.parametrize(("answers", "expected", "reasons"), [
    pytest.param([{"adult": True}], (None, True), ["adult_on"], id="연령 제한 설정"),
    pytest.param([{"adult": True}, {"adult": False}], (OLD_IMAGE, False), ["adult_on", "adult_off"], id="연령 제한 해제"),
    pytest.param([{"liveImageUrl": NEW_IMAGE, "liveTitle": "새 제목"}], (NEW_IMAGE, False), ["title"], id="주소와 제목 변경"),
    pytest.param([{"adult": True}, None], (None, True), ["adult_on"], id="조회 실패 때 값 유지"),
    pytest.param([{"liveId": 1002, "adult": True}], (OLD_IMAGE, False), [], id="다른 방송 무시"),
    pytest.param([{"status": "CLOSE", "adult": True}], (OLD_IMAGE, False), [], id="방송 없음 무시"),
])
def test_a_long_recording_follows_the_broadcast_info(tmp_path, server, tools, monkeypatch, answers, expected, reasons):
    """녹화가 끊기지 않아도 썸네일과 연령 제한이 따라간다. 조회는 감시 뒤에 서고 녹화는 그대로 이어진다."""
    done, starts = asyncio.Event(), []

    async def record(worker, *args, **kwargs):
        starts.append(worker)
        await done.wait()
        return RecResult("shutdown")
    h, ranks = look_harness(tmp_path, server, tools, answers, monkeypatch, record=record)
    logged = []
    info = engine_mod.log.info
    monkeypatch.setattr(engine_mod.log, "info", lambda msg, *a, extra=None, **k: (
        logged.append((msg % a if a else msg, extra or {})), info(msg, *a, extra=extra, **k)))

    async def scenario():
        async with h:
            await h.until(lambda: len(ranks) > len(answers) + 1, what="녹화 중 조회")
            seen = starts[0].engine.thumbnail(CHANNEL, st.RECORDING)
            assert len(starts) == 1 and starts[0].in_broadcast
            done.set()
            return seen

    assert asyncio.run(scenario()) == expected
    assert set(ranks[1:]) == {gate_mod.EXTRA}
    lines = [(text, extra) for text, extra in logged if extra.get("event") == "live_info_changed"]
    assert [extra["reason"] for _, extra in lines] == reasons and "새 제목" not in str(lines)


def test_an_error_while_following_does_not_stop_it_and_the_end_of_the_recording_does(tmp_path, server, tools, monkeypatch):
    """조회에서 예외가 나도 다음 차례에 다시 묻고, 녹화가 끝나면 더 묻지 않는다."""
    done, looks = asyncio.Event(), []

    async def record(worker, *args, **kwargs):
        await done.wait()
        return RecResult("user_stop")
    h, ranks = look_harness(tmp_path, server, tools, [], monkeypatch, record=record)

    async def broken(worker, rank=gate_mod.FRONT):
        if rank == gate_mod.EXTRA:
            looks.append(rank)
            raise RuntimeError("조회 고장")
        return await first(worker, rank)
    first = ChannelWorker.check_live
    monkeypatch.setattr(ChannelWorker, "check_live", broken)

    async def scenario():
        async with h:
            await h.until(lambda: len(looks) >= 3, what="예외 뒤 다시 조회")
            done.set()
            await h.until(lambda: not any(t.get_name() == "live-look" for t in asyncio.all_tasks()), what="조회 끝")
            count = len(looks)
            await asyncio.sleep(0.3)
            assert len(looks) == count

    asyncio.run(scenario())
