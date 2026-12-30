"""봉투 재전송과 별개로 작업 번호의 실행·복구를 지킨다."""

import contextlib
import json
import logging
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from live_recorder.core import link
from test_link_http import call, envelope, make_gate, secret


def open_journal(path):
    from live_recorder.instance.link_journal import LinkJournal

    return LinkJournal(path, link.new_boot(time.time_ns()))


def test_busy_conflict_reuse_and_retention(tmp_path):
    with open_journal(tmp_path) as journal:
        assert (tmp_path / "link.sqlite3").stat().st_mode & 0o777 == 0o600
        assert journal._db.execute("PRAGMA synchronous").fetchone()[0] == 2
        body = {"path": "a", "op": "delete"}
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: journal.begin("delete", "id", body, {"src": "a"}), range(8)))
        assert sorted(r.status for r in results) == ["busy"] * 7 + ["execute"]
        job = next(r.job for r in results if r.status == "execute")
        with pytest.raises(link.LinkError, match="conflict"):
            journal.begin("delete", "id", {"path": "b"}, {})
        journal.advance(job, "moved", {"src": "a", "dest": "hold"})
        assert journal.begin("rename", "id", body, {}).status == "execute"
        assert journal.prune(0) == 0
        journal.complete(job, {"ok": True})
        with pytest.raises(link.LinkError):
            journal.complete(job, {"ok": False})
        done = journal.begin("delete", "id", {"op": "delete", "path": "a"}, {})
        assert done.status == "done" and done.job.result == {"ok": True}
        with pytest.raises(link.LinkError, match="conflict"):
            journal.begin("delete", "id", dict(body, path="b"), {})
        assert journal.prune(3600) == 0
        assert journal.prune(0) == 1
        assert journal.begin("rename", "id", body, {}).status == "busy"


def test_prior_generation_recovered_once_or_sealed_unknown(tmp_path, caplog):
    with open_journal(tmp_path) as first:
        for kind in ("rename", "button", "delete"):
            work = first.begin(kind, "1", {"path": "a"}, {"src": "a"})
            assert work.status == "execute"
        with contextlib.closing(sqlite3.connect(tmp_path / "link.sqlite3")) as reader:
            row = reader.execute("SELECT intent FROM operations WHERE kind='rename'").fetchone()
            assert json.loads(row[0]) == {"src": "a"}
        first.advance(work.job, "moved", {"dest": "hold"})
        first.recover({})
        assert first.begin("delete", "1", {"path": "a"}, {}).status == "busy"

    calls = []

    def recover(job):
        calls.append((job.kind, job.phase, job.intent))
        return {"ok": True}

    def fail(job):
        raise RuntimeError("do-not-log")

    with open_journal(tmp_path) as second, caplog.at_level(logging.WARNING):
        with pytest.raises(link.LinkError, match="recovery_required"):
            second.begin("delete", "1", {"path": "a"}, {})
        second.recover({"delete": recover, "button": fail})
        assert calls == [("delete", "moved", {"dest": "hold"})]
        assert "do-not-log" not in caplog.text
        assert sum(getattr(r, "event", "") == "link_recovery_unknown" for r in caplog.records) == 2
        with pytest.raises(link.LinkError):
            second.advance(work.job, "late")

    with open_journal(tmp_path) as third:
        third.recover({"delete": recover, "button": recover, "rename": recover})
        assert len(calls) == 1
        for kind in ("delete", "button", "rename"):
            result = third.begin(kind, "1", {"path": "a"}, {})
            assert result.status == "done"
            assert result.job.result == ({"ok": True} if kind == "delete" else {"reason": "unknown"})


def test_new_envelope_reuses_result_but_same_envelope_is_refused(tmp_path):
    key = secret()
    gate, endpoint = make_gate(key)
    runs = []
    with open_journal(tmp_path) as journal:
        def handle(platform, data):
            attempt = journal.begin("button", data["press_id"], data, {})
            if attempt.status == "done":
                return attempt.job.result
            assert attempt.status == "execute"
            runs.append(platform)
            answer = dict(handled=True, press_id=data["press_id"])
            journal.complete(attempt.job, answer)
            return answer

        endpoint.register("button_press", handle)
        first = envelope(key)
        assert call(gate, first)[0] == 200
        assert call(gate, first)[0] == 401
        assert call(gate, envelope(key))[0] == 200
        assert runs == ["demo"]


def test_intent_survives_abrupt_exit(tmp_path):
    code = """
import os, sys, time
from pathlib import Path
from live_recorder.core import link
from live_recorder.instance.link_journal import LinkJournal

journal = LinkJournal(Path(sys.argv[1]), link.new_boot(time.time_ns()))
assert journal.begin("move", "1", {}, {"ino": 42}).status == "execute"
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=20)
    with open_journal(tmp_path) as journal:
        journal.recover({"move": lambda job: {"seen": job.intent["ino"]}})
        assert journal.begin("move", "1", {}, {}).job.result == {"seen": 42}


def test_handler_exception_leaves_work_busy_until_restart(tmp_path):
    with open_journal(tmp_path) as journal:
        with pytest.raises(RuntimeError):
            assert journal.begin("move", "id", {}, {}).status == "execute"
            raise RuntimeError
        assert journal.begin("move", "id", {}, {}).status == "busy"
        # 처리 함수를 붙일 때 두 상태의 관계를 호출 지점에서 알 수 있어야 한다.
        contract = journal.begin.__doc__ or ""
        assert "busy" in contract and "complete" in contract
    with open_journal(tmp_path) as restarted:
        restarted.recover({})
        assert restarted.begin("move", "id", {}, {}).job.result == {"reason": "unknown"}


def test_prune_preserves_unknown_even_when_retention_has_elapsed(tmp_path):
    with open_journal(tmp_path) as journal:
        journal.begin("delete", "1", {}, {"src": "a"})
    with open_journal(tmp_path) as restarted:
        restarted.recover({})
        assert restarted.prune(0) == 0
        attempt = restarted.begin("delete", "1", {}, {})
        assert attempt.status == "done" and attempt.job.result == {"reason": "unknown"}


def test_failed_creation_leaves_no_empty_record(tmp_path, monkeypatch):
    from live_recorder.instance import link_journal

    def full(directory, generation):
        class Full(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith("CREATE TABLE"):
                    raise sqlite3.OperationalError("disk full")
                return super().execute(sql, *args)

        connect = sqlite3.connect
        with monkeypatch.context() as patch:
            patch.setattr(link_journal.sqlite3, "connect", lambda *a, **k: connect(*a, factory=Full, **k))
            return link_journal.LinkJournal(directory, generation)

    with pytest.raises(sqlite3.OperationalError):
        full(tmp_path, "1.a")
    assert not (tmp_path / "link.sqlite3").exists()
    with open_journal(tmp_path) as journal:   # 공간이 생긴 다음 기동에서는 새로 만든다
        journal.begin("test", "1", {}, {})
    kept = (tmp_path / "link.sqlite3").read_bytes()
    with pytest.raises(sqlite3.OperationalError):
        full(tmp_path, "2.a")
    assert (tmp_path / "link.sqlite3").read_bytes() == kept   # 이미 있던 기록은 지우지 않는다


def test_older_journal_preserves_unscoped_intent(tmp_path):
    with contextlib.closing(sqlite3.connect(tmp_path / "link.sqlite3")) as db:
        db.execute("CREATE TABLE operations (kind TEXT, operation_id TEXT, digest TEXT, generation TEXT,"
                   "phase TEXT, intent TEXT, result TEXT, updated REAL, PRIMARY KEY(kind,operation_id))")
        db.execute("INSERT INTO operations VALUES('file_change','1','old','first','ready','{}',NULL,1)")
        db.commit()
    with open_journal(tmp_path) as journal:
        recovered = []
        journal.recover({"file_change": lambda job: recovered.append(job) or {"ok": True}})
        assert recovered[0].file_targets is None and recovered[0].intent == {}
        assert journal.begin("file_change", "2", {}, {}).status == "execute"
