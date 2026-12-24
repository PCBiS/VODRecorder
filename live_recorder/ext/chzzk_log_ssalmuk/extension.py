"""치지직 자동 시청 확장. 녹화기는 작업기 컨테이너와 공유 폴더(/watchq)로만 주고받는다.

- 모듈 머리에서 ssalmuk_worker를 import하지 않는다(known()이 이 모듈을 가드 없이 불러온다). 규약 모듈은 available()과
  open_storage()에서 늦게 부른다.
- 고장을 중심부로 올리지 않는다. open_storage·start의 예외는 확장을 broken으로 띄우고 서버·녹화는 그대로 뜬다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from live_recorder.core.extensions import LOGIN, AccessRule, Extension, LogFile

HERE = Path(__file__).resolve().parent
BROKEN_TEXT = "시청 확장을 시작하지 못했습니다. 로그를 확인해 주세요"
CONFIG_BODY_MAX = 64 * 1024
SMALL_BODY_MAX = 4 * 1024
EXPORT_EVENTS_MAX, EXPORT_DAILY_MAX = 5000, 60
BUSY_NOTE = "시청 기록(바빠서 넣지 못함)"
STORE_BROKEN_NOTE = "시청 기록(저장소를 열 수 없음)"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
CHANNEL_ID = re.compile(r"[0-9a-f]{32}\Z")
CMD_NAMES = ("reload", "restart", "shot", "view", "test")
LINK_ABOUT = {"ok": "연결됨", "starting": "시작하는 중", "stale": "응답 없음", "absent": "소식 없음", "bad": "파일 오류",
              "mismatch": "규약 판 다름", "no_root": "작업 폴더 없음", "broken": "시작하지 못함"}


class WatchError(Exception):
    """API 오류. 중심부가 {**extra, "error": detail}로 응답한다(http_errors)."""

    def __init__(self, status: int, detail: str, extra: dict | None = None) -> None:
        super().__init__(detail)
        self.status, self.detail, self.extra = status, detail, extra or {}


def _probe_queue() -> tuple[str | None, str]:
    """규약 모듈·환경변수·마운트·소유자·쓰기 권한을 본다."""
    try:
        from ssalmuk_worker import protocol as P  # 늦은 import
    except ImportError:
        return None, "규약 모듈이 없습니다"
    value = os.environ.get("SSALMUK_WORKER_QUEUE")
    if not value:
        return None, "환경변수 SSALMUK_WORKER_QUEUE가 없습니다"
    if os.environ.get("SSALMUK_WORKER_TEST_NOMOUNT") != "1" and not os.path.ismount(value):
        return None, f"{value}가 마운트가 아닙니다"
    try:
        fd = P.open_root(value)
    except (P.ProtocolError, OSError):
        return None, f"{value}를 안전하게 열 수 없습니다"
    os.close(fd)
    if not os.access(value, os.W_OK):
        return None, f"{value}에 쓸 수 없습니다"
    return value, ""


async def _read_json(request, limit: int) -> Any:
    """본문을 길이 상한부터 보고 읽는다. 오류 글에 본문을 넣지 않는다."""
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) > limit:
                raise WatchError(413, "요청 본문이 너무 큽니다")
        except ValueError:
            raise WatchError(400, "요청 본문 길이를 읽을 수 없습니다") from None
    raw = await request.body()
    if len(raw) > limit:
        raise WatchError(413, "요청 본문이 너무 큽니다")
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        raise WatchError(400, "요청 본문을 읽을 수 없습니다") from None
    finally:
        del raw


def _int_arg(value: str | None, lo: int, hi: int, default: int | None, label: str) -> int | None:
    if value is None or value == "":
        return default
    if not re.fullmatch(r"\d{1,12}", value):
        raise WatchError(400, f"{label} 값이 올바르지 않습니다")
    n = int(value)
    if not lo <= n <= hi:
        raise WatchError(400, f"{label} 값이 범위를 벗어났습니다")
    return n


def _png(request, data: bytes) -> Response:
    """ETag(본문 해시)를 붙이고 If-None-Match가 같으면 304. 브라우저 캐시에는 두지 않는다(화면이 메모리에 둔다)."""
    tag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "ETag": tag}
    if tag in [t.strip() for t in (request.headers.get("if-none-match") or "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type="image/png", headers=headers)


class WatchExtension(Extension):
    name = "chzzk_log_ssalmuk"
    title = "시청"
    description = ("치지직 방송을 자동으로 시청해 통나무 파워를 받습니다. 작업기 컨테이너와 공유 폴더가 있어야 나옵니다.\n"
                   "켜면 쿠키 탭의 치지직 쿠키(네이버 계정 전체의 로그인)를 작업기로 넘깁니다. 약관과 계정 위험은 사용자 책임입니다.\n"
                   "꺼도 작업기는 마지막 설정으로 계속 시청합니다. 시청을 끝내려면 작업기 컨테이너도 멈추십시오.")
    version = "1.0"
    requires_platforms = ("chzzk",)
    http_errors = (WatchError,)
    access_rules = tuple(AccessRule(m, p, LOGIN) for m, p in (
        ("GET", "/api/watch/state"), ("GET", "/api/watch/channels"), ("GET", "/api/watch/events"),
        ("GET", "/api/watch/balances"), ("GET", "/api/watch/daily"), ("GET", "/api/watch/shot"),
        ("GET", "/api/watch/config"), ("PUT", "/api/watch/config"), ("POST", "/api/watch/rest"),
        ("POST", "/api/watch/rest/clear"), ("POST", "/api/watch/cmd"), ("POST", "/api/watch/collect"),
        ("GET", "/api/watch/channel/{channel_id}"), ("GET", "/api/watch/channel/{channel_id}/shot"),
    ))
    ui_dir = HERE / "ui"
    html = {"nav": "nav.html", "views": "view.html", "settings-tabs": "tab.html", "settings-panels": "panel.html"}
    scripts = ("watch.js",)
    styles = ("watch.css",)
    static_dir = HERE / "static"

    def __init__(self) -> None:
        self._queue: tuple[str | None, str] | None = None
        self.service = None
        self.broken: str | None = None  # 고장 난 단계 이름
        self._busy_notes: tuple[str, ...] = ()

    # ---- 켜고 끄기 ----
    def _probe(self) -> tuple[str | None, str]:
        if self._queue is None:
            self._queue = _probe_queue()
        return self._queue

    def available(self, cfg) -> bool:
        return self._probe()[0] is not None

    def _fail(self, ctx, stage: str, e: BaseException) -> None:
        self.broken = stage
        ctx.log.error(f"시청 확장을 시작하지 못했다: {stage} {type(e).__name__}",
                      extra={"event": "watch_broken", "reason": f"{stage}:{type(e).__name__}"})

    def open_storage(self, ctx) -> None:
        self.service, self.broken = None, None
        stage = "import"
        store = None
        try:
            from . import config as C
            from . import service as S
            from . import store as ST

            queue = self._probe()[0]
            if queue is None:
                raise RuntimeError("queue")
            stage = "store"
            os.chmod(ctx.data_dir, 0o700)
            try:
                store = ST.WatchStore(ctx.data_dir / "watch.sqlite3")
            except sqlite3.DatabaseError as e:
                # 저장소 파일이 깨져도(file is not a database, malformed) 확장은 뜬다(busy·쉬기는 메모리로). 파일은
                # 지우거나 새로 만들지 않는다(사용자가 판단). 잠김·권한·디스크 같은 OperationalError는 broken이다
                if isinstance(e, sqlite3.OperationalError):
                    raise
                store = None
                ctx.log.error(f"시청 저장소를 열 수 없다: {type(e).__name__}",
                              extra={"event": "watch_store", "reason": f"open:{type(e).__name__}"})
            stage = "config"
            config = C.WatchConfig(ctx.data_dir / "config.json")
            stage = "service"
            svc = S.WatchService(ctx, queue, store, config)
            def recording() -> list[dict]:
                if ctx.store is None:
                    return []
                return [s for s in ctx.store.open_sessions() if s.get("platform", "chzzk") == "chzzk"]

            svc.recording_source = recording
            svc.live_source = lambda: ctx.live_states("chzzk")
            self.service = svc
        except Exception as e:  # noqa: BLE001 - 고장을 중심부로 올리지 않는다
            if store is not None:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass
            self._fail(ctx, stage, e)

    def listeners(self, ctx):
        def handler(on: bool):
            def fn(event) -> None:
                svc = self.service
                if svc is None or self.broken or svc.loop is None:
                    return
                try:
                    svc.loop.call_soon_threadsafe(svc.note_recording, event.platform, event.channel_id, on)
                except RuntimeError:
                    pass  # 루프가 닫혔다

            return fn

        def channels_changed(event) -> None:
            svc = self.service
            if svc is not None and not self.broken:
                svc.note_channels_changed()  # 깃발만 세운다(다음 바퀴에 목록을 다시 읽는다)

        return {"record_started": handler(True), "record_ended": handler(False), "channel_added": channels_changed,
                "channel_updated": channels_changed, "channel_removed": channels_changed}

    def channel_info(self, ctx, channel):
        """채널 화면 카드의 확장 칸(중심부 접점): 통나무 모으기 켬·꺼짐과 모으는 중 표시."""
        svc = self.service
        if svc is None or self.broken or (channel.get("platform") or "chzzk") != "chzzk":
            return None
        return svc.card_info(channel.get("channel_id"))

    async def start(self, ctx) -> None:
        if self.service is None or self.broken:
            return
        try:
            await self.service.start()
        except Exception as e:  # noqa: BLE001
            svc, self.service = self.service, None
            try:
                await svc.stop()
            except Exception:  # noqa: BLE001
                pass
            self._fail(ctx, "start", e)

    async def stop(self, ctx) -> None:
        svc = self.service
        if svc is not None:
            await svc.stop()

    # ---- 경로 ----
    def _svc(self):
        if self.service is None or self.broken or self.service.pool is None:
            raise WatchError(503, BROKEN_TEXT)
        return self.service

    def routes(self, ctx):
        r = APIRouter()

        @r.get("/api/watch/state")
        async def state():
            if self.service is None or self.broken or self.service.pool is None:
                return {"link": {"state": "broken", "text": BROKEN_TEXT, "code": None, "since": None,
                                 "worker_version_warning": "", "checking": False},
                        "worker": None, "dev": False, "status": None, "rest": None, "alerts": [BROKEN_TEXT]}
            return self.service.state_view()

        @r.get("/api/watch/channels")
        async def channels():
            svc = self._svc()
            from . import config as C
            from . import present

            doc = await svc.call(svc.channels_doc)
            cfg = svc.cfg_doc or C.default_doc()
            lst = (svc.follow or {}).get("list")
            return present.channels_view(doc, cfg["queue"], {x["id"] for x in lst} if lst is not None else None)

        @r.get("/api/watch/events")
        async def events(group: str | None = None, before_id: str | None = None, limit: str | None = None):
            svc = self._svc()
            from . import present
            from . import store as ST

            if group not in (None, "", "all") and group not in ST.GROUPS:
                raise WatchError(400, "기록 묶음 값이 올바르지 않습니다")
            before = _int_arg(before_id, 1, 10**12, None, "before_id")
            n = _int_arg(limit, 1, 200, 100, "limit")

            def run():
                if svc.store is None:
                    return [], False, 0, {}
                rows, more, total = ST.query_events(svc.store.ro(), group if group in ST.GROUPS else None, before, n)
                return rows, more, total, svc._channel_names()

            try:
                rows, more, total, names = await svc.call(run)
            except sqlite3.Error:
                raise WatchError(503, "시청 기록을 읽지 못했습니다") from None
            return {"rows": [present.event_row(x, names) for x in rows], "more": more, "total": total}

        @r.get("/api/watch/balances")
        async def balances(limit: str | None = None):
            svc = self._svc()
            from . import present
            from . import store as ST

            n = _int_arg(limit, 1, 30, 1, "limit")

            def run():
                if svc.store is None:
                    return [], {}
                return ST.query_balances(svc.store.ro(), n), svc._channel_names()

            try:
                rows, names = await svc.call(run)
            except sqlite3.Error:
                raise WatchError(503, "시청 기록을 읽지 못했습니다") from None
            out = []
            for b in rows:
                try:
                    chans = json.loads(b["channels"])
                except ValueError:
                    chans = {}
                top = sorted(((k, v) for k, v in chans.items() if isinstance(v, int)), key=lambda x: -x[1])[:10]
                out.append({"ts": b["ts"], "total": b["total"], "count": b["count"], "truncated": bool(b["truncated"]),
                            "top": [{"id": k, "name": present.channel_label(k, names), "amount": v} for k, v in top]})
            return {"rows": out}

        @r.get("/api/watch/daily")
        async def daily(day: str | None = None):
            svc = self._svc()
            from . import present
            from . import store as ST

            if day not in (None, "") and not DAY.fullmatch(day):
                raise WatchError(400, "날짜 값이 올바르지 않습니다")

            def run():
                if svc.store is None:
                    return [], None, None, [], {}, None
                db = svc.store.ro()
                days = ST.query_days(db, 60)
                pick = day or (days[0] if days else None)
                row = ST.query_daily(db, pick) if pick else None
                names = {}
                if row is not None:
                    try:
                        names = json.loads(row["names"])
                    except ValueError:
                        names = {}
                text = svc.daily_text(pick, row["text"], names, db=db) if row is not None else None
                watched = ST.watched_channels(db, pick) if pick else []
                return days, pick, row, watched, {**svc._channel_names(), **{k: v for k, v in names.items() if v}}, text

            try:
                days, pick, row, watched, names, text = await svc.call(run)
            except sqlite3.Error:
                raise WatchError(503, "시청 기록을 읽지 못했습니다") from None
            if row is None:
                return {"days": days, "day": pick, "text": None, "total": None, "scope_count": None, "watched": [],
                        "reconcile_missing": None, "truncated": False}
            try:
                summary = json.loads(row["summary"])
            except ValueError:
                summary = {}
            return {"days": days, "day": pick, "text": text, "total": row["total"], "scope_count": row["scope_count"],
                    "watched": [{"id": c, "name": present.channel_label(c, names)} for c in watched],
                    "reconcile_missing": not isinstance(summary, dict) or summary.get("check") is None,
                    "truncated": bool(row["truncated"])}

        @r.get("/api/watch/shot")
        async def shot(request: Request):
            svc = self._svc()
            data = await svc.call(svc.shot)
            if data is None:
                raise WatchError(404, "가져올 화면이 없습니다")
            return _png(request, data)

        @r.get("/api/watch/channel/{channel_id}")
        async def channel_summary(channel_id: str):
            svc = self._svc()
            if not CHANNEL_ID.fullmatch(channel_id):
                raise WatchError(400, "채널 ID가 올바르지 않습니다")
            return await svc.call(svc.channel_summary, channel_id)

        @r.get("/api/watch/channel/{channel_id}/shot")
        async def channel_shot(channel_id: str, request: Request):
            svc = self._svc()
            if not CHANNEL_ID.fullmatch(channel_id):
                raise WatchError(400, "채널 ID가 올바르지 않습니다")
            got = await svc.call(svc.channel_shot, channel_id)
            if got is None:
                raise WatchError(404, "이 채널의 그림이 없습니다")
            return _png(request, got[0])

        @r.post("/api/watch/collect")
        async def collect(request: Request):
            svc = self._svc()
            body = await _read_json(request, SMALL_BODY_MAX)
            if not isinstance(body, dict) or set(body) != {"id", "collect"}:
                raise WatchError(400, "채널 ID와 켬·끔 값을 보내 주세요")
            return await svc.call(svc.set_collect, body["id"], body["collect"])

        @r.get("/api/watch/config")
        async def get_config():
            svc = self._svc()
            return svc.config_view()

        @r.put("/api/watch/config")
        async def put_config(request: Request):
            svc = self._svc()
            body = await _read_json(request, CONFIG_BODY_MAX)
            return await svc.call(svc.set_config, body)

        @r.post("/api/watch/rest")
        async def rest(request: Request):
            svc = self._svc()
            body = await _read_json(request, SMALL_BODY_MAX)
            if not isinstance(body, dict) or set(body) != {"hours"}:
                raise WatchError(400, "쉬기 시간은 1, 2, 4시간 가운데 하나입니다")
            return await svc.call(svc.rest, body["hours"])

        @r.post("/api/watch/rest/clear")
        async def rest_clear(request: Request):
            svc = self._svc()
            body = await _read_json(request, SMALL_BODY_MAX)
            if body not in (None, {}):
                raise WatchError(400, "본문 없이 보내 주세요")
            return await svc.call(svc.rest_clear)

        @r.post("/api/watch/cmd")
        async def cmd(request: Request):
            svc = self._svc()
            body = await _read_json(request, SMALL_BODY_MAX)
            if not isinstance(body, dict) or body.get("name") not in CMD_NAMES:
                raise WatchError(400, "보낼 수 없는 명령입니다")
            name = body["name"]
            from ssalmuk_worker import protocol as P

            allowed = {"name", "kind"} if name == "test" else {"name"}
            if set(body) - allowed:
                raise WatchError(400, "명령 값이 올바르지 않습니다")
            kind = body.get("kind")
            if name == "test" and kind not in P.TEST_KINDS:
                raise WatchError(400, "시험 종류가 올바르지 않습니다")
            return await svc.call(svc.send_cmd, name, kind)

        return r

    # ---- 정보·진단·로그 묶음 ----
    def about(self, ctx):
        svc = self.service
        state = "broken" if (self.broken or svc is None) else svc.snap.get("link", {}).get("state", "absent")
        worker = ((svc.snap.get("worker") or {}).get("worker") if svc is not None else None) or "모름"
        return [("시청 작업기", LINK_ABOUT.get(state, str(state))), ("시청 작업기 판", worker)]

    def diagnostics(self, ctx) -> dict[str, Any]:
        svc = self.service
        if svc is None or self.broken:
            return {"ext": {"state": "broken", "stage": self.broken}}
        return dict(svc.snap.get("diag") or {})

    @property
    def log_not_included(self) -> tuple[str, ...]:  # type: ignore[override]
        return ("db:시청 저장소 원본(watch.sqlite3)",) + self._busy_notes

    def log_export(self, ctx) -> list:
        self._busy_notes = ()
        svc = self.service
        if svc is None or self.broken:
            return []
        from . import store as ST

        out: list = []
        if svc.store is None:
            self._busy_notes = (STORE_BROKEN_NOTE,)
            st = (svc.snap.get("diag") or {}).get("status")
            return [LogFile("ext/chzzk_log_ssalmuk/worker-status.jsonl", [dict(st)], time_key="at")] if st else []
        path = ctx.data_dir / "watch.sqlite3"
        db = None
        try:
            db = ST.ro_connect(path, timeout=0.2)
            db.execute("PRAGMA busy_timeout=200")
            rows, more = ST.export_events(db, None, EXPORT_EVENTS_MAX)
            if more:
                rows.append({"ts": rows[-1]["ts"] if rows else None, "type": "truncated", "limit": EXPORT_EVENTS_MAX})
            daily = []
            for d in ST.export_daily(db, EXPORT_DAILY_MAX):
                names = {}
                try:
                    names = json.loads(d["names"])
                except ValueError:
                    pass
                daily.append({"day": d["day"], "at": d["at"], "scope_count": d["scope_count"], "total": d["total"],
                              "text": svc.daily_text(d["day"], d["text"], names, db=db)})
            out.append(LogFile("ext/chzzk_log_ssalmuk/watch-events.jsonl", rows, time_key="ts"))
            out.append(LogFile("ext/chzzk_log_ssalmuk/watch-daily.jsonl", daily, time_key="at"))
        except sqlite3.Error:
            self._busy_notes = (BUSY_NOTE,)
        finally:
            if db is not None:
                db.close()
        st = (svc.snap.get("diag") or {}).get("status")
        if st:
            out.append(LogFile("ext/chzzk_log_ssalmuk/worker-status.jsonl", [dict(st)], time_key="at"))
        return out


EXTENSION = WatchExtension()
