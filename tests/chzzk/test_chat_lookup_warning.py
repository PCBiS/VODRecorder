"""A channel whose broadcast checks keep failing while its chat still arrives: shown on the screen and told once by Telegram."""
import asyncio
import time

from chat_worker import protocol
from chat_worker.__main__ import Worker
from chat_worker.fleet import Fleet
from live_recorder.platforms.chzzk.chat import control
from test_chat_alert_evidence import Log, make_control, queue, write_status  # noqa: F401
from test_chat_worker import SHOW

A, B, C = "a" * 32, "b" * 32, "c" * 32


def test_worker_reports_how_long_checks_have_failed(tmp_path):
    async def exercise():
        fleet = Fleet(tmp_path, tmp_path, None)
        for cid, stale in ((A, time.monotonic() - 700), (B, None)):
            worker = Worker(tmp_path, tmp_path, protocol.Channel(cid, cid))
            worker.show, worker.state, worker.stale = SHOW, "connected", stale
            fleet.jobs[cid] = (worker, asyncio.create_task(asyncio.sleep(60)))
        rows = [dict(id=c, name=c, source="manual", enabled=True) for c in (A, B)]
        await fleet.reconcile(dict(version=1, limit=5, channels=rows, delete=False, gap=15), "running")
        for _, task in fleet.jobs.values():
            task.cancel()

    asyncio.run(exercise())
    rows = protocol.read_json(tmp_path, "status.json")["channels"]
    assert 700 <= rows[A]["failing"] <= 705 and "failing" not in rows[B]


def test_status_keeps_only_long_failures_of_a_worker_that_answers(queue):  # noqa: F811
    channels = {A: dict(state="connected", kind="live", failing=600), B: dict(state="connected", kind="live", failing=599),
                C: dict(state="connected", kind="live", failing="700")}
    write_status(queue, at=int(time.time()), channels=channels)
    seen = control.safe_status(queue)["channels"]
    assert seen[A]["failing"] == 600 and "failing" not in seen[B] and "failing" not in seen[C]
    for kind in ("off", None):  # chat off air is stored as it comes
        write_status(queue, at=int(time.time()), channels={A: dict(state="connected", kind=kind, failing=5000)})
        assert "failing" not in control.safe_status(queue)["channels"][A]
    write_status(queue, at=int(time.time()) - 400, channels=channels)
    assert "failing" not in control.safe_status(queue)["channels"][A]


def test_alert_once_with_names_and_again_after_recovery(tmp_path, queue, monkeypatch):  # noqa: F811
    log, sent = Log(), []
    manager = make_control(tmp_path, queue, monkeypatch, log, [])
    manager.ctx.notify = lambda title, body="", **kw: sent.append((title, body, kw)) or "queued"
    manager.settings["channels"] = [dict(id=A, name="첫째", enabled=True, source="manual"),
                                    dict(id=B, name="둘째", enabled=True, source="manual")]

    def sync(**channels):
        write_status(queue, at=int(time.time()), channels={dict(a=A, b=B, c=C)[k]: v for k, v in channels.items()})
        asyncio.run(manager.sync())

    ok = dict(state="connected", kind="live")
    sync(a=ok | dict(failing=599), b=ok)
    assert not sent
    sync(a=ok | dict(failing=725), b=dict(state="retry", kind="live", failing=600), c=ok | dict(failing=600))
    (title, body, kw), = sent  # several channels at once make one message
    assert "10분 넘게" in title and kw["key"] == "lookup"
    assert "첫째: 12분째, 채팅은 받는 중" in body and "둘째: 10분째, 채팅도 끊김" in body and C in body
    assert log.rows[-1][2] == {"event": "chat_lookup_failing", "count": 3, "notify_result": "queued"}
    sync(a=ok | dict(failing=900), b=dict(state="retry", kind="live", failing=700), c=ok | dict(failing=700))
    assert len(sent) == 1
    # An unreadable status file is not a recovery.
    (queue / "status.json").write_text("{broken")
    asyncio.run(manager.sync())
    sync(a=ok | dict(failing=905), b=ok, c=ok)
    assert len(sent) == 1 and log.rows[-1][2] == {"event": "chat_lookup_recovered", "count": 2}
    sync(a=ok, b=ok, c=ok)
    sync(a=ok | dict(failing=601), b=ok, c=ok)
    assert len(sent) == 2 and "첫째: 10분째" in sent[1][1] and "둘째" not in sent[1][1]


def test_alert_lists_ten_names_at_most(tmp_path, queue, monkeypatch):  # noqa: F811
    sent = []
    manager = make_control(tmp_path, queue, monkeypatch, Log(), [])
    manager.ctx.notify = lambda title, body="", **kw: sent.append(body) or "queued"
    write_status(queue, at=int(time.time()), channels={f"{n:032x}": dict(state="connected", kind="live", failing=700) for n in range(13)})
    asyncio.run(manager.sync())
    assert len(sent) == 1 and sent[0].count("11분째") == 10 and "외 3곳" in sent[0]
