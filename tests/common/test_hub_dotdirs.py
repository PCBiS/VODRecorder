"""허브의 점 폴더 정리.

허브는 녹화 루트 바로 아래의 점 이름만 보고, 목록의 플랫폼 모두가 이번 기동 뒤에 온전한 보고를 보내고 있을 때만
격리와 기한 삭제를 한다. 플랫폼 쪽(보존 목록 한 벌, 물린 플랫폼의 켜고 끄기)은 test_dotdir_keep_list.py가 본다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder.core import dotdirs as shared
from live_recorder.core import link
from live_recorder.hub import dotdirs, statelink
from test_hub_statelink import Bench, make_report, signed, values_of
from test_hub_web import Site

DAY = 86400.0
FIXED = (".trash", ".recorder-quarantine", ".recorder-trash-pending", ".work", ".reencode-staging", ".reencode-inbox")


class Rig:
    """수신기 하나(가짜 시계)와 녹화 루트, 그 위의 허브 정리기."""

    def __init__(self, tmp_path: Path, *platforms: str) -> None:
        self.bench = Bench(tmp_path, *platforms)
        self.root = tmp_path / "rec"
        self.root.mkdir()
        self.wall = time.time()
        self.seq = 0
        self.dirs = self.make()

    def make(self, receiver=None, **kw):
        return dotdirs.HubDotDirs(self.root, self.bench.store, receiver or self.bench.receiver,
                                  clock=lambda: self.wall, **kw)

    def report(self, platform: str, **over) -> None:
        self.seq += 1
        values = dict(seq=self.seq, dot_dirs=[], dot_dirs_complete=True)
        values.update(over)
        self.bench.send(platform, **values)

    def all_report(self, **over) -> None:
        for platform in self.bench.peers:
            self.report(platform, **over)

    def dot(self, name: str, under: Path | None = None) -> Path:
        target = (under or self.root) / name
        target.mkdir(parents=True)
        (target / "kept.bin").write_bytes(b"12345")
        return target

    def aged(self, name: str = ".old", days: float = 8, under: Path | None = None) -> Path:
        """기한이 지난 격리 항목 하나(기록 파일 포함)."""
        q = (under or self.root) / ".recorder-quarantine"
        q.mkdir(exist_ok=True)
        item = q / f"20260101-000000-{name}"
        item.mkdir()
        (item / "kept.bin").write_bytes(b"1")
        at = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(self.wall - days * DAY))
        (q / f"{item.name}.json").write_text(json.dumps({"original_path": str(self.root / name), "name": name, "size": 1,
                                                         "quarantined_at": at, "kind": "dir"}), encoding="utf-8")
        return item

    def moved(self) -> list[str]:
        """이번에 격리된 것의 원래 이름(미리 넣어 둔 기한 지난 항목은 뺀다)."""
        q = self.root / ".recorder-quarantine"
        if not q.is_dir() or q.is_symlink():
            return []
        return sorted(json.loads(p.read_text(encoding="utf-8"))["name"] for p in q.glob("*.json")
                      if not p.name.startswith("20260101-000000-"))


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.bench.store.close()


def tree(folder: Path) -> list[tuple[str, int]]:
    return sorted((str(p.relative_to(folder)), os.lstat(p).st_ino) for p in folder.rglob("*"))


# ---- 모두의 보고를 받기 전에는 아무것도 하지 않는다 ----

def stop_reporting(rig):
    rig.report("chzzk")


def go_silent(rig):
    rig.all_report()
    rig.bench.mono += statelink.STALE_AFTER + 0.1
    rig.report("chzzk")


def other_version(rig):
    rig.report("chzzk")
    other = link.LINK_VERSION + 1
    rig.seq += 1
    headers, body = signed(rig.bench.peers["cime"], make_report("cime", link_version=other, seq=rig.seq, dot_dirs=[],
                                                                dot_dirs_complete=True), version=other)
    rig.bench.raw(headers, body)


def incomplete_list(rig):
    rig.report("chzzk")
    rig.report("cime", dot_dirs_complete=False)


def unmarked_list(rig):
    rig.report("chzzk")
    rig.seq += 1
    rig.bench.send("cime", seq=rig.seq)   # 온전하다는 표시가 없는 보고도 불완전으로 본다


@pytest.mark.parametrize("arrange, reason", [
    (stop_reporting, "not_reported"), (go_silent, "lost"), (other_version, "link_version"),
    (incomplete_list, "dot_dirs_incomplete"), (unmarked_list, "dot_dirs_incomplete"),
])
def test_one_platform_missing_silent_on_another_version_or_with_a_partial_list_holds_everything(rig, arrange, reason, caplog):
    junk, old = rig.dot(".junk"), rig.aged()
    arrange(rig)
    with caplog.at_level(logging.INFO, logger="live_recorder.hub.dotdirs"):
        assert rig.dirs.run_once() == {"quarantined": 0, "purged": 0}
        assert rig.dirs.run_once() == {"quarantined": 0, "purged": 0}
    assert rig.dirs.held == (reason, "cime")
    assert junk.is_dir() and old.is_dir() and rig.moved() == []
    held = [r for r in caplog.records if getattr(r, "event", "") == "hub_dotdir_held"]
    assert [(r.reason, r.platform) for r in held] == [(reason, "cime")]   # 같은 까닭은 한 번만 적는다
    # 그 플랫폼이 온전한 보고를 보내면 그때 한다
    rig.report("cime")
    assert rig.dirs.run_once() == {"quarantined": 1, "purged": 1}
    assert rig.dirs.held is None and rig.moved() == [".junk"] and not old.exists()


def test_a_hub_with_no_platform_listed_never_cleans(tmp_path):
    rig = Rig(tmp_path, "chzzk")
    try:
        rig.report("chzzk")
        empty = statelink.StateReceiver({}, rig.bench.store)
        dirs = rig.make(empty)
        junk, old = rig.dot(".junk"), rig.aged()
        assert dirs.run_once() == {"quarantined": 0, "purged": 0} and dirs.held == ("no_platforms", "")
        assert junk.is_dir() and old.is_dir()
    finally:
        rig.bench.store.close()


def test_reports_from_before_a_hub_restart_are_not_used(rig):
    junk, old = rig.dot(".junk"), rig.aged()
    rig.all_report(applied_selection=3, applied_selected=True)
    assert rig.dirs.hold() is None
    # 다시 뜬 허브: 같은 허브 DB(앞선 보고가 남긴 선택이 그대로 있다)를 열지만 받은 보고는 없다
    again = statelink.StateReceiver(rig.bench.peers, rig.bench.store, monotonic=lambda: rig.bench.mono)
    assert rig.bench.store.selection("chzzk").number == 3
    restarted = rig.make(again)
    assert restarted.run_once() == {"quarantined": 0, "purged": 0} and restarted.held == ("not_reported", "chzzk")
    assert junk.is_dir() and old.is_dir()


# ---- 보는 범위 ----

def test_only_dot_names_directly_under_the_root_are_looked_at(rig):
    rig.all_report()
    plain = [rig.dot(".thumbs", rig.root / "replay"), rig.dot(".cache", rig.root / "soop" / "2026"),
             rig.dot(".stray", rig.root / "chzzk"), rig.dot(".deep", rig.root / "plain" / "a" / "b"),
             rig.aged(".theirs", under=rig.root / "chzzk")]
    (rig.root / ".dotfile").write_bytes(b"x")
    before = {name: tree(rig.root / name) for name in ("replay", "soop", "chzzk", "plain")}
    junk = rig.dot(".junk")
    assert rig.dirs.run_once() == {"quarantined": 1, "purged": 0}
    assert rig.moved() == [".junk"] and not junk.exists()
    assert {name: tree(rig.root / name) for name in before} == before and all(p.is_dir() for p in plain)
    assert (rig.root / ".dotfile").read_bytes() == b"x"
    meta = json.loads(next((rig.root / ".recorder-quarantine").glob("*-.junk.json")).read_text(encoding="utf-8"))
    assert meta == {"original_path": str(junk), "name": ".junk", "size": 5, "kind": "dir",
                    "quarantined_at": meta["quarantined_at"]}
    moved = next(p for p in (rig.root / ".recorder-quarantine").iterdir() if p.name.endswith("-.junk"))
    assert (moved / "kept.bin").read_bytes() == b"12345"


def test_a_dot_link_at_the_root_is_moved_as_a_link_and_never_followed(rig, tmp_path):
    rig.all_report()
    target = rig.dot("videos", tmp_path / "outside")
    inside = rig.dot("kept", rig.root / "plain")
    (rig.root / ".out").symlink_to(target)
    (rig.root / ".in").symlink_to(inside)
    (rig.root / ".work").symlink_to(target)          # 보존 이름의 링크는 그대로 둔다
    before = tree(tmp_path / "outside") + tree(rig.root / "plain")
    assert rig.dirs.run_once() == {"quarantined": 2, "purged": 0}
    assert rig.moved() == [".in", ".out"] and (rig.root / ".work").is_symlink()
    assert tree(tmp_path / "outside") + tree(rig.root / "plain") == before
    q = rig.root / ".recorder-quarantine"
    assert all(p.is_symlink() for p in q.iterdir() if not p.name.endswith(".json"))
    assert {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in q.glob("*.json")} == {"symlink"}
    # 기한이 지나면 링크만 지운다
    rig.wall += 8 * DAY
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 2}
    assert tree(tmp_path / "outside") + tree(rig.root / "plain") == before and list(q.iterdir()) == []


def test_a_quarantine_folder_that_is_a_link_is_neither_filled_nor_emptied(rig, tmp_path):
    rig.all_report()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "20260101-000000-.old").mkdir()
    os.utime(elsewhere / "20260101-000000-.old", (rig.wall - 30 * DAY, rig.wall - 30 * DAY))
    (rig.root / ".recorder-quarantine").symlink_to(elsewhere)
    junk = rig.dot(".junk")
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 0}
    assert junk.is_dir() and [p.name for p in elsewhere.iterdir()] == ["20260101-000000-.old"]


def test_the_fixed_names_stay_without_any_platform_naming_them(rig):
    rig.all_report()
    kept = [rig.dot(name) for name in FIXED if name != ".recorder-quarantine"]
    rig.dot(".junk")
    assert rig.dirs.run_once() == {"quarantined": 1, "purged": 0}
    assert rig.moved() == [".junk"] and all((p / "kept.bin").is_file() for p in kept)
    assert set(FIXED) == set(shared.FIXED_DOT_DIRS) and rig.dirs.allowlist() == shared.FIXED_DOT_DIRS


def test_names_a_platform_reports_are_kept(rig):
    rig.report("chzzk", dot_dirs=[".chat-cache", ".thumb-*"])
    rig.report("cime", dot_dirs=[".cime-tmp"])
    kept = [rig.dot(name) for name in (".chat-cache", ".thumb-1", ".thumb-", ".cime-tmp")]
    rig.dot(".chat-cache2")
    rig.dot(".thum")
    assert set(rig.dirs.allowlist()) == {*FIXED, ".chat-cache", ".thumb-*", ".cime-tmp"}
    assert rig.dirs.run_once() == {"quarantined": 2, "purged": 0}
    assert rig.moved() == [".chat-cache2", ".thum"] and all(p.is_dir() for p in kept)
    # 보존은 지금 받고 있는 보고의 이름으로 한다: 다시 뜬 플랫폼이 더는 알리지 않는 이름은 남기지 않는다
    rig.report("chzzk", generation=link.new_boot(time.time_ns() + 10**9), seq=1)
    assert rig.dirs.run_once() == {"quarantined": 3, "purged": 0}
    assert (rig.root / ".cime-tmp").is_dir() and not (rig.root / ".chat-cache").exists()


def test_the_hubs_own_data_and_log_folders_are_never_moved(tmp_path):
    rig = Rig(tmp_path)
    try:
        rig.all_report()
        data = rig.dot(".data")
        (data / "hub").mkdir()
        real_logs = rig.dot("logs", tmp_path / "elsewhere")
        (rig.root / ".logs").symlink_to(real_logs)
        junk = rig.dot(".junk")
        dirs = rig.make(keep=(rig.root / ".data" / "hub", rig.root / ".logs"))
        assert dirs.run_once() == {"quarantined": 1, "purged": 0}
        assert rig.moved() == [".junk"] and not junk.exists() and data.is_dir() and (rig.root / ".logs").is_symlink()
        # 지키라고 하지 않은 정리기는 둘 다 모르는 점 이름으로 본다
        assert rig.dirs.run_once() == {"quarantined": 2, "purged": 0}
    finally:
        rig.bench.store.close()


# ---- 설정 ----

def test_with_the_setting_off_nothing_is_moved_or_purged_and_purging_resumes_when_it_is_back_on(rig):
    rig.all_report()
    junk, old = rig.dot(".junk"), rig.aged()
    fresh = rig.aged(".fresh", days=6)
    rig.bench.store.set_settings({"dotdir_quarantine_enabled": False})
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 0} and rig.dirs.held is None
    assert junk.is_dir() and old.is_dir() and rig.moved() == []
    rig.bench.store.set_settings({"dotdir_quarantine_enabled": True})
    assert rig.dirs.run_once() == {"quarantined": 1, "purged": 1}
    assert not old.exists() and not (old.parent / f"{old.name}.json").exists() and fresh.is_dir()
    # 기한은 격리한 때부터 센다
    rig.wall += 7 * DAY - 60
    assert rig.dirs.run_once()["purged"] == 1 and not fresh.exists() and rig.moved() == [".junk"]
    rig.wall += 61
    assert rig.dirs.run_once()["purged"] == 1 and rig.moved() == []


# ---- 도중에 보고가 끊기면 ----

def test_when_reports_stop_midway_the_next_folder_is_not_moved_and_nothing_is_purged(rig, monkeypatch):
    rig.all_report()
    for name in (".a", ".b", ".c"):
        rig.dot(name)
    old = rig.aged()
    real = rig.dirs.keeper.quarantine

    def then_silence(*args):
        done = real(*args)
        rig.bench.mono += statelink.STALE_AFTER + 0.1
        return done

    monkeypatch.setattr(rig.dirs.keeper, "quarantine", then_silence)
    assert rig.dirs.run_once() == {"quarantined": 1, "purged": 0}
    assert rig.moved() == [".a"] and (rig.root / ".b").is_dir() and (rig.root / ".c").is_dir() and old.is_dir()
    assert rig.dirs.held is not None and rig.dirs.held[0] == "lost"


def test_when_reports_stop_while_purging_the_next_item_is_kept(rig, monkeypatch):
    rig.all_report()
    items = [rig.aged(name) for name in (".a", ".b", ".c")]
    lone = rig.root / ".recorder-quarantine" / "20260101-000000-.gone.json"   # 대상이 없어진 기록 파일
    lone.write_text("{}", encoding="utf-8")
    os.utime(lone, (rig.wall - 30 * DAY, rig.wall - 30 * DAY))
    real = shutil.rmtree

    def then_silence(path, *args, **kw):
        real(path, *args, **kw)
        rig.bench.mono += statelink.STALE_AFTER + 0.1

    monkeypatch.setattr(shared.shutil, "rmtree", then_silence)
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 1}
    assert [p.is_dir() for p in items] == [False, True, True] and lone.is_file()
    assert rig.dirs.held is not None and rig.dirs.held[0] == "lost"
    monkeypatch.setattr(shared.shutil, "rmtree", real)
    rig.all_report()
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 2} and not lone.exists()


def test_the_shared_purge_asks_before_each_deletion_including_orphaned_records(rig):
    item = rig.aged()
    q = item.parent
    lone = q / "20260101-000000-.gone.json"   # 대상이 없어진 기록 파일. 이름순으로 먼저 온다

    def orphan():
        lone.write_text("{}", encoding="utf-8")
        os.utime(lone, (rig.wall - 30 * DAY, rig.wall - 30 * DAY))

    orphan()
    keeper = shared.DotDirKeeper(clock=lambda: rig.wall)
    asked: list[int] = []
    refuse = lambda: bool(asked.append(1))  # noqa: E731
    assert keeper.purge(q, rig.wall, set(), refuse) == 0
    assert item.is_dir() and lone.is_file() and len(asked) == 1
    lone.unlink()
    assert keeper.purge(q, rig.wall, set(), refuse) == 0
    assert item.is_dir() and (q / f"{item.name}.json").is_file() and len(asked) == 2
    orphan()
    assert keeper.purge(q, rig.wall, set()) == 1 and list(q.iterdir()) == []


# ---- 허브 기동 연결 ----

def test_the_hub_app_runs_the_cleaner_on_its_record_root_and_stops_it_on_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr(dotdirs, "FIRST_DELAY", 0.01)
    monkeypatch.setattr(dotdirs, "RETRY", 0.01)
    s = Site(tmp_path)
    try:
        s.cfg.record_root.mkdir()
        junk = s.cfg.record_root / ".junk"
        junk.mkdir()
        cleaner = s.inner.state.dotdirs
        assert cleaner.record_root == s.cfg.record_root and cleaner.receiver is s.receiver and cleaner.store is s.store
        assert set(cleaner.keep) == {s.cfg.data_dir, s.cfg.log_dir}
        seq = 0
        with TestClient(s.app):
            deadline = time.monotonic() + 10
            while cleaner.held is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert cleaner.held == ("not_reported", "chzzk") and junk.is_dir()   # 보고가 오기 전의 첫 회차
            while junk.exists() and time.monotonic() < deadline:
                for platform in s.peers:
                    seq += 1
                    headers, body = signed(s.peers[platform], make_report(platform, seq=seq, dot_dirs_complete=True),
                                           now=int(time.time()))
                    s.receiver.handle(values_of(headers), body)
                time.sleep(0.02)
            assert not junk.exists() and cleaner.held is None
            task = cleaner._task
            assert task is not None and not task.done()
        assert task.done() and cleaner._task is None
    finally:
        s.store.close()


def test_after_stop_a_pass_still_running_in_its_thread_touches_nothing_more(rig):
    rig.all_report()
    junk, old = rig.dot(".junk"), rig.aged()
    asyncio.run(rig.dirs.stop())
    assert rig.dirs.run_once() == {"quarantined": 0, "purged": 0} and rig.dirs.held == ("stopping", "")
    assert junk.is_dir() and old.is_dir()


def test_the_loop_retries_soon_while_held_and_waits_the_full_interval_after_a_pass(rig, monkeypatch):
    waits: list[float] = []
    passes = iter([("not_reported", "chzzk"), None, None])

    async def scenario():
        dirs = rig.make(interval=3600.0, retry=60.0, first_delay=5.0)

        async def fake_sleep(seconds):
            waits.append(seconds)
            if len(waits) > 3:
                raise asyncio.CancelledError

        def fake_pass():
            dirs.held = next(passes)
            if len(waits) == 3:
                raise RuntimeError("boom")   # 한 회차의 오류가 다음 회차를 막지 않는다
            return {"quarantined": 0, "purged": 0}

        monkeypatch.setattr(dirs, "_sleep", fake_sleep)
        monkeypatch.setattr(dirs, "run_once", fake_pass)
        with pytest.raises(asyncio.CancelledError):
            await dirs.run()

    asyncio.run(scenario())
    assert waits == [5.0, 60.0, 3600.0, 3600.0]
