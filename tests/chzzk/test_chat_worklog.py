"""채팅 작업기의 사건 기록: 수신을 막지 않는 쓰기, 정해진 값만 남기기, 녹화기의 로그 묶음."""
import asyncio
import errno
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from chat_worker import __main__ as worker_main, chzzk, fleet as fleet_mod, protocol, storage, worklog
from chat_worker.archive import Broadcast
from datetime import UTC, datetime
from live_recorder.logmask import Masker
from live_recorder.platforms.chzzk.chat import extension, workerlog
from live_recorder.platforms.chzzk.chat.control import Control

A, B = "a" * 32, "b" * 32
SHOW = Broadcast("room", "123", "2026-12-15 05:00:00", "비밀 제목", "live", datetime.now(UTC))


@pytest.fixture
def log(monkeypatch):
    now = [1000.0]
    made = worklog.Worklog(clock=lambda: now[0])
    made.now = now
    for module in (worker_main, fleet_mod, storage):
        monkeypatch.setattr(module, "LOG", made)
    return made


def lines(root):
    return [json.loads(x) for f in sorted((root / worklog.FOLDER).glob("*.jsonl")) for x in f.read_text().splitlines()]


def events(log):
    return [{k: v for k, v in r.items() if k not in ("ts", "run")} for r in log.rows]


def test_file_and_expiry(tmp_path, log, monkeypatch):
    folder = tmp_path / worklog.FOLDER
    folder.mkdir()
    days = [f"worker-202612{d:02}.jsonl" for d in range(10, 21)]
    for name in [*days, "notes.txt"]:
        (folder / name).write_text("")

    class Day(datetime):
        value = datetime(2026, 12, 20, 23, 59, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.value

    monkeypatch.setattr(worklog, "datetime", Day)
    log.note("worker_start", release="0.5.0", links=2)
    asyncio.run(log.flush(tmp_path))
    assert sorted(p.name for p in folder.iterdir()) == ["notes.txt", *days[4:]]  # 7일치
    Day.value = datetime(2026, 12, 21, tzinfo=UTC)
    log.note("worker_stop")
    asyncio.run(log.flush(tmp_path))
    assert [r["event"] for r in lines(tmp_path)] == ["worker_start", "worker_stop"]
    made = folder / "worker-20261221.jsonl"
    assert made.stat().st_mode & 0o777 == 0o600 and not (folder / days[4]).exists()


def test_link_is_refused(tmp_path, log):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / worklog.FOLDER).symlink_to(tmp_path / "elsewhere")
    log.note("worker_stop")
    asyncio.run(log.flush(tmp_path))
    assert log.failed == 1 and not list((tmp_path / "elsewhere").iterdir())
    with pytest.raises(OSError):
        workerlog.tail(tmp_path)


def test_failed_write_rests_and_is_counted(tmp_path, log, monkeypatch):
    calls = []

    def full(root, rows):
        calls.append(len(rows))
        raise OSError(errno.ENOSPC, "no space")

    real = log.write
    monkeypatch.setattr(log, "write", full)
    for _ in range(3):
        log.note("loop_stall", seconds=6)
        asyncio.run(log.flush(tmp_path))
        log.now[0] += 25
    assert calls == [1] and log.counters() == dict(dropped=1, failed=1)
    monkeypatch.setattr(log, "write", real)
    log.now[0] += 60
    asyncio.run(log.flush(tmp_path))
    told = lines(tmp_path)
    assert [r["event"] for r in told] == ["loop_stall", "loop_stall", "log_dropped"]
    assert told[-1]["count"] == 1 and told[-1]["failed"] == 1


def test_short_write_leaves_no_broken_line(tmp_path, log, monkeypatch):
    log.note("worker_start")
    asyncio.run(log.flush(tmp_path))
    write = os.write
    monkeypatch.setattr(worklog.os, "write", lambda fd, data: write(fd, data[:10]))
    log.note("worker_stop")
    asyncio.run(log.flush(tmp_path))
    assert [r["event"] for r in lines(tmp_path)] == ["worker_start"] and log.failed == 1


def test_day_limit(tmp_path, log, monkeypatch):
    monkeypatch.setattr(worklog, "DAY_MAX", 300)
    for n in range(10):
        log.put("loop_stall", seconds=n)
    asyncio.run(log.flush(tmp_path))
    asyncio.run(log.flush(tmp_path))
    file, = (tmp_path / worklog.FOLDER).iterdir()
    assert file.stat().st_size <= 300 and log.dropped == 10 - len(lines(tmp_path)) > 0 and log.failed == 0


def test_put_never_raises_and_queue_is_bounded(log):
    log.note(["not", "hashable"])
    log.begin({}, None)
    for n in range(worklog.QUEUE_MAX + 50):
        log.put("loop_stall", seconds=n)
    assert len(log.rows) == worklog.QUEUE_MAX and log.dropped == 52


def test_repeats_are_summed(log):
    for _ in range(100):  # 1000초 동안 10초마다 실패
        log.begin("lookup_failed", A, error="OSError")
        log.now[0] += 10
    log.end("lookup_failed", A)
    log.end("lookup_failed", A)
    assert [(r["phase"], r.get("count"), r.get("seconds")) for r in events(log)] == [
        ("start", None, None), ("ongoing", 60, 600), ("end", None, 1000)]
    log.rows.clear()
    for _ in range(50):  # 붙었다 끊기기를 되풀이
        log.note("channel_state", A, state="retry")
    assert len(log.rows) == worklog.BURST
    log.now[0] += worklog.REPEAT
    log.note("channel_state", A, state="connected")
    assert events(log)[-1]["skipped"] == 50 - worklog.BURST


class Idle:
    def __init__(self, queue, root, channel):
        self.archive = SimpleNamespace(channel=channel)
        self.count, self.last, self.gap, self.show, self.state = 0, None, None, None, "connected"
        self.authenticated, self.live = False, {0}

    async def run(self):
        await asyncio.Event().wait()


def config(*ids, **extra):
    return dict(version=1, limit=100, delete=False, **extra,
                channels=[dict(id=i, name="닉네임", source="recording", enabled=True, open=True) for i in ids])


def test_forty_channels_drop_while_the_writer_hangs(tmp_path, log, monkeypatch):
    """쓰는 스레드가 멈춰 있어도 상태 전환은 기다리지 않는다."""
    hang, entered = threading.Event(), threading.Event()

    def stuck(root, rows):
        entered.set()
        hang.wait(10)
        return 0

    monkeypatch.setattr(log, "write", stuck)
    monkeypatch.setattr(worklog, "EVERY", 0.01)

    async def run():
        stop = asyncio.Event()
        log.note("worker_start")
        task = asyncio.create_task(log.run(tmp_path, stop))
        await asyncio.to_thread(entered.wait, 5)
        begin = time.monotonic()
        for n in range(40):
            worker = worker_main.Worker(tmp_path, tmp_path, protocol.Channel(f"{n:032x}", f"c{n}"))
            worker.show = SHOW
            worker.transition("connected")
            for _ in range(20):
                worker.transition("retry")
                worker.transition("connected")
        took = time.monotonic() - begin
        assert took < 5 and not task.done()
        hang.set()
        stop.set()
        await task

    asyncio.run(run())
    assert log.dropped == 0
    per = [r for r in events(log) if r.get("channel_id") == f"{7:032x}"]
    assert len(per) <= 2 * worklog.BURST and {r["event"] for r in per} == {"channel_state", "chat_gap"}


def test_only_ids_and_codes_are_written(tmp_path, log):
    worker = worker_main.Worker(tmp_path, tmp_path, protocol.Channel(A, "닉네임"))
    worker.show = SHOW
    worker.transition("connected")
    worker.transition("retry")
    log.now[0] += 42
    worker.transition("connected")
    rows = events(log)
    assert rows[1] == dict(event="chat_gap", channel_id=A, live_id="123", phase="start", state="retry")
    assert rows[2] == dict(event="chat_gap", channel_id=A, live_id="123", phase="end", seconds=42)
    text = json.dumps(list(log.rows), ensure_ascii=False)
    assert "닉네임" not in text and "비밀" not in text and "room" not in text


def test_save_failure_and_recovery(tmp_path, log, monkeypatch):
    worker = worker_main.Worker(tmp_path, tmp_path, protocol.Channel(A, "c"))
    worker.show = SHOW
    monkeypatch.setattr(worker, "space", lambda: True)
    results = iter([OSError("/secret/path"), OSError("x"), True, True])

    def write(*args):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(worker.archive, "write", write)
    for _ in range(4):
        try:
            worker.save({}, False)
        except OSError:
            pass
    assert [(r["event"], r["phase"], r.get("error")) for r in events(log)] == [
        ("save_failed", "start", "OSError"), ("save_failed", "end", None)]




def test_lookup_results(tmp_path, log):
    fleet = fleet_mod.Fleet(tmp_path, tmp_path, Idle)
    same = SHOW
    for tries in (1, 2, 3, 4, 5, 6, False, False):
        fleet.log_result(A, SHOW, same, False, tries)
    assert [r["stage"] for r in events(log)] == ["first", "retry", "slow", "clear"]
    log.rows.clear()
    renamed = chzzk.replace(SHOW, title="바뀐 제목")
    for result in (renamed, renamed, chzzk.replace(renamed, session="124", title="새 방송")):
        fleet.log_result(A, SHOW, result, False, False)  # previous는 옛 제목 그대로다
    assert events(log) == [dict(event="title_changed", channel_id=A, live_id="123")]
    log.rows.clear()
    fleet.log_result(A, SHOW, SHOW, True, False)
    fleet.log_result(A, SHOW, chzzk.replace(SHOW, room="other"), True, False)
    assert [r["event"] for r in events(log) if r["event"] != "title_changed"] == ["room_recheck", "room_changed"]


def test_config_and_hint_events(tmp_path, log, monkeypatch):
    monkeypatch.setattr(worker_main, "Worker", Idle)
    protocol.atomic(tmp_path / "config.json", config(A, hints_at=int(time.time()) - 400))
    steps = iter([
        lambda: (tmp_path / "config.json").write_text("{broken"),
        lambda: log.now.__setitem__(0, 1301.0),
        lambda: None,
        lambda: protocol.atomic(tmp_path / "config.json", config(A, hints_at=int(time.time()))),
        lambda: None])

    class Stop:
        done = False

        def is_set(self):
            return self.done

        async def wait(self):
            step = next(steps, None)
            if step is None:
                self.done = True
            else:
                step()

    asyncio.run(worker_main.collect(tmp_path, tmp_path, Stop(), clock=lambda: log.now[0]))
    got = [(r["event"], r.get("phase"), r.get("reason"), r.get("count")) for r in events(log)
           if r["event"] in ("config_invalid", "hold_expired", "hints_expired")]
    assert got == [("hints_expired", "start", None, None), ("config_invalid", "start", None, None),
                   ("hold_expired", None, "config", 1), ("hints_expired", "end", None, None),
                   ("config_invalid", "end", None, None)]


def test_storage_errors(tmp_path, log, monkeypatch):
    async def run():
        stop = asyncio.Event()
        calls = []

        def update(root, **_):
            calls.append(1)
            if len(calls) < 3:
                raise storage.catalog.sqlite3.DatabaseError("비밀 내용")
            asyncio.run_coroutine_threadsafe(done(), loop)
            return {"scanErrors": 0}

        async def done():
            await asyncio.sleep(0.05)
            stop.set()

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(storage, "update", update)
        clock = [0.0]

        def monotonic():
            clock[0] += 10
            return clock[0]

        monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=monotonic, time=time.time))
        monkeypatch.setattr(storage.shutil, "disk_usage", lambda root: SimpleNamespace(free=2**40))
        await asyncio.wait_for(storage.maintain(tmp_path, tmp_path, stop), 20)

    asyncio.run(run())
    assert events(log) == [dict(event="storage_failed", phase="start", stage="index", error="DatabaseError"),
                           dict(event="storage_failed", phase="end", seconds=0)]


def good(**extra):
    return dict(ts="2026-12-29T01:02:03.456+00:00", event="chat_gap", run="0a1b2c3d", **extra)


def test_reader_keeps_only_known_values(tmp_path):
    folder = tmp_path / worklog.FOLDER
    folder.mkdir()
    rows = [good(channel_id=A, live_id="123", phase="start", state="retry", seconds=3),
            good(channel_id="https://example.com/" + A, live_id="12 3", state="닉네임", reason="아무 말", seconds=-1,
                 count=True, error="비밀 문장", message="채팅 본문", nickname="닉네임", links=10**12),
            dict(good(), event="other_event"), dict(good(), ts=1), ["x"], "x" * 5000]
    (folder / "worker-20261229.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n{half")
    (folder / "worker-20261228.jsonl").write_text(json.dumps(good(phase="end")) + "\n")
    got, skipped = workerlog.tail(tmp_path)
    assert got == [good(phase="end"), rows[0], good(error="other")] and skipped == 5


def test_reader_limits(tmp_path, monkeypatch):
    folder = tmp_path / worklog.FOLDER
    folder.mkdir()
    for day in (28, 29):
        (folder / f"worker-202612{day}.jsonl").write_text("".join(json.dumps(good(seconds=n)) + "\n" for n in range(3000)))
    got, skipped = workerlog.tail(tmp_path)
    assert [r["seconds"] for r in got] == list(range(1000, 3000)) and skipped == 0
    monkeypatch.setattr(workerlog, "TAIL", 1000)
    got, skipped = workerlog.tail(tmp_path)
    assert got[-1]["seconds"] == 2999 and len(got) < 12 and skipped == 0
    assert workerlog.tail(tmp_path / "missing") == ([], 0)


def test_every_written_event_is_readable():
    """작업기가 쓰는 사건 이름과 녹화기가 받는 이름이 같다."""
    import re
    from pathlib import Path
    root = Path(worklog.__file__).parent
    text = "".join((root / f).read_text() for f in ("__main__.py", "fleet.py", "storage.py", "worklog.py"))
    written = set(re.findall(r'(?:LOG\.(?:note|begin|end|tally)\(|LOG\.(?:note|begin|end), |event=)"(\w+)"', text))
    stdout_only = {"gap_start", "gap_end", "publish_recovered"}
    assert written - stdout_only == workerlog.EVENTS


def test_export_uses_the_copy_and_masks_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_WORKER_QUEUE", str(tmp_path))
    monkeypatch.setenv("CHAT_DATA", str(tmp_path))
    folder = tmp_path / worklog.FOLDER
    folder.mkdir()
    (folder / "worker-20261229.jsonl").write_text(json.dumps(good(channel_id=A, live_id="123", phase="start")) + "\n")
    chat = extension.EXTENSION

    async def run():
        control = Control(SimpleNamespace(data_dir=tmp_path))
        ctx = SimpleNamespace(chat=control)
        assert chat.log_export(ctx) == []
        control.read_worker_log(0)
        await asyncio.wait([control.log_task])
        control.read_worker_log(1)
        assert control.log_task is None  # 1분에 한 번
        monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("이벤트 루프에서 파일을 열었다"))
        return chat.log_export(ctx)

    item, = asyncio.run(run())
    masker = Masker(True, channels=[(B, "b"), (A, "닉네임")], extra_fields=chat.log_fields)
    row = masker.record(item.rows[0])
    assert row["channel_id"] == masker.channel(A) and row["live_id"] == masker.live("123") != "123"
    assert row["phase"] == "start" and item.time_key == "ts"


def test_control_errors_are_logged_once(monkeypatch, tmp_path):
    seen = []
    log = SimpleNamespace(warning=lambda m, *a, extra: seen.append((extra["event"], a)),
                          info=lambda m, *a, extra: seen.append((extra["event"], a)))
    monkeypatch.setenv("CHAT_WORKER_QUEUE", str(tmp_path))
    monkeypatch.setenv("CHAT_DATA", str(tmp_path))
    results = iter([OSError("/path"), OSError("/path"), None, None])

    async def run():
        control = Control(SimpleNamespace(data_dir=tmp_path, log=log))

        async def sync():
            result = next(results, StopAsyncIteration)
            if result is StopAsyncIteration:
                raise asyncio.CancelledError
            if result:
                raise result

        async def nap(_):
            pass

        monkeypatch.setattr(control, "sync", sync)
        monkeypatch.setattr("live_recorder.platforms.chzzk.chat.control.asyncio.sleep", nap)
        with pytest.raises(asyncio.CancelledError):
            await control.run()

    asyncio.run(run())
    assert seen == [("chat_control_error", ("OSError",)), ("chat_control_recovered", ())]
