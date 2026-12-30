"""허브의 알림 접수·중복·상한·발송·재시도·만료·재기동·정리."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from live_recorder.core import link, naming, secretstore, telegram
from live_recorder.core.config import AppConfig
from live_recorder.hub import statelink, webapp
from live_recorder.hub.app import HubApp
from live_recorder.hub.context import HubContext
from live_recorder.hub.peers import Peer
from live_recorder.hub.store import HubStore

TOKEN = "123456:HUB-DELIVERY-TOKEN-sentinel"
CHAT = "-100777888"


def _peer(platform: str) -> Peer:
    return Peer(platform, "http", platform, 8080, link.Secret.from_text(secrets.token_urlsafe(36)))


def _make_hub(tmp_path, server, *, clock=None, platform_names=None):
    cfg = AppConfig(data_dir=tmp_path / "data", record_root=tmp_path / "rec", platform=None, hub=True, attached=False,
                    telegram_api_base=server.base + "/tg", allow_http=True)
    cfg.hub_secrets_dir.mkdir(parents=True, exist_ok=True)
    secretstore.telegram_save(cfg.telegram_path, TOKEN, CHAT)
    peers = {p: _peer(p) for p in ("chzzk", "youtube")}
    store = HubStore(cfg.hub_db_path)
    store.set_settings({"notify_enabled": True, "notify_dedupe_seconds": 300}, telegram_path=cfg.telegram_path)
    now_fn = clock or time.time
    receiver = statelink.StateReceiver(peers, store, clock=now_fn)
    ctx = HubContext(cfg=cfg, store=store, peers=peers, receiver=receiver)
    from live_recorder.hub.notify import HubNotifier

    ctx.notifier = HubNotifier(cfg, store, receiver, clock=now_fn, platform_names=platform_names)
    app = HubApp(receiver, webapp.create_app(ctx))
    return cfg, peers, store, receiver, ctx, app


def _post_control(client: TestClient, peer: Peer, path: str, payload: dict, now: int | None = None):
    ts = now or int(time.time())
    req_id = secrets.token_hex(16)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = link.sign(peer.secret, direction=link.PLATFORM_TO_HUB, platform=peer.platform, method="POST",
                    path=path, ts=ts, request_id=req_id, body=body)
    headers = {
        "Content-Type": "application/json",
        link.HEADER_VERSION: str(link.LINK_VERSION),
        link.HEADER_PLATFORM: peer.platform,
        link.HEADER_TIME: str(ts),
        link.HEADER_REQUEST: req_id,
        link.HEADER_SIGNATURE: sig,
    }
    return client.post(path, content=body, headers=headers)


def _notice(notice_id: str | None = None, **over) -> dict:
    base = {
        "notice_id": notice_id or secrets.token_urlsafe(12),
        "event": "record_start",
        "channel_id": "ch1",
        "title": "녹화 시작",
        "body": "채널: 시험채널",
        "remaining_ms": 120_000,
        "age_ms": 0,
        "expires_at": int(time.time()) + 120,
    }
    base.update(over)
    return base


def _until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("기다린 조건이 오지 않았습니다")


def test_lost_reply_resubmit_sends_once_conflict_refused_and_platforms_isolated(tmp_path, server):
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, platform_names={"chzzk": "치지직", "youtube": "유튜브"})
    try:
        with TestClient(app, follow_redirects=False) as client:
            nid = "same-notice-id-1"
            p1 = _notice(nid, title="녹화 시작", body="채널: 채널A")
            r1 = _post_control(client, peers["chzzk"], link.NOTICE_PATH, p1)
            assert r1.status_code == 200 and r1.json() == {"notice_id": nid, "result": "queued"}

            # 접수 답을 잃고 age_ms·remaining_ms만 달라진 같은 내용으로 다시 물어도 처음 답을 주고 한 번만 보낸다
            p1_retry = {**p1, "age_ms": 5000, "remaining_ms": 115_000, "expires_at": p1["expires_at"] + 1}
            r1_again = _post_control(client, peers["chzzk"], link.NOTICE_PATH, p1_retry)
            assert r1_again.status_code == 200 and r1_again.json() == {"notice_id": nid, "result": "queued"}

            # 같은 번호에 다른 내용이면 거부(409)
            r_conflict = _post_control(client, peers["chzzk"], link.NOTICE_PATH, {**p1, "body": "다른 내용"})
            assert r_conflict.status_code == 409

            # 다른 플랫폼의 같은 번호는 별도 이름공간으로 접수·발송된다
            r2 = _post_control(client, peers["youtube"], link.NOTICE_PATH, {**p1, "body": "채널: 유튜브채널"})
            assert r2.status_code == 200 and r2.json() == {"notice_id": nid, "result": "queued"}

            _until(lambda: len(server.tg_messages) >= 2)
            time.sleep(0.1)
            assert len(server.tg_messages) == 2

            # 글에는 플랫폼 표시 이름이 붙는다
            texts = [m["text"] for m in server.tg_messages]
            assert any("[치지직]" in t and "채널A" in t for t in texts)
            assert any("[유튜브]" in t and "유튜브채널" in t for t in texts)

            # 결과 조회도 플랫폼별로 갈린다
            q1 = _post_control(client, peers["chzzk"], link.OUTCOME_PATH, {"notice_id": nid})
            assert q1.status_code == 200 and q1.json() == {"notice_id": nid, "outcome": "sent"}
            q_other = _post_control(client, peers["youtube"], link.OUTCOME_PATH, {"notice_id": "only-chzzk"})
            assert q_other.status_code == 200 and q_other.json() == {"notice_id": "only-chzzk", "outcome": "unknown"}
    finally:
        store.close()


def test_hub_restart_resumes_pending_and_pre_send_expiry_and_late_timestamp(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        # 1) 접수만 DB에 저장한 뒤(아직 발송 전) 허브가 재기동하는 상황
        res_ok = ctx.notifier.accept("chzzk", _notice(
            "survive-restart", event="start_failed", title="녹화 시작 실패", body="사유: 오류",
            age_ms=150_000, remaining_ms=3_450_000, expires_at=int(now[0]) + 3450,
        ))
        assert res_ok == {"notice_id": "survive-restart", "result": "queued"}

        res_exp = ctx.notifier.accept("chzzk", _notice(
            "expire-before-send", event="record_start", channel_id="ch-exp", title="녹화 시작",
            age_ms=0, remaining_ms=30_000, expires_at=int(now[0]) + 30,
        ))
        assert res_exp == {"notice_id": "expire-before-send", "result": "queued"}
    finally:
        store.close()

    # 60초 흐른 뒤 허브 재기동: expire-before-send는 보내기 직전에 만료, survive-restart는 늦은 시각(KST) 붙여 발송
    now[0] += 60.0
    cfg2, peers2, store2, receiver2, ctx2, app2 = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        with TestClient(app2, follow_redirects=False) as client:
            _until(lambda: len(server.tg_messages) >= 1)
            _until(lambda: ctx2.notifier.outcome("chzzk", {"notice_id": "expire-before-send"})["outcome"] == "expired")
            assert len(server.tg_messages) == 1
            sent_text = server.tg_messages[0]["text"]
            assert "녹화 시작 실패" in sent_text
            # 2분 넘게(150s + 60s = 210s) 늦게 처음 보내는 글에는 생긴 시각(KST)이 붙는다
            expected_kst = datetime.fromtimestamp(1_700_000_000.0 - 150.0, naming.KST).strftime("%Y-%m-%d %H:%M:%S")
            assert expected_kst in sent_text and "KST" in sent_text
            assert ctx2.notifier.outcome("chzzk", {"notice_id": "survive-restart"})["outcome"] == "sent"
    finally:
        store2.close()


def test_expiry_only_releases_its_own_dedupe_and_never_anothers(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        store.set_settings({"notify_dedupe_seconds": 100})
        # 첫 알림 접수(억제 [0, 100], 만료 t+500)
        assert ctx.notifier.accept("chzzk", _notice(
            "n1", event="start_failed", channel_id="ch1", remaining_ms=500_000, expires_at=int(now[0]) + 500,
        ))["result"] == "queued"
        # 120초 뒤 첫 알림의 억제 창이 자연 만료된 상태에서 두 번째 알림 접수(새 억제 [120, 220], 만료 t+600)
        now[0] += 120.0
        assert ctx.notifier.accept("chzzk", _notice(
            "n2", event="start_failed", channel_id="ch1", remaining_ms=600_000, expires_at=int(now[0]) + 600,
        ))["result"] == "queued"
        # 이제 t+550으로 이동하면 n1은 보내기 직전 만료되지만, n2가 건 억제([120, 220] -> 테스트 위해 t+180으로 맞추자)
        # 위 시간을 조정: n1 만료=t+150, n2 접수=t+120(억제 끝 t+220), 검사=t+160
    finally:
        store.close()

    # 정확한 시각으로 재검증
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path / "case2", server, clock=lambda: now[0])
    try:
        store.set_settings({"notify_dedupe_seconds": 100})
        assert ctx.notifier.accept("chzzk", _notice(
            "n1", event="start_failed", channel_id="ch1", remaining_ms=150_000, expires_at=int(now[0]) + 150,
        ))["result"] == "queued"
        now[0] += 120.0
        assert ctx.notifier.accept("chzzk", _notice(
            "n2", event="start_failed", channel_id="ch1", remaining_ms=300_000, expires_at=int(now[0]) + 300,
        ))["result"] == "queued"
        # t+160: n1은 만료(150 < 160), n2의 억제는 아직 살아 있음(220 > 160)
        now[0] += 40.0
        asyncio.run(ctx.notifier.process_one())
        assert ctx.notifier.outcome("chzzk", {"notice_id": "n1"})["outcome"] == "expired"
        # n1 만료가 n2의 억제를 풀지 않았으므로 n3은 여전히 repeat이어야 한다
        assert ctx.notifier.accept("chzzk", _notice(
            "n3", event="start_failed", channel_id="ch1", remaining_ms=300_000, expires_at=int(now[0]) + 300,
        ))["result"] == "repeat"
    finally:
        store.close()


def test_extension_flood_reserves_half_for_core_and_checks_rate_and_unknown_events(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        # 확장 알림을 절반(EXT_QUEUE_SHARE=100)까지 채운다(최대 허용 상한 사용)
        max_rate = [{"seconds": 600, "count": 120}, {"seconds": 3600, "count": 600}]
        for i in range(telegram.EXT_QUEUE_SHARE):
            r = ctx.notifier.accept("chzzk", _notice(
                f"ext-{i}", extension="ext1", event="", channel_id="", title="확장", body=str(i), rate=max_rate,
            ))
            assert r["result"] == "queued", i
        # 절반이 차면 확장 알림은 full
        r_full = ctx.notifier.accept("chzzk", _notice(
            "ext-overflow", extension="ext1", event="", channel_id="", title="확장", body="넘침", rate=max_rate,
        ))
        assert r_full["result"] == "full"
        # 중심부 알림은 여전히 접수된다
        r_core = ctx.notifier.accept("chzzk", _notice("core-1", event="disk_low", channel_id="ch1", title="디스크 부족"))
        assert r_core["result"] == "queued"
        # 모르는 사건 이름은 notify_enabled만 따른다
        r_unknown = ctx.notifier.accept("chzzk", _notice("core-unk", event="future_event", channel_id="ch2", title="새 사건"))
        assert r_unknown["result"] == "queued"
        # 꺼진 사건 스위치는 off
        store.set_settings({"notify_record_start": False})
        r_off = ctx.notifier.accept("chzzk", _notice("core-off", event="record_start", channel_id="ch3", title="꺼진 사건"))
        assert r_off["result"] == "off"
        # check_rate 최대를 넘는 상한은 거부
        from live_recorder.core.link_http import Refused
        with pytest.raises(Refused) as err:
            ctx.notifier.accept("chzzk", _notice(
                "ext-bad-rate", extension="ext2", event="", channel_id="", title="과다",
                rate=[{"seconds": 600, "count": 121}, {"seconds": 3600, "count": 600}],
            ))
        assert err.value.status == 400
    finally:
        store.close()


def test_uncertain_send_retries_at_most_once_across_restart_and_prune_intervals(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        # 불확실 실패(ReadTimeout)를 2번 내면 첫 시도 + 재시도 1회 후 failed로 끝나야 한다
        calls = []

        async def timeout_req(*args, **kwargs):
            calls.append(1)
            raise httpx.ReadTimeout("timeout")

        ctx.notifier._request_fn = timeout_req
        ctx.notifier.accept("chzzk", _notice("unc-1", event="record_start", channel_id="ch1"))
        asyncio.run(ctx.notifier.process_one())
        assert len(calls) == 1
        assert ctx.notifier.outcome("chzzk", {"notice_id": "unc-1"})["outcome"] == "pending"
        # 재시도 대기 후 다시 시도 -> 두 번째 불확실 오류에서는 더 이상 재시도하지 않고 failed 확정
        now[0] += 5.0
        asyncio.run(ctx.notifier.process_one())
        assert len(calls) == 2
        assert ctx.notifier.outcome("chzzk", {"notice_id": "unc-1"})["outcome"] == "failed"

        # 단추 참조가 달린 알림 접수 후 정리 시한 확인: 끝난 알림은 1일 뒤, 단추 참조는 30일 뒤 지운다
        ctx.notifier.accept("chzzk", _notice(
            "btn-n", extension="ext1", event="", channel_id="", title="단추",
            buttons=[{"label": "확인", "value": "tok1"}],
        ))
        # 단추 참조가 DB에 생겼다
        assert store.count_button_refs() == 1
        # 하루 전에는 unc-1이 남고, 하루(86400초) 뒤에는 지워지지만 단추 참조는 남는다
        store.prune_notices(now[0] + 86399)
        assert ctx.notifier.outcome("chzzk", {"notice_id": "unc-1"})["outcome"] == "failed"
        store.prune_notices(now[0] + 86401)
        assert ctx.notifier.outcome("chzzk", {"notice_id": "unc-1"})["outcome"] == "unknown"
        assert store.count_button_refs() == 1
        # 30일 뒤에는 단추 참조도 지워진다
        store.prune_notices(now[0] + 30 * 86400 + 1)
        assert store.count_button_refs() == 0
    finally:
        store.close()


def test_rate_limit_and_outcome_are_scoped_per_platform(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        # chzzk의 ext1이 기본 상한(10분 20건)을 모두 소진한다
        for i in range(20):
            assert ctx.notifier.accept("chzzk", _notice(
                f"c-rate-{i}", extension="ext1", event="", channel_id="", title="확장", body=str(i),
            ))["result"] == "queued"
        assert ctx.notifier.accept("chzzk", _notice(
            "c-rate-over", extension="ext1", event="", channel_id="", title="확장", body="over",
        ))["result"] == "limited"
        # 같은 이름의 ext1이라도 다른 플랫폼(youtube)은 별도 상한을 쓴다
        assert ctx.notifier.accept("youtube", _notice(
            "y-rate-0", extension="ext1", event="", channel_id="", title="확장", body="0",
        ))["result"] == "queued"

        # outcome 조회도 같은 notice_id를 다른 플랫폼이 물으면 unknown이다
        assert ctx.notifier.outcome("chzzk", {"notice_id": "c-rate-0"})["outcome"] == "pending"
        assert ctx.notifier.outcome("youtube", {"notice_id": "c-rate-0"})["outcome"] == "unknown"
    finally:
        store.close()


def test_expiry_and_final_failure_release_own_dedupe_and_retry_stops_at_2m_window(tmp_path, server):
    now = [1_700_000_000.0]
    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server, clock=lambda: now[0])
    try:
        store.set_settings({"notify_dedupe_seconds": 300})
        # 1) 만료된 알림은 자기 억제를 풀어 뒤의 같은 알림이 바로 접수된다
        assert ctx.notifier.accept("chzzk", _notice(
            "exp-1", event="start_failed", channel_id="ch-exp", remaining_ms=20_000, expires_at=int(now[0]) + 20,
        ))["result"] == "queued"
        now[0] += 30.0
        assert asyncio.run(ctx.notifier.process_one()) is True
        assert ctx.notifier.outcome("chzzk", {"notice_id": "exp-1"})["outcome"] == "expired"
        assert ctx.notifier.accept("chzzk", _notice(
            "exp-2", event="start_failed", channel_id="ch-exp", remaining_ms=60_000, expires_at=int(now[0]) + 60,
        ))["result"] == "queued"

        # 2) 최종 실패(HTTP 400)한 알림도 자기 억제를 풀어 뒤의 같은 알림이 바로 접수된다
        async def bad_400(*args, **kwargs):
            return httpx.Response(400)

        ctx.notifier._request_fn = bad_400
        assert ctx.notifier.accept("chzzk", _notice(
            "fail-1", event="disk_low", channel_id="ch-fail", remaining_ms=60_000, expires_at=int(now[0]) + 60,
        ))["result"] == "queued"
        # exp-2 먼저 처리 후 fail-1 처리
        assert asyncio.run(ctx.notifier.process_one()) is True
        assert asyncio.run(ctx.notifier.process_one()) is True
        assert ctx.notifier.outcome("chzzk", {"notice_id": "fail-1"})["outcome"] == "failed"
        assert ctx.notifier.accept("chzzk", _notice(
            "fail-2", event="disk_low", channel_id="ch-fail", remaining_ms=60_000, expires_at=int(now[0]) + 60,
        ))["result"] == "queued"

        # 3) 첫 전송 시작 뒤 (now - first_attempt_at) + wait > RETRY_MAX_AGE(120초)면 재시도하지 않고 failed
        # fail-2를 400으로 먼저 끝내고 깨끗한 상태에서 500 재시도 창을 측정한다
        assert asyncio.run(ctx.notifier.process_one()) is True

        async def err_500(*args, **kwargs):
            return httpx.Response(500)

        ctx.notifier._request_fn = err_500
        assert ctx.notifier.accept("chzzk", _notice(
            "win-1", event="merge_failed", channel_id="ch-win", remaining_ms=3_600_000, expires_at=int(now[0]) + 3600,
        ))["result"] == "queued"
        # 첫 시도(t0): 500 -> attempt_count=1, wait=2 예약
        assert asyncio.run(ctx.notifier.process_one()) is True
        assert ctx.notifier.outcome("chzzk", {"notice_id": "win-1"})["outcome"] == "pending"
        # t0 + 116초: 다음 지연 wait=5초를 더하면 121 > 120이므로 재시도 예약 없이 즉시 failed
        now[0] += 116.0
        assert asyncio.run(ctx.notifier.process_one()) is True
        assert ctx.notifier.outcome("chzzk", {"notice_id": "win-1"})["outcome"] == "failed"
    finally:
        store.close()


def test_send_loop_recovers_in_flight_notices_on_startup_and_accept_validates_inputs(tmp_path, server):
    from live_recorder.core.link_http import Refused

    cfg, peers, store, receiver, ctx, app = _make_hub(tmp_path, server)
    try:
        # 1) accept 입력 검증: 틀린 단추 값과 하루를 넘는 억제 시간 거부
        with pytest.raises(Refused) as e_btn:
            ctx.notifier.accept("chzzk", _notice(
                "bad-btn", extension="ext1", event="", channel_id="", title="단추",
                buttons=[{"label": "확인", "value": "bad|value"}],
            ))
        assert e_btn.value.status == 400
        with pytest.raises(Refused) as e_dedupe:
            ctx.notifier.accept("chzzk", _notice(
                "bad-dedupe", extension="ext1", event="", channel_id="", title="억제",
                dedupe_seconds=telegram.EXT_DEDUPE_MAX + 1,
            ))
        assert e_dedupe.value.status == 400

        # 2) 전송 중 중단된(in_flight=1) 줄을 실제 _send_loop 기동으로 복구해 발송 완료한다
        assert ctx.notifier.accept("chzzk", _notice(
            "inflight-1", event="start_failed", channel_id="ch-rec", title="복구 알림", body="내용",
        ))["result"] == "queued"
        store.begin_notice_attempt("chzzk", "inflight-1", "[VOD Recorder] [chzzk] 복구 알림\n내용", time.time())
        assert store.next_due_notice(time.time())[0] is None  # 복구 전에는 전송 대상에서 빠져 있다

        with TestClient(app, follow_redirects=False):
            _until(lambda: ctx.notifier.outcome("chzzk", {"notice_id": "inflight-1"})["outcome"] == "sent")
        assert any("복구 알림" in m["text"] for m in server.tg_messages)
    finally:
        store.close()
