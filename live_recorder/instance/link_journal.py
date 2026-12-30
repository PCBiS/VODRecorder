"""플랫폼의 제어 작업 의도와 결과. 파일 변경 전에 시작·단계를 커밋한다."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Literal, Mapping

from ..core import link

log = logging.getLogger("live_recorder.instance.link_journal")
Payload = dict[str, Any]


@dataclass(frozen=True)
class Job:
    kind: str
    operation_id: str
    digest: str
    generation: str
    phase: str
    intent: Payload
    result: Payload | None
    updated: float
    file_targets: bytes | None = None


@dataclass(frozen=True)
class Attempt:
    status: Literal["execute", "busy", "done"]
    job: Job


Recovery = Callable[[Job], Payload]


def _json(data: Payload) -> str:
    if not isinstance(data, dict):
        raise link.LinkError("format")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _job(row: sqlite3.Row) -> Job:
    result = row["result"]
    return Job(row["kind"], row["operation_id"], row["digest"], row["generation"], row["phase"],
               json.loads(row["intent"]), None if result is None else json.loads(result), row["updated"],
               row["file_targets"] if "file_targets" in row.keys() else None)


class LinkJournal:
    """한 플랫폼의 자료 폴더와 프로세스 세대에 묶인다. 기동 복구는 요청을 받기 전에 한 번만 부른다."""

    def __init__(self, directory: Path, generation: str) -> None:
        self.generation = generation
        self._lock = threading.Lock()
        path = directory / "link.sqlite3"
        directory.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            fd = os.open(path, flags)
            created = False
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, check_same_thread=False, isolation_level=None)
        try:
            self._db.row_factory = sqlite3.Row
            if not created:
                # 빈 파일과 표가 사라진 DB도 새 기록으로 덮지 않는다.
                self._db.execute("SELECT kind,operation_id,digest,generation,phase,intent,result,updated"
                                 " FROM operations LIMIT 0")
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS operations (kind TEXT NOT NULL, operation_id TEXT NOT NULL,"
                " digest TEXT NOT NULL, generation TEXT NOT NULL, phase TEXT NOT NULL, intent TEXT NOT NULL,"
                " result TEXT, updated REAL NOT NULL, file_targets BLOB, PRIMARY KEY(kind, operation_id))")
            # 폴더 아래 줄 수에 따라 의도 JSON이 커지지 않게 같은 트랜잭션의 별도 열에 둔다.
            if not any(row["name"] == "file_targets" for row in self._db.execute("PRAGMA table_info(operations)")):
                self._db.execute("ALTER TABLE operations ADD COLUMN file_targets BLOB")
        except BaseException:
            self.close()
            if created:  # 표를 만들지 못한 빈 파일을 남기면 다음 기동이 잃어버린 기록으로 본다
                path.unlink(missing_ok=True)
            raise

    def __enter__(self) -> LinkJournal:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def begin(self, kind: str, operation_id: str, body: Payload, intent: Payload) -> Attempt:
        """같은 본문을 다시 받으면 이미 확정한 결과나 진행 중 표시를 준다. 의도는 처음 것만 쓴다.

        실행을 허락받은 처리 함수가 결과를 적지 않고 예외로 끝나면 다음 기동의 복구 전까지 busy로 남는다.
        따라서 호출자는 성공·거부·예외를 포함해 실행 뒤 모든 경로에서 complete로 결과를 확정해야 한다.
        """
        if not kind or not operation_id:
            raise link.LinkError("operation_id")
        digest = hashlib.sha256(_json(body).encode()).hexdigest()
        with self._transaction() as db:
            row = db.execute("SELECT * FROM operations WHERE kind=? AND operation_id=?", (kind, operation_id)).fetchone()
            if row is not None:
                job = _job(row)
                if job.digest != digest:
                    raise link.LinkError("conflict")
                if job.result is not None:
                    return Attempt("done", job)
                if job.generation != self.generation:
                    raise link.LinkError("recovery_required")
                return Attempt("busy", job)
            now = time.time()
            db.execute("INSERT INTO operations(kind,operation_id,digest,generation,phase,intent,updated)"
                       " VALUES(?,?,?,?,?,?,?)", (kind, operation_id, digest, self.generation, "intent", _json(intent), now))
            return Attempt("execute", Job(kind, operation_id, digest, self.generation, "intent", intent, None, now))

    def advance(self, job: Job, phase: str, intent: Payload | None = None) -> None:
        """다음 단계에서 쓸 의도를 함께 바꿀 수 있다. 완료한 작업은 바꾸지 않는다."""
        if job.generation != self.generation or phase in ("done", "unknown"):
            raise link.LinkError("phase")
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE operations SET phase=?, intent=COALESCE(?,intent), file_targets=COALESCE(file_targets,?), updated=?"
                " WHERE kind=? AND operation_id=? AND generation=? AND digest=? AND result IS NULL",
                (phase, None if intent is None else _json(intent), job.file_targets, time.time(),
                 job.kind, job.operation_id, job.generation, job.digest))
            if changed.rowcount != 1:
                raise link.LinkError("phase")

    def complete(self, job: Job, result: Payload) -> None:
        if job.generation != self.generation:
            raise link.LinkError("phase")
        self._finish(job, _json(result), "unknown" if result.get("reason") == "unknown" else "done")

    def _finish(self, job: Job, result: str, phase: str) -> None:
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE operations SET phase=?, result=?, updated=?"
                " WHERE kind=? AND operation_id=? AND generation=? AND digest=? AND result IS NULL",
                (phase, result, time.time(), job.kind, job.operation_id, job.generation, job.digest))
            if changed.rowcount != 1:
                raise link.LinkError("phase")

    def recover(self, handlers: Mapping[str, Recovery]) -> None:
        """이전 세대의 미완료 작업만 넘긴다. 복구 결과를 적지 못하면 호출자가 기록에 의존하는 기능을 닫는다."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM operations WHERE result IS NULL AND generation<>? ORDER BY rowid",
                                    (self.generation,)).fetchall()
        for row in rows:
            job = _job(row)
            try:
                result = handlers[job.kind](job)
                encoded = _json(result)
            except Exception:
                result = {"reason": "unknown"}
                encoded = _json(result)
            unknown = result.get("reason") == "unknown"
            self._finish(job, encoded, "unknown" if unknown else "done")
            if unknown:
                log.warning("제어 작업의 결과를 확인할 수 없습니다", extra={"event": "link_recovery_unknown"})

    def prune(self, retention_seconds: float) -> int:
        """재시도 기간이 지난 확정 결과만 지운다. 미완료·판정 불가 줄은 자동으로 지우지 않는다."""
        if retention_seconds < 0:
            raise ValueError("retention_seconds")
        with self._transaction() as db:
            return db.execute("DELETE FROM operations WHERE phase='done' AND result IS NOT NULL AND updated<=?",
                              (time.time() - retention_seconds,)).rowcount
