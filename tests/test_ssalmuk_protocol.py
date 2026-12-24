"""/watchq 규약 판 1 적대 시험(표준 라이브러리와 pytest만). 건너뛰는 시험이 없어야 한다."""

from __future__ import annotations

import json
import os
import threading

import pytest

from ssalmuk_worker import protocol as P

HEX32 = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def q(tmp_path):
    root = tmp_path / "q"
    root.mkdir(mode=0o700)
    fd = P.open_root(root)
    yield root, fd
    os.close(fd)


def raw(root, name, body: bytes):
    (root / name).write_bytes(body)


# ---- 원자 쓰기 ----
def test_p1_write_limit_and_no_tmp_left(q):
    root, fd = q
    with pytest.raises(P.ProtocolError):
        P.write_json(fd, "a.json", {"x": "y" * 100}, 50)
    assert os.listdir(root) == []
    P.write_json(fd, "a.json", {"x": 1}, 100)
    assert json.loads((root / "a.json").read_text()) == {"version": P.VERSION, "x": 1}
    assert (root / "a.json").stat().st_mode & 0o777 == 0o600


def test_p1_concurrent_writers(q):
    root, fd = q
    errors = []

    def writer(n):
        try:
            for i in range(200):
                P.write_json(fd, "s.json", {"n": n, "i": i, "pad": "x" * 500}, 4096)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=writer, args=(n,)) for n in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    assert P.read_json(fd, "s.json", 4096)["i"] == 199
    assert [n for n in os.listdir(root) if n.endswith(".tmp")] == []


# ---- O_EXCL ----
def test_p2_hardlink_at_tmp_name_does_not_truncate(q, monkeypatch):
    root, fd = q
    (root / "victim").write_text("keep")
    monkeypatch.setattr(P.secrets, "token_hex", lambda n: "a" * (2 * n))
    os.link(root / "victim", root / f".x.json.{'a' * 16}.tmp")
    with pytest.raises(FileExistsError):
        P.write_json(fd, "x.json", {"a": 1}, 100)
    assert (root / "victim").read_text() == "keep"
    os.unlink(root / f".x.json.{'a' * 16}.tmp")
    os.symlink(root / "victim", root / f".x.json.{'a' * 16}.tmp")
    with pytest.raises(FileExistsError):
        P.write_json(fd, "x.json", {"a": 1}, 100)
    assert (root / "victim").read_text() == "keep"


# ---- 깨진 파일 ----
@pytest.mark.parametrize("body", [b"", b'{"version": 2', b"\xff\xfe{}", b"[1, 2]", b"5", b"\xef\xbb\xbf{\"version\": 1}"])
def test_p3_broken(q, body):
    root, fd = q
    raw(root, "c.json", body)
    with pytest.raises(P.ProtocolError):
        P.read_json(fd, "c.json", 1024)


# ---- 큰 파일 ----
def test_p4_size_limits(q):
    root, fd = q
    raw(root, "a.json", b'{"version":2,"x":"' + b"y" * 100 + b'"}')
    with pytest.raises(P.ProtocolError, match="too_large"):
        P.read_json(fd, "a.json", 50)
    with open(root / "sparse", "wb") as f:
        f.truncate(10 * 1024 * 1024)
    with pytest.raises(P.ProtocolError, match="too_large"):
        P.read_bytes(fd, "sparse", 1024)


def test_p4_reads_only_limit_plus_one(q, monkeypatch):
    root, fd = q
    raw(root, "a.bin", b"z" * 10)
    asked = []
    real = os.read
    monkeypatch.setattr(P.os, "read", lambda f, n: (asked.append(n), real(f, n))[1])
    assert P.read_bytes(fd, "a.bin", 10) == b"z" * 10
    assert max(asked) <= 11


# ---- 깊은 중첩 ----
@pytest.mark.parametrize("body", [b"[" * 200000, b'{"a":' * 100000])
def test_p5_depth_bomb(q, body):
    root, fd = q
    raw(root, "d.json", body)
    with pytest.raises(P.ProtocolError):
        P.read_json(fd, "d.json", 1 << 20)


def test_p5_depth_nine_rejected(q):
    root, fd = q
    d: dict = {"version": P.VERSION}
    cur = d
    for _ in range(8):
        cur["a"] = {}
        cur = cur["a"]
    raw(root, "d.json", json.dumps(d).encode())
    assert P.depth(d) == 9
    with pytest.raises(P.ProtocolError, match="too_deep"):
        P.read_json(fd, "d.json", 4096)


# ---- 링크 ----
def test_p6_links_and_special_files(q, tmp_path):
    root, fd = q
    (tmp_path / "secret.json").write_text('{"version":2}')
    os.symlink(tmp_path / "secret.json", root / "sym.json")
    os.link(tmp_path / "secret.json", root / "hard.json")
    os.mkfifo(root / "fifo.json")
    (root / "dir.json").mkdir()
    os.symlink("/dev/null", root / "null.json")
    for name in ("sym.json", "hard.json", "fifo.json", "dir.json", "null.json"):
        with pytest.raises(P.ProtocolError):
            P.read_json(fd, name, 1024)


def test_p6_subdir_links_refused(q, tmp_path):
    root, fd = q
    data = tmp_path / "data"
    (data / "secrets").mkdir(parents=True)
    keep = {data / "app.db": "db", data / "config.json": "{}", data / "secrets" / "chzzk-cookies.json": "c"}
    for p, t in keep.items():
        p.write_text(t)
    os.symlink(data, root / P.CMD)
    os.symlink(data / "secrets", root / P.EVENTS)
    os.symlink(data, root / P.CMD_DONE)
    for name in (P.CMD, P.EVENTS, P.CMD_DONE):
        with pytest.raises(P.ProtocolError, match=f"dir_not_safe:{name}"):
            P.ensure_dir(fd, name)
    for p, t in keep.items():
        assert p.read_text() == t


def test_p6_subdir_other_uid_refused(q, monkeypatch):
    root, fd = q
    (root / P.CMD).mkdir()
    monkeypatch.setattr(P.os, "getuid", lambda: os.stat(root).st_uid + 1)
    with pytest.raises(P.ProtocolError, match="dir_not_safe"):
        P.open_dir(fd, P.CMD)


def test_p6_tmp_and_part_names_not_followed(q, tmp_path, monkeypatch):
    root, fd = q
    target = tmp_path / "outside"
    target.write_text("keep")
    monkeypatch.setattr(P.secrets, "token_hex", lambda n: "b" * (2 * n))
    os.symlink(target, root / f".status.json.{'b' * 16}.tmp")
    with pytest.raises(OSError):
        P.write_json(fd, "status.json", {}, 1024)
    assert target.read_text() == "keep"


# ---- b read_bytes ----
def _deadline(fn, sec=2.0):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", _try(fn)), daemon=True)
    t.start()
    t.join(sec)
    assert not t.is_alive(), "멈춤"
    return out["r"]


def _try(fn):
    try:
        return fn()
    except P.ProtocolError as e:
        return e


def test_p6b_read_bytes_special(q, tmp_path):
    root, fd = q
    os.mkfifo(root / "shot.png")
    assert isinstance(_deadline(lambda: P.read_bytes(fd, "shot.png", P.SHOT_MAX)), P.ProtocolError)
    os.unlink(root / "shot.png")
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    os.symlink(tmp_path / "x.png", root / "shot.png")
    assert isinstance(_deadline(lambda: P.read_bytes(fd, "shot.png", P.SHOT_MAX)), P.ProtocolError)
    os.unlink(root / "shot.png")
    os.link(tmp_path / "x.png", root / "shot.png")
    assert isinstance(_deadline(lambda: P.read_bytes(fd, "shot.png", P.SHOT_MAX)), P.ProtocolError)
    os.unlink(root / "shot.png")
    with open(root / "shot.png", "wb") as f:
        f.truncate(P.SHOT_MAX + 1)
    assert isinstance(_deadline(lambda: P.read_bytes(fd, "shot.png", P.SHOT_MAX)), P.ProtocolError)
    os.unlink(root / "shot.png")
    (root / "shot.png").mkdir()
    assert isinstance(_deadline(lambda: P.read_bytes(fd, "shot.png", P.SHOT_MAX)), P.ProtocolError)


# ---- c 지울 수 없는 항목 ----
def test_p6c_directory_entries_ignored_once(q):
    root, fd = q
    (root / P.COOKIE_INBOX).mkdir()
    cmd = P.ensure_dir(fd, P.CMD)
    os.mkdir(f"{HEX32}.json", dir_fd=cmd)
    (root / P.CMD / "x.json").write_text("keep")
    ig = P.IgnoreList()
    results = [P.remove_entry(fd, P.COOKIE_INBOX, ig) for _ in range(10)]
    results += [P.remove_entry(cmd, f"{HEX32}.json", ig) for _ in range(10)]
    assert results.count("dir_new") == 2 and results.count("dir_seen") == 18
    assert (root / P.COOKIE_INBOX).is_dir() and (root / P.CMD / f"{HEX32}.json").is_dir()
    names, unmatched = P.list_names(cmd, P.CMD_NAME, 16)
    assert names == [f"{HEX32}.json"] and unmatched == 1
    assert (root / P.CMD / "x.json").read_text() == "keep"
    os.rmdir(root / P.COOKIE_INBOX)
    (root / P.COOKIE_INBOX).mkdir()  # 바뀐 항목은 다시 본다
    assert P.remove_entry(fd, P.COOKIE_INBOX, ig) == "dir_new"
    os.close(cmd)


# ---- 판 ----
@pytest.mark.parametrize("v", [None, 0, P.VERSION + 1, "1", str(P.VERSION), True])
def test_p7_version(q, v):
    root, fd = q
    d = {} if v is None else {"version": v}
    raw(root, "v.json", json.dumps(d).encode())
    with pytest.raises(P.ProtocolError, match="version"):
        P.read_json(fd, "v.json", 1024)


# ---- 형 ----
def test_p8_types():
    for bad in ("false", 0, 1, None):
        assert not P.is_flag(bad)
    assert P.is_flag(True) and P.is_flag(False)
    for bad in (True, 1.0, "1", float("nan"), float("inf")):
        assert P.integer(bad, 0, 10) is None
    assert P.integer(5, 0, 10) == 5 and P.integer(11, 0, 10) is None
    for bad in (float("nan"), float("inf"), True, "0.5"):
        assert P.num(bad, 0, 1) is None
    assert P.num(1, 0, 1) == 1.0


# ---- check_config ----
def good_config(**over):
    d = {"version": P.VERSION, "rev": 3, "account": "main", "channels": [{"id": HEX32, "name": "모라"}],
         "include_followings": True, "preempt": "immediate", "active_hours": "22:00-06:00", "quality": "lowest",
         "volume": 0.1, "claim_others": False, "notify_hourly": False, "notify_hour_elsewhere": False,
         "notify_accrual": True, "notify_hour_lost": False, "daily_summary": "00:05", "pin": "", "paused": False}
    d.update(over)
    return d


def test_p9_config_ok_and_defaults():
    c = P.check_config(good_config())
    assert c["rev"] == 3 and c["channels"][0]["id"] == HEX32 and c["notify_accrual"] is True
    c = P.check_config({"version": P.VERSION, "rev": 1, "account": "main"})
    for k, v in P.CONFIG_DEFAULTS.items():
        assert c[k] == v, k
    assert c["notify_accrual"] is False and c["notify_hour_lost"] is False  # 선택 알림 기본 끔
    assert c["daily_summary"] == "00:05" and c["quality"] == "lowest"


@pytest.mark.parametrize("change, code", [
    ({"mode": "xvfb"}, "unknown:mode"),
    ({"rev": None}, "type:rev"),
    ({"account": "sub"}, "range:account"),
    ({"channels": [{"id": f"{i:032x}", "name": ""} for i in range(21)]}, "range:channels"),
    ({"channels": [{"id": HEX32.upper(), "name": ""}]}, "range:channels"),
    ({"channels": [{"id": HEX32[:31], "name": ""}]}, "range:channels"),
    ({"channels": [{"id": HEX32, "name": ""}, {"id": HEX32, "name": "x"}]}, "range:channels"),
    ({"channels": [{"id": HEX32, "name": "가" * 81}]}, "range:channels"),
    ({"pin": 5}, "type:pin"),
    ({"pin": "xyz"}, "range:pin"),
    ({"quality": "1080p"}, "range:quality"),
    ({"daily_summary": "24:00"}, "range:daily_summary"),
    ({"paused": "false"}, "type:paused"),
    ({"notify_accrual": 1}, "type:notify_accrual"),
    ({"volume": 2}, "range:volume"),
])
def test_p9_config_rejects(change, code):
    d = good_config(**change)
    if change.get("rev", 0) is None:
        d.pop("rev")
        code = "missing:rev"
    with pytest.raises(P.Reject) as e:
        P.check_config(d)
    assert e.value.code == code


# ---- 큰 잔액 ----
def bal(**over):
    d = {"version": P.VERSION, "boot": "a" * 16, "seq": 1, "src": {"db": "b" * 16, "id": 1}, "ts": "2026-12-11T00:00:00+09:00",
         "total": 10, "count": 1, "channels": {HEX32: 10}, "last_event_src": 5, "truncated": False}
    d.update(over)
    return d


@pytest.mark.parametrize("v", [10**12 + 1, -1, True, 1.5])
def test_p10_balances_values(v):
    with pytest.raises(P.Reject):
        P.check_balances(bal(channels={HEX32: v}))


def test_p10_balances_bounds(q):
    P.check_balances(bal(total=10**13))
    with pytest.raises(P.Reject):
        P.check_balances(bal(total=10**13 + 1))
    root, fd = q
    raw(root, "b.json", b'{"version":2,"total":' + b"9" * 4301 + b"}")  # int 변환 한도(4300자리) 초과
    with pytest.raises(P.ProtocolError):
        P.read_json(fd, "b.json", 1 << 20)
    raw(root, "b.json", json.dumps(bal(total=int("9" * 4300))).encode())  # 한도 안: 읽히지만 범위 밖
    with pytest.raises(P.Reject):
        P.check_balances(P.read_json(fd, "b.json", 1 << 20))


# ---- 사건 줄 ----
def line(**over):
    d = {"v": P.VERSION, "boot": "a" * 16, "seq": 1, "src": {"db": "b" * 16, "id": 7}, "ts": "2026-12-11T00:00:00+09:00",
         "type": "watch", "ch": HEX32, "amount": 10, "balance": 100, "d": {"during": "x"}}
    d.update(over)
    return (json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def test_p11_event_lines():
    P.check_event_line(line(), "a" * 16)
    bad = [line(d={"x": "y" * 5000}), line(boot="A" * 16), line(type="nope"), line(d={"a": {"b": 1}}),
           line(d={f"k{i}": 1 for i in range(25)}), line(seq=0), line(seq=-1), line(seq=True),
           line(type="watch", d={"x": "가" * 301}), line(type="session_end", src={"db": "b" * 16, "sid": 1})]
    for b in bad:
        with pytest.raises(P.ProtocolError):
            P.check_event_line(b, "a" * 16)
    with pytest.raises(P.ProtocolError):
        P.check_event_line(line(), "c" * 16)  # 파일 이름의 boot와 다름
    P.check_event_line(line(type="notify", d={"kind": "login", "text": "가" * 900}), "a" * 16)
    with pytest.raises(P.ProtocolError):
        P.check_event_line(line(type="notify", d={"kind": "login", "text": "가" * 901}), "a" * 16)
    P.check_event_line(line(type="session_end", src={"db": "b" * 16, "id": 3}), "a" * 16)
    assert P.EVENT_FILE_LINES * P.EVENT_LINE_MAX <= P.EVENT_FILE_MAX


# ---- SeqGuard ----
def test_p12_seqguard():
    g = P.SeqGuard()
    b = "a" * 16
    assert g.accept(b, "events", 5) and g.accept(b, "events", 7)
    assert g.accept(b, "balances", 6)  # 다른 갈래 번호 때문에 생긴 빈 번호는 정상
    assert not g.accept(b, "events", 7) and not g.accept(b, "events", 6)
    assert g.accept("c" * 16, "events", 1)
    for i in range(8):
        g.accept(f"{i:016x}", "events", 1)
    assert b not in g.last and len(g.last) == 8
    g2 = P.SeqGuard(json.loads(json.dumps(g.state())))
    assert not g2.accept(f"{7:016x}", "events", 1)


# ---- check_busy ----
def busy(**over):
    d = {"version": P.VERSION, "seq": 3, "recording": [], "policy": "watch"}
    d.update(over)
    return d


def test_p13_busy_user_hold_forms():
    now = 1_800_000_000
    assert P.check_busy(busy())["hold"] == "none"
    assert P.check_busy(busy(user_hold=None))["hold"] == "none"
    for bad in (False, [], 5):
        b = P.check_busy(busy(user_hold=bad))
        assert b["hold"] == "invalid" and b["hold_error"] == "type"
    ok = [now + 60, "2027-01-15T08:00:00+09:00", "2027-01-15T08:00:00Z"]
    for u in ok:
        assert P.check_busy(busy(user_hold={"until": u, "reason": "user"}))["hold"] == "valid", u
    for u in (True, float(now), str(now), "2027-01-15T08:00:00", "2027-01-15T08:00:00.000000000+09:00:00"):
        b = P.check_busy(busy(user_hold={"until": u, "reason": "user"}))
        assert b["hold"] == "invalid" and b["hold_error"] == "type", u
    b = P.check_busy(busy(user_hold={"until": now + 60, "reason": "auto"}))
    assert b["hold_error"] == "reason"
    b = P.check_busy(busy(user_hold={"until": now + 60, "reason": "user", "x": 1}))
    assert b["hold_error"] == "type"
    assert P.judge_hold(now - 1, now) == "past" and P.judge_hold(now, now) == "past"
    assert P.judge_hold(now + 4 * 3600 + 300, now) is None
    assert P.judge_hold(now + 4 * 3600 + 301, now) == "range"
    b = P.check_busy(busy(policy="pause"))
    assert b["policy"] == "watch" and b["policy_unknown"] is True
    with pytest.raises(P.Reject):
        P.check_busy(busy(seq="3"))
    with pytest.raises(P.Reject):
        P.check_busy(busy(recording=["x"]))


# ---- cookie 나이 ----
def test_p14_cookie_age():
    now = 1_800_000_000
    assert P.cookie_age(now - 660, now, now) == "expired"
    assert P.cookie_age(now, now - 660, now) == "expired"
    assert P.cookie_age(now + 61, now, now) == "expired"
    assert P.cookie_age(now - 540, now - 540, now) == "ok"
    assert P.check_cookie_inbox({"version": P.VERSION, "at": now, "text": "x"})["text"] == "x"
    with pytest.raises(P.Reject):
        P.check_cookie_inbox({"version": P.VERSION, "at": True, "text": "x"})


# ---- check_cmd ----
def test_p15_cmd():
    now = 1_800_000_000.0
    cid = "c" * 32
    with pytest.raises(P.Reject):
        P.check_cmd({"version": P.VERSION, "id": "d" * 32, "name": "reload", "args": {}, "at": now}, cid, now)
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "capture", "args": {}, "at": now}, cid, now)[1] == "unknown"
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "test", "args": {"kind": "boom"}, "at": now}, cid, now,
                       True)[1] == "unknown"
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "reload", "args": {}, "at": now - 601}, cid, now)[1] == "expired"
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "reload", "args": {}, "at": now + 61}, cid, now)[1] == "expired"
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "test", "args": {"kind": "pause"}, "at": now}, cid, now)[1] == \
        "dev_only"
    c, code = P.check_cmd({"version": P.VERSION, "id": cid, "name": "test", "args": {"kind": "pause"}, "at": now}, cid, now, True)
    assert code is None and c["args"] == {"kind": "pause"}
    assert P.check_cmd({"version": P.VERSION, "id": cid, "name": "reload", "args": [], "at": now}, cid, now)[1] == "invalid"


# ---- 이름 ----
def test_p16_event_names(q):
    root, fd = q
    ev = P.ensure_dir(fd, P.EVENTS)
    good = f"{'a' * 16}-{1:010d}.jsonl"
    for n in (good, f".{'a' * 16}-{1:010d}.part", "a-1.jsonl", f"{'A' * 16}-{1:010d}.jsonl"):
        (root / P.EVENTS / n).write_text("")
    names, unmatched = P.list_names(ev, P.EVENT_NAME, 100)
    assert names == [good] and unmatched == 3
    assert not P.EVENT_NAME.fullmatch("../x") and P.open_dir is not None
    with pytest.raises(P.ProtocolError):
        P.open_dir(fd, "../x")
    os.close(ev)


# ---- 텍스트 ----
def test_p17_text():
    assert P.text("a\x00b\x1fc\x7fd\n", 100) == "abcd"
    assert P.text("a\nb\tc", 100, newlines=True) == "a\nbc"
    assert P.text("가나다라", 2) == "가나"
    assert P.text("x\ud800y", 10) == "xy"
    assert P.text(None, 5) == ""


def test_heartbeat_injected_clock():
    t = [100.0]
    hb = P.Heartbeat(lambda: t[0])
    assert hb.age() == float("inf")
    hb.see(5)
    t[0] = 131
    assert hb.age() == 31
    assert not hb.see(5) and hb.see(0)  # 작아져도 바뀜이다
    assert hb.age() == 0


def test_hold_label_kst():
    assert P.hold_label(1_800_000_000) == "쉬기 17:00까지"  # 2027-01-15 08:00 UTC
    assert len(P.hold_label(1_800_000_000)) <= 80


def test_live_hints_hello_feature_and_busy_tolerant():
    hello_base = {"version": P.VERSION, "boot": "0" * 16, "worker": "0.1", "core": "0.6.1",
                  "account": P.ACCOUNT, "dev": False, "started_at": "2026-12-13T00:00:00+09:00",
                  "commands": ["reload"], "events": ["watch"]}
    assert P.check_hello({**hello_base, "features": ["live_hint"]})["features"] == ["live_hint"]
    assert P.check_hello({**hello_base, "features": ["live_hint", "future_feat"]})["features"] == ["live_hint", "future_feat"]
    with pytest.raises(P.Reject):
        P.check_hello({**hello_base, "features": "live_hint"})

    cid1, cid2 = "a" * 32, "b" * 32
    # live 필드가 아예 잘못됐거나 일부 항목이 깨져도 busy.json 자체는 거절하지 않는다
    out_bad_field = P.check_busy({"version": P.VERSION, "seq": 1, "recording": [], "policy": "watch",
                                  "user_hold": None, "live": ["not", "dict"]})
    assert out_bad_field["live"] == {}
    out_partial = P.check_busy({
        "version": P.VERSION, "seq": 2, "recording": [cid1], "policy": "watch", "user_hold": None,
        "live": {
            "bad-id": {"open": True, "at": 100},
            cid1: {"open": True, "at": 1700000000},
            cid2: {"open": "yes", "at": 1700000000},
            "c" * 32: {"open": False, "at": True},
            "d" * 32: "bad",
        },
    })
    assert out_partial["recording"] == [cid1]
    assert out_partial["live"] == {cid1: {"open": True, "at": 1700000000}}
