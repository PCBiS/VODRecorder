"""허브 첫 화면의 서버 쪽: 플랫폼의 표시 이름."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from live_recorder.core import extensions
from live_recorder.core.config import Settings
from live_recorder.hub import webapp
from live_recorder.hub.store import SCHEMA_VERSION, HubStore
from live_recorder.instance import state_link
from live_recorder.platforms import registry
from test_hub_files import rig  # noqa: F401  (fixture)
from test_hub_notify_delivery import _make_hub, _notice
from test_hub_statelink import Bench, make_report, signed
from test_state_link import engine, setup_link, started  # noqa: F401  (fixture)


@pytest.fixture
def bench(tmp_path):
    b = Bench(tmp_path)
    yield b
    b.store.close()


def rows(bench):
    ctx = SimpleNamespace(peers=bench.peers, receiver=bench.receiver, store=bench.store)
    return {row["id"]: row["name"] for row in webapp.platform_rows(ctx)}


def test_the_platform_reports_the_name_of_its_module(engine, setup_link):  # noqa: F811
    setup_link()
    client = state_link.StateClient.from_env(engine, registry.get("cime"))

    async def run():
        async with started(engine):
            return client.report()

    assert asyncio.run(run())["name"] == registry.get("cime").name


def test_a_name_never_received_shows_the_identifier(bench):
    assert rows(bench) == {"chzzk": "chzzk", "cime": "cime"}
    bench.send(seq=1)
    assert rows(bench)["chzzk"] == "chzzk"


def test_the_reported_name_is_kept_changed_and_survives_silence_and_a_restart(bench, tmp_path):
    bench.send(seq=1, name="첫 이름")
    assert rows(bench) == {"chzzk": "첫 이름", "cime": "cime"}
    writes = bench.store._db.total_changes
    bench.send(seq=2, name="첫 이름")
    assert bench.store._db.total_changes == writes          # 같은 이름은 다시 쓰지 않는다
    bench.send(seq=3, name="새 이름")
    assert rows(bench)["chzzk"] == "새 이름"
    bench.send(seq=4)                                       # 이름 칸이 없는 보고는 앞의 이름을 지우지 않는다
    assert rows(bench)["chzzk"] == "새 이름"
    bench.mono += 3600                                      # 보고가 끊겼다
    assert rows(bench)["chzzk"] == "새 이름"
    bench.store.close()
    bench.store = HubStore(tmp_path / "hub" / "hub.sqlite3")   # 허브를 다시 띄웠다(보고는 아직 없다)
    bench.receiver = type(bench.receiver)(bench.peers, bench.store)
    assert rows(bench)["chzzk"] == "새 이름"


@pytest.mark.parametrize("value", [
    "", "   ", "가" * 41, "두\n줄", "널\x00", "탭\t", "뒤집\u202e기", "줄\u2028바꿈", "짝\ud800", 7, ["목록"], {"이름": 1}, True,
])
def test_a_name_of_the_wrong_shape_is_dropped_but_the_report_is_taken(bench, value):
    bench.send(seq=1, name="좋은 이름")
    # 짝 없는 대리 부호는 이스케이프로만 실을 수 있어 본문을 ASCII로 만든다
    headers, body = signed(bench.peers["chzzk"], None, body=json.dumps(make_report(seq=2, name=value)).encode("ascii"))
    reply, _, _ = bench.raw(headers, body)
    assert reply["selection"] == 0
    assert bench.receiver.snapshot("chzzk").seq == 2
    assert rows(bench)["chzzk"] == "좋은 이름"


def test_a_name_of_forty_characters_is_taken(bench):
    bench.send(seq=1, name="가" * 40)
    assert rows(bench)["chzzk"] == "가" * 40


def test_a_hub_database_from_before_names_opens_and_takes_them(bench, tmp_path):
    bench.store.choose("chzzk", False)
    bench.store._db.execute("DROP TABLE platform_names")
    bench.store.close()
    bench.store = HubStore(tmp_path / "hub" / "hub.sqlite3")
    bench.receiver = type(bench.receiver)(bench.peers, bench.store, clock=lambda: bench.now)
    assert bench.store.selection("chzzk").number == 1 and rows(bench)["chzzk"] == "chzzk"
    bench.send(seq=1, name="첫 이름", applied_selection=1)
    assert rows(bench)["chzzk"] == "첫 이름"
    assert bench.store._db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == str(SCHEMA_VERSION)


@pytest.mark.parametrize("given", [None, {"chzzk": "뜰 때 받은 이름"}])
def test_a_notice_carries_the_name_that_arrived_after_the_notifier_was_made(tmp_path, server, given):  # noqa: F811
    _cfg, _peers, store, _receiver, ctx, _app = _make_hub(tmp_path, server, platform_names=given)
    try:
        store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False, name="늦게 온 이름")
        assert ctx.notifier.accept("chzzk", _notice("late-name-notice"))["result"] == "queued"
        row, _ = store.next_due_notice(10**10)
        assert "[늦게 온 이름]" in row.text and "뜰 때" not in row.text
    finally:
        store.close()


def test_the_file_manager_roots_are_labelled_with_the_name(rig):  # noqa: F811
    rig.store.observe("chzzk", applied_number=0, applied_selected=None, opt_in=False, name="표시 이름")
    labels = [label for _path, label, _kind in rig.desk.platform_roots()]
    assert labels == ["플랫폼: 표시 이름", "플랫폼: cime"]
    inside = rig.record / "chzzk" / "채널"
    inside.mkdir(exist_ok=True)
    rig.report("chzzk", roots=[str(inside)])
    assert "표시 이름: 채널" in [label for _path, label, _kind in rig.desk.platform_roots()]


# ---- 다운로드 모두 멈춤이 기대는 것 ----

def test_the_download_pause_is_the_only_setting_ending_in_paused():
    """허브 화면은 플랫폼 설정에서 `_paused`로 끝나는 켬·끔 설정 하나를 전체 일시정지로 본다."""
    keys = set(Settings.keys())
    for name in extensions.BUILTIN:
        found = extensions.find(name)
        keys |= set(found.settings) if found is not None else set()
    assert sorted(key for key in keys if key.endswith("_paused")) == ["replay_paused"]
    assert extensions.find("downloads").settings["replay_paused"].default is False
