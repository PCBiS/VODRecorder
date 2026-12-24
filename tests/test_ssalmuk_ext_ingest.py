"""시청 확장: 받기."""

import json
import os
import time

from ssalmuk_fake_worker import FakeWorker
from ssalmuk_fixtures import fresh_watch_probe, watch_site  # noqa: F401
from ssalmuk_worker import protocol as P

CH = "cd" * 16


def counts(s):
    return s.svc.store.counts()


def test_normal_ingest_and_files_removed(watch_site):
    with watch_site() as s:
        s.live()
        lines = [s.w.line("watch", ch=CH, amount=5, balance=100), s.w.line("session_start", ch=CH, d={"mode": "x"})]
        s.w.events(lines)
        s.w.balances(total=100, channels={CH: 100})
        s.w.daily("2026-12-10", names={CH: "채널"})
        s.beat()
        assert s.w.lane(P.EVENTS) == [] and s.w.lane(P.BALANCES) == [] and s.w.lane(P.DAILY) == []
        c = counts(s)
        assert c["events"] == 2 and c["balances"] == 1 and c["daily"] == 1


def test_duplicates_are_dropped(watch_site):
    with watch_site() as s:
        s.live()
        line = s.w.line("watch", ch=CH, amount=1)
        name = s.w.events([line])
        body = (s.q / P.EVENTS / name).read_bytes()
        s.beat()
        assert counts(s)["events"] == 1
        # 커밋 뒤 지우기 전에 죽은 경우: 같은 파일이 다시 있다
        s.w.write_raw(P.EVENTS, name, body)
        s.beat()
        assert counts(s)["events"] == 1 and s.svc.dropped["guard"] == 1
        assert s.w.lane(P.EVENTS) == []
        # 다른 boot, 같은 src(작업기가 다시 떠서 같은 사건을 다시 낸 경우)
        other = FakeWorker(s.q, clock=s.clock, dirs=False)
        again = dict(line, boot=other.boot, seq=1)
        other.events([again])
        s.beat()
        other.close()
        assert counts(s)["events"] == 1 and s.svc.dropped["dup"] == 1


def test_bad_lines_counted_rest_taken_and_bad_balances_removed(watch_site):
    with watch_site() as s:
        s.live()
        good = s.w.line("watch", ch=CH, amount=2)
        s.w.events([b"{nope\n", good, json.dumps({**s.w.line("watch"), "type": "no_such"}).encode() + b"\n"])
        s.w.write_raw(P.BALANCES, f"{s.w.boot}-{s.w.next_seq():010d}.json", b'{"version": 2, "boot": "x"}')
        s.beat()
        assert counts(s)["events"] == 1 and s.svc.dropped["bad"] == 3
        assert s.w.lane(P.EVENTS) == [] and s.w.lane(P.BALANCES) == []


def test_unsafe_entries_are_left_alone_quickly(watch_site):
    with watch_site() as s:
        s.live()
        ev = s.q / P.EVENTS
        base = s.w.boot
        outside = s.tmp_path / "outside.jsonl"
        outside.write_bytes(json.dumps(s.w.line("watch", ch=CH)).encode() + b"\n")
        (ev / f"{base}-0000000101.jsonl").symlink_to(outside)
        os.link(outside, ev / f"{base}-0000000102.jsonl")
        os.mkfifo(ev / f"{base}-0000000103.jsonl")
        (ev / f"{base}-0000000104.jsonl").mkdir()
        (ev / f"{base}-0000000105.jsonl").write_bytes(b"x" * (2 * P.EVENT_FILE_MAX))
        (ev / "other-name.jsonl").write_bytes(b"{}\n")
        t = time.monotonic()
        s.beat()
        s.beat()
        assert time.monotonic() - t < 2
        left = set(s.w.lane(P.EVENTS))
        assert {f"{base}-00000001{i:02d}.jsonl" for i in range(1, 6)} | {"other-name.jsonl"} <= left
        assert outside.exists() and counts(s)["events"] == 0
        assert s.svc.state == "ok"


def test_events_dir_as_link_is_not_used(watch_site):
    with watch_site() as s:
        s.live()
        target = s.tmp_path / "elsewhere"
        target.mkdir()
        keep = target / f"{s.w.boot}-0000000001.jsonl"
        keep.write_bytes(json.dumps(s.w.line("watch", ch=CH)).encode() + b"\n")
        (s.q / P.EVENTS).rmdir()
        (s.q / P.EVENTS).symlink_to(target)
        s.beat()
        assert keep.exists() and counts(s)["events"] == 0
        assert "dir_not_safe:events" in s.log_text()


def test_daily_second_file_same_day_ignored(watch_site):
    with watch_site() as s:
        s.live()
        s.w.daily("2026-12-09", text="첫째")
        s.beat()
        s.w.daily("2026-12-09", text="둘째")
        s.beat()
        assert counts(s)["daily"] == 1
        assert s.svc.store.daily_row("2026-12-09")["text"] == "첫째"
        assert s.w.lane(P.DAILY) == []


def test_prune_keeps_seen_and_daily(watch_site):
    with watch_site() as s:
        s.live()
        old = s.w.iso(s.clock() - 200 * 86400)
        s.w.events([s.w.line("state", ts=old, d={"state": "x"}), s.w.line("watch", ch=CH, ts=old, amount=1)])
        s.w.daily("2026-01-01")
        s.beat()
        before = counts(s)
        s.svc.prune_at = None
        s.beat()
        after = counts(s)
        assert after["events"] == 1  # 적립(400일)은 남고 그 밖(90일)은 지웠다
        assert after["seen"] == before["seen"] and after["daily"] == 1


def test_batch_limits_per_step(watch_site):
    with watch_site() as s:
        s.live()
        for _ in range(60):
            s.w.events([s.w.line("state", d={"state": "x"})])
        for _ in range(25):
            s.w.balances()
        for i in range(7):
            s.w.daily(f"2026-11-{i + 1:02d}")
        s.beat()
        c = counts(s)
        assert (c["events"], c["balances"], c["daily"]) == (50, 20, 5)
        s.beat()
        c = counts(s)
        assert (c["events"], c["balances"], c["daily"]) == (60, 25, 7)


def _guard_seq(s, lane="events"):
    return s.svc.guard.last.get(s.w.boot, {}).get(lane)


def _fix_version(s, name, lines):
    """판을 맞춘 작업기가 같은 이름의 파일을 맞는 판으로 다시 쓰고 hello가 바뀐 경우."""
    s.w.events([dict(x, v=P.VERSION) for x in lines], name=name)
    s.w.hello(worker="9.9.9")
    s.step(sec=5.1)
    s.beat()


def test_version_error_file_stops_lane_before_later_files(watch_site):
    """판 오류 파일 뒤에 정상 파일이 같은 바퀴에 있어도 뒤 파일을 받지 않는다(가드가 앞서 나가면 막힌 파일을 영영 잃는다)."""
    with watch_site() as s:
        s.live()
        first = [s.w.line("watch", ch=CH, amount=1, v=P.VERSION + 1)]
        name1 = s.w.events(first)
        name2 = s.w.events([s.w.line("watch", ch=CH, amount=2)])
        s.beat()
        assert "events" in s.svc.blocked
        assert counts(s)["events"] == 0 and _guard_seq(s) is None
        assert s.w.lane(P.EVENTS) == sorted([name1, name2])
        _fix_version(s, name1, first)
        assert "events" not in s.svc.blocked
        assert counts(s)["events"] == 2 and s.svc.dropped == {"bad": 0, "guard": 0, "dup": 0, "old": 0}
        assert s.w.lane(P.EVENTS) == []


def test_mixed_version_file_is_held_whole(watch_site):
    """한 파일에 판 오류 줄과 정상 줄이 섞이면 정상 줄도 받지 않고 파일째 보류한다. 풀린 뒤 모든 줄이 들어온다."""
    with watch_site() as s:
        s.live()
        lines = [s.w.line("watch", ch=CH, amount=1), s.w.line("watch", ch=CH, amount=2, v=P.VERSION + 1), b"{nope\n"]
        name = s.w.events(lines)
        later = s.w.events([s.w.line("watch", ch=CH, amount=3)])
        s.beat()
        s.beat()
        assert "events" in s.svc.blocked and counts(s)["events"] == 0 and _guard_seq(s) is None
        assert s.svc.dropped["bad"] == 0  # 보류한 파일의 틀린 줄은 받을 때 한 번만 센다
        assert s.w.lane(P.EVENTS) == sorted([name, later])
        _fix_version(s, name, lines[:2])
        assert counts(s)["events"] == 3 and s.svc.dropped == {"bad": 0, "guard": 0, "dup": 0, "old": 0}
        assert s.w.lane(P.EVENTS) == []


def test_version_error_balances_blocks_only_balances(watch_site):
    with watch_site() as s:
        s.live()
        seq = s.w.next_seq()
        s.w.write_raw(P.BALANCES, f"{s.w.boot}-{seq:010d}.json", json.dumps({"version": P.VERSION + 1, "boot": s.w.boot}).encode())
        s.w.balances(total=5)
        s.w.events([s.w.line("watch", ch=CH, amount=1)])
        s.beat()
        assert "balances" in s.svc.blocked and "events" not in s.svc.blocked
        assert counts(s)["balances"] == 0 and _guard_seq(s, "balances") is None
        assert counts(s)["events"] == 1 and len(s.w.lane(P.BALANCES)) == 2


# ---- 규약 판 올림 직후 옛 작업기 파일 ----
OLD_BOOT = "00000000000000a1"


def _old_line(s, typ="worker", v=None, seq=5, **kw):
    line = s.w.line(typ, v=P.VERSION - 1 if v is None else v, seq=seq, d={"state": "stop"}, **kw)
    return dict(line, boot=OLD_BOOT)


def _old_doc(s, lane, v=None):
    doc = {"version": P.VERSION - 1 if v is None else v, "boot": OLD_BOOT, "seq": 6, "src": {"db": "ab" * 8, "id": 1},
           "ts": s.w.iso(), "at": s.w.iso()}
    name = f"{OLD_BOOT}-{6:010d}.json"
    s.w.write_raw(lane, name, json.dumps(doc).encode())
    return name


def test_old_boot_lower_version_files_are_dropped_not_blocking(watch_site):
    """옛 작업기(지금 hello와 다른 boot, 낮은 판)가 종료하며 남긴 파일은 세 갈래 모두 막지 않고 버린 수로 센 뒤 지운다."""
    with watch_site() as s:
        s.live()
        old_ev = f"{OLD_BOOT}-{5:010d}.jsonl"
        s.w.events([_old_line(s)], name=old_ev)
        _old_doc(s, P.BALANCES)
        _old_doc(s, P.DAILY)
        s.w.events([s.w.line("watch", ch=CH, amount=1)])
        s.w.events([s.w.line("watch", ch=CH, amount=2)])
        s.w.balances(total=7)
        s.w.daily("2026-12-11")
        s.beat()
        assert s.svc.blocked == {}
        c = counts(s)
        assert c["events"] == 2 and c["balances"] == 1 and c["daily"] == 1
        assert s.w.lane(P.EVENTS) == [] and s.w.lane(P.BALANCES) == [] and s.w.lane(P.DAILY) == []
        assert s.svc.dropped == {"bad": 0, "guard": 0, "dup": 0, "old": 3}
        assert "규약 판 올림 전 작업기 기록을 버림: events" in s.log_text()
        assert "판이 맞지 않아" not in s.log_text()


def test_old_boot_higher_or_same_boot_lower_version_still_held(watch_site):
    """다른 boot라도 판이 지금보다 높으면, 또는 지금 boot의 낮은 판이면 지금처럼 파일째 보류한다."""
    with watch_site() as s:
        s.live()
        high = s.w.events([_old_line(s, v=P.VERSION + 1)], name=f"{OLD_BOOT}-{5:010d}.jsonl")
        s.beat()
        assert "events" in s.svc.blocked and high in s.w.lane(P.EVENTS) and s.svc.dropped["old"] == 0
    with watch_site() as s:
        s.live()
        same = s.w.events([s.w.line("watch", ch=CH, amount=1, v=P.VERSION - 1)])
        s.beat()
        assert "events" in s.svc.blocked and same in s.w.lane(P.EVENTS) and s.svc.dropped["old"] == 0


def test_old_file_held_while_hello_old_then_dropped_on_new_hello(watch_site):
    """갱신 순간: 옛 hello(낮은 판)만 있을 때는 지금 boot를 몰라 보류하고, 새 작업기 hello가 오면 다시 읽어 버린다."""
    with watch_site() as s:
        P.write_bytes(s.w.root, P.HELLO, json.dumps({"version": P.VERSION - 1, "boot": OLD_BOOT}).encode(), P.HELLO_MAX)
        old_ev = s.w.events([_old_line(s)], name=f"{OLD_BOOT}-{5:010d}.jsonl")
        s.step(sec=5.1)
        assert s.svc.code == "version" and s.svc.hello is None
        s.live()  # 새 작업기 hello(지금 판, 새 boot)
        s.w.events([s.w.line("watch", ch=CH, amount=1)])
        s.beat()
        assert s.svc.blocked == {} and old_ev not in s.w.lane(P.EVENTS)
        assert counts(s)["events"] == 1 and s.svc.dropped["old"] == 1


def test_old_boot_file_mixed_with_garbage_and_current_lines(watch_site):
    """옛 boot 파일의 깨진 줄은 틀린 줄로, 낮은 판 줄은 버린 수로 세고 파일을 지운다."""
    with watch_site() as s:
        s.live()
        s.w.events([_old_line(s), b"{nope\n", _old_line(s, seq=6)], name=f"{OLD_BOOT}-{5:010d}.jsonl")
        s.beat()
        assert s.svc.blocked == {} and s.w.lane(P.EVENTS) == []
        assert s.svc.dropped["old"] == 2 and s.svc.dropped["bad"] == 1
