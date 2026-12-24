"""작업기 다리: 팔로잉 씨앗(규약 판 2). followings.json → Watcher.set_followings, exclude는 시청 후보에서만 뺀다.

시청 핵심은 vendor/chzzk-log-ssalmuk를 쓴다. 핵심은 고치지 않는다.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "vendor" / "chzzk-log-ssalmuk"
sys.path.insert(0, str(CORE))

from chzzk_log_ssalmuk import scheduler  # noqa: E402
from chzzk_log_ssalmuk.store import Store  # noqa: E402
from chzzk_log_ssalmuk.watcher import FOLLOW_MAX, Watcher  # noqa: E402
from test_ssalmuk_bridge import FakeWatcher, mk, run, write_cfg  # noqa: E402

from ssalmuk_worker import bridge  # noqa: E402
from ssalmuk_worker import protocol as P  # noqa: E402

IDS = [f"{i:032x}" for i in range(1, 8)]
AT = "2026-12-11T21:00:00+09:00"


def doc(lst=None, exclude=(), at=AT, **over):
    d = {"version": P.VERSION, "at": at, "list": lst, "exclude": list(exclude), "truncated": False}
    d.update(over)
    return d


def rows(ids):
    return [{"id": i, "name": f"이름{n}", "open": n == 0} for n, i in enumerate(ids)]


class FollowingWatcher(FakeWatcher):
    """핵심 Watcher.set_followings와 같은 일을 하는 가짜(follow_list·follow_ids·follow_known)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.follow_list: list[dict] = []
        self.follow_ids: list[str] = []
        self.follow_list_at = None
        self.seeds = 0

    def set_followings(self, lst, at):
        self.seeds += 1
        self.follow_list = lst
        self.follow_list_at = at
        self.follow_known = True
        self.follow_all = {x["id"] for x in lst}
        self.follow_ids = [x["id"] for x in lst][:FOLLOW_MAX]


# ---- 규약 ----
def test_check_followings_shape_and_limits():
    clean = P.check_followings(doc(rows(IDS[:3]), exclude=[IDS[2], IDS[1]]))
    assert [x["id"] for x in clean["list"]] == IDS[:3] and clean["exclude"] == sorted([IDS[1], IDS[2]])
    assert P.check_followings(doc(None))["list"] is None
    assert P.check_followings(doc([{"id": IDS[0]}]))["list"] == [{"id": IDS[0], "name": "", "open": False}]
    bad = [doc(rows(["XYZ"])), doc([{"id": IDS[0], "name": 5, "open": False}]),
           doc(rows(IDS[:1]), exclude=["nope"]), doc(rows(IDS[:1]), extra=1), doc("x"), doc(rows(IDS[:1]), at=5),
           doc([{"id": IDS[0], "name": "", "open": "y"}]),
           doc(rows([f"{i:032x}" for i in range(P.FOLLOW_LIST_MAX + 1)]))]
    for d in bad:
        with pytest.raises((P.ProtocolError, P.Reject)):
            P.check_followings(d)


def test_fit_followings_stays_under_limit_and_marks_truncated():
    small = json.loads(P.fit_followings(AT, rows(IDS[:3]), [IDS[0]]))
    assert small["truncated"] is False and small["version"] == P.VERSION and small["exclude"] == [IDS[0]]
    assert P.check_followings(small)["list"][0]["name"] == "이름0"
    big = [{"id": f"{i:032x}", "name": "가" * 80, "open": True} for i in range(P.FOLLOW_LIST_MAX)]
    body = P.fit_followings(AT, big, [])
    assert len(body) <= P.FOLLOWINGS_MAX
    out = P.check_followings(json.loads(body))
    assert json.loads(body)["truncated"] is True and out["list"] and len(out["list"]) <= P.FOLLOW_LIST_MAX
    assert json.loads(P.fit_followings(None, None, []))["list"] is None


# ---- FollowSeed ----
def test_seed_filters_only_candidates():
    w = FollowingWatcher.__new__(FollowingWatcher)
    w.follow_list, w.follow_ids, w.follow_list_at, w.seeds = [], [], None, 0
    w.follow_known, w.follow_all = False, set()
    seed = bridge.FollowSeed(w, FOLLOW_MAX)
    assert seed.apply(P.check_followings(doc(rows(IDS[:4]), exclude=[IDS[1]]))) is True
    assert w.follow_ids == [IDS[0], IDS[2], IDS[3]]  # 후보에서만 뺀다
    assert [x["id"] for x in w.follow_list] == IDS[:4]  # 목록 표시·일일 요약 범위는 그대로
    # 핵심이 Chrome 탭에서 스스로 받아 set_followings를 불러도 같은 거르기를 지난다
    w.set_followings(rows(IDS[1:6]), "x")
    assert w.follow_ids == [IDS[2], IDS[3], IDS[4], IDS[5]]
    # 목록 없이 exclude만 바뀌면 다시 거르기만 한다
    assert seed.apply(P.check_followings(doc(None, exclude=[IDS[2]]))) is False
    assert w.follow_ids == [IDS[1], IDS[3], IDS[4], IDS[5]] and w.seeds == 2


def test_worker_reads_followings_on_change_and_rejects_bad(tmp_path):
    async def main():
        FollowingWatcher.instances.clear()
        w, clk = mk(tmp_path, factory=FollowingWatcher)
        w.open()
        P.write_bytes(w.root_fd, P.FOLLOWINGS, P.fit_followings(AT, rows(IDS[:3]), [IDS[0]]), P.FOLLOWINGS_MAX)
        write_cfg(w, 1, include_followings=True)
        w.check_config()
        fw = w.watcher
        assert fw.seeds == 1 and fw.follow_ids == IDS[1:3]  # 시작 전에 넣는다
        st = w.status_doc()["followings"]
        assert st["n"] == 3 and st["exclude_n"] == 1 and st["error"] is None and st["known"] is True and st["at"] == AT
        w.check_followings()  # 바뀌지 않은 파일은 다시 읽지 않는다
        assert fw.seeds == 1
        time.sleep(0.01)
        P.write_bytes(w.root_fd, P.FOLLOWINGS, P.fit_followings(AT, rows(IDS[:5]), []), P.FOLLOWINGS_MAX)
        w.check_followings()
        assert fw.seeds == 2 and fw.follow_ids == IDS[:5]
        P.write_bytes(w.root_fd, P.FOLLOWINGS, b'{"version": 1, "at": null, "list": null, "exclude": [], "truncated": false}',
                      P.FOLLOWINGS_MAX)
        w.check_followings()
        assert fw.follow_ids == IDS[:5] and w.status_doc()["followings"]["error"] == "version"  # 지난 값을 둔다
        w.release()
    run(main())


def test_real_core_watcher_follow_overlap_with_group(tmp_path):
    """진짜 핵심(0.6.1): 1순위 채널과 겹치는 팔로우, 뺀 팔로우. 후보 순서는 1순위가 먼저이고 뺀 채널은 후보가 아니다."""
    store = Store(tmp_path / "app.db")
    clean = P.check_config({"version": P.VERSION, "rev": 1, "account": "main",
                            "channels": [{"id": IDS[0], "name": "녹화"}], "include_followings": True})
    real = Watcher(tmp_path, store, notifier=bridge.QueueNotifier(store, lambda: clean), config_writable=False,
                   daily_summary_loop=False, follow_show_loop=False)
    real.cfg = bridge.to_core_config(clean)
    seed = bridge.FollowSeed(real, FOLLOW_MAX)
    assert seed.apply(P.check_followings(doc(rows(IDS[:5]), exclude=[IDS[3]]))) is True
    assert real.follow_known is True and real.follow_ids == [IDS[0], IDS[1], IDS[2], IDS[4]]
    order = scheduler.candidates(real.cfg.channels, real.follow_ids, {}, time.time())
    ids = list(order)
    assert ids[0] == IDS[0] and IDS[3] not in ids and ids.count(IDS[0]) == 1
    assert {x["id"] for x in real.follow_list} == set(IDS[:5])  # 일일 요약 범위(report_scope)에는 남는다
    assert IDS[3] in real.report_scope()
