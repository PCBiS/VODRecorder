"""마무리 성공의 후처리 인계."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
from pathlib import Path

import pytest

from live_recorder import cli
from live_recorder.core import store as st
from live_recorder.core.config import AppConfig, Settings
from live_recorder.core.pathguard import guard
from live_recorder.instance import scope
from live_recorder.recording import finalize as finalize_mod
from live_recorder.recording.engine import Engine
from live_recorder.recording.finalize import Finalizer

from test_finalize import make_part, script


def _set_scope(monkeypatch: pytest.MonkeyPatch, platform: str | None, *, attached: bool = False) -> None:
    monkeypatch.setattr(scope, "_scope", scope.Scope(platform, hub=False, attached=attached))


def _make_platform_store(tmp_path: Path, platform: str = "chzzk") -> tuple[AppConfig, st.Store]:
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=platform)
    store = st.Store(cfg.db_path, cfg.record_root)
    return cfg, store


def _create_channel_and_session(
    store: st.Store,
    cfg: AppConfig,
    *,
    platform: str = "chzzk",
    channel_id: str = "c" * 32,
    part_path: Path,
    final_path: Path,
    finalize_status: str = "pending",
    output_path: Path | None = None,
    finalize_retries: int = 0,
) -> int:
    folder = final_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    if store.get_channel(channel_id, platform) is None:
        store.add_channel(
            channel_id, "채널", str(folder), quality="best",
            extension=".mp4", auto_record=True, platform=platform,
        )
    sid = store.create_session(
        platform=platform, channel_id=channel_id, part_path=str(part_path), final_path=str(final_path),
        finalize_status=finalize_status, output_path=str(output_path) if output_path else None,
        finalize_retries=finalize_retries,
    )
    store.update_session(sid, ended_at=st.now_iso(), end_reason="broadcast_end", bytes=1024)
    return sid


def _has_table(db_path: Path, name: str) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    finally:
        conn.close()


# ---- 1. 저장소 함수와 마무리 기록 ----


def test_finish_finalize_transaction_atomicity(tmp_path, monkeypatch):
    """기록과 인계가 함께 있거나 함께 없다(트랜잭션 중간 실패)."""
    _set_scope(monkeypatch, "chzzk")
    cfg, store = _make_platform_store(tmp_path)
    try:
        out = cfg.record_root / "chzzk" / "ch" / "video.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"video-bytes")
        sid = _create_channel_and_session(store, cfg, part_path=Path(str(out) + ".part"), final_path=out)
        stat_res = os.lstat(out)
        handoff = {"path": "chzzk/ch/video.mp4", "size": stat_res.st_size, "mtime_ns": stat_res.st_mtime_ns, "kind": "recording"}

        # 중간 실패 유도: handoffs INSERT에서 강제 실패
        store._db.execute(
            "CREATE TRIGGER fail_handoff_insert BEFORE INSERT ON handoffs"
            " BEGIN SELECT RAISE(ABORT, 'inject_fail'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="inject_fail"):
            store.finish_finalize(sid, "done", "성공", out, handoff=handoff)

        # 세션 상태도 롤백되어 pending 그대로이고 인계 줄도 없다
        assert store.get_session(sid)["finalize_status"] == "pending"
        assert store.get_session(sid)["output_path"] is None
        assert store.list_handoffs() == []

        # 트리거 제거 뒤 다시 실행하면 세션과 인계 줄이 함께 기록된다
        store._db.execute("DROP TRIGGER fail_handoff_insert")
        key = store.finish_finalize(sid, "done", "성공", out, handoff=handoff)
        assert key == f"chzzk:{sid}:0"
        row = store.get_session(sid)
        assert row["finalize_status"] == "done" and row["output_path"] == str(out)
        h = store.get_handoff(key)
        assert h is not None
        assert (h["session_id"], h["path"], h["size"], h["mtime_ns"], h["kind"], h["state"]) == (
            sid, "chzzk/ch/video.mp4", stat_res.st_size, stat_res.st_mtime_ns, "recording", "pending",
        )
    finally:
        store.close()


def test_already_complete_path_creates_handoff(tmp_path, tools, monkeypatch):
    """이미 완성본이 있는 길에서도 마무리 성공과 인계 줄이 함께 생긴다."""
    _set_scope(monkeypatch, "chzzk")
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec",
                    platform="chzzk", ffmpeg=tools[0], ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        final = cfg.record_root / "chzzk" / "ch" / "already.mp4"
        part = Path(str(final) + ".part")
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(b"already-finished-data")
        sid = _create_channel_and_session(store, cfg, part_path=part, final_path=final)

        status = asyncio.run(Finalizer(cfg, store).finalize_session(sid))
        assert status == "done"
        row = store.get_session(sid)
        assert row["finalize_status"] == "done" and "이미 완성본" in row["finalize_detail"]
        h = store.get_handoff(f"chzzk:{sid}:0")
        assert h is not None
        st_info = os.lstat(final)
        assert (h["path"], h["size"], h["mtime_ns"], h["state"]) == (
            "chzzk/ch/already.mp4", st_info.st_size, st_info.st_mtime_ns, "pending",
        )
    finally:
        store.close()


def test_web_and_cli_refinalize_create_handoff_with_retry_1(tmp_path, media, tools, monkeypatch):
    """웹(엔진 refinalize)과 명령줄(cli refinalize) 다시 마무리가 모두 횟수 1 키로 인계 줄을 남긴다."""
    _set_scope(monkeypatch, "chzzk")
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec",
                    platform="chzzk", ffmpeg=tools[0], ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        # 1) 웹 경로(Engine.refinalize)
        folder = cfg.record_root / "chzzk" / "ch"
        part1, final1 = make_part(media, folder, "web_retry.mp4", count=10)
        raw1 = folder / "web_retry.raw.mp4"
        part1.rename(raw1)
        sid1 = _create_channel_and_session(
            store, cfg, part_path=part1, final_path=final1, finalize_status="failed", output_path=raw1,
        )
        engine = Engine(cfg)
        engine.store = store
        engine.finalizer = Finalizer(cfg, store)

        async def run_web_refinalize() -> str:
            msg = await engine.refinalize(sid1)
            if engine._finalize_tasks:
                await asyncio.gather(*list(engine._finalize_tasks))
            return msg

        msg = asyncio.run(run_web_refinalize())
        assert "다시 마무리를 시작" in msg
        assert store.get_session(sid1)["finalize_status"] == "done"
        h1 = store.get_handoff(f"chzzk:{sid1}:1")
        assert h1 is not None and h1["path"] == "chzzk/ch/web_retry.mp4" and h1["state"] == "pending"
        assert store.get_handoff(f"chzzk:{sid1}:0") is None

        # 2) 명령줄 경로(cli.cmd_refinalize, 서버 미실행 직접 실행)
        part2, final2 = make_part(media, folder, "cli_retry.mp4", count=10)
        raw2 = folder / "cli_retry.raw.mp4"
        part2.rename(raw2)
        sid2 = _create_channel_and_session(
            store, cfg, part_path=part2, final_path=final2, finalize_status="failed", output_path=raw2,
        )
    finally:
        store.close()

    rc = cli.cmd_refinalize(cfg, argparse.Namespace(session_id=sid2))
    assert rc == 0
    store2 = st.Store(cfg.db_path, cfg.record_root)
    try:
        h2 = store2.get_handoff(f"chzzk:{sid2}:1")
        assert h2 is not None and h2["path"] == "chzzk/ch/cli_retry.mp4" and h2["state"] == "pending"
        assert store2.get_handoff(f"chzzk:{sid2}:0") is None
    finally:
        store2.close()


def test_roleless_store_has_no_handoffs_table(tmp_path, media, tools, monkeypatch):
    """역할 없는 실행에는 handoffs 표도 줄도 생기지 않고 저장소 판도 그대로다."""
    _set_scope(monkeypatch, None)
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", ffmpeg=tools[0], ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        assert st.SCHEMA_VERSION == 5
        assert not _has_table(cfg.db_path, "handoffs")
        part, final = make_part(media, cfg.record_root / "ch", "plain.mp4", count=10)
        sid = _create_channel_and_session(store, cfg, part_path=part, final_path=final)
        status = asyncio.run(Finalizer(cfg, store).finalize_session(sid))
        assert status == "done"
        assert store.get_session(sid)["finalize_status"] == "done"
        assert not _has_table(cfg.db_path, "handoffs")
        assert store.pending_handoffs() == []
    finally:
        store.close()


def test_failed_skipped_and_shutdown_create_no_handoff(tmp_path, media, tools, monkeypatch):
    """실패·건너뜀·종료 중단에서는 인계 줄이 생기지 않는다."""
    _set_scope(monkeypatch, "chzzk")
    fake_fail = script(tmp_path / "ffmpeg-fail", "echo boom >&2\nexit 1\n")
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec",
                    platform="chzzk", ffmpeg=fake_fail, ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        folder = cfg.record_root / "chzzk" / "ch"
        # 실패
        p1, f1 = make_part(media, folder, "fail.mp4", count=10)
        s1 = _create_channel_and_session(store, cfg, part_path=p1, final_path=f1)
        assert asyncio.run(Finalizer(cfg, store).finalize_session(s1)) == "failed"

        # 건너뜀(빈 파일)
        f2 = folder / "empty.mp4"
        p2 = Path(str(f2) + ".part")
        p2.write_bytes(b"")
        s2 = _create_channel_and_session(store, cfg, part_path=p2, final_path=f2)
        assert asyncio.run(Finalizer(cfg, store).finalize_session(s2)) == "skipped"

        # 종료 중단(closing=True 상태로 실패 -> pending)
        p3, f3 = make_part(media, folder, "closing.mp4", count=10)
        s3 = _create_channel_and_session(store, cfg, part_path=p3, final_path=f3)
        fz = Finalizer(cfg, store)

        async def run_closing():
            orig_finalize = fz._finalize

            async def wrapped(*args, **kwargs):
                res = await orig_finalize(*args, **kwargs)
                fz.closing = True
                return res

            monkeypatch.setattr(fz, "_finalize", wrapped)
            return await fz.finalize_session(s3)

        assert asyncio.run(run_closing()) == "pending"
        assert store.list_handoffs() == []
    finally:
        store.close()


def test_missing_session_and_same_key_behavior(tmp_path, monkeypatch):
    """세션 줄이 없으면 넣지 않고, 같은 키는 동일하면 유지·다르면 pending으로 되돌린다."""
    _set_scope(monkeypatch, "chzzk")
    cfg, store = _make_platform_store(tmp_path)
    try:
        # 없는 세션 번호
        assert store.finish_finalize(9999, "done", "ok", "/x",
                                     handoff={"path": "chzzk/a.mp4", "size": 10, "mtime_ns": 100}) is None
        assert store.list_handoffs() == []

        out = cfg.record_root / "chzzk" / "ch" / "same.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"12345")
        sid = _create_channel_and_session(store, cfg, part_path=Path(str(out) + ".part"), final_path=out)
        k = store.finish_finalize(sid, "done", "ok", out,
                                  handoff={"path": "chzzk/ch/same.mp4", "size": 5, "mtime_ns": 1000}, now=100.0)
        assert k == f"chzzk:{sid}:0"
        assert store.mark_handoff_accepted(k, path="chzzk/ch/same.mp4", size=5, mtime_ns=1000, job="job-1", now=110.0)

        # 같은 경로·크기·시각 -> 그대로(accepted, job-1 유지)
        store.finish_finalize(sid, "done", "ok", out,
                              handoff={"path": "chzzk/ch/same.mp4", "size": 5, "mtime_ns": 1000}, now=120.0)
        h = store.get_handoff(k)
        assert h["state"] == "accepted" and h["job"] == "job-1" and h["finished_at"] == 110.0

        # 크기가 다름 -> 새 값으로 바꾸고 pending으로 되돌림
        store.finish_finalize(sid, "done", "ok", out,
                              handoff={"path": "chzzk/ch/same.mp4", "size": 99, "mtime_ns": 1000}, now=130.0)
        h2 = store.get_handoff(k)
        assert h2["state"] == "pending" and h2["size"] == 99 and h2["job"] is None and h2["finished_at"] is None

        # 보내는 사이 줄이 바뀌었으면 옛 값으로 받은 답은 새 줄에 적지 않는다(새 줄이 보내지지 않고 끝난다)
        for mark in (store.mark_handoff_accepted, store.mark_handoff_rejected):
            for old in (dict(size=5), dict(mtime_ns=999), dict(path="chzzk/ch/old.mp4")):
                assert mark(k, **{"path": "chzzk/ch/same.mp4", "size": 99, "mtime_ns": 1000, **old}) is False
        assert [x["key"] for x in store.pending_handoffs()] == [k]

        # 성공이 아닌 끝 상태는 잰 값이 있어도 줄을 만들지 않는다
        sid2 = _create_channel_and_session(store, cfg, part_path=Path(str(out) + ".part"), final_path=out)
        store.finish_finalize(sid2, "failed", "x", out, handoff={"path": "chzzk/ch/same.mp4", "size": 5, "mtime_ns": 1})
        assert store.get_handoff(f"chzzk:{sid2}:0") is None
    finally:
        store.close()


def test_unmeasurable_symlink_and_outside_root_warn_and_keep_done(tmp_path, tools, monkeypatch, caplog):
    """심볼릭 링크·루트 밖·없는 파일이면 마무리 성공은 그대로 적고 인계 줄만 빼며 경고를 남긴다."""
    _set_scope(monkeypatch, "chzzk")
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec",
                    platform="chzzk", ffmpeg=tools[0], ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        # 1) 심볼릭 링크 완성본(같은 플랫폼 폴더 안을 가리켜도 링크를 따라가지 않고 건너뛴다)
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(b"outside-content")
        inside_target = cfg.record_root / "chzzk" / "ch" / "target.mp4"
        inside_target.parent.mkdir(parents=True, exist_ok=True)
        inside_target.write_bytes(b"inside-content")
        link_final = cfg.record_root / "chzzk" / "ch" / "sym.mp4"
        link_final.symlink_to(inside_target)
        sid = _create_channel_and_session(store, cfg, part_path=Path(str(link_final) + ".part"), final_path=link_final)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="live_recorder.finalize"):
            status = asyncio.run(Finalizer(cfg, store).finalize_session(sid))
        assert status == "done"
        assert store.get_session(sid)["finalize_status"] == "done"
        assert store.list_handoffs() == []
        assert any(getattr(r, "event", None) == "handoff_skipped" and getattr(r, "reason", None) == "not_regular"
                   for r in caplog.records)

        # 2) 루트 밖 파일 직접 측정
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="live_recorder.finalize"):
            assert finalize_mod._measure_handoff(cfg.record_root, outside, "chzzk") is None
        assert any(getattr(r, "event", None) == "handoff_skipped" and getattr(r, "reason", None) == "outside_root"
                   for r in caplog.records)

        # 2-1) 중간 폴더가 링크면 녹화 루트 안을 가리켜도 건너뛴다
        (cfg.record_root / "chzzk" / "alias").symlink_to(inside_target.parent, target_is_directory=True)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="live_recorder.finalize"):
            assert finalize_mod._measure_handoff(
                cfg.record_root, cfg.record_root / "chzzk" / "alias" / "target.mp4", "chzzk") is None
        assert [getattr(r, "reason", None) for r in caplog.records] == ["symlink"]

        # 3) 없는 파일 직접 측정
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="live_recorder.finalize"):
            assert finalize_mod._measure_handoff(cfg.record_root, cfg.record_root / "chzzk" / "ch" / "nope.mp4", "chzzk") is None
        assert any(getattr(r, "event", None) == "handoff_skipped" and getattr(r, "reason", None) == "stat_failed"
                   for r in caplog.records)
    finally:
        store.close()


def test_measure_runs_while_holding_reservation(tmp_path, tools, monkeypatch):
    """파일 크기·시각 재기는 트랜잭션 밖에서 자리 잠금을 쥔 동안 실행된다."""
    _set_scope(monkeypatch, "chzzk")
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec",
                    platform="chzzk", ffmpeg=tools[0], ffprobe=tools[1])
    store = st.Store(cfg.db_path, cfg.record_root)
    try:
        final = cfg.record_root / "chzzk" / "ch" / "held.mp4"
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(b"held-bytes")
        sid = _create_channel_and_session(store, cfg, part_path=Path(str(final) + ".part"), final_path=final)

        seen_held: list[bool] = []
        orig_measure = finalize_mod._measure_handoff

        def spy_measure(record_root, output, platform_id):
            seen_held.append(output in guard.paths())
            return orig_measure(record_root, output, platform_id)

        monkeypatch.setattr(finalize_mod, "_measure_handoff", spy_measure)
        assert asyncio.run(Finalizer(cfg, store).finalize_session(sid)) == "done"
        assert seen_held == [True]
        assert final not in guard.paths()
    finally:
        store.close()


# ---- 2. 허브 수신 쪽과 저장소 ----


def _make_hub(tmp_path: Path, *platforms: str, now_ref: list[float] | None = None):
    import secrets as sec
    from live_recorder.core import link
    from live_recorder.hub.handoffs import HubHandoffs
    from live_recorder.hub.peers import Peer
    from live_recorder.hub.statelink import StateReceiver
    from live_recorder.hub.store import HubStore

    now_box = now_ref if now_ref is not None else [1_800_000_000.0]
    peers = {p: Peer(p, "http", "127.0.0.1", 8080, link.Secret.from_text(sec.token_urlsafe(36)))
             for p in (platforms or ("chzzk", "cime"))}
    db_path = tmp_path / "hub" / "hub.sqlite3"
    store = HubStore(db_path)
    receiver = StateReceiver(peers, store, clock=lambda: now_box[0])
    handoffs = HubHandoffs(store, receiver, clock=lambda: now_box[0])
    return db_path, peers, store, receiver, handoffs, now_box


def _send_handoff_raw(receiver, peer_obj, payload: dict, *, now: float = 1_800_000_000.0):
    import json
    import uuid
    from live_recorder.core import link

    wire = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_id = uuid.uuid4().hex
    sig = link.sign(
        peer_obj.secret, direction=link.PLATFORM_TO_HUB, platform=peer_obj.platform,
        method="POST", path=link.HANDOFF_PATH, ts=int(now), request_id=req_id, body=wire,
    )
    headers = {
        link.HEADER_VERSION: str(link.LINK_VERSION),
        link.HEADER_PLATFORM: peer_obj.platform,
        link.HEADER_TIME: str(int(now)),
        link.HEADER_REQUEST: req_id,
        link.HEADER_SIGNATURE: sig,
    }
    pairs = [(k.lower(), v) for k, v in headers.items()]
    out_wire, _ = receiver.endpoint.handle(link.HANDOFF_PATH, lambda name: [v for k, v in pairs if k == name.lower()], wire)
    return json.loads(out_wire)


@pytest.mark.parametrize("configured", [False, True], ids=["no-postproc", "worker-unavailable"])
def test_hub_finishes_handoffs_at_receipt_only_without_postproc(tmp_path, monkeypatch, configured):
    from live_recorder.hub import postproc, statelink, webapp
    from live_recorder.hub.context import HubContext
    from live_recorder.hub.store import HANDOFF_RETENTION_SECONDS, HubStore
    from live_recorder.postproc.client import QUEUE_ENV
    from test_hub_web import peer

    if configured:
        monkeypatch.setenv(QUEUE_ENV, str(tmp_path / "없는 작업기 폴더"))
    else:
        monkeypatch.delenv(QUEUE_ENV, raising=False)
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False)
    cfg.hub_db_path.parent.mkdir(parents=True)
    peers = {"chzzk": peer("chzzk")}
    store = HubStore(cfg.hub_db_path)
    now = 1_800_000_000.0
    try:
        receiver = statelink.StateReceiver(peers, store, clock=lambda: now)
        ctx = HubContext(cfg=cfg, store=store, peers=peers, receiver=receiver)
        ctx.postproc = postproc.build(cfg, receiver)
        if configured:
            assert ctx.postproc is not None and ctx.postproc.queue is None
        else:
            assert ctx.postproc is None
        webapp.create_app(ctx)
        payload = {"key": "chzzk:10:0", "session": 10, "path": "chzzk/ch/a.mp4",
                   "size": 4096, "mtime_ns": 123456789, "kind": "recording"}
        for _ in range(2):
            assert _send_handoff_raw(receiver, peers["chzzk"], payload, now=now) == {
                "key": payload["key"], "accepted": True,
            }
        with sqlite3.connect(cfg.hub_db_path) as db:
            rows = db.execute("SELECT state, finished_at, received_at FROM handoffs").fetchall()
        assert len(rows) == 1
        state, finished_at, received_at = rows[0]
        assert (state, finished_at) == (("pending", None) if configured else ("skipped", received_at))
        assert len(store.next_handoffs(10)) == int(configured)
        assert store.prune_handoffs(received_at + HANDOFF_RETENTION_SECONDS) == int(not configured)
    finally:
        store.close()


def test_hub_handoff_idempotent_on_lost_reply(tmp_path):
    """답을 잃은 뒤 같은 인계를 다시 보내도 허브 줄은 하나만 남는다."""
    _, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    try:
        assert "handoff" in receiver.endpoint.features
        payload = {"key": "chzzk:10:0", "session": 10, "path": "chzzk/ch/a.mp4",
                   "size": 4096, "mtime_ns": 123456789, "kind": "recording"}
        r1 = _send_handoff_raw(receiver, peers["chzzk"], payload, now=now_box[0])
        r2 = _send_handoff_raw(receiver, peers["chzzk"], payload, now=now_box[0])
        assert r1 == {"key": "chzzk:10:0", "accepted": True}
        assert r2 == {"key": "chzzk:10:0", "accepted": True}
        rows = store.next_handoffs(10)
        assert len(rows) == 1
        assert rows[0]["key"] == "chzzk:10:0"
    finally:
        store.close()


def test_hub_handoff_same_reply_after_hub_restart_including_job(tmp_path):
    """허브가 다시 떠도 같은 인계에 같은 답을 주고, job이 적혔으면 job을 싣는다."""
    from live_recorder.hub.handoffs import HubHandoffs
    from live_recorder.hub.statelink import StateReceiver
    from live_recorder.hub.store import HubStore

    db_path, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    payload = {"key": "chzzk:11:0", "session": 11, "path": "chzzk/ch/b.mp4",
               "size": 8192, "mtime_ns": 987654321, "kind": "recording"}
    try:
        r1 = _send_handoff_raw(receiver, peers["chzzk"], payload, now=now_box[0])
        assert r1 == {"key": "chzzk:11:0", "accepted": True}
        rows = store.next_handoffs(10)
        assert len(rows) == 1
        hid = rows[0]["id"]
    finally:
        store.close()

    # 허브 재기동 1: 아직 pending 상태
    store2 = HubStore(db_path)
    try:
        receiver2 = StateReceiver(peers, store2, clock=lambda: now_box[0])
        HubHandoffs(store2, receiver2, clock=lambda: now_box[0])
        r2 = _send_handoff_raw(receiver2, peers["chzzk"], payload, now=now_box[0])
        assert r2 == {"key": "chzzk:11:0", "accepted": True}
        assert len(store2.next_handoffs(10)) == 1
        assert store2.finish_handoff(hid, "job", job="enc-001", now=now_box[0]) is True
    finally:
        store2.close()

    # 허브 재기동 2: job이 적힌 뒤 다시 물으면 job을 실어 답한다
    store3 = HubStore(db_path)
    try:
        receiver3 = StateReceiver(peers, store3, clock=lambda: now_box[0])
        HubHandoffs(store3, receiver3, clock=lambda: now_box[0])
        r3 = _send_handoff_raw(receiver3, peers["chzzk"], payload, now=now_box[0])
        assert r3 == {"key": "chzzk:11:0", "accepted": True, "job": "enc-001"}
        assert store3.next_handoffs(10) == []
    finally:
        store3.close()


def test_hub_handoff_same_key_different_size_adds_new_row(tmp_path):
    """같은 키라도 크기·경로·시각 가운데 하나가 다르면 옛 줄을 남기고 새 줄을 더한다."""
    _, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    try:
        p1 = {"key": "chzzk:12:0", "session": 12, "path": "chzzk/ch/c.mp4",
              "size": 100, "mtime_ns": 500, "kind": "recording"}
        p2 = dict(p1, size=200)
        p3 = dict(p1, mtime_ns=600)
        p4 = dict(p1, path="chzzk/ch/c2.mp4")
        for p in (p1, p2, p3, p4):
            assert _send_handoff_raw(receiver, peers["chzzk"], p, now=now_box[0]) == {"key": "chzzk:12:0", "accepted": True}
        rows = store.next_handoffs(10)
        assert len(rows) == 4
        assert [(r["path"], r["size"], r["mtime_ns"]) for r in rows] == [
            ("chzzk/ch/c.mp4", 100, 500),
            ("chzzk/ch/c.mp4", 200, 500),
            ("chzzk/ch/c.mp4", 100, 600),
            ("chzzk/ch/c2.mp4", 100, 500),
        ]
    finally:
        store.close()


@pytest.mark.parametrize("bad", [
    {"key": "cime:1:0", "session": 1, "path": "chzzk/ch/a.mp4"},          # 다른 플랫폼 이름의 키
    {"key": "chzzk:1:0", "session": 1, "path": "cime/ch/a.mp4"},          # 다른 플랫폼 이름의 경로
    {"key": "chzzk:2:0", "session": 1, "path": "chzzk/ch/a.mp4"},         # 세션 번호 불일치
    {"key": "chzzk:01:0", "session": 1, "path": "chzzk/ch/a.mp4"},        # 비정규 숫자
    {"key": "chzzk:1:x", "session": 1, "path": "chzzk/ch/a.mp4"},         # 잘못된 횟수
    {"key": "chzzk:1", "session": 1, "path": "chzzk/ch/a.mp4"},           # 콜론 부족
    {"key": "chzzk:1:0", "session": 1, "path": "/chzzk/ch/a.mp4"},        # 절대 경로
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk/../cime/a.mp4"},    # ..
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk//a.mp4"},           # 빈 조각
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk/a.mp4/"},           # 끝 빈 조각
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk\\ch\\a.mp4"},       # 역빗금
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk/ch/a\x00.mp4"},     # NUL
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk/.hidden/a.mp4"},    # 점으로 시작하는 폴더
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk/.a.mp4"},           # 점으로 시작하는 파일
    {"key": "chzzk:1:0", "session": 1, "path": "chzzk"},                  # 플랫폼 폴더 자체
])
def test_hub_handoff_rejects_other_platform_key_and_path(tmp_path, bad):
    """다른 플랫폼 이름의 키·경로와 잘못된 형식은 예외 대신 accepted=False로 답한다."""
    _, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    try:
        payload = {"size": 10, "mtime_ns": 20, "kind": "recording", **bad}
        reply = _send_handoff_raw(receiver, peers["chzzk"], payload, now=now_box[0])
        assert reply == {"key": bad["key"], "accepted": False}
        assert store.next_handoffs(10) == []
    finally:
        store.close()


def test_hub_handoff_store_failure_raises_500(tmp_path, monkeypatch):
    """저장에 실패하면 받지 않은 것(500)으로 답해 플랫폼이 다시 보내게 한다."""
    from live_recorder.core.link_http import Refused

    _, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    try:
        def boom(**kwargs):
            raise sqlite3.OperationalError("disk full")

        monkeypatch.setattr(store, "record_handoff", boom)
        payload = {"key": "chzzk:5:0", "session": 5, "path": "chzzk/ch/a.mp4",
                   "size": 10, "mtime_ns": 20, "kind": "recording"}
        with pytest.raises(Refused) as caught:
            _send_handoff_raw(receiver, peers["chzzk"], payload, now=now_box[0])
        assert caught.value.status == 500
    finally:
        store.close()


def test_hub_store_next_and_finish_handoff_contract(tmp_path):
    """next_handoffs와 finish_handoff의 반환 형식·순서·1회 확정 규칙과 90일 보존 정리."""
    _, peers, store, receiver, _, now_box = _make_hub(tmp_path)
    try:
        t0 = 1_800_000_000.0
        now_box[0] = t0
        for i in (1, 2, 3):
            _send_handoff_raw(
                receiver, peers["chzzk"],
                {"key": f"chzzk:{i}:0", "session": i, "path": f"chzzk/ch/{i}.mp4",
                 "size": i * 10, "mtime_ns": i * 100, "kind": "recording"},
                now=now_box[0],
            )
            now_box[0] += 1.0

        batch = store.next_handoffs(2)
        assert len(batch) == 2
        assert [r["session"] for r in batch] == [1, 2]
        assert set(batch[0].keys()) == {"id", "platform", "key", "session", "path", "size", "mtime_ns", "kind", "received_at"}

        # finish_handoff: job / skipped, 한 번 끝난 줄은 바꾸지 않고 False
        id1, id2 = batch[0]["id"], batch[1]["id"]
        assert store.finish_handoff(id1, "job", job="j-1", now=t0 + 10.0) is True
        assert store.finish_handoff(id1, "skipped", now=t0 + 20.0) is False
        assert store.finish_handoff(id2, "skipped", job="j-x", now=t0 + 10.0) is True
        assert [tuple(r) for r in store._db.execute("SELECT state, job FROM handoffs ORDER BY id")] == [
            ("job", "j-1"), ("skipped", None), ("pending", None)]
        assert store.finish_handoff(id2, "job", job="j-2", now=t0 + 20.0) is False
        with pytest.raises(ValueError):
            store.finish_handoff(id1, "invalid")

        # 3번 줄만 pending으로 남는다
        rem = store.next_handoffs(10)
        assert [r["session"] for r in rem] == [3]

        # 90일 뒤 정리: 끝난 줄(1·2)만 지워지고 pending(3)은 남는다
        removed = store.prune_handoffs(t0 + 10.0 + 90 * 86400)
        assert removed == 2
        assert [r["session"] for r in store.next_handoffs(10)] == [3]
    finally:
        store.close()


# ---- 3. 플랫폼 전송 쪽과 양쪽 연동 ----


def _start_real_hub(tmp_path: Path, platform: str = "chzzk", *, with_handoffs: bool = True):
    import secrets as sec
    from live_recorder.core import link
    from live_recorder.hub.app import HubApp
    from live_recorder.hub.handoffs import HubHandoffs
    from live_recorder.hub.peers import Peer
    from live_recorder.hub.statelink import StateReceiver
    from live_recorder.hub.store import HubStore
    from test_hub_forward import Serve

    raw = sec.token_urlsafe(36)
    secret = link.Secret.from_text(raw)
    peer_obj = Peer(platform, "http", "127.0.0.1", 1, secret)
    hub_store = HubStore(tmp_path / "hub" / "hub.sqlite3")
    receiver = StateReceiver({platform: peer_obj}, hub_store)
    handoffs = HubHandoffs(hub_store, receiver) if with_handoffs else None
    server = Serve(HubApp(receiver), lifespan="off").start()
    return raw, hub_store, receiver, handoffs, server


def _attach_env(monkeypatch: pytest.MonkeyPatch, port: int, raw_secret: str, *, interval: str = "0.2") -> None:
    from live_recorder.instance import state_link

    monkeypatch.setenv(state_link.URL_ENV, f"http://127.0.0.1:{port}")
    monkeypatch.setenv(state_link.SECRET_ENV, raw_secret)
    monkeypatch.setenv(state_link.INTERVAL_ENV, interval)


async def _wait_until(cond, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("조건이 시간 안에 만족되지 않았습니다")
        await asyncio.sleep(0.02)


def test_sender_sends_oldest_first_and_records_job(tmp_path, monkeypatch):
    """오래된 줄부터 하나씩 보내고 accepted=True와 job을 저장한다."""
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, receiver, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "first.mp4"
            f2 = cfg.record_root / "chzzk" / "ch" / "second.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            s2 = _create_channel_and_session(store, cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/first.mp4", "size": 11, "mtime_ns": 100}, now=100.0)
            k2 = store.finish_finalize(s2, "done", "ok", f2,
                                       handoff={"path": "chzzk/ch/second.mp4", "size": 22, "mtime_ns": 200}, now=200.0)
            # 허브 쪽에 k1과 같은 인계가 이미 job을 가진 채로 있으면 답의 job을 받아 적는다
            hub_store.record_handoff(platform="chzzk", key=k1, session=s1, path="chzzk/ch/first.mp4",
                                     size=11, mtime_ns=100, kind="recording", now=100.0)
            hid1 = hub_store.next_handoffs(1)[0]["id"]
            assert hub_store.finish_handoff(hid1, "job", job="job-old-1", now=101.0)

            sent_keys: list[str] = []
            orig_send = client.handoff._http.send

            def spy_send(path, data):
                sent_keys.append(data["key"])
                return orig_send(path, data)

            monkeypatch.setattr(client.handoff._http, "send", spy_send)

            async def run():
                await client.tick()
                assert await client.handoff.send_once() == "sent"
                assert await client.handoff.send_once() == "sent"
                assert await client.handoff.send_once() == "idle"

            asyncio.run(run())
            assert sent_keys == [k1, k2]
            h1 = store.get_handoff(k1)
            h2 = store.get_handoff(k2)
            assert h1["state"] == "accepted" and h1["job"] == "job-old-1"
            assert h2["state"] == "accepted" and h2["job"] is None
            assert [r["key"] for r in hub_store.next_handoffs(10)] == [k2]
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_does_not_resend_rejected_and_warns(tmp_path, monkeypatch, caplog):
    """거부된 줄은 다시 보내지 않으며 경고 로그를 남긴다."""
    from live_recorder.instance import state_link
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "bad.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            # 허브가 거부할 다른 플랫폼 경로를 넣는다
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "cime/ch/bad.mp4", "size": 10, "mtime_ns": 10}, now=100.0)

            calls = 0
            orig_send = client.handoff._http.send

            def count_send(path, data):
                nonlocal calls
                calls += 1
                return orig_send(path, data)

            monkeypatch.setattr(client.handoff._http, "send", count_send)
            caplog.clear()

            async def run():
                await client.tick()
                with caplog.at_level(logging.WARNING, logger="live_recorder.instance.handoff"):
                    assert await client.handoff.send_once() == "sent"
                    assert await client.handoff.send_once() == "idle"

            asyncio.run(run())
            assert calls == 1
            h1 = store.get_handoff(k1)
            assert h1["state"] == "rejected" and h1["finished_at"] is not None
            assert any(getattr(r, "event", None) == "handoff_rejected" for r in caplog.records)
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_retries_on_reply_key_mismatch(tmp_path, monkeypatch):
    """답의 key가 보낸 것과 다르면 실패로 보고 간격 뒤 다시 보낸다."""
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "k.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/k.mp4", "size": 10, "mtime_ns": 10}, now=100.0)

            mono = [100.0]
            sender = HandoffSender(client, store=store, monotonic=lambda: mono[0], retry_interval=5.0)
            attempts = 0
            orig_send = sender._http.send

            def flaky_send(path, data):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    return {"key": "chzzk:999:0", "accepted": True}
                return orig_send(path, data)

            monkeypatch.setattr(sender._http, "send", flaky_send)

            async def run():
                await client.tick()
                assert await sender.send_once() == "deferred_item"
                assert store.get_handoff(k1)["state"] == "pending"
                assert await sender.send_once() == "waiting"
                mono[0] += 5.0
                assert await sender.send_once() == "sent"
                assert store.get_handoff(k1)["state"] == "accepted"

            asyncio.run(run())
            assert attempts == 2
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_skips_when_hub_lacks_handoff_feature(tmp_path, monkeypatch):
    """허브에 handoff 기능이 없으면 보내지 않고, 기능이 실리면 바로 보낸다."""
    from live_recorder.hub.handoffs import HubHandoffs
    from live_recorder.instance import state_link
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, receiver, _, server = _start_real_hub(tmp_path, with_handoffs=False)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "wait.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/wait.mp4", "size": 10, "mtime_ns": 10}, now=100.0)

            calls = 0
            orig_send = client.handoff._http.send

            def count_send(path, data):
                nonlocal calls
                calls += 1
                return orig_send(path, data)

            monkeypatch.setattr(client.handoff._http, "send", count_send)

            async def run():
                await client.tick()
                assert client.status is not None and "handoff" not in client.status.features
                assert await client.handoff.send_once() == "idle"
                assert calls == 0
                assert store.get_handoff(k1)["state"] == "pending"

                # 이제 허브에 handoff를 붙이면 다음 상태 답 이후 전송한다
                HubHandoffs(hub_store, receiver)
                await client.tick()
                assert "handoff" in client.status.features
                assert await client.handoff.send_once() == "sent"
                assert calls == 1
                assert store.get_handoff(k1)["state"] == "accepted"

            asyncio.run(run())
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_backoff_up_to_5_min_and_wakes_on_hub_recovery(tmp_path, monkeypatch):
    """실패하면 간격을 최대 5분까지 늘리고, 허브가 돌아오면 상태 보고 성공을 신호로 바로 보낸다."""
    from live_recorder.core import link
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender, MAX_RETRY_INTERVAL
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "recover.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/recover.mp4", "size": 10, "mtime_ns": 10}, now=100.0)

            assert MAX_RETRY_INTERVAL == 300.0
            waits: list[float] = []
            fail_transport = True
            orig_send = client.handoff._http.send

            def toggle_send(path, data):
                if fail_transport:
                    raise link.LinkError("transport")
                return orig_send(path, data)

            sender = HandoffSender(client, store=store, retry_interval=100.0, max_retry_interval=300.0)
            monkeypatch.setattr(sender._http, "send", toggle_send)

            async def run():
                nonlocal fail_transport
                await client.tick()  # 초기 상태: handoff 있음

                real_wait_backoff = sender._wait_backoff
                release_third = asyncio.Event()

                async def fake_wait_backoff(duration: float) -> None:
                    waits.append(duration)
                    if len(waits) < 3:
                        return  # 100 -> 200 -> 300(상한) 확인을 빠르게 통과
                    # 세 번째(300초) 대기 중에 허브가 돌아와 상태 보고 성공 신호가 온다
                    release_third.set()
                    await real_wait_backoff(duration)

                monkeypatch.setattr(sender, "_wait_backoff", fake_wait_backoff)
                sender.start()
                try:
                    await asyncio.wait_for(release_third.wait(), timeout=3.0)
                    assert waits == [100.0, 200.0, 300.0]
                    fail_transport = False
                    # 상태 보고 성공 -> 300초 대기를 기다리지 않고 바로 깨워 보낸다
                    await client.tick()
                    await _wait_until(lambda: store.get_handoff(k1)["state"] == "accepted", timeout=3.0)
                finally:
                    await sender.stop()

            asyncio.run(run())
            assert [r["key"] for r in hub_store.next_handoffs(10)] == [k1]
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_resumes_pending_rows_after_platform_restart(tmp_path, monkeypatch):
    """플랫폼이 다시 떠도 DB에 남은 미전송 줄을 이어 보낸다."""
    from live_recorder.instance import state_link
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        # 1차 실행: 허브에 연결하지 않은 상태에서 마무리 완료로 인계 줄만 저장하고 종료
        cfg1, store1 = _make_platform_store(tmp_path)
        f1 = cfg1.record_root / "chzzk" / "ch" / "after_restart.mp4"
        s1 = _create_channel_and_session(store1, cfg1, part_path=Path(str(f1) + ".part"), final_path=f1)
        k1 = store1.finish_finalize(s1, "done", "ok", f1,
                                    handoff={"path": "chzzk/ch/after_restart.mp4", "size": 77, "mtime_ns": 88}, now=100.0)
        store1.close()

        # 2차 실행: 새 Store·Engine·StateClient로 떠서 reporting을 시작하면 남은 줄을 보낸다
        _attach_env(monkeypatch, server.port, raw, interval="0.1")
        cfg2, store2 = _make_platform_store(tmp_path)
        try:
            engine2 = Engine(cfg2)
            engine2.store = store2
            client2 = state_link.StateClient.from_env(engine2, registry.get("chzzk"))
            assert client2 is not None

            async def run():
                async with state_link.reporting(client2):
                    await _wait_until(lambda: store2.get_handoff(k1)["state"] == "accepted", timeout=5.0)

            asyncio.run(run())
            assert [r["key"] for r in hub_store.next_handoffs(10)] == [k1]
        finally:
            store2.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_runs_in_web_and_serve_and_cleans_up_tasks_on_shutdown(tmp_path, tools, monkeypatch):
    """웹 연결과 serve(reporting) 양쪽에서 돌고 종료 때 남은 태스크가 없다."""
    from fastapi.testclient import TestClient
    from live_recorder.instance import state_link
    from live_recorder.platforms import registry
    from live_recorder.web import app as web_app

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        # 1) serve 경로(state_link.reporting) 태스크 생성과 종료 정리
        _attach_env(monkeypatch, server.port, raw, interval="0.1")
        cfg, store = _make_platform_store(tmp_path / "serve")
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "serve.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/serve.mp4", "size": 33, "mtime_ns": 44}, now=100.0)

            async def run_serve():
                async with state_link.reporting(client):
                    names = {t.get_name() for t in asyncio.all_tasks()}
                    assert "hub-handoff-sender" in names and "hub-state-link" in names
                    await _wait_until(lambda: store.get_handoff(k1)["state"] == "accepted", timeout=5.0)
                leftover = {t.get_name() for t in asyncio.all_tasks() if not t.done()}
                assert "hub-handoff-sender" not in leftover and "hub-state-link" not in leftover
                assert client.handoff._task is None

            asyncio.run(run_serve())
        finally:
            store.close()

        # 2) 웹 연결 경로(web.create_app lifespan)
        _attach_env(monkeypatch, server.port, raw, interval="0.1")
        web_cfg = AppConfig(
            data_dir=tmp_path / "web" / "data", record_root=tmp_path / "web" / "rec",
            platform="chzzk", attached=True, ffmpeg=tools[0], ffprobe=tools[1],
        )
        # 기동 전 미전송 줄 하나를 DB에 미리 넣어 두고 웹 기동 때 전송되는지 확인
        pre_store = st.Store(web_cfg.db_path, web_cfg.record_root)
        try:
            f2 = web_cfg.record_root / "chzzk" / "ch" / "web.mp4"
            s2 = _create_channel_and_session(pre_store, web_cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            k2 = pre_store.finish_finalize(s2, "done", "ok", f2,
                                           handoff={"path": "chzzk/ch/web.mp4", "size": 55, "mtime_ns": 66}, now=100.0)
        finally:
            pre_store.close()

        app = web_app.create_app(web_cfg)
        with TestClient(app):
            deadline = os.times().elapsed + 5.0
            while not any(r["path"] == "chzzk/ch/web.mp4" for r in hub_store.next_handoffs(20)):
                if os.times().elapsed >= deadline:
                    raise AssertionError("웹 연결에서 후처리 인계가 전송되지 않았습니다")
                asyncio.run(asyncio.sleep(0.05))
        check_store = st.Store(web_cfg.db_path, web_cfg.record_root)
        try:
            assert check_store.get_handoff(k2)["state"] == "accepted"
        finally:
            check_store.close()
    finally:
        server.stop()
        hub_store.close()


def test_platform_retention_30_days_keeps_pending(tmp_path, monkeypatch):
    """30일 보존 기간 정리는 받음·거부 줄만 지우고 보내지 못한 줄은 지우지 않는다."""
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender, RETENTION_SECONDS
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            t0 = 1_800_000_000.0
            f1 = cfg.record_root / "chzzk" / "ch" / "acc.mp4"
            f2 = cfg.record_root / "chzzk" / "ch" / "rej.mp4"
            f3 = cfg.record_root / "chzzk" / "ch" / "pend.mp4"
            f4 = cfg.record_root / "chzzk" / "ch" / "fresh.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            s2 = _create_channel_and_session(store, cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            s3 = _create_channel_and_session(store, cfg, part_path=Path(str(f3) + ".part"), final_path=f3)
            s4 = _create_channel_and_session(store, cfg, part_path=Path(str(f4) + ".part"), final_path=f4)

            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/acc.mp4", "size": 1, "mtime_ns": 1}, now=t0)
            k2 = store.finish_finalize(s2, "done", "ok", f2,
                                       handoff={"path": "chzzk/ch/rej.mp4", "size": 2, "mtime_ns": 2}, now=t0)
            k3 = store.finish_finalize(s3, "done", "ok", f3,
                                       handoff={"path": "chzzk/ch/pend.mp4", "size": 3, "mtime_ns": 3}, now=t0)
            k4 = store.finish_finalize(s4, "done", "ok", f4,
                                       handoff={"path": "chzzk/ch/fresh.mp4", "size": 4, "mtime_ns": 4}, now=t0 + 1000)

            assert store.mark_handoff_accepted(k1, path="chzzk/ch/acc.mp4", size=1, mtime_ns=1, job="j1", now=t0)
            assert store.mark_handoff_rejected(k2, path="chzzk/ch/rej.mp4", size=2, mtime_ns=2, now=t0)
            assert store.mark_handoff_accepted(k4, path="chzzk/ch/fresh.mp4", size=4, mtime_ns=4, job="j4", now=t0 + 1000)

            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None
            assert RETENTION_SECONDS == 30 * 86400
            sender = HandoffSender(client, store=store, clock=lambda: t0 + RETENTION_SECONDS)
            removed = asyncio.run(sender.prune_if_due())
            assert removed == 2
            assert store.get_handoff(k1) is None
            assert store.get_handoff(k2) is None
            assert store.get_handoff(k3) is not None and store.get_handoff(k3)["state"] == "pending"
            assert store.get_handoff(k4) is not None and store.get_handoff(k4)["state"] == "accepted"
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


# ---- 4. 검토 반영 시험 ----


def test_sender_failing_first_row_does_not_block_second_and_retries_later(tmp_path, monkeypatch):
    """첫 줄만 계속 실패(http_reply·key 불일치)해도 둘째 줄이 받아들여지고 첫 줄은 간격 뒤 재시도된다."""
    from live_recorder.core import link
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "first_bad.mp4"
            f2 = cfg.record_root / "chzzk" / "ch" / "second_ok.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            s2 = _create_channel_and_session(store, cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/first_bad.mp4", "size": 10, "mtime_ns": 10}, now=100.0)
            k2 = store.finish_finalize(s2, "done", "ok", f2,
                                       handoff={"path": "chzzk/ch/second_ok.mp4", "size": 20, "mtime_ns": 20}, now=200.0)

            mono = [1000.0]
            sender = HandoffSender(client, store=store, monotonic=lambda: mono[0],
                                   retry_interval=10.0, max_retry_interval=300.0)
            orig_send = sender._http.send
            attempts = {k1: 0, k2: 0}

            def flaky_send(path, data):
                k = data["key"]
                attempts[k] += 1
                if k == k1 and attempts[k1] == 1:
                    raise link.LinkError("http_reply")
                if k == k1 and attempts[k1] == 2:
                    return {"key": "chzzk:999:0", "accepted": True}
                return orig_send(path, data)

            monkeypatch.setattr(sender._http, "send", flaky_send)

            async def run():
                await client.tick()
                # 1) 첫 줄이 http_reply로 실패 -> 미뤄진다
                r1 = await sender.send_once()
                assert r1 == "deferred_item"
                assert store.get_handoff(k1)["state"] == "pending"

                # 2) 바로 다음 호출에서 둘째 줄이 막히지 않고 전송·수락된다
                r2 = await sender.send_once()
                assert r2 == "sent"
                assert store.get_handoff(k2)["state"] == "accepted"

                # 3) 첫 줄의 첫 간격(10초) 전에는 다시 보내지 않는다
                mono[0] += 5.0
                assert await sender.send_once() == "waiting"
                assert attempts[k1] == 1

                # 4) 10초 뒤 첫 줄 재시도 -> 이번에는 답 key 불일치로 20초 미뤄진다
                mono[0] += 5.0
                assert await sender.send_once() == "deferred_item"
                assert attempts[k1] == 2
                assert store.get_handoff(k1)["state"] == "pending"

                # 5) 15초 뒤에는 아직 대기(20초 필요)
                mono[0] += 15.0
                assert await sender.send_once() == "waiting"
                assert attempts[k1] == 2

                # 6) 20초 지나면 다시 시도해 성공한다
                mono[0] += 5.0
                assert await sender.send_once() == "sent"
                assert attempts[k1] == 3
                assert store.get_handoff(k1)["state"] == "accepted"

            asyncio.run(run())
            assert {r["key"] for r in hub_store.next_handoffs(10)} == {k1, k2}
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_sender_unencodable_or_oversize_path_rejected_and_does_not_block(tmp_path, monkeypatch, caplog):
    """접점 형식에 실을 수 없는 경로(한도 초과·UTF-8 불가)는 rejected로 마감하고 경고하며 뒤 줄을 막지 않는다."""
    from live_recorder.core import link
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            # 1) 한도 초과(MAX_TEXT + 1) 경로 + 뒤따르는 정상 줄
            f1 = cfg.record_root / "chzzk" / "ch" / "long.mp4"
            f2 = cfg.record_root / "chzzk" / "ch" / "ok.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            s2 = _create_channel_and_session(store, cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            too_long_path = "chzzk/" + ("a" * (link.MAX_TEXT + 10))
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": too_long_path, "size": 10, "mtime_ns": 10}, now=100.0)
            k2 = store.finish_finalize(s2, "done", "ok", f2,
                                       handoff={"path": "chzzk/ch/ok.mp4", "size": 20, "mtime_ns": 20}, now=200.0)

            sender = HandoffSender(client, store=store)
            http_keys: list[str] = []
            orig_send = sender._http.send

            def spy_send(path, data):
                http_keys.append(data["key"])
                return orig_send(path, data)

            monkeypatch.setattr(sender._http, "send", spy_send)
            caplog.clear()

            async def run():
                await client.tick()
                with caplog.at_level(logging.WARNING, logger="live_recorder.instance.handoff"):
                    # 첫 줄은 보내기 전에 rejected로 마감된다
                    assert await sender.send_once() == "sent"
                    assert store.get_handoff(k1)["state"] == "rejected"
                    # 둘째 줄은 정상 전송된다
                    assert await sender.send_once() == "sent"
                    assert store.get_handoff(k2)["state"] == "accepted"

                    # 2) UTF-8로 인코딩할 수 없는 경로(서로게이트)도 rejected로 마감하고 경고한다
                    bad_row = {
                        "id": 999, "key": "chzzk:999:0", "session_id": 999,
                        "path": "chzzk/ch/bad_\udc80.mp4", "size": 1, "mtime_ns": 1, "kind": "recording",
                    }
                    rejected_calls: list[str] = []
                    monkeypatch.setattr(store, "pending_handoffs", lambda limit=50: [bad_row])
                    monkeypatch.setattr(store, "mark_handoff_rejected",
                                        lambda key, **kw: rejected_calls.append(key) or True)
                    assert await sender.send_once() == "sent"
                    assert rejected_calls == ["chzzk:999:0"]

            asyncio.run(run())
            assert http_keys == [k2]
            assert sum(1 for r in caplog.records if getattr(r, "event", None) == "handoff_rejected") >= 2
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()


def test_handoff_hook_exception_is_logged_without_breaking_finalize(tmp_path, monkeypatch, caplog):
    """handoff_hooks에서 예외가 나도 마무리 저장은 유지되고 경고 로그 한 줄이 남는다."""
    _set_scope(monkeypatch, "chzzk")
    cfg, store = _make_platform_store(tmp_path)
    try:
        out = cfg.record_root / "chzzk" / "ch" / "hook.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"data")
        sid = _create_channel_and_session(store, cfg, part_path=Path(str(out) + ".part"), final_path=out)

        def bad_hook() -> None:
            raise RuntimeError("hook boom")

        store.handoff_hooks.append(bad_hook)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="live_recorder.store"):
            key = store.finish_finalize(sid, "done", "ok", out,
                                        handoff={"path": "chzzk/ch/hook.mp4", "size": 4, "mtime_ns": 100})
        assert key == f"chzzk:{sid}:0"
        assert store.get_session(sid)["finalize_status"] == "done"
        assert store.get_handoff(key)["state"] == "pending"
        assert any(
            getattr(r, "event", None) == "handoff_hook_failed" and getattr(r, "reason", None) == "RuntimeError"
            for r in caplog.records
        )
    finally:
        store.close()


def test_sender_loop_advances_past_failing_row_and_retries_it(tmp_path, monkeypatch):
    """전송기 배경 루프에서도 첫 줄이 http_reply로 실패하면 둘째 줄을 바로 보내고 첫 줄은 간격 뒤 재시도한다."""
    from live_recorder.core import link
    from live_recorder.instance import state_link
    from live_recorder.instance.handoff import HandoffSender
    from live_recorder.platforms import registry

    _set_scope(monkeypatch, "chzzk", attached=True)
    raw, hub_store, _, _, server = _start_real_hub(tmp_path)
    try:
        _attach_env(monkeypatch, server.port, raw)
        cfg, store = _make_platform_store(tmp_path)
        try:
            engine = Engine(cfg)
            engine.store = store
            client = state_link.StateClient.from_env(engine, registry.get("chzzk"))
            assert client is not None

            f1 = cfg.record_root / "chzzk" / "ch" / "loop1.mp4"
            f2 = cfg.record_root / "chzzk" / "ch" / "loop2.mp4"
            s1 = _create_channel_and_session(store, cfg, part_path=Path(str(f1) + ".part"), final_path=f1)
            s2 = _create_channel_and_session(store, cfg, part_path=Path(str(f2) + ".part"), final_path=f2)
            k1 = store.finish_finalize(s1, "done", "ok", f1,
                                       handoff={"path": "chzzk/ch/loop1.mp4", "size": 10, "mtime_ns": 10}, now=100.0)
            k2 = store.finish_finalize(s2, "done", "ok", f2,
                                       handoff={"path": "chzzk/ch/loop2.mp4", "size": 20, "mtime_ns": 20}, now=200.0)

            sender = HandoffSender(client, store=store, retry_interval=0.15, max_retry_interval=1.0)
            orig_send = sender._http.send
            k1_tries = 0
            k2_accepted_before_k1 = False

            def flaky_send(path, data):
                nonlocal k1_tries, k2_accepted_before_k1
                if data["key"] == k1:
                    k1_tries += 1
                    if k1_tries == 1:
                        raise link.LinkError("http_reply")
                    if store.get_handoff(k2)["state"] == "accepted":
                        k2_accepted_before_k1 = True
                return orig_send(path, data)

            monkeypatch.setattr(sender._http, "send", flaky_send)

            async def run():
                await client.tick()
                sender.start()
                try:
                    await _wait_until(
                        lambda: store.get_handoff(k1)["state"] == "accepted"
                        and store.get_handoff(k2)["state"] == "accepted",
                        timeout=3.0,
                    )
                finally:
                    await sender.stop()

            asyncio.run(run())
            assert k1_tries == 2 and k2_accepted_before_k1 is True
            assert {r["key"] for r in hub_store.next_handoffs(10)} == {k1, k2}
        finally:
            store.close()
    finally:
        server.stop()
        hub_store.close()
